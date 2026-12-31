# SPDX-License-Identifier: GPL-3.0-only
"""Durable updater progress protocol regression tests."""
import json
import tempfile
import unittest
from pathlib import Path

from update_progress import (
    public_update_progress,
    read_update_progress,
    write_update_progress,
)


class UpdateProgressStateTests(unittest.TestCase):
    def test_progress_percent_is_monotonic_for_one_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = write_update_progress(Path(tmp), {
                "attempt_id": "attempt-1",
                "status": "installing",
                "phase": "download",
                "progress_percent": 32,
            })
            second = write_update_progress(Path(tmp), {
                "attempt_id": "attempt-1",
                "status": "installing",
                "phase": "snapshot",
                "progress_percent": 20,
            })
            self.assertEqual(first["progress_percent"], 32)
            self.assertEqual(second["progress_percent"], 32)
            self.assertEqual(second["phase"], "snapshot")

    def test_terminal_state_cannot_be_overwritten_by_late_heartbeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_update_progress(Path(tmp), {
                "attempt_id": "attempt-1",
                "status": "installing",
                "phase": "health_check",
                "progress_percent": 97,
            })
            terminal = write_update_progress(Path(tmp), {
                "attempt_id": "attempt-1",
                "status": "rolled_back",
                "phase": "rollback_completed",
                "progress_percent": 100,
            })
            late = write_update_progress(Path(tmp), {
                "attempt_id": "attempt-1",
                "status": "installing",
                "phase": "stale_heartbeat",
                "message": "late update",
                "progress_percent": 99,
            })
            self.assertEqual(terminal["status"], "rolled_back")
            self.assertEqual(late["status"], "rolled_back")
            self.assertEqual(late["phase"], "rollback_completed")
            self.assertEqual(read_update_progress(tmp)["status"], "rolled_back")

    def test_new_attempt_replaces_old_attempt_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_update_progress(Path(tmp), {
                "attempt_id": "attempt-1",
                "status": "completed",
                "progress_percent": 100,
                "phase": "completed",
            })
            next_attempt = write_update_progress(Path(tmp), {
                "attempt_id": "attempt-2",
                "status": "installing",
                "phase": "download",
                "progress_percent": 2,
            })
            self.assertEqual(next_attempt["attempt_id"], "attempt-2")
            self.assertEqual(next_attempt["status"], "installing")
            self.assertEqual(next_attempt["progress_percent"], 2)

    def test_public_progress_never_exposes_websocket_secret(self):
        value = {
            "attempt_id": "attempt-1",
            "status": "installing",
            "status_ws_token": "highly-sensitive-test-token",
            "status_ws_port": 43210,
            "progress_percent": 5,
        }
        public = public_update_progress(value)
        self.assertNotIn("status_ws_token", public)
        self.assertEqual(public["status_ws_port"], 43210)


if __name__ == "__main__":
    unittest.main()
