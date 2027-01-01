"""Safe process handoff after a GraphSieve self-update.

This small coordinator is launched by the old supervisor. It waits for that
process to exit, starts the freshly updated service.py, and only commits the
rollback snapshot after the new supervisor reports a healthy stack.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import socket
from datetime import datetime, timezone
import subprocess
import sys
import time
import threading
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from update_recovery import (
    load_last_good_snapshot,
    project_version,
    promote_last_good_snapshot,
    read_json as read_recovery_json,
    tail_log as update_log_tail,
    write_json_atomic,
)
from update_progress import write_update_progress


def stamp() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def log_line(log, message: str) -> None:
    log.write(f"[{stamp()}] [UPDATE-HANDOFF] {message}\n")
    log.flush()


def report_update_progress(
    service_dir: Path,
    attempt_id: str,
    *,
    status: str = "installing",
    phase: str,
    phase_label: str,
    message: str,
    progress_percent: int | None = None,
    detail: str = "",
    **extra,
) -> None:
    if not attempt_id:
        return
    try:
        write_update_progress(service_dir, {
            "attempt_id": attempt_id,
            "status": status,
            "phase": phase,
            "phase_label": phase_label,
            "message": message,
            "progress_percent": progress_percent,
            "detail": detail,
            **extra,
        })
    except Exception as exc:
        # A progress display must never invalidate a successful installation.
        logger = getattr(extra, "logger", None)
        if logger:
            log_line(logger, f"optional update-progress write failed: {exc!r}")


def run_with_progress_heartbeat(
    service_dir: Path,
    attempt_id: str,
    operation,
    *,
    status: str,
    phase: str,
    phase_label: str,
    progress_percent: int | None,
):
    """Keep the separate WebSocket bridge alive while rollback/install is blocking."""
    started = time.monotonic()
    stop = threading.Event()

    def heartbeat():
        while not stop.wait(2.0):
            elapsed = int(time.monotonic() - started)
            report_update_progress(
                service_dir,
                attempt_id,
                status=status,
                phase=phase,
                phase_label=phase_label,
                message=phase_label,
                progress_percent=None,
                detail=f"Операция продолжается {elapsed} с. Точный процент этой операции определить нельзя.",
                elapsed_seconds=elapsed,
                progress_determinate=False,
            )

    report_update_progress(
        service_dir,
        attempt_id,
        status=status,
        phase=phase,
        phase_label=phase_label,
        message=phase_label,
        progress_percent=progress_percent,
    )
    thread = threading.Thread(target=heartbeat, name=f"update-handoff-{phase}", daemon=True)
    thread.start()
    try:
        return operation()
    finally:
        stop.set()
        thread.join(timeout=3.0)


def _is_graphsieve_process(pid: int, script_name: str, root: Path) -> bool:
    """Never taskkill a recycled PID from a stale service marker."""
    if pid <= 0:
        return False
    try:
        import psutil
        process = psutil.Process(pid)
        command = " ".join(process.cmdline()).casefold()
        normalized_root = str(root.resolve()).casefold()
        normalized_script = str((root / script_name).resolve()).casefold()
        return normalized_root in command and normalized_script in command
    except Exception:
        return False


def _project_process_pids(script_name: str, root: Path) -> set[int]:
    """Enumerate every process from this checkout; PID files can represent only one instance."""
    try:
        import psutil
    except ImportError:
        return set()
    found: set[int] = set()
    try:
        for process in psutil.process_iter(["pid"]):
            try:
                pid = int(process.info.get("pid") or 0)
                if pid > 0 and _is_graphsieve_process(pid, script_name, root):
                    found.add(pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied, TypeError, ValueError):
                continue
    except Exception:
        return found
    return found


def _kill_process_tree(pid: int, log, timeout: int = 15) -> None:
    if pid <= 0 or not process_alive(pid):
        return
    log_line(log, f"stopping stale update manager/watchdog pid={pid}")
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                check=False,
                timeout=timeout,
            )
        else:
            os.kill(pid, 15)
    except Exception as exc:
        log_line(log, f"could not stop pid={pid}: {exc!r}")


def stop_update_supervision(service_dir: Path, original_process, log) -> None:
    """Stop watchdog first, then every manager PID before replacing application files."""
    service_dir = service_dir.resolve()
    stop_file = service_dir / "watchdog.stop"
    stop_file.write_text("update rollback owns supervisor", encoding="utf-8")
    watchdog_pid_file = service_dir / "watchdog.pid"
    try:
        watchdog_pid = int(watchdog_pid_file.read_text(encoding="ascii").strip())
    except (OSError, ValueError, TypeError):
        watchdog_pid = 0

    # Old releases wrote only the most recently started watchdog PID. Several
    # orphaned watchdogs can therefore coexist; enumerate all of them and let the
    # shared stop marker drain every instance before taskkill is considered.
    watchdog_pids = _project_process_pids("watchdog.py", PROJECT_ROOT)
    if watchdog_pid > 0 and watchdog_pid != os.getpid() and _is_graphsieve_process(
        watchdog_pid, "watchdog.py", PROJECT_ROOT
    ):
        watchdog_pids.add(watchdog_pid)
    watchdog_pids.discard(os.getpid())
    for pid in sorted(watchdog_pids):
        log_line(log, f"requesting graceful stop for watchdog pid={pid}")
    deadline = time.monotonic() + 8.0
    while watchdog_pids and time.monotonic() < deadline:
        watchdog_pids = {pid for pid in watchdog_pids if process_alive(pid)}
        if watchdog_pids:
            time.sleep(0.25)
    for pid in sorted(watchdog_pids):
        _kill_process_tree(pid, log, timeout=8)
        wait_for_exit(pid, timeout=4.0)
    watchdog_pid_file.unlink(missing_ok=True)

    pids: set[int] = set()
    pids.update(_project_process_pids("service.py", PROJECT_ROOT))
    for path in (service_dir / "manager.pid", service_dir / "state.json"):
        try:
            if path.name == "manager.pid":
                pids.add(int(path.read_text(encoding="ascii").strip()))
            else:
                state = json.loads(path.read_text(encoding="utf-8"))
                pids.add(int(state.get("manager_pid") or 0))
        except (OSError, ValueError, TypeError):
            pass
    if original_process is not None and original_process.poll() is None:
        pids.add(int(original_process.pid))

    for pid in sorted(pids):
        if pid <= 0 or pid == os.getpid() or not process_alive(pid):
            continue
        direct_child = original_process is not None and pid == int(original_process.pid)
        if not direct_child and not _is_graphsieve_process(pid, "service.py", PROJECT_ROOT):
            log_line(log, f"ignoring stale/non-GraphSieve manager PID marker: {pid}")
            continue
        _kill_process_tree(pid, log)
        wait_for_exit(pid, timeout=12.0)

    try:
        state_path = service_dir / "state.json"
        state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
        if not isinstance(state, dict):
            state = {}
        state.update({
            "running": False,
            "updating": False,
            "stopping": True,
            "updated_at": stamp(),
            "handoff_recovery": True,
        })
        write_json_atomic(state_path, state)
    except Exception as exc:
        log_line(log, f"could not normalize stopped manager state after handoff: {exc!r}")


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



def update_duration_seconds(started_at: float | str | None, finished_at: float | None = None) -> float | None:
    """Return a bounded elapsed time across the supervisor/handoff process boundary."""
    try:
        started = float(started_at)
        finished = time.time() if finished_at is None else float(finished_at)
        elapsed = finished - started
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(elapsed) or elapsed <= 0 or elapsed > 7 * 24 * 60 * 60:
        return None
    return round(elapsed, 3)



def resolve_update_start_time(payload: dict, service_dir: Path, log) -> float | None:
    """Use only the post-shutdown timestamp explicitly written by a compatible supervisor."""
    try:
        explicit_start = float(payload.get("update_started_at"))
        if math.isfinite(explicit_start) and explicit_start > 0:
            return explicit_start
    except (TypeError, ValueError, OverflowError):
        pass

    # Older supervisors do not persist a timestamp after the previous backend and
    # frontend have stopped. Their log messages are written BEFORE taskkill/terminate,
    # and their process exits only after a staged new stack has already been tested.
    # Neither timestamp represents the requested interval, so do not invent a sample.
    log_line(
        log,
        "legacy supervisor did not persist a verified post-shutdown timestamp; "
        "successful update timing is omitted for this one legacy transition",
    )
    return None


def record_update_analytics(root: Path, version: str, attempt_id: str, duration_seconds: float | None, log) -> None:
    """Best-effort local telemetry; an analytics failure cannot invalidate a healthy update."""
    if duration_seconds is None or not attempt_id:
        log_line(log, "update duration not recorded: timer or attempt id is unavailable")
        return
    try:
        backend_path = str((root / "backend").resolve())
        if backend_path not in sys.path:
            sys.path.insert(0, backend_path)
        os.environ["ROSH_PROJECT_ROOT"] = str(root.resolve())
        os.environ.setdefault("ROSH_SERVICE_DIR", str((root / ".runtime" / "service").resolve()))
        from app.services.analytics import record_update_installation
        saved = record_update_installation(version, attempt_id, duration_seconds)
        log_line(
            log,
            f"successful update analytics {'saved' if saved else 'skipped (analytics disabled or unavailable)'}: "
            f"version={version} duration_seconds={duration_seconds}",
        )
    except Exception as exc:
        log_line(log, f"optional update analytics write failed and was ignored: {exc!r}")



def _discover_failed_rollback_backup(root: Path, service_dir: Path, log) -> Path:
    """Find only the backup explicitly named by the supervisor's rollback-failed log."""
    updates_root = (root / ".runtime" / "updates").resolve()
    log_files = sorted(
        service_dir.glob("service.log*"),
        key=lambda item: item.stat().st_mtime if item.exists() else 0,
        reverse=True,
    )
    for log_path in log_files:
        try:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            match = re.search(r"backup retained at (.+?): [A-Za-z_][A-Za-z0-9_.]*\(", line)
            if not match:
                continue
            candidate = Path(match.group(1).strip().strip('"')).resolve()
            if (updates_root in candidate.parents and candidate.name.startswith("rollback-")
                    and candidate.is_dir()):
                log_line(log, f"found rollback directory explicitly recorded in {log_path.name}: {candidate}")
                return candidate
    raise RuntimeError(
        "Нет update-handoff.json и в service.log не найден однозначный путь 'backup retained at'. "
        "Снимки не тронуты. Сохрани .runtime целиком и проверь service.log вручную."
    )


