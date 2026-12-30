# SPDX-License-Identifier: GPL-3.0-only
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image
import cv2

from app.services.analysis import detect_faces_detailed
from app.core.config import settings


class FaceDetectionPathTests(unittest.TestCase):
    def test_face_detection_decodes_unicode_paths_without_cv2_imread(self):
        old_value = settings.enable_face_detection
        settings.enable_face_detection = True
        try:
            with tempfile.TemporaryDirectory(prefix="graphsieve-тест-") as directory:
                image_path = Path(directory) / "фото-с-кириллицей.jpg"
                Image.new("RGB", (96, 96), (120, 130, 140)).save(image_path, format="JPEG")
                with patch.object(cv2, "imread", side_effect=AssertionError("cv2.imread must not be used")):
                    with patch.object(cv2, "CascadeClassifier") as classifier:
                        classifier.return_value.empty.return_value = False
                        classifier.return_value.detectMultiScale.return_value = []
                        faces, status, message = detect_faces_detailed(str(image_path))
            self.assertEqual(status, "completed", message)
            self.assertEqual(faces, [])
        finally:
            settings.enable_face_detection = old_value


if __name__ == "__main__":
    unittest.main()
