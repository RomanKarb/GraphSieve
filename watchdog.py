"""Independent watchdog for the GraphSieve supervisor process.

It is launched as a detached sibling of service.py and can relaunch the manager
if the manager itself crashes. Normal stop/update requests are never restarted.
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


def _windowless_interpreter(python: Path, *, windows: bool | None = None) -> Path:
    use_windows_rules = os.name == "nt" if windows is None else windows
    if not use_windows_rules or python.name.lower() == "pythonw.exe":
        return python
    candidate = python.with_name("pythonw.exe")
    return candidate if candidate.is_file() else python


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

def main() -> int:
    SERVICE_DIR.mkdir(parents=True, exist_ok=True)
    if not enabled():
        write_log("recovery disabled; watchdog exits")
        return 0
    WATCHDOG_PID_FILE.write_text(str(os.getpid()), encoding="ascii")
    write_log(f"watchdog started; pid={os.getpid()}")
    try:
        try:
            manager_pid = int(PID_FILE.read_text(encoding="ascii").strip())
        except Exception:
            manager_pid = 0
        last_restarts: list[float] = []
        while True:
            time.sleep(2.0)
            if not enabled() or intentional_exit():
                write_log("watchdog stopped by configuration or intentional shutdown")
                clear_watchdog_pid()
                return 0
            alive = False
            if manager_pid > 0:
                try:
                    if os.name == "nt":
                        import ctypes
                        from ctypes import wintypes
                        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
                        kernel32.OpenProcess.restype = wintypes.HANDLE
                        kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
                        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
                        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
                        kernel32.CloseHandle.restype = wintypes.BOOL
                        handle = kernel32.OpenProcess(0x1000, False, manager_pid)
                        if handle:
                            try:
                                code = wintypes.DWORD()
                                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                                    raise ctypes.WinError(ctypes.get_last_error())
                                alive = code.value == 259  # STILL_ACTIVE
                            finally:
                                kernel32.CloseHandle(handle)
                        else:
                            alive = ctypes.get_last_error() == 5  # ACCESS_DENIED: assume PID still exists
                    else:
                        os.kill(manager_pid, 0)
                        alive = True
                except Exception:
                    alive = False
            if alive:
                continue
            now = time.time()
            last_restarts = [value for value in last_restarts if now - value < 3600]
            if len(last_restarts) >= 5:
                try:
                    config = json.loads(CONFIG.read_text(encoding="utf-8"))
                    config["auto_restart_after_crash"] = False
                    CONFIG.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
                except Exception:
                    pass
                write_log("restart limit reached (5 per hour); automatic recovery disabled to prevent a crash loop")
                clear_watchdog_pid()
                return 2
            if intentional_exit():
                write_log("manager exited intentionally; no restart")
                clear_watchdog_pid()
                return 0
            try:
                child = start_manager()
                manager_pid = child.pid
                PID_FILE.write_text(str(manager_pid), encoding="ascii")
                last_restarts.append(now)
                write_log(f"manager crashed; restarted service.py serve pid={manager_pid} (attempt {len(last_restarts)}/5)")
            except Exception as exc:
                write_log(f"failed to restart manager: {exc!r}")
                time.sleep(5.0)
    finally:
        clear_watchdog_pid()


if __name__ == "__main__":
    raise SystemExit(main())
