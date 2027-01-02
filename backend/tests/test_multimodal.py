# SPDX-License-Identifier: GPL-3.0-only
import json
import unittest
from types import SimpleNamespace

from app.services.multimodal import (
    combine_nsfw_scores,
    nudenet_risk_score,
    parse_transcript_segments,
    should_review_nsfw_score,
    store_adult_ai_vote,
    load_adult_ai_vote,
    resolve_adult_evidence,
    apply_ai_adult_vote,
    nudenet_job_fingerprint,
)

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

    def test_legacy_stage4_raw_response_restores_adult_vote(self):
        vote = load_adult_ai_vote(
            "{}",
            '{"description":"explicit scene","adult_content":true,'
            '"adult_confidence":0.74,"adult_reason":"Vision detected explicit content"}',
        )
        self.assertIsNotNone(vote)
        self.assertTrue(vote["adult_content"])
        self.assertAlmostEqual(vote["confidence"], 0.74)
        self.assertEqual(vote["reason"], "Vision detected explicit content")

    def test_hash_and_nudenet_workers_share_one_revision_fingerprint(self):
        args = {
            "nudenet_threshold": 0.78,
            "nsfw_score_threshold": 60,
            "enable_ollama_nsfw_review": True,
            "nsfw_ollama_full_check": False,
        }
        first = nudenet_job_fingerprint("sha256:abc", **args)
        same = nudenet_job_fingerprint("sha256:abc", **args)
        changed = nudenet_job_fingerprint(
            "sha256:abc", **{**args, "nsfw_score_threshold": 55}
        )
        self.assertEqual(first, same)
        self.assertNotEqual(first, changed)
        self.assertEqual(len(first), 64)

    def test_high_nudenet_scores_are_also_sent_for_ollama_false_positive_review(self):
        self.assertTrue(should_review_nsfw_score(91.0, enabled=True))
        self.assertTrue(should_review_nsfw_score(75.8, enabled=True))
        self.assertFalse(should_review_nsfw_score(19.9, enabled=True))
        self.assertFalse(should_review_nsfw_score(91.0, enabled=False))
        self.assertTrue(should_review_nsfw_score(0.0, enabled=True, full_check=True))

    def test_low_confidence_stage4_vote_alone_does_not_mark_adult(self):
        decision = resolve_adult_evidence(0.0, True, 0.75)
        self.assertFalse(decision["is_adult"])
        self.assertEqual(decision["classification"], "safe")

    def test_moderate_nudenet_and_stage4_positive_votes_are_corroborated(self):
        decision = resolve_adult_evidence(42.0, True, 0.75)
        self.assertTrue(decision["is_adult"])
        self.assertTrue(decision["ai_corroborated"])
        self.assertEqual(decision["classification"], "suspected")

    def test_strong_nudenet_vote_is_sufficient_without_stage4_confirmation(self):
        decision = resolve_adult_evidence(82.0, False, 0.0)
        self.assertTrue(decision["is_adult"])
        self.assertEqual(decision["classification"], "suspected")

    def test_high_confidence_stage4_vote_is_sufficient_without_nudenet(self):
        decision = resolve_adult_evidence(0.0, True, 0.91)
        self.assertTrue(decision["is_adult"])
        self.assertTrue(decision["confirmed"])

    def test_stage4_safe_result_cannot_erase_a_positive_nudenet_result(self):
        media = SimpleNamespace(
            adult_source="nudenet_score",
            is_nsfw=True,
            nsfw_final_score=88.0,
            nsfw_llm_score=0.0,
            is_adult=True,
            adult_classification="suspected",
            adult_confidence=0.88,
            adult_reason="NudeNet explicit detection",
        )
        apply_ai_adult_vote(media, False, 0.99, nudenet_threshold=60.0)
        self.assertTrue(media.is_adult)
        self.assertEqual(media.adult_source, "nudenet_score")
        self.assertEqual(media.adult_classification, "suspected")

    def test_dual_evidence_survives_stage4_persisted_vote(self):
        metadata = store_adult_ai_vote('{"camera":"test"}', True, 0.72, "Vision saw explicit content")
        vote = load_adult_ai_vote(metadata)
        self.assertEqual(vote["adult_content"], True)
        self.assertAlmostEqual(vote["confidence"], 0.72)
        self.assertEqual(json.loads(metadata)["camera"], "test")
        media = SimpleNamespace(
            adult_source="hybrid_nsfw",
            is_nsfw=False,
            nsfw_final_score=36.0,
            nsfw_llm_score=0.0,
            is_adult=True,
            adult_classification="suspected",
            adult_confidence=0.72,
            adult_reason="",
            source_metadata=metadata,
        )
        apply_ai_adult_vote(media, True, 0.72, nudenet_threshold=60.0)
        self.assertTrue(media.is_adult)
        self.assertEqual(media.adult_source, "hybrid_nsfw")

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
