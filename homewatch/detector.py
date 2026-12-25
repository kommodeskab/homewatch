"""Pluggable person detection backends (YOLO ONNX CPU default + optional Ultralytics)."""

from __future__ import annotations

import io
import os
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from .config import DetectionConfig

DEFAULT_MODEL_URLS = (
    "https://huggingface.co/Kalray/yolov8/resolve/main/yolov8n.onnx",
    "https://huggingface.co/unileon-robotics/YOLO8-ONNX/resolve/main/yolov8n.onnx",
)

_MIN_MODEL_BYTES = 1_000_000
_PERSON_CLASS_ID = 0


@dataclass(frozen=True)
class Detection:
    x1: float
    y1: float
    x2: float
    y2: float
    confidence: float


class PersonDetector(Protocol):
    name: str

    def detect(self, jpeg_bytes: bytes) -> list[Detection]:
        """Return detected person bounding boxes for a JPEG frame."""
        ...


def letterbox_image(
    image: Any,
    target_size: tuple[int, int] = (640, 640),
) -> tuple[Any, float, float, float]:
    """Resize a PIL RGB image with aspect-preserving gray padding into NCHW float32."""
    import numpy as np
    from PIL import Image

    if image.mode != "RGB":
        image = image.convert("RGB")

    orig_w, orig_h = image.size
    target_w, target_h = target_size
    scale = min(target_w / orig_w, target_h / orig_h)
    new_w = max(1, int(round(orig_w * scale)))
    new_h = max(1, int(round(orig_h * scale)))

    resized = image.resize((new_w, new_h), Image.Resampling.BILINEAR)
    canvas = Image.new("RGB", (target_w, target_h), (114, 114, 114))
    pad_x = (target_w - new_w) / 2.0
    pad_y = (target_h - new_h) / 2.0
    canvas.paste(resized, (int(pad_x), int(pad_y)))

    arr = np.asarray(canvas, dtype=np.float32) / 255.0
    tensor = np.transpose(arr, (2, 0, 1))[np.newaxis, ...]  # (1, 3, H, W)
    return tensor, float(scale), float(int(pad_x)), float(int(pad_y))


def nms_boxes(boxes: Any, scores: Any, iou_threshold: float = 0.45) -> list[int]:
    """Greedy Non-Maximum Suppression over [x1, y1, x2, y2] boxes."""
    import numpy as np

    if len(boxes) == 0:
        return []

    boxes_arr = np.asarray(boxes, dtype=np.float32)
    scores_arr = np.asarray(scores, dtype=np.float32)
    x1 = boxes_arr[:, 0]
    y1 = boxes_arr[:, 1]
    x2 = boxes_arr[:, 2]
    y2 = boxes_arr[:, 3]
    areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)

    order = scores_arr.argsort()[::-1]
    keep: list[int] = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        rest = order[1:]
        xx1 = np.maximum(x1[i], x1[rest])
        yy1 = np.maximum(y1[i], y1[rest])
        xx2 = np.minimum(x2[i], x2[rest])
        yy2 = np.minimum(y2[i], y2[rest])
        inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
        union = areas[i] + areas[rest] - inter
        iou = np.where(union > 0.0, inter / union, 0.0)
        order = rest[iou <= iou_threshold]
    return keep


def _unletterbox(
    boxes: Any,
    *,
    orig_size: tuple[int, int],
    scale: float,
    pad_x: float,
    pad_y: float,
) -> Any:
    import numpy as np

    orig_w, orig_h = orig_size
    out = np.asarray(boxes, dtype=np.float32).copy()
    if out.size == 0:
        return out
    safe_scale = scale if scale > 0 else 1.0
    out[:, [0, 2]] = (out[:, [0, 2]] - pad_x) / safe_scale
    out[:, [1, 3]] = (out[:, [1, 3]] - pad_y) / safe_scale
    out[:, [0, 2]] = np.clip(out[:, [0, 2]], 0.0, float(orig_w))
    out[:, [1, 3]] = np.clip(out[:, [1, 3]], 0.0, float(orig_h))
    return out


def decode_yolo_output(
    output: Any,
    *,
    confidence: float,
    orig_size: tuple[int, int],
    scale: float,
    pad_x: float,
    pad_y: float,
    iou_threshold: float = 0.45,
) -> list[Detection]:
    """Decode YOLO ONNX outputs into un-letterboxed person (class 0) Detections.

    Supports:
    - (1, C, N) with C < N and C >= 5 (standard Ultralytics YOLOv8/YOLO11 [1, 84, 8400])
    - (1, N, C) with C >= 8 (transposed YOLOv8/YOLO11)
    - (1, N, 6) (NMS-baked [x1, y1, x2, y2, score, class_id])
    """
    import numpy as np

    arr = np.asarray(output, dtype=np.float32)
    if arr.ndim == 3 and arr.shape[0] == 1:
        arr = arr[0]
    if arr.ndim != 2 or arr.size == 0:
        return []

    # Case 1: NMS-baked (N, 6) -> [x1, y1, x2, y2, score, class_id]
    if arr.shape[1] == 6:
        scores = arr[:, 4]
        class_ids = np.rint(arr[:, 5]).astype(np.int32)
        mask = (class_ids == _PERSON_CLASS_ID) & (scores >= confidence)
        if not np.any(mask):
            return []
        kept_boxes = _unletterbox(
            arr[mask, :4], orig_size=orig_size, scale=scale, pad_x=pad_x, pad_y=pad_y
        )
        kept_scores = scores[mask]
        return [
            Detection(float(b[0]), float(b[1]), float(b[2]), float(b[3]), float(s))
            for b, s in zip(kept_boxes, kept_scores)
        ]

    # Case 2: Standard Ultralytics (C, N) -> transpose to (N, C)
    if arr.shape[0] < arr.shape[1] and arr.shape[0] >= 5:
        preds = arr.T
    elif arr.shape[1] >= 8:
        preds = arr
    else:
        return []

    class_scores = preds[:, 4:]
    if class_scores.shape[1] == 0:
        return []

    best_cls = np.argmax(class_scores, axis=1)
    best_score = class_scores[np.arange(len(preds)), best_cls]
    mask = (best_cls == _PERSON_CLASS_ID) & (best_score >= confidence)
    if not np.any(mask):
        return []

    matched = preds[mask]
    matched_scores = best_score[mask]
    cx = matched[:, 0]
    cy = matched[:, 1]
    w = matched[:, 2]
    h = matched[:, 3]
    xyxy = np.stack([cx - w / 2.0, cy - h / 2.0, cx + w / 2.0, cy + h / 2.0], axis=1)

    keep = nms_boxes(xyxy, matched_scores, iou_threshold=iou_threshold)
    if not keep:
        return []

    kept_boxes = _unletterbox(
        xyxy[keep], orig_size=orig_size, scale=scale, pad_x=pad_x, pad_y=pad_y
    )
    kept_scores = matched_scores[keep]
    return [
        Detection(float(b[0]), float(b[1]), float(b[2]), float(b[3]), float(s))
        for b, s in zip(kept_boxes, kept_scores)
    ]


