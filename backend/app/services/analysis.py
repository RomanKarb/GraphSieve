# SPDX-License-Identifier: GPL-3.0-only
from pathlib import Path
import threading
from app.core.config import settings

_RAPID_OCR = None
_RAPID_OCR_LOCK = threading.RLock()


def extract_ocr_blocks_detailed(path: str) -> tuple[str, str, str, list[dict]]:
    """Recognize Russian/English text and return normalized selectable rectangles."""
    if not settings.enable_ocr:
        return "", "skipped", "OCR отключён в настройках.", []
    try:
        from PIL import Image, ImageOps
        import numpy as np
        with Image.open(path) as source:
            image = ImageOps.exif_transpose(source).convert("RGB")
            width, height = image.size
            pixels = np.asarray(image)
    except Exception as exc:
        return "", "error", f"Не удалось открыть изображение для OCR: {exc}", []

    # RapidOCR ONNX runtime is optional and lazy. Missing package/weights fall
    # back to the configured Tesseract binary without a network dependency.
    try:
        from rapidocr_onnxruntime import RapidOCR
        global _RAPID_OCR
        with _RAPID_OCR_LOCK:
            if _RAPID_OCR is None:
                _RAPID_OCR = RapidOCR()
            engine = _RAPID_OCR
        result, _elapsed = engine(pixels)
        blocks, text_lines = [], []
        for item in result or []:
            if not item or len(item) < 3:
                continue
            polygon, recognized, confidence = item[0], str(item[1] or "").strip(), float(item[2] or 0)
            if not recognized:
                continue
            xs = [float(point[0]) for point in polygon]
            ys = [float(point[1]) for point in polygon]
            left, top, right, bottom = min(xs), min(ys), max(xs), max(ys)
            blocks.append({
                "text": recognized,
                "x": max(0.0, min(1.0, left / max(1, width))),
                "y": max(0.0, min(1.0, top / max(1, height))),
                "width": max(0.0, min(1.0, (right-left) / max(1, width))),
                "height": max(0.0, min(1.0, (bottom-top) / max(1, height))),
                "confidence": max(0.0, min(1.0, confidence)),
            })
            text_lines.append(recognized)
        return "\\n".join(text_lines), "completed", "RapidOCR ONNX: rus+eng.", blocks
    except Exception:
        pass

    try:
        import pytesseract
        from pytesseract import Output
        from app.services.modules import module_registry
        if not module_registry.is_enabled('tesseract'):
            return "", "unavailable", "RapidOCR недоступен, а модуль Tesseract отключён.", []
        configured = module_registry.state.get('paths', {}).get('tesseract')
        if configured and Path(configured).is_file():
            pytesseract.pytesseract.tesseract_cmd = configured
        elif settings.tesseract_cmd and Path(settings.tesseract_cmd).is_file():
            pytesseract.pytesseract.tesseract_cmd = settings.tesseract_cmd
        else:
            binary = module_registry.binary_path('tesseract', 'tesseract')
            if not binary or not Path(binary).is_file():
                return "", "unavailable", "Не найдены локальные OCR-модели RapidOCR или исполняемый файл Tesseract.", []
            pytesseract.pytesseract.tesseract_cmd = binary
        try:
            data = pytesseract.image_to_data(pixels, lang='rus+eng', output_type=Output.DICT)
        except Exception as exc:
            return "", "unavailable", f"Для Tesseract обязателен языковой пакет rus+eng: {exc}", []
        lines = {}
        for index, value in enumerate(data.get('text', [])):
            recognized = str(value or '').strip()
            if not recognized:
                continue
            try:
                confidence = max(0.0, min(1.0, float(data['conf'][index]) / 100.0))
            except (TypeError, ValueError, KeyError):
                confidence = 0.0
            key = (data.get('block_num', [0])[index], data.get('par_num', [0])[index],
                   data.get('line_num', [0])[index])
            entry = lines.setdefault(key, {"words": [], "left": [], "top": [], "right": [], "bottom": [], "confidence": []})
            left, top = int(data['left'][index]), int(data['top'][index])
            entry['words'].append(recognized); entry['left'].append(left); entry['top'].append(top)
            entry['right'].append(left + int(data['width'][index]))
            entry['bottom'].append(top + int(data['height'][index]))
            entry['confidence'].append(confidence)
        blocks = []
        for entry in lines.values():
            text_line = " ".join(entry['words']).strip()
            if not text_line:
                continue
            left, top = min(entry['left']), min(entry['top'])
            right, bottom = max(entry['right']), max(entry['bottom'])
            blocks.append({
                "text": text_line,
                "x": max(0.0, min(1.0, left / max(1, width))),
                "y": max(0.0, min(1.0, top / max(1, height))),
                "width": max(0.0, min(1.0, (right-left) / max(1, width))),
                "height": max(0.0, min(1.0, (bottom-top) / max(1, height))),
                "confidence": sum(entry['confidence']) / max(1, len(entry['confidence'])),
            })
        return "\\n".join(block['text'] for block in blocks), "completed", "Tesseract rus+eng.", blocks
    except Exception as exc:
        return "", "error", f"Ошибка локального OCR: {exc}", []


def extract_ocr_detailed(path: str) -> tuple[str, str, str]:
    """Run OCR and return text, truthful status, and a diagnostic message."""
    if not settings.enable_ocr:
        return "", "skipped", "OCR отключён в настройках."
    try:
        import pytesseract
        from PIL import Image
        from app.services.modules import module_registry
    except Exception as exc:
        return "", "unavailable", f"Не удалось загрузить OCR-зависимости: {exc}"

    try:
        if not module_registry.is_enabled('tesseract'):
            return "", "unavailable", (
                "OCR включён в настройках анализа, но модуль Tesseract отключён в «Настройки → Модули»."
            )
        configured=module_registry.state.get('paths',{}).get('tesseract')
        if configured and Path(configured).is_file():
            pytesseract.pytesseract.tesseract_cmd=configured
        elif settings.tesseract_cmd and Path(settings.tesseract_cmd).is_file():
            pytesseract.pytesseract.tesseract_cmd=settings.tesseract_cmd
        else:
            binary=module_registry.binary_path('tesseract','tesseract')
            if not binary or not Path(binary).is_file():
                return "", "unavailable", "Исполняемый файл Tesseract не найден. Укажи путь в «Настройки → Модули»."
            pytesseract.pytesseract.tesseract_cmd=binary
        with Image.open(path) as image:
            image.thumbnail((2200, 2200))
            try:
                text=pytesseract.image_to_string(image, lang='rus+eng').strip()
            except Exception:
                text=pytesseract.image_to_string(image, lang='eng').strip()
        return text, "completed", "Текст распознан." if text else "OCR выполнен; текст на изображении не обнаружен."
    except Exception as exc:
        return "", "error", f"Ошибка Tesseract: {exc}"


def extract_ocr(path: str) -> str:
    """Compatibility wrapper for callers that only need the recognized text."""
    text, _status, _message, _blocks = extract_ocr_blocks_detailed(path)
    return text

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
