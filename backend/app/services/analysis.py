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

def detect_faces_detailed(path: str) -> tuple[list[dict], str, str]:
    """Run optional anonymous face detection and report failures separately from no faces."""
    if not settings.enable_face_detection:
        return [], "skipped", "Обнаружение лиц отключено в настройках."
    try:
        import cv2
        import numpy as np

        # cv2.imread() is unreliable for non-ASCII Windows paths. Decode bytes
        # explicitly first; this also makes paths on mounted/network volumes safer.
        image = None
        decode_error = ""
        try:
            encoded = np.fromfile(str(path), dtype=np.uint8)
            if encoded.size:
                image = cv2.imdecode(encoded, cv2.IMREAD_COLOR)
        except Exception as exc:
            decode_error = str(exc)

        # Some formats have a Pillow decoder even when this OpenCV build does not.
        if image is None:
            try:
                from PIL import Image
                import numpy as np
                with Image.open(path) as source:
                    rgb = np.asarray(source.convert("RGB"))
                image = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
            except Exception as exc:
                detail = f"OpenCV: {decode_error or 'не удалось декодировать файл'}; Pillow: {exc}"
                return [], "error", f"Не удалось декодировать изображение для обнаружения лиц ({Path(path).name}): {detail}"
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        cascade_path = str(Path(cv2.data.haarcascades) / 'haarcascade_frontalface_default.xml')
        detector = cv2.CascadeClassifier(cascade_path)
        if detector.empty():
            return [], "unavailable", f"Не найдена каскадная модель OpenCV: {cascade_path}"
        faces = detector.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=5, minSize=(36,36))
        return (
            [{'x':int(x),'y':int(y),'width':int(w),'height':int(h)} for x,y,w,h in faces],
            "completed",
            "Лица обнаружены." if len(faces) else "Лица на изображении не обнаружены."
        )
    except Exception as exc:
        return [], "error", f"Ошибка OpenCV при обнаружении лиц: {exc}"


def detect_faces(path: str):
    """Compatibility wrapper for callers that only need face rectangles."""
    faces, _status, _message = detect_faces_detailed(path)
    return faces