def _reconstruct_rollback_snapshot(root: Path, backup_dir: Path, log) -> dict:
    """Load new snapshot metadata or reconstruct it from an older interrupted update."""
    metadata_file = backup_dir / "snapshot.json"
    if metadata_file.is_file():
        snapshot = json.loads(metadata_file.read_text(encoding="utf-8"))
        recorded_backup = Path(snapshot.get("backup_dir") or "").resolve()
        if recorded_backup != backup_dir.resolve():
            raise RuntimeError("snapshot.json points to a different backup directory.")
        snapshot["backup_dir"] = str(backup_dir.resolve())
        return snapshot

    # Older releases kept only the copied files, dependency freeze and extracted
    # archive. Rebuild the lists with the same exclusions as apply_project_update.
    backup_files = backup_dir / "files"
    backed_up = [
        item.relative_to(backup_files).as_posix()
        for item in backup_files.rglob("*")
        if item.is_file()
    ] if backup_files.is_dir() else []
    extracted_dir = root / ".runtime" / "updates" / "extracted"
    roots = [item for item in extracted_dir.iterdir() if item.is_dir()] if extracted_dir.is_dir() else []
    if len(roots) != 1:
        raise RuntimeError(
            "Старый rollback-снимок не содержит snapshot.json, а распакованный архив обновления недоступен. "
            "Нельзя безопасно определить список новых файлов; резервная копия оставлена без изменений."
        )

    protected = {".runtime", ".git", "__pycache__", "node_modules", ".venv", "data", "dist"}
    backed_up_set = set(backed_up)
    created = []
    source_root = roots[0]
    for current, dirs, names in os.walk(source_root):
        current_path = Path(current)
        relative = current_path.relative_to(source_root)
        dirs[:] = [name for name in dirs if name not in protected and not name.startswith(".pytest_cache")]
        for filename in names:
            if filename in {".env", ".env.local"}:
                continue
            relative_file = (relative / filename).as_posix()
            if relative_file not in backed_up_set:
                created.append(relative_file)

    freeze_file = backup_dir / "python-freeze.txt"
    frontend = root / "frontend"
    snapshot = {
        "backup_dir": str(backup_dir.resolve()),
        "backed_up": backed_up,
        "created": created,
        "dist_backed_up": (backup_dir / "frontend-dist").is_dir(),
        "python_dependencies_touched": freeze_file.is_file(),
        "python_freeze_file": str(freeze_file) if freeze_file.is_file() else "",
        # apply_project_update always runs npm install before committing the snapshot.
        "frontend_dependencies_touched": (frontend / "package.json").is_file(),
    }
    log_line(
        log,
        f"reconstructed old rollback metadata: {len(backed_up)} replaced files, "
        f"{len(created)} new files, python_freeze={freeze_file.is_file()}",
    )
    return snapshot


