"""Webcam capture and HLS HTTP PUT publisher for HomeWatch."""

from __future__ import annotations

import argparse
import json
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable

from .devices import (
    CaptureMode,
    check_ffmpeg_available,
    list_devices,
    list_video_modes,
    pick_capture_mode,
)
from .power import ChildProcessJob, KeepAwake

DEFAULT_SERVER = "http://127.0.0.1:8080"
DEFAULT_CAMERA_NAME = "webcam"
_BACKOFF_SECONDS = (2, 5, 10)
_RESOLUTION_RE = re.compile(r"^(\d+)x(\d+)$", re.IGNORECASE)

RESOLUTION_PRESETS: dict[str, tuple[int, int]] = {
    "360p": (640, 360),
    "480p": (640, 480),
    "720p": (1280, 720),
    "1080p": (1920, 1080),
}

QUALITY_PRESETS: dict[str, dict[str, int | str]] = {
    "low": {
        "max_width": 640,
        "height": 360,
        "fps": 20,
        "bitrate": "600k",
    },
    "balanced": {
        "max_width": 1280,
        "height": 720,
        "fps": 25,
        "bitrate": "1500k",
    },
    "high": {
        "max_width": 1280,
        "height": 720,
        "fps": 30,
        "bitrate": "2500k",
    },
}


def parse_resolution(value: str) -> tuple[int, int]:
    """Parse a resolution preset (360p/480p/720p/1080p) or WIDTHxHEIGHT string."""
    cleaned = value.strip().lower()
    if cleaned in RESOLUTION_PRESETS:
        return RESOLUTION_PRESETS[cleaned]
    match = _RESOLUTION_RE.match(cleaned)
    if match:
        width, height = int(match.group(1)), int(match.group(2))
        if 160 <= width <= 3840 and 120 <= height <= 2160:
            return width, height
    raise ValueError(
        "Invalid resolution. Use e.g. 360p, 480p, 720p, 1080p, or WIDTHxHEIGHT like 640x480."
    )


def parse_fps(value: int) -> int:
    """Validate a target framerate between 1 and 60 FPS."""
    if not (1 <= value <= 60):
        raise ValueError("FPS must be between 1 and 60.")
    return value


def sanitize_camera_name(name: str) -> str:
    """Normalize a camera/room name into a URL-safe slug."""
    cleaned = name.strip().lower()
    cleaned = re.sub(r"[\s_]+", "-", cleaned)
    cleaned = re.sub(r"[^a-z0-9-]", "", cleaned)
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-")
    if not cleaned:
        return DEFAULT_CAMERA_NAME
    return cleaned[:64]


def normalize_server_url(server: str) -> str:
    """Normalize a server address to http(s)://host:port with no trailing slash."""
    raw = server.strip().rstrip("/")
    if not raw:
        return DEFAULT_SERVER
    if not (raw.startswith("http://") or raw.startswith("https://")):
        raw = f"http://{raw}"
    return raw.rstrip("/")


def _double_bitrate(bitrate: str) -> str:
    raw = bitrate.strip().lower()
    if raw.endswith("k") and raw[:-1].isdigit():
        return f"{int(raw[:-1]) * 2}k"
    if raw.endswith("m") and raw[:-1].isdigit():
        return f"{int(raw[:-1]) * 2}m"
    return "2400k"


