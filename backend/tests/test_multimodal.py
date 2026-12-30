# SPDX-License-Identifier: GPL-3.0-only
import unittest
from app.services.multimodal import combine_nsfw_scores, nudenet_risk_score, parse_transcript_segments

class MultimodalScoringTests(unittest.TestCase):
    def test_explicit_nudenet_labels_produce_normalized_score(self):
        score = nudenet_risk_score([
            {"label": "FEMALE_GENITALIA_EXPOSED", "score": 0.91},
            {"label": "BELLY_EXPOSED", "score": 0.99},
        ])
        self.assertAlmostEqual(score, 91.0)

    def test_high_confidence_explicit_vision_overrides_low_detector(self):
        self.assertEqual(combine_nsfw_scores(4, 88, 0.97, "explicit"), 88.0)

    def test_high_confidence_safe_context_suppresses_detector_false_positive(self):
        self.assertEqual(combine_nsfw_scores(92, 12, 0.98, "beach_sport"), 12.0)

    def test_safe_vision_stays_below_the_configured_threshold(self):
        self.assertEqual(
            combine_nsfw_scores(92, 80, 0.98, "beach_sport", threshold=40),
            39.0,
        )

    def test_borderline_scores_are_weighted(self):
        self.assertEqual(combine_nsfw_scores(40, 80, 0.7, "unknown"), 62.0)

    def test_transcript_segments_preserve_timestamp_and_speaker(self):
        rows = parse_transcript_segments(7, "84.0-87.5: [ROMA] Какая хорошая поездка!\ninvalid line")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], "7:84.000:0")
        self.assertEqual(rows[0]["text"], "Какая хорошая поездка!")
        self.assertEqual(rows[0]["speaker"], "ROMA")
        self.assertEqual(rows[0]["start_seconds"], 84.0)

if __name__ == "__main__":
    unittest.main()
