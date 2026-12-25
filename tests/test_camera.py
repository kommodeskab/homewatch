"""Unit tests for HomeWatch camera capture and DirectShow device discovery."""

from __future__ import annotations

import subprocess
import sys
import unittest

from homewatch.camera import (
    build_ffmpeg_command,
    normalize_server_url,
    parse_fps,
    parse_resolution,
    sanitize_camera_name,
)
from homewatch.devices import (
    CaptureMode,
    parse_dshow_devices,
    parse_dshow_options,
    pick_capture_mode,
)
from homewatch.power import ChildProcessJob

MODERN_DSHOW_OUTPUT = """\
[dshow @ 000001] "Integrated Camera" (video)
[dshow @ 000001]   Alternative name "@device_pnp_\\\\?\\usb#vid_04f2"
[dshow @ 000001] "Microphone Array (Realtek)" (audio)
[dshow @ 000001]   Alternative name "@device_cm_{33D9A762-90C8-11D0-BD43-00A0C911CE86}"
"""

ARM64_QUALCOMM_DSHOW_OUTPUT = """\
[in#0 @ 000002801dbab900] "ACER QHD User Facing" (none)
[in#0 @ 000002801dbab900]   Alternative name "@device_pnp_\\\\?\\display#qcom_avstream_8380#3&cc8d879&0&uid32768#{65e8773d-8f56-11d0-a3b9-00a0c9223196}\\{4faeafd4-041b-4e46-85fd-400473891182}"
[in#0 @ 000002801dbab900] Could not enumerate audio only devices (or none found).
Error opening input file dummy.
"""

LEGACY_DSHOW_OUTPUT = """\
[dshow @ 000002] DirectShow video devices (some may be both video and audio devices)
[dshow @ 000002]  "USB Webcam"
[dshow @ 000002]     Alternative name "@device_pnp_legacy_cam"
[dshow @ 000002] DirectShow audio devices
[dshow @ 000002]  "Headset Microphone"
[dshow @ 000002]     Alternative name "@device_cm_legacy_mic"
"""

DSHOW_OPTIONS_OUTPUT = """\
[dshow @ 000003] DirectShow video device options (from video devices)
[dshow @ 000003]   pixel_format=nv12  min s=640x480 fps=15 max s=640x480 fps=30
[dshow @ 000003]   pixel_format=nv12  min s=1280x720 fps=15 max s=1280x720 fps=30
[dshow @ 000003]   pixel_format=nv12  min s=2560x1440 fps=5 max s=2560x1440 fps=10
[dshow @ 000003]   vcodec=mjpeg  min s=1920x1080 fps=5 max s=1920x1080 fps=29.97
[dshow @ 000003]   pixel_format=yuyv422  min s=1920x1080 fps=5 max s=1920x1080 fps=10
"""


