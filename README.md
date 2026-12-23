# HomeWatch

Simple Windows-native home surveillance app. Stream your laptop's webcam to a local webpage and view it from your phone over [Tailscale](https://tailscale.com/).

## Quick Start

1. **Start the website** (Terminal 1):
   ```powershell
   uv run server.py
   ```
2. **Start the camera** (Terminal 2):
   ```powershell
   uv run camera.py
   ```
3. **Open the livestream**:
   - On this laptop: `http://localhost:8080`
   - On your phone (connected to Tailscale): open the `http://<tailscale-ip>:8080` address printed when `server.py` starts. *(Your Tailscale IP stays the same across restarts and reboots, so you can bookmark it on your phone.)*
   - *(Optional HTTPS link: run `tailscale serve --bg --https=443 http://localhost:8080` once, then open `https://<your-laptop>.ts.net`.)*

Press `Ctrl+C` in each terminal to stop.

---

## Prerequisites (one-time setup on Windows)

- [Tailscale](https://tailscale.com/download/windows) installed and signed in on both your laptop and phone
- FFmpeg: `winget install Gyan.FFmpeg`
- `uv`: `winget install astral-sh.uv`

*(Restart PowerShell after installing so `ffmpeg` and `uv` are on `PATH`.)*

## Useful Options

| Goal | Command |
| --- | --- |
| Open the browser automatically | `uv run server.py --open` |
| Use a different port | `uv run server.py --port 9000` |
| Name your camera | `uv run camera.py --name living-room` |
| Stream video only (no mic) | `uv run camera.py --no-audio` |
| Choose video quality (`low`, `balanced`, `high`) | `uv run camera.py --quality low` |
| Set resolution (`360p`, `480p`, `720p`, `1080p`, or `WxH`) | `uv run camera.py --resolution 480p` |
| Set target framerate (`1`–`60`) | `uv run camera.py --fps 30` |
| Lower resolution + higher FPS for smoother video | `uv run camera.py --resolution 480p --fps 30` |
| List detected webcams and microphones | `uv run camera.py --list-devices` |
| Stream from a second Windows laptop | `uv run camera.py --name bedroom --server http://<laptop1-tailscale-ip>:8080` |
| Test without a webcam | `uv run camera.py --test-pattern` |

## How It Works

Pure Python standard library + FFmpeg — no Docker, no WSL, no extra pip packages, and no build step.

- `server.py` / `homewatch/server.py` — serves the web viewer (`web/`), accepts live HLS segments in memory, and provides JPEG snapshots.
- `camera.py` / `homewatch/camera.py` — captures your webcam via FFmpeg DirectShow and pushes low-latency HLS segments to the server (with keep-awake and auto-reconnect).
- `web/` — mobile-friendly HTML/CSS/JS viewer with audio toggle, snapshots, and fullscreen.
- `tests/` — unit tests (`uv run -m unittest discover -s tests -v`).
