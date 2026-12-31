"""Independent watchdog for the GraphSieve supervisor process.

A per-user OS lock guarantees there is only one recovery loop. The watchdog
re-reads manager.pid and verifies the command line before restarting anything.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SERVICE_DIR = Path(os.environ.get("ROSH_SERVICE_DIR", ROOT / ".runtime" / "service")).resolve()
CONFIG = SERVICE_DIR / "recovery.json"
STOP = SERVICE_DIR / "stop.request"
RESTART = SERVICE_DIR / "restart.request"
UPDATE = SERVICE_DIR / "update.request"
WATCHDOG_STOP = SERVICE_DIR / "watchdog.stop"
PID_FILE = SERVICE_DIR / "manager.pid"
WATCHDOG_PID_FILE = SERVICE_DIR / "watchdog.pid"
LOG = SERVICE_DIR / "watchdog.log"


def stamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_log(message: str) -> None:
    SERVICE_DIR.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8", buffering=1) as stream:
        stream.write(f"[{stamp()}] [SYSTEM_EVENT] [WATCHDOG] {message}\n")


def enabled() -> bool:
    try:
        data = json.loads(CONFIG.read_text(encoding="utf-8"))
        return bool(data.get("auto_restart_after_crash", False))
    except Exception:
        return False


def intentional_exit() -> bool:
    return STOP.exists() or RESTART.exists() or UPDATE.exists() or WATCHDOG_STOP.exists()


def watchdog_lock_path(*, windows: bool | None = None) -> Path:
    use_windows_rules = os.name == "nt" if windows is None else windows
    if use_windows_rules:
        local_app_data = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return local_app_data / "GraphSieve" / "watchdog.lock"
    return SERVICE_DIR / "watchdog.lock"


def acquire_watchdog_instance_lock(path: Path):
    """Hold a non-blocking OS lock for the entire watchdog lifetime."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    try:
        if os.fstat(handle.fileno()).st_size == 0:
            handle.write(b" ")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        handle.seek(0)
        handle.write(f"{os.getpid()}\n".encode("ascii"))
        handle.flush()
        return handle
    except OSError:
        handle.close()
        return None


def _windowless_interpreter(python: Path, *, windows: bool | None = None) -> Path:
    use_windows_rules = os.name == "nt" if windows is None else windows
    if not use_windows_rules or python.name.lower() == "pythonw.exe":
        return python
    candidate = python.with_name("pythonw.exe")
    return candidate if candidate.is_file() else python


def is_manager_command(command: list[str] | tuple[str, ...], root: Path) -> bool:
    """Return true only for this checkout's service.py serve command."""
    if not command:
        return False
    expected = os.path.normcase(os.path.abspath(str((root / "service.py").resolve())))
    candidates = {
        os.path.normcase(os.path.abspath(str(item).strip('"')))
        for item in command
        if isinstance(item, str) and item.strip()
    }
    return expected in candidates and any(str(item).casefold() == "serve" for item in command)


def project_manager_state(pid: int, root: Path | None = None) -> bool | None:
    """True for our live supervisor, False for a dead PID, None if identity is unknown."""
    if pid <= 0:
        return False
    try:
        import psutil
    except ImportError:
        return None
    try:
        process = psutil.Process(pid)
        if not process.is_running() or process.status() == psutil.STATUS_ZOMBIE:
            return False
        return is_manager_command(process.cmdline(), root or ROOT)
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return None
    except Exception:
        return None


def find_project_manager(root: Path | None = None) -> int | None:
    """Find an already-running supervisor before attempting to spawn another."""
    try:
        import psutil
        for process in psutil.process_iter(["pid", "cmdline"]):
            try:
                if is_manager_command(process.info.get("cmdline") or [], root or ROOT):
                    return int(process.info["pid"])
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
    except Exception:
        return None
    return None


def read_manager_pid() -> int:
    try:
        return int(PID_FILE.read_text(encoding="ascii").strip())
    except (OSError, ValueError, TypeError):
        return 0


def start_manager() -> subprocess.Popen:
    python = _windowless_interpreter(Path(sys.executable))
    env = os.environ.copy()
    env["ROSH_PROJECT_ROOT"] = str(ROOT)
    env["ROSH_SERVICE_DIR"] = str(SERVICE_DIR)
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    with LOG.open("a", encoding="utf-8", buffering=1) as log_stream:
        return subprocess.Popen(
            [str(python), str(ROOT / "service.py"), "serve"],
            cwd=str(ROOT), env=env, stdin=subprocess.DEVNULL,
            stdout=log_stream, stderr=subprocess.STDOUT,
            creationflags=flags,
        )