class CameraTests(unittest.TestCase):
    def test_sanitize_camera_name(self) -> None:
        self.assertEqual(sanitize_camera_name("Living Room!"), "living-room")
        self.assertEqual(sanitize_camera_name("  Bedroom_2  "), "bedroom-2")
        self.assertEqual(sanitize_camera_name("!!!"), "webcam")

    def test_normalize_server_url(self) -> None:
        self.assertEqual(normalize_server_url(""), "http://127.0.0.1:8080")
        self.assertEqual(normalize_server_url("100.64.0.5:8080/"), "http://100.64.0.5:8080")
        self.assertEqual(normalize_server_url("https://home.ts.net/"), "https://home.ts.net")

    def test_parse_modern_dshow_devices(self) -> None:
        videos, audios = parse_dshow_devices(MODERN_DSHOW_OUTPUT)
        self.assertEqual([d.name for d in videos], ["Integrated Camera"])
        self.assertEqual([d.name for d in audios], ["Microphone Array (Realtek)"])

    def test_parse_arm64_qualcomm_none_tag(self) -> None:
        videos, audios = parse_dshow_devices(ARM64_QUALCOMM_DSHOW_OUTPUT)
        self.assertEqual([d.name for d in videos], ["ACER QHD User Facing"])
        self.assertEqual(videos[0].kind, "video")
        self.assertIn("65e8773d", videos[0].alternative_name or "")
        self.assertEqual(audios, [])

    def test_parse_legacy_dshow_devices(self) -> None:
        videos, audios = parse_dshow_devices(LEGACY_DSHOW_OUTPUT)
        self.assertEqual([d.name for d in videos], ["USB Webcam"])
        self.assertEqual([d.name for d in audios], ["Headset Microphone"])

    def test_parse_resolution_and_fps(self) -> None:
        self.assertEqual(parse_resolution("360p"), (640, 360))
        self.assertEqual(parse_resolution("480P"), (640, 480))
        self.assertEqual(parse_resolution("720p"), (1280, 720))
        self.assertEqual(parse_resolution("1080p"), (1920, 1080))
        self.assertEqual(parse_resolution("800x600"), (800, 600))
        for bad in ("", "4k", "100x100", "9999x1080", "abc"):
            with self.assertRaises(ValueError):
                parse_resolution(bad)

        self.assertEqual(parse_fps(1), 1)
        self.assertEqual(parse_fps(30), 30)
        self.assertEqual(parse_fps(60), 60)
        for bad_fps in (0, -5, 61):
            with self.assertRaises(ValueError):
                parse_fps(bad_fps)

    def test_parse_dshow_options_and_pick_capture_mode(self) -> None:
        modes = parse_dshow_options(DSHOW_OPTIONS_OUTPUT)
        self.assertEqual(len(modes), 5)

        mode_720p = pick_capture_mode(modes, 1280, 720, 25)
        self.assertIsNotNone(mode_720p)
        assert mode_720p is not None
        self.assertEqual((mode_720p.width, mode_720p.height), (1280, 720))
        self.assertEqual(mode_720p.format_kind, "pixel_format")
        self.assertEqual(mode_720p.fps_str, "25")

        mode_1080p = pick_capture_mode(modes, 1920, 1080, 30)
        self.assertIsNotNone(mode_1080p)
        assert mode_1080p is not None
        self.assertEqual((mode_1080p.width, mode_1080p.height), (1920, 1080))
        self.assertEqual(mode_1080p.format_kind, "vcodec")
        self.assertEqual(mode_1080p.format_name, "mjpeg")
        self.assertEqual(mode_1080p.fps_str, "30")

        mode_480p = pick_capture_mode(modes, 640, 480, 30)
        self.assertIsNotNone(mode_480p)
        assert mode_480p is not None
        self.assertEqual((mode_480p.width, mode_480p.height), (640, 480))
        self.assertEqual(mode_480p.fps_str, "30")

    def test_build_ffmpeg_command_windows_video_and_audio(self) -> None:
        cmd = build_ffmpeg_command(
            server_url="http://127.0.0.1:8080",
            camera_name="Living Room",
            video_device="ACER QHD User Facing",
            audio_device="Microphone Array",
            enable_audio=True,
            quality="balanced",
        )
        self.assertEqual(cmd.count("dshow"), 2)
        self.assertIn("video=ACER QHD User Facing", cmd)
        self.assertIn("audio=Microphone Array", cmd)
        self.assertNotIn("-video_size", cmd)
        self.assertNotIn("-framerate", cmd)
        self.assertIn("-vf", cmd)
        self.assertIn(
            "scale='min(1280,iw)':'min(720,ih)':force_original_aspect_ratio=decrease,"
            "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            cmd,
        )
        self.assertIn("libx264", cmd)
        self.assertIn("aac", cmd)
        self.assertIn("hls", cmd)
        self.assertIn("PUT", cmd)
        self.assertEqual(cmd[-1], "http://127.0.0.1:8080/ingest/living-room/index.m3u8")

    def test_build_ffmpeg_command_custom_resolution_fps_and_mode(self) -> None:
        mode = CaptureMode(
            format_kind="vcodec",
            format_name="mjpeg",
            width=640,
            height=480,
            fps=30.0,
        )
        cmd = build_ffmpeg_command(
            server_url="http://127.0.0.1:8080",
            camera_name="desk",
            video_device="ACER QHD User Facing",
            enable_audio=False,
            resolution=(640, 480),
            fps=30,
            capture_mode=mode,
        )
        self.assertIn("-vcodec", cmd)
        self.assertIn("mjpeg", cmd)
        self.assertIn("-video_size", cmd)
        self.assertIn("640x480", cmd)
        self.assertIn("-framerate", cmd)
        r_idx = cmd.index("-r")
        self.assertEqual(cmd[r_idx + 1], "30")
        g_idx = cmd.index("-g")
        self.assertEqual(cmd[g_idx + 1], "30")
        self.assertIn(
            "scale='min(640,iw)':'min(480,ih)':force_original_aspect_ratio=decrease,"
            "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            cmd,
        )

    def test_build_ffmpeg_command_windows_video_only(self) -> None:
        cmd = build_ffmpeg_command(
            server_url="http://127.0.0.1:8080",
            camera_name="webcam",
            video_device="ACER QHD User Facing",
            enable_audio=False,
            quality="low",
        )
        self.assertEqual(cmd.count("dshow"), 1)
        self.assertNotIn("-video_size", cmd)
        self.assertNotIn("-framerate", cmd)
        self.assertIn(
            "scale='min(640,iw)':'min(360,ih)':force_original_aspect_ratio=decrease,"
            "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            cmd,
        )
        self.assertIn("-an", cmd)
        self.assertNotIn("aac", cmd)

    def test_build_ffmpeg_command_test_pattern(self) -> None:
        cmd = build_ffmpeg_command(
            server_url="http://127.0.0.1:8080",
            camera_name="test-cam",
            enable_audio=True,
            quality="high",
            test_pattern=True,
        )
        self.assertEqual(cmd.count("lavfi"), 2)
        self.assertIn("libx264", cmd)
        self.assertIn("aac", cmd)
        self.assertIn("hls", cmd)
        self.assertEqual(cmd[-1], "http://127.0.0.1:8080/ingest/test-cam/index.m3u8")

    @unittest.skipUnless(sys.platform == "win32", "Windows Job Object test")
    def test_child_process_job_kills_child_on_close(self) -> None:
        job = ChildProcessJob()
        self.assertTrue(job.active)
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        try:
            assigned = job.assign(proc)
            if assigned:
                job.close()
                rc = proc.wait(timeout=3.0)
                self.assertIsNotNone(rc)
        finally:
            job.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
