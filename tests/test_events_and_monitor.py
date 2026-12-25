"""Tests for config, YOLO ONNX decoding, notifier, EventStore, PersonMonitor, and Events API."""

from __future__ import annotations

import http.client
import json
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

from homewatch.config import (
    AppConfig,
    DetectionConfig,
    EmailConfig,
    NotificationsConfig,
    NtfyConfig,
    StorageConfig,
    load_config,
    parse_config_dict,
    redact_config,
    save_config,
)
from homewatch.detector import Detection, decode_yolo_output
from homewatch.events import EventStore, validate_event_id, validate_snapshot_name
from homewatch.monitor import PersonMonitor
from homewatch.notifier import Notifier, select_evenly_spaced
from homewatch.server import HomeWatchServer


def _make_sample_ts(duration_sec: float = 1.0) -> bytes:
    """Generate a real tiny MPEG-TS segment using FFmpeg for remux verification."""
    proc = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c=blue:s=160x120:r=10:d={duration_sec}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=48000:duration={duration_sec}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-f",
            "mpegts",
            "pipe:1",
        ],
        capture_output=True,
        timeout=15,
        check=True,
    )
    return proc.stdout


class FakeClock:
    def __init__(self, start_dt: datetime) -> None:
        self.wall = start_dt
        self.mono = 100.0

    def advance(self, seconds: float) -> None:
        self.wall += timedelta(seconds=seconds)
        self.mono += seconds

    def __call__(self) -> tuple[datetime, float]:
        return self.wall, self.mono


class ScriptedDetector:
    name = "scripted:test"

    def __init__(self) -> None:
        self.has_person = False
        self.confidence = 0.88

    def detect(self, _jpeg_bytes: bytes) -> list[Detection]:
        if self.has_person:
            return [Detection(10, 10, 100, 100, self.confidence)]
        return []


class ConfigTests(unittest.TestCase):
    def test_load_defaults_and_partial_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.json"
            defaults = load_config(missing)
            self.assertTrue(defaults.detection.enabled)
            self.assertTrue(defaults.detection.armed_on_start)
            self.assertEqual(defaults.storage.retention_mode, "size")
            self.assertEqual(defaults.storage.max_storage_gb, 5.0)
            self.assertEqual(defaults.storage.max_age_days, 7.0)

            cfg_file = Path(tmp) / "config.json"
            cfg_file.write_text(
                json.dumps({
                    "public_url": "http://100.86.118.11:8080/",
                    "detection": {"confidence": 0.6, "confirm_frames": 3},
                    "storage": {"retention_mode": "age", "max_age_days": 14},
                    "notifications": {"ntfy": {"enabled": True, "topic_url": "https://ntfy.sh/abc/"}},
                }),
                encoding="utf-8",
            )
            loaded = load_config(cfg_file)
            self.assertEqual(loaded.public_url, "http://100.86.118.11:8080")
            self.assertEqual(loaded.detection.confidence, 0.6)
            self.assertEqual(loaded.detection.confirm_frames, 3)
            self.assertEqual(loaded.storage.retention_mode, "age")
            self.assertEqual(loaded.storage.max_age_days, 14.0)
            self.assertTrue(loaded.notifications.ntfy.enabled)
            self.assertEqual(loaded.notifications.ntfy.topic_url, "https://ntfy.sh/abc")

            bad_mode = Path(tmp) / "bad.json"
            bad_mode.write_text(json.dumps({"storage": {"retention_mode": "invalid"}}), encoding="utf-8")
            self.assertEqual(load_config(bad_mode).storage.retention_mode, "size")

    def test_save_and_redact_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = AppConfig(
                public_url="http://100.86.118.11:8080",
                storage=StorageConfig(retention_mode="age", max_age_days=14.0),
                notifications=NotificationsConfig(
                    ntfy=NtfyConfig(enabled=True, topic_url="https://ntfy.sh/secret", token="tok-123"),
                    email=EmailConfig(enabled=True, username="a@b.com", password="app-pw", to_addr="a@b.com"),
                ),
            )
            save_config(cfg, cfg_path)
            reloaded = load_config(cfg_path)
            self.assertEqual(reloaded.notifications.ntfy.token, "tok-123")
            self.assertEqual(reloaded.notifications.email.password, "app-pw")
            self.assertEqual(reloaded.storage.retention_mode, "age")
            self.assertEqual(reloaded.storage.max_age_days, 14.0)

            redacted = redact_config(reloaded)
            self.assertEqual(redacted["notifications"]["ntfy"]["token"], "")
            self.assertTrue(redacted["notifications"]["ntfy"]["token_set"])
            self.assertEqual(redacted["notifications"]["email"]["password"], "")
            self.assertTrue(redacted["notifications"]["email"]["password_set"])

    def test_url_normalization(self) -> None:
        self.assertEqual(
            parse_config_dict({"notifications": {"ntfy": {"topic_url": "ntfy.sh/camera"}}}).notifications.ntfy.topic_url,
            "https://ntfy.sh/camera",
        )
        self.assertEqual(
            parse_config_dict({"notifications": {"ntfy": {"topic_url": "my-secret-topic"}}}).notifications.ntfy.topic_url,
            "https://ntfy.sh/my-secret-topic",
        )
        self.assertEqual(
            parse_config_dict({"notifications": {"ntfy": {"topic_url": "https://ntfy.sh/camera/"}}}).notifications.ntfy.topic_url,
            "https://ntfy.sh/camera",
        )
        self.assertEqual(
            parse_config_dict({"public_url": "100.86.118.11:8080"}).public_url,
            "http://100.86.118.11:8080",
        )


