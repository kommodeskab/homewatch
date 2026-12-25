"""Lightweight stdlib HTTP server for HomeWatch (web viewer + HLS ingest)."""

from __future__ import annotations

import argparse
import ipaddress
import json
import mimetypes
import re
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from .config import AppConfig, load_config, parse_config_dict, redact_config, save_config
from .events import EventStore
from .monitor import PersonMonitor
from .notifier import Notifier

WEB_DIR = Path(__file__).resolve().parent.parent / "web"

STALE_TIMEOUT_SECONDS = 15.0
MAX_SEGMENTS_PER_CAMERA = 12
SNAPSHOT_CACHE_SECONDS = 2.0
MAX_UPLOAD_BYTES = 16 * 1024 * 1024
_STREAM_CHUNK_BYTES = 64 * 1024

_CAMERA_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
_SEGMENT_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+\.ts$")
_TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")
_CLIENT_DISCONNECT_ERRORS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)


class PayloadTooLargeError(Exception):
    """Raised when an HTTP request body exceeds the configured limit."""


def validate_camera_name(name: str) -> str:
    """Validate a camera name to prevent path traversal or injection."""
    if not _CAMERA_NAME_RE.match(name):
        raise ValueError(
            "Invalid camera name. Use 1-64 letters, numbers, hyphens, or underscores."
        )
    return name


def validate_asset_name(filename: str) -> str:
    """Allow only index.m3u8, meta.json, or simple .ts segment filenames."""
    if filename in ("index.m3u8", "meta.json"):
        return filename
    if _SEGMENT_NAME_RE.match(filename):
        return filename
    raise ValueError(f"Invalid asset name: {filename!r}")


def normalize_playlist(data: bytes) -> bytes:
    """Ensure every segment URI in an m3u8 playlist is a relative filename."""
    text = data.decode("utf-8", errors="replace")
    out_lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            if stripped.startswith(("http://", "https://", "/")):
                stripped = urlsplit(stripped).path.rsplit("/", 1)[-1]
            out_lines.append(stripped)
        else:
            out_lines.append(line)
    return ("\n".join(out_lines) + "\n").encode("utf-8")


@dataclass
class _CameraState:
    name: str
    has_audio: bool = False
    quality: str = "balanced"
    playlist: bytes | None = None
    segments: OrderedDict[str, bytes] = field(default_factory=OrderedDict)
    last_updated: float = field(default_factory=time.monotonic)
    snapshot_cache: tuple[float, bytes] | None = None


