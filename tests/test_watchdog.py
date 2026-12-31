# SPDX-License-Identifier: GPL-3.0-only
"""Regression tests for the singleton and identity-safe supervisor watchdog."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import watchdog


class WatchdogSingletonTests(unittest.TestCase):
    def test_windows_lock_is_shared_by_all_project_folders_for_current_user(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"LOCALAPPDATA": tmp}):
            self.assertEqual(
                watchdog.watchdog_lock_path(windows=True),
                Path(tmp) / "GraphSieve" / "watchdog.lock",
            )

    def test_only_one_watchdog_can_hold_the_os_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "watchdog.lock"
            first = watchdog.acquire_watchdog_instance_lock(lock_path)
            self.assertIsNotNone(first)
            try:
                second = watchdog.acquire_watchdog_instance_lock(lock_path)
                self.assertIsNone(second)
            finally:
                first.close()
            third = watchdog.acquire_watchdog_instance_lock(lock_path)
            self.assertIsNotNone(third)
            third.close()


class WatchdogManagerIdentityTests(unittest.TestCase):
    def test_accepts_only_service_serve_from_the_same_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            self.assertTrue(watchdog.is_manager_command(
                [str(root / ".runtime" / "python.exe"), str(root / "service.py"), "serve"],
                root,
            ))

    def test_rejects_manager_from_another_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            other = root.parent / "other-graph"
            self.assertFalse(watchdog.is_manager_command(
                [str(other / "python.exe"), str(other / "service.py"), "serve"],
                root,
            ))

    def test_rejects_watchdog_or_non_serve_service_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            self.assertFalse(watchdog.is_manager_command(
                [str(root / "python.exe"), str(root / "watchdog.py")],
                root,
            ))
            self.assertFalse(watchdog.is_manager_command(
                [str(root / "python.exe"), str(root / "service.py"), "install"],
                root,
            ))

    def test_dead_or_foreign_pid_is_not_accepted_as_our_manager(self):
        self.assertFalse(watchdog.project_manager_state(0))


if __name__ == "__main__":
    unittest.main()