def build_ffmpeg_command(
    *,
    server_url: str,
    camera_name: str,
    video_device: str = "",
    audio_device: str = "",
    enable_audio: bool = True,
    quality: str = "balanced",
    resolution: tuple[int, int] | None = None,
    fps: int | None = None,
    capture_mode: CaptureMode | None = None,
    test_pattern: bool = False,
    ffmpeg_bin: str = "ffmpeg",
) -> list[str]:
    """Build an FFmpeg command that pushes low-latency HLS via HTTP PUT."""
    safe_server = normalize_server_url(server_url)
    safe_name = sanitize_camera_name(camera_name)
    spec = QUALITY_PRESETS.get(quality, QUALITY_PRESETS["balanced"])
    target_width, target_height = (
        resolution if resolution is not None else (int(spec["max_width"]), int(spec["height"]))
    )
    target_fps = parse_fps(fps) if fps is not None else int(spec["fps"])
    bitrate = str(spec["bitrate"])
    bufsize = _double_bitrate(bitrate)

    cmd: list[str] = [ffmpeg_bin, "-hide_banner", "-loglevel", "warning"]
    has_audio_input = False

    if test_pattern:
        cmd.extend([
            "-re",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size={target_width}x{target_height}:rate={target_fps}",
        ])
        if enable_audio:
            cmd.extend([
                "-re",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=48000",
            ])
            has_audio_input = True
    else:
        if not video_device:
            raise ValueError("A Windows video device must be selected.")
        cmd.extend([
            "-f",
            "dshow",
            "-rtbufsize",
            "100M",
        ])
        if capture_mode is not None:
            cmd.extend([
                f"-{capture_mode.format_kind}",
                capture_mode.format_name,
                "-video_size",
                f"{capture_mode.width}x{capture_mode.height}",
                "-framerate",
                capture_mode.fps_str,
            ])
        cmd.extend([
            "-i",
            f"video={video_device}",
        ])
        if enable_audio and audio_device:
            cmd.extend([
                "-f",
                "dshow",
                "-rtbufsize",
                "50M",
                "-i",
                f"audio={audio_device}",
            ])
            has_audio_input = True

    cmd.extend(["-map", "0:v:0"])
    if has_audio_input:
        cmd.extend(["-map", "1:a:0"])

    # Universal H.264 baseline profile for iOS Safari, Android Chrome, and desktop.
    cmd.extend([
        "-vf",
        (
            f"scale='min({target_width},iw)':'min({target_height},ih)'"
            ":force_original_aspect_ratio=decrease,"
            "scale=trunc(iw/2)*2:trunc(ih/2)*2"
        ),
        "-r",
        str(target_fps),
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-tune",
        "zerolatency",
        "-profile:v",
        "baseline",
        "-level",
        "3.1",
        "-pix_fmt",
        "yuv420p",
        "-g",
        str(target_fps),
        "-keyint_min",
        str(target_fps),
        "-sc_threshold",
        "0",
        "-b:v",
        bitrate,
        "-maxrate",
        bitrate,
        "-bufsize",
        bufsize,
    ])

    if has_audio_input:
        cmd.extend([
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-ar",
            "48000",
            "-ac",
            "1",
        ])
    else:
        cmd.append("-an")

    base = f"{safe_server}/ingest/{safe_name}"
    cmd.extend([
        "-f",
        "hls",
        "-hls_time",
        "1",
        "-hls_list_size",
        "5",
        "-hls_flags",
        "delete_segments+independent_segments",
        "-method",
        "PUT",
        "-http_persistent",
        "0",
        "-hls_segment_filename",
        f"{base}/seg_%05d.ts",
        f"{base}/index.m3u8",
    ])
    return cmd


def send_camera_meta(
    server_url: str,
    camera_name: str,
    *,
    has_audio: bool,
    quality: str,
    timeout: float = 3.0,
) -> bool:
    """Publish camera metadata via HTTP PUT. Return True if the server accepted it."""
    safe_server = normalize_server_url(server_url)
    safe_name = sanitize_camera_name(camera_name)
    url = f"{safe_server}/ingest/{safe_name}/meta.json"
    payload = json.dumps({
        "name": safe_name,
        "has_audio": bool(has_audio),
        "quality": quality,
    }).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=payload,
        method="PUT",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def notify_camera_stopped(server_url: str, camera_name: str, timeout: float = 2.0) -> None:
    """Best-effort DELETE so the web UI drops the camera immediately on exit."""
    safe_server = normalize_server_url(server_url)
    safe_name = sanitize_camera_name(camera_name)
    url = f"{safe_server}/ingest/{safe_name}"
    req = urllib.request.Request(url, method="DELETE")
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            pass
    except (urllib.error.URLError, TimeoutError, OSError):
        pass


