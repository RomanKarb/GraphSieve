# SPDX-License-Identifier: GPL-3.0-only
import json
import unittest
from types import SimpleNamespace

import numpy as np

from app.workers.face_worker import (
    CORE_CLUSTER_COSINE_THRESHOLD,
    SOFT_ASSIGNMENT_COSINE_THRESHOLD,
    SOFT_ASSIGNMENT_MIN_MARGIN,
    _best_centroid_match,
    _core_centroids_from_rows,
    _reevaluation_centroid_candidates,
    _is_core_face,
    _is_degraded_soft_face,
    _is_extreme_profile_pose,
    _is_poor_quality_face,
    _is_face_quality_review_candidate,
    _is_soft_singleton_probe,
    _vision_invalid_region_ids,
    _vision_pair_faces_valid,
    _split_cluster_by_cosine,
)


def make_region(region_id, *, score=0.90, width=64, height=64, landmarks=None, sharpness=10.0):
    if landmarks is None:
        landmarks = [
            20.0, 20.0, 44.0, 20.0, 32.0, 34.0,
            23.0, 46.0, 41.0, 46.0,
        ]
    return SimpleNamespace(
        id=region_id,
        profile_id=None,
        is_verified=False,
        score=score,
        width=width,
        height=height,
        sharpness=sharpness,
        landmarks=json.dumps(landmarks),
    )


def unit_vector(*values):
    vector = np.zeros(512, dtype=np.float32)
    vector[:len(values)] = np.asarray(values, dtype=np.float32)
    norm = float(np.linalg.norm(vector))
    return vector / norm


