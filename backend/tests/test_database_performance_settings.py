# SPDX-License-Identifier: GPL-3.0-only
"""Pure unit tests for the backwards-compatible database tuning settings schema."""

import unittest

from app.services.database_performance import (
    DEFAULT_SETTINGS,
    normalize_database_settings,
)


class DatabasePerformanceSettingsTests(unittest.TestCase):
    def test_missing_or_legacy_settings_receive_safe_defaults(self):
        actual = normalize_database_settings({})
        self.assertEqual(actual["profile"], "standard")
        self.assertEqual(actual["batch_size"], 32)
        self.assertEqual(actual["sqlite_cache_mb"], 64)
        self.assertFalse(actual["qdrant_int8"])
        self.assertEqual(actual["search_mode"], "hybrid")
        self.assertEqual(actual["weights"], DEFAULT_SETTINGS["weights"])

    def test_large_archive_profile_applies_bounded_database_preset(self):
        actual = normalize_database_settings({
            "profile": "large",
            "search_mode": "wide",
            "score_threshold": 0.55,
            "weights": {"whisper": 2.0},
        })
        self.assertEqual(actual["batch_size"], 64)
        self.assertEqual(actual["sqlite_cache_mb"], 128)
        self.assertTrue(actual["qdrant_int8"])
        self.assertEqual(actual["search_mode"], "wide")
        self.assertEqual(actual["score_threshold"], 0.55)
        self.assertEqual(actual["weights"]["whisper"], 2.0)
        self.assertEqual(actual["weights"]["ocr"], DEFAULT_SETTINGS["weights"]["ocr"])

    def test_custom_values_are_clamped_to_supported_choices(self):
        actual = normalize_database_settings({
            "profile": "custom",
            "batch_size": 1024,
            "sqlite_cache_mb": 16,
            "qdrant_int8": True,
            "search_mode": "unknown",
            "score_threshold": 9,
            "weights": {"vision": -5, "graph": 9},
        })
        self.assertEqual(actual["batch_size"], 32)
        self.assertEqual(actual["sqlite_cache_mb"], 64)
        self.assertTrue(actual["qdrant_int8"])
        self.assertEqual(actual["search_mode"], "hybrid")
        self.assertEqual(actual["score_threshold"], 0.80)
        self.assertEqual(actual["weights"]["vision"], 0.0)
        self.assertEqual(actual["weights"]["graph"], 3.0)

    def test_minimum_score_threshold_is_enforced(self):
        actual = normalize_database_settings({
            "profile": "custom",
            "score_threshold": 0.01,
        })
        self.assertEqual(actual["score_threshold"], 0.20)


if __name__ == "__main__":
    unittest.main()