class StreamRunner:
    """Manage a background FFmpeg publisher with auto-reconnect and keep-awake."""

    def __init__(
        self,
        command: list[str],
        *,
        server_url: str,
        camera_name: str,
        has_audio: bool,
        quality: str,
        fallback_command: list[str] | None = None,
        auto_reconnect: bool = True,
        keep_awake: bool = True,
        on_log: Callable[[str], None] | None = None,
    ) -> None:
        self._command = command
        self._fallback_command = fallback_command
        self._server_url = normalize_server_url(server_url)
        self._camera_name = sanitize_camera_name(camera_name)
        self._has_audio = has_audio
        self._quality = quality
        self._auto_reconnect = auto_reconnect
        self._keep_awake_enabled = keep_awake
        self._on_log = on_log or (lambda line: print(line, flush=True))

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen[str] | None = None
        self._proc_lock = threading.Lock()
        self._keep_awake = KeepAwake()
        self._job = ChildProcessJob()

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.is_running:
            return
        self._stop_event.clear()
        if not self._job.active:
            self._job = ChildProcessJob()
        if self._keep_awake_enabled:
            self._keep_awake.enable()
        self._thread = threading.Thread(target=self._run_loop, name="ffmpeg-runner", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        with self._proc_lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
            except OSError:
                pass
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=timeout)
        self._job.close()
        self._keep_awake.disable()

    def _run_loop(self) -> None:
        attempt = 0
        waiting_notice_shown = False
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0

        while not self._stop_event.is_set():
            if not send_camera_meta(
                self._server_url,
                self._camera_name,
                has_audio=self._has_audio,
                quality=self._quality,
            ):
                if not waiting_notice_shown:
                    self._on_log(
                        f"Waiting for server at {self._server_url} "
                        "(make sure 'uv run server.py' is running)..."
                    )
                    waiting_notice_shown = True
                if not self._auto_reconnect:
                    break
                delay = _BACKOFF_SECONDS[min(attempt, len(_BACKOFF_SECONDS) - 1)]
                attempt += 1
                if self._stop_event.wait(delay):
                    break
                continue

            waiting_notice_shown = False
            started_at = time.monotonic()
            self._on_log(f"Streaming '{self._camera_name}' to {self._server_url} (Ctrl+C to stop)...")

            try:
                proc = subprocess.Popen(
                    self._command,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    creationflags=creationflags,
                )
            except OSError as exc:
                self._on_log(f"Failed to start ffmpeg: {exc}")
                break

            with self._proc_lock:
                self._proc = proc
            self._job.assign(proc)

            assert proc.stderr is not None
            for line in proc.stderr:
                cleaned = line.strip()
                if cleaned:
                    self._on_log(f"[ffmpeg] {cleaned}")

            return_code = proc.wait()
            with self._proc_lock:
                self._proc = None

            if self._stop_event.is_set():
                break

            ran_for = time.monotonic() - started_at
            if return_code != 0 and ran_for < 5.0 and self._fallback_command is not None:
                self._on_log("DirectShow capture mode rejected; falling back to camera default...")
                self._command = self._fallback_command
                self._fallback_command = None
                continue

            if ran_for > 20:
                attempt = 0

            if not self._auto_reconnect:
                self._on_log(f"FFmpeg exited with code {return_code}.")
                break

            delay = _BACKOFF_SECONDS[min(attempt, len(_BACKOFF_SECONDS) - 1)]
            attempt += 1
            self._on_log(f"Stream stopped (code {return_code}). Reconnecting in {delay}s...")
            if self._stop_event.wait(delay):
                break

        self._keep_awake.disable()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="camera.py",
        description="Stream your Windows webcam (and microphone) to HomeWatch.",
    )
    parser.add_argument(
        "--name",
        default=DEFAULT_CAMERA_NAME,
        help=f"Camera name shown on the website (default: {DEFAULT_CAMERA_NAME}).",
    )
    parser.add_argument(
        "--server",
        default=DEFAULT_SERVER,
        help=f"HomeWatch server URL (default: {DEFAULT_SERVER}).",
    )
    parser.add_argument("--video", default="", help="Webcam device name (defaults to first detected).")
    parser.add_argument("--audio", default="", help="Microphone device name (defaults to first detected).")
    parser.add_argument("--no-audio", action="store_true", help="Stream video only.")
    parser.add_argument(
        "--quality",
        choices=sorted(QUALITY_PRESETS.keys()),
        default="balanced",
        help="Video quality preset (default: balanced).",
    )
    parser.add_argument(
        "--resolution",
        default="",
        help="Output resolution: 360p, 480p, 720p, 1080p, or WIDTHxHEIGHT (e.g. 640x480).",
    )
    parser.add_argument(
        "--fps",
        type=int,
        default=None,
        help="Target framerate, 1-60 (overrides --quality preset).",
    )
    parser.add_argument(
        "--list-devices",
        action="store_true",
        help="List detected webcams and microphones and exit.",
    )
    parser.add_argument(
        "--test-pattern",
        action="store_true",
        help="Stream a synthetic test pattern + tone instead of a webcam.",
    )
    parser.add_argument("--no-reconnect", action="store_true", help="Exit if FFmpeg stops.")
    parser.add_argument("--no-keep-awake", action="store_true", help="Allow Windows to sleep.")
    return parser