class DetectorTests(unittest.TestCase):
    def test_decode_yolov8_layouts_and_nms(self) -> None:
        import numpy as np

        # Layout 1: (1, 84, 100) -> [cx, cy, w, h, 80 class scores] (matches real [1, 84, 8400] where C < N)
        raw = np.zeros((1, 84, 100), dtype=np.float32)
        # Candidate 0: person (class 0), high confidence
        raw[0, 0:4, 0] = [320, 320, 100, 200]
        raw[0, 4, 0] = 0.9
        # Candidate 1: overlapping person (should be suppressed by NMS)
        raw[0, 0:4, 1] = [325, 325, 100, 200]
        raw[0, 4, 1] = 0.7
        # Candidate 2: dog (class 16) higher than person score -> must be ignored
        raw[0, 0:4, 2] = [100, 100, 80, 80]
        raw[0, 4, 2] = 0.5
        raw[0, 4 + 16, 2] = 0.85
        # Candidate 3: low-confidence person -> ignored
        raw[0, 0:4, 3] = [500, 500, 50, 50]
        raw[0, 4, 3] = 0.2

        dets = decode_yolo_output(
            raw,
            confidence=0.45,
            orig_size=(1280, 720),
            scale=0.5,
            pad_x=0.0,
            pad_y=140.0,
        )
        self.assertEqual(len(dets), 1)
        self.assertAlmostEqual(dets[0].confidence, 0.9, places=3)
        self.assertAlmostEqual(dets[0].x1, 540.0, places=1)
        self.assertAlmostEqual(dets[0].y1, 160.0, places=1)
        self.assertAlmostEqual(dets[0].x2, 740.0, places=1)
        self.assertAlmostEqual(dets[0].y2, 560.0, places=1)

        # Layout 2: transposed (1, 4, 84)
        dets_t = decode_yolo_output(
            np.transpose(raw, (0, 2, 1)),
            confidence=0.45,
            orig_size=(1280, 720),
            scale=0.5,
            pad_x=0.0,
            pad_y=140.0,
        )
        self.assertEqual(len(dets_t), 1)
        self.assertAlmostEqual(dets_t[0].confidence, 0.9, places=3)

        # Layout 3: NMS-baked (1, 3, 6) -> [x1, y1, x2, y2, score, class_id]
        baked = np.array(
            [[
                [10, 20, 110, 220, 0.82, 0],
                [50, 50, 150, 150, 0.95, 2],  # car -> ignored
                [200, 200, 260, 300, 0.30, 0],  # below threshold
            ]],
            dtype=np.float32,
        )
        dets_b = decode_yolo_output(
            baked,
            confidence=0.45,
            orig_size=(640, 640),
            scale=1.0,
            pad_x=0.0,
            pad_y=0.0,
        )
        self.assertEqual(len(dets_b), 1)
        self.assertAlmostEqual(dets_b[0].confidence, 0.82, places=3)
        self.assertAlmostEqual(dets_b[0].x1, 10.0, places=1)


