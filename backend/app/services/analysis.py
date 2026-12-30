# SPDX-License-Identifier: GPL-3.0-only
from pathlib import Path
from app.core.config import settings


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
    text, _status, _message = extract_ocr_detailed(path)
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
