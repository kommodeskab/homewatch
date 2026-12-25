"""Notification delivery for HomeWatch (ntfy push + SMTP email summaries)."""

from __future__ import annotations

import smtplib
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any, TypeVar

from .config import EmailConfig, NotificationsConfig, NtfyConfig

T = TypeVar("T")


def select_evenly_spaced(items: list[T], max_count: int) -> list[T]:
    """Return up to max_count evenly spaced items, keeping first and last when capped."""
    if max_count <= 0 or not items:
        return []
    if len(items) <= max_count:
        return list(items)
    if max_count == 1:
        return [items[0]]
    last_idx = len(items) - 1
    indices = [round(i * last_idx / (max_count - 1)) for i in range(max_count)]
    # Ensure strict uniqueness in order even for unusual sizes
    deduped: list[int] = []
    for idx in indices:
        if idx not in deduped:
            deduped.append(idx)
    return [items[i] for i in deduped]


def _sanitize_header(value: str) -> str:
    return value.replace("\r", " ").replace("\n", " ").strip()


def _format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, mins = divmod(minutes, 60)
    return f"{hours}h {mins:02d}m {secs:02d}s"


def _format_timestamp(iso_value: Any) -> str:
    if not isinstance(iso_value, str) or not iso_value:
        return "unknown"
    try:
        dt = datetime.fromisoformat(iso_value)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return iso_value