class StreamStore:
    """Thread-safe in-memory store for live HLS playlists, segments, and snapshots."""

    def __init__(
        self,
        *,
        stale_timeout: float = STALE_TIMEOUT_SECONDS,
        max_segments: int = MAX_SEGMENTS_PER_CAMERA,
        snapshot_ttl: float = SNAPSHOT_CACHE_SECONDS,
        on_segment: Callable[[str, str, bytes], None] | None = None,
        on_camera_removed: Callable[[str], None] | None = None,
    ) -> None:
        self._stale_timeout = stale_timeout
        self._max_segments = max_segments
        self._snapshot_ttl = snapshot_ttl
        self.on_segment = on_segment
        self.on_camera_removed = on_camera_removed
        self._lock = threading.Lock()
        self._cameras: dict[str, _CameraState] = {}

    def _prune_stale_locked(self, now: float) -> list[str]:
        stale = [
            name
            for name, state in self._cameras.items()
            if (now - state.last_updated) > self._stale_timeout
        ]
        for name in stale:
            del self._cameras[name]
        return stale

    def _notify_removed(self, cameras: list[str]) -> None:
        cb = self.on_camera_removed
        if cb is None:
            return
        for cam in cameras:
            cb(cam)

    def put_file(self, camera_name: str, filename: str, data: bytes) -> None:
        safe_cam = validate_camera_name(camera_name)
        safe_file = validate_asset_name(filename)
        now = time.monotonic()
        is_segment = False

        with self._lock:
            state = self._cameras.get(safe_cam)
            if state is None:
                state = _CameraState(name=safe_cam, last_updated=now)
                self._cameras[safe_cam] = state

            if safe_file == "meta.json":
                try:
                    meta = json.loads(data.decode("utf-8"))
                    if isinstance(meta, dict):
                        if "has_audio" in meta:
                            state.has_audio = bool(meta["has_audio"])
                        if isinstance(meta.get("quality"), str):
                            state.quality = meta["quality"]
                except (UnicodeDecodeError, json.JSONDecodeError):
                    pass
                state.last_updated = now
            elif safe_file == "index.m3u8":
                state.playlist = normalize_playlist(data)
                state.last_updated = now
            else:
                state.segments[safe_file] = data
                state.segments.move_to_end(safe_file)
                while len(state.segments) > self._max_segments:
                    state.segments.popitem(last=False)
                state.last_updated = now
                is_segment = True

        if is_segment and self.on_segment is not None:
            self.on_segment(safe_cam, safe_file, data)

    def delete_file(self, camera_name: str, filename: str) -> None:
        safe_cam = validate_camera_name(camera_name)
        safe_file = validate_asset_name(filename)
        with self._lock:
            state = self._cameras.get(safe_cam)
            if state is None:
                return
            if safe_file == "index.m3u8":
                state.playlist = None
            elif safe_file != "meta.json":
                state.segments.pop(safe_file, None)

    def delete_camera(self, camera_name: str) -> None:
        safe_cam = validate_camera_name(camera_name)
        removed = False
        with self._lock:
            removed = self._cameras.pop(safe_cam, None) is not None
        if removed:
            self._notify_removed([safe_cam])

    def list_cameras(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            stale = self._prune_stale_locked(now)
            result: list[dict[str, Any]] = []
            for name in sorted(self._cameras):
                state = self._cameras[name]
                if state.playlist is None or not state.segments:
                    continue
                result.append({
                    "name": state.name,
                    "ready": True,
                    "has_audio": state.has_audio,
                    "quality": state.quality,
                    "hls_url": f"/streams/{state.name}/index.m3u8",
                    "snapshot_url": f"/api/cameras/{state.name}/snapshot",
                })
        if stale:
            self._notify_removed(stale)
        return result

    def get_file(self, camera_name: str, filename: str) -> tuple[bytes, str] | None:
        safe_cam = validate_camera_name(camera_name)
        safe_file = validate_asset_name(filename)
        if safe_file == "meta.json":
            return None
        now = time.monotonic()
        stale: list[str] = []
        result: tuple[bytes, str] | None = None
        with self._lock:
            stale = self._prune_stale_locked(now)
            state = self._cameras.get(safe_cam)
            if state is not None:
                if safe_file == "index.m3u8":
                    if state.playlist is not None:
                        result = (state.playlist, "application/vnd.apple.mpegurl")
                else:
                    seg = state.segments.get(safe_file)
                    if seg is not None:
                        result = (seg, "video/mp2t")
        if stale:
            self._notify_removed(stale)
        return result

    def get_latest_segment(self, camera_name: str) -> bytes | None:
        safe_cam = validate_camera_name(camera_name)
        now = time.monotonic()
        with self._lock:
            stale = self._prune_stale_locked(now)
            state = self._cameras.get(safe_cam)
            seg = next(reversed(state.segments.values())) if (state and state.segments) else None
        if stale:
            self._notify_removed(stale)
        return seg

    def capture_snapshot(self, camera_name: str) -> bytes:
        safe_cam = validate_camera_name(camera_name)
        now = time.monotonic()
        with self._lock:
            stale = self._prune_stale_locked(now)
            state = self._cameras.get(safe_cam)
            if state is None or not state.segments:
                segment = None
                cached = None
            elif state.snapshot_cache and (now - state.snapshot_cache[0]) < self._snapshot_ttl:
                segment = None
                cached = state.snapshot_cache[1]
            else:
                segment = next(reversed(state.segments.values()))
                cached = None
        if stale:
            self._notify_removed(stale)
        if cached is not None:
            return cached
        if segment is None:
            raise LookupError(f"Camera '{safe_cam}' is not live.")

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        try:
            proc = subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    "pipe:0",
                    "-frames:v",
                    "1",
                    "-q:v",
                    "4",
                    "-f",
                    "image2pipe",
                    "-vcodec",
                    "mjpeg",
                    "pipe:1",
                ],
                input=segment,
                capture_output=True,
                timeout=5.0,
                check=False,
                creationflags=creationflags,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Snapshot capture timed out.") from exc
        except OSError as exc:
            raise RuntimeError(f"Failed to run ffmpeg for snapshot: {exc}") from exc

        if proc.returncode != 0 or not proc.stdout:
            detail = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(detail or "FFmpeg returned no snapshot frame.")

        with self._lock:
            state = self._cameras.get(safe_cam)
            if state is not None:
                state.snapshot_cache = (time.monotonic(), proc.stdout)
        return proc.stdout


