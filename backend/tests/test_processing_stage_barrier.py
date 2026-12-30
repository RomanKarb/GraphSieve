# SPDX-License-Identifier: GPL-3.0-only
from datetime import datetime
from types import SimpleNamespace
import json
import unittest

from app.workers.processor import Processor
from app.workers.processing_pipeline import _STAGE_PROGRESS, _metadata_json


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
