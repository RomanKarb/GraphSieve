# SPDX-License-Identifier: GPL-3.0-only
import unittest
from types import SimpleNamespace

import numpy as np

from app.services.face_video_keyfaces import select_video_keyfaces


def vector(index):
    values = np.zeros(512, dtype=np.float32)
    values[index] = 1.0
    return values


class VideoKeyfaceSelectionTests(unittest.TestCase):
    def test_repeated_video_observations_reduce_to_three_best_spaced_keyfaces(self):
        regions = [
            SimpleNamespace(id=1, frame_time=0.1),
            SimpleNamespace(id=2, frame_time=0.4),
            SimpleNamespace(id=3, frame_time=1.2),
            SimpleNamespace(id=4, frame_time=2.1),
            SimpleNamespace(id=5, frame_time=3.0),
        ]
        vectors = {region.id: vector(0) for region in regions}
        qualities = {1: 1.0, 2: 0.99, 3: 0.90, 4: 0.80, 5: 0.70}

        groups = select_video_keyfaces(regions, vectors, qualities)

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["keyface_ids"], [1, 3, 4])
        self.assertEqual(groups[0]["duplicate_to_keyface"], {2: 1, 5: 4})

    def test_different_people_in_the_same_video_remain_separate(self):
        regions = [
            SimpleNamespace(id=1, frame_time=0.0),
            SimpleNamespace(id=2, frame_time=1.0),
            SimpleNamespace(id=3, frame_time=2.0),
        ]
        vectors = {1: vector(0), 2: vector(1), 3: vector(2)}
        qualities = {1: 1.0, 2: 0.95, 3: 0.90}

        groups = select_video_keyfaces(regions, vectors, qualities)

        self.assertEqual(len(groups), 3)
        self.assertEqual([group["keyface_ids"] for group in groups], [[1], [2], [3]])
        self.assertTrue(all(not group["duplicate_to_keyface"] for group in groups))

    def test_ambiguous_match_does_not_chain_two_people_together(self):
        diagonal = np.zeros(512, dtype=np.float32)
        diagonal[0] = 2 ** -0.5
        diagonal[1] = 2 ** -0.5
        regions = [
            SimpleNamespace(id=1, frame_time=0.0),
            SimpleNamespace(id=2, frame_time=1.0),
            SimpleNamespace(id=3, frame_time=2.0),
        ]
        vectors = {1: vector(0), 2: vector(1), 3: diagonal}
        qualities = {1: 1.0, 2: 0.99, 3: 0.90}

        groups = select_video_keyfaces(regions, vectors, qualities)

        self.assertEqual(len(groups), 3)

    def test_single_candidate_identity_requires_stronger_similarity(self):
        slightly_different = np.zeros(512, dtype=np.float32)
        slightly_different[0] = 0.57
        slightly_different[1] = float(np.sqrt(1.0 - 0.57 ** 2))
        regions = [
            SimpleNamespace(id=1, frame_time=0.0),
            SimpleNamespace(id=2, frame_time=1.0),
        ]
        groups = select_video_keyfaces(
            regions, {1: vector(0), 2: slightly_different}, {1: 1.0, 2: 0.9}
        )
        self.assertEqual(len(groups), 2)

    def test_bad_or_missing_embedding_is_not_collapsed(self):
        regions = [
            SimpleNamespace(id=1, frame_time=0.0),
            SimpleNamespace(id=2, frame_time=1.0),
        ]
        groups = select_video_keyfaces(
            regions, {1: vector(0), 2: np.zeros(128, dtype=np.float32)}, {1: 1.0, 2: 1.0}
        )
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["keyface_ids"], [1])


if __name__ == "__main__":
    unittest.main()
