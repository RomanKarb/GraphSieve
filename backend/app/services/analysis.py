# SPDX-License-Identifier: GPL-3.0-only
"""Local OCR and face-analysis adapters. Heavy dependencies are loaded lazily."""
from __future__ import annotations
import gc
import logging
import os
import re
import threading
from pathlib import Path
from typing import Any
from app.core.config import settings
from app.services.modules import module_registry

logger = logging.getLogger(__name__)
_RAPID_OCR = None
_RAPID_OCR_LOCK = threading.RLock()
RAPID_CYRILLIC_MODEL = "cyrillic_PP-OCRv3_rec_mobile.onnx"
OCR_DET_UNCLIP_RATIO = 2.0


def normalize_ocr_text(value: Any) -> str:
    """Convert serialized newline escapes (including double-escaped JSON text) to line breaks."""
    text = str(value or "")
    text = re.sub(r"\\+r\\+n", "\n", text)
    text = re.sub(r"\\+[nr]", "\n", text)
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _ensure_ocr_resolution(image):
    """Apply the OCR profile's hard bounds without upscaling small source images."""
    from app.services.media_preview import limit_image
    return limit_image(image, "ocr")


def _ocr_pixels(path: str):
    """Encode the original/RAW as bounded JPEG-92 entirely in memory for OCR."""
    import numpy as np
    from io import BytesIO
    from PIL import Image, ImageEnhance, ImageOps
    from app.services.media_preview import prepare_media_image_bytes
    encoded = prepare_media_image_bytes(path, "ocr")
    with Image.open(BytesIO(encoded)) as image:
        rgb = image.convert("RGB")
        gray = rgb.convert("L")
        low, high = gray.getextrema()
        gray.close()
        # Only stretch genuinely low-dynamic-range scans; preserve already crisp originals.
        if high - low < 200:
            enhanced = ImageOps.autocontrast(rgb, cutoff=0.5)
            rgb.close()
            rgb = enhanced
        sharpened = ImageEnhance.Sharpness(rgb).enhance(1.12)
        rgb.close()
        pixels = np.array(sharpened, copy=True)
        sharpened.close()
    del encoded
    return pixels, int(pixels.shape[1]), int(pixels.shape[0])


def _rapid_ocr_engine():
    """Load RapidOCR with the project-managed Cyrillic recognizer; detector stays default."""
    global _RAPID_OCR
    with _RAPID_OCR_LOCK:
        if _RAPID_OCR is not None:
            return _RAPID_OCR
        model_path = module_registry.model_path("rapidocr_cyrillic")
        dictionary_path = module_registry.model_dictionary_path("rapidocr_cyrillic")
        if not module_registry.ocr_assets_valid():
            if "rapidocr_cyrillic" in module_registry.state.get("disabled", []):
                raise RuntimeError("Кириллическая модель RapidOCR или её словарь отключены в менеджере модулей.")
            if os.environ.get("CI", "").strip().lower() in {"1", "true", "yes", "on"}:
                raise RuntimeError("CI: автозагрузка OCR-модели/словаря пропущена; установи проверенную пару через менеджер модулей.")
            module_registry.install("rapidocr_cyrillic", log=logger.info)
        if not module_registry.ocr_assets_valid():
            raise RuntimeError("Не найдена или повреждена проверенная пара RapidOCR: модель cyrillic_PP-OCRv3_rec_mobile.onnx + cyrillic_dict.txt.")
        from rapidocr_onnxruntime import RapidOCR
        # Expand DB text polygons before RapidOCR rectifies/crops them. This protects
        # leading/trailing glyphs; the detector clips expanded polygons to image edges.
        _RAPID_OCR = RapidOCR(
            rec_model_path=str(model_path),
            rec_keys_path=str(dictionary_path),
            det_limit_side_len=2560,
            det_unclip_ratio=OCR_DET_UNCLIP_RATIO,
        )
        return _RAPID_OCR


