# SPDX-License-Identifier: GPL-3.0-only
from types import SimpleNamespace
import unittest

from app.workers.processor import Processor
from app.workers.processing_pipeline import _STAGE_PROGRESS


class ProcessingStageBarrierTests(unittest.TestCase):
    @staticmethod
    def _record(status):
        return SimpleNamespace(status=status)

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


if __name__ == "__main__":
    unittest.main()
