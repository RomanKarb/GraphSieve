"""Safe process handoff after a GraphSieve self-update.

This small coordinator is launched by the old supervisor. It waits for that
process to exit, starts the freshly updated service.py, and only commits the
rollback snapshot after the new supervisor reports a healthy stack.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path


def stamp() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def log_line(log, message: str) -> None:
    log.write(f"[{stamp()}] [UPDATE-HANDOFF] {message}\n")
    log.flush()


def process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x00100000 | 0x1000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
        if not handle:
            # Access denied means the PID exists; never launch a second supervisor on that assumption.
            return ctypes.get_last_error() == 5
        try:
            wait_result = kernel32.WaitForSingleObject(handle, 0)
            if wait_result == 0x00000102:  # WAIT_TIMEOUT: process is still running
                return True
            if wait_result == 0x00000000:  # WAIT_OBJECT_0: process has exited
                return False
            raise OSError(ctypes.get_last_error(), "WaitForSingleObject failed")
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def wait_for_exit(pid: int, timeout: float = 90.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not process_alive(pid):
            return True
        time.sleep(0.25)
    return not process_alive(pid)


def _windowless_interpreter(python: Path, *, windows: bool | None = None) -> Path:
    use_windows_rules = os.name == "nt" if windows is None else windows
    if not use_windows_rules or python.name.lower() == "pythonw.exe":
        return python
    candidate = python.with_name("pythonw.exe")
    return candidate if candidate.is_file() else python


def start_manager(root: Path, service_dir: Path, log):
    python = _windowless_interpreter(Path(sys.executable))
    env = os.environ.copy()
    env["ROSH_PROJECT_ROOT"] = str(root)
    env["ROSH_SERVICE_DIR"] = str(service_dir)
    env.setdefault("PYTHONUTF8", "1")
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    return subprocess.Popen(
        [str(python), str(root / "service.py"), "serve"],
        cwd=str(root), env=env, stdin=subprocess.DEVNULL,
        stdout=log, stderr=subprocess.STDOUT, creationflags=flags, close_fds=True,
    )


def wait_for_ready(proc: subprocess.Popen, state_file: Path, timeout: float = 120.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
            if state.get("running") and int(state.get("manager_pid", 0)) == proc.pid:
                return True
        except Exception:
            pass
        time.sleep(1.0)
    return False


def kill_tree(proc: subprocess.Popen, log) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, creationflags=flags, timeout=15, check=False,
            )
        else:
            proc.terminate()
            proc.wait(timeout=10)
    except Exception as exc:
        log_line(log, f"could not stop failed updated manager: {exc!r}")


def run_hidden(args: list[str], root: Path, log, timeout: int = 1800) -> None:
    options = {
        "cwd": str(root), "stdin": subprocess.DEVNULL, "stdout": log,
        "stderr": subprocess.STDOUT, "timeout": timeout, "check": True,
    }
    if os.name == "nt":
        options["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.run(args, **options)


def restore_snapshot(snapshot: dict, root: Path, log) -> None:
    backup_dir = Path(snapshot["backup_dir"]).resolve()
    root = root.resolve()
    for relative in snapshot.get("created", []):
        target = (root / relative).resolve()
        if root not in target.parents:
            raise RuntimeError(f"Unsafe rollback path: {relative}")
        target.unlink(missing_ok=True)
    for relative in snapshot.get("backed_up", []):
        target = (root / relative).resolve()
        if root not in target.parents:
            raise RuntimeError(f"Unsafe rollback path: {relative}")
        source = (backup_dir / "files" / relative).resolve()
        if backup_dir not in source.parents:
            raise RuntimeError(f"Unsafe backup path: {relative}")
        if not source.is_file():
            raise FileNotFoundError(f"rollback copy is missing: {source}")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    dist_backup = backup_dir / "frontend-dist"
    dist_target = root / "frontend" / "dist"
    if snapshot.get("dist_backed_up"):
        if not dist_backup.is_dir():
            raise FileNotFoundError(f"frontend rollback build is missing: {dist_backup}")
        if dist_target.exists():
            shutil.rmtree(dist_target)
        shutil.copytree(dist_backup, dist_target)
    python = root / "backend" / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    requirements = root / "backend" / "requirements.txt"
    if snapshot.get("python_dependencies_touched"):
        if not python.is_file() or not requirements.is_file():
            raise FileNotFoundError("backend Python runtime or requirements.txt is missing during rollback")
        freeze_file = Path(snapshot.get("python_freeze_file") or (backup_dir / "python-freeze.txt"))
        if not freeze_file.is_file():
            raise FileNotFoundError("pre-update Python package snapshot is missing during rollback")
        run_hidden([str(python), "-m", "pip", "install", "--no-deps", "-r", str(freeze_file)], root / "backend", log, timeout=3600)
    if snapshot.get("frontend_dependencies_touched"):
        npm = os.environ.get("ROSH_NPM_EXE") or shutil.which("npm.cmd") or shutil.which("npm")
        if not npm or not (root / "frontend" / "package.json").is_file():
            raise FileNotFoundError("npm or frontend/package.json is missing during rollback")
        run_hidden([npm, "install", "--include=dev", "--no-audit", "--no-fund"], root / "frontend", log)
    log_line(log, "previous application files and dependency manifests restored")


def write_update_result(service_dir: Path, payload: dict, log) -> None:
    result_path = service_dir / "update-result.json"
    try:
        temporary = result_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(result_path)
        log_line(log, f"update result persisted: status={payload.get('status')} version={payload.get('version')}")
    except Exception as exc:
        log_line(log, f"could not persist update result marker: {exc!r}")


def show_notification(root: Path, service_dir: Path, version: str, log) -> None:
    if os.name != "nt":
        return
    script = root / "scripts" / "update-notification.ps1"
    powershell = shutil.which("powershell.exe") or shutil.which("powershell")
    if not script.is_file() or not powershell:
        log_line(log, "Windows notification skipped: PowerShell or notification script is missing")
        return
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            [powershell, "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass",
             "-File", str(script), "-Version", version, "-ProjectRoot", str(root),
             "-LogPath", str(service_dir / "notification.log"), "-NoBootstrap"],
            cwd=str(root), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            creationflags=flags, timeout=30, check=False,
        )
        log_line(log, f"Windows notification script exit code={result.returncode}")
    except Exception as exc:
        log_line(log, f"Windows notification could not be displayed: {exc!r}")



def legacy_bootstrap(root: Path, service_dir: Path, old_pid: int, log) -> int:
    """One-time bridge for releases whose supervisor cannot hand off to a new updater."""
    if old_pid <= 0:
        raise RuntimeError("Invalid legacy supervisor PID.")
    log_line(log, f"legacy bootstrap waiting for old supervisor pid={old_pid}")
    if not wait_for_exit(old_pid, timeout=120.0):
        raise RuntimeError("Legacy supervisor did not exit within 120 seconds; refusing to start a duplicate.")
    watchdog_pid_file = service_dir / "watchdog.pid"
    if watchdog_pid_file.is_file():
        try:
            watchdog_pid = int(watchdog_pid_file.read_text(encoding="ascii").strip())
        except Exception:
            watchdog_pid = 0
        if watchdog_pid > 0 and not wait_for_exit(watchdog_pid, timeout=30.0):
            raise RuntimeError("Legacy watchdog did not exit; refusing to start a second supervisor.")
        watchdog_pid_file.unlink(missing_ok=True)
    state_file = service_dir / "state.json"
    for attempt in range(1, 3):
        proc = None
        try:
            log_line(log, f"legacy bootstrap starting updated supervisor (attempt {attempt}/2)")
            proc = start_manager(root, service_dir, log)
            if wait_for_ready(proc, state_file, timeout=120.0):
                log_line(log, f"legacy bootstrap completed; updated supervisor is healthy pid={proc.pid}")
                return 0
            log_line(log, f"legacy bootstrap readiness failed for pid={proc.pid}, rc={proc.poll()}")
        except Exception as exc:
            log_line(log, f"legacy bootstrap attempt {attempt} failed: {exc!r}")
        if proc is not None:
            kill_tree(proc, log)
        if attempt < 2:
            time.sleep(2.0)
    raise RuntimeError("Updated supervisor did not become healthy after the legacy bootstrap retries.")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project-root", required=True)
    parser.add_argument("--service-dir", required=True)
    parser.add_argument("--handoff-file")
    parser.add_argument("--legacy-bootstrap", action="store_true")
    parser.add_argument("--old-manager-pid", type=int)
    args = parser.parse_args()
    root = Path(args.project_root).resolve()
    service_dir = Path(args.service_dir).resolve()
    handoff_file = Path(args.handoff_file).resolve() if args.handoff_file else None
    log_path = service_dir / "service.log"
    service_dir.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8", buffering=1) as log:
        update_context = bool(not args.legacy_bootstrap and handoff_file is not None)
        version = "unknown"
        attempt_id = ""
        try:
            if args.legacy_bootstrap:
                if args.old_manager_pid is None:
                    raise RuntimeError("--old-manager-pid is required for legacy bootstrap.")
                return legacy_bootstrap(root, service_dir, args.old_manager_pid, log)
            if handoff_file is None:
                raise RuntimeError("--handoff-file is required for normal update handoff.")
            payload = json.loads(handoff_file.read_text(encoding="utf-8"))
            snapshot = payload["snapshot"]
            version = str(payload.get("version") or "unknown")
            attempt_id = str(payload.get("attempt_id") or "")
            old_pid = int(payload["old_manager_pid"])
            expected_handoff = (service_dir / "update-handoff.json").resolve()
            if handoff_file != expected_handoff:
                raise RuntimeError("Unexpected update handoff state-file location.")
            if old_pid <= 0:
                raise RuntimeError("Invalid old supervisor PID in handoff state.")
            backup_dir = Path(snapshot["backup_dir"]).resolve()
            updates_root = (root / ".runtime" / "updates").resolve()
            if updates_root not in backup_dir.parents:
                raise RuntimeError("Rollback snapshot path is outside the GraphSieve update directory.")
            log_line(log, f"waiting for old supervisor pid={old_pid} to exit")
            if not wait_for_exit(old_pid):
                raise RuntimeError("Old supervisor did not exit within 90 seconds; refusing to start a duplicate.")
            state_file = service_dir / "state.json"
            log_line(log, f"starting updated supervisor for version {version}")
            proc = None
            try:
                proc = start_manager(root, service_dir, log)
                updated_ready = wait_for_ready(proc, state_file)
            except Exception as start_error:
                updated_ready = False
                log_line(log, f"updated supervisor launch/readiness raised an error: {start_error!r}")
            if updated_ready and proc is not None:
                shutil.rmtree(snapshot["backup_dir"], ignore_errors=True)
                handoff_file.unlink(missing_ok=True)
                log_line(log, f"updated supervisor is healthy pid={proc.pid}; rollback snapshot committed")
                write_update_result(service_dir, {
                    "status": "completed",
                    "version": version,
                    "attempt_id": attempt_id,
                    "message": "Система GraphSieve успешно обновлена.",
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                }, log)
                show_notification(root, service_dir, version, log)
                return 0

            if proc is not None:
                log_line(log, f"updated supervisor failed readiness check (pid={proc.pid}, rc={proc.poll()}); stopping and rolling back")
                kill_tree(proc, log)
            restore_snapshot(snapshot, root, log)
            log_line(log, "starting restored previous supervisor")
            restored = start_manager(root, service_dir, log)
            if wait_for_ready(restored, state_file):
                shutil.rmtree(snapshot["backup_dir"], ignore_errors=True)
                handoff_file.unlink(missing_ok=True)
                log_line(log, f"previous supervisor restored and healthy pid={restored.pid}; rollback snapshot committed")
                write_update_result(service_dir, {
                    "status": "rolled_back",
                    "version": version,
                    "attempt_id": attempt_id,
                    "message": "Новую версию не удалось запустить. Восстановлена предыдущая версия GraphSieve.",
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                }, log)
                return 2
            kill_tree(restored, log)
            write_update_result(service_dir, {
                "status": "failed",
                "version": version,
                "attempt_id": attempt_id,
                "message": "Предыдущую версию не удалось запустить после отката. Резервная копия сохранена для ручного восстановления.",
                "completed_at": datetime.now(timezone.utc).isoformat(),
            }, log)
            log_line(log, "CRITICAL: previous supervisor did not become healthy; rollback snapshot retained for manual recovery")
            return 3
        except Exception as exc:
            log_line(log, f"CRITICAL handoff error: {exc!r}")
            if update_context:
                write_update_result(service_dir, {
                    "status": "failed",
                    "version": version,
                    "attempt_id": attempt_id,
                    "message": str(exc)[:1000],
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                }, log)
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