class NotifierTests(unittest.TestCase):
    def test_select_evenly_spaced(self) -> None:
        self.assertEqual(select_evenly_spaced([1, 2, 3], 10), [1, 2, 3])
        self.assertEqual(select_evenly_spaced([1, 2, 3], 0), [])
        self.assertEqual(select_evenly_spaced([10, 20, 30], 1), [10])
        picked = select_evenly_spaced(list(range(100)), 10)
        self.assertEqual(len(picked), 10)
        self.assertEqual(picked[0], 0)
        self.assertEqual(picked[-1], 99)
        self.assertEqual(picked, sorted(set(picked)))

    def test_ntfy_and_email_delivery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snaps = []
            for i in range(15):
                p = Path(tmp) / f"{i:03d}.jpg"
                p.write_bytes(b"\xff\xd8\xff\xd9" + str(i).encode())
                snaps.append(p)

            cfg = NotificationsConfig(
                ntfy=NtfyConfig(enabled=True, topic_url="https://ntfy.sh/test-topic", token="sec"),
                email=EmailConfig(
                    enabled=True,
                    smtp_host="smtp.example.com",
                    smtp_port=587,
                    username="u@example.com",
                    password="pw",
                    from_addr="u@example.com",
                    to_addr="me@example.com",
                    max_attachments=10,
                ),
            )
            notifier = Notifier(cfg, public_url_fn=lambda: "http://100.86.118.11:8080")
            event = {
                "camera": "living-room",
                "start_time": "2026-12-25T10:00:00+01:00",
                "end_time": "2026-12-25T10:05:30+01:00",
                "duration_seconds": 330,
                "recording_duration_seconds": 120,
            }

            with mock.patch("urllib.request.urlopen") as mock_urlopen:
                mock_resp = mock.MagicMock()
                mock_resp.read.return_value = b"ok"
                mock_urlopen.return_value.__enter__.return_value = mock_resp
                notifier._send_ntfy(
                    title="Person detected: living-room",
                    message="Seen now",
                    image_path=snaps[0],
                    click_url="http://100.86.118.11:8080/#events",
                )
                req = mock_urlopen.call_args[0][0]
                self.assertEqual(req.get_method(), "PUT")
                self.assertEqual(req.get_header("Authorization"), "Bearer sec")
                self.assertEqual(req.get_header("Click"), "http://100.86.118.11:8080/#events")

            captured_msgs: list[EmailMessage] = []
            with mock.patch("smtplib.SMTP") as mock_smtp:
                inst = mock_smtp.return_value.__enter__.return_value
                inst.send_message.side_effect = lambda m: captured_msgs.append(m)
                notifier._send_email(
                    subject="Test",
                    body="Summary",
                    attachments=select_evenly_spaced(snaps, cfg.email.max_attachments),
                )
            self.assertEqual(len(captured_msgs), 1)
            attachments = list(captured_msgs[0].iter_attachments())
            self.assertEqual(len(attachments), 10)
            self.assertEqual(attachments[0].get_filename(), "000.jpg")
            self.assertEqual(attachments[-1].get_filename(), "014.jpg")


