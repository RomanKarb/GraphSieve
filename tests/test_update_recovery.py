# SPDX-License-Identifier: GPL-3.0-only
import json
import tempfile
import unittest
from pathlib import Path

from update_recovery import (
    detect_server_rollback,
    load_last_good_snapshot,
    promote_last_good_snapshot,
)


class LastKnownGoodTests(unittest.TestCase):
    def _snapshot(self, root: Path, version: str, attempt: str) -> dict:
        updates = root / ".runtime" / "updates"
        source = updates / f"rollback-{attempt}"
        (source / "files").mkdir(parents=True)
        (source / "files" / "service.py").write_text(f"# version {version}\n", encoding="utf-8")
        (source / "frontend-dist").mkdir()
        (source / "frontend-dist" / "index.html").write_text(version, encoding="utf-8")
        freeze = source / "python-freeze.txt"
        freeze.write_text("numpy==1.26.4\n", encoding="utf-8")
        return {
            "backup_dir": str(source),
            "backed_up": ["service.py"],
            "created": [],
            "dist_backed_up": True,
            "python_dependencies_touched": True,
            "frontend_dependencies_touched": True,
            "python_freeze_file": str(freeze),
            "previous_version": version,
            "attempted_version": "0.14.28",
        }

    def test_promotes_one_snapshot_and_replaces_the_previous_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service = root / ".runtime" / "service"
            service.mkdir(parents=True)
            (root / "version.json").write_text(json.dumps({"version": "0.14.27"}), encoding="utf-8")

            first = self._snapshot(root, "0.14.26", "first")
            promote_last_good_snapshot(
                first, root, service,
                previous_version="0.14.26", installed_version="0.14.27",
                attempted_version="0.14.27", server_version="0.14.27",
                attempt_id="attempt-1",
            )
            stable = root / ".runtime" / "updates" / "last-known-good"
            self.assertTrue((stable / "recovery.json").is_file())
            self.assertTrue((stable / "python-freeze.txt").is_file())
            self.assertFalse((root / ".runtime" / "updates" / "rollback-first").exists())

            second = self._snapshot(root, "0.14.27", "second")
            promote_last_good_snapshot(
                second, root, service,
                previous_version="0.14.27", installed_version="0.14.28",
                attempted_version="0.14.28", server_version="0.14.28",
                attempt_id="attempt-2",
            )
            snapshot, recovery = load_last_good_snapshot(root)
            self.assertEqual(recovery["previous_version"], "0.14.27")
            self.assertEqual(recovery["installed_version"], "0.14.28")
            self.assertEqual(Path(snapshot["backup_dir"]), stable)
            self.assertEqual(len(list((root / ".runtime" / "updates").glob("last-known-good*"))), 1)

    def test_detects_only_a_server_rollback_to_the_saved_predecessor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service = root / ".runtime" / "service"
            service.mkdir(parents=True)
            snapshot = self._snapshot(root, "0.14.27", "active")
            promote_last_good_snapshot(
                snapshot, root, service,
                previous_version="0.14.27", installed_version="0.14.28",
                attempted_version="0.14.28", server_version="0.14.28",
                attempt_id="attempt-3",
            )
            offer = detect_server_rollback(
                root, installed_version="0.14.28", server_version="0.14.27"
            )
            self.assertIsNotNone(offer)
            self.assertEqual(offer["restore_version"], "0.14.27")
            self.assertIn("База данных", offer["safe_scope"])

            self.assertIsNone(detect_server_rollback(
                root, installed_version="0.14.28", server_version="0.14.26"
            ))
            self.assertIsNone(detect_server_rollback(
                root, installed_version="0.14.28", server_version="0.14.27",
                dismissed_server_version="0.14.27",
            ))
            self.assertIsNone(detect_server_rollback(
                root, installed_version="0.14.27", server_version="0.14.27"
            ))


if __name__ == "__main__":
    unittest.main()
