import importlib.util
import inspect
import json
import os
import stat
import sys
import tempfile
import unittest
from datetime import datetime, timezone
import zipfile
from io import StringIO
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import service

_HANDOFF_PATH = Path(__file__).resolve().parents[1] / "scripts" / "update_handoff.py"
_HANDOFF_SPEC = importlib.util.spec_from_file_location("update_handoff", _HANDOFF_PATH)
update_handoff = importlib.util.module_from_spec(_HANDOFF_SPEC)
_HANDOFF_SPEC.loader.exec_module(update_handoff)




class ManagerHealthIdentityTests(unittest.TestCase):
    def _state(self, root: Path, pid: int = 4321):
        service_dir = root / ".runtime" / "service"
        service_dir.mkdir(parents=True)
        (service_dir / "manager.pid").write_text(str(pid), encoding="ascii")
        state_file = service_dir / "state.json"
        state_file.write_text(json.dumps({
            "running": True,
            "manager_pid": pid,
            "api_port": 8000,
            "client_port": 7261,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }), encoding="utf-8")
        return state_file

    def test_foreign_process_with_matching_pid_does_not_pass_health_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "GraphSieve"
            root.mkdir()
            state_file = self._state(root)
            with (
                mock.patch.object(update_handoff, "process_alive", return_value=True),
                mock.patch.object(update_handoff, "_is_graphsieve_process", return_value=False) as identity,
                mock.patch.object(update_handoff, "_loopback_http_ok", return_value=True),
            ):
                snapshot = update_handoff.manager_health_snapshot(state_file)
            self.assertFalse(snapshot["ready"])
            self.assertFalse(snapshot["manager_alive"])
            self.assertIn("manager_identity=False", snapshot["detail"])
            identity.assert_called_once_with(4321, "service.py", root.resolve())

    def test_verified_project_manager_can_pass_health_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "GraphSieve"
            root.mkdir()
            state_file = self._state(root)
            with (
                mock.patch.object(update_handoff, "process_alive", return_value=True),
                mock.patch.object(update_handoff, "_is_graphsieve_process", return_value=True),
                mock.patch.object(update_handoff, "_loopback_http_ok", return_value=True),
            ):
                snapshot = update_handoff.manager_health_snapshot(state_file)
            self.assertTrue(snapshot["ready"])
            self.assertTrue(snapshot["manager_alive"])


class OllamaSupervisorTests(unittest.TestCase):
    def test_loopback_health_check_bypasses_system_proxies(self):
        response = mock.MagicMock()
        response.status = 200
        response.__enter__.return_value = response
        opener = mock.Mock()
        opener.open.return_value = response

        with mock.patch("service.urllib.request.build_opener", return_value=opener) as build_opener:
            self.assertTrue(service.health_ok("http://127.0.0.1:11434/api/tags"))

        proxy_handler = build_opener.call_args.args[0]
        self.assertIsInstance(proxy_handler, service.urllib.request.ProxyHandler)
        self.assertEqual(proxy_handler.proxies, {})
        opener.open.assert_called_once()
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 3.0)

    def test_supervisor_does_not_spawn_or_own_ollama_serve(self):
        source = Path(service.__file__).read_text(encoding="utf-8")
        self.assertNotIn('subprocess.Popen([ollama_exe, "serve"]', source)
        self.assertNotIn("Ollama (started by GraphSieve)", source)


