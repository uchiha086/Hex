"""Screen capture, OCR recognition (RapidOCR or Windows native WinRT OCR), and RapidFuzz matching."""

from __future__ import annotations

import asyncio
from difflib import SequenceMatcher
from typing import Any

import numpy as np
from PIL import Image, ImageGrab

try:
    import mss
except ImportError:  # pragma: no cover
    mss = None

try:
    from rapidfuzz import fuzz, process
except ImportError:  # pragma: no cover
    fuzz = None
    process = None

from card_detector import CardBox, CardDetector, is_onnxruntime_safe
from data_loader import HexDataset


def capture_fullscreen() -> Image.Image:
    """Capture primary monitor using mss if available, otherwise PIL.ImageGrab."""
    if mss is not None:
        with mss.mss() as sct:
            monitor = sct.monitors[1]
            shot = sct.grab(monitor)
            return Image.frombytes("RGB", shot.size, shot.rgb)
    return ImageGrab.grab().convert("RGB")


class _WinrtOcrBackend:
    """Fallback OCR using Windows built-in WinRT Media.Ocr (zero ONNX dependency)."""

    def __init__(self) -> None:
        from winrt.windows.globalization import Language
        from winrt.windows.media.ocr import OcrEngine

        lang = Language("zh-Hans-CN")
        if OcrEngine.is_language_supported(lang):
            self.engine = OcrEngine.try_create_from_language(lang)
        else:
            self.engine = OcrEngine.try_create_from_user_profile_languages()
        if self.engine is None:
            raise RuntimeError("Windows WinRT OcrEngine initialization failed.")

    def recognize(self, crop: Image.Image) -> list[str]:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self._recognize_async(crop))
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, self._recognize_async(crop)).result()

    async def _recognize_async(self, crop: Image.Image) -> list[str]:
        from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
        from winrt.windows.storage.streams import DataWriter

        rgba = crop.convert("RGBA")
        w, h = rgba.size
        # WinRT SoftwareBitmap expects BGRA8 pixel layout.
        arr = np.asarray(rgba, dtype=np.uint8)
        bgra = arr[:, :, [2, 1, 0, 3]].tobytes()

        writer = DataWriter()
        writer.write_bytes(bgra)
        buf = writer.detach_buffer()
        bmp = SoftwareBitmap.create_copy_from_buffer(buf, BitmapPixelFormat.BGRA8, w, h, BitmapAlphaMode.PREMULTIPLIED)
        result = await self.engine.recognize_async(bmp)
        lines = []
        for line in result.lines:
            text = line.text.replace(" ", "").strip()
            if text:
                lines.append(text)
        return lines


class _RapidOcrBackend:
    """Primary OCR using RapidOCR (ONNXRuntime)."""

    def __init__(self) -> None:
        from rapidocr_onnxruntime import RapidOCR

        self.ocr = RapidOCR()

    def recognize(self, crop: Image.Image) -> list[str]:
        arr = np.asarray(crop.convert("RGB"))
        result, _ = self.ocr(arr)
        if not result:
            return []
        return [str(item[1]).strip() for item in result if len(item) >= 2 and str(item[1]).strip()]


class AugmentOcrEngine:
    """Runs OCR on detected card crops and fuzzy-matches augment names."""

    def __init__(self, dataset: HexDataset) -> None:
        self.dataset = dataset
        self.detector = CardDetector()
        if is_onnxruntime_safe():
            self.backend = _RapidOcrBackend()
            self.backend_name = "rapidocr-onnx"
        else:
            self.backend = _WinrtOcrBackend()
            self.backend_name = "winrt-ocr"

        self.lookup: dict[str, str] = {name: name for name in dataset.augment_names}
        for alias, target in dataset.aliases.items():
            if target in dataset.augments:
                self.lookup[alias] = target
        self.choices = list(self.lookup.keys())

    def recognize_image(
        self,
        image: Image.Image,
        min_confidence: float = 45.0,
        title_crop_only: bool = False,
    ) -> tuple[list[dict[str, Any]], list[CardBox]]:
        """Detect 3 cards via preset rects first (if available), then grid fallback."""
        has_preset = (image.width, image.height) in self.dataset.resolution_presets
        if has_preset:
            preset_boxes = self.detector.detect(image, presets=self.dataset.resolution_presets, prefer_preset=True)
            preset_matched = self._recognize_boxes(preset_boxes, image, min_confidence=min_confidence, title_crop_only=False)
            if len(preset_matched) >= 2:
                return preset_matched, preset_boxes

        grid_boxes = self.detector.detect(image, presets=None, prefer_preset=False)
        grid_matched = self._recognize_boxes(grid_boxes, image, min_confidence=min_confidence, title_crop_only=title_crop_only)
        return grid_matched, grid_boxes

    def _recognize_boxes(
        self,
        boxes: list[CardBox],
        image: Image.Image,
        min_confidence: float,
        title_crop_only: bool,
    ) -> list[dict[str, Any]]:
        matched: list[dict[str, Any]] = []
        for box in boxes:
            crop = box.crop(image)
            if title_crop_only and box.source != "preset" and crop.height > 80:
                crop = crop.crop((0, int(crop.height * 0.18), crop.width, int(crop.height * 0.68)))
            lines = self.backend.recognize(crop)
            best_name, score, raw_text = self._match_lines(lines, min_confidence=min_confidence)
            if best_name:
                matched.append(
                    {
                        "slot_index": box.slot_index,
                        "augment_name": best_name,
                        "confidence": score,
                        "raw_text": raw_text,
                        "detector_source": box.source,
                        "ocr_backend": self.backend_name,
                    }
                )
        return matched

    def _match_lines(self, lines: list[str], min_confidence: float = 45.0) -> tuple[str | None, float, str]:
        if not lines or not self.choices:
            return None, 0.0, ""

        best_canonical: str | None = None
        best_score = -1.0
        best_raw = " | ".join(lines)

        for line in lines:
            if len(line) < 2:
                continue
            if process is not None and fuzz is not None:
                hit = process.extractOne(line, self.choices, scorer=fuzz.WRatio)
                if hit:
                    matched_key, score, _ = hit
                    if score > best_score:
                        best_score = float(score)
                        best_canonical = self.lookup[matched_key]
                        best_raw = line
            else:
                for key in self.choices:
                    score = SequenceMatcher(None, line, key).ratio() * 100.0
                    if score > best_score:
                        best_score = score
                        best_canonical = self.lookup[key]
                        best_raw = line

        if best_canonical and best_score >= min_confidence:
            return best_canonical, round(best_score, 1), best_raw
        return None, 0.0, best_raw
