"""Per-camera person presence monitor, recorder, and periodic snapshotter."""

from __future__ import annotations

import queue
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import DetectionConfig
from .detector import PersonDetector, create_detector
from .events import EventStore, remux_ts_to_mp4
from .notifier import Notifier


def decode_segment_to_jpeg(ts_bytes: bytes) -> bytes | None:
    """Extract a single JPEG frame from an MPEG-TS segment using FFmpeg."""
    if not ts_bytes:
        return None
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
            input=ts_bytes,
            capture_output=True,
            timeout=5.0,
            check=False,
            creationflags=creationflags,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    return proc.stdout


def _default_clock() -> tuple[datetime, float]:
    return datetime.now().astimezone(), time.monotonic()


def _append_bytes(path: Path, data: bytes) -> int:
    with path.open("ab") as fh:
        fh.write(data)
    return path.stat().st_size


@dataclass
class _ActiveEvent:
    event_id: str
    event_dir: Path
    camera: str
    first_seen: datetime
    first_seen_mono: float
    last_seen: datetime
    last_seen_mono: float
    max_confidence: float
    raw_ts_path: Path
    mp4_path: Path
    recording_active: bool = True
    has_recording: bool = False
    raw_ts_bytes_written: int = 0
    raw_ts_size_at_last_seen: int = 0
    recording_duration_at_last_seen: float = 0.0
    last_periodic_snapshot_mono: float = 0.0
    snapshots: list[dict[str, Any]] = field(default_factory=list)
    snapshot_paths: list[Path] = field(default_factory=list)

    def to_metadata(self, status: str) -> dict[str, Any]:
        duration = max(1.0, round(self.last_seen_mono - self.first_seen_mono, 1))
        return {
            "id": self.event_id,
            "camera": self.camera,
            "status": status,
            "start_time": self.first_seen.isoformat(),
            "end_time": self.last_seen.isoformat(),
            "duration_seconds": duration,
            "recording_duration_seconds": round(self.recording_duration_at_last_seen, 1),
            "max_confidence": round(self.max_confidence, 3),
            "has_recording": self.has_recording,
            "snapshots": list(self.snapshots),
        }


@dataclass
class _PendingEvent:
    first_seen: datetime
    first_seen_mono: float
    last_seen: datetime
    last_seen_mono: float
    first_jpeg: bytes
    max_confidence: float
    hits: int
    segments: list[bytes]