def repair_rollback_snapshot(root: Path, service_dir: Path, log) -> int:
    """Manually restore a preserved pre-update snapshot after an interrupted rollback."""
    root = root.resolve()
    service_dir = service_dir.resolve()
    handoff_candidates = [
        service_dir / "update-handoff.json",
        service_dir / "rollback-handoff.json",
        service_dir / "update-transaction.json",
    ]
    handoff_file = next((candidate for candidate in handoff_candidates if candidate.is_file()), handoff_candidates[0])

    # Never overwrite files while the supervisor or its watchdog is still running.

    # A previous supervisor may have exited while leaving one child orphaned.
    # Refuse to restore over files that an old backend or Node process may still use.
    try:
        runtime_state = json.loads((service_dir / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        runtime_state = {}
    for field, process_name in (("backend_pid", "backend"), ("frontend_pid", "frontend")):
        try:
            child_pid = int(runtime_state.get(field) or 0)
        except (TypeError, ValueError):
            child_pid = 0
        if child_pid > 0 and process_alive(child_pid):
            raise RuntimeError(
                f"Старый процесс {process_name} (PID {child_pid}) ещё работает. "
                "Полностью закрой GraphSieve и повтори команду."
            )

    for pid_name in ("manager.pid", "watchdog.pid"):
        pid_file = service_dir / pid_name
        if pid_file.is_file():
            try:
                pid = int(pid_file.read_text(encoding="ascii").strip())
            except (OSError, ValueError):
                pid = 0
            if pid > 0 and process_alive(pid):
                raise RuntimeError(
                    f"Процесс из {pid_name} (PID {pid}) ещё работает. Полностью закрой GraphSieve и повтори команду."
                )

    if handoff_file.is_file():
        payload = json.loads(handoff_file.read_text(encoding="utf-8"))
        old_manager_pid = int(payload.get("old_manager_pid") or 0)
        if old_manager_pid > 0 and process_alive(old_manager_pid):
            raise RuntimeError(
                f"Старый диспетчер GraphSieve (PID {old_manager_pid}) ещё работает. Сначала полностью останови GraphSieve."
            )
        snapshot = payload.get("snapshot")
        if not isinstance(snapshot, dict) or not snapshot.get("backup_dir"):
            raise RuntimeError(f"В {handoff_file.name} отсутствуют данные резервного снимка.")
        backup_dir = Path(snapshot["backup_dir"]).resolve()
        recovery = payload.get("recovery") if isinstance(payload.get("recovery"), dict) else {}
        is_server_rollback = payload.get("operation") == "restore_last_good"
        attempted_version = str(
            recovery.get("attempted_version") or payload.get("version") or "unknown"
        ) if is_server_rollback else str(payload.get("version") or "unknown")
        attempt_id = str(payload.get("attempt_id") or "")
    else:
        payload = {}
        recovery = {}
        is_server_rollback = False
        backup_dir = _discover_failed_rollback_backup(root, service_dir, log)
        snapshot = _reconstruct_rollback_snapshot(root, backup_dir, log)
        try:
            marker = json.loads((service_dir / "update-result.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            marker = {}
        attempted_version = str(marker.get("version") or "unknown")
        attempt_id = str(marker.get("attempt_id") or "")

    updates_root = (root / ".runtime" / "updates").resolve()
    if updates_root not in backup_dir.parents:
        raise RuntimeError("Rollback-снимок находится вне .runtime/updates; файлы не изменены.")

    # A crash can happen after the durable backup and version state have been
    # committed but before the temporary source directory or handoff marker is
    # removed. Match the attempt ID as well as the installed version so an older
    # last-known-good cannot accidentally hide a genuinely interrupted update.
    committed_same_attempt = False
    if not is_server_rollback and attempt_id:
        try:
            candidate_snapshot, candidate_recovery = load_last_good_snapshot(root)
            committed_same_attempt = (
                str(candidate_recovery.get("attempt_id") or "") == attempt_id
                and str(candidate_recovery.get("installed_version") or "") == project_version(root)
                and candidate_recovery.get("status") in {"completed", "rolled_back"}
            )
        except Exception:
            committed_same_attempt = False

    if not backup_dir.is_dir() or committed_same_attempt:
        try:
            stable_snapshot, stable_recovery = load_last_good_snapshot(root)
        except Exception as exc:
            raise RuntimeError(f"Временный rollback-снимок отсутствует, а last-known-good недоступен: {exc}") from exc
        current_version = project_version(root)
        attempt_matches = not attempt_id or str(stable_recovery.get("attempt_id") or "") == attempt_id
        if (not is_server_rollback and attempt_matches
                and str(stable_recovery.get("installed_version") or "") == current_version
                and stable_recovery.get("status") in {"completed", "rolled_back"}):
            committed_status = "completed" if stable_recovery.get("status") == "completed" else "rolled_back"
            committed_attempt = str(stable_recovery.get("attempt_id") or attempt_id)
            committed_attempted = str(stable_recovery.get("attempted_version") or attempted_version)
            committed_server = str(stable_recovery.get("server_version") or "")
            completed_at = datetime.now(timezone.utc).isoformat()
            write_update_result(service_dir, {
                "status": committed_status,
                "version": committed_attempted if committed_status == "rolled_back" else current_version,
                "installed_version": current_version,
                "previous_version": str(stable_recovery.get("previous_version") or current_version),
                "attempted_version": committed_attempted,
                "server_version": committed_server,
                "attempt_id": committed_attempt,
                "rollback_completed": committed_status == "rolled_back",
                "message": (
                    f"Последняя установка {current_version} уже прошла проверку запуска. "
                    "Завершена очистка оставшегося маркера транзакции."
                    if committed_status == "completed"
                    else f"Предыдущая рабочая версия {current_version} уже восстановлена. Завершена очистка оставшегося маркера отката."
                ),
                "completed_at": completed_at,
            }, log)
            stable_backup_dir = Path(str(stable_snapshot.get("backup_dir") or "")).resolve()
            if (not is_server_rollback and backup_dir.is_dir()
                    and backup_dir != stable_backup_dir and _inside(backup_dir, updates_root)):
                shutil.rmtree(backup_dir, ignore_errors=True)
            if handoff_file.is_file():
                archived_handoff = service_dir / f"{handoff_file.stem}.committed-{time.time_ns()}.json"
                handoff_file.replace(archived_handoff)
            for name in ("update-transaction.json", "update.request", "update.json", "rollback.request"):
                (service_dir / name).unlink(missing_ok=True)
            log_line(log, f"stale handoff marker archived without rollback; installed={current_version}; status={committed_status}")
            return 0

        snapshot = stable_snapshot
        recovery = stable_recovery
        backup_dir = Path(str(snapshot.get("backup_dir") or "")).resolve()
        is_server_rollback = False
        attempted_version = str(payload.get("version") or attempted_version or "unknown")
        log_line(log, f"attempt snapshot missing; falling back to last-known-good backup for version {recovery.get('previous_version')}")
        if not backup_dir.is_dir() or not _inside(backup_dir, updates_root):
            raise RuntimeError("Постоянная резервная копия отсутствует или находится вне .runtime/updates; файлы не изменены.")

    log_line(log, f"manual repair: restoring preserved rollback snapshot for attempted version {attempted_version}")
    restore_snapshot(snapshot, root, log)

    installed_version = "unknown"
    try:
        installed = json.loads((root / "version.json").read_text(encoding="utf-8"))
        installed_version = str(installed.get("version") or "unknown")
    except Exception as exc:
        raise RuntimeError(f"Файлы восстановлены, но version.json не удалось прочитать: {exc}") from exc

    # If boot recovery finished an interrupted installation, turn its
    # temporary pre-update snapshot into the durable last-known-good backup
    # before clearing the transaction marker. A server-rollback snapshot is
    # already the durable backup and must not be rotated into itself.
    snapshot_has_changes = bool(
        snapshot.get("backed_up") or snapshot.get("created") or snapshot.get("dist_backed_up")
        or snapshot.get("python_dependencies_touched") or snapshot.get("frontend_dependencies_touched")
    )
    if not is_server_rollback and backup_dir.name.startswith("rollback-") and snapshot_has_changes:
        committed = promote_last_good_snapshot(
            snapshot, root, service_dir,
            previous_version=str(snapshot.get("previous_version") or installed_version),
            installed_version=installed_version,
            attempted_version=attempted_version,
            server_version=str(snapshot.get("server_version") or payload.get("server_version") or attempted_version),
            attempt_id=attempt_id,
            status="rolled_back",
            log=log,
        )
        snapshot = committed["snapshot"]
        backup_dir = Path(committed["backup_dir"]).resolve()

    completed_at = datetime.now(timezone.utc).isoformat()
    snapshot_previous_version = str(snapshot.get("previous_version") or installed_version)
    snapshot_server_version = str(
        payload.get("server_version") or recovery.get("server_version") or snapshot.get("server_version") or ""
    )
    write_update_result(service_dir, {
        "status": "rolled_back",
        "version": attempted_version,
        "installed_version": installed_version,
        "previous_version": snapshot_previous_version,
        "attempted_version": attempted_version,
        "server_version": snapshot_server_version,
        "attempt_id": attempt_id,
        "rollback_completed": True,
        "message": f"После прерванной операции восстановлена рабочая версия {installed_version}. База данных, каталоги и оригиналы медиа не изменялись.",
        "completed_at": completed_at,
    }, log)
    update_state_path = service_dir / "update-state.json"
    update_state = None
    try:
        update_state = json.loads(update_state_path.read_text(encoding="utf-8"))
        if not isinstance(update_state, dict):
            update_state = {}
    except (OSError, ValueError):
        update_state = {}
    update_state.update({
        "installed_version": installed_version,
        "previous_version": snapshot_previous_version,
        "attempted_version": attempted_version,
        "server_version": snapshot_server_version,
        "last_checked_server_version": snapshot_server_version,
        "last_update_status": "rolled_back",
        "rollback_pending": False,
        "rollback_offer": None,
        "last_attempt_id": attempt_id,
        "last_repair_at": completed_at,
    })
    write_json_atomic(update_state_path, update_state)
    state_path = service_dir / "state.json"
    temporary_state = state_path.with_name(state_path.name + f".{time.time_ns()}.tmp")
    temporary_state.write_text(json.dumps({
        "running": False,
        "recovered_previous_version": True,
        "update_repair_completed_at": completed_at,
        "updated_at": completed_at,
        "message": f"Восстановлена версия {installed_version}. Запусти GraphSieve заново.",
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary_state.replace(state_path)

    # Remove transaction markers only after files, state and diagnostics are durable.
    if handoff_file.is_file():
        archived_handoff = service_dir / f"{handoff_file.stem}.recovered-{time.time_ns()}.json"
        handoff_file.replace(archived_handoff)
    else:
        repair_record = service_dir / f"rollback-repair.recovered-{time.time_ns()}.json"
        repair_record.write_text(json.dumps({
            "backup_dir": str(backup_dir),
            "attempted_version": attempted_version,
            "installed_version": installed_version,
            "attempt_id": attempt_id,
            "completed_at": completed_at,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
    for name in (
        "update.request", "update.json", "update.json.tmp", "update-transaction.json",
        "rollback.request", "manager.pid", "watchdog.pid",
    ):
        (service_dir / name).unlink(missing_ok=True)

    log_line(log, f"manual repair completed: installed_version={installed_version}; rollback backup retained at {backup_dir}")
    return 0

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


def start_manager_after_supervision_cleanup(root: Path, service_dir: Path, log):
    """Stop every leftover project watchdog/supervisor before claiming the manager lock."""
    stop_update_supervision(service_dir, None, log)
    return start_manager(root, service_dir, log)


def _parse_utc_timestamp(value: str | None) -> float | None:
    try:
        if not value:
            return None
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def _loopback_tcp_ok(port: int, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except (OSError, TypeError, ValueError):
        return False


def _loopback_http_ok(url: str, timeout: float = 3.0) -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        request = urllib.request.Request(url, headers={"Cache-Control": "no-store", "User-Agent": "GraphSieve-Updater-Health"})
        with opener.open(request, timeout=timeout) as response:
            return int(response.status) == 200
    except Exception:
        return False


def manager_health_snapshot(state_file: Path) -> dict:
    """Find the currently active supervisor, including a watchdog-restarted PID."""
    snapshot = {
        "ready": False,
        "manager_pid": 0,
        "original_pid": None,
        "state_fresh": False,
        "api_ok": False,
        "frontend_ok": False,
        "detail": "",
    }
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("state.json is not an object")
    except Exception as exc:
        snapshot["detail"] = f"state.json is unavailable: {exc!r}"
        return snapshot

    try:
        manager_pid = int(state.get("manager_pid") or 0)
    except (TypeError, ValueError, OverflowError):
        manager_pid = 0
    pid_file = state_file.parent / "manager.pid"
    try:
        pid_file_value = int(pid_file.read_text(encoding="ascii").strip())
    except (OSError, ValueError, TypeError):
        pid_file_value = 0

    updated_epoch = _parse_utc_timestamp(state.get("updated_at"))
    state_age = max(0.0, time.time() - updated_epoch) if updated_epoch else float("inf")
    state_fresh = state_age <= 12.0
    project_root = state_file.resolve().parent.parent.parent
    manager_identity = _is_graphsieve_process(manager_pid, "service.py", project_root)
    manager_alive = (
        manager_pid > 0
        and manager_pid == pid_file_value
        and process_alive(manager_pid)
        and manager_identity
    )

    try:
        api_port = int(state.get("api_port") or 8000)
        client_port = int(state.get("client_port") or 7261)
    except (TypeError, ValueError, OverflowError):
        api_port, client_port = 8000, 7261

    state_running = bool(state.get("running"))
    api_http_ok = _loopback_http_ok(f"http://127.0.0.1:{api_port}/healthz", timeout=3.0)
    try:
        backend_pid = int(state.get("backend_pid") or 0)
    except (TypeError, ValueError, OverflowError):
        backend_pid = 0
    backend_alive = backend_pid > 0 and process_alive(backend_pid)
    api_socket_ok = _loopback_tcp_ok(api_port)
    # Once the supervisor publishes running=true, it has already passed its own
    # startup gate. Under heavy local AI load an HTTP probe can time out even
    # while Uvicorn is alive and listening, so accept the verified backend PID
    # plus its bound loopback port as a safe fallback.
    api_ok = api_http_ok or (state_running and backend_alive and api_socket_ok)
    frontend_ok = _loopback_http_ok(f"http://127.0.0.1:{client_port}/")
    state_stopping = bool(state.get("stopping"))
    state_updating = bool(state.get("updating"))
    # During Windows handoff the state file can briefly carry running=false while
    # the successor has already claimed manager.pid and both HTTP services are up.
    # Trust the verified process identity + fresh heartbeat + real HTTP health,
    # while still rejecting an explicit stop/update transition.
    ready = (
        manager_alive
        and state_fresh
        and api_ok
        and frontend_ok
        and not state_stopping
        and not state_updating
    )
    detail = (
        f"manager_pid={manager_pid} manager_alive={manager_alive} manager.pid={pid_file_value} "
        f"state_age={state_age:.1f}s manager_identity={manager_identity} "
        f"state_running={state_running} state_stopping={state_stopping} state_updating={state_updating} "
        f"api={'HTTP' if api_http_ok else 'TCP+PID' if (state_running and backend_alive and api_socket_ok) else 'DOWN'} "
        f"frontend={'OK' if frontend_ok else 'DOWN'}"
    )
    snapshot.update({
        "ready": ready,
        "manager_pid": manager_pid,
        "original_pid": state.get("handoff_parent_pid"),
        "state_fresh": state_fresh,
        "state_running": state_running,
        "state_stopping": state_stopping,
        "state_updating": state_updating,
        "state_age_seconds": round(state_age, 1) if math.isfinite(state_age) else None,
        "manager_alive": manager_alive,
        "api_ok": api_ok,
        "api_http_ok": api_http_ok,
        "api_socket_ok": api_socket_ok,
        "backend_alive": backend_alive,
        "frontend_ok": frontend_ok,
        "detail": detail,
    })
    return snapshot


def wait_for_ready(
    proc: subprocess.Popen,
    state_file: Path,
    timeout: float = 210.0,
    stable_seconds: float = 8.0,
    progress_callback=None,
    log=None,
) -> bool:
    """Wait for a healthy stack, not for the exact PID originally returned by Popen.

    On Windows the independent watchdog can legitimately restart service.py while
    this handoff process is waiting. The successor owns manager.pid and publishes
    a fresh state.json; it is healthy only when API and frontend health checks pass.
    """
    deadline = time.monotonic() + timeout
    ready_since: float | None = None
    stable_pid: int | None = None
    last_progress = 0.0
    last_snapshot: dict = {}
    while time.monotonic() < deadline:
        snapshot = manager_health_snapshot(state_file)
        last_snapshot = snapshot
        candidate_pid = int(snapshot.get("manager_pid") or 0)
        if snapshot.get("ready"):
            if ready_since is None or stable_pid != candidate_pid:
                ready_since = time.monotonic()
                stable_pid = candidate_pid
                if candidate_pid != proc.pid and log is not None:
                    log_line(
                        log,
                        f"watchdog restarted manager: candidate_pid={candidate_pid}, original_popen_pid={proc.pid}; validating the live successor",
                    )
            elif time.monotonic() - ready_since >= max(0.0, stable_seconds):
                if progress_callback:
                    try:
                        progress_callback({**snapshot, "stable": True})
                    except Exception:
                        pass
                return True
        else:
            ready_since = None
            stable_pid = None

        now = time.monotonic()
        if progress_callback and now - last_progress >= 1.5:
            try:
                progress_callback({**snapshot, "stable": False})
            except Exception:
                pass
            last_progress = now
        time.sleep(0.65)

    if log is not None:
        log_line(
            log,
            "readiness timeout: " + str(last_snapshot.get("detail") or "manager state unavailable"),
        )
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
    elif snapshot.get("dist_existed") is False and dist_target.exists():
        shutil.rmtree(dist_target)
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


def write_update_result(service_dir: Path, payload: dict, log) -> bool:
    result_path = service_dir / "update-result.json"
    temporary = result_path.with_name(result_path.name + f".{time.time_ns()}.tmp")
    try:
        value = dict(payload)
        if value.get("status") in {"failed", "rolled_back"} and not value.get("error_log"):
            service_lines = update_log_tail(service_dir / "service.log", 100)
            backend_lines = update_log_tail(service_dir / "backend.log", 50)
            value["error_log"] = service_lines + (["--- backend.log ---"] + backend_lines if backend_lines else [])
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(result_path)
        log_line(log, f"update result persisted: status={value.get('status')} version={value.get('version')}")
        return True
    except Exception as exc:
        log_line(log, f"could not persist update result marker: {exc!r}")
        return False
    finally:
        temporary.unlink(missing_ok=True)


def show_notification(
    root: Path,
    service_dir: Path,
    version: str,
    attempt_id: str,
    log,
    status: str = "completed",
    message: str = "",
) -> None:
    """Show one terminal update-result toast through the global notification switch."""
    if os.name != "nt":
        return

    try:
        backend_path = str((root / "backend").resolve())
        if backend_path not in sys.path:
            sys.path.insert(0, backend_path)
        os.environ["ROSH_PROJECT_ROOT"] = str(root.resolve())
        os.environ.setdefault("ROSH_SERVICE_DIR", str(service_dir.resolve()))
        from app.services.system_notifications import (
            get_notification_settings,
            notification_preferences_path,
            notify_update_result,
        )
        if not get_notification_settings().get("enabled", False):
            log_line(log, "Windows update notification skipped: global Windows notifications are disabled")
            return

        preferences_path = notification_preferences_path()
        notification_status = notify_update_result(status, version, attempt_id, message)
        if notification_status == "shown":
            log_line(log, f"Native Windows update notification submitted successfully: status={status}, version={version}.")
            return
        if notification_status in {"duplicate", "disabled"}:
            log_line(log, f"Windows update notification skipped: status={notification_status}")
            return
        log_line(
            log,
            f"Primary Windows update toast failed (status={notification_status}); trying the PowerShell toast fallback.",
        )
    except Exception as exc:
        # Fail closed: if the master preference cannot be read, never bypass it
        # through a secondary notification mechanism.
        log_line(log, f"Windows update notification skipped: could not read global preference: {exc!r}")
        return

    script = root / "scripts" / "update-notification.ps1"
    powershell = shutil.which("powershell.exe") or shutil.which("powershell")
    if not script.is_file() or not powershell:
        log_line(log, "Windows notification fallback skipped: PowerShell or notification script is missing")
        return
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            [powershell, "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass",
             "-File", str(script), "-Version", version, "-Status", status, "-Message", message, "-ProjectRoot", str(root),
             "-PreferencesPath", str(preferences_path),
             "-LogPath", str(service_dir / "notification.log"), "-NoBootstrap"],
            cwd=str(root), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            creationflags=flags, timeout=30, check=False,
        )
        log_line(log, f"Windows notification fallback script exit code={result.returncode}")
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
            proc = start_manager_after_supervision_cleanup(root, service_dir, log)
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



def restore_last_good_handoff(
    root: Path,
    service_dir: Path,
    handoff_file: Path,
    payload: dict,
    log,
) -> int:
    """Perform a user-confirmed server-rollback restore, preserving the backup."""
    snapshot = payload.get("snapshot")
    recovery = payload.get("recovery")
    if not isinstance(snapshot, dict) or not isinstance(recovery, dict):
        raise RuntimeError("В rollback-handoff.json отсутствуют данные резервной копии.")
    old_pid = int(payload.get("old_manager_pid") or 0)
    target_version = str(recovery.get("previous_version") or "")
    current_version = str(recovery.get("installed_version") or "")
    rollback_request = payload.get("rollback_request") if isinstance(payload.get("rollback_request"), dict) else {}
    rollback_attempt_id = str(payload.get("attempt_id") or rollback_request.get("attempt_id") or f"rollback-{time.time_ns()}")
    actual_server_version = str(payload.get("server_version") or rollback_request.get("server_version") or recovery.get("server_version") or "")
    updates_root = (root / ".runtime" / "updates").resolve()
    backup_dir = Path(str(snapshot.get("backup_dir") or "")).resolve()
    validated_snapshot, validated_recovery = load_last_good_snapshot(root)
    validated_backup = Path(str(validated_snapshot.get("backup_dir") or "")).resolve()
    if (updates_root not in backup_dir.parents or backup_dir != validated_backup
            or recovery.get("attempt_id") != validated_recovery.get("attempt_id")
            or recovery.get("installed_version") != validated_recovery.get("installed_version")):
        raise RuntimeError("Откат разрешён только из проверенной текущей резервной копии last-known-good.")
    if str(payload.get("version") or "") != target_version:
        raise RuntimeError("Целевая версия не совпадает с метаданными резервной копии.")
    log_line(log, f"user accepted safe server rollback: local={current_version}; server={recovery.get('server_version')}; restore={target_version}")
    if not wait_for_exit(old_pid):
        raise RuntimeError(f"Supervisor PID {old_pid} не завершился за 90 секунд; файлы не изменены.")
    state_file = service_dir / "state.json"
    restore_snapshot(snapshot, root, log)
    restored_version = project_version(root)
    if restored_version != target_version:
        raise RuntimeError(f"После восстановления version.json содержит {restored_version}, ожидалась {target_version}.")
    log_line(log, f"restored application files and dependencies for version {restored_version}; starting supervisor")
    restored = start_manager_after_supervision_cleanup(root, service_dir, log)
    if not wait_for_ready(restored, state_file):
        kill_tree(restored, log)
        raise RuntimeError("Предыдущая версия восстановлена на диске, но её службы не прошли проверку запуска. Резервная копия сохранена.")
    state_path = service_dir / "update-state.json"
    update_state = read_recovery_json(state_path, {})
    if not isinstance(update_state, dict):
        update_state = {}
    update_state.update({
        "installed_version": restored_version,
        "server_version": actual_server_version,
        "last_checked_server_version": actual_server_version,
        "rollback_offer": None,
        "rollback_pending": False,
        "last_attempt_id": rollback_attempt_id,
        "last_update_status": "restored",
        "last_rollback_at": stamp(),
        "last_rollback_attempt_id": rollback_attempt_id,
    })
    write_json_atomic(state_path, update_state)
    # Keep the transaction marker until the result is durable. A reboot in this
    # small window must retry the idempotent restore instead of showing "installing".
    write_update_result(service_dir, {
        "status": "restored",
        "version": restored_version,
        "installed_version": restored_version,
        "previous_version": restored_version,
        "attempted_version": str(recovery.get("attempted_version") or current_version),
        "server_version": actual_server_version,
        "attempt_id": rollback_attempt_id,
        "rollback_completed": True,
        "message": f"По запросу владельца восстановлена рабочая версия {restored_version}. База данных, каталоги и оригиналы медиа не изменялись.",
        "completed_at": stamp(),
    }, log)
    for name in ("rollback.request", "rollback-handoff.json"):
        try:
            (service_dir / name).unlink(missing_ok=True)
        except OSError:
            pass
    handoff_file.unlink(missing_ok=True)
    log_line(log, f"user-approved rollback completed; restored supervisor pid={restored.pid}; last-known-good retained")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project-root", required=True)
    parser.add_argument("--service-dir", required=True)
    parser.add_argument("--handoff-file")
    parser.add_argument("--legacy-bootstrap", action="store_true")
    parser.add_argument("--old-manager-pid", type=int)
    parser.add_argument("--repair-snapshot", action="store_true", help="restore the saved pre-update snapshot and stop")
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
            if args.repair_snapshot:
                return repair_rollback_snapshot(root, service_dir, log)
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
            update_started_at = resolve_update_start_time(payload, service_dir, log)

            def report(
                phase: str,
                phase_label: str,
                message: str,
                percent: int | None,
                *,
                status: str = "installing",
                detail: str = "",
                **extra,
            ) -> None:
                report_update_progress(
                    service_dir,
                    attempt_id,
                    status=status,
                    phase=phase,
                    phase_label=phase_label,
                    message=message,
                    progress_percent=percent,
                    detail=detail,
                    **extra,
                )

            def readiness_progress(snapshot: dict, *, status: str, phase: str, label: str, percent: int) -> None:
                report(
                    phase,
                    label,
                    "Проверяю состояние менеджера, API и frontend…",
                    percent,
                    status=status,
                    detail=str(snapshot.get("detail") or ""),
                    manager_pid=snapshot.get("manager_pid"),
                    api_ok=bool(snapshot.get("api_ok")),
                    frontend_ok=bool(snapshot.get("frontend_ok")),
                    state_fresh=bool(snapshot.get("state_fresh")),
                )

            old_pid = int(payload["old_manager_pid"])
            expected_handoffs = {
                (service_dir / "update-handoff.json").resolve(),
                (service_dir / "rollback-handoff.json").resolve(),
            }
            if handoff_file not in expected_handoffs:
                raise RuntimeError("Unexpected update handoff state-file location.")
            if payload.get("operation") == "restore_last_good":
                return restore_last_good_handoff(root, service_dir, handoff_file, payload, log)
            if old_pid <= 0:
                raise RuntimeError("Invalid old supervisor PID in handoff state.")
            backup_dir = Path(snapshot["backup_dir"]).resolve()
            updates_root = (root / ".runtime" / "updates").resolve()
            if updates_root not in backup_dir.parents:
                raise RuntimeError("Rollback snapshot path is outside the GraphSieve update directory.")
            report(
                "waiting_old_manager",
                "Остановка старого менеджера",
                "Ожидаю завершения старого supervisor перед запуском обновлённой версии…",
                87,
            )
            old_manager_exited = run_with_progress_heartbeat(
                service_dir,
                attempt_id,
                lambda: wait_for_exit(old_pid),
                status="installing",
                phase="waiting_old_manager",
                phase_label="Остановка старого менеджера",
                progress_percent=87,
            )
            if not old_manager_exited:
                raise RuntimeError("Old supervisor did not exit within 90 seconds; refusing to start a duplicate.")
            report(
                "stopping_stale_supervision",
                "Очистка старых фоновых процессов",
                "Останавливаю все оставшиеся watchdog и manager этой установки перед запуском новой версии…",
                88,
            )
            run_with_progress_heartbeat(
                service_dir,
                attempt_id,
                lambda: stop_update_supervision(service_dir, None, log),
                status="installing",
                phase="stopping_stale_supervision",
                phase_label="Очистка старых фоновых процессов",
                progress_percent=88,
            )
            state_file = service_dir / "state.json"
            log_line(log, f"starting updated supervisor for version {version} after all old watchdogs/managers were stopped")
            report("starting_manager", "Запуск новой версии", f"Запускаю GraphSieve {version}…", 89)
            proc = None
            try:
                proc = start_manager(root, service_dir, log)
                updated_ready = wait_for_ready(
                    proc,
                    state_file,
                    progress_callback=lambda snapshot: readiness_progress(
                        snapshot,
                        status="installing",
                        phase="health_check",
                        label="Проверка API и интерфейса",
                        percent=92,
                    ),
                    log=log,
                )
            except Exception as start_error:
                updated_ready = False
                log_line(log, f"updated supervisor launch/readiness raised an error: {start_error!r}")
            if updated_ready and proc is not None:
                try:
                    installed_payload = json.loads((root / "version.json").read_text(encoding="utf-8"))
                    installed_version = str(installed_payload.get("version") or "")
                    if installed_version != version:
                        updated_ready = False
                        log_line(log, f"version verification failed: expected={version}, installed={installed_version or 'unknown'}")
                except Exception as version_error:
                    updated_ready = False
                    log_line(log, f"could not verify installed version.json: {version_error!r}")

            if updated_ready and proc is not None:
                previous_version = str(snapshot.get("previous_version") or "unknown")
                server_version = str(snapshot.get("server_version") or version)
                try:
                    promote_last_good_snapshot(
                        snapshot, root, service_dir,
                        previous_version=previous_version,
                        installed_version=version,
                        attempted_version=version,
                        server_version=server_version,
                        attempt_id=attempt_id,
                        status="completed",
                        log=log,
                    )
                except Exception as backup_error:
                    updated_ready = False
                    log_line(log, f"could not commit mandatory last-known-good backup; update will be rolled back: {backup_error!r}")
                if updated_ready:
                    duration_seconds = update_duration_seconds(update_started_at)
                    record_update_analytics(root, version, attempt_id, duration_seconds, log)
                    log_line(log, f"updated supervisor is healthy pid={proc.pid}; last-known-good previous version={previous_version}")
                    result_saved = write_update_result(service_dir, {
                        "status": "completed",
                        "version": version,
                        "installed_version": version,
                        "previous_version": previous_version,
                        "attempted_version": version,
                        "server_version": server_version,
                        "attempt_id": attempt_id,
                        "duration_seconds": duration_seconds,
                        "message": f"Система GraphSieve успешно обновлена до {version}. Предыдущая рабочая версия {previous_version} сохранена для отката.",
                        "completed_at": datetime.now(timezone.utc).isoformat(),
                    }, log)
                    if not result_saved:
                        log_line(log, "WARNING: update is healthy and backup is committed, but result marker could not be saved; handoff markers retained for next-start reconciliation")
                        return 4
                    report(
                        "completed",
                        "Обновление успешно завершено",
                        f"GraphSieve {version} запущен и проверен. Предыдущая рабочая версия сохранена.",
                        100,
                        status="completed",
                        detail=f"manager_pid={proc.pid}",
                    )
                    shutil.rmtree(snapshot["backup_dir"], ignore_errors=True)
                    (service_dir / "update-transaction.json").unlink(missing_ok=True)
                    handoff_file.unlink(missing_ok=True)
                    show_notification(root, service_dir, version, attempt_id, log, "completed", f"GraphSieve {version} успешно установлена и готова к работе.")
                    return 0

            report(
                "rollback",
                "Восстановление предыдущей версии",
                "Проверка новой версии не пройдена. Останавливаю watchdog и менеджер перед безопасным откатом…",
                93,
                status="rolling_back",
                detail="Новая версия не прошла стабильную проверку готовности.",
            )
            if proc is not None:
                log_line(log, f"updated supervisor failed readiness check (pid={proc.pid}, rc={proc.poll()}); stopping active supervisor tree and rolling back")
            stop_update_supervision(service_dir, proc, log)
            run_with_progress_heartbeat(
                service_dir,
                attempt_id,
                lambda: restore_snapshot(snapshot, root, log),
                status="rolling_back",
                phase="rollback_files",
                phase_label="Восстановление файлов и зависимостей",
                progress_percent=94,
            )
            log_line(log, "starting restored previous supervisor")
            report("rollback_startup", "Проверка восстановленной версии", "Запускаю предыдущую рабочую версию…", 96, status="rolling_back")
            restored = start_manager(root, service_dir, log)
            if wait_for_ready(
                restored,
                state_file,
                progress_callback=lambda snapshot: readiness_progress(
                    snapshot,
                    status="rolling_back",
                    phase="rollback_health_check",
                    label="Проверка восстановленной версии",
                    percent=98,
                ),
                log=log,
            ):
                previous_version = str(snapshot.get("previous_version") or project_version(root))
                server_version = str(snapshot.get("server_version") or version)
                promote_last_good_snapshot(
                    snapshot, root, service_dir,
                    previous_version=previous_version,
                    installed_version=project_version(root),
                    attempted_version=version,
                    server_version=server_version,
                    attempt_id=attempt_id,
                    status="rolled_back",
                    log=log,
                )
                log_line(log, f"previous supervisor restored and healthy pid={restored.pid}; recovery snapshot retained")
                result_saved = write_update_result(service_dir, {
                    "status": "rolled_back",
                    "version": version,
                    "installed_version": project_version(root),
                    "previous_version": previous_version,
                    "attempted_version": version,
                    "server_version": server_version,
                    "attempt_id": attempt_id,
                    "rollback_completed": True,
                    "message": f"Установка {version} не прошла проверку. Восстановлена и сохранена рабочая версия {previous_version}.",
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                }, log)
                if not result_saved:
                    log_line(log, "WARNING: previous version is healthy but rollback result could not be saved; markers retained for next-start reconciliation")
                    return 4
                show_notification(root, service_dir, version, attempt_id, log, "rolled_back", f"Установка {version} не прошла проверку. Рабочая версия {previous_version} восстановлена.")
                report(
                    "rolled_back",
                    "Предыдущая версия восстановлена",
                    f"Обновление {version} не прошло проверку. Рабочая версия {previous_version} восстановлена и проверена.",
                    100,
                    status="rolled_back",
                    detail=f"manager_pid={restored.pid}",
                )
                shutil.rmtree(snapshot["backup_dir"], ignore_errors=True)
                (service_dir / "update-transaction.json").unlink(missing_ok=True)
                handoff_file.unlink(missing_ok=True)
                return 2
            stop_update_supervision(service_dir, restored, log)
            report(
                "rollback_failed",
                "Откат не прошёл проверку",
                "Файлы восстановлены, но предыдущий стек не ответил на health-check. Резервная копия сохранена.",
                None,
                status="failed",
                detail="; ".join(filter(None, [
                    str(manager_health_snapshot(state_file).get("detail") or ""),
                    str(snapshot.get("backup_dir") or ""),
                ])),
            )
            write_update_result(service_dir, {
                "status": "failed",
                "version": version,
                "attempt_id": attempt_id,
                "previous_version": str(snapshot.get("previous_version") or "unknown"),
                "attempted_version": version,
                "server_version": str(snapshot.get("server_version") or version),
                "rollback_completed": False,
                "rollback_backup": snapshot.get("backup_dir"),
                "message": "Предыдущую версию не удалось запустить после отката. Резервная копия сохранена для ручного восстановления.",
                "completed_at": datetime.now(timezone.utc).isoformat(),
            }, log)
            show_notification(root, service_dir, version, attempt_id, log, "failed", "Предыдущую рабочую версию не удалось запустить. Резервная копия сохранена для ручного восстановления.")
            log_line(log, "CRITICAL: previous supervisor did not become healthy; rollback snapshot retained for manual recovery")
            return 3
        except Exception as exc:
            log_line(log, f"CRITICAL handoff error: {exc!r}")
            rollback_attempted = False
            if update_context and isinstance(locals().get("snapshot"), dict):
                snapshot = locals()["snapshot"]
                old_pid = int(locals().get("old_pid") or 0)
                proc = locals().get("proc")
                try:
                    if old_pid > 0 and not wait_for_exit(old_pid, timeout=1.0):
                        raise RuntimeError("Старый supervisor ещё работает; автоматическое восстановление не будет перезаписывать используемые файлы.")
                    stop_update_supervision(service_dir, proc, log)
                    run_with_progress_heartbeat(
                        service_dir,
                        attempt_id,
                        lambda: restore_snapshot(snapshot, root, log),
                        status="rolling_back",
                        phase="rollback_files",
                        phase_label="Восстановление файлов и зависимостей",
                        progress_percent=94,
                    )
                    previous_version = str(snapshot.get("previous_version") or project_version(root))
                    promote_last_good_snapshot(
                        snapshot, root, service_dir,
                        previous_version=previous_version,
                        installed_version=project_version(root),
                        attempted_version=version,
                        server_version=str(snapshot.get("server_version") or version),
                        attempt_id=attempt_id,
                        status="rolled_back",
                        log=log,
                    )
                    report("rollback_startup", "Проверка восстановленной версии", "Запускаю предыдущую рабочую версию…", 96, status="rolling_back")
                    restored = start_manager(root, service_dir, log)
                    if wait_for_ready(
                        restored,
                        service_dir / "state.json",
                        progress_callback=lambda snapshot: readiness_progress(
                            snapshot,
                            status="rolling_back",
                            phase="rollback_health_check",
                            label="Проверка восстановленной версии",
                            percent=98,
                        ),
                        log=log,
                    ):
                        (service_dir / "update-transaction.json").unlink(missing_ok=True)
                        handoff_file.unlink(missing_ok=True)
                        write_update_result(service_dir, {
                            "status": "rolled_back",
                            "version": version,
                            "installed_version": project_version(root),
                            "previous_version": previous_version,
                            "attempted_version": version,
                            "server_version": str(snapshot.get("server_version") or version),
                            "attempt_id": attempt_id,
                            "rollback_completed": True,
                            "message": f"Ошибка передачи обновления: {exc!r}. Предыдущая рабочая версия {previous_version} восстановлена.",
                            "completed_at": datetime.now(timezone.utc).isoformat(),
                        }, log)
                        report(
                            "rolled_back",
                            "Предыдущая версия восстановлена",
                            f"Предыдущая рабочая версия {previous_version} восстановлена после ошибки handoff.",
                            100,
                            status="rolled_back",
                        )
                        show_notification(root, service_dir, version, attempt_id, log, "rolled_back", f"Ошибка передачи обновления. Рабочая версия {previous_version} восстановлена.")
                        log_line(log, "handoff exception recovered by restoring and relaunching the previous version")
                        rollback_attempted = True
                        return 2
                    kill_tree(restored, log)
                    raise RuntimeError("Предыдущая версия восстановлена на диске, но службы не прошли проверку запуска.")
                except Exception as rollback_error:
                    log_line(log, f"CRITICAL: automatic rollback after handoff exception failed: {rollback_error!r}")
                    stop_update_supervision(service_dir, locals().get("restored"), log)
                    try:
                        report(
                            "rollback_failed",
                            "Откат не завершён",
                            "Не удалось восстановить и проверить предыдущую рабочую версию.",
                            None,
                            status="failed",
                            detail=str(rollback_error)[:1000],
                        )
                    except Exception:
                        pass
                    write_update_result(service_dir, {
                        "status": "failed",
                        "version": version,
                        "installed_version": project_version(root),
                        "previous_version": str(snapshot.get("previous_version") or "unknown"),
                        "attempted_version": version,
                        "server_version": str(snapshot.get("server_version") or version),
                        "attempt_id": attempt_id,
                        "message": f"Ошибка handoff: {exc!r}. Автоматический откат не завершён: {rollback_error!r}. Резервная копия сохранена.",
                        "rollback_completed": False,
                        "rollback_backup": snapshot.get("backup_dir"),
                        "completed_at": datetime.now(timezone.utc).isoformat(),
                    }, log)
                    report(
                        "rollback_failed",
                        "Откат не завершён",
                        "Автоматическое восстановление не прошло. Резервная копия сохранена, службы остановлены.",
                        None,
                        status="failed",
                        detail=str(rollback_error)[:1000],
                    )
                    show_notification(root, service_dir, version, attempt_id, log, "failed", f"Ошибка handoff: {exc!r}. Автоматический откат не завершён: {rollback_error!r}.")
                    write_json_atomic(service_dir / "state.json", {
                        "running": False,
                        "updating": False,
                        "stopping": True,
                        "critical": True,
                        "error": str(rollback_error)[:1000],
                        "updated_at": stamp(),
                    })
                    return 3
            if update_context and not rollback_attempted:
                write_update_result(service_dir, {
                    "status": "failed",
                    "version": version,
                    "attempted_version": version,
                    "installed_version": project_version(root),
                    "attempt_id": attempt_id,
                    "rollback_completed": False,
                    "rollback_backup": snapshot.get("backup_dir") if isinstance(snapshot, dict) else "",
                    "message": str(exc)[:1000],
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                }, log)
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
