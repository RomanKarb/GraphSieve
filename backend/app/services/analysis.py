# SPDX-License-Identifier: GPL-3.0-only
from pathlib import Path
from app.core.config import settings


def extract_ocr(path: str) -> str:
    if not settings.enable_ocr:
        return ''
    try:
        import pytesseract
        from PIL import Image
        from app.services.modules import module_registry
        if not module_registry.is_enabled('tesseract'):return ''
        configured=module_registry.state.get('paths',{}).get('tesseract')
        if configured and Path(configured).is_file():pytesseract.pytesseract.tesseract_cmd=configured
        elif settings.tesseract_cmd and Path(settings.tesseract_cmd).is_file():pytesseract.pytesseract.tesseract_cmd=settings.tesseract_cmd
        else:pytesseract.pytesseract.tesseract_cmd=module_registry.binary_path('tesseract','tesseract')
        with Image.open(path) as image:
            image.thumbnail((2200, 2200))
            try:
                return pytesseract.image_to_string(image, lang='rus+eng').strip()
            except Exception:
                return pytesseract.image_to_string(image, lang='eng').strip()
    except Exception:
        return ''


def detect_faces(path: str):
    """Optional anonymous face-region detection. It does not identify people."""
    if not settings.enable_face_detection:
        return []
    try:
        import cv2
        image = cv2.imread(str(path))
        if image is None:
            return []
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        cascade_path = str(Path(cv2.data.haarcascades) / 'haarcascade_frontalface_default.xml')
        detector = cv2.CascadeClassifier(cascade_path)
        faces = detector.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=5, minSize=(36,36))
        return [{'x':int(x),'y':int(y),'width':int(w),'height':int(h)} for x,y,w,h in faces]
    except Exception:
        return []