def detect_tailscale_ips() -> list[str]:
    """Best-effort detection of local Tailscale IPv4 addresses (100.64.0.0/10)."""
    found: list[str] = []
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
        for info in infos:
            addr = info[4][0]
            try:
                if ipaddress.ip_address(addr) in _TAILSCALE_NET and addr not in found:
                    found.append(addr)
            except ValueError:
                continue
    except OSError:
        pass

    if found:
        return found

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    try:
        proc = subprocess.run(
            ["tailscale", "ip", "-4"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
            creationflags=creationflags,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                addr = line.strip()
                try:
                    if ipaddress.ip_address(addr) in _TAILSCALE_NET and addr not in found:
                        found.append(addr)
                except ValueError:
                    continue
    except (OSError, subprocess.SubprocessError):
        pass

    return found


class HomeWatchServer(ThreadingHTTPServer):
    """Threaded HTTP server carrying shared StreamStore, EventStore, and PersonMonitor."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        store: StreamStore | None = None,
        config: AppConfig | None = None,
        config_path: Path | str = Path("config.json"),
        event_store: EventStore | None = None,
        notifier: Notifier | None = None,
        monitor: PersonMonitor | None = None,
        web_dir: Path = WEB_DIR,
        verbose: bool = False,
    ) -> None:
        self.config = config if config is not None else AppConfig()
        self.config_path = Path(config_path).resolve()
        self.store = store if store is not None else StreamStore()
        self.event_store = event_store if event_store is not None else EventStore(self.config.storage)
        self.notifier = (
            notifier
            if notifier is not None
            else Notifier(self.config.notifications, public_url_fn=self._resolve_public_url)
        )
        self.monitor = (
            monitor
            if monitor is not None
            else PersonMonitor(self.config.detection, self.event_store, self.notifier)
        )
        if self.store.on_segment is None:
            self.store.on_segment = self.monitor.on_segment
        if self.store.on_camera_removed is None:
            self.store.on_camera_removed = self.monitor.on_camera_removed

        self.web_dir = web_dir.resolve()
        self.verbose = verbose
        super().__init__(server_address, HomeWatchHandler)

    def apply_config(self, new_cfg: AppConfig) -> None:
        """Hot-reload updated configuration across all server components."""
        self.config = new_cfg
        self.event_store.update_config(new_cfg.storage)
        self.notifier.update_config(new_cfg.notifications)
        self.monitor.update_config(new_cfg.detection)
        self.event_store.prune(active_event_ids=self.monitor.active_event_ids())

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, _CLIENT_DISCONNECT_ERRORS) and not self.verbose:
            return
        super().handle_error(request, client_address)

    def _resolve_public_url(self) -> str:
        if self.config.public_url:
            return self.config.public_url
        port = self.server_address[1]
        ts_ips = detect_tailscale_ips()
        if ts_ips:
            return f"http://{ts_ips[0]}:{port}"
        return f"http://localhost:{port}"


class HomeWatchHandler(BaseHTTPRequestHandler):
    """Request handler for static viewer files, camera APIs, and HLS ingest."""

    protocol_version = "HTTP/1.1"
    server: HomeWatchServer

    def log_message(self, format: str, *args: object) -> None:
        if self.server.verbose:
            super().log_message(format, *args)

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        cache_control: str | None = None,
        close: bool = True,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if cache_control is not None:
            self.send_header("Cache-Control", cache_control)
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        try:
            self.end_headers()
            if body and self.command != "HEAD":
                self.wfile.write(body)
        except _CLIENT_DISCONNECT_ERRORS:
            self.close_connection = True

    def _send_empty(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.close_connection = True
        try:
            self.end_headers()
        except _CLIENT_DISCONNECT_ERRORS:
            self.close_connection = True

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode("utf-8")
        self._send_bytes(status, data, "application/json; charset=utf-8", cache_control="no-store")

    def _send_static(self, rel_path: str) -> None:
        candidate = (self.server.web_dir / rel_path).resolve()
        try:
            candidate.relative_to(self.server.web_dir)
        except ValueError:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden"})
            return
        if not candidate.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return

        content_type, _ = mimetypes.guess_type(candidate.name)
        if candidate.suffix == ".svg":
            content_type = "image/svg+xml"
        elif candidate.suffix == ".js":
            content_type = "application/javascript; charset=utf-8"
        elif candidate.suffix == ".css":
            content_type = "text/css; charset=utf-8"
        elif candidate.suffix == ".json":
            content_type = "application/json; charset=utf-8"
        elif content_type is None:
            content_type = "application/octet-stream"

        data = candidate.read_bytes()
        self._send_bytes(HTTPStatus.OK, data, content_type, cache_control="no-cache")

    def _send_file_range(self, file_path: Path, content_type: str, *, cache_control: str = "no-cache") -> None:
        file_size = file_path.stat().st_size
        range_header = self.headers.get("Range")
        start = 0
        end = file_size - 1
        status = HTTPStatus.OK

        if range_header and range_header.strip().lower().startswith("bytes=") and file_size > 0:
            spec = range_header.strip()[6:].split(",", 1)[0].strip()
            if "-" in spec:
                raw_start, raw_end = spec.split("-", 1)
                try:
                    if not raw_start and raw_end:
                        suffix_len = int(raw_end)
                        start = max(0, file_size - suffix_len)
                        end = file_size - 1
                    else:
                        start = int(raw_start) if raw_start else 0
                        end = int(raw_end) if raw_end else (file_size - 1)
                except ValueError:
                    self._send_json(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, {"error": "Invalid Range"})
                    return
                if start < 0 or start >= file_size or end < start:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.close_connection = True
                    self.end_headers()
                    return
                end = min(end, file_size - 1)
                status = HTTPStatus.PARTIAL_CONTENT

        length = max(0, end - start + 1) if file_size > 0 else 0
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", cache_control)
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.send_header("Connection", "close")
        self.close_connection = True
        try:
            self.end_headers()
        except _CLIENT_DISCONNECT_ERRORS:
            self.close_connection = True
            return

        if length == 0 or self.command == "HEAD":
            return

        remaining = length
        with file_path.open("rb") as fh:
            fh.seek(start)
            while remaining > 0:
                chunk = fh.read(min(_STREAM_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except _CLIENT_DISCONNECT_ERRORS:
                    self.close_connection = True
                    break
                remaining -= len(chunk)

    def _read_body(self, max_bytes: int = MAX_UPLOAD_BYTES) -> bytes:
        transfer_encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in transfer_encoding:
            chunks: list[bytes] = []
            total = 0
            while True:
                size_line = self.rfile.readline(65536)
                if not size_line:
                    break
                token = size_line.split(b";", 1)[0].strip()
                if not token:
                    continue
                size = int(token, 16)
                if size == 0:
                    # Consume trailing headers up to the terminating empty line.
                    while True:
                        trailer = self.rfile.readline(65536)
                        if trailer in (b"", b"\r\n", b"\n"):
                            break
                    break
                total += size
                if total > max_bytes:
                    raise PayloadTooLargeError()
                data = self.rfile.read(size)
                if len(data) < size:
                    break
                chunks.append(data)
                # Consume trailing CRLF after chunk payload.
                crlf = self.rfile.readline(4)
                if not crlf:
                    break
            return b"".join(chunks)

        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return b""
        length = int(raw_len)
        if length < 0:
            raise ValueError("Negative Content-Length")
        if length > max_bytes:
            raise PayloadTooLargeError()
        return self.rfile.read(length) if length > 0 else b""

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)

        if path == "/":
            self._send_static("index.html")
            return
        if path == "/manifest.json":
            self._send_static("manifest.json")
            return
        if path.startswith("/static/"):
            rel = path.removeprefix("/static/")
            if not rel or "\\" in rel or ".." in rel.split("/"):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid static path"})
                return
            self._send_static(rel)
            return

        if path == "/api/health":
            online = len(self.server.store.list_cameras())
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "service": "homewatch",
                    "cameras_online": online,
                    "detection_enabled": self.server.monitor.enabled,
                    "armed": self.server.monitor.armed,
                },
            )
            return
        if path == "/api/status":
            self._send_json(
                HTTPStatus.OK,
                {
                    "cameras_online": len(self.server.store.list_cameras()),
                    "detection": self.server.monitor.status(),
                    "storage": self.server.event_store.storage_stats(),
                    "notifications": {
                        "ntfy_enabled": bool(
                            self.server.config.notifications.ntfy.enabled
                            and self.server.config.notifications.ntfy.topic_url
                        ),
                        "email_enabled": bool(
                            self.server.config.notifications.email.enabled
                            and self.server.config.notifications.email.smtp_host
                            and self.server.config.notifications.email.to_addr
                        ),
                    },
                },
            )
            return
        if path == "/api/config":
            self._send_json(
                HTTPStatus.OK,
                {
                    "config": redact_config(self.server.config),
                    "config_path": self.server.config_path.name,
                },
            )
            return
        if path == "/api/cameras":
            self._send_json(HTTPStatus.OK, {"cameras": self.server.store.list_cameras()})
            return

        if path == "/api/events":
            cam_filter = query.get("camera", [None])[0] or None
            events = self.server.event_store.list_events(camera=cam_filter)
            self._send_json(
                HTTPStatus.OK,
                {
                    "events": events,
                    "storage": self.server.event_store.storage_stats(),
                },
            )
            return

        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[:2] == ["api", "events"]:
            event_id = parts[2]
            try:
                event = self.server.event_store.get_event(event_id)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if event is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Event not found"})
                return
            self._send_json(HTTPStatus.OK, event)
            return

        if len(parts) == 4 and parts[:2] == ["api", "events"] and parts[3] == "recording.mp4":
            event_id = parts[2]
            try:
                rec_path = self.server.event_store.get_recording_path(event_id)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if rec_path is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Recording not found"})
                return
            self._send_file_range(rec_path, "video/mp4", cache_control="private, max-age=60")
            return

        if len(parts) == 5 and parts[:2] == ["api", "events"] and parts[3] == "snapshots":
            event_id, snap_file = parts[2], parts[4]
            try:
                snap_path = self.server.event_store.get_snapshot_path(event_id, snap_file)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if snap_path is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Snapshot not found"})
                return
            self._send_file_range(snap_path, "image/jpeg", cache_control="private, max-age=300")
            return

        if len(parts) == 4 and parts[:2] == ["api", "cameras"] and parts[3] == "snapshot":
            cam_name = parts[2]
            try:
                jpeg = self.server.store.capture_snapshot(cam_name)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except LookupError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            except RuntimeError as exc:
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc)})
            else:
                self._send_bytes(HTTPStatus.OK, jpeg, "image/jpeg", cache_control="no-store")
            return

        if path.startswith("/streams/"):
            stream_parts = path.removeprefix("/streams/").split("/")
            if len(stream_parts) != 2:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid stream path"})
                return
            cam_name, filename = stream_parts
            try:
                item = self.server.store.get_file(cam_name, filename)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if item is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Stream asset not found"})
                return
            data, content_type = item
            cache_ctrl = "no-store" if filename.endswith(".m3u8") else "public, max-age=10"
            self._send_bytes(HTTPStatus.OK, data, content_type, cache_control=cache_ctrl)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:
        path = unquote(urlsplit(self.path).path)

        if path == "/api/armed":
            try:
                body = self._read_body(max_bytes=64 * 1024)
                payload = json.loads(body.decode("utf-8")) if body else {}
            except (PayloadTooLargeError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON body"})
                return
            if not isinstance(payload, dict) or not isinstance(payload.get("armed"), bool):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Expected {\"armed\": true|false}"})
                return
            armed = self.server.monitor.set_armed(payload["armed"])
            self._send_json(
                HTTPStatus.OK,
                {"armed": armed, "enabled": self.server.monitor.enabled},
            )
            return

        if path == "/api/events/delete":
            try:
                body = self._read_body(max_bytes=64 * 1024)
                payload = json.loads(body.decode("utf-8")) if body else {}
            except (PayloadTooLargeError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON body"})
                return
            event_ids = payload.get("event_ids") if isinstance(payload, dict) else None
            if (
                not isinstance(event_ids, list)
                or not event_ids
                or not all(isinstance(eid, str) for eid in event_ids)
            ):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Expected non-empty event_ids list"})
                return
            try:
                result = self.server.event_store.delete_events(
                    event_ids,
                    active_event_ids=self.server.monitor.active_event_ids(),
                )
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, result)
            return

        if path == "/api/notifications/test":
            results = self.server.notifier.send_test()
            self._send_json(HTTPStatus.OK, {"results": results})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_PUT(self) -> None:
        path = unquote(urlsplit(self.path).path)
        if path == "/api/config":
            try:
                body = self._read_body(max_bytes=64 * 1024)
                payload = json.loads(body.decode("utf-8")) if body else None
            except (PayloadTooLargeError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON body"})
                return
            if not isinstance(payload, dict):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Expected a JSON object"})
                return
            new_cfg = parse_config_dict(payload, base=self.server.config)
            try:
                save_config(new_cfg, self.server.config_path)
            except OSError as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": f"Could not save config: {exc}"},
                )
                return
            self.server.apply_config(new_cfg)
            self._send_json(
                HTTPStatus.OK,
                {
                    "saved": True,
                    "config": redact_config(new_cfg),
                    "config_path": self.server.config_path.name,
                },
            )
            return

        if not path.startswith("/ingest/"):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return

        parts = path.removeprefix("/ingest/").split("/")
        if len(parts) != 2:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Expected /ingest/<camera>/<file>"})
            return

        cam_name, filename = parts
        try:
            validate_camera_name(cam_name)
            validate_asset_name(filename)
            body = self._read_body()
        except PayloadTooLargeError:
            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Payload too large"})
            return
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        self.server.store.put_file(cam_name, filename, body)
        self._send_empty(HTTPStatus.OK)

    def do_DELETE(self) -> None:
        parsed = urlsplit(self.path)
        path = unquote(parsed.path)

        if path == "/api/events":
            query = parse_qs(parsed.query)
            cam_filter = query.get("camera", [None])[0] or None
            result = self.server.event_store.delete_events(
                None,
                active_event_ids=self.server.monitor.active_event_ids(),
                camera=cam_filter,
            )
            self._send_json(HTTPStatus.OK, result)
            return

        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[:2] == ["api", "events"]:
            event_id = parts[2]
            if event_id in self.server.monitor.active_event_ids():
                self._send_json(HTTPStatus.CONFLICT, {"error": "Cannot delete an active event"})
                return
            try:
                deleted = self.server.event_store.delete_event(event_id)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if not deleted:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Event not found"})
                return
            self._send_empty(HTTPStatus.NO_CONTENT)
            return

        if not path.startswith("/ingest/"):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return

        ingest_parts = path.removeprefix("/ingest/").strip("/").split("/")
        try:
            if len(ingest_parts) == 1 and ingest_parts[0]:
                self.server.store.delete_camera(ingest_parts[0])
            elif len(ingest_parts) == 2:
                self.server.store.delete_file(ingest_parts[0], ingest_parts[1])
            else:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid ingest delete path"})
                return
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        self._send_empty(HTTPStatus.NO_CONTENT)


def _format_retention_summary(cfg: AppConfig) -> str:
    stor = cfg.storage
    if stor.retention_mode == "size":
        return f"size <= {stor.max_storage_gb:g} GB"
    if stor.retention_mode == "age":
        return f"age <= {stor.max_age_days:g} days"
    if stor.retention_mode == "both":
        return f"age <= {stor.max_age_days:g} days & size <= {stor.max_storage_gb:g} GB"
    return "keep all (no auto-prune)"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="server.py",
        description="Start the HomeWatch web viewer, stream server, and person detector.",
    )
    parser.add_argument("--host", default="0.0.0.0", help="Bind address (default: 0.0.0.0).")
    parser.add_argument("--port", type=int, default=8080, help="HTTP port (default: 8080).")
    parser.add_argument("--config", default="config.json", help="Path to JSON config file (default: config.json).")
    parser.add_argument("--no-detect", action="store_true", help="Disable person detection.")
    parser.add_argument("--test-notify", action="store_true", help="Send a test ntfy/email alert and exit.")
    parser.add_argument("--open", action="store_true", help="Open the viewer in your default browser.")
    parser.add_argument("--verbose", action="store_true", help="Print every HTTP request.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    if args.no_detect:
        cfg.detection.enabled = False

    tailscale_ips = detect_tailscale_ips()

    def _public_url() -> str:
        if cfg.public_url:
            return cfg.public_url
        if tailscale_ips:
            return f"http://{tailscale_ips[0]}:{args.port}"
        return f"http://localhost:{args.port}"

    if args.test_notify:
        notifier = Notifier(cfg.notifications, public_url_fn=_public_url)
        results = notifier.send_test()
        for channel, status in results.items():
            print(f"{channel}: {status}")
        has_error = any(v.startswith("error:") for v in results.values())
        return 1 if has_error else 0

    server = HomeWatchServer(
        (args.host, args.port),
        config=cfg,
        config_path=Path(args.config),
        verbose=args.verbose,
    )
    local_url = f"http://localhost:{args.port}"

    print("HomeWatch server running (Ctrl+C to stop)")
    print(f"  Local    : {local_url}")
    if tailscale_ips:
        for ip in tailscale_ips:
            print(f"  Tailscale: http://{ip}:{args.port}")
    else:
        print(f"  Tailscale: http://<your-tailscale-ip>:{args.port}")

    if cfg.detection.enabled:
        state_lbl = "Armed" if cfg.detection.armed_on_start else "Disarmed"
        print(
            f"  Detection: {state_lbl} ({cfg.detection.backend}, {cfg.detection.model_path}, "
            f"conf>={cfg.detection.confidence:.2f})"
        )
    else:
        print("  Detection: Disabled")
    print(f"  Retention: {_format_retention_summary(cfg)} ({cfg.storage.events_dir}/)")

    ntfy_on = cfg.notifications.ntfy.enabled and bool(cfg.notifications.ntfy.topic_url)
    email_on = cfg.notifications.email.enabled and bool(cfg.notifications.email.smtp_host and cfg.notifications.email.to_addr)
    print(f"  Alerts   : ntfy={'on' if ntfy_on else 'off'}, email={'on' if email_on else 'off'}")
    print("", flush=True)

    server.event_store.prune()
    server.monitor.start()

    if args.open:
        webbrowser.open(local_url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server...")
    finally:
        server.monitor.stop()
        server.server_close()
    return 0