class HandoffProcessTests(unittest.TestCase):
    def test_current_process_is_detected_as_alive(self):
        self.assertTrue(update_handoff.process_alive(os.getpid()))

    def test_zero_pid_is_detected_as_exited(self):
        self.assertFalse(update_handoff.process_alive(0))

    def test_legacy_bootstrap_waits_for_old_manager_and_starts_new_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service_dir = root / ".runtime" / "service"
            service_dir.mkdir(parents=True)
            fake_process = mock.Mock(pid=1234)
            with mock.patch.object(update_handoff, "wait_for_exit", return_value=True) as wait_exit, \
                 mock.patch.object(update_handoff, "start_manager", return_value=fake_process) as start_manager, \
                 mock.patch.object(update_handoff, "wait_for_ready", return_value=True):
                result = update_handoff.legacy_bootstrap(root, service_dir, 4321, StringIO())
            self.assertEqual(result, 0)
            wait_exit.assert_any_call(4321, timeout=120.0)
            start_manager.assert_called_once()

    def test_legacy_bootstrap_refuses_to_start_while_old_manager_is_alive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service_dir = root / ".runtime" / "service"
            service_dir.mkdir(parents=True)
            with mock.patch.object(update_handoff, "wait_for_exit", return_value=False), \
                 mock.patch.object(update_handoff, "start_manager") as start_manager:
                with self.assertRaises(RuntimeError):
                    update_handoff.legacy_bootstrap(root, service_dir, 4321, StringIO())
            start_manager.assert_not_called()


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



class WindowlessSupervisorTests(unittest.TestCase):
    def test_prefers_pythonw_for_background_supervisor(self):
        with tempfile.TemporaryDirectory() as tmp:
            python = Path(tmp) / "python.exe"
            pythonw = Path(tmp) / "pythonw.exe"
            python.touch()
            pythonw.touch()
            self.assertEqual(update_handoff._windowless_interpreter(python, windows=True), pythonw)

    def test_keeps_pythonw_when_already_running_without_console(self):
        pythonw = Path("C:/GraphSieve/backend/.venv/Scripts/pythonw.exe")
        self.assertEqual(update_handoff._windowless_interpreter(pythonw, windows=True), pythonw)

    def test_falls_back_to_python_if_pythonw_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            python = Path(tmp) / "python.exe"
            python.touch()
            self.assertEqual(update_handoff._windowless_interpreter(python, windows=True), python)

    def test_non_windows_keeps_original_interpreter(self):
        python = Path("/opt/graphsieve/bin/python")
        self.assertEqual(update_handoff._windowless_interpreter(python, windows=False), python)


class UpdateResultMarkerTests(unittest.TestCase):
    def test_update_result_marker_is_written_atomically_and_readable(self):
        with tempfile.TemporaryDirectory() as tmp:
            service_dir = Path(tmp)
            update_handoff.write_update_result(
                service_dir,
                {"status": "completed", "version": "0.14.20", "completed_at": "2026-12-31T12:00:00Z"},
                StringIO(),
            )
            result = json.loads((service_dir / "update-result.json").read_text(encoding="utf-8"))
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["version"], "0.14.20")
            self.assertFalse((service_dir / "update-result.json.tmp").exists())


class SupervisorWindowlessTests(unittest.TestCase):
    def test_service_prefers_pythonw_for_background_handoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            python = Path(tmp) / "python.exe"
            pythonw = Path(tmp) / "pythonw.exe"
            python.touch()
            pythonw.touch()
            self.assertEqual(service._windowless_interpreter(python, windows=True), pythonw)

    def test_service_keeps_pythonw_and_falls_back_when_missing(self):
        pythonw = Path("C:/GraphSieve/backend/.venv/Scripts/pythonw.exe")
        self.assertEqual(service._windowless_interpreter(pythonw, windows=True), pythonw)
        with tempfile.TemporaryDirectory() as tmp:
            python = Path(tmp) / "python.exe"
            python.touch()
            self.assertEqual(service._windowless_interpreter(python, windows=True), python)

    def test_watchdog_prefers_pythonw_for_recovery(self):
        import watchdog
        with tempfile.TemporaryDirectory() as tmp:
            python = Path(tmp) / "python.exe"
            pythonw = Path(tmp) / "pythonw.exe"
            python.touch()
            pythonw.touch()
            self.assertEqual(watchdog._windowless_interpreter(python, windows=True), pythonw)


