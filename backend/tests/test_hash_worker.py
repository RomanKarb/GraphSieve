# SPDX-License-Identifier: GPL-3.0-only
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from app.workers.hash_worker import HashWorker
from app.services.resource_scheduler import scheduler, ResourceSnapshot

class HashWorkerTests(unittest.TestCase):
    def test_streaming_hashes_are_stable(self):
        payload=(b"GraphSieve durable hash queue\0" * 400_000)
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"sample.bin"
            path.write_bytes(payload)
            fast, sha=HashWorker._hash(str(path))
            self.assertTrue(fast)
            self.assertEqual(sha, hashlib.sha256(payload).hexdigest())
            fast2, sha2=HashWorker._hash(str(path))
            self.assertEqual(fast, fast2)
            self.assertEqual(sha, sha2)

    def test_ai_processor_does_not_recompute_perceptual_hash(self):
        backend=Path(__file__).resolve().parents[1]
        processor_source=(backend/"app"/"workers"/"processor.py").read_text(encoding="utf-8")
        hash_worker_source=(backend/"app"/"workers"/"hash_worker.py").read_text(encoding="utf-8")
        self.assertNotIn("perceptual_hash(path)", processor_source)
        self.assertIn("from app.services.advanced_media import perceptual_hash", hash_worker_source)

    def test_gpu_pressure_does_not_block_cpu_disk_hashing(self):
        snapshot=ResourceSnapshot(
            cpu_percent=12.0, memory_percent=35.0, available_memory_mb=12000,
            gpu_name="NVIDIA", gpu_utilization_percent=98,
            gpu_used_mb=7900, gpu_total_mb=8000,
            pressure="critical", compute_device_mode="auto",
        )
        with patch.object(scheduler,"snapshot",return_value=snapshot):
            allowed, _wait, details=scheduler.allow_cpu_hash_task(low_resource_mode=True)
        self.assertTrue(allowed)
        self.assertEqual(details["resource_class"],"cpu_disk")

    def test_cpu_pressure_still_throttles_hashing(self):
        snapshot=ResourceSnapshot(
            cpu_percent=99.0, memory_percent=40.0, available_memory_mb=8000,
            gpu_name="NVIDIA", gpu_utilization_percent=10,
            gpu_used_mb=1000, gpu_total_mb=8000,
            pressure="critical", compute_device_mode="auto",
        )
        with patch.object(scheduler,"snapshot",return_value=snapshot):
            allowed, _wait, _details=scheduler.allow_cpu_hash_task(low_resource_mode=True)
        self.assertFalse(allowed)


if __name__ == "__main__":
    unittest.main()
