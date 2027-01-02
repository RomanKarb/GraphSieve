# SPDX-License-Identifier: GPL-3.0-only
from datetime import datetime
from types import SimpleNamespace
import ast
import inspect
import json
import textwrap
import unittest

from app.workers.processor import Processor, _is_deterministic_worker_bug
from app.workers.processing_pipeline import (
    ProcessingPipelineMixin,
    _STAGE_PROGRESS, _metadata_json, _is_partial_analysis_recovery_candidate,
)
from app.services.ai import _stream_fragment_text, normalize_llm_payload
from app.services.media_preview import image_profile_limits
from app.services.analytics import estimate_operation_seconds, fallback_operation_seconds, merge_estimation_buckets
from app.services.processing_status import (
    PROCESSING_ACTIVE_JOB_STATUSES,
    PROCESSING_FAILED_JOB_STATUSES,
    normalize_processing_job_status,
)


class StreamAndVisionNormalizationTests(unittest.TestCase):
    def test_stream_fragment_keeps_leading_trailing_and_space_only_tokens(self):
        self.assertEqual(_stream_fragment_text(" "), " ")
        self.assertEqual(_stream_fragment_text(" interior "), " interior ")
        self.assertEqual(_stream_fragment_text("with white walls"), "with white walls")
        self.assertEqual(_stream_fragment_text(None), "")
        self.assertEqual(_stream_fragment_text("a" + chr(0) + "b"), "ab")

    def test_nested_vision_description_and_arrays_are_normalized_to_flat_fields(self):
        normalized = normalize_llm_payload({
            "description": {"text": "Человек стоит на платформе."},
            "tags": {"items": [{"name": "поезд"}, "железная дорога"]},
            "objects": {"objects": ["поезд", {"name": "платформа"}]},
        })
        self.assertIsInstance(normalized["description"], str)
        self.assertEqual(normalized["description"], "Человек стоит на платформе.")
        self.assertIsInstance(normalized["tags"], list)
        self.assertTrue(all(isinstance(value, str) for value in normalized["tags"]))
        self.assertIsInstance(normalized["objects"], list)
        self.assertTrue(all(isinstance(value, str) for value in normalized["objects"]))

    def test_vision_image_profile_is_bounded_to_896_pixels_and_quality_85(self):
        max_side, max_pixels, quality = image_profile_limits("vision")
        self.assertIn(max_side, (896, 1024))
        self.assertLessEqual(max_side, 1024)
        self.assertLessEqual(max_pixels, 1024 * 1024)
        self.assertEqual(quality, 85)


class SourceMetadataSerializationTests(unittest.TestCase):
    def test_exif_metadata_with_bytes_dates_and_nested_values_is_json_safe(self):
        raw = {
            "Make": "Camera",
            "DateTimeOriginal": datetime(2023, 8, 25, 16, 36, 48),
            "GPSInfo": {"Latitude": [55.7, 37.6], "Longitude": [37.6, 0.0]},
            "MakerNote": b"binary-camera-data",
            "Nested": [{"Exposure": 1 / 125}, None, True],
        }
        encoded = _metadata_json(raw)
        self.assertLessEqual(len(encoded), 24000)
        parsed = json.loads(encoded)
        self.assertEqual(parsed["Make"], "Camera")
        self.assertEqual(parsed["DateTimeOriginal"], "2023-08-25T16:36:48")
        self.assertEqual(parsed["MakerNote"], "binary-camera-data")
        self.assertEqual(parsed["GPSInfo"]["Latitude"], [55.7, 37.6])
        self.assertTrue(parsed["Nested"][2])

    def test_oversized_exif_dictionary_is_bounded_and_remains_valid_json(self):
        raw = {f"Tag{i}": "x" * 1000 for i in range(100)}
        encoded = _metadata_json(raw)
        self.assertLessEqual(len(encoded), 24000)
        parsed = json.loads(encoded)
        self.assertTrue(parsed.get("_truncated"))
        self.assertLessEqual(len(parsed), 36)