class SingleInstanceLockTests(unittest.TestCase):
    def test_windows_lock_is_shared_by_all_project_folders_for_current_user(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"LOCALAPPDATA": tmp}):
            self.assertEqual(
                service.manager_instance_lock_path(windows=True),
                Path(tmp) / "GraphSieve" / "manager.lock",
            )

    def test_only_one_supervisor_can_hold_project_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / ".runtime" / "service" / "manager.lock"
            first = service.acquire_single_instance_lock(lock_path)
            self.assertIsNotNone(first)
            try:
                second = service.acquire_single_instance_lock(lock_path)
                self.assertIsNone(second)
            finally:
                first.close()
            third = service.acquire_single_instance_lock(lock_path)
            self.assertIsNotNone(third)
            third.close()

    def test_updater_handoff_does_not_acquire_supervisor_lock(self):
        source = Path(update_handoff.__file__).read_text(encoding="utf-8")
        self.assertNotIn("acquire_single_instance_lock", source)
        self.assertIn("def start_manager", source)


class RuntimeInterpreterSelectionTests(unittest.TestCase):
    def test_supervisor_uses_pythonw_and_uvicorn_uses_console_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            python = Path(tmp) / "python.exe"
            pythonw = Path(tmp) / "pythonw.exe"
            python.touch()
            pythonw.touch()
            self.assertEqual(service._windowless_interpreter(python, windows=True), pythonw)
            self.assertEqual(service._console_interpreter(pythonw, windows=True), python)

    def test_console_interpreter_falls_back_when_console_python_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            pythonw = Path(tmp) / "pythonw.exe"
            pythonw.touch()
            self.assertEqual(service._console_interpreter(pythonw, windows=True), pythonw)



class FrozenDependencyRollbackTests(unittest.TestCase):
    def _snapshot(self, root: Path):
        backend = root / "backend"
        python = backend / ".venv" / (Path("Scripts") / "python.exe" if os.name == "nt" else Path("bin") / "python")
        python.parent.mkdir(parents=True)
        python.touch()
        (backend / "requirements.txt").write_text("fastapi==0.1\\n", encoding="utf-8")
        backup = root / ".runtime" / "updates" / "rollback-test"
        backup.mkdir(parents=True)
        freeze_file = backup / "python-freeze.txt"
        freeze_file.write_text("numpy==1.26.4\\ncontourpy==1.4.0\\n", encoding="utf-8")
        snapshot = {
            "backup_dir": str(backup),
            "created": [],
            "backed_up": [],
            "dist_backed_up": False,
            "python_dependencies_touched": True,
            "python_freeze_file": str(freeze_file),
            "frontend_dependencies_touched": False,
        }
        return backend, backup, freeze_file, snapshot

    def test_service_rollback_restores_freeze_without_dependency_resolution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            root.mkdir()
            backend, _backup, freeze_file, snapshot = self._snapshot(root)
            frontend = root / "frontend"
            frontend.mkdir()
            with mock.patch.object(service, "ROOT", root), mock.patch.object(service, "FRONTEND", frontend), mock.patch.object(service, "_run_hidden") as run_hidden:
                service.restore_project_update(snapshot, StringIO())
            args = run_hidden.call_args.args[0]
            self.assertEqual(args[1:5], ["-m", "pip", "install", "--no-deps"])
            self.assertEqual(args[-2:], ["-r", str(freeze_file)])

    def test_handoff_rollback_restores_freeze_without_dependency_resolution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            root.mkdir()
            _backend, _backup, freeze_file, snapshot = self._snapshot(root)
            with mock.patch.object(update_handoff, "run_hidden") as run_hidden:
                update_handoff.restore_snapshot(snapshot, root, StringIO())
            args = run_hidden.call_args.args[0]
            self.assertEqual(args[1:5], ["-m", "pip", "install", "--no-deps"])
            self.assertEqual(args[-2:], ["-r", str(freeze_file)])


