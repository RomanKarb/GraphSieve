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
)


class FaceEngineUnitTests(unittest.TestCase):
    def test_feature_is_normalized_and_128_values_are_round_tripped(self):
        raw = np.arange(1, 129, dtype=np.float32)
        normalized = normalized_feature(raw)
        self.assertAlmostEqual(float(np.linalg.norm(normalized)), 1.0, places=6)
        blob = feature_to_blob(normalized)
        restored = feature_from_blob(blob)
        self.assertIsNotNone(restored)
        self.assertEqual(restored.shape, (128,))
        np.testing.assert_allclose(restored, normalized, rtol=1e-6, atol=1e-7)

    def test_empty_or_wrong_size_embedding_is_rejected(self):
        with self.assertRaises(ValueError):
            normalized_feature(np.zeros(128, dtype=np.float32))
        self.assertIsNone(feature_from_blob(np.zeros(64, dtype=np.float32).tobytes()))
        self.assertIsNone(feature_from_blob(b""))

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
        self.assertEqual(MODEL_MANIFEST["sface"]["size"], 38696353)
        self.assertEqual(
            MODEL_MANIFEST["sface"]["sha256"],
            "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79",
        )


if __name__ == "__main__":
    unittest.main()