class Notifier:
    """Dispatches instant ntfy alerts and post-event SMTP email summaries."""

    def __init__(
        self,
        cfg: NotificationsConfig,
        public_url_fn: Callable[[], str],
    ) -> None:
        self._lock = threading.Lock()
        self._cfg = cfg
        self._public_url_fn = public_url_fn

    def update_config(self, cfg: NotificationsConfig) -> None:
        """Hot-reload notification settings safely from any thread."""
        with self._lock:
            self._cfg = cfg

    def _get_config(self) -> NotificationsConfig:
        with self._lock:
            return self._cfg

    def _events_url(self) -> str:
        base = self._public_url_fn().rstrip("/")
        return f"{base}/#events" if base else ""

    def _send_ntfy(
        self,
        *,
        title: str,
        message: str,
        image_path: Path | None = None,
        click_url: str = "",
        ntfy_cfg: NtfyConfig | None = None,
    ) -> None:
        ntfy = ntfy_cfg if ntfy_cfg is not None else self._get_config().ntfy
        headers: dict[str, str] = {
            "Title": _sanitize_header(title),
            "Message": _sanitize_header(message),
            "Priority": "high",
            "Tags": "warning,camera",
        }
        if click_url:
            headers["Click"] = _sanitize_header(click_url)
        if ntfy.token:
            headers["Authorization"] = f"Bearer {_sanitize_header(ntfy.token)}"

        if image_path is not None and image_path.is_file():
            data = image_path.read_bytes()
            headers["Filename"] = "snapshot.jpg"
            req = urllib.request.Request(ntfy.topic_url, data=data, method="PUT", headers=headers)
        else:
            data = message.encode("utf-8")
            req = urllib.request.Request(ntfy.topic_url, data=data, method="POST", headers=headers)

        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()

    def _send_email(
        self,
        *,
        subject: str,
        body: str,
        attachments: list[Path] | None = None,
        email_cfg: EmailConfig | None = None,
    ) -> None:
        cfg = email_cfg if email_cfg is not None else self._get_config().email
        msg = EmailMessage()
        msg["Subject"] = _sanitize_header(subject)
        msg["From"] = cfg.from_addr or cfg.username
        msg["To"] = cfg.to_addr
        msg.set_content(body)

        for path in attachments or []:
            if not path.is_file():
                continue
            msg.add_attachment(
                path.read_bytes(),
                maintype="image",
                subtype="jpeg",
                filename=path.name,
            )

        if cfg.smtp_port == 465:
            with smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=20) as smtp:
                if cfg.username and cfg.password:
                    smtp.login(cfg.username, cfg.password)
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=20) as smtp:
                smtp.ehlo()
                smtp.starttls()
                smtp.ehlo()
                if cfg.username and cfg.password:
                    smtp.login(cfg.username, cfg.password)
                smtp.send_message(msg)

    def notify_person_detected(self, event: dict[str, Any], initial_snapshot_path: Path | None) -> None:
        """Send an immediate ntfy push notification in the background."""
        ntfy_cfg = self._get_config().ntfy
        if not (ntfy_cfg.enabled and ntfy_cfg.topic_url):
            return

        camera = str(event.get("camera") or "camera")
        started = _format_timestamp(event.get("start_time"))
        title = f"Person detected: {camera}"
        message = f"Seen on {camera} at {started}"
        click_url = self._events_url()

        def _worker() -> None:
            try:
                self._send_ntfy(
                    title=title,
                    message=message,
                    image_path=initial_snapshot_path,
                    click_url=click_url,
                    ntfy_cfg=ntfy_cfg,
                )
            except Exception as exc:
                print(f"[notify] ntfy failed: {exc}", flush=True)

        threading.Thread(target=_worker, name="notify-ntfy", daemon=True).start()

    def notify_event_completed(self, event: dict[str, Any], snapshot_paths: list[Path]) -> None:
        """Send a summary Email with timespan and evenly spaced snapshots in the background."""
        email_cfg = self._get_config().email
        if not (email_cfg.enabled and email_cfg.smtp_host and email_cfg.to_addr):
            return

        camera = str(event.get("camera") or "camera")
        start_str = _format_timestamp(event.get("start_time"))
        end_str = _format_timestamp(event.get("end_time"))
        duration_sec = float(event.get("duration_seconds") or 0.0)
        rec_sec = float(event.get("recording_duration_seconds") or 0.0)
        events_url = self._events_url()

        selected = select_evenly_spaced(snapshot_paths, email_cfg.max_attachments)
        subject = f"HomeWatch: Person detected on {camera} ({_format_duration(duration_sec)})"
        lines = [
            f"Camera: {camera}",
            f"First seen: {start_str}",
            f"Last seen: {end_str}",
            f"Total duration: {_format_duration(duration_sec)}",
            f"Saved recording: {_format_duration(rec_sec)}",
            f"Snapshots captured: {len(snapshot_paths)}",
        ]
        if len(snapshot_paths) > len(selected):
            lines.append(
                f"Attached: {len(selected)} evenly spaced images "
                "(view all images & video on the Events page)."
            )
        if events_url:
            lines.append("")
            lines.append(f"Open Events: {events_url}")
        body = "\n".join(lines) + "\n"

        def _worker() -> None:
            try:
                self._send_email(subject=subject, body=body, attachments=selected, email_cfg=email_cfg)
            except Exception as exc:
                print(f"[notify] email failed: {exc}", flush=True)

        threading.Thread(target=_worker, name="notify-email", daemon=True).start()

    def send_test(self) -> dict[str, str]:
        """Synchronously test enabled notification channels."""
        cfg = self._get_config()
        results: dict[str, str] = {}
        events_url = self._events_url()

        if cfg.ntfy.enabled and cfg.ntfy.topic_url:
            try:
                self._send_ntfy(
                    title="HomeWatch test alert",
                    message="Push notifications are working.",
                    click_url=events_url,
                    ntfy_cfg=cfg.ntfy,
                )
                results["ntfy"] = "ok"
            except Exception as exc:
                results["ntfy"] = f"error: {exc}"
        else:
            results["ntfy"] = "disabled"

        if cfg.email.enabled and cfg.email.smtp_host and cfg.email.to_addr:
            try:
                body = "Your HomeWatch email notifications are working."
                if events_url:
                    body += f"\n\nOpen Events: {events_url}"
                self._send_email(subject="HomeWatch test email", body=body + "\n", email_cfg=cfg.email)
                results["email"] = "ok"
            except Exception as exc:
                results["email"] = f"error: {exc}"
        else:
            results["email"] = "disabled"

        return results
