# SPDX-License-Identifier: GPL-3.0-only
import unittest

from app.services.system_logs import split_system_log_line


class SystemLogTimestampTests(unittest.TestCase):
    def test_extracts_standard_python_backend_timestamp(self):
        timestamp, message = split_system_log_line(
            "2027-01-02 18:31:45 INFO app.workers.face_worker: [SYSTEM_EVENT] YuNet started file_id=42."
        )
        self.assertEqual(timestamp, "2027-01-02 18:31:45")
        self.assertEqual(message, "INFO app.workers.face_worker: [SYSTEM_EVENT] YuNet started file_id=42.")

    def test_extracts_iso_timestamp_with_milliseconds_and_timezone(self):
        timestamp, message = split_system_log_line(
            "[2027-01-02T18:31:45.123+01:00] Stage 8 completed."
        )
        self.assertEqual(timestamp, "2027-01-02T18:31:45.123+01:00")
        self.assertEqual(message, "Stage 8 completed.")

    def test_keeps_lines_without_a_leading_timestamp(self):
        line = "Traceback (most recent call last):"
        timestamp, message = split_system_log_line(line)
        self.assertIsNone(timestamp)
        self.assertEqual(message, line)

    def test_empty_input_is_safe(self):
        self.assertEqual(split_system_log_line(None), (None, ""))


if __name__ == "__main__":
    unittest.main()
