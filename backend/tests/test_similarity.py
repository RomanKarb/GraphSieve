# SPDX-License-Identifier: GPL-3.0-only
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

from app.services.similarity import (
    capture_datetime,
    hybrid_similarity,
    parse_perceptual_hash,
    perceptual_hash_distances,
)


class HybridSimilarityTests(unittest.TestCase):
    def test_reads_legacy_phash_and_combined_phash_dhash(self):
        self.assertEqual(parse_perceptual_hash("0123456789abcdef"), (0x0123456789ABCDEF, None))
        self.assertEqual(
            parse_perceptual_hash("0123456789abcdef_fedcba9876543210".replace("_", "")),
            (0x0123456789ABCDEF, 0xFEDCBA9876543210),
        )
        self.assertEqual(parse_perceptual_hash("not-a-hash"), (None, None))

    def test_hash_distances_use_both_signals_when_available(self):
        left = "0000000000000000" + "0000000000000000"
        right = "000000000000000f" + "00000000000000ff"
        phash, dhash, combined = perceptual_hash_distances(left, right)
        self.assertEqual(phash, 4)
        self.assertEqual(dhash, 8)
        self.assertEqual(combined, 6.0)

    def test_visual_and_face_signals_are_combined_not_maxed(self):
        result = hybrid_similarity(
            visual_similarity=0.88,
            face_similarity=0.8,
            phash_distance=12,
            dhash_distance=14,
        )
        self.assertGreater(result["score"], 0.82)
        self.assertLess(result["score"], 0.9)
        self.assertEqual(result["visual_similarity"], 0.88)
        self.assertEqual(result["face_similarity"], 0.8)

    def test_same_folder_capture_with_high_visual_score_is_series(self):
        result = hybrid_similarity(
            visual_similarity=0.84,
            phash_distance=20,
            dhash_distance=18,
            time_delta_seconds=92,
            same_folder=True,
        )
        self.assertEqual(result["kind"], "series")
        self.assertEqual(result["label"], "Серия")

    def test_capture_time_prefers_exif_then_file_mtime_then_created(self):
        exif_time = datetime(2026, 12, 31, 12, 0, 0)
        created = datetime(2026, 12, 30, 12, 0, 0)
        media = SimpleNamespace(taken_at=exif_time, mtime=1, created_at=created)
        self.assertEqual(capture_datetime(media), exif_time)
        media.taken_at = None
        self.assertEqual(capture_datetime(media), datetime.utcfromtimestamp(1))
        media.mtime = 0
        self.assertEqual(capture_datetime(media), created)


if __name__ == "__main__":
    unittest.main()
