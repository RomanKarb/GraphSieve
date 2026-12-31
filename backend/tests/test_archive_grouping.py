# SPDX-License-Identifier: GPL-3.0-only
import unittest
from pathlib import Path

from app.services.archive_grouping import (
    archive_grouping_catalog_scopes,
    archive_grouping_growth_threshold,
    macro_cluster_vectors,
    contains_grouping_phrase,
    score_group_evidence,
    should_regenerate_archive_groups,
)


class ArchiveGroupingRevisionTests(unittest.TestCase):
    def test_same_signature_never_repeats_an_ollama_attempt(self):
        should_run, reason = should_regenerate_archive_groups("same", 500, "same", 500)
        self.assertFalse(should_run)
        self.assertEqual(reason, "signature_unchanged")

    def test_growth_requires_ten_files_or_fifteen_percent(self):
        self.assertEqual(archive_grouping_growth_threshold(100), 10)
        self.assertEqual(archive_grouping_growth_threshold(1000), 10)
        self.assertEqual(archive_grouping_growth_threshold(20), 3)

        should_run, reason = should_regenerate_archive_groups("new", 109, "old", 100)
        self.assertFalse(should_run)
        self.assertEqual(reason, "growth_below_threshold")

        should_run, reason = should_regenerate_archive_groups("new", 110, "old", 100)
        self.assertTrue(should_run)
        self.assertEqual(reason, "archive_growth")

        should_run, reason = should_regenerate_archive_groups("new", 23, "old", 20)
        self.assertTrue(should_run)
        self.assertEqual(reason, "archive_growth")

    def test_first_generation_runs_as_soon_as_minimum_archive_size_is_reached(self):
        should_run, reason = should_regenerate_archive_groups("rev-8", 8, "rev-7", 7)
        self.assertTrue(should_run)
        self.assertEqual(reason, "minimum_reached")

    def test_manual_force_bypasses_signature_and_growth_cache(self):
        should_run, reason = should_regenerate_archive_groups(
            "same", 500, "same", 500, force=True
        )
        self.assertTrue(should_run)
        self.assertEqual(reason, "forced")

    def test_one_weak_keyword_does_not_assign_a_file_to_a_group(self):
        score, supported, hits = score_group_evidence(
            ["мжд", "путешествие", "поезд"],
            "фото мжд на станции",
            "",
            "",
        )
        self.assertEqual(hits, 1)
        self.assertFalse(supported)
        self.assertLess(score, 0.5)

    def test_single_keyword_needs_note_and_tag_corroboration(self):
        score, supported, hits = score_group_evidence(
            ["мжд", "путешествие", "поезд"],
            "фото мжд на станции",
            "поездка на мжд",
            "мжд",
        )
        self.assertEqual(hits, 1)
        self.assertTrue(supported)
        self.assertGreater(score, 0.5)

    def test_two_relevant_keywords_are_enough_to_be_considered(self):
        score, supported, hits = score_group_evidence(
            ["мжд", "путешествие", "поезд"],
            "путешествие мжд",
            "",
            "",
        )
        self.assertEqual(hits, 2)
        self.assertTrue(supported)
        self.assertGreater(score, 0.5)

    def test_phrase_matching_uses_word_boundaries(self):
        self.assertTrue(contains_grouping_phrase("мжд 2023 поезд", "мжд 2023"))
        self.assertFalse(contains_grouping_phrase("поездка на море", "поезд"))

    def test_single_file_keyword_does_not_match_a_longer_word(self):
        score, supported, hits = score_group_evidence(
            ["поезд", "путешествие", "мжд"],
            "поездка на море",
            "",
            "",
        )
        self.assertEqual(hits, 0)
        self.assertFalse(supported)

    def test_macro_cluster_size_is_archive_relative_and_tails_are_thresholded(self):
        import numpy as np

        # A compact 2D fixture keeps the test fast while exercising the same
        # vector-count formula used for 16k–100k archives.
        vectors = np.vstack([
            np.tile(np.array([[1.0, 0.0]], dtype=np.float32), (100, 1)),
            np.tile(np.array([[0.8, 0.6]], dtype=np.float32), (10, 1)),
            np.tile(np.array([[-1.0, 0.0]], dtype=np.float32), (10, 1)),
        ])
        result = macro_cluster_vectors(vectors, max_clusters=5, tail_similarity=0.72, seed=7)
        self.assertEqual(result["min_cluster_size"], max(15, int(len(vectors) * 0.005)))
        self.assertTrue(all(len(cluster) >= result["min_cluster_size"] for cluster in result["clusters"]))
        self.assertLessEqual(len(result["clusters"]), 5)
        self.assertEqual(result["algorithm"], "spherical-kmeans")

    def test_macro_cluster_minimum_is_eighty_for_sixteen_thousand_vectors(self):
        import numpy as np

        vectors = np.tile(np.array([[1.0, 0.0]], dtype=np.float32), (16000, 1))
        result = macro_cluster_vectors(vectors, max_clusters=45, tail_similarity=0.72)
        self.assertEqual(result["min_cluster_size"], 80)
        self.assertTrue(result["clusters"])
        self.assertGreaterEqual(len(result["clusters"][0]), 80)

