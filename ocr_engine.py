"""Screen capture, OCR recognition (RapidOCR or Windows native WinRT OCR), and RapidFuzz matching."""

from __future__ import annotations

import asyncio
from difflib import SequenceMatcher
import threading
from typing import Any

import numpy as np
from PIL import Image, ImageGrab, ImageOps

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
from window_tracker import get_lol_game_client_rect


def capture_fullscreen() -> Image.Image:
    """Capture primary monitor using mss if available, otherwise PIL.ImageGrab."""
    if mss is not None:
        with mss.mss() as sct:
            monitor = sct.monitors[1]
            shot = sct.grab(monitor)
            return Image.frombytes("RGB", shot.size, shot.rgb)
    return ImageGrab.grab().convert("RGB")


def capture_game_or_fullscreen() -> tuple[Image.Image, tuple[int, int], bool]:
    """Capture League game client rect if running (supports windowed/multi-monitor), else primary screen."""
    rect = get_lol_game_client_rect()
    if rect is not None and rect.width >= 320 and rect.height >= 240:
        if mss is not None:
            with mss.mss() as sct:
                region = {"left": rect.left, "top": rect.top, "width": rect.width, "height": rect.height}
                shot = sct.grab(region)
                return Image.frombytes("RGB", shot.size, shot.rgb), (rect.left, rect.top), True
        img = ImageGrab.grab(bbox=(rect.left, rect.top, rect.right, rect.bottom)).convert("RGB")
        return img, (rect.left, rect.top), True
    return capture_fullscreen(), (0, 0), False


def _preprocess_crop(crop: Image.Image) -> Image.Image:
    """Upscale tiny crops and apply mild autocontrast for clearer Chinese OCR on glowing cards."""
    rgb = crop.convert("RGB")
    if rgb.height < 64 and rgb.width > 0 and rgb.height > 0:
        scale = min(2.0, 64.0 / rgb.height)
        rgb = rgb.resize((int(rgb.width * scale), int(rgb.height * scale)), Image.Resampling.BICUBIC)
    return ImageOps.autocontrast(rgb, cutoff=1)