class FaceCoreSoftClusteringTests(unittest.TestCase):
    def test_soft_only_singleton_is_included_in_vision_quality_review(self):
        # A soft-only singleton has no core centroid, but must still be checked
        # for a false YuNet detection.
        region = SimpleNamespace(
            id=41,
            profile_id=900,
            status="clustered",
            is_verified=False,
            aligned_path="faces/aligned/face_41.jpg",
            thumbnail_path="thumbnails/faces/face_41.jpg",
        )
        self.assertTrue(_is_face_quality_review_candidate(region, set()))

    def test_verified_reviewed_or_crop_less_regions_are_not_sent_to_vision(self):
        base = {
            "id": 42,
            "profile_id": 901,
            "status": "clustered",
            "is_verified": False,
            "aligned_path": "faces/aligned/face_42.jpg",
            "thumbnail_path": "",
        }
        self.assertFalse(_is_face_quality_review_candidate(SimpleNamespace(**{**base, "is_verified": True}), set()))
        self.assertFalse(_is_face_quality_review_candidate(SimpleNamespace(**base), {42}))
        self.assertFalse(_is_face_quality_review_candidate(
            SimpleNamespace(**{**base, "aligned_path": "", "thumbnail_path": ""}), set()
        ))

    def test_soft_singletons_are_probe_candidates_but_core_and_poor_faces_are_not(self):
        soft = make_region(51, score=0.66, width=40, height=44, sharpness=16.0)
        self.assertTrue(_is_soft_singleton_probe(soft))

        core = make_region(52, score=0.94, width=72, height=76, sharpness=40.0)
        self.assertFalse(_is_soft_singleton_probe(core))

        tiny = make_region(53, score=0.95, width=14, height=14, sharpness=40.0)
        self.assertFalse(_is_soft_singleton_probe(tiny))

        verified = make_region(54, score=0.66, width=40, height=44, sharpness=16.0)
        verified.is_verified = True
        self.assertFalse(_is_soft_singleton_probe(verified))

    def test_vlm_pair_reject_requires_per_crop_confidence(self):
        self.assertEqual(
            _vision_invalid_region_ids([False, False, True], [0.91, 0.60, 0.99], [101, 102, 103]),
            {101},
        )
        self.assertEqual(
            _vision_invalid_region_ids([False], [], [101]),
            set(),
        )
        self.assertEqual(
            _vision_invalid_region_ids([False], [1.01], [101]),
            set(),
        )

    def test_vlm_pair_merge_requires_confident_positive_for_every_crop(self):
        self.assertTrue(_vision_pair_faces_valid([True, True], [0.91, 0.95], 2))
        self.assertFalse(_vision_pair_faces_valid([True, True], [0.91], 2))
        self.assertFalse(_vision_pair_faces_valid([True, True], [0.91, 0.60], 2))
        self.assertFalse(_vision_pair_faces_valid([True, False], [0.91, 0.99], 2))

    def test_only_large_high_confidence_frontal_faces_can_seed_core(self):
        self.assertTrue(_is_core_face(make_region(1)))
        self.assertFalse(_is_core_face(make_region(2, score=0.74)))
        self.assertFalse(_is_core_face(make_region(3, width=47)))
        self.assertFalse(_is_core_face(make_region(4, height=47)))

    def test_poor_quality_gate_only_quarantines_unusable_identity_crops(self):
        tiny = make_region(1, width=17, height=18, sharpness=80.0)
        blurred = make_region(2, width=24, height=26, sharpness=3.0)
        weak_small = make_region(3, score=0.52, width=28, height=29, sharpness=40.0)
        usable_small = make_region(4, score=0.72, width=28, height=29, sharpness=40.0)
        usable_profile = make_region(5, score=0.70, width=40, height=42, sharpness=20.0)
        self.assertTrue(_is_poor_quality_face(tiny))
        self.assertTrue(_is_poor_quality_face(blurred))
        self.assertFalse(_is_poor_quality_face(weak_small))
        self.assertFalse(_is_poor_quality_face(usable_small))
        self.assertFalse(_is_poor_quality_face(usable_profile))

    def test_degraded_but_identifiable_faces_use_stricter_soft_assignment(self):
        small = make_region(1, width=30, height=32, score=0.70, sharpness=30.0)
        blurred = make_region(2, width=64, height=64, score=0.90, sharpness=8.0)
        ordinary_profile = make_region(3, width=64, height=64, score=0.90, sharpness=30.0)
        self.assertTrue(_is_degraded_soft_face(small))
        self.assertTrue(_is_degraded_soft_face(blurred))
        self.assertFalse(_is_degraded_soft_face(ordinary_profile))

    def test_user_verified_face_is_never_quarantined_for_quality(self):
        verified = make_region(1, width=12, height=12, sharpness=0.0)
        verified.is_verified = True
        self.assertFalse(_is_poor_quality_face(verified))

    def test_extreme_profile_is_routed_to_soft_stage_even_when_large_and_confident(self):
        profile_landmarks = [
            20.0, 20.0, 44.0, 20.0, 41.0, 34.0,
            23.0, 46.0, 41.0, 46.0,
        ]
        region = make_region(1, landmarks=profile_landmarks)
        self.assertTrue(_is_extreme_profile_pose(region))
        self.assertFalse(_is_core_face(region))

    def test_soft_assignment_requires_threshold_and_clear_second_place_margin(self):
        sample = unit_vector(1.0, 0.0)
        clear_match = {
            10: unit_vector(1.0, 0.0),
            20: unit_vector(0.0, 1.0),
        }
        self.assertEqual(
            _best_centroid_match(
                sample, clear_match,
                SOFT_ASSIGNMENT_COSINE_THRESHOLD,
                SOFT_ASSIGNMENT_MIN_MARGIN,
            )[0],
            10,
        )

        ambiguous = {
            10: unit_vector(1.0, 0.0),
            20: unit_vector(0.99, 0.14106736),
        }
        self.assertIsNone(
            _best_centroid_match(
                sample, ambiguous,
                SOFT_ASSIGNMENT_COSINE_THRESHOLD,
                SOFT_ASSIGNMENT_MIN_MARGIN,
            )
        )

        below_threshold = {10: unit_vector(0.43, float(np.sqrt(1.0 - 0.43 ** 2)))}
        self.assertIsNone(
            _best_centroid_match(
                sample, below_threshold,
                SOFT_ASSIGNMENT_COSINE_THRESHOLD,
                SOFT_ASSIGNMENT_MIN_MARGIN,
            )
        )

    def test_soft_observations_do_not_change_a_persons_core_centroid(self):
        core = make_region(1, score=0.90)
        soft = make_region(2, score=0.60, width=28, height=28)
        core.profile_id = 7
        soft.profile_id = 7
        vectors = {
            1: unit_vector(1.0, 0.0),
            2: unit_vector(0.0, 1.0),
        }
        centroids = _core_centroids_from_rows([core, soft], vectors)
        self.assertIn(7, centroids)
        np.testing.assert_allclose(centroids[7], unit_vector(1.0, 0.0), atol=1e-6)

    def test_singleton_reevaluation_keeps_untouched_known_people_in_candidate_pool(self):
        # The worker may have been triggered by profile 10, but profile 20
        # must remain eligible: it may be the true identity of an old singleton.
        profiles = {
            10: SimpleNamespace(id=10),
            20: SimpleNamespace(id=20),
        }
        core_centroids = {
            10: unit_vector(1.0, 0.0),
            20: unit_vector(0.0, 1.0),
        }
        candidates = _reevaluation_centroid_candidates(profiles, core_centroids)
        self.assertEqual(set(candidates), {10, 20})
        self.assertIs(candidates[20][0], profiles[20])

    def test_core_cluster_complete_link_guard_blocks_transitive_chain_merges(self):
        first = make_region(1)
        second = make_region(2)
        third = make_region(3)
        vectors = {
            1: unit_vector(1.0, 0.0),
            2: unit_vector(0.60, 0.80),
            3: unit_vector(0.60, -0.80),
        }
        groups = _split_cluster_by_cosine(
            [first, second, third], vectors, CORE_CLUSTER_COSINE_THRESHOLD
        )
        self.assertEqual(
            [[region.id for region in group] for group in groups],
            [[1, 2], [3]],
        )
        for group in groups:
            for index, left in enumerate(group):
                for right in group[index + 1:]:
                    self.assertGreaterEqual(
                        float(np.dot(vectors[left.id], vectors[right.id])),
                        CORE_CLUSTER_COSINE_THRESHOLD,
                    )


if __name__ == "__main__":
    unittest.main()
