# SPDX-License-Identifier: GPL-3.0-only
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image
import cv2

from app.services.analysis import detect_faces_detailed
from app.services import face_engine
from app.core.config import settings


class FaceDetectionPathTests(unittest.TestCase):
    def test_face_detection_decodes_unicode_paths_without_cv2_imread(self):
        old_value = settings.enable_face_detection
        settings.enable_face_detection = True
        try:
            with tempfile.TemporaryDirectory(prefix="graphsieve-тест-") as directory:
                image_path = Path(directory) / "фото-с-кириллицей.jpg"
                Image.new("RGB", (96, 96), (120, 130, 140)).save(image_path, format="JPEG")
                class EmptyDetector:
                    def detect(self, image):
                        self.image_shape = image.shape
                        return None, None

                with patch.object(cv2, "imread", side_effect=AssertionError("cv2.imread must not be used")):
                    with patch.object(face_engine, "_get_runtime", return_value=(EmptyDetector(), object())):
                        faces, status, message = detect_faces_detailed(str(image_path))
            self.assertEqual(status, "completed", message)
            self.assertEqual(faces, [])
        finally:
            settings.enable_face_detection = old_value


if __name__ == "__main__":
    unittest.main()