class _WinrtOcrBackend:
    """Fallback OCR using Windows built-in WinRT Media.Ocr (zero ONNX dependency)."""

    def __init__(self) -> None:
        from winrt.windows.globalization import Language
        from winrt.windows.media.ocr import OcrEngine

        self._lock = threading.Lock()
        lang = Language("zh-Hans-CN")
        if OcrEngine.is_language_supported(lang):
            self.engine = OcrEngine.try_create_from_language(lang)
        else:
            self.engine = OcrEngine.try_create_from_user_profile_languages()
        if self.engine is None:
            raise RuntimeError("Windows WinRT OcrEngine initialization failed.")

    def recognize(self, crop: Image.Image) -> list[str]:
        with self._lock:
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
        """Detect 3-card or 4-card (special match) layouts via ONNX/preset/grid with automatic fallback."""
        by_slot: dict[int, dict[str, Any]] = {}
        active_boxes: list[CardBox] = []

        # 1) Try standard 3-card preset first (if resolution matches)
        has_preset = (image.width, image.height) in self.dataset.resolution_presets
        if has_preset:
            preset_boxes = self.detector.detect(image, presets=self.dataset.resolution_presets, prefer_preset=True)
            preset_matched = self._recognize_boxes(preset_boxes, image, min_confidence=min_confidence, title_crop_only=False)
            for item in preset_matched:
                by_slot[int(item["slot_index"])] = item
            active_boxes = preset_boxes
            if len(by_slot) >= len(preset_boxes) and len(preset_boxes) >= 3:
                return [by_slot[k] for k in sorted(by_slot)], active_boxes

        # 2) Try detector (ONNX 3/4 cards) or 3-card grid
        grid_boxes = self.detector.detect(image, presets=None, prefer_preset=False)
        if not active_boxes or len(grid_boxes) == 4:
            active_boxes = grid_boxes
            if len(grid_boxes) == 4:
                by_slot.clear()

        missing_boxes = [b for b in grid_boxes if b.slot_index not in by_slot] if by_slot else grid_boxes
        if missing_boxes:
            grid_matched = self._recognize_boxes(missing_boxes, image, min_confidence=min_confidence, title_crop_only=title_crop_only)
            for item in grid_matched:
                slot = int(item["slot_index"])
                if slot not in by_slot or item["confidence"] > by_slot[slot]["confidence"]:
                    by_slot[slot] = item

        # 3) If 3-card layout matched fewer than 3 cards, probe 4-card special-match layout
        if len(active_boxes) == 3 and len(by_slot) < 3:
            if (image.width, image.height) in self.dataset.resolution_presets_4:
                boxes_4 = [
                    CardBox(slot_index=i, x1=x1, y1=y1, x2=x2, y2=y2, confidence=1.0, source="preset4")
                    for i, (x1, y1, x2, y2) in enumerate(self.dataset.resolution_presets_4[(image.width, image.height)])
                ]
            else:
                boxes_4 = self.detector.fallback_grid_boxes_4(image.width, image.height)
            matched_4 = self._recognize_boxes(boxes_4, image, min_confidence=min_confidence, title_crop_only=title_crop_only)
            if len(matched_4) > len(by_slot):
                by_slot = {int(item["slot_index"]): item for item in matched_4}
                active_boxes = boxes_4

        # 4) If N-1 of N cards matched with title_crop_only, retry the single missing slot on full card crop
        if title_crop_only and len(active_boxes) in (3, 4) and len(by_slot) == len(active_boxes) - 1:
            still_missing = [b for b in active_boxes if b.slot_index not in by_slot]
            if still_missing:
                retry_matched = self._recognize_boxes(still_missing, image, min_confidence=min_confidence, title_crop_only=False)
                for item in retry_matched:
                    by_slot[int(item["slot_index"])] = item

        return [by_slot[k] for k in sorted(by_slot)], active_boxes

    def _recognize_boxes(
        self,
        boxes: list[CardBox],
        image: Image.Image,
        min_confidence: float,
        title_crop_only: bool,
    ) -> list[dict[str, Any]]:
        slot_candidates: list[tuple[CardBox, list[tuple[str, float, str]]]] = []
        for box in boxes:
            crop = box.crop(image)
            if title_crop_only and box.source != "preset" and crop.height > 80:
                crop = crop.crop((0, int(crop.height * 0.12), crop.width, int(crop.height * 0.72)))
            lines = self.backend.recognize(_preprocess_crop(crop))
            cands = self._match_lines_top_k(lines, min_confidence=min_confidence, strict=title_crop_only, k=3)
            if cands:
                slot_candidates.append((box, cands))

        # Global greedy assignment to prevent duplicate augment names across slots
        flat: list[tuple[float, int, CardBox, str, str]] = []
        for box, cands in slot_candidates:
            for name, score, raw_text in cands:
                flat.append((score, box.slot_index, box, name, raw_text))
        flat.sort(key=lambda x: x[0], reverse=True)

        used_slots: set[int] = set()
        used_names: set[str] = set()
        matched: list[dict[str, Any]] = []
        for score, slot_idx, box, name, raw_text in flat:
            if slot_idx in used_slots or name in used_names:
                continue
            used_slots.add(slot_idx)
            used_names.add(name)
            matched.append(
                {
                    "slot_index": slot_idx,
                    "augment_name": name,
                    "confidence": score,
                    "raw_text": raw_text,
                    "detector_source": box.source,
                    "ocr_backend": self.backend_name,
                }
            )
        matched.sort(key=lambda m: int(m["slot_index"]))
        return matched

    def _match_lines(self, lines: list[str], min_confidence: float = 45.0, strict: bool = False) -> tuple[str | None, float, str]:
        top = self._match_lines_top_k(lines, min_confidence=min_confidence, strict=strict, k=1)
        if top:
            return top[0]
        return None, 0.0, " | ".join(lines) if lines else ""

    def _match_lines_top_k(
        self,
        lines: list[str],
        min_confidence: float = 45.0,
        strict: bool = False,
        k: int = 3,
    ) -> list[tuple[str, float, str]]:
        if not lines or not self.choices:
            return []

        cleaned = [ln.replace(" ", "").strip() for ln in lines if ln.strip()]
        candidates = list(cleaned)
        for i in range(len(cleaned) - 1):
            joined = cleaned[i] + cleaned[i + 1]
            if 2 <= len(joined) <= 16:
                candidates.append(joined)

        best_by_canonical: dict[str, tuple[float, str]] = {}
        for line in candidates:
            if len(line) < 2 or len(line) > 16:
                continue
            if process is not None and fuzz is not None:
                scorer = fuzz.ratio if strict else fuzz.WRatio
                hits = process.extract(line, self.choices, scorer=scorer, limit=k)
                for matched_key, score, _ in hits:
                    sc = float(score)
                    if sc >= min_confidence:
                        canon = self.lookup[matched_key]
                        if canon not in best_by_canonical or sc > best_by_canonical[canon][0]:
                            best_by_canonical[canon] = (round(sc, 1), line)
            else:
                for key in self.choices:
                    sc = SequenceMatcher(None, line, key).ratio() * 100.0
                    if sc >= min_confidence:
                        canon = self.lookup[key]
                        if canon not in best_by_canonical or sc > best_by_canonical[canon][0]:
                            best_by_canonical[canon] = (round(sc, 1), line)

        ranked = sorted(
            ((canon, sc, raw) for canon, (sc, raw) in best_by_canonical.items()),
            key=lambda x: x[1],
            reverse=True,
        )
        return ranked[:k]