class UpdateStartupBudgetTests(unittest.TestCase):
    def test_service_startup_uses_backend_pid_and_tcp_port_not_slow_auth_endpoint(self):
        backend = mock.Mock(returncode=None)
        backend.poll.return_value = None
        frontend = mock.Mock(returncode=None)
        frontend.poll.return_value = None
        children = {"backend": backend, "frontend": frontend}
        with mock.patch.object(service, "tcp_port_open", return_value=True) as tcp_probe, \
             mock.patch.object(service, "health_ok", return_value=True) as http_probe:
            ready, detail = service.wait_for_stack_ready(8000, 7261, children, timeout=0.1)
        self.assertTrue(ready, detail)
        tcp_probe.assert_called_once_with(8000)
        http_probe.assert_called_once_with("http://127.0.0.1:7261/")

    def test_handoff_accepts_verified_running_backend_when_http_probe_is_delayed(self):
        with tempfile.TemporaryDirectory() as tmp:
            service_dir = Path(tmp)
            state_file = service_dir / "state.json"
            state_file.write_text(json.dumps({
                "running": True, "manager_pid": 5678, "backend_pid": 4321,
                "api_port": 8000, "client_port": 7261,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }), encoding="utf-8")
            (service_dir / "manager.pid").write_text("5678", encoding="ascii")
            with mock.patch.object(update_handoff, "process_alive", return_value=True), \
                 mock.patch.object(update_handoff, "_is_graphsieve_process", return_value=True), \
                 mock.patch.object(update_handoff, "_loopback_http_ok", side_effect=[False, True]), \
                 mock.patch.object(update_handoff, "_loopback_tcp_ok", return_value=True):
                snapshot = update_handoff.manager_health_snapshot(state_file)
            self.assertTrue(snapshot["ready"])
            self.assertTrue(snapshot["api_ok"])
            self.assertFalse(snapshot["api_http_ok"])
            self.assertTrue(snapshot["backend_alive"])

    def test_api_startup_has_time_to_finish_heavy_local_initialization(self):
        timeout = inspect.signature(service.wait_for_stack_ready).parameters["timeout"].default
        self.assertEqual(timeout, 180.0)

    def test_handoff_waits_longer_than_supervisor_startup_budget(self):
        timeout = inspect.signature(update_handoff.wait_for_ready).parameters["timeout"].default
        self.assertEqual(timeout, 210.0)

    def test_api_health_probe_tolerates_brief_local_scheduling_delays(self):
        timeout = inspect.signature(update_handoff._loopback_http_ok).parameters["timeout"].default
        self.assertEqual(timeout, 3.0)


