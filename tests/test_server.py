"""Unit tests for HomeWatch HTTP server and in-memory StreamStore."""

from __future__ import annotations

import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from homewatch.config import StorageConfig
from homewatch.events import EventStore
from homewatch.server import (
    HomeWatchServer,
    StreamStore,
    normalize_playlist,
    validate_asset_name,
    validate_camera_name,
)


class ServerTests(unittest.TestCase):
    def test_validate_camera_and_asset_names(self) -> None:
        self.assertEqual(validate_camera_name("webcam"), "webcam")
        self.assertEqual(validate_camera_name("Living_Room-1"), "Living_Room-1")
        for bad in ("", "../etc", "a/b", ".hidden", "room name"):
            with self.assertRaises(ValueError):
                validate_camera_name(bad)

        self.assertEqual(validate_asset_name("index.m3u8"), "index.m3u8")
        self.assertEqual(validate_asset_name("meta.json"), "meta.json")
        self.assertEqual(validate_asset_name("seg_00001.ts"), "seg_00001.ts")
        for bad_asset in ("", "../seg.ts", "dir/seg.ts", "a\\b.ts", "index.html", "foo.mp4"):
            with self.assertRaises(ValueError):
                validate_asset_name(bad_asset)

    def test_store_normalizes_playlist_evicts_and_expires(self) -> None:
        store = StreamStore(stale_timeout=0.08, max_segments=2)
        store.put_file("cam1", "meta.json", json.dumps({"has_audio": True, "quality": "low"}).encode())
        store.put_file("cam1", "seg_00000.ts", b"A")
        store.put_file("cam1", "seg_00001.ts", b"B")
        store.put_file("cam1", "seg_00002.ts", b"C")

        raw_m3u8 = (
            b"#EXTM3U\n"
            b"#EXTINF:1.0,\n"
            b"http://127.0.0.1:8080/ingest/cam1/seg_00001.ts\n"
            b"#EXTINF:1.0,\n"
            b"/ingest/cam1/seg_00002.ts\n"
        )
        store.put_file("cam1", "index.m3u8", raw_m3u8)

        self.assertIsNone(store.get_file("cam1", "seg_00000.ts"))
        self.assertEqual(store.get_file("cam1", "seg_00001.ts"), (b"B", "video/mp2t"))
        self.assertEqual(store.get_file("cam1", "seg_00002.ts"), (b"C", "video/mp2t"))

        playlist, ctype = store.get_file("cam1", "index.m3u8") or (b"", "")
        self.assertEqual(ctype, "application/vnd.apple.mpegurl")
        text = playlist.decode("utf-8")
        self.assertIn("\nseg_00001.ts\n", text)
        self.assertIn("\nseg_00002.ts\n", text)
        self.assertNotIn("http://", text)

        cams = store.list_cameras()
        self.assertEqual(len(cams), 1)
        self.assertTrue(cams[0]["has_audio"])
        self.assertEqual(cams[0]["quality"], "low")

        # Expiry
        time.sleep(0.12)
        self.assertEqual(store.list_cameras(), [])

        # Explicit delete
        store.put_file("cam2", "seg_00000.ts", b"X")
        store.put_file("cam2", "index.m3u8", normalize_playlist(b"#EXTM3U\nseg_00000.ts\n"))
        self.assertEqual(len(store.list_cameras()), 1)
        store.delete_camera("cam2")
        self.assertEqual(store.list_cameras(), [])

    def test_live_http_server_content_length_and_chunked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(StorageConfig(events_dir=tmp, retention_mode="none"))
            server = HomeWatchServer(("127.0.0.1", 0), event_store=store)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                def request(
                    method: str,
                    path: str,
                    body: bytes | None = None,
                    headers: dict[str, str] | None = None,
                ) -> tuple[int, str, bytes]:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request(method, path, body=body, headers=headers or {})
                    resp = conn.getresponse()
                    data = resp.read()
                    ctype = resp.getheader("Content-Type") or ""
                    conn.close()
                    return resp.status, ctype, data

                # Root viewer and health check
                status, _ctype, html = request("GET", "/")
                self.assertEqual(status, 200)
                self.assertIn(b"HomeWatch", html)

                status, _ctype, health_raw = request("GET", "/api/health")
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(health_raw)["cameras_online"], 0)

                # PUT meta.json with Content-Length
                meta = json.dumps({"has_audio": False, "quality": "balanced"}).encode()
                status, _, _ = request("PUT", "/ingest/desk/meta.json", body=meta)
                self.assertEqual(status, 200)

                # PUT segment using Transfer-Encoding: chunked
                payload = b"TS_CHUNK_ONE" + b"TS_CHUNK_TWO"
                chunked_body = (
                    f"{len(b'TS_CHUNK_ONE'):x}\r\n".encode()
                    + b"TS_CHUNK_ONE\r\n"
                    + f"{len(b'TS_CHUNK_TWO'):x}\r\n".encode()
                    + b"TS_CHUNK_TWO\r\n"
                    + b"0\r\n\r\n"
                )
                status, _, _ = request(
                    "PUT",
                    "/ingest/desk/seg_00000.ts",
                    body=chunked_body,
                    headers={"Transfer-Encoding": "chunked"},
                )
                self.assertEqual(status, 200)

                # PUT playlist with Content-Length
                playlist = b"#EXTM3U\n#EXTINF:1.0,\nseg_00000.ts\n"
                status, _, _ = request("PUT", "/ingest/desk/index.m3u8", body=playlist)
                self.assertEqual(status, 200)

                # Verify camera listing and stream playback
                status, _, cams_raw = request("GET", "/api/cameras")
                self.assertEqual(status, 200)
                cams = json.loads(cams_raw)["cameras"]
                self.assertEqual(len(cams), 1)
                self.assertEqual(cams[0]["name"], "desk")
                self.assertFalse(cams[0]["has_audio"])

                status, ctype, seg_data = request("GET", "/streams/desk/seg_00000.ts")
                self.assertEqual(status, 200)
                self.assertEqual(ctype, "video/mp2t")
                self.assertEqual(seg_data, payload)

                status, ctype, m3u8_data = request("GET", "/streams/desk/index.m3u8")
                self.assertEqual(status, 200)
                self.assertEqual(ctype, "application/vnd.apple.mpegurl")
                self.assertIn(b"seg_00000.ts", m3u8_data)

                # DELETE single segment
                status, _, _ = request("DELETE", "/ingest/desk/seg_00000.ts")
                self.assertEqual(status, 204)
                status, _, _ = request("GET", "/streams/desk/seg_00000.ts")
                self.assertEqual(status, 404)

                # DELETE camera
                status, _, _ = request("DELETE", "/ingest/desk")
                self.assertEqual(status, 204)
                status, _, cams_raw = request("GET", "/api/cameras")
                self.assertEqual(json.loads(cams_raw)["cameras"], [])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
