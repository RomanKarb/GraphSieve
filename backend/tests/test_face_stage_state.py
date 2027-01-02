# SPDX-License-Identifier: GPL-3.0-only
import unittest
from unittest.mock import AsyncMock, patch

from app.workers.face_worker import FaceWorker

from app.services.face_stage import (
    is_face_media_type,
    face_stage_media_types,
    face_stage_skip_reason,
    face_stage_executor_required,
    face_stage_finalize_ids,
    resolve_face_stage_status,
    should_requeue_face_scan,
)
from app.services.processing_status import (
    PROCESSING_ACTIVE_JOB_STATUSES,
    PROCESSING_FAILED_JOB_STATUSES,
    normalize_processing_job_status,
)


class SharedProcessingBarrierStateTests(unittest.TestCase):
    def test_retry_wait_normalizes_to_queued_without_changing_terminal_states(self):
        self.assertEqual(normalize_processing_job_status("retry_wait"), "queued")
        self.assertEqual(normalize_processing_job_status("queued"), "queued")
        self.assertEqual(normalize_processing_job_status("processing"), "processing")
        self.assertEqual(normalize_processing_job_status("failed"), "failed")

    def test_processor_and_face_worker_share_barrier_statuses(self):
        self.assertEqual(PROCESSING_ACTIVE_JOB_STATUSES, ("queued", "processing", "retry_wait"))
        self.assertEqual(PROCESSING_FAILED_JOB_STATUSES, ("error", "failed"))
        self.assertNotIn("error", PROCESSING_ACTIVE_JOB_STATUSES)
        self.assertNotIn("failed", PROCESSING_ACTIVE_JOB_STATUSES)


class FaceStageMediaScopeTests(unittest.TestCase):
    def test_only_images_and_video_are_eligible(self):
        for media_type in ("image", "video", " IMAGE ", "Video"):
            with self.subTest(media_type=media_type):
                self.assertTrue(is_face_media_type(media_type))
        for media_type in ("audio", "music", "document", "", None, "unknown"):
            with self.subTest(media_type=media_type):
                self.assertFalse(is_face_media_type(media_type))

    def test_video_setting_controls_exactly_which_media_types_enter_stage_eight(self):
        self.assertEqual(face_stage_media_types(False), ("image",))
        self.assertEqual(face_stage_media_types(True), ("image", "video"))

    def test_disabled_video_has_a_specific_skip_reason_not_an_unfinished_queue_entry(self):
        self.assertIn("поиск лиц в видео выключен", face_stage_skip_reason("video", video_enabled=False).lower())
        self.assertEqual(face_stage_skip_reason("video", video_enabled=True), "")
        self.assertIn("только фото и видео", face_stage_skip_reason("audio", video_enabled=False).lower())

    def test_face_executor_runs_only_when_real_pending_or_processing_work_exists(self):
        self.assertTrue(face_stage_executor_required({"pending": 1, "processing": 0}))
        self.assertTrue(face_stage_executor_required({"pending": 0, "processing": 2}))
        self.assertFalse(face_stage_executor_required({"pending": 0, "processing": 0, "completed": 8}))
        self.assertFalse(face_stage_executor_required({"pending": 0, "processing": 0, "errors": 2}))
        self.assertFalse(face_stage_executor_required(None))

    def test_completed_stage_journal_does_not_get_finalized_repeatedly(self):
        statuses = {1: "completed", 2: "processing", 3: "failed"}
        self.assertEqual(face_stage_finalize_ids([1, 2, 3, 4], statuses), [2, 4])
        self.assertEqual(face_stage_finalize_ids([1, 3], statuses), [])
        self.assertEqual(face_stage_finalize_ids([2, 2, 4], statuses), [2, 4])




    def test_passerby_observation_uses_media_and_unique_frame_timestamp(self):
        from app.services.face_stage import face_observation_key

        still_a = face_observation_key(10, None)
        still_b = face_observation_key(11, None)
        frame_a = face_observation_key(20, 1.0001)
        same_frame = face_observation_key(20, 1.0004)
        later_frame = face_observation_key(20, 1.5)

        self.assertEqual(still_a, (10, None))
        self.assertNotEqual(still_a, still_b)
        self.assertEqual(frame_a, same_frame)
        self.assertNotEqual(frame_a, later_frame)

class FaceStageRetryPolicyTests(unittest.TestCase):
    def test_only_cancelled_scan_jobs_are_automatically_requeued(self):
        self.assertTrue(should_requeue_face_scan("cancelled", "pending"))
        self.assertTrue(should_requeue_face_scan("cancelled", None))
        self.assertFalse(should_requeue_face_scan("error", "failed"))
        self.assertFalse(should_requeue_face_scan("error", "pending"))
        self.assertFalse(should_requeue_face_scan("completed", "failed"))
        self.assertFalse(should_requeue_face_scan("processing", "failed"))

    def test_previously_skipped_video_is_requeued_after_video_search_is_enabled(self):
        self.assertTrue(should_requeue_face_scan("completed", "skipped"))
        self.assertTrue(should_requeue_face_scan("pending", "skipped"))
        self.assertFalse(should_requeue_face_scan("error", "skipped"))


class FaceStageStatusTests(unittest.TestCase):
    def test_yunet_claim_is_processing(self):
        self.assertEqual(
            resolve_face_stage_status("processing"),
            "processing",
        )

    def test_detected_faces_wait_for_adaface_unless_in_the_live_batch(self):
        self.assertEqual(
            resolve_face_stage_status("completed", has_detected_faces=True),
            "pending",
        )
        self.assertEqual(
            resolve_face_stage_status("completed", has_detected_faces=True, active_batch=True),
            "processing",
        )

    def test_successful_scan_without_faces_is_completed(self):
        self.assertEqual(resolve_face_stage_status("completed"), "completed")

    def test_scan_and_region_errors_are_terminal(self):
        self.assertEqual(resolve_face_stage_status("error"), "failed")
        self.assertEqual(
            resolve_face_stage_status("completed", has_region_error=True),
            "failed",
        )
        # An error always wins over a stale worker "active" claim.
        self.assertEqual(
            resolve_face_stage_status("processing", has_region_error=True, active_batch=True),
            "failed",
        )

    def test_files_without_a_scan_or_faces_remain_pending(self):
        self.assertEqual(resolve_face_stage_status(None), "pending")
        self.assertEqual(resolve_face_stage_status("pending"), "pending")


class UnifiedPipelineOwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def test_face_stage_is_invoked_inline_and_drains_until_idle(self):
        executor = FaceWorker()
        with patch.object(executor, "_run", new=AsyncMock()) as run:
            await executor.run_until_idle()
        run.assert_awaited_once_with(stop_when_idle=True)

    async def test_face_executor_rejects_a_second_concurrent_owner(self):
        executor = FaceWorker()
        executor.running = True
        with self.assertRaisesRegex(RuntimeError, "уже выполняется"):
            await executor.run_until_idle()

    def test_legacy_start_delegates_to_processor_without_creating_a_second_task(self):
        executor = FaceWorker()
        with patch("app.workers.processor.processor.start") as start:
            executor.start()
        start.assert_called_once_with()
        self.assertIsNone(executor.task)


if __name__ == "__main__":
    unittest.main()
