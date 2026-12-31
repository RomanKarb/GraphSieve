# SPDX-License-Identifier: GPL-3.0-only
import json
import tempfile
import unittest
from unittest import mock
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
            self.assertTrue(Path(snapshot["backup_dir"]).samefile(stable))
            self.assertEqual(len(list((root / ".runtime" / "updates").glob("last-known-good*"))), 1)

    def test_recovers_previous_backup_if_power_fails_during_directory_swap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service = root / ".runtime" / "service"
            service.mkdir(parents=True)
            source = self._snapshot(root, "0.14.27", "interrupted")
            promote_last_good_snapshot(
                source, root, service,
                previous_version="0.14.27", installed_version="0.14.28",
                attempted_version="0.14.28", server_version="0.14.28",
                attempt_id="attempt-interrupted",
            )
            stable = root / ".runtime" / "updates" / "last-known-good"
            previous = stable.with_name(".last-known-good-previous-interrupted")
            stable.rename(previous)
            snapshot, recovery = load_last_good_snapshot(root)
            self.assertEqual(recovery["previous_version"], "0.14.27")
            self.assertTrue(Path(snapshot["backup_dir"]).samefile(previous))
            self.assertTrue(Path(snapshot["python_freeze_file"]).is_file())

    def test_recovers_new_backup_if_power_fails_after_staged_directory_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service = root / ".runtime" / "service"
            service.mkdir(parents=True)
            source = self._snapshot(root, "0.14.27", "staged")
            updates = root / ".runtime" / "updates"
            staging_path = updates / ".last-known-good-simulated.tmp"
            promote_last_good_snapshot(
                source, root, service,
                previous_version="0.14.27", installed_version="0.14.28",
                attempted_version="0.14.28", server_version="0.14.28",
                attempt_id="attempt-staged",
            )
            stable = updates / "last-known-good"
            recovery = json.loads((stable / "recovery.json").read_text(encoding="utf-8"))
            snapshot_data = json.loads((stable / "snapshot.json").read_text(encoding="utf-8"))
            snapshot_data["backup_dir"] = str(staging_path)
            if snapshot_data.get("python_freeze_file"):
                snapshot_data["python_freeze_file"] = str(staging_path / "python-freeze.txt")
            (stable / "snapshot.json").write_text(json.dumps(snapshot_data), encoding="utf-8")
            (stable / "recovery.json").write_text(json.dumps(recovery), encoding="utf-8")
            snapshot, loaded_recovery = load_last_good_snapshot(root)
            self.assertEqual(loaded_recovery["attempt_id"], "attempt-staged")
            self.assertTrue(Path(snapshot["backup_dir"]).samefile(stable))
            self.assertTrue(Path(snapshot["python_freeze_file"]).is_file())

    def test_failed_directory_swap_preserves_previous_stable_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service = root / ".runtime" / "service"
            service.mkdir(parents=True)
            first = self._snapshot(root, "0.14.26", "stable-swap")
            promote_last_good_snapshot(
                first, root, service,
                previous_version="0.14.26", installed_version="0.14.27",
                attempted_version="0.14.27", server_version="0.14.27",
                attempt_id="attempt-stable-swap",
            )
            stable = root / ".runtime" / "updates" / "last-known-good"
            previous = json.loads((stable / "recovery.json").read_text(encoding="utf-8"))

            second = self._snapshot(root, "0.14.27", "failed-swap")
            real_replace = Path.replace

            def fail_only_staging_swap(path, target):
                target_path = Path(target)
                if (path.name.startswith(".last-known-good-")
                        and path.suffix == ".tmp"
                        and target_path.name == "last-known-good"):
                    raise PermissionError("simulated Windows directory rename lock")
                return real_replace(path, target)

            with mock.patch.object(Path, "replace", new=fail_only_staging_swap):
                with self.assertRaises(PermissionError):
                    promote_last_good_snapshot(
                        second, root, service,
                        previous_version="0.14.27", installed_version="0.14.28",
                        attempted_version="0.14.28", server_version="0.14.28",
                        attempt_id="attempt-failed-swap",
                    )

            self.assertTrue(stable.is_dir())
            current = json.loads((stable / "recovery.json").read_text(encoding="utf-8"))
            self.assertEqual(current["attempt_id"], previous["attempt_id"])
            snapshot, recovery = load_last_good_snapshot(root)
            self.assertEqual(recovery["installed_version"], "0.14.27")
            self.assertTrue(Path(snapshot["backup_dir"]).samefile(stable))

    def test_failed_state_commit_keeps_previous_backup_and_source_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service = root / ".runtime" / "service"
            service.mkdir(parents=True)
            first = self._snapshot(root, "0.14.26", "stable")
            promote_last_good_snapshot(
                first, root, service,
                previous_version="0.14.26", installed_version="0.14.27",
                attempted_version="0.14.27", server_version="0.14.27",
                attempt_id="attempt-stable",
            )
            stable = root / ".runtime" / "updates" / "last-known-good"
            original_recovery = json.loads((stable / "recovery.json").read_text(encoding="utf-8"))
            second = self._snapshot(root, "0.14.27", "next")
            source = Path(second["backup_dir"])
            real_write = __import__("update_recovery").write_json_atomic

            def fail_only_state_file(path, payload):
                if Path(path).name == "update-state.json":
                    raise PermissionError("simulated state file lock")
                return real_write(path, payload)

            with mock.patch("update_recovery.write_json_atomic", side_effect=fail_only_state_file):
                with self.assertRaises(PermissionError):
                    promote_last_good_snapshot(
                        second, root, service,
                        previous_version="0.14.27", installed_version="0.14.28",
                        attempted_version="0.14.28", server_version="0.14.28",
                        attempt_id="attempt-next",
                    )

            current_recovery = json.loads((stable / "recovery.json").read_text(encoding="utf-8"))
            self.assertEqual(current_recovery["attempt_id"], original_recovery["attempt_id"])
            self.assertTrue(source.is_dir())
            snapshot, recovery = load_last_good_snapshot(root)
            self.assertEqual(recovery["installed_version"], "0.14.27")
            self.assertTrue(Path(snapshot["backup_dir"]).samefile(stable))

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
