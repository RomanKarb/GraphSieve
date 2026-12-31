# SPDX-License-Identifier: GPL-3.0-only
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from app.services.face_engine import (
    MODEL_MANIFEST,
    _iou,
    _same_frame,
    feature_from_blob,
    feature_to_blob,
    normalized_feature,
    ensure_face_models,
    align_face_112,
)


class FaceEngineUnitTests(unittest.TestCase):
    def test_feature_is_normalized_and_512_values_are_round_tripped(self):
        raw = np.arange(1, 513, dtype=np.float32)
        normalized = normalized_feature(raw)
        self.assertAlmostEqual(float(np.linalg.norm(normalized)), 1.0, places=6)
        blob = feature_to_blob(normalized)
        restored = feature_from_blob(blob)
        self.assertIsNotNone(restored)
        self.assertEqual(restored.shape, (512,))
        np.testing.assert_allclose(restored, normalized, rtol=1e-6, atol=1e-7)

    def test_empty_or_wrong_size_embedding_is_rejected(self):
        with self.assertRaises(ValueError):
            normalized_feature(np.zeros(256, dtype=np.float32))
        self.assertIsNone(feature_from_blob(np.zeros(128, dtype=np.float32).tobytes()))
        self.assertIsNone(feature_from_blob(np.zeros(64, dtype=np.float32).tobytes()))
        self.assertIsNone(feature_from_blob(b""))

    def test_yunet_five_landmarks_align_to_112_square(self):
        image = np.zeros((160, 160, 3), dtype=np.uint8)
        landmarks = [
            45.0, 50.0, 75.0, 50.0, 60.0, 68.0,
            48.0, 82.0, 72.0, 82.0,
        ]
        aligned = align_face_112(image, landmarks)
        self.assertEqual(aligned.shape, (112, 112, 3))

    def test_iou_matches_overlapping_boxes(self):
        existing = SimpleNamespace(x=10, y=10, width=100, height=100)
        same = {"x": 10, "y": 10, "width": 100, "height": 100}
        disjoint = {"x": 500, "y": 500, "width": 40, "height": 40}
        self.assertAlmostEqual(_iou(existing, same), 1.0)
        self.assertEqual(_iou(existing, disjoint), 0.0)

    def test_video_frame_identity_uses_timestamp(self):
        existing = SimpleNamespace(frame_time=12.0)
        self.assertTrue(_same_frame(existing, {"frame_time": 12.2}))
        self.assertFalse(_same_frame(existing, {"frame_time": 12.5}))
        self.assertFalse(_same_frame(existing, {"frame_time": None}))

    def test_ci_mode_never_attempts_to_download_missing_weights(self):
        with patch.dict(os.environ, {"CI": "true"}):
            with patch("app.services.face_engine.face_models_status", return_value={"ready": False}):
                with patch("app.services.face_engine.urllib.request.urlopen", side_effect=AssertionError("network access is forbidden")):
                    with self.assertRaisesRegex(RuntimeError, "CI/offline"):
                        ensure_face_models()

    def test_model_manifest_has_exact_opencv_zoo_checksums(self):
        self.assertEqual(MODEL_MANIFEST["yunet"]["size"], 232589)
        self.assertEqual(
            MODEL_MANIFEST["yunet"]["sha256"],
            "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
        )
        from app.services.face_adaface import ADA_MODEL
        self.assertEqual(ADA_MODEL["embedding_dim"], 512)
        self.assertEqual(ADA_MODEL["size"], 1526801999)
        self.assertEqual(
            ADA_MODEL["sha256"],
            "0e7a3238d2a50f3fe3860782534928ac7cb2598977cf897f6869fd5ac2493fd0",
        )


if __name__ == "__main__":
    unittest.main()
