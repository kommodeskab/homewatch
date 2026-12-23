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
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

WEB_DIR = Path(__file__).resolve().parent.parent / "web"

STALE_TIMEOUT_SECONDS = 15.0
MAX_SEGMENTS_PER_CAMERA = 12
SNAPSHOT_CACHE_SECONDS = 2.0
MAX_UPLOAD_BYTES = 16 * 1024 * 1024

_CAMERA_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
_SEGMENT_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+\.ts$")
_TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")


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
    ) -> None:
        self._stale_timeout = stale_timeout
        self._max_segments = max_segments
        self._snapshot_ttl = snapshot_ttl
        self._lock = threading.Lock()
        self._cameras: dict[str, _CameraState] = {}

    def _prune_stale_locked(self, now: float) -> None:
        stale = [
            name
            for name, state in self._cameras.items()
            if (now - state.last_updated) > self._stale_timeout
        ]
        for name in stale:
            del self._cameras[name]

    def put_file(self, camera_name: str, filename: str, data: bytes) -> None:
        safe_cam = validate_camera_name(camera_name)
        safe_file = validate_asset_name(filename)
        now = time.monotonic()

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
        with self._lock:
            self._cameras.pop(safe_cam, None)

    def list_cameras(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            self._prune_stale_locked(now)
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
            return result

    def get_file(self, camera_name: str, filename: str) -> tuple[bytes, str] | None:
        safe_cam = validate_camera_name(camera_name)
        safe_file = validate_asset_name(filename)
        if safe_file == "meta.json":
            return None
        now = time.monotonic()
        with self._lock:
            self._prune_stale_locked(now)
            state = self._cameras.get(safe_cam)
            if state is None:
                return None
            if safe_file == "index.m3u8":
                if state.playlist is None:
                    return None
                return state.playlist, "application/vnd.apple.mpegurl"
            seg = state.segments.get(safe_file)
            if seg is None:
                return None
            return seg, "video/mp2t"

    def get_latest_segment(self, camera_name: str) -> bytes | None:
        safe_cam = validate_camera_name(camera_name)
        now = time.monotonic()
        with self._lock:
            self._prune_stale_locked(now)
            state = self._cameras.get(safe_cam)
            if state is None or not state.segments:
                return None
            return next(reversed(state.segments.values()))

    def capture_snapshot(self, camera_name: str) -> bytes:
        safe_cam = validate_camera_name(camera_name)
        now = time.monotonic()
        with self._lock:
            self._prune_stale_locked(now)
            state = self._cameras.get(safe_cam)
            if state is None or not state.segments:
                raise LookupError(f"Camera '{safe_cam}' is not live.")
            if state.snapshot_cache and (now - state.snapshot_cache[0]) < self._snapshot_ttl:
                return state.snapshot_cache[1]
            segment = next(reversed(state.segments.values()))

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
    """Threaded HTTP server carrying shared StreamStore and web directory config."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        store: StreamStore | None = None,
        web_dir: Path = WEB_DIR,
        verbose: bool = False,
    ) -> None:
        self.store = store if store is not None else StreamStore()
        self.web_dir = web_dir.resolve()
        self.verbose = verbose
        super().__init__(server_address, HomeWatchHandler)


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
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _send_empty(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()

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
        path = unquote(urlsplit(self.path).path)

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
                {"status": "ok", "service": "homewatch", "cameras_online": online},
            )
            return
        if path == "/api/cameras":
            self._send_json(HTTPStatus.OK, {"cameras": self.server.store.list_cameras()})
            return

        snap_parts = path.strip("/").split("/")
        if len(snap_parts) == 4 and snap_parts[:2] == ["api", "cameras"] and snap_parts[3] == "snapshot":
            cam_name = snap_parts[2]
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
            parts = path.removeprefix("/streams/").split("/")
            if len(parts) != 2:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid stream path"})
                return
            cam_name, filename = parts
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

    def do_PUT(self) -> None:
        path = unquote(urlsplit(self.path).path)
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
        path = unquote(urlsplit(self.path).path)
        if not path.startswith("/ingest/"):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return

        parts = path.removeprefix("/ingest/").strip("/").split("/")
        try:
            if len(parts) == 1 and parts[0]:
                self.server.store.delete_camera(parts[0])
            elif len(parts) == 2:
                self.server.store.delete_file(parts[0], parts[1])
            else:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid ingest delete path"})
                return
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        self._send_empty(HTTPStatus.NO_CONTENT)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="server.py",
        description="Start the HomeWatch web viewer and HLS stream server.",
    )
    parser.add_argument("--host", default="0.0.0.0", help="Bind address (default: 0.0.0.0).")
    parser.add_argument("--port", type=int, default=8080, help="HTTP port (default: 8080).")
    parser.add_argument("--open", action="store_true", help="Open the viewer in your default browser.")
    parser.add_argument("--verbose", action="store_true", help="Print every HTTP request.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    server = HomeWatchServer((args.host, args.port), verbose=args.verbose)
    local_url = f"http://localhost:{args.port}"
    tailscale_ips = detect_tailscale_ips()

    print("HomeWatch server running (Ctrl+C to stop)")
    print(f"  Local    : {local_url}")
    if tailscale_ips:
        for ip in tailscale_ips:
            print(f"  Tailscale: http://{ip}:{args.port}")
    else:
        print(f"  Tailscale: http://<your-tailscale-ip>:{args.port}")
    print("", flush=True)

    if args.open:
        webbrowser.open(local_url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server...")
    finally:
        server.server_close()
    return 0
