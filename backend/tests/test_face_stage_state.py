# SPDX-License-Identifier: GPL-3.0-only
import unittest

from app.services.face_stage import (
    is_face_media_type,
    resolve_face_stage_status,
    should_requeue_face_scan,
)


class FaceStageMediaScopeTests(unittest.TestCase):
    def test_only_images_and_video_are_eligible(self):
        for media_type in ("image", "video", " IMAGE ", "Video"):
            with self.subTest(media_type=media_type):
                self.assertTrue(is_face_media_type(media_type))
        for media_type in ("audio", "music", "document", "", None, "unknown"):
            with self.subTest(media_type=media_type):
                self.assertFalse(is_face_media_type(media_type))


class FaceStageRetryPolicyTests(unittest.TestCase):
    def test_only_cancelled_scan_jobs_are_automatically_requeued(self):
        self.assertTrue(should_requeue_face_scan("cancelled", "pending"))
        self.assertTrue(should_requeue_face_scan("cancelled", None))
        self.assertFalse(should_requeue_face_scan("error", "failed"))
        self.assertFalse(should_requeue_face_scan("error", "pending"))
        self.assertFalse(should_requeue_face_scan("completed", "failed"))
        self.assertFalse(should_requeue_face_scan("processing", "failed"))


class FaceStageStatusTests(unittest.TestCase):
    def test_yunet_claim_is_processing(self):
        self.assertEqual(
            resolve_face_stage_status("processing"),
            "processing",
        )

    def test_detected_faces_wait_for_sface_unless_in_the_live_batch(self):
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


if __name__ == "__main__":
    unittest.main()