class UpdateTimingAndRepairTests(unittest.TestCase):
    def test_elapsed_time_is_bounded_and_rounded(self):
        self.assertEqual(update_handoff.update_duration_seconds(100.0, 105.6789), 5.679)
        self.assertIsNone(update_handoff.update_duration_seconds(110.0, 105.0))
        self.assertIsNone(update_handoff.update_duration_seconds("invalid", 115.0))
        self.assertIsNone(update_handoff.update_duration_seconds(0.0, 8 * 24 * 60 * 60))


    def test_legacy_handoff_does_not_use_pre_kill_log_timestamps(self):
        with tempfile.TemporaryDirectory() as tmp:
            service_dir = Path(tmp)
            start = 1_800_000_000.0
            (service_dir / "update-result.json").write_text(
                json.dumps({"started_at": start}), encoding="utf-8"
            )
            timestamp = datetime.fromtimestamp(start + 2, timezone.utc).isoformat()
            (service_dir / "service.log").write_text(
                f"[{timestamp}] stopping frontend pid=123\\n"
                f"[{timestamp}] stopping backend pid=456\\n",
                encoding="utf-8",
            )
            # Old logs are written before kill completion and cannot be a valid start time.
            self.assertIsNone(
                update_handoff.resolve_update_start_time({}, service_dir, StringIO())
            )


    def test_legacy_handoff_omits_duration_when_shutdown_pair_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            service_dir = Path(tmp)
            (service_dir / "update-result.json").write_text(
                json.dumps({"started_at": 1_800_000_000.0}), encoding="utf-8"
            )
            (service_dir / "service.log").write_text(
                "[2026-12-31T12:00:00+00:00] unrelated service event\\n",
                encoding="utf-8",
            )
            self.assertIsNone(
                update_handoff.resolve_update_start_time({}, service_dir, StringIO())
            )

    def test_manual_repair_restores_snapshot_and_clears_stale_update_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "GraphSieve"
            service_dir = root / ".runtime" / "service"
            backup = root / ".runtime" / "updates" / "rollback-test"
            service_dir.mkdir(parents=True)
            backup.mkdir(parents=True)
            (root / "version.json").write_text(json.dumps({"version": "0.14.25"}), encoding="utf-8")
            handoff = {
                "version": "0.14.26",
                "attempt_id": "repair-attempt",
                "old_manager_pid": 0,
                "snapshot": {
                    "backup_dir": str(backup),
                    "created": [],
                    "backed_up": [],
                    "dist_backed_up": False,
                    "python_dependencies_touched": False,
                    "frontend_dependencies_touched": False,
                },
            }
            (service_dir / "update-handoff.json").write_text(json.dumps(handoff), encoding="utf-8")
            (service_dir / "update.request").write_text("requested\n", encoding="ascii")
            (service_dir / "update.json").write_text("{}", encoding="utf-8")

            with mock.patch.object(update_handoff, "restore_snapshot") as restore:
                result = update_handoff.repair_rollback_snapshot(root, service_dir, StringIO())

            self.assertEqual(result, 0)
            restore.assert_called_once()
            self.assertFalse((service_dir / "update.request").exists())
            self.assertFalse((service_dir / "update.json").exists())
            self.assertFalse((service_dir / "update-handoff.json").exists())
            archived = list(service_dir.glob("update-handoff.recovered-*.json"))
            self.assertEqual(len(archived), 1)
            marker = json.loads((service_dir / "update-result.json").read_text(encoding="utf-8"))
            self.assertEqual(marker["status"], "rolled_back")
            self.assertEqual(marker["installed_version"], "0.14.25")
            self.assertEqual(marker["version"], "0.14.26")
            self.assertTrue(backup.is_dir())


    def test_manual_repair_recovers_legacy_partial_snapshot_without_handoff_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "GraphSieve"
            service_dir = root / ".runtime" / "service"
            updates_dir = root / ".runtime" / "updates"
            backup = updates_dir / "rollback-legacy"
            backup_files = backup / "files"
            extracted = updates_dir / "extracted" / "GraphSieve-main"
            service_dir.mkdir(parents=True)
            backup_files.mkdir(parents=True)
            (backup / "frontend-dist").mkdir(parents=True)
            (extracted / "frontend").mkdir(parents=True)
            (root / "frontend" / "node_modules").mkdir(parents=True)
            (root / "frontend").mkdir(exist_ok=True)
            (backup / "python-freeze.txt").write_text("fastapi==0.1\\n", encoding="utf-8")
            (backup / "frontend-dist" / "index.html").write_text("old build", encoding="utf-8")
            (backup_files / "README.md").write_text("old readme", encoding="utf-8")
            (backup_files / "version.json").write_text(json.dumps({"version": "0.14.25"}), encoding="utf-8")
            (extracted / "README.md").write_text("new readme", encoding="utf-8")
            (extracted / "version.json").write_text(json.dumps({"version": "0.14.26"}), encoding="utf-8")
            (extracted / "new_module.py").write_text("# new file", encoding="utf-8")
            (root / "version.json").write_text(json.dumps({"version": "0.14.26"}), encoding="utf-8")
            (root / "frontend" / "package.json").write_text("{}", encoding="utf-8")
            (service_dir / "update-result.json").write_text(json.dumps({
                "status": "failed", "version": "0.14.26", "attempt_id": "legacy-attempt",
            }), encoding="utf-8")
            critical = (
                f"[{datetime.now(timezone.utc).isoformat()}] CRITICAL: update rollback failed; "
                f"backup retained at {backup}: RuntimeError('pip rollback failed')"
            )
            (service_dir / "service.log").write_text(critical + "\\n", encoding="utf-8")

            captured = {}
            def restore(snapshot, project_root, _log):
                captured.update(snapshot)
                (project_root / "version.json").write_text(
                    json.dumps({"version": "0.14.25"}), encoding="utf-8"
                )

            with mock.patch.object(update_handoff, "restore_snapshot", side_effect=restore):
                result = update_handoff.repair_rollback_snapshot(root, service_dir, StringIO())

            self.assertEqual(result, 0)
            self.assertIn("README.md", captured["backed_up"])
            self.assertIn("version.json", captured["backed_up"])
            self.assertIn("new_module.py", captured["created"])
            self.assertTrue(captured["dist_backed_up"])
            self.assertTrue(captured["python_dependencies_touched"])
            self.assertTrue(captured["frontend_dependencies_touched"])
            marker = json.loads((service_dir / "update-result.json").read_text(encoding="utf-8"))
            self.assertEqual(marker["status"], "rolled_back")
            self.assertEqual(marker["installed_version"], "0.14.25")
            self.assertEqual(len(list(service_dir.glob("rollback-repair.recovered-*.json"))), 1)
            last_good = updates_dir / "last-known-good"
            self.assertTrue(last_good.is_dir())
            self.assertFalse(backup.exists())
            recovery = json.loads((last_good / "recovery.json").read_text(encoding="utf-8"))
            self.assertEqual(recovery["status"], "rolled_back")
            self.assertEqual(recovery["installed_version"], "0.14.25")
            self.assertEqual(recovery["attempt_id"], "legacy-attempt")


    def test_manual_repair_refuses_to_touch_files_while_backend_is_orphaned(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "GraphSieve"
            service_dir = root / ".runtime" / "service"
            backup = root / ".runtime" / "updates" / "rollback-test"
            service_dir.mkdir(parents=True)
            backup.mkdir(parents=True)
            (service_dir / "state.json").write_text(json.dumps({
                "running": False, "backend_pid": os.getpid(), "frontend_pid": 0,
            }), encoding="utf-8")
            (service_dir / "update-handoff.json").write_text(json.dumps({
                "version": "0.14.26",
                "old_manager_pid": 0,
                "snapshot": {"backup_dir": str(backup)},
            }), encoding="utf-8")

            with mock.patch.object(update_handoff, "restore_snapshot") as restore:
                with self.assertRaises(RuntimeError):
                    update_handoff.repair_rollback_snapshot(root, service_dir, StringIO())
            restore.assert_not_called()
            self.assertTrue((service_dir / "update-handoff.json").exists())


    def test_manual_repair_refuses_to_touch_files_while_manager_is_alive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "GraphSieve"
            service_dir = root / ".runtime" / "service"
            backup = root / ".runtime" / "updates" / "rollback-test"
            service_dir.mkdir(parents=True)
            backup.mkdir(parents=True)
            (service_dir / "manager.pid").write_text(str(os.getpid()), encoding="ascii")
            (service_dir / "update-handoff.json").write_text(json.dumps({
                "version": "0.14.26",
                "old_manager_pid": 0,
                "snapshot": {"backup_dir": str(backup)},
            }), encoding="utf-8")

            with mock.patch.object(update_handoff, "restore_snapshot") as restore:
                with self.assertRaises(RuntimeError):
                    update_handoff.repair_rollback_snapshot(root, service_dir, StringIO())
            restore.assert_not_called()
            self.assertTrue((service_dir / "update-handoff.json").exists())






class StopAllLegacyWatchdogsTests(unittest.TestCase):
    def test_update_handoff_enumerates_every_watchdog_not_just_pid_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "GraphSieve"
            service_dir = root / ".runtime" / "service"
            service_dir.mkdir(parents=True)
            enumerated = []

            def project_pids(script_name, project_root):
                enumerated.append(script_name)
                return {101, 202} if script_name == "watchdog.py" else set()

            with (
                mock.patch.object(update_handoff, "PROJECT_ROOT", root),
                mock.patch.object(update_handoff, "_project_process_pids", side_effect=project_pids),
                mock.patch.object(update_handoff, "process_alive", return_value=False) as alive,
            ):
                update_handoff.stop_update_supervision(service_dir, None, StringIO())

            self.assertIn("watchdog.py", enumerated)
            checked = {call.args[0] for call in alive.call_args_list}
            self.assertTrue({101, 202}.issubset(checked))
            self.assertTrue((service_dir / "watchdog.stop").exists())
            self.assertTrue((service_dir / "state.json").exists())


class WatchdogAwareHandoffReadinessTests(unittest.TestCase):
    def test_manager_health_snapshot_accepts_fresh_verified_stack_when_running_flag_is_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            service_dir = Path(tmp)
            state_file = service_dir / "state.json"
            state_file.write_text(json.dumps({
                "running": False,
                "stopping": False,
                "updating": False,
                "manager_pid": 5678,
                "api_port": 8000,
                "client_port": 7261,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }), encoding="utf-8")
            (service_dir / "manager.pid").write_text("5678", encoding="ascii")

            with mock.patch.object(update_handoff, "process_alive", return_value=True), \
                 mock.patch.object(update_handoff, "_is_graphsieve_process", return_value=True), \
                 mock.patch.object(update_handoff, "_loopback_http_ok", return_value=True):
                snapshot = update_handoff.manager_health_snapshot(state_file)

            self.assertTrue(snapshot["ready"])
            self.assertFalse(snapshot["state_running"])
            self.assertFalse(snapshot["state_stopping"])
            self.assertFalse(snapshot["state_updating"])

    def test_manager_health_snapshot_rejects_explicit_stop_or_update_transition(self):
        for flag in ("stopping", "updating"):
            with self.subTest(flag=flag), tempfile.TemporaryDirectory() as tmp:
                service_dir = Path(tmp)
                state_file = service_dir / "state.json"
                state = {
                    "running": True,
                    "stopping": False,
                    "updating": False,
                    "manager_pid": 5678,
                    "api_port": 8000,
                    "client_port": 7261,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
                state[flag] = True
                state_file.write_text(json.dumps(state), encoding="utf-8")
                (service_dir / "manager.pid").write_text("5678", encoding="ascii")
                with mock.patch.object(update_handoff, "process_alive", return_value=True), \
                     mock.patch.object(update_handoff, "_is_graphsieve_process", return_value=True), \
                     mock.patch.object(update_handoff, "_loopback_http_ok", return_value=True):
                    snapshot = update_handoff.manager_health_snapshot(state_file)
                self.assertFalse(snapshot["ready"])
                self.assertTrue(snapshot["state_"+flag])

    def test_manager_start_cleans_old_supervision_before_spawning(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service_dir = root / ".runtime" / "service"
            service_dir.mkdir(parents=True)
            events = []
            fake_process = mock.Mock(pid=7654)
            with mock.patch.object(update_handoff, "stop_update_supervision", side_effect=lambda *_: events.append("cleanup")), \
                 mock.patch.object(update_handoff, "start_manager", side_effect=lambda *_: (events.append("start"), fake_process)[1]):
                result = update_handoff.start_manager_after_supervision_cleanup(root, service_dir, StringIO())
            self.assertIs(result, fake_process)
            self.assertEqual(events, ["cleanup", "start"])


    def test_manager_health_snapshot_accepts_current_pid_restarted_by_watchdog(self):
        with tempfile.TemporaryDirectory() as tmp:
            service_dir = Path(tmp)
            state_file = service_dir / "state.json"
            state_file.write_text(json.dumps({
                "running": True,
                "manager_pid": 5678,
                "api_port": 8000,
                "client_port": 7261,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }), encoding="utf-8")
            (service_dir / "manager.pid").write_text("5678", encoding="ascii")

            with mock.patch.object(update_handoff, "process_alive", return_value=True), \
                 mock.patch.object(update_handoff, "_is_graphsieve_process", return_value=True), \
                 mock.patch.object(update_handoff, "_loopback_http_ok", return_value=True) as probe:
                snapshot = update_handoff.manager_health_snapshot(state_file)

            self.assertTrue(snapshot["ready"])
            self.assertEqual(snapshot["manager_pid"], 5678)
            self.assertTrue(snapshot["api_ok"])
            self.assertTrue(snapshot["frontend_ok"])
            self.assertEqual(probe.call_count, 2)

    def test_manager_health_snapshot_rejects_stale_or_mismatched_manager_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            service_dir = Path(tmp)
            state_file = service_dir / "state.json"
            state_file.write_text(json.dumps({
                "running": True,
                "manager_pid": 5678,
                "api_port": 8000,
                "client_port": 7261,
                "updated_at": "2020-01-01T00:00:00+00:00",
            }), encoding="utf-8")
            (service_dir / "manager.pid").write_text("1234", encoding="ascii")
            with mock.patch.object(update_handoff, "process_alive", return_value=True), \
                 mock.patch.object(update_handoff, "_loopback_http_ok", return_value=True):
                snapshot = update_handoff.manager_health_snapshot(state_file)
            self.assertFalse(snapshot["ready"])
            self.assertFalse(snapshot["state_fresh"])
            self.assertFalse(snapshot["manager_alive"])

    def test_wait_for_ready_accepts_watchdog_successor_even_when_original_popen_exited(self):
        original_process = mock.Mock()
        original_process.pid = 1234
        original_process.poll.return_value = 1
        snapshot = {
            "ready": True,
            "manager_pid": 5678,
            "state_fresh": True,
            "api_ok": True,
            "frontend_ok": True,
            "detail": "manager_pid=5678 api=OK frontend=OK",
        }
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(update_handoff, "manager_health_snapshot", return_value=snapshot), \
             mock.patch.object(update_handoff.time, "sleep", return_value=None):
            ready = update_handoff.wait_for_ready(
                original_process,
                Path(tmp) / "state.json",
                timeout=1.0,
                stable_seconds=0.0,
            )
        self.assertTrue(ready)

    def test_wait_for_ready_does_not_accept_manager_without_http_health(self):
        original_process = mock.Mock()
        original_process.pid = 1234
        original_process.poll.return_value = None
        snapshot = {
            "ready": False,
            "manager_pid": 5678,
            "state_fresh": True,
            "api_ok": True,
            "frontend_ok": False,
            "detail": "manager_pid=5678 api=OK frontend=DOWN",
        }
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(update_handoff, "manager_health_snapshot", return_value=snapshot), \
             mock.patch.object(update_handoff.time, "sleep", return_value=None):
            ready = update_handoff.wait_for_ready(
                original_process,
                Path(tmp) / "state.json",
                timeout=0.02,
                stable_seconds=0.0,
            )
        self.assertFalse(ready)

    def test_rollback_stops_watchdog_and_normalizes_stale_state_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            service_dir = Path(tmp)
            (service_dir / "state.json").write_text(
                json.dumps({"running": True, "manager_pid": 1001, "backend_pid": 1002}),
                encoding="utf-8",
            )
            (service_dir / "manager.pid").write_text("1001", encoding="ascii")
            (service_dir / "watchdog.pid").write_text("1003", encoding="ascii")
            log = StringIO()
            with mock.patch.object(update_handoff, "process_alive", return_value=False), \
                 mock.patch.object(update_handoff, "_kill_process_tree") as kill:
                update_handoff.stop_update_supervision(service_dir, None, log)

            self.assertTrue((service_dir / "watchdog.stop").exists())
            self.assertFalse((service_dir / "watchdog.pid").exists())
            state = json.loads((service_dir / "state.json").read_text(encoding="utf-8"))
            self.assertFalse(state["running"])
            self.assertFalse(state["updating"])


if __name__ == "__main__":
    unittest.main()
