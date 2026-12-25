"""Configuration loading and validation for HomeWatch."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

VALID_RETENTION_MODES = frozenset({"size", "age", "both", "none"})
DEFAULT_MODEL_URL = "https://huggingface.co/Kalray/yolov8/resolve/main/yolov8n.onnx"


@dataclass
class DetectionConfig:
    enabled: bool = True
    armed_on_start: bool = True
    backend: str = "onnx"
    model_path: str = "models/yolov8n.onnx"
    model_url: str = DEFAULT_MODEL_URL
    confidence: float = 0.45
    confirm_frames: int = 2
    absence_timeout_seconds: float = 8.0
    preroll_seconds: int = 2
    max_recording_seconds: float = 120.0
    periodic_snapshot_interval_seconds: float = 15.0


@dataclass
class StorageConfig:
    events_dir: str = "events"
    retention_mode: str = "size"  # "size" | "age" | "both" | "none"
    max_storage_gb: float = 5.0
    max_age_days: float = 7.0


@dataclass
class NtfyConfig:
    enabled: bool = False
    topic_url: str = ""
    token: str = ""


@dataclass
class EmailConfig:
    enabled: bool = False
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    username: str = ""
    password: str = ""
    from_addr: str = ""
    to_addr: str = ""
    max_attachments: int = 10


@dataclass
class NotificationsConfig:
    ntfy: NtfyConfig = field(default_factory=NtfyConfig)
    email: EmailConfig = field(default_factory=EmailConfig)


@dataclass
class AppConfig:
    public_url: str = ""
    detection: DetectionConfig = field(default_factory=DetectionConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    notifications: NotificationsConfig = field(default_factory=NotificationsConfig)


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    return default


def _as_str(value: Any, default: str) -> str:
    if isinstance(value, str):
        return value.strip()
    return default


def _normalize_ntfy_topic_url(value: str) -> str:
    cleaned = value.strip().rstrip("/")
    if not cleaned:
        return ""
    lower = cleaned.lower()
    if lower.startswith(("http://", "https://")):
        return cleaned
    if "/" in cleaned or "." in cleaned:
        return f"https://{cleaned}"
    return f"https://ntfy.sh/{cleaned}"


def _normalize_public_url(value: str) -> str:
    cleaned = value.strip().rstrip("/")
    if not cleaned:
        return ""
    lower = cleaned.lower()
    if lower.startswith(("http://", "https://")):
        return cleaned
    return f"http://{cleaned}"


def _as_int(value: Any, default: int, *, min_value: int | None = None, max_value: int | None = None) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    if min_value is not None:
        parsed = max(min_value, parsed)
    if max_value is not None:
        parsed = min(max_value, parsed)
    return parsed


def _as_float(
    value: Any,
    default: float,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    if isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if min_value is not None:
        parsed = max(min_value, parsed)
    if max_value is not None:
        parsed = min(max_value, parsed)
    return parsed


def parse_config_dict(raw: dict[str, Any], *, base: AppConfig | None = None) -> AppConfig:
    """Parse and validate a config dict merged over `base` (preserving omitted secrets)."""
    defaults = base if base is not None else AppConfig()

    det_raw = _as_dict(raw.get("detection"))
    det_base = defaults.detection
    det = DetectionConfig(
        enabled=_as_bool(det_raw.get("enabled"), det_base.enabled),
        armed_on_start=_as_bool(det_raw.get("armed_on_start"), det_base.armed_on_start),
        backend=_as_str(det_raw.get("backend"), det_base.backend).lower() or det_base.backend,
        model_path=_as_str(det_raw.get("model_path"), det_base.model_path) or det_base.model_path,
        model_url=_as_str(det_raw.get("model_url"), det_base.model_url) or det_base.model_url,
        confidence=_as_float(det_raw.get("confidence"), det_base.confidence, min_value=0.05, max_value=0.99),
        confirm_frames=_as_int(det_raw.get("confirm_frames"), det_base.confirm_frames, min_value=1, max_value=20),
        absence_timeout_seconds=_as_float(
            det_raw.get("absence_timeout_seconds"), det_base.absence_timeout_seconds, min_value=1.0, max_value=300.0
        ),
        preroll_seconds=_as_int(det_raw.get("preroll_seconds"), det_base.preroll_seconds, min_value=0, max_value=30),
        max_recording_seconds=_as_float(
            det_raw.get("max_recording_seconds"), det_base.max_recording_seconds, min_value=1.0, max_value=3600.0
        ),
        periodic_snapshot_interval_seconds=_as_float(
            det_raw.get("periodic_snapshot_interval_seconds"),
            det_base.periodic_snapshot_interval_seconds,
            min_value=1.0,
            max_value=600.0,
        ),
    )

    stor_raw = _as_dict(raw.get("storage"))
    stor_base = defaults.storage
    raw_mode = _as_str(stor_raw.get("retention_mode"), stor_base.retention_mode).lower()
    retention_mode = raw_mode if raw_mode in VALID_RETENTION_MODES else stor_base.retention_mode
    stor = StorageConfig(
        events_dir=_as_str(stor_raw.get("events_dir"), stor_base.events_dir) or stor_base.events_dir,
        retention_mode=retention_mode,
        max_storage_gb=_as_float(stor_raw.get("max_storage_gb"), stor_base.max_storage_gb, min_value=0.05, max_value=10000.0),
        max_age_days=_as_float(stor_raw.get("max_age_days"), stor_base.max_age_days, min_value=0.01, max_value=3650.0),
    )

    notif_raw = _as_dict(raw.get("notifications"))
    ntfy_raw = _as_dict(notif_raw.get("ntfy"))
    ntfy_base = defaults.notifications.ntfy
    if _as_bool(ntfy_raw.get("clear_token"), False):
        ntfy_token = ""
    elif isinstance(ntfy_raw.get("token"), str) and ntfy_raw.get("token", "").strip():
        ntfy_token = ntfy_raw["token"].strip()
    else:
        ntfy_token = ntfy_base.token
    ntfy = NtfyConfig(
        enabled=_as_bool(ntfy_raw.get("enabled"), ntfy_base.enabled),
        topic_url=_normalize_ntfy_topic_url(_as_str(ntfy_raw.get("topic_url"), ntfy_base.topic_url)),
        token=ntfy_token,
    )

    email_raw = _as_dict(notif_raw.get("email"))
    email_base = defaults.notifications.email
    if _as_bool(email_raw.get("clear_password"), False):
        email_password = ""
    elif isinstance(email_raw.get("password"), str) and email_raw.get("password", "").strip():
        email_password = email_raw["password"].strip()
    else:
        email_password = email_base.password
    email = EmailConfig(
        enabled=_as_bool(email_raw.get("enabled"), email_base.enabled),
        smtp_host=_as_str(email_raw.get("smtp_host"), email_base.smtp_host) or "smtp.gmail.com",
        smtp_port=_as_int(email_raw.get("smtp_port"), email_base.smtp_port, min_value=1, max_value=65535),
        username=_as_str(email_raw.get("username"), email_base.username),
        password=email_password,
        from_addr=_as_str(email_raw.get("from_addr"), email_base.from_addr),
        to_addr=_as_str(email_raw.get("to_addr"), email_base.to_addr),
        max_attachments=_as_int(email_raw.get("max_attachments"), email_base.max_attachments, min_value=0, max_value=50),
    )

    return AppConfig(
        public_url=_normalize_public_url(_as_str(raw.get("public_url"), defaults.public_url)),
        detection=det,
        storage=stor,
        notifications=NotificationsConfig(ntfy=ntfy, email=email),
    )


def config_to_dict(cfg: AppConfig) -> dict[str, Any]:
    """Serialize AppConfig to a plain JSON-compatible dict."""
    return asdict(cfg)


def redact_config(cfg: AppConfig) -> dict[str, Any]:
    """Return a JSON-safe copy of AppConfig with secrets masked for the web UI."""
    data = config_to_dict(cfg)
    ntfy = data["notifications"]["ntfy"]
    ntfy["token_set"] = bool(ntfy["token"])
    ntfy["token"] = ""
    email = data["notifications"]["email"]
    email["password_set"] = bool(email["password"])
    email["password"] = ""
    return data


def save_config(cfg: AppConfig, path: Path | str = Path("config.json")) -> Path:
    """Atomically write AppConfig to a local JSON file."""
    cfg_path = Path(path).resolve()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cfg_path.with_suffix(cfg_path.suffix + ".tmp")
    payload = (json.dumps(config_to_dict(cfg), indent=2) + "\n").encode("utf-8")
    tmp_path.write_bytes(payload)
    os.replace(tmp_path, cfg_path)
    return cfg_path


def load_config(path: Path | str = Path("config.json")) -> AppConfig:
    """Load AppConfig from JSON file, falling back cleanly to defaults."""
    cfg_path = Path(path)
    if not cfg_path.is_file():
        return AppConfig()

    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return AppConfig()

    if not isinstance(raw, dict):
        return AppConfig()

    return parse_config_dict(raw)