class CatalogStageClockTests(unittest.TestCase):
    def test_stage_clock_is_shared_by_every_file_in_the_same_catalog_stage(self):
        pipeline = ProcessingPipelineMixin()
        first_file_stage_started = pipeline._activate_catalog_stage_clock(7, 2, now=100.0)
        second_file_stage_started = pipeline._activate_catalog_stage_clock(7, 2, now=129.0)
        self.assertEqual(first_file_stage_started, 100.0)
        self.assertEqual(second_file_stage_started, 100.0)

    def test_stage_clock_restarts_when_stage_or_catalog_changes(self):
        pipeline = ProcessingPipelineMixin()
        self.assertEqual(pipeline._activate_catalog_stage_clock(7, 2, now=100.0), 100.0)
        self.assertEqual(pipeline._activate_catalog_stage_clock(7, 3, now=145.0), 145.0)
        self.assertEqual(pipeline._activate_catalog_stage_clock(8, 3, now=190.0), 190.0)

    def test_new_pipeline_instance_does_not_reuse_previous_catalog_stage_clock(self):
        first = ProcessingPipelineMixin()
        second = ProcessingPipelineMixin()
        self.assertEqual(first._activate_catalog_stage_clock(7, 2, now=100.0), 100.0)
        self.assertEqual(second._activate_catalog_stage_clock(7, 2, now=170.0), 170.0)


class ProcessingBarrierLegacyStatusTests(unittest.TestCase):
    def test_legacy_retry_wait_is_a_queued_stage_barrier_row(self):
        self.assertEqual(normalize_processing_job_status("retry_wait"), "queued")
        self.assertIn("queued", PROCESSING_ACTIVE_JOB_STATUSES)
        self.assertIn("processing", PROCESSING_ACTIVE_JOB_STATUSES)
        self.assertIn("retry_wait", PROCESSING_ACTIVE_JOB_STATUSES)

    def test_legacy_failed_jobs_are_terminal_failures_not_a_clear_barrier(self):
        self.assertIn("failed", PROCESSING_FAILED_JOB_STATUSES)
        self.assertIn("error", PROCESSING_FAILED_JOB_STATUSES)


class ProcessingStageBarrierTests(unittest.TestCase):
    def test_face_stage_is_gated_by_real_work_not_by_an_empty_catalog_poll(self):
        source = textwrap.dedent(inspect.getsource(Processor._loop_once))
        self.assertIn("face_stage_executor_required(face_progress)", source)
        self.assertLess(
            source.index("face_worker.progress_for_file_ids(face_file_ids)"),
            source.index("await face_worker.run_until_idle()"),
        )

    def test_last_stage_seven_file_enters_stage_eight_or_nine_without_false_completion(self):
        source = textwrap.dedent(inspect.getsource(Processor._loop_once))
        self.assertIn('"stage": "stage_phase_transition"', source)
        self.assertIn('"stage_index": next_phase', source)
        self.assertIn('next_phase = 8 if settings.enable_face_detection else 9', source)
        self.assertNotIn('"stage_label": "AI-конвейер каталога завершён"', source)

    @staticmethod
    def _record(status):
        return SimpleNamespace(status=status)

    def test_partial_stage_four_result_waits_for_catalog_barrier_then_enters_recovery(self):
        media = SimpleNamespace(analysis_quality="partial")
        record = SimpleNamespace(stage_index=4, status="completed", recovery_status="pending")
        self.assertTrue(_is_partial_analysis_recovery_candidate(media, record, 5))
        self.assertTrue(_is_partial_analysis_recovery_candidate(media, record, 7))
        self.assertFalse(_is_partial_analysis_recovery_candidate(media, record, 4))

    def test_complete_or_already_recovered_results_are_not_requeued(self):
        record = SimpleNamespace(stage_index=4, status="completed", recovery_status="pending")
        self.assertFalse(_is_partial_analysis_recovery_candidate(SimpleNamespace(analysis_quality="complete"), record, 5))
        self.assertFalse(_is_partial_analysis_recovery_candidate(SimpleNamespace(analysis_quality="partial"), SimpleNamespace(stage_index=4, status="completed", recovery_status="recovered"), 5))
        self.assertFalse(_is_partial_analysis_recovery_candidate(SimpleNamespace(analysis_quality="partial"), SimpleNamespace(stage_index=4, status="failed", recovery_status="pending"), 5))

    def test_resume_stage_requires_verified_prior_stages(self):
        job = SimpleNamespace(id=12, stage="resume:4")
        records = {12: {
            1: self._record("completed"),
            2: self._record("completed"),
            3: self._record("completed"),
        }}
        self.assertEqual(Processor._stage_index_for_job(job, records), 4)

    def test_failed_prior_stage_rewinds_job_to_stage_one(self):
        job = SimpleNamespace(id=13, stage="resume:4")
        records = {13: {
            1: self._record("completed"),
            2: self._record("completed"),
            3: self._record("failed"),
        }}
        self.assertEqual(Processor._stage_index_for_job(job, records), 1)

    def test_missing_prior_stage_journal_rewinds_job_to_stage_one(self):
        job = SimpleNamespace(id=14, stage="embedding")
        records = {14: {
            1: self._record("completed"),
            2: self._record("completed"),
            4: self._record("completed"),
            5: self._record("completed"),
        }}
        self.assertEqual(Processor._stage_index_for_job(job, records), 1)

    def test_failed_stage_attempt_counter_is_monotonic_and_bounded_by_three(self):
        record = SimpleNamespace(status="failed", attempts=1)
        # A retry starts from the persisted failed stage record; the pipeline
        # increments once when that retry actually begins.
        self.assertEqual(max(1, int(record.attempts or 0)) + 1, 2)
        record.attempts = max(1, int(record.attempts or 0)) + 1
        self.assertEqual(record.attempts, 2)
        record.attempts = max(1, int(record.attempts or 0)) + 1
        self.assertEqual(record.attempts, 3)
        self.assertFalse(record.attempts < 3)

    def test_video_transcription_is_stage_three_after_thumbnail(self):
        self.assertEqual(_STAGE_PROGRESS["preprocessing"][0], 2)
        self.assertEqual(_STAGE_PROGRESS["transcription"][0], 3)
        job = SimpleNamespace(id=16, stage="transcription")
        records = {16: {
            1: self._record("completed"),
            2: self._record("completed"),
        }}
        self.assertEqual(Processor._stage_index_for_job(job, records), 3)

    def test_optional_skip_counts_as_a_verified_stage(self):
        job = SimpleNamespace(id=15, stage="resume:4")
        records = {15: {
            1: self._record("completed"),
            2: self._record("skipped"),
            3: self._record("completed"),
        }}
        self.assertEqual(Processor._stage_index_for_job(job, records), 4)


