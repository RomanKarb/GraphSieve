# SPDX-License-Identifier: GPL-3.0-only
import hashlib
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from app.services.file_similarity import (
    hamming_threshold_from_sensitivity,
    perceptual_duplicate_groups,
    sha256_file,
    series_candidate_pairs,
    vector_cosine,
    visual_threshold_from_sensitivity,
)


class UploadedFileSimilarityTests(unittest.TestCase):
    def test_sha256_reads_file_in_chunks(self):
        payload = b"GraphSieve uploaded file search\0" * 10000
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.bin"
            path.write_bytes(payload)
            self.assertEqual(sha256_file(path, chunk_size=113), hashlib.sha256(payload).hexdigest())

    def test_sensitivity_controls_hash_and_visual_thresholds(self):
        self.assertEqual(hamming_threshold_from_sensitivity(0), 4)
        self.assertEqual(hamming_threshold_from_sensitivity(100), 16)
        self.assertGreater(visual_threshold_from_sensitivity(0), visual_threshold_from_sensitivity(100))
        self.assertEqual(hamming_threshold_from_sensitivity(500), 16)
        self.assertEqual(hamming_threshold_from_sensitivity(-1), 4)

    def test_perceptual_groups_use_both_phash_and_dhash(self):
        rows = [
            SimpleNamespace(id=1, media_type="image", perceptual_hash="00000000000000000000000000000000"),
            SimpleNamespace(id=2, media_type="image", perceptual_hash="000000000000000f00000000000000ff"),
            SimpleNamespace(id=3, media_type="image", perceptual_hash="ffffffffffffffffffffffffffffffff"),
        ]
        groups, candidates, truncated = perceptual_duplicate_groups(rows, threshold=6)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["count"], 2)
        self.assertEqual({media.id for media in groups[0]["_media"]}, {1, 2})
        self.assertGreaterEqual(candidates, 1)
        self.assertFalse(truncated)

    def test_perceptual_groups_respect_hamming_threshold(self):
        rows = [
            SimpleNamespace(id=1, media_type="image", perceptual_hash="00000000000000000000000000000000"),
            SimpleNamespace(id=2, media_type="image", perceptual_hash="00000000000000ff00000000000000ff"),
        ]
        groups, _candidates, _truncated = perceptual_duplicate_groups(rows, threshold=4)
        self.assertEqual(groups, [])

    def test_lsh_finds_pairs_at_the_full_sixteen_bit_threshold(self):
        # Flip one bit in each of 16 disjoint partitions while keeping the
        # seventeenth partition unchanged. Both pHash and dHash are 16 bits apart.
        changed_bits = [0, 4, 8, 12, 16, 20, 24, 28, 32, 36, 40, 44, 48, 52, 55, 58]
        value = sum(1 << bit for bit in changed_bits)
        left = "0000000000000000" + "0000000000000000"
        right = f"{value:016x}{value:016x}"
        rows = [
            SimpleNamespace(id=1, media_type="image", perceptual_hash=left),
            SimpleNamespace(id=2, media_type="image", perceptual_hash=right),
        ]
        groups, candidates, truncated = perceptual_duplicate_groups(rows, threshold=16)
        self.assertEqual(candidates, 1)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["count"], 2)
        self.assertFalse(truncated)

    def test_series_candidates_require_same_folder_and_three_minute_window(self):
        timestamp = datetime(2026, 12, 31, 12, 0)
        rows = [
            SimpleNamespace(id=1, path="/archive/day/a.jpg", media_type="image", taken_at=timestamp, mtime=0, created_at=timestamp),
            SimpleNamespace(id=2, path="/archive/day/b.jpg", media_type="image", taken_at=timestamp+timedelta(seconds=150), mtime=0, created_at=timestamp),
            SimpleNamespace(id=3, path="/archive/other/c.jpg", media_type="image", taken_at=timestamp+timedelta(seconds=40), mtime=0, created_at=timestamp),
            SimpleNamespace(id=4, path="/archive/day/d.jpg", media_type="image", taken_at=timestamp+timedelta(seconds=400), mtime=0, created_at=timestamp),
        ]
        pairs, truncated = series_candidate_pairs(rows, window_seconds=180)
        self.assertEqual(pairs, [(1, 2, 150.0)])
        self.assertFalse(truncated)

    def test_vector_cosine_validates_dimensions_and_non_finite_values(self):
        self.assertAlmostEqual(vector_cosine([1.0, 0.0], [1.0, 0.0]), 1.0, places=6)
        self.assertAlmostEqual(vector_cosine([1.0, 0.0], [0.0, 1.0]), 0.0, places=6)
        self.assertIsNone(vector_cosine([1.0, 0.0], [1.0]))
        self.assertIsNone(vector_cosine([float("nan"), 0.0], [1.0, 0.0]))


if __name__ == "__main__":
    unittest.main()