class ArchiveGroupingArchitectureTests(unittest.TestCase):
    def test_stage_five_file_processor_has_no_archive_llm_dispatch(self):
        source = (
            Path(__file__).resolve().parents[1]
            / "app"
            / "workers"
            / "processing_pipeline.py"
        ).read_text(encoding="utf-8")
        process_start = source.index("    async def process(")
        next_method = source.index("    def _apply_folder_group_membership", process_start)
        per_file_pipeline = source[process_start:next_method]
        self.assertNotIn("_create_ai_groups(", per_file_pipeline)
        self.assertNotIn("_create_ai_groups_from_vectors(", per_file_pipeline)
        self.assertNotIn("_apply_rule_groups(db,media,all_text,tags)", per_file_pipeline)
        self.assertIn("_apply_folder_group_membership(db, media)", per_file_pipeline)

    def test_batch_generator_reads_ocr_and_transcript(self):
        source = (
            Path(__file__).resolve().parents[1]
            / "app"
            / "workers"
            / "processing_pipeline.py"
        ).read_text(encoding="utf-8")
        start = source.index("    async def _create_ai_groups_from_vectors(")
        end = source.index("    def _apply_rule_groups", start)
        batch = source[start:end]
        self.assertIn("MediaFile.ocr_text", batch)
        self.assertIn("MediaFile.transcript", batch)
        self.assertIn("select(MediaFile.id, MediaFile.ocr_text, MediaFile.transcript)", batch)
        self.assertIn("func.substr(MediaFile.ocr_text", batch)
        self.assertIn("func.substr(MediaFile.transcript", batch)

    def test_batch_generator_persists_signature_before_model_call(self):
        source = (
            Path(__file__).resolve().parents[1]
            / "app"
            / "workers"
            / "processing_pipeline.py"
        ).read_text(encoding="utf-8")
        start = source.index("    async def _create_ai_groups_from_vectors(")
        end = source.index("    def _apply_rule_groups", start)
        batch = source[start:end]
        self.assertLess(
            batch.index("state.last_signature = signature"),
            batch.index("raw = await self.ai.generate("),
        )
        self.assertIn('"num_ctx": 8192', batch)
        self.assertIn('"num_predict": 1500', batch)
        self.assertIn("macro_cluster_vectors", batch)
        self.assertIn("sync_album_links_batch", batch)
        self.assertIn("batch_size = 500", batch)
        self.assertIn("thinking_override=False", batch)
        self.assertIn("keep_alive=-1", batch)

    def test_selected_parent_scope_includes_nested_catalogs_but_not_siblings(self):
        from types import SimpleNamespace

        class Result:
            def __init__(self, values):
                self.values = values

            def all(self):
                return self.values

        class FakeDb:
            def __init__(self, catalogs):
                self.catalogs = catalogs

            def scalars(self, _statement):
                return Result(self.catalogs)

            def get(self, _model, catalog_id):
                return next((item for item in self.catalogs if item.id == catalog_id), None)

        catalogs = [
            SimpleNamespace(id=1, path="/media/archive", enabled=True),
            SimpleNamespace(id=2, path="/media/archive/2024", enabled=True),
            SimpleNamespace(id=3, path="/media/archive-old", enabled=True),
        ]
        db = FakeDb(catalogs)
        self.assertEqual(archive_grouping_catalog_scopes(db, 1), [1, 2])
        self.assertEqual(archive_grouping_catalog_scopes(db, 2), [2])
        self.assertEqual(archive_grouping_catalog_scopes(db, None), [1, 2, 3])


if __name__ == "__main__":
    unittest.main()