def clear_watchdog_pid() -> None:
    try:
        if int(WATCHDOG_PID_FILE.read_text(encoding="ascii").strip()) == os.getpid():
            WATCHDOG_PID_FILE.unlink(missing_ok=True)
    except Exception:
        pass


def wait_for_project_manager(child: subprocess.Popen, timeout: float = 12.0) -> int | None:
    """Wait for service.py to acquire its own manager lock and publish its PID."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        marker_pid = read_manager_pid()
        if marker_pid > 0 and project_manager_state(marker_pid) is True:
            return marker_pid
        if project_manager_state(child.pid) is True:
            # service.py writes manager.pid immediately after acquiring its lock.
            return child.pid
        if child.poll() is not None:
            break
        time.sleep(0.25)
    return find_project_manager()


def main() -> int:
    global _WATCHDOG_INSTANCE_LOCK
    SERVICE_DIR.mkdir(parents=True, exist_ok=True)
    if not enabled():
        write_log("recovery disabled; watchdog exits")
        return 0

    _WATCHDOG_INSTANCE_LOCK = acquire_watchdog_instance_lock(watchdog_lock_path())
    if _WATCHDOG_INSTANCE_LOCK is None:
        write_log("another watchdog already owns the per-user recovery lock; duplicate instance exits")
        return 0

    WATCHDOG_PID_FILE.write_text(str(os.getpid()), encoding="ascii")
    write_log(f"watchdog started; pid={os.getpid()}; singleton lock acquired")
    try:
        manager_pid = read_manager_pid() or find_project_manager() or 0
        last_restarts: list[float] = []
        last_unknown_log = 0.0
        while True:
            time.sleep(2.0)
            if not enabled() or intentional_exit():
                write_log("watchdog stopped by configuration or intentional shutdown")
                return 0

            # Never trust a stale in-memory PID: the supervisor may have restarted
            # itself or a handoff process may have replaced manager.pid.
            marker_pid = read_manager_pid()
            if marker_pid > 0 and marker_pid != manager_pid:
                manager_pid = marker_pid

            state = project_manager_state(manager_pid)
            if state is True:
                continue
            if state is None:
                now = time.time()
                if now - last_unknown_log >= 60:
                    write_log(f"manager PID {manager_pid} exists but its identity cannot be verified; refusing duplicate restart")
                    last_unknown_log = now
                continue

            # A manager can be alive even if manager.pid is missing or stale.
            discovered_pid = find_project_manager()
            if discovered_pid:
                manager_pid = discovered_pid
                continue

            now = time.time()
            last_restarts = [value for value in last_restarts if now - value < 3600]
            if len(last_restarts) >= 5:
                try:
                    config = json.loads(CONFIG.read_text(encoding="utf-8"))
                    config["auto_restart_after_crash"] = False
                    temporary = CONFIG.with_name(CONFIG.name + f".{os.getpid()}.tmp")
                    temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
                    os.replace(temporary, CONFIG)
                except Exception:
                    pass
                write_log("restart limit reached (5 per hour); automatic recovery disabled to prevent a crash loop")
                return 2

            if intentional_exit():
                write_log("manager exited intentionally; no restart")
                return 0

            try:
                child = start_manager()
                actual_pid = wait_for_project_manager(child, timeout=12.0)
                if actual_pid is None:
                    if child.poll() is None:
                        write_log(f"manager launch pid={child.pid} did not publish a verifiable manager PID; refusing to overwrite manager.pid")
                    else:
                        write_log(f"manager launch pid={child.pid} exited with code={child.returncode}; will retry within restart budget")
                    time.sleep(3.0)
                    continue
                manager_pid = actual_pid
                # service.py owns manager.pid after it obtains the cross-process lock.
                last_restarts.append(now)
                write_log(f"manager crash recovered; verified service.py serve pid={manager_pid} (attempt {len(last_restarts)}/5)")
            except Exception as exc:
                write_log(f"failed to restart manager: {exc!r}")
                time.sleep(5.0)
    finally:
        clear_watchdog_pid()
        try:
            _WATCHDOG_INSTANCE_LOCK.close()
        except Exception:
            pass


_WATCHDOG_INSTANCE_LOCK = None


if __name__ == "__main__":
    raise SystemExit(main())