def _extract_ocr_blocks_detailed_impl(path: str) -> tuple[str, str, str, list[dict]]:
    """Recognize Russian/English text and return normalized selectable rectangles."""
    if not settings.enable_ocr:
        return "", "skipped", "OCR отключён в настройках.", []
    try:
        pixels, width, height = _ocr_pixels(path)
    except Exception as exc:
        return "", "error", f"Не удалось открыть изображение для OCR: {exc}", []

    rapid_error = ""
    try:
        engine = _rapid_ocr_engine()
        result, _elapsed = engine(pixels)
        blocks, text_lines = [], []
        for item in result or []:
            if not item or len(item) < 3:
                continue
            polygon, recognized, confidence = item[0], normalize_ocr_text(item[1]).strip(), float(item[2] or 0)
            if not recognized:
                continue
            points = [(float(point[0]), float(point[1])) for point in polygon]
            left, top = min(p[0] for p in points), min(p[1] for p in points)
            right, bottom = max(p[0] for p in points), max(p[1] for p in points)
            # Keep expanded/unclipped detector geometry inside the source image.
            left, top = max(0.0, min(float(width), left)), max(0.0, min(float(height), top))
            right, bottom = max(left, min(float(width), right)), max(top, min(float(height), bottom))
            blocks.append({
                "text": recognized,
                "x": left / max(1, width),
                "y": top / max(1, height),
                "width": (right - left) / max(1, width),
                "height": (bottom - top) / max(1, height),
                "confidence": max(0.0, min(1.0, float(confidence))),
            })
            text_lines.append(recognized)
        return normalize_ocr_text("\n".join(text_lines)), "completed", "RapidOCR ONNX: Cyrillic PP-OCRv3 + cyrillic_dict.txt (rus+eng).", blocks
    except Exception as exc:
        rapid_error = str(exc)
        logger.warning("RapidOCR Cyrillic recognition unavailable; trying Tesseract fallback: %s", exc)

    try:
        import pytesseract
        from pytesseract import Output
        if not module_registry.is_enabled("tesseract"):
            detail = f"RapidOCR: {rapid_error}. " if rapid_error else ""
            return "", "unavailable", detail + "Модуль Tesseract отключён или не установлен.", []
        configured = module_registry.state.get("paths", {}).get("tesseract")
        if configured and Path(configured).is_file():
            pytesseract.pytesseract.tesseract_cmd = configured
        elif settings.tesseract_cmd and Path(settings.tesseract_cmd).is_file():
            pytesseract.pytesseract.tesseract_cmd = settings.tesseract_cmd
        else:
            binary = module_registry.binary_path("tesseract", "tesseract")
            if not binary or not Path(binary).is_file():
                detail = f"RapidOCR: {rapid_error}. " if rapid_error else ""
                return "", "unavailable", detail + "Не найдены кириллическая модель RapidOCR или исполняемый файл Tesseract.", []
            pytesseract.pytesseract.tesseract_cmd = binary
        data = pytesseract.image_to_data(pixels, lang="rus+eng", output_type=Output.DICT)
        lines = {}
        for index, value in enumerate(data.get("text", [])):
            recognized = normalize_ocr_text(value).strip()
            if not recognized:
                continue
            try:
                confidence = max(0.0, min(1.0, float(data["conf"][index]) / 100.0))
            except (TypeError, ValueError, KeyError):
                confidence = 0.0
            key = (int(data["block_num"][index]), int(data["par_num"][index]), int(data["line_num"][index]))
            line = lines.setdefault(key, {"words": [], "left": [], "top": [], "right": [], "bottom": [], "confidence": []})
            line["words"].append(recognized)
            left, top = int(data["left"][index]), int(data["top"][index])
            line["left"].append(left)
            line["top"].append(top)
            line["right"].append(left + int(data["width"][index]))
            line["bottom"].append(top + int(data["height"][index]))
            line["confidence"].append(confidence)
        blocks = []
        for line in lines.values():
            left, top = min(line["left"]), min(line["top"])
            right, bottom = max(line["right"]), max(line["bottom"])
            blocks.append({
                "text": " ".join(line["words"]),
                "x": max(0.0, min(1.0, left / max(1, width))),
                "y": max(0.0, min(1.0, top / max(1, height))),
                "width": max(0.0, min(1.0, (right - left) / max(1, width))),
                "height": max(0.0, min(1.0, (bottom - top) / max(1, height))),
                "confidence": sum(line["confidence"]) / max(1, len(line["confidence"])),
            })
        status_message = "Tesseract rus+eng." if not rapid_error else f"Tesseract rus+eng (fallback после RapidOCR: {rapid_error[:160]})."
        return normalize_ocr_text("\n".join(block["text"] for block in blocks)), "completed", status_message, blocks
    except Exception as exc:
        detail = f"RapidOCR: {rapid_error}. " if rapid_error else ""
        return "", "unavailable", detail + f"Для Tesseract необходимы языковые данные rus+eng: {exc}", []


def extract_ocr_blocks_detailed(path: str) -> tuple[str, str, str, list[dict]]:
    """Run bounded, Cyrillic-aware OCR and release per-image buffers immediately."""
    try:
        return _extract_ocr_blocks_detailed_impl(path)
    finally:
        from app.services.media_preview import should_collect_image_garbage
        if should_collect_image_garbage(path):
            gc.collect()


def extract_ocr_detailed(path: str) -> tuple[str, str, str]:
    """Compatibility entry point; use the same Cyrillic-capable OCR pipeline."""
    text, status, message, _blocks = extract_ocr_blocks_detailed(path)
    return normalize_ocr_text(text), status, message


def extract_ocr(path: str) -> str:
    """Compatibility wrapper for callers that only need the recognized text."""
    text, _status, _message = extract_ocr_detailed(path)
    return normalize_ocr_text(text)


def detect_faces_detailed(path: str, media_id: int | None = None, frame_time: float | None = None):
    """Run YuNet detection, alignment and local face-crop persistence."""
    if not settings.enable_face_detection:
        return [], "skipped", "Обнаружение лиц отключено в настройках."
    from app.services.face_engine import detect_faces_detailed as detect_yunet
    return detect_yunet(path, media_id=media_id, frame_time=frame_time)


def detect_faces(path: str):
    """Compatibility wrapper for callers that only need face rectangles."""
    faces, _status, _message = detect_faces_detailed(path)
    return faces
