"""Card region detector supporting ONNX inference and fixed-ratio fallback."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import numpy as np
from PIL import Image

ort = None


def is_onnxruntime_safe() -> bool:
    """Probe onnxruntime import safely (avoids spawning self when frozen as PyInstaller .exe)."""
    if getattr(sys, "frozen", False):
        try:
            import onnxruntime  # noqa: F401
            return True
        except Exception:
            return False
    try:
        proc = subprocess.run(
            [sys.executable, "-c", "import onnxruntime"],
            capture_output=True,
            timeout=8,
        )
        return proc.returncode == 0
    except Exception:
        return False


DEFAULT_MODEL_DIR = Path(os.environ.get("LOCALAPPDATA", "")) / "HexBox" / "models"


@dataclass
class CardBox:
    """Detected card bounding box in pixel coordinates."""

    slot_index: int
    x1: int
    y1: int
    x2: int
    y2: int
    confidence: float = 1.0
    source: str = "grid"

    def crop(self, image: Image.Image) -> Image.Image:
        return image.crop((self.x1, self.y1, self.x2, self.y2))


def _sigmoid(x: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(x, -40.0, 40.0)))


def _nms(boxes: np.ndarray, scores: np.ndarray, iou_thresh: float) -> list[int]:
    if len(boxes) == 0:
        return []
    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        xx1 = np.maximum(boxes[i, 0], boxes[order[1:], 0])
        yy1 = np.maximum(boxes[i, 1], boxes[order[1:], 1])
        xx2 = np.minimum(boxes[i, 2], boxes[order[1:], 2])
        yy2 = np.minimum(boxes[i, 3], boxes[order[1:], 3])
        w = np.maximum(0.0, xx2 - xx1)
        h = np.maximum(0.0, yy2 - yy1)
        inter = w * h
        area_i = (boxes[i, 2] - boxes[i, 0]) * (boxes[i, 3] - boxes[i, 1])
        area_j = (boxes[order[1:], 2] - boxes[order[1:], 0]) * (boxes[order[1:], 3] - boxes[order[1:], 1])
        iou = inter / np.maximum(area_i + area_j - inter, 1e-6)
        order = order[1:][iou <= iou_thresh]
    return keep


class CardDetector:
    """Locates the 3 ARAM augment cards via ONNX detector or proportional regions."""

    def __init__(self, model_dir: str | Path | None = None) -> None:
        self.model_dir = Path(model_dir) if model_dir else DEFAULT_MODEL_DIR
        self.session = None
        self.config: dict = {}
        self._try_load_onnx()

    def _try_load_onnx(self) -> None:
        global ort
        model_path = self.model_dir / "own-card-detector.onnx"
        cfg_path = self.model_dir / "own-card-detector.json"
        if not model_path.exists():
            return
        if ort is None:
            if not is_onnxruntime_safe():
                return
            import onnxruntime as _ort
            ort = _ort
        try:
            self.session = ort.InferenceSession(str(model_path), providers=["CPUExecutionProvider"])
            if cfg_path.exists():
                self.config = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            self.session = None

    def detect(
        self,
        image: Image.Image,
        presets: dict[tuple[int, int], list[tuple[int, int, int, int]]] | None = None,
        prefer_preset: bool = False,
    ) -> list[CardBox]:
        """Detect card boxes via ONNX, exact resolution presets, or proportional grid."""
        if self.session is not None:
            onnx_boxes = self._detect_onnx(image)
            if len(onnx_boxes) >= 4:
                return sorted(onnx_boxes[:4], key=lambda b: b.x1)
            if len(onnx_boxes) == 3:
                return sorted(onnx_boxes[:3], key=lambda b: b.x1)
        if prefer_preset and presets and (image.width, image.height) in presets:
            return [
                CardBox(slot_index=i, x1=x1, y1=y1, x2=x2, y2=y2, confidence=1.0, source="preset")
                for i, (x1, y1, x2, y2) in enumerate(presets[(image.width, image.height)])
            ]
        return self.fallback_grid_boxes(image.width, image.height)

    def _detect_onnx(self, image: Image.Image) -> list[CardBox]:
        target_size = int(self.config.get("input", {}).get("shape", [1, 3, 512, 512])[2])
        pad_val = int(self.config.get("input", {}).get("padding", 32))
        scale = float(self.config.get("input", {}).get("scale", 1.0 / 255.0))
        stride = int(self.config.get("stride", 8))
        conf_thresh = float(self.config.get("confidence", 0.35))
        nms_iou = float(self.config.get("nmsIou", 0.5))

        rgb = image.convert("RGB")
        orig_w, orig_h = rgb.size
        ratio = min(target_size / orig_w, target_size / orig_h)
        new_w, new_h = int(round(orig_w * ratio)), int(round(orig_h * ratio))
        resized = rgb.resize((new_w, new_h), Image.Resampling.BILINEAR)

        canvas = Image.new("RGB", (target_size, target_size), (pad_val, pad_val, pad_val))
        pad_x = (target_size - new_w) // 2
        pad_y = (target_size - new_h) // 2
        canvas.paste(resized, (pad_x, pad_y))

        arr = np.asarray(canvas, dtype=np.float32) * scale
        inp = np.transpose(arr, (2, 0, 1))[None, ...]

        input_name = self.session.get_inputs()[0].name
        outputs = self.session.run(None, {input_name: inp})
        if len(outputs) < 2:
            return []

        centre_logits = np.squeeze(outputs[0])
        box_logits = np.squeeze(outputs[1])
        probs = _sigmoid(centre_logits)
        ys, xs = np.where(probs >= conf_thresh)
        if len(xs) == 0:
            return []

        boxes: list[list[float]] = []
        scores: list[float] = []
        for y, x in zip(ys, xs):
            cx = (x + 0.5) * stride
            cy = (y + 0.5) * stride
            # Decode LTRB / WH distances from stride-grid predictions.
            if box_logits.shape[0] == 4:
                l, t, r, b = box_logits[:, y, x]
                x1 = (cx - abs(float(l)) * stride - pad_x) / ratio
                y1 = (cy - abs(float(t)) * stride - pad_y) / ratio
                x2 = (cx + abs(float(r)) * stride - pad_x) / ratio
                y2 = (cy + abs(float(b)) * stride - pad_y) / ratio
            else:
                continue
            x1 = max(0.0, min(float(orig_w), x1))
            y1 = max(0.0, min(float(orig_h), y1))
            x2 = max(0.0, min(float(orig_w), x2))
            y2 = max(0.0, min(float(orig_h), y2))
            if x2 - x1 > 40 and y2 - y1 > 40:
                boxes.append([x1, y1, x2, y2])
                scores.append(float(probs[y, x]))

        if not boxes:
            return []
        box_arr = np.array(boxes, dtype=np.float32)
        score_arr = np.array(scores, dtype=np.float32)
        keep = _nms(box_arr, score_arr, nms_iou)
        result = [
            CardBox(
                slot_index=idx,
                x1=int(box_arr[k, 0]),
                y1=int(box_arr[k, 1]),
                x2=int(box_arr[k, 2]),
                y2=int(box_arr[k, 3]),
                confidence=float(score_arr[k]),
                source="onnx",
            )
            for idx, k in enumerate(keep)
        ]
        return sorted(result, key=lambda b: b.x1)

    @staticmethod
    def fallback_grid_boxes(width: int, height: int) -> list[CardBox]:
        """Standard 3-card centered ARAM augment layout ratios with safe margins."""
        regions: Iterable[tuple[float, float, float, float]] = (
            (0.14, 0.20, 0.38, 0.80),
            (0.385, 0.20, 0.615, 0.80),
            (0.62, 0.20, 0.86, 0.80),
        )
        return [
            CardBox(
                slot_index=i,
                x1=int(width * x1),
                y1=int(height * y1),
                x2=int(width * x2),
                y2=int(height * y2),
                confidence=1.0,
                source="grid",
            )
            for i, (x1, y1, x2, y2) in enumerate(regions)
        ]

    @staticmethod
    def fallback_grid_boxes_4(width: int, height: int) -> list[CardBox]:
        """4-card centered ARAM special-match augment layout ratios."""
        regions: Iterable[tuple[float, float, float, float]] = (
            (0.060, 0.20, 0.265, 0.80),
            (0.285, 0.20, 0.490, 0.80),
            (0.510, 0.20, 0.715, 0.80),
            (0.735, 0.20, 0.940, 0.80),
        )
        return [
            CardBox(
                slot_index=i,
                x1=int(width * x1),
                y1=int(height * y1),
                x2=int(width * x2),
                y2=int(height * y2),
                confidence=1.0,
                source="grid4",
            )
            for i, (x1, y1, x2, y2) in enumerate(regions)
        ]
