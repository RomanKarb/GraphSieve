# SPDX-License-Identifier: GPL-3.0-only
import hashlib
import tempfile
import unittest
from pathlib import Path
from app.workers.hash_worker import HashWorker

class HashWorkerTests(unittest.TestCase):
    def test_streaming_hashes_are_stable(self):
        payload=(b"RoSH Memory durable hash queue\0" * 400_000)
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"sample.bin"
            path.write_bytes(payload)
            fast, sha=HashWorker._hash(str(path))
            self.assertTrue(fast)
            self.assertEqual(sha, hashlib.sha256(payload).hexdigest())
            fast2, sha2=HashWorker._hash(str(path))
            self.assertEqual(fast, fast2)
            self.assertEqual(sha, sha2)

if __name__ == "__main__":
    unittest.main()