class EventStoreTests(unittest.TestCase):
    def test_validation_and_retention_modes(self) -> None:
        self.assertEqual(validate_event_id("20261225_100000_cam_a1b2c3"), "20261225_100000_cam_a1b2c3")
        with self.assertRaises(ValueError):
            validate_event_id("../evil")
        self.assertEqual(validate_snapshot_name("000_initial.jpg"), "000_initial.jpg")
        with self.assertRaises(ValueError):
            validate_snapshot_name("../x.jpg")

        now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)

        # Age mode: keep 7 days
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(StorageConfig(events_dir=tmp, retention_mode="age", max_age_days=7.0))
            old_id, old_dir = store.create_event_dir("cam", now - timedelta(days=10))
            store.write_metadata(old_dir, {"id": old_id, "camera": "cam", "start_time": (now - timedelta(days=10)).isoformat(), "end_time": (now - timedelta(days=10)).isoformat()})
            prot_id, prot_dir = store.create_event_dir("cam", now - timedelta(days=12))
            store.write_metadata(prot_dir, {"id": prot_id, "camera": "cam", "start_time": (now - timedelta(days=12)).isoformat(), "end_time": (now - timedelta(days=12)).isoformat()})
            new_id, new_dir = store.create_event_dir("cam", now - timedelta(days=2))
            store.write_metadata(new_dir, {"id": new_id, "camera": "cam", "start_time": (now - timedelta(days=2)).isoformat(), "end_time": (now - timedelta(days=2)).isoformat()})

            deleted = store.prune(active_event_ids={prot_id}, now=now)
            self.assertEqual(deleted, 1)
            ids = {e["id"] for e in store.list_events()}
            self.assertEqual(ids, {prot_id, new_id})

        # Size mode: prune oldest until under cap
        with tempfile.TemporaryDirectory() as tmp:
            # Tiny cap (~5 KB via fractional GB)
            store = EventStore(StorageConfig(events_dir=tmp, retention_mode="size", max_storage_gb=5000 / (1024**3)))
            id1, d1 = store.create_event_dir("cam", now - timedelta(hours=3))
            (d1 / "recording.mp4").write_bytes(b"1" * 4000)
            store.write_metadata(d1, {"id": id1, "camera": "cam", "start_time": (now - timedelta(hours=3)).isoformat(), "end_time": (now - timedelta(hours=3)).isoformat(), "has_recording": True})

            id2, d2 = store.create_event_dir("cam", now - timedelta(hours=2))
            (d2 / "recording.mp4").write_bytes(b"2" * 4000)
            store.write_metadata(d2, {"id": id2, "camera": "cam", "start_time": (now - timedelta(hours=2)).isoformat(), "end_time": (now - timedelta(hours=2)).isoformat(), "has_recording": True})

            deleted = store.prune(now=now)
            self.assertEqual(deleted, 1)
            self.assertEqual([e["id"] for e in store.list_events()], [id2])

        # Both mode: deletes by age AND by size
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(StorageConfig(events_dir=tmp, retention_mode="both", max_age_days=7.0, max_storage_gb=5000 / (1024**3)))
            id_old, d_old = store.create_event_dir("cam", now - timedelta(days=9))
            (d_old / "recording.mp4").write_bytes(b"0" * 1000)
            store.write_metadata(d_old, {"id": id_old, "camera": "cam", "start_time": (now - timedelta(days=9)).isoformat(), "end_time": (now - timedelta(days=9)).isoformat()})

            id_mid, d_mid = store.create_event_dir("cam", now - timedelta(days=2))
            (d_mid / "recording.mp4").write_bytes(b"1" * 4000)
            store.write_metadata(d_mid, {"id": id_mid, "camera": "cam", "start_time": (now - timedelta(days=2)).isoformat(), "end_time": (now - timedelta(days=2)).isoformat()})

            id_new, d_new = store.create_event_dir("cam", now - timedelta(hours=1))
            (d_new / "recording.mp4").write_bytes(b"2" * 4000)
            store.write_metadata(d_new, {"id": id_new, "camera": "cam", "start_time": (now - timedelta(hours=1)).isoformat(), "end_time": (now - timedelta(hours=1)).isoformat()})

            deleted = store.prune(now=now)
            self.assertEqual(deleted, 2)
            self.assertEqual([e["id"] for e in store.list_events()], [id_new])


class MonitorAndApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.sample_ts = _make_sample_ts(1.0)
        cls.sample_jpg = b"\xff\xd8\xff\xe0TEST_JPEG\xff\xd9"

    def test_false_positive_occlusion_and_long_presence_snapshots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(StorageConfig(events_dir=tmp, retention_mode="none"))
            det_cfg = DetectionConfig(
                enabled=True,
                armed_on_start=True,
                confirm_frames=2,
                absence_timeout_seconds=5.0,
                preroll_seconds=2,
                max_recording_seconds=3.0,
                periodic_snapshot_interval_seconds=2.0,
            )
            clock = FakeClock(datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc))
            detector = ScriptedDetector()
            notifier = mock.MagicMock(spec=Notifier)
            monitor = PersonMonitor(
                det_cfg,
                store,
                notifier,
                detector=detector,
                frame_decoder=lambda _b: self.sample_jpg,
                clock_fn=clock,
            )

            # 1) Single-frame false positive -> ignored
            detector.has_person = False
            monitor.process_segment_sync("cam1", self.sample_ts)
            clock.advance(1.0)
            detector.has_person = True
            monitor.process_segment_sync("cam1", self.sample_ts)
            detector.has_person = False
            for _ in range(5):
                clock.advance(1.0)
                monitor.process_segment_sync("cam1", self.sample_ts)
            self.assertEqual(store.list_events(), [])
            notifier.notify_person_detected.assert_not_called()

            # 2) Long visit with momentary 3s occlusion (< 5s grace) and > 3s recording cap
            clock.advance(1.0)
            detector.has_person = True
            monitor.process_segment_sync("cam1", self.sample_ts)  # hit 1 (pending)
            clock.advance(1.0)
            monitor.process_segment_sync("cam1", self.sample_ts)  # hit 2 -> active!
            self.assertEqual(notifier.notify_person_detected.call_count, 1)

            # Momentary "lose sight" for 3s (< 5s absence timeout) -> stays same event
            detector.has_person = False
            for _ in range(3):
                clock.advance(1.0)
                monitor.process_segment_sync("cam1", self.sample_ts)
            self.assertEqual(len(monitor.active_event_ids()), 1)

            # Person reappears past max_recording_seconds (3s) -> video capped, periodic snapshots captured
            detector.has_person = True
            for _ in range(5):
                clock.advance(1.0)
                monitor.process_segment_sync("cam1", self.sample_ts)

            # Person leaves for >= 5s -> finalized
            detector.has_person = False
            for _ in range(5):
                clock.advance(1.0)
                monitor.process_segment_sync("cam1", self.sample_ts)

            self.assertEqual(len(monitor.active_event_ids()), 0)
            self.assertEqual(notifier.notify_event_completed.call_count, 1)

            events = store.list_events()
            self.assertEqual(len(events), 1)
            ev = events[0]
            self.assertEqual(ev["status"], "completed")
            self.assertTrue(ev["has_recording"])
            self.assertEqual(ev["recording_duration_seconds"], 3.0)
            self.assertGreaterEqual(ev["duration_seconds"], 8.0)
            self.assertGreaterEqual(len(ev["snapshots"]), 2)
            rec_path = store.get_recording_path(ev["id"])
            self.assertIsNotNone(rec_path)
            assert rec_path is not None
            self.assertGreater(rec_path.stat().st_size, 1000)

    def test_events_api_range_and_arm_toggle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(
                detection=DetectionConfig(enabled=True, armed_on_start=True),
                storage=StorageConfig(events_dir=tmp, retention_mode="size", max_storage_gb=5.0),
            )
            store = EventStore(cfg.storage)
            ev_id, ev_dir = store.create_event_dir("desk", datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc))
            mp4_bytes = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
            (ev_dir / "recording.mp4").write_bytes(mp4_bytes)
            (ev_dir / "snapshots" / "000_initial.jpg").write_bytes(self.sample_jpg)
            store.write_metadata(ev_dir, {
                "id": ev_id,
                "camera": "desk",
                "status": "completed",
                "start_time": "2026-12-25T09:00:00+00:00",
                "end_time": "2026-12-25T09:00:12+00:00",
                "duration_seconds": 12.0,
                "recording_duration_seconds": 12.0,
                "max_confidence": 0.91,
                "has_recording": True,
                "snapshots": [{"filename": "000_initial.jpg", "timestamp": "2026-12-25T09:00:00+00:00", "kind": "initial"}],
            })

            server = HomeWatchServer(("127.0.0.1", 0), config=cfg, event_store=store)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                def req(method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request(method, path, body=body, headers=headers or {})
                    resp = conn.getresponse()
                    data = resp.read()
                    hdrs = dict(resp.getheaders())
                    conn.close()
                    return resp.status, hdrs, data

                st, _, raw = req("GET", "/api/status")
                self.assertEqual(st, 200)
                self.assertTrue(json.loads(raw)["detection"]["armed"])

                st, _, raw = req("POST", "/api/armed", body=b'{"armed": false}', headers={"Content-Type": "application/json"})
                self.assertEqual(st, 200)
                self.assertFalse(json.loads(raw)["armed"])

                st, _, raw = req("GET", "/api/events")
                self.assertEqual(st, 200)
                evs = json.loads(raw)["events"]
                self.assertEqual(len(evs), 1)
                self.assertEqual(evs[0]["id"], ev_id)

                st, hdrs, partial = req("GET", f"/api/events/{ev_id}/recording.mp4", headers={"Range": "bytes=0-15"})
                self.assertEqual(st, 206)
                self.assertEqual(partial, mp4_bytes[:16])
                self.assertEqual(hdrs.get("Content-Range"), f"bytes 0-15/{len(mp4_bytes)}")

                st, hdrs, snap = req("GET", f"/api/events/{ev_id}/snapshots/000_initial.jpg")
                self.assertEqual(st, 200)
                self.assertEqual(snap, self.sample_jpg)

                st, _, _ = req("DELETE", f"/api/events/{ev_id}")
                self.assertEqual(st, 204)
                st, _, _ = req("GET", f"/api/events/{ev_id}")
                self.assertEqual(st, 404)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_config_api_persists_redacts_preserves_and_clears_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            events_dir = Path(tmp) / "events"
            cfg = AppConfig(
                detection=DetectionConfig(enabled=False),
                storage=StorageConfig(events_dir=str(events_dir), retention_mode="size", max_storage_gb=5.0),
            )
            server = HomeWatchServer(("127.0.0.1", 0), config=cfg, config_path=cfg_path)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                def req(method: str, path: str, body: dict | None = None):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    raw_body = json.dumps(body).encode("utf-8") if body is not None else None
                    hdrs = {"Content-Type": "application/json"} if body is not None else {}
                    conn.request(method, path, body=raw_body, headers=hdrs)
                    resp = conn.getresponse()
                    data = json.loads(resp.read().decode("utf-8"))
                    conn.close()
                    return resp.status, data

                # Save initial config with secrets and age retention
                st, res = req("PUT", "/api/config", {
                    "public_url": "http://100.86.118.11:8080",
                    "detection": {"enabled": False, "confidence": 0.65},
                    "storage": {"events_dir": str(events_dir), "retention_mode": "age", "max_age_days": 14},
                    "notifications": {
                        "ntfy": {"enabled": True, "topic_url": "https://ntfy.sh/mytopic", "token": "my-tok"},
                        "email": {
                            "enabled": True,
                            "smtp_host": "smtp.gmail.com",
                            "smtp_port": 587,
                            "username": "me@gmail.com",
                            "password": "secret-app-password",
                            "from_addr": "me@gmail.com",
                            "to_addr": "me@gmail.com",
                            "max_attachments": 8,
                        },
                    },
                })
                self.assertEqual(st, 200)
                self.assertTrue(res["saved"])
                self.assertEqual(res["config"]["notifications"]["email"]["password"], "")
                self.assertTrue(res["config"]["notifications"]["email"]["password_set"])
                self.assertEqual(res["config"]["notifications"]["ntfy"]["token"], "")
                self.assertTrue(res["config"]["notifications"]["ntfy"]["token_set"])

                # Confirm persisted on disk
                on_disk = load_config(cfg_path)
                self.assertEqual(on_disk.notifications.email.password, "secret-app-password")
                self.assertEqual(on_disk.notifications.ntfy.token, "my-tok")
                self.assertEqual(on_disk.storage.retention_mode, "age")
                self.assertEqual(on_disk.storage.max_age_days, 14.0)

                # Confirm live hot-reload via /api/status
                st, status = req("GET", "/api/status")
                self.assertEqual(st, 200)
                self.assertEqual(status["storage"]["retention_mode"], "age")
                self.assertEqual(status["storage"]["max_age_days"], 14.0)
                self.assertTrue(status["notifications"]["ntfy_enabled"])
                self.assertTrue(status["notifications"]["email_enabled"])

                # Blank password on subsequent save preserves existing secret
                st, res = req("PUT", "/api/config", {
                    "storage": {"events_dir": str(events_dir), "retention_mode": "both", "max_storage_gb": 3.5, "max_age_days": 14},
                    "notifications": {"email": {"password": ""}, "ntfy": {"token": ""}},
                })
                self.assertEqual(st, 200)
                self.assertTrue(res["config"]["notifications"]["email"]["password_set"])
                self.assertEqual(load_config(cfg_path).notifications.email.password, "secret-app-password")
                self.assertEqual(load_config(cfg_path).notifications.ntfy.token, "my-tok")

                # Explicit clear removes the secret
                st, res = req("PUT", "/api/config", {
                    "notifications": {"email": {"clear_password": True}, "ntfy": {"clear_token": True}},
                })
                self.assertEqual(st, 200)
                self.assertFalse(res["config"]["notifications"]["email"]["password_set"])
                self.assertFalse(res["config"]["notifications"]["ntfy"]["token_set"])
                self.assertEqual(load_config(cfg_path).notifications.email.password, "")
                self.assertEqual(load_config(cfg_path).notifications.ntfy.token, "")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_bulk_delete_selected_and_delete_all_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(
                detection=DetectionConfig(enabled=False),
                storage=StorageConfig(events_dir=tmp, retention_mode="none"),
            )
            store = EventStore(cfg.storage)
            now = datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc)
            created_ids: list[str] = []
            for idx in range(4):
                ev_id, ev_dir = store.create_event_dir("cam", now + timedelta(minutes=idx))
                store.write_metadata(ev_dir, {
                    "id": ev_id,
                    "camera": "cam",
                    "status": "completed",
                    "start_time": (now + timedelta(minutes=idx)).isoformat(),
                    "end_time": (now + timedelta(minutes=idx, seconds=5)).isoformat(),
                    "duration_seconds": 5.0,
                    "recording_duration_seconds": 5.0,
                    "max_confidence": 0.8,
                    "has_recording": False,
                    "snapshots": [],
                })
                created_ids.append(ev_id)

            active_id = created_ids[3]
            server = HomeWatchServer(("127.0.0.1", 0), config=cfg, event_store=store)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with mock.patch.object(server.monitor, "active_event_ids", return_value={active_id}):
                    def req(method: str, path: str, body: dict | None = None):
                        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                        raw_body = json.dumps(body).encode("utf-8") if body is not None else None
                        hdrs = {"Content-Type": "application/json"} if body is not None else {}
                        conn.request(method, path, body=raw_body, headers=hdrs)
                        resp = conn.getresponse()
                        raw = resp.read()
                        conn.close()
                        return resp.status, raw

                    # UI contains both buttons
                    st, html = req("GET", "/")
                    self.assertEqual(st, 200)
                    self.assertIn(b"delete-selected-btn", html)
                    self.assertIn(b"delete-all-btn", html)

                    # Delete 2 completed + try 1 active -> 2 deleted, 1 skipped
                    st, raw = req("POST", "/api/events/delete", {"event_ids": [created_ids[0], created_ids[1], active_id]})
                    self.assertEqual(st, 200)
                    self.assertEqual(json.loads(raw), {"deleted": 2, "skipped_active": 1})
                    remaining = {e["id"] for e in store.list_events()}
                    self.assertEqual(remaining, {created_ids[2], active_id})

                    # Delete all -> deletes remaining completed, skips active
                    st, raw = req("DELETE", "/api/events")
                    self.assertEqual(st, 200)
                    self.assertEqual(json.loads(raw), {"deleted": 1, "skipped_active": 1})
                    self.assertEqual({e["id"] for e in store.list_events()}, {active_id})
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