class _CameraTracker:
    """State machine tracking person presence for a single camera."""

    def __init__(self, camera: str, monitor: PersonMonitor) -> None:
        self.camera = camera
        self._monitor = monitor
        self._cfg = monitor._cfg
        self._preroll: deque[bytes] = deque(maxlen=max(1, self._cfg.preroll_seconds))
        self.pending: _PendingEvent | None = None
        self.active: _ActiveEvent | None = None
        self.queue: queue.Queue[tuple[str, bytes] | None] = queue.Queue(maxsize=12)
        self.lock = threading.Lock()
        self.worker: threading.Thread | None = None

    def start(self) -> None:
        if self.worker is not None and self.worker.is_alive():
            return
        self.worker = threading.Thread(
            target=self._run, name=f"monitor-{self.camera}", daemon=True
        )
        self.worker.start()

    def _run(self) -> None:
        while True:
            item = self.queue.get()
            if item is None:
                break
            _seg_name, ts_bytes = item
            try:
                self.process_segment(ts_bytes)
            except Exception as exc:
                print(f"[monitor:{self.camera}] error: {exc}", flush=True)

    def process_segment(self, ts_bytes: bytes) -> None:
        with self.lock:
            now_wall, now_mono = self._monitor._clock()
            if not self._monitor.armed:
                self.pending = None
                if self.active is not None:
                    self._finalize_active_locked()
                self._preroll.append(ts_bytes)
                return

            detector = self._monitor._get_detector()
            if detector is None:
                self._preroll.append(ts_bytes)
                return

            jpeg = self._monitor._frame_decoder(ts_bytes)
            if jpeg is None:
                self._handle_no_detection_locked(ts_bytes, now_mono)
                self._preroll.append(ts_bytes)
                return

            detections = detector.detect(jpeg)
            if detections:
                max_conf = max(d.confidence for d in detections)
                self._handle_detection_locked(ts_bytes, jpeg, max_conf, now_wall, now_mono)
            else:
                self._handle_no_detection_locked(ts_bytes, now_mono)

            self._preroll.append(ts_bytes)

    def _handle_detection_locked(
        self,
        ts_bytes: bytes,
        jpeg: bytes,
        confidence: float,
        now_wall: datetime,
        now_mono: float,
    ) -> None:
        # Already tracking an active confirmed event
        if self.active is not None:
            act = self.active
            act.last_seen = now_wall
            act.last_seen_mono = now_mono
            act.max_confidence = max(act.max_confidence, confidence)

            if act.recording_active:
                act.raw_ts_bytes_written = _append_bytes(act.raw_ts_path, ts_bytes)
                act.raw_ts_size_at_last_seen = act.raw_ts_bytes_written
                elapsed = max(0.0, now_mono - act.first_seen_mono)
                act.recording_duration_at_last_seen = min(elapsed, self._cfg.max_recording_seconds)
                if elapsed >= self._cfg.max_recording_seconds:
                    self._cap_recording_locked(act, now_mono)
            else:
                if (now_mono - act.last_periodic_snapshot_mono) >= self._cfg.periodic_snapshot_interval_seconds:
                    self._save_snapshot_locked(act, jpeg, now_wall, kind="periodic")
                    act.last_periodic_snapshot_mono = now_mono
                    self._monitor._store.write_metadata(act.event_dir, act.to_metadata("monitoring"))
            return

        # Handle confirmation phase
        if self._cfg.confirm_frames <= 1:
            segments = list(self._preroll) + [ts_bytes]
            self._start_active_locked(
                first_seen=now_wall,
                first_seen_mono=now_mono,
                last_seen=now_wall,
                last_seen_mono=now_mono,
                first_jpeg=jpeg,
                max_confidence=confidence,
                segments=segments,
            )
            return

        if self.pending is None:
            segments = list(self._preroll) + [ts_bytes]
            self.pending = _PendingEvent(
                first_seen=now_wall,
                first_seen_mono=now_mono,
                last_seen=now_wall,
                last_seen_mono=now_mono,
                first_jpeg=jpeg,
                max_confidence=confidence,
                hits=1,
                segments=segments,
            )
            return

        pend = self.pending
        pend.segments.append(ts_bytes)
        pend.hits += 1
        pend.last_seen = now_wall
        pend.last_seen_mono = now_mono
        pend.max_confidence = max(pend.max_confidence, confidence)
        if pend.hits >= self._cfg.confirm_frames:
            self.pending = None
            self._start_active_locked(
                first_seen=pend.first_seen,
                first_seen_mono=pend.first_seen_mono,
                last_seen=pend.last_seen,
                last_seen_mono=pend.last_seen_mono,
                first_jpeg=pend.first_jpeg,
                max_confidence=pend.max_confidence,
                segments=pend.segments,
            )

    def _handle_no_detection_locked(self, ts_bytes: bytes, now_mono: float) -> None:
        if self.pending is not None:
            confirm_window = max(3.0, self._cfg.confirm_frames * 2.0)
            self.pending.segments.append(ts_bytes)
            if (now_mono - self.pending.first_seen_mono) >= confirm_window:
                self.pending = None

        if self.active is not None:
            act = self.active
            if act.recording_active:
                act.raw_ts_bytes_written = _append_bytes(act.raw_ts_path, ts_bytes)
                elapsed = max(0.0, now_mono - act.first_seen_mono)
                if elapsed >= self._cfg.max_recording_seconds:
                    self._cap_recording_locked(act, now_mono)
            if (now_mono - act.last_seen_mono) >= self._cfg.absence_timeout_seconds:
                self._finalize_active_locked()

    def _start_active_locked(
        self,
        *,
        first_seen: datetime,
        first_seen_mono: float,
        last_seen: datetime,
        last_seen_mono: float,
        first_jpeg: bytes,
        max_confidence: float,
        segments: list[bytes],
    ) -> None:
        event_id, event_dir = self._monitor._store.create_event_dir(self.camera, first_seen)
        raw_ts_path = event_dir / "raw.ts"
        mp4_path = event_dir / "recording.mp4"

        raw_data = b"".join(segments)
        raw_ts_path.write_bytes(raw_data)
        raw_size = len(raw_data)

        elapsed = max(0.0, last_seen_mono - first_seen_mono)
        act = _ActiveEvent(
            event_id=event_id,
            event_dir=event_dir,
            camera=self.camera,
            first_seen=first_seen,
            first_seen_mono=first_seen_mono,
            last_seen=last_seen,
            last_seen_mono=last_seen_mono,
            max_confidence=max_confidence,
            raw_ts_path=raw_ts_path,
            mp4_path=mp4_path,
            raw_ts_bytes_written=raw_size,
            raw_ts_size_at_last_seen=raw_size,
            recording_duration_at_last_seen=min(elapsed, self._cfg.max_recording_seconds),
            last_periodic_snapshot_mono=last_seen_mono,
        )
        initial_path = self._save_snapshot_locked(act, first_jpeg, first_seen, kind="initial")
        self.active = act

        meta = act.to_metadata("recording")
        self._monitor._store.write_metadata(event_dir, meta)
        print(f"[monitor] Person detected on '{self.camera}' (event {event_id})", flush=True)
        self._monitor._notifier.notify_person_detected(meta, initial_path)

    def _save_snapshot_locked(
        self,
        act: _ActiveEvent,
        jpeg: bytes,
        timestamp: datetime,
        *,
        kind: str,
    ) -> Path:
        idx = len(act.snapshots)
        filename = f"{idx:03d}_{kind}.jpg"
        snap_path = act.event_dir / "snapshots" / filename
        snap_path.write_bytes(jpeg)
        act.snapshots.append({
            "filename": filename,
            "timestamp": timestamp.isoformat(),
            "kind": kind,
        })
        act.snapshot_paths.append(snap_path)
        return snap_path

    def _cap_recording_locked(self, act: _ActiveEvent, now_mono: float) -> None:
        if not act.recording_active:
            return
        act.recording_active = False
        act.recording_duration_at_last_seen = round(self._cfg.max_recording_seconds, 1)
        act.last_periodic_snapshot_mono = now_mono
        ok = remux_ts_to_mp4(act.raw_ts_path, act.mp4_path)
        act.has_recording = ok
        try:
            if act.raw_ts_path.exists():
                act.raw_ts_path.unlink()
        except OSError:
            pass
        self._monitor._store.write_metadata(act.event_dir, act.to_metadata("monitoring"))

    def _finalize_active_locked(self) -> None:
        act = self.active
        if act is None:
            return
        self.active = None

        if act.recording_active:
            act.recording_active = False
            try:
                if act.raw_ts_path.is_file() and 0 < act.raw_ts_size_at_last_seen < act.raw_ts_path.stat().st_size:
                    with act.raw_ts_path.open("r+b") as fh:
                        fh.truncate(act.raw_ts_size_at_last_seen)
            except OSError:
                pass
            ok = remux_ts_to_mp4(act.raw_ts_path, act.mp4_path)
            act.has_recording = ok
            try:
                if act.raw_ts_path.exists():
                    act.raw_ts_path.unlink()
            except OSError:
                pass

        meta = act.to_metadata("completed")
        self._monitor._store.write_metadata(act.event_dir, meta)
        print(
            f"[monitor] Event completed on '{self.camera}' ({meta['duration_seconds']:.0f}s, "
            f"{len(act.snapshot_paths)} snapshots)",
            flush=True,
        )
        active_ids = self._monitor.active_event_ids()
        self._monitor._store.prune(active_event_ids=active_ids)
        self._monitor._notifier.notify_event_completed(meta, list(act.snapshot_paths))

    def finalize_if_stale(self, now_mono: float) -> None:
        with self.lock:
            if self.active is not None and (now_mono - self.active.last_seen_mono) >= self._cfg.absence_timeout_seconds:
                self._finalize_active_locked()

    def force_finalize(self) -> None:
        with self.lock:
            self.pending = None
            if self.active is not None:
                self._finalize_active_locked()