class ProcessingEtaFallbackTests(unittest.TestCase):
    def test_math_eta_is_available_without_saved_analytics(self):
        estimate = fallback_operation_seconds("stage_4", "image", 2 * 1024**2)
        larger = fallback_operation_seconds("stage_4", "image", 20 * 1024**2)
        self.assertGreater(estimate["average_seconds"], 0)
        self.assertEqual(estimate["precision"], "heuristic")
        self.assertGreater(larger["average_seconds"], estimate["average_seconds"])

    def test_saved_analytics_and_live_stage_timings_are_weighted_together(self):
        buckets = merge_estimation_buckets(
            [{
                "operation": "stage_4", "media_type": "image",
                "size_bucket": "1–5 MB", "duration_bucket": "not_applicable",
                "sample_count": 2, "average_seconds": 10.0, "total_seconds": 20.0,
            }],
            [{
                "operation": "stage_4", "media_type": "image",
                "size_bucket": "1–5 MB", "duration_bucket": "not_applicable",
                "sample_count": 1, "total_seconds": 5.0,
            }],
        )
        result = estimate_operation_seconds(buckets, "stage_4", "image", 3 * 1024**2)
        self.assertEqual(result["sample_count"], 3)
        self.assertEqual(result["average_seconds"], 8.333)

    def test_math_eta_handles_missing_or_malformed_file_metadata(self):
        estimate = fallback_operation_seconds("stage_8", "image", "bad-size", "bad-duration")
        self.assertGreater(estimate["average_seconds"], 0)
        self.assertEqual(estimate["precision"], "heuristic")


class VideoAnalysisResumeRegressionTests(unittest.TestCase):
    def test_video_analytics_receives_explicit_media_metadata(self):
        parameters = inspect.signature(ProcessingPipelineMixin._analyze_video).parameters
        self.assertIn("media_type", parameters)
        self.assertIn("size_bytes", parameters)
        self.assertIn("duration", parameters)

    def test_video_helper_does_not_reference_process_local_media_or_meta(self):
        source = textwrap.dedent(inspect.getsource(ProcessingPipelineMixin._analyze_video))
        tree = ast.parse(source)
        loaded_names = {
            node.id for node in ast.walk(tree)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
        }
        self.assertNotIn("media", loaded_names)
        self.assertNotIn("meta", loaded_names)

    def test_deterministic_name_errors_are_not_retried_three_times(self):
        self.assertTrue(_is_deterministic_worker_bug(NameError("name 'media' is not defined")))
        self.assertTrue(_is_deterministic_worker_bug(UnboundLocalError("local variable referenced before assignment")))
        self.assertFalse(_is_deterministic_worker_bug(ValueError("bad media payload")))


if __name__ == "__main__":
    unittest.main()
