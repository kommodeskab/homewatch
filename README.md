# HomeWatch

Simple Windows-native home surveillance app. Stream your laptop's webcam to a local webpage, detect people automatically on the server, record events, and get phone notifications over [Tailscale](https://tailscale.com/).

## Quick Start

1. **Start the website & person detector** (Terminal 1):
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

## Person Detection, Recordings & Notifications

Person detection runs **centrally on `server.py`** (remote camera laptops stay lightweight and never run CV models). On first start, `server.py` automatically downloads a lightweight `yolov8n.onnx` (~11 MB) model into `models/`.

- **Armed by default:** Use the **Armed / Disarmed** button in the web header to pause or resume monitoring.
- **Event recordings:** Each confirmed visit saves `first_seen` and `last_seen` timestamps, ~2s pre-roll + up to **2 minutes** of `recording.mp4` (with audio, trimmed when the person leaves), an initial clean snapshot, and **15-second periodic full-view images** if the person stays longer than 2 minutes.
- **Events tab:** Click **Events** in the web header (or open `/#events`) to browse events, scrub/download videos, view all snapshots, and delete events.

### Configure Alerts & Retention (in the Web App)

Open the **Settings** tab in the web app (`http://localhost:8080/#settings` or on your phone), edit any option, and click **Save Settings**. Everything is saved locally to gitignored `config.json` and applied immediately without restarting the server.

- **Push notifications (`ntfy` — free iPhone/Android app):**
  1. Install the **ntfy** app on your phone and subscribe to a unique secret topic (e.g. `homewatch-9f3a8c`).
  2. Enable **ntfy** and enter `https://ntfy.sh/homewatch-9f3a8c` in **Topic URL**.
- **Email summaries (Gmail SMTP):**
  1. Create a Google **App Password** (Google Account → Security → App passwords).
  2. Enable **Email summaries**, enter your Gmail username, App Password, and From/To addresses.
  3. Sends exact timespan + up to **10 evenly-spaced snapshots** (all snapshots remain in the Events tab).
- **Test your alerts:** Click **Test Alerts** in Settings (or run `uv run server.py --test-notify`).
- **Storage retention (`retention_mode`):**
  - `"size"` *(default)* — delete oldest events when `events/` exceeds `max_storage_gb` (`5.0` GB).
  - `"age"` — keep everything for `max_age_days` (`7` days) and delete older events.
  - `"both"` — apply both age and size caps.
  - `"none"` — keep all events until manually deleted.

*(Prefer editing JSON directly? Copy [config.example.json](config.example.json) to `config.json`.)*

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
| Run server without person detection | `uv run server.py --no-detect` |
| Test ntfy / email alerts | `uv run server.py --test-notify` |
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

## Project Structure

- `server.py` / `homewatch/server.py` — web viewer, in-memory HLS server, Range video playback, and APIs.
- `camera.py` / `homewatch/camera.py` — lightweight DirectShow webcam publisher (`camera.py` never loads CV models).
- `homewatch/detector.py` — pluggable YOLO ONNX CPU detector (configurable to switch models or `ultralytics`).
- `homewatch/monitor.py` — confirmation, grace-period tracking, 2-min recording cap, and 15s periodic snapshots.
- `homewatch/events.py` — disk storage, lossless MP4 remuxing, and size/age retention pruning.
- `homewatch/notifier.py` — `ntfy` push alerts and SMTP email summaries.
- `web/` — mobile-friendly HTML/CSS/JS viewer with Live & Events tabs and Arm/Disarm toggle.
- `tests/` — unit and integration tests (`uv run -m unittest discover -s tests -v`).
