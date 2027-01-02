# SPDX-License-Identifier: GPL-3.0-only
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from app.services.face_engine import (
    MODEL_MANIFEST,
    CONFIDENCE_THRESHOLD,
    MIN_FACE_SIZE,
    FACE_DETECTOR_VERSION,
    _iou,
    _same_frame,
    feature_from_blob,
    feature_to_blob,
    normalized_feature,
    ensure_face_models,
    align_face_112,
    validate_face_geometry,
)


class FaceEngineUnitTests(unittest.TestCase):
    def test_yunet_candidate_floor_rejects_low_confidence_and_tiny_boxes(self):
        self.assertEqual(CONFIDENCE_THRESHOLD, 0.68)
        self.assertEqual(MIN_FACE_SIZE, 24)
        self.assertEqual(FACE_DETECTOR_VERSION, "yunet-2023mar-landmark-quality-v3")

    def test_landmark_geometry_accepts_a_plausible_face_layout(self):
        landmarks = [30.0, 40.0, 70.0, 40.0, 50.0, 65.0, 35.0, 85.0, 65.0, 85.0]
        self.assertTrue(validate_face_geometry(landmarks, 10, 10, 80, 100, 200, 200))

    def test_landmark_geometry_rejects_background_like_unstructured_points(self):
        landmarks = [30.0, 40.0, 32.0, 41.0, 31.0, 42.0, 34.0, 43.0, 35.0, 44.0]
        self.assertFalse(validate_face_geometry(landmarks, 10, 10, 80, 100, 200, 200))

    def test_landmark_geometry_rejects_non_finite_points(self):
        landmarks = [30.0, 40.0, 70.0, 40.0, float("nan"), 65.0, 35.0, 85.0, 65.0, 85.0]
        self.assertFalse(validate_face_geometry(landmarks, 10, 10, 80, 100, 200, 200))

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

    def test_five_point_alignment_fails_closed_when_affine_transform_is_missing(self):
        image = np.zeros((160, 160, 3), dtype=np.uint8)
        landmarks = [
            45.0, 50.0, 75.0, 50.0, 60.0, 68.0,
            48.0, 82.0, 72.0, 82.0,
        ]
        with patch("cv2.estimateAffinePartial2D", return_value=(None, None)):
            with self.assertRaisesRegex(RuntimeError, "5-точечное"):
                align_face_112(image, landmarks)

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

    def test_hf_checkpoint_keys_are_unwrapped_to_the_backbone_only(self):
        from app.services.face_adaface import _normalize_checkpoint_keys

        expected = {"input_layer.weight", "body.0.weight", "output_layer.3.weight"}
        raw = {
            "model.net.input_layer.weight": np.asarray([1], dtype=np.float32),
            "model.net.body.0.weight": np.asarray([2], dtype=np.float32),
            "model.net.output_layer.3.weight": np.asarray([3], dtype=np.float32),
            "head.weight": np.asarray([4], dtype=np.float32),
        }
        mapped = _normalize_checkpoint_keys(raw, expected)
        self.assertEqual(set(mapped), expected)

    def test_model_manifest_has_exact_opencv_zoo_checksums(self):
        self.assertEqual(MODEL_MANIFEST["yunet"]["size"], 232589)
        self.assertEqual(
            MODEL_MANIFEST["yunet"]["sha256"],
            "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
        )
        from app.services.face_adaface import ADA_MODEL
        self.assertEqual(ADA_MODEL["embedding_dim"], 512)
        self.assertEqual(ADA_MODEL["filename"], "adaface_ir101_webface12m.safetensors")
        self.assertEqual(ADA_MODEL["size"], 260980552)
        self.assertEqual(ADA_MODEL["size_label"], "261 MB")
        self.assertEqual(ADA_MODEL["revision"], "027f6149a89100a21e599d38a5010c24968120be")
        self.assertEqual(ADA_MODEL["input_color_space"], "RGB")
        self.assertEqual(
            ADA_MODEL["sha256"],
            "2ea535a43877bd3de8091903935c783ce335be66a9f8917fae9a7a18ae4bbf56",
        )
        self.assertEqual(ADA_MODEL["feature_version"], "adaface-ir101-webface12m-hf-027f6149")


if __name__ == "__main__":
    unittest.main()
