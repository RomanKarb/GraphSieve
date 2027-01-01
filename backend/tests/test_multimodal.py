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

    def test_transcript_parser_handles_language_header_and_multiple_inline_segments(self):
        rows = parse_transcript_segments(
            8,
            "[language: en] 0.18-15.79: It's a common notion, perpetual emotion. "
            "15.79-26.00: But I don't need the comfort of any lie.",
        )
        self.assertEqual(len(rows), 2)
        self.assertAlmostEqual(rows[0]["start_seconds"], 0.18)
        self.assertEqual(rows[0]["text"], "It's a common notion, perpetual emotion.")
        self.assertAlmostEqual(rows[1]["start_seconds"], 15.79)
        self.assertEqual(rows[1]["text"], "But I don't need the comfort of any lie.")

    def test_transcript_parser_handles_single_inline_segment_after_language_header(self):
        rows = parse_transcript_segments(9, "[language: ru] 0.00-5.00: Я не знаю, там турники, всякая тема.")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["text"], "Я не знаю, там турники, всякая тема.")
        self.assertEqual(rows[0]["start_seconds"], 0.0)

    def test_transcript_parser_handles_compact_minute_second_cues(self):
        rows = parse_transcript_segments(
            10,
            "[language: ru] 0:07Тебя точно так же, только чуть-чуть другой"
            "0:10Стеснялась все снимать руки, прикрою поленькой рукой"
            "0:13Я смотрю зеркало все так же, но не стану собой",
        )
        self.assertEqual(len(rows), 3)
        self.assertEqual([row["start_seconds"] for row in rows], [7.0, 10.0, 13.0])
        self.assertTrue(rows[0]["text"].startswith("Тебя точно так же"))
        self.assertTrue(rows[1]["text"].startswith("Стеснялась все снимать"))

if __name__ == "__main__":
    unittest.main()
