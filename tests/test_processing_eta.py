from pathlib import Path
import sys
import unittest

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


class ProcessingEtaAnalyticsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from app.services.analytics import estimate_operation_seconds
            cls.estimate_operation_seconds = staticmethod(estimate_operation_seconds)
        except ModuleNotFoundError as error:
            raise unittest.SkipTest(f"backend test dependencies are not installed yet: {error}")

    def test_sparse_exact_bucket_does_not_override_stable_type_size_history(self):
        buckets = [
            {"operation":"stage_4","media_type":"video","size_bucket":"1–5 MB","duration_bucket":"30–120 с","sample_count":1,"average_seconds":900.0,"total_seconds":900.0},
            {"operation":"stage_4","media_type":"video","size_bucket":"1–5 MB","duration_bucket":"2–5 мин","sample_count":12,"average_seconds":12.0,"total_seconds":144.0},
        ]
        result = self.estimate_operation_seconds(buckets, "stage_4", "video", 2 * 1024**2, 60)
        self.assertEqual(result["precision"], "type_size")
        self.assertEqual(result["sample_count"], 12)
        self.assertEqual(result["average_seconds"], 12.0)

    def test_exact_bucket_wins_when_it_has_enough_samples(self):
        buckets = [
            {"operation":"stage_4","media_type":"image","size_bucket":"1–5 MB","duration_bucket":"not_applicable","sample_count":5,"average_seconds":8.0,"total_seconds":40.0},
            {"operation":"stage_4","media_type":"image","size_bucket":"5–20 MB","duration_bucket":"not_applicable","sample_count":50,"average_seconds":30.0,"total_seconds":1500.0},
        ]
        result = self.estimate_operation_seconds(buckets, "stage_4", "image", 2 * 1024**2)
        self.assertEqual(result["precision"], "exact")
        self.assertEqual(result["sample_count"], 5)
        self.assertEqual(result["average_seconds"], 8.0)

    def test_single_sample_remains_a_fallback_when_no_broader_history_exists(self):
        buckets = [{"operation":"stage_4","media_type":"image","size_bucket":"1–5 MB","duration_bucket":"not_applicable","sample_count":1,"average_seconds":7.0,"total_seconds":7.0}]
        result = self.estimate_operation_seconds(buckets, "stage_4", "image", 2 * 1024**2)
        self.assertEqual(result["precision"], "exact")
        self.assertEqual(result["sample_count"], 1)
        self.assertEqual(result["average_seconds"], 7.0)
