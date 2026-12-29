import importlib.util
import os
import stat
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import service

_HANDOFF_PATH = Path(__file__).resolve().parents[1] / "scripts" / "update_handoff.py"
_HANDOFF_SPEC = importlib.util.spec_from_file_location("update_handoff", _HANDOFF_PATH)
update_handoff = importlib.util.module_from_spec(_HANDOFF_SPEC)
_HANDOFF_SPEC.loader.exec_module(update_handoff)


class HandoffProcessTests(unittest.TestCase):
    def test_current_process_is_detected_as_alive(self):
        self.assertTrue(update_handoff.process_alive(os.getpid()))

    def test_zero_pid_is_detected_as_exited(self):
        self.assertFalse(update_handoff.process_alive(0))


class SafeUpdateArchiveTests(unittest.TestCase):
    def test_extracts_regular_project_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "extract"
            archive_path = Path(tmp) / "source.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("GraphSieve-main/service.py", "print('ok')\n")
                archive.writestr("GraphSieve-main/scripts/helper.py", "print('helper')\n")
            with zipfile.ZipFile(archive_path) as archive:
                service.safe_extract_zip(archive, target)
            self.assertEqual((target / "GraphSieve-main" / "service.py").read_text(), "print('ok')\n")

    def test_rejects_parent_directory_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "extract"
            archive_path = Path(tmp) / "source.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("../outside.txt", "nope")
            with zipfile.ZipFile(archive_path) as archive:
                with self.assertRaises(RuntimeError):
                    service.safe_extract_zip(archive, target)
            self.assertFalse((Path(tmp) / "outside.txt").exists())

    def test_rejects_windows_drive_and_backslash_traversal(self):
        for member_name in ("C:\\Windows\\system.ini", "..\\outside.txt"):
            with self.subTest(member_name=member_name), tempfile.TemporaryDirectory() as tmp:
                target = Path(tmp) / "extract"
                archive_path = Path(tmp) / "source.zip"
                with zipfile.ZipFile(archive_path, "w") as archive:
                    archive.writestr(member_name, "nope")
                with zipfile.ZipFile(archive_path) as archive:
                    with self.assertRaises(RuntimeError):
                        service.safe_extract_zip(archive, target)

    def test_rejects_duplicate_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "extract"
            archive_path = Path(tmp) / "source.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("GraphSieve-main/file.txt", "first")
                archive.writestr("GraphSieve-main/file.txt", "second")
            with zipfile.ZipFile(archive_path) as archive:
                with self.assertRaises(RuntimeError):
                    service.safe_extract_zip(archive, target)

    def test_rejects_oversized_unpacked_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "extract"
            archive_path = Path(tmp) / "source.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("GraphSieve-main/file.txt", "too large")
            with zipfile.ZipFile(archive_path) as archive:
                with self.assertRaises(RuntimeError):
                    service.safe_extract_zip(archive, target, max_total_size=4)

    def test_rejects_symbolic_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "extract"
            archive_path = Path(tmp) / "source.zip"
            info = zipfile.ZipInfo("GraphSieve-main/link")
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr(info, "../../outside.txt")
            with zipfile.ZipFile(archive_path) as archive:
                with self.assertRaises(RuntimeError):
                    service.safe_extract_zip(archive, target)


if __name__ == "__main__":
    unittest.main()
