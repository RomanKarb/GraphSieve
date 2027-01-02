# SPDX-License-Identifier: GPL-3.0-only
import unittest

from app.services.face_recognition_settings import (
    DEFAULT_FACE_RECOGNITION_SETTINGS,
    validate_face_recognition_settings,
)


class FaceRecognitionSettingsValidationTests(unittest.TestCase):
    def test_video_search_is_disabled_by_default(self):
        self.assertFalse(DEFAULT_FACE_RECOGNITION_SETTINGS["video_enabled"])
        self.assertEqual(DEFAULT_FACE_RECOGNITION_SETTINGS["video_frame_limit"], 4)
        self.assertEqual(DEFAULT_FACE_RECOGNITION_SETTINGS["max_keyfaces_per_person"], 2)

    def test_defaults_are_within_declared_ranges(self):
        self.assertEqual(validate_face_recognition_settings({}), DEFAULT_FACE_RECOGNITION_SETTINGS)

    def test_partial_update_preserves_other_values(self):
        current = dict(DEFAULT_FACE_RECOGNITION_SETTINGS, video_enabled=True)
        updated = validate_face_recognition_settings({"video_frame_limit": 6}, current)
        self.assertTrue(updated["video_enabled"])
        self.assertEqual(updated["video_frame_limit"], 6)
        self.assertEqual(updated["det_score"], current["det_score"])

    def test_det_score_rejects_out_of_range_values(self):
        for value in (0.39, 0.91, float("nan"), float("inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_face_recognition_settings({"det_score": value})

    def test_cluster_similarity_rejects_out_of_range_values(self):
        for value in (0.34, 0.71):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_face_recognition_settings({"similarity_threshold": value})

    def test_video_limits_are_strict_integers(self):
        with self.assertRaises(ValueError):
            validate_face_recognition_settings({"video_frame_limit": 11})
        with self.assertRaises(ValueError):
            validate_face_recognition_settings({"max_keyfaces_per_person": 3})
        with self.assertRaises(ValueError):
            validate_face_recognition_settings({"video_frame_limit": True})

    def test_unknown_keys_are_rejected(self):
        with self.assertRaises(ValueError):
            validate_face_recognition_settings({"experimental_switch": True})

    def test_boolean_fields_do_not_accept_strings(self):
        with self.assertRaises(ValueError):
            validate_face_recognition_settings({"video_enabled": "false"})


if __name__ == "__main__":
    unittest.main()