class PersonMonitor:
    """Coordinates per-camera person detection, event recording, and notifications."""

    def __init__(
        self,
        detection_cfg: DetectionConfig,
        event_store: EventStore,
        notifier: Notifier,
        *,
        detector: PersonDetector | None = None,
        frame_decoder: Callable[[bytes], bytes | None] = decode_segment_to_jpeg,
        clock_fn: Callable[[], tuple[datetime, float]] = _default_clock,
    ) -> None:
        self._cfg = detection_cfg
        self._store = event_store
        self._notifier = notifier
        self._detector = detector
        self._detector_error: str | None = None
        self._detector_lock = threading.Lock()
        self._frame_decoder = frame_decoder
        self._clock = clock_fn

        self._armed = bool(detection_cfg.enabled and detection_cfg.armed_on_start)
        self._trackers_lock = threading.Lock()
        self._trackers: dict[str, _CameraTracker] = {}
        self._stop_event = threading.Event()
        self._sweep_thread: threading.Thread | None = None
        self._init_thread: threading.Thread | None = None

    @property
    def enabled(self) -> bool:
        return self._cfg.enabled

    @property
    def armed(self) -> bool:
        return self._cfg.enabled and self._armed

    def set_armed(self, armed: bool) -> bool:
        if not self._cfg.enabled:
            self._armed = False
            return False
        self._armed = bool(armed)
        if not self._armed:
            with self._trackers_lock:
                trackers = list(self._trackers.values())
            for tracker in trackers:
                tracker.force_finalize()
        return self._armed

    def update_config(self, detection_cfg: DetectionConfig) -> None:
        """Hot-reload detection settings without restarting the server."""
        old_cfg = self._cfg
        model_changed = (
            old_cfg.backend != detection_cfg.backend
            or old_cfg.model_path != detection_cfg.model_path
            or old_cfg.model_url != detection_cfg.model_url
        )
        self._cfg = detection_cfg

        with self._trackers_lock:
            trackers = list(self._trackers.values())
        new_maxlen = max(1, detection_cfg.preroll_seconds)
        for tracker in trackers:
            with tracker.lock:
                tracker._cfg = detection_cfg
                if tracker._preroll.maxlen != new_maxlen:
                    tracker._preroll = deque(tracker._preroll, maxlen=new_maxlen)

        if not detection_cfg.enabled:
            self._armed = False
            for tracker in trackers:
                tracker.force_finalize()
            return

        if not old_cfg.enabled:
            self._armed = detection_cfg.armed_on_start
            self.start()
            return

        with self._detector_lock:
            det = self._detector
            det_err = self._detector_error
        if model_changed or (det is None and det_err is not None):
            self._init_thread = threading.Thread(
                target=self._init_detector_bg, name="detector-reload", daemon=True
            )
            self._init_thread.start()
        elif det is not None and hasattr(det, "_confidence"):
            det._confidence = detection_cfg.confidence

    def _get_detector(self) -> PersonDetector | None:
        with self._detector_lock:
            return self._detector

    def _init_detector_bg(self) -> None:
        try:
            detector = create_detector(self._cfg)
            with self._detector_lock:
                self._detector = detector
                self._detector_error = None
            print(f"[monitor] Detector ready ({detector.name})", flush=True)
        except Exception as exc:
            with self._detector_lock:
                self._detector_error = str(exc)
            print(f"[monitor] Detector unavailable: {exc}", flush=True)

    def start(self) -> None:
        if not self._cfg.enabled:
            return
        self._stop_event.clear()
        with self._detector_lock:
            has_detector = self._detector is not None
        if not has_detector and (self._init_thread is None or not self._init_thread.is_alive()):
            self._init_thread = threading.Thread(
                target=self._init_detector_bg, name="detector-init", daemon=True
            )
            self._init_thread.start()
        if self._sweep_thread is None or not self._sweep_thread.is_alive():
            self._sweep_thread = threading.Thread(
                target=self._sweep_loop, name="monitor-sweep", daemon=True
            )
            self._sweep_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        with self._trackers_lock:
            trackers = list(self._trackers.values())
            self._trackers.clear()
        for tracker in trackers:
            try:
                tracker.queue.put_nowait(None)
            except queue.Full:
                pass
            if tracker.worker is not None:
                tracker.worker.join(timeout=2.0)
            tracker.force_finalize()
        if self._sweep_thread is not None:
            self._sweep_thread.join(timeout=2.0)

    def _sweep_loop(self) -> None:
        while not self._stop_event.wait(2.0):
            _wall, now_mono = self._clock()
            with self._trackers_lock:
                trackers = list(self._trackers.values())
            for tracker in trackers:
                tracker.finalize_if_stale(now_mono)

    def _get_or_create_tracker(self, camera: str) -> _CameraTracker:
        with self._trackers_lock:
            tracker = self._trackers.get(camera)
            if tracker is None:
                tracker = _CameraTracker(camera, self)
                self._trackers[camera] = tracker
            return tracker

    def on_segment(self, camera: str, seg_name: str, ts_bytes: bytes) -> None:
        """Queue an incoming HLS segment for asynchronous person detection."""
        if not self._cfg.enabled:
            return
        tracker = self._get_or_create_tracker(camera)
        tracker.start()
        try:
            tracker.queue.put_nowait((seg_name, ts_bytes))
        except queue.Full:
            # Drop oldest queued segment if inference lags behind real time.
            try:
                tracker.queue.get_nowait()
            except queue.Empty:
                pass
            try:
                tracker.queue.put_nowait((seg_name, ts_bytes))
            except queue.Full:
                pass

    def process_segment_sync(self, camera: str, ts_bytes: bytes) -> None:
        """Process a segment synchronously (used by unit tests)."""
        if not self._cfg.enabled:
            return
        tracker = self._get_or_create_tracker(camera)
        tracker.process_segment(ts_bytes)

    def on_camera_removed(self, camera: str) -> None:
        with self._trackers_lock:
            tracker = self._trackers.pop(camera, None)
        if tracker is not None:
            try:
                tracker.queue.put_nowait(None)
            except queue.Full:
                pass
            if tracker.worker is not None and tracker.worker is not threading.current_thread():
                tracker.worker.join(timeout=2.0)
            tracker.force_finalize()

    def active_event_ids(self) -> set[str]:
        with self._trackers_lock:
            trackers = list(self._trackers.values())
        ids: set[str] = set()
        for tracker in trackers:
            if tracker.active is not None:
                ids.add(tracker.active.event_id)
        return ids

    def status(self) -> dict[str, Any]:
        with self._detector_lock:
            det_name = self._detector.name if self._detector is not None else None
            det_err = self._detector_error
        with self._trackers_lock:
            active_list = [
                {"event_id": t.active.event_id, "camera": t.camera}
                for t in self._trackers.values()
                if t.active is not None
            ]
        return {
            "enabled": self._cfg.enabled,
            "armed": self.armed,
            "detector_name": det_name,
            "detector_error": det_err,
            "active_events": active_list,
        }
