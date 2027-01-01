# SPDX-License-Identifier: GPL-3.0-only
import unittest
from pathlib import Path

from service import _updater_python_path


class UpdaterInterpreterPathTests(unittest.TestCase):
    def test_windows_venv_interpreter_path(self):
        root = Path("/project")
        self.assertEqual(
            _updater_python_path(root, windows=True),
            root / "backend" / ".venv" / "Scripts" / "python.exe",
        )

    def test_posix_venv_interpreter_path(self):
        root = Path("/project")
        self.assertEqual(
            _updater_python_path(root, windows=False),
            root / "backend" / ".venv" / "bin" / "python",
        )


if __name__ == "__main__":
    unittest.main()
