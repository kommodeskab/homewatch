"""Windows DirectShow webcam and microphone discovery via FFmpeg."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from dataclasses import dataclass

_MODERN_DSHOW_RE = re.compile(r'"([^"]+)"\s+\((video|audio|none)\)\s*$', re.IGNORECASE)
_ALT_NAME_RE = re.compile(r'Alternative name\s+"([^"]+)"', re.IGNORECASE)
_LEGACY_DEVICE_RE = re.compile(r'\]\s+"([^"]+)"\s*$')
_DSHOW_OPTION_RE = re.compile(
    r"(vcodec|pixel_format)=([a-zA-Z0-9_]+)\s+"
    r"min\s+s=(\d+)x(\d+)\s+fps=([0-9.]+)\s+"
    r"max\s+s=(\d+)x(\d+)\s+fps=([0-9.]+)",
    re.IGNORECASE,
)

_AUDIO_CATEGORY_GUID = "{33d9a762-"
_VIDEO_CATEGORY_GUID = "{65e8773d-"


@dataclass(frozen=True)
class DeviceInfo:
    name: str
    kind: str  # "video" or "audio"
    alternative_name: str | None = None


@dataclass(frozen=True)
class VideoMode:
    format_kind: str  # "vcodec" or "pixel_format"
    format_name: str
    width: int
    height: int
    min_fps: float
    max_fps: float


@dataclass(frozen=True)
class CaptureMode:
    format_kind: str  # "vcodec" or "pixel_format"
    format_name: str
    width: int
    height: int
    fps: float

    @property
    def fps_str(self) -> str:
        rounded = round(self.fps)
        if abs(self.fps - rounded) < 0.05:
            return str(int(rounded))
        return f"{self.fps:.2f}"


def check_ffmpeg_available() -> str | None:
    """Return path to ffmpeg executable if found on PATH."""
    return shutil.which("ffmpeg")


def parse_dshow_devices(stderr_text: str) -> tuple[list[DeviceInfo], list[DeviceInfo]]:
    """Parse FFmpeg DirectShow `-list_devices true` output.

    Supports modern `(video)`/`(audio)` tags, Windows ARM64 Qualcomm drivers
    that report `(none)` with a category GUID in `Alternative name`, and
    legacy section-header formats.
    """
    video_devices: list[DeviceInfo] = []
    audio_devices: list[DeviceInfo] = []
    seen_video: set[str] = set()
    seen_audio: set[str] = set()

    phase = "video"
    last_device: DeviceInfo | None = None

    def _lists(kind: str) -> tuple[list[DeviceInfo], set[str]]:
        if kind == "audio":
            return audio_devices, seen_audio
        return video_devices, seen_video

    def _add(name: str, kind: str) -> DeviceInfo | None:
        cleaned = name.strip()
        if not cleaned or cleaned.lower() in {"dummy", "none"}:
            return None
        target_list, seen = _lists(kind)
        if cleaned in seen:
            return None
        seen.add(cleaned)
        info = DeviceInfo(name=cleaned, kind=kind)
        target_list.append(info)
        return info

    def _attach_alt(alt_name: str) -> None:
        nonlocal last_device
        if last_device is None:
            return

        alt_clean = alt_name.strip()
        alt_lower = alt_clean.lower()
        desired_kind = last_device.kind
        if _AUDIO_CATEGORY_GUID in alt_lower:
            desired_kind = "audio"
        elif _VIDEO_CATEGORY_GUID in alt_lower:
            desired_kind = "video"

        old_list, old_seen = _lists(last_device.kind)
        updated = DeviceInfo(
            name=last_device.name,
            kind=desired_kind,
            alternative_name=alt_clean,
        )

        if desired_kind == last_device.kind:
            for idx in range(len(old_list) - 1, -1, -1):
                if old_list[idx] == last_device:
                    old_list[idx] = updated
                    last_device = updated
                    break
            return

        # Reclassify device based on its DirectShow category GUID.
        for idx in range(len(old_list) - 1, -1, -1):
            if old_list[idx] == last_device:
                del old_list[idx]
                old_seen.discard(last_device.name)
                break

        new_list, new_seen = _lists(desired_kind)
        if updated.name not in new_seen:
            new_seen.add(updated.name)
            new_list.append(updated)
        last_device = updated

    for raw_line in stderr_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        alt_match = _ALT_NAME_RE.search(line)
        if alt_match:
            _attach_alt(alt_match.group(1))
            continue

        lower = line.lower()
        if "directshow video devices" in lower:
            phase = "video"
            continue
        if "directshow audio devices" in lower:
            phase = "audio"
            continue
        if "could not enumerate audio" in lower:
            phase = "audio"
            continue
        if "could not enumerate" in lower:
            continue

        modern_match = _MODERN_DSHOW_RE.search(line)
        if modern_match:
            raw_kind = modern_match.group(2).lower()
            if raw_kind in ("video", "audio"):
                kind = raw_kind
                phase = raw_kind
            else:
                kind = phase
            info = _add(modern_match.group(1), kind)
            if info is not None:
                last_device = info
            continue

        legacy_match = _LEGACY_DEVICE_RE.search(line)
        if legacy_match:
            info = _add(legacy_match.group(1), phase)
            if info is not None:
                last_device = info

    return video_devices, audio_devices


def list_devices() -> tuple[list[DeviceInfo], list[DeviceInfo]]:
    """Discover available DirectShow webcams and microphones via FFmpeg."""
    ffmpeg = check_ffmpeg_available()
    if not ffmpeg:
        return [], []

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
            creationflags=creationflags,
        )
        return parse_dshow_devices(proc.stderr or "")
    except (OSError, subprocess.SubprocessError):
        return [], []


def parse_dshow_options(stderr_text: str) -> list[VideoMode]:
    """Parse FFmpeg DirectShow `-list_options true` output into VideoMode entries."""
    modes: list[VideoMode] = []
    seen: set[VideoMode] = set()
    for match in _DSHOW_OPTION_RE.finditer(stderr_text):
        mode = VideoMode(
            format_kind=match.group(1).lower(),
            format_name=match.group(2).lower(),
            width=int(match.group(6)),
            height=int(match.group(7)),
            min_fps=float(match.group(5)),
            max_fps=float(match.group(8)),
        )
        if mode not in seen:
            seen.add(mode)
            modes.append(mode)
    return modes


def list_video_modes(video_device: str) -> list[VideoMode]:
    """Query supported DirectShow capture modes for a webcam via FFmpeg."""
    ffmpeg = check_ffmpeg_available()
    if not ffmpeg or not video_device:
        return []

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-list_options", "true", "-f", "dshow", "-i", f"video={video_device}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
            creationflags=creationflags,
        )
        return parse_dshow_options(proc.stderr or "")
    except (OSError, subprocess.SubprocessError):
        return []


def pick_capture_mode(
    modes: list[VideoMode],
    target_width: int,
    target_height: int,
    target_fps: int,
) -> CaptureMode | None:
    """Choose the best hardware capture mode for the requested resolution and FPS."""
    if not modes:
        return None

    target_area = target_width * target_height

    def _score(mode: VideoMode) -> tuple[int, float, int, int, int]:
        meets_fps = mode.max_fps + 0.5 >= target_fps
        covers_res = mode.width >= target_width and mode.height >= target_height
        mode_area = mode.width * mode.height
        return (
            0 if meets_fps else 1,
            0.0 if meets_fps else -mode.max_fps,
            0 if covers_res else 1,
            abs(mode_area - target_area),
            0 if mode.format_kind == "pixel_format" else 1,
        )

    best = min(modes, key=_score)
    if best.min_fps <= target_fps <= best.max_fps:
        chosen_fps = float(target_fps)
    elif target_fps > best.max_fps:
        chosen_fps = best.max_fps
    else:
        chosen_fps = best.min_fps

    return CaptureMode(
        format_kind=best.format_kind,
        format_name=best.format_name,
        width=best.width,
        height=best.height,
        fps=chosen_fps,
    )