def _print_devices() -> int:
    if not check_ffmpeg_available():
        print("ffmpeg not found on PATH. Install with: winget install Gyan.FFmpeg", file=sys.stderr)
        return 1
    videos, audios = list_devices()
    print("Video devices:")
    if videos:
        for dev in videos:
            print(f"  - {dev.name}")
            modes = list_video_modes(dev.name)
            if modes:
                best_fps_by_res: dict[tuple[int, int], float] = {}
                for mode in modes:
                    key = (mode.width, mode.height)
                    if mode.max_fps > best_fps_by_res.get(key, 0.0):
                        best_fps_by_res[key] = mode.max_fps
                summary = ", ".join(
                    f"{w}x{h} (up to {fps:.0f} fps)"
                    for (w, h), fps in sorted(best_fps_by_res.items(), key=lambda kv: kv[0][0] * kv[0][1])
                )
                print(f"      modes: {summary}")
    else:
        print("  (none found)")
    print("Audio devices:")
    if audios:
        for dev in audios:
            print(f"  - {dev.name}")
    else:
        print("  (none found)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.list_devices:
        return _print_devices()

    if not check_ffmpeg_available():
        print("ffmpeg not found on PATH. Install with: winget install Gyan.FFmpeg", file=sys.stderr)
        return 1

    preset = QUALITY_PRESETS[args.quality]
    try:
        target_resolution = (
            parse_resolution(args.resolution)
            if args.resolution.strip()
            else (int(preset["max_width"]), int(preset["height"]))
        )
        target_fps = parse_fps(args.fps) if args.fps is not None else int(preset["fps"])
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    camera_name = sanitize_camera_name(args.name)
    server_url = normalize_server_url(args.server)
    enable_audio = not args.no_audio
    video_dev = args.video.strip()
    audio_dev = args.audio.strip()

    if not args.test_pattern and (not video_dev or (enable_audio and not audio_dev)):
        videos, audios = list_devices()
        if not video_dev:
            if not videos:
                print(
                    "No webcam detected. Run 'uv run camera.py --list-devices' or try '--test-pattern'.",
                    file=sys.stderr,
                )
                return 1
            video_dev = videos[0].name
        if enable_audio and not audio_dev and audios:
            audio_dev = audios[0].name

    has_audio = enable_audio and (args.test_pattern or bool(audio_dev))
    capture_mode: CaptureMode | None = None
    fallback_cmd: list[str] | None = None

    if not args.test_pattern:
        modes = list_video_modes(video_dev)
        capture_mode = pick_capture_mode(modes, target_resolution[0], target_resolution[1], target_fps)

    cmd = build_ffmpeg_command(
        server_url=server_url,
        camera_name=camera_name,
        video_device=video_dev,
        audio_device=audio_dev,
        enable_audio=has_audio,
        quality=args.quality,
        resolution=target_resolution,
        fps=target_fps,
        capture_mode=capture_mode,
        test_pattern=args.test_pattern,
    )
    if capture_mode is not None:
        fallback_cmd = build_ffmpeg_command(
            server_url=server_url,
            camera_name=camera_name,
            video_device=video_dev,
            audio_device=audio_dev,
            enable_audio=has_audio,
            quality=args.quality,
            resolution=target_resolution,
            fps=target_fps,
            capture_mode=None,
            test_pattern=False,
        )

    print(f"Camera : {camera_name}")
    print(f"Server : {server_url}")
    print(
        f"Output : {target_resolution[0]}x{target_resolution[1]} @ {target_fps} fps "
        f"({args.quality}) | Audio: {'on' if has_audio else 'off'}"
    )
    if args.test_pattern:
        print("Source : synthetic test pattern")
    else:
        print(f"Video  : {video_dev}")
        if capture_mode is not None:
            print(
                f"Capture: {capture_mode.width}x{capture_mode.height} @ {capture_mode.fps_str} fps "
                f"({capture_mode.format_name})"
            )
        print(f"Mic    : {audio_dev or '(none)'}")

    stop_requested = False

    def _handle_sig(_signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGINT, _handle_sig)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_sig)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _handle_sig)

    runner = StreamRunner(
        cmd,
        fallback_command=fallback_cmd,
        server_url=server_url,
        camera_name=camera_name,
        has_audio=has_audio,
        quality=args.quality,
        auto_reconnect=not args.no_reconnect,
        keep_awake=not args.no_keep_awake,
    )

    runner.start()
    try:
        while runner.is_running and not stop_requested:
            time.sleep(0.25)
    finally:
        runner.stop()
        notify_camera_stopped(server_url, camera_name)
        print("Camera stopped.")
    return 0