def ensure_model_file(model_path: Path | str, model_url: str = "") -> Path:
    """Ensure the ONNX model file exists locally, downloading it if missing."""
    path = Path(model_path)
    if path.is_file() and path.stat().st_size >= _MIN_MODEL_BYTES:
        return path

    path.parent.mkdir(parents=True, exist_ok=True)
    candidates: list[str] = []
    if model_url.strip():
        candidates.append(model_url.strip())
    for fallback in DEFAULT_MODEL_URLS:
        if fallback not in candidates:
            candidates.append(fallback)

    tmp_path = path.with_suffix(path.suffix + ".tmp")
    last_error: Exception | None = None
    for url in candidates:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "HomeWatch/0.3"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read()
            if len(data) < _MIN_MODEL_BYTES:
                raise RuntimeError(f"Downloaded file too small ({len(data)} bytes) from {url}")
            tmp_path.write_bytes(data)
            os.replace(tmp_path, path)
            return path
        except (urllib.error.URLError, TimeoutError, OSError, RuntimeError) as exc:
            last_error = exc
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass

    raise RuntimeError(f"Failed to download YOLO ONNX model to {path}: {last_error}")


class OnnxYoloDetector:
    """Lightweight CPU YOLO person detector powered by ONNX Runtime."""

    def __init__(self, cfg: DetectionConfig) -> None:
        import onnxruntime as ort

        model_file = ensure_model_file(cfg.model_path, cfg.model_url)
        self._confidence = cfg.confidence
        self._lock = threading.Lock()
        self._session = ort.InferenceSession(
            str(model_file),
            providers=["CPUExecutionProvider"],
        )
        inp = self._session.get_inputs()[0]
        self._input_name = inp.name
        shape = inp.shape
        in_h = shape[2] if len(shape) >= 4 and isinstance(shape[2], int) and shape[2] > 0 else 640
        in_w = shape[3] if len(shape) >= 4 and isinstance(shape[3], int) and shape[3] > 0 else 640
        self._input_size = (in_w, in_h)
        self.name = f"onnx:{model_file.name}"

    def detect(self, jpeg_bytes: bytes) -> list[Detection]:
        from PIL import Image

        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            orig_size = img.size
            tensor, scale, pad_x, pad_y = letterbox_image(img, target_size=self._input_size)

        with self._lock:
            outputs = self._session.run(None, {self._input_name: tensor})

        if not outputs:
            return []
        return decode_yolo_output(
            outputs[0],
            confidence=self._confidence,
            orig_size=orig_size,
            scale=scale,
            pad_x=pad_x,
            pad_y=pad_y,
        )


class UltralyticsDetector:
    """Optional Ultralytics YOLO backend (useful on PCs with NVIDIA CUDA)."""

    def __init__(self, cfg: DetectionConfig) -> None:
        try:
            from ultralytics import YOLO  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "Backend 'ultralytics' requires the 'ultralytics' package. "
                "Install it or set detection.backend to 'onnx' in config.json."
            ) from exc

        self._confidence = cfg.confidence
        self._lock = threading.Lock()
        self._model = YOLO(cfg.model_path)
        self.name = f"ultralytics:{Path(cfg.model_path).name}"

    def detect(self, jpeg_bytes: bytes) -> list[Detection]:
        from PIL import Image

        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            rgb = img.convert("RGB")
        with self._lock:
            results = self._model.predict(
                rgb,
                classes=[_PERSON_CLASS_ID],
                conf=self._confidence,
                verbose=False,
            )
        detections: list[Detection] = []
        if not results:
            return detections
        boxes = results[0].boxes
        if boxes is None:
            return detections
        for xyxy, conf in zip(boxes.xyxy.tolist(), boxes.conf.tolist()):
            detections.append(Detection(xyxy[0], xyxy[1], xyxy[2], xyxy[3], float(conf)))
        return detections


def create_detector(cfg: DetectionConfig) -> PersonDetector:
    """Instantiate the configured person detection backend."""
    backend = cfg.backend.strip().lower()
    if backend == "onnx":
        return OnnxYoloDetector(cfg)
    if backend == "ultralytics":
        return UltralyticsDetector(cfg)
    raise ValueError(f"Unsupported detection backend: {cfg.backend!r} (expected 'onnx' or 'ultralytics').")
