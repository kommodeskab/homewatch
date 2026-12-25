"""Event storage, lossless MP4 remuxing, and configurable retention pruning."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .config import StorageConfig

_EVENT_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{4,96}$")
_SNAPSHOT_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+\.jpg$")


def validate_event_id(event_id: str) -> str:
    """Validate an event directory identifier."""
    if not _EVENT_ID_RE.match(event_id):
        raise ValueError(f"Invalid event id: {event_id!r}")
    return event_id


def validate_snapshot_name(filename: str) -> str:
    """Validate a snapshot JPEG filename."""
    if not _SNAPSHOT_NAME_RE.match(filename):
        raise ValueError(f"Invalid snapshot filename: {filename!r}")
    return filename


def remux_ts_to_mp4(raw_ts_path: Path, out_mp4_path: Path, timeout: float = 30.0) -> bool:
    """Losslessly remux concatenated MPEG-TS segments into a seekable MP4."""
    if not raw_ts_path.is_file() or raw_ts_path.stat().st_size == 0:
        return False

    tmp_mp4 = out_mp4_path.with_suffix(".tmp.mp4")
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    try:
        proc = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(raw_ts_path),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(tmp_mp4),
            ],
            capture_output=True,
            timeout=timeout,
            check=False,
            creationflags=creationflags,
        )
        if proc.returncode != 0 or not tmp_mp4.is_file() or tmp_mp4.stat().st_size == 0:
            if tmp_mp4.exists():
                tmp_mp4.unlink()
            return False
        os.replace(tmp_mp4, out_mp4_path)
        return True
    except (OSError, subprocess.SubprocessError):
        try:
            if tmp_mp4.exists():
                tmp_mp4.unlink()
        except OSError:
            pass
        return False


def _dir_size_bytes(directory: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(directory):
        for fname in files:
            try:
                total += (Path(root) / fname).stat().st_size
            except OSError:
                continue
    return total


def _parse_iso_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _event_sort_timestamp(event_dir: Path, meta: dict[str, Any] | None) -> datetime:
    if meta:
        dt = _parse_iso_datetime(meta.get("end_time")) or _parse_iso_datetime(meta.get("start_time"))
        if dt is not None:
            return dt
    try:
        mtime = event_dir.stat().st_mtime
    except OSError:
        return datetime.min
    return datetime.fromtimestamp(mtime).astimezone()


class EventStore:
    """Thread-safe disk store for saved person-detection events."""

    def __init__(self, storage_cfg: StorageConfig | None = None, *, events_dir: Path | None = None) -> None:
        self._cfg = storage_cfg if storage_cfg is not None else StorageConfig()
        self.events_dir = (events_dir if events_dir is not None else Path(self._cfg.events_dir)).resolve()
        self._lock = threading.Lock()
        self.events_dir.mkdir(parents=True, exist_ok=True)

    @property
    def storage_config(self) -> StorageConfig:
        with self._lock:
            return self._cfg

    def update_config(self, storage_cfg: StorageConfig) -> None:
        """Hot-reload storage settings and ensure the target events directory exists."""
        with self._lock:
            self._cfg = storage_cfg
            self.events_dir = Path(storage_cfg.events_dir).resolve()
            self.events_dir.mkdir(parents=True, exist_ok=True)

    def _safe_event_dir(self, event_id: str) -> Path:
        safe_id = validate_event_id(event_id)
        candidate = (self.events_dir / safe_id).resolve()
        candidate.relative_to(self.events_dir)
        return candidate

    def create_event_dir(self, camera: str, started_at: datetime) -> tuple[str, Path]:
        safe_cam = re.sub(r"[^a-zA-Z0-9_-]", "-", camera).strip("-") or "webcam"
        stamp = started_at.strftime("%Y%m%d_%H%M%S")
        suffix = secrets.token_hex(3)
        event_id = f"{stamp}_{safe_cam}_{suffix}"
        with self._lock:
            event_dir = self.events_dir / event_id
            (event_dir / "snapshots").mkdir(parents=True, exist_ok=True)
        return event_id, event_dir

    def write_metadata(self, event_dir: Path, metadata: dict[str, Any]) -> None:
        meta_path = event_dir / "event.json"
        tmp_path = event_dir / "event.json.tmp"
        payload = json.dumps(metadata, indent=2).encode("utf-8")
        with self._lock:
            event_dir.mkdir(parents=True, exist_ok=True)
            tmp_path.write_bytes(payload)
            os.replace(tmp_path, meta_path)

    def _read_metadata(self, event_dir: Path) -> dict[str, Any] | None:
        meta_path = event_dir / "event.json"
        if not meta_path.is_file():
            return None
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def _enrich(self, meta: dict[str, Any], event_dir: Path) -> dict[str, Any]:
        event_id = str(meta.get("id") or event_dir.name)
        enriched = dict(meta)
        enriched["id"] = event_id
        has_recording = bool(enriched.get("has_recording")) and (event_dir / "recording.mp4").is_file()
        enriched["has_recording"] = has_recording
        enriched["recording_url"] = f"/api/events/{event_id}/recording.mp4" if has_recording else None

        snaps_out: list[dict[str, Any]] = []
        raw_snaps = enriched.get("snapshots") or []
        if isinstance(raw_snaps, list):
            for snap in raw_snaps:
                if not isinstance(snap, dict):
                    continue
                fname = str(snap.get("filename") or "")
                if not fname:
                    continue
                item = dict(snap)
                item["url"] = f"/api/events/{event_id}/snapshots/{fname}"
                snaps_out.append(item)
        enriched["snapshots"] = snaps_out
        enriched["thumbnail_url"] = snaps_out[0]["url"] if snaps_out else None
        enriched["size_bytes"] = _dir_size_bytes(event_dir)
        return enriched

    def list_events(self, *, camera: str | None = None) -> list[dict[str, Any]]:
        if not self.events_dir.is_dir():
            return []
        events: list[dict[str, Any]] = []
        with self._lock:
            for entry in self.events_dir.iterdir():
                if not entry.is_dir():
                    continue
                meta = self._read_metadata(entry)
                if meta is None:
                    continue
                if camera and meta.get("camera") != camera:
                    continue
                events.append(self._enrich(meta, entry))
        events.sort(key=lambda e: str(e.get("start_time") or ""), reverse=True)
        return events

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        event_dir = self._safe_event_dir(event_id)
        with self._lock:
            if not event_dir.is_dir():
                return None
            meta = self._read_metadata(event_dir)
            if meta is None:
                return None
            return self._enrich(meta, event_dir)

    def get_recording_path(self, event_id: str) -> Path | None:
        event_dir = self._safe_event_dir(event_id)
        rec = event_dir / "recording.mp4"
        return rec if rec.is_file() else None

    def get_snapshot_path(self, event_id: str, filename: str) -> Path | None:
        event_dir = self._safe_event_dir(event_id)
        safe_file = validate_snapshot_name(filename)
        snaps_dir = (event_dir / "snapshots").resolve()
        candidate = (snaps_dir / safe_file).resolve()
        candidate.relative_to(snaps_dir)
        return candidate if candidate.is_file() else None

    def delete_event(self, event_id: str) -> bool:
        event_dir = self._safe_event_dir(event_id)
        with self._lock:
            if not event_dir.is_dir():
                return False
            shutil.rmtree(event_dir, ignore_errors=False)
            return True

    def delete_events(
        self,
        event_ids: list[str] | None = None,
        *,
        active_event_ids: set[str] | None = None,
        camera: str | None = None,
    ) -> dict[str, int]:
        """Delete selected events (or all events if event_ids is None), skipping active ones."""
        protected = active_event_ids or set()
        deleted = 0
        skipped_active = 0

        if event_ids is not None:
            safe_dirs: list[tuple[str, Path]] = []
            seen: set[str] = set()
            for raw_id in event_ids:
                safe_id = validate_event_id(raw_id)
                if safe_id in seen:
                    continue
                seen.add(safe_id)
                safe_dirs.append((safe_id, self._safe_event_dir(safe_id)))

            with self._lock:
                for safe_id, event_dir in safe_dirs:
                    if safe_id in protected:
                        skipped_active += 1
                        continue
                    if event_dir.is_dir():
                        shutil.rmtree(event_dir, ignore_errors=True)
                        if not event_dir.exists():
                            deleted += 1
            return {"deleted": deleted, "skipped_active": skipped_active}

        with self._lock:
            if not self.events_dir.is_dir():
                return {"deleted": 0, "skipped_active": 0}
            for entry in list(self.events_dir.iterdir()):
                if not entry.is_dir():
                    continue
                if camera:
                    meta = self._read_metadata(entry)
                    if not meta or meta.get("camera") != camera:
                        continue
                if entry.name in protected:
                    skipped_active += 1
                    continue
                shutil.rmtree(entry, ignore_errors=True)
                if not entry.exists():
                    deleted += 1

        return {"deleted": deleted, "skipped_active": skipped_active}

    def storage_stats(self) -> dict[str, Any]:
        total_bytes = 0
        event_count = 0
        with self._lock:
            if self.events_dir.is_dir():
                for entry in self.events_dir.iterdir():
                    if not entry.is_dir():
                        continue
                    event_count += 1
                    total_bytes += _dir_size_bytes(entry)
        return {
            "total_bytes": total_bytes,
            "event_count": event_count,
            "retention_mode": self._cfg.retention_mode,
            "max_storage_gb": self._cfg.max_storage_gb,
            "max_age_days": self._cfg.max_age_days,
        }

    def prune(
        self,
        *,
        active_event_ids: set[str] | None = None,
        now: datetime | None = None,
    ) -> int:
        """Delete old completed events according to storage.retention_mode."""
        mode = self._cfg.retention_mode
        if mode == "none":
            return 0

        protected = active_event_ids or set()
        current_time = now if now is not None else datetime.now().astimezone()
        deleted = 0

        with self._lock:
            if not self.events_dir.is_dir():
                return 0

            entries: list[tuple[datetime, str, Path, int]] = []
            for entry in self.events_dir.iterdir():
                if not entry.is_dir():
                    continue
                meta = self._read_metadata(entry)
                ts = _event_sort_timestamp(entry, meta)
                size = _dir_size_bytes(entry)
                entries.append((ts, entry.name, entry, size))

            # Oldest first
            entries.sort(key=lambda item: item[0])

            remaining: list[tuple[datetime, str, Path, int]] = []
            if mode in ("age", "both"):
                cutoff = current_time - timedelta(days=self._cfg.max_age_days)
                for item in entries:
                    ts, name, path, _size = item
                    if name in protected:
                        remaining.append(item)
                        continue
                    if ts.tzinfo is None and cutoff.tzinfo is not None:
                        ts = ts.replace(tzinfo=cutoff.tzinfo)
                    elif ts.tzinfo is not None and cutoff.tzinfo is None:
                        cutoff_cmp = cutoff.replace(tzinfo=ts.tzinfo)
                    else:
                        cutoff_cmp = cutoff
                    if ts < cutoff_cmp:
                        shutil.rmtree(path, ignore_errors=True)
                        deleted += 1
                    else:
                        remaining.append(item)
            else:
                remaining = entries

            if mode in ("size", "both"):
                cap_bytes = int(self._cfg.max_storage_gb * (1024**3))
                total_bytes = sum(item[3] for item in remaining)
                for _ts, name, path, size in remaining:
                    if total_bytes <= cap_bytes:
                        break
                    if name in protected:
                        continue
                    shutil.rmtree(path, ignore_errors=True)
                    total_bytes -= size
                    deleted += 1

        return deleted
