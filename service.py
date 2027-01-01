"""Background supervisor for GraphSieve on Windows and other local hosts."""
from __future__ import annotations

import json
import os
import ipaddress
import zipfile
import urllib.request
import shutil
import socket
import subprocess
import sys
import time
import stat
import threading
from pathlib import PurePosixPath, PureWindowsPath
from urllib.parse import urlparse
from datetime import datetime, timezone
from pathlib import Path

from update_recovery import (
    load_last_good_snapshot,
    project_version,
    promote_last_good_snapshot,
    read_json as read_recovery_json,
    tail_log as update_log_tail,
)
from update_progress import read_update_progress, write_update_progress

ROOT = Path(__file__).resolve().parent
BACKEND = ROOT / "backend"
FRONTEND = ROOT / "frontend"
RUNTIME = ROOT / ".runtime"
SERVICE_DIR = Path(os.environ.get("ROSH_SERVICE_DIR", RUNTIME / "service")).resolve()
NETWORK_FILE = SERVICE_DIR / "network.json"
UPDATE_REQUEST = SERVICE_DIR / "update.request"
UPDATE_MANIFEST = SERVICE_DIR / "update.json"
ROLLBACK_REQUEST = SERVICE_DIR / "rollback.request"


def _windowless_interpreter(python: Path, *, windows: bool | None = None) -> Path:
    use_windows_rules = os.name == "nt" if windows is None else windows
    if not use_windows_rules or python.name.lower() == "pythonw.exe":
        return python
    candidate = python.with_name("pythonw.exe")
    return candidate if candidate.is_file() else python


def _console_interpreter(python: Path, *, windows: bool | None = None) -> Path:
    """Resolve pythonw.exe back to python.exe for Uvicorn with redirected file logs."""
    use_windows_rules = os.name == "nt" if windows is None else windows
    if not use_windows_rules or python.name.lower() != "pythonw.exe":
        return python
    candidate = python.with_name("python.exe")
    return candidate if candidate.is_file() else python


def manager_instance_lock_path(*, windows: bool | None = None) -> Path:
    """Use one lock per Windows user so separate project folders cannot run two copies."""
    use_windows_rules = os.name == "nt" if windows is None else windows
    if use_windows_rules:
        local_app_data = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return local_app_data / "GraphSieve" / "manager.lock"
    return SERVICE_DIR / "manager.lock"


def acquire_single_instance_lock(path: Path):
    """Hold an OS file lock for the supervisor lifetime; stale lock files are harmless."""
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


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def rotate_log(path: Path, max_bytes: int = 5 * 1024 * 1024, backups: int = 4) -> None:
    """Bound supervisor log growth while retaining recent crash history."""
    try:
        if not path.exists() or path.stat().st_size < max_bytes:
            return
        oldest = path.with_name(path.name + f".{backups}")
        oldest.unlink(missing_ok=True)
        for index in range(backups - 1, 0, -1):
            source = path.with_name(path.name + f".{index}")
            if source.exists():
                source.replace(path.with_name(path.name + f".{index + 1}"))
        path.replace(path.with_name(path.name + ".1"))
    except OSError:
        pass


def write_json(path: Path, payload: dict) -> None:
    """Atomically persist state without sharing a temporary filename across writers."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        for attempt in range(5):
            try:
                temp.replace(path)
                return
            except PermissionError:
                if attempt >= 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        temp.unlink(missing_ok=True)


def read_network() -> dict:
    cfg = {"client_port": 5173, "api_port": 8000, "lan_enabled": False}
    try:
        raw = json.loads(NETWORK_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            cfg.update(raw)
    except Exception:
        pass
    cfg["client_port"] = max(1024, min(65535, int(cfg.get("client_port", 5173))))
    cfg["api_port"] = max(1024, min(65535, int(cfg.get("api_port", 8000))))
    if cfg["client_port"] == cfg["api_port"]:
        cfg["api_port"] = 8000 if cfg["client_port"] != 8000 else 8001
    cfg["lan_enabled"] = bool(cfg.get("lan_enabled", False))
    return cfg


def local_addresses() -> list[str]:
    found = set()
    try:
        for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = item[4][0]
            if not ip.startswith("127."):
                found.add(ip)
    except OSError:
        pass
    try:
        import psutil
        for entries in psutil.net_if_addrs().values():
            for entry in entries:
                if entry.family == socket.AF_INET and not entry.address.startswith("127."):
                    found.add(entry.address)
    except Exception:
        pass
    return sorted(found)


def recovery_enabled() -> bool:
    try:
        value = json.loads((SERVICE_DIR / "recovery.json").read_text(encoding="utf-8"))
        return bool(value.get("auto_restart_after_crash", False))
    except Exception:
        return False


def start_watchdog(python: Path, env: dict, log) -> subprocess.Popen | None:
    if not recovery_enabled():
        return None
    watchdog_pid_file = SERVICE_DIR / "watchdog.pid"
    try:
        existing_pid = int(watchdog_pid_file.read_text(encoding="ascii").strip())
        if existing_pid != os.getpid():
            os.kill(existing_pid, 0)
            return None
    except Exception:
        pass
    watchdog_script = ROOT / "watchdog.py"
    if not watchdog_script.is_file():
        log.write(f"[{utc_now()}] [ERROR] watchdog.py is missing; crash recovery cannot start\n")
        log.flush()
        return None
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        proc = subprocess.Popen([str(python), str(watchdog_script)], cwd=str(ROOT), env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags, close_fds=True)
        log.write(f"[{utc_now()}] [INFO] independent watchdog started pid={proc.pid}\n")
        log.flush()
        return proc
    except Exception as exc:
        log.write(f"[{utc_now()}] [ERROR] failed to start watchdog: {exc!r}\n")
        log.flush()
        return None


def health_ok(url: str) -> bool:
    """Probe local services directly; system HTTP_PROXY must not intercept loopback."""
    try:
        host = (urlparse(url).hostname or "").casefold()
        is_loopback = host == "localhost"
        try:
            is_loopback = is_loopback or ipaddress.ip_address(host).is_loopback
        except ValueError:
            pass
        opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if is_loopback else urllib.request.build_opener()
        )
        with opener.open(url, timeout=3.0) as response:
            return response.status == 200
    except Exception:
        return False


def stop_child(proc: subprocess.Popen | None, name: str, log) -> None:
    if proc is None or proc.poll() is not None:
        return
    log.write(f"[{utc_now()}] stopping {name} pid={proc.pid}\n")
    log.flush()
    try:
        if os.name == "nt":
            # Kill the complete process tree, not only node/python.exe: FFmpeg and other
            # media helpers can be children of the backend and must not remain orphaned.
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                           check=False, timeout=12)
            proc.wait(timeout=4)
            return
        proc.terminate()
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        log.write(f"[{utc_now()}] force-killing {name} pid={proc.pid}\n")
        log.flush()
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                               check=False, timeout=8)
            else:
                proc.kill()
            proc.wait(timeout=3)
        except Exception:
            pass
    except Exception as exc:
        log.write(f"[{utc_now()}] failed to stop {name}: {exc}\n")
        log.flush()



def _run_hidden(args: list[str], *, cwd: Path, log, timeout: int) -> None:
    options = {
        "cwd": str(cwd), "check": True, "timeout": timeout,
        "stdin": subprocess.DEVNULL, "stdout": log, "stderr": subprocess.STDOUT,
    }
    if os.name == "nt":
        options["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.run(args, **options)


def restore_project_update(snapshot: dict, log) -> None:
    """Restore source files, dependencies and the previous production frontend."""
    backup_dir = Path(snapshot["backup_dir"])
    errors: list[str] = []
    for relative in snapshot.get("created", []):
        try:
            (ROOT / relative).unlink(missing_ok=True)
        except OSError as exc:
            errors.append(f"remove {relative}: {exc!r}")
    for relative in snapshot.get("backed_up", []):
        source = backup_dir / "files" / relative
        destination = ROOT / relative
        try:
            if not source.is_file():
                raise FileNotFoundError(f"rollback copy is missing: {source}")
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
        except OSError as exc:
            errors.append(f"restore {relative}: {exc!r}")
    dist_backup = backup_dir / "frontend-dist"
    dist_target = FRONTEND / "dist"
    if snapshot.get("dist_backed_up"):
        try:
            if not dist_backup.is_dir():
                raise FileNotFoundError(f"frontend rollback build is missing: {dist_backup}")
            if dist_target.exists():
                shutil.rmtree(dist_target)
            shutil.copytree(dist_backup, dist_target)
        except OSError as exc:
            errors.append(f"restore frontend/dist: {exc!r}")
    elif snapshot.get("dist_existed") is False and dist_target.exists():
        try:
            shutil.rmtree(dist_target)
        except OSError as exc:
            errors.append(f"remove newly-created frontend/dist: {exc!r}")

    python = ROOT / "backend" / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    requirements = ROOT / "backend" / "requirements.txt"
    if snapshot.get("python_dependencies_touched"):
        try:
            if not python.is_file() or not requirements.is_file():
                raise FileNotFoundError("backend Python runtime or requirements.txt is missing")
            freeze_file = Path(snapshot.get("python_freeze_file") or (backup_dir / "python-freeze.txt"))
            if not freeze_file.is_file():
                raise FileNotFoundError("pre-update Python package snapshot is missing")
            _run_hidden([str(python), "-m", "pip", "install", "--no-deps", "-r", str(freeze_file)],
                        cwd=ROOT / "backend", log=log, timeout=3600)
        except Exception as exc:
            errors.append(f"restore Python dependencies: {exc!r}")

    if snapshot.get("frontend_dependencies_touched"):
        npm = os.environ.get("ROSH_NPM_EXE") or shutil.which("npm.cmd") or shutil.which("npm")
        try:
            if not npm or not (FRONTEND / "package.json").is_file():
                raise FileNotFoundError("npm or frontend/package.json is missing")
            _run_hidden([npm, "install", "--include=dev", "--no-audit", "--no-fund"],
                        cwd=FRONTEND, log=log, timeout=1800)
        except Exception as exc:
            errors.append(f"restore frontend dependencies: {exc!r}")

    if errors:
        message = "; ".join(errors)
        log.write(f"[{utc_now()}] CRITICAL: rollback incomplete: {message}\n")
        log.flush()
        raise RuntimeError(message)
    log.write(f"[{utc_now()}] previous application files and dependencies restored from update snapshot\n")
    log.flush()
def tcp_port_open(port: int, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except (OSError, TypeError, ValueError):
        return False


def wait_for_stack_ready(api_port: int, client_port: int, children: dict[str, subprocess.Popen],
                         timeout: float = 180.0) -> tuple[bool, str]:
    client_url = f"http://127.0.0.1:{client_port}/"
    deadline = time.monotonic() + timeout
    last_error = "Службы не ответили до истечения тайм-аута."
    while time.monotonic() < deadline:
        dead = [(name, proc.returncode) for name, proc in children.items() if proc.poll() is not None]
        if dead:
            return False, f"Процесс завершился при запуске: {dead}"
        backend = children.get("backend")
        api_ok = backend is not None and backend.poll() is None and tcp_port_open(api_port)
        client_ok = health_ok(client_url)
        if api_ok and client_ok:
            return True, ""
        last_error = f"API={'OK' if api_ok else 'нет ответа'}, frontend={'OK' if client_ok else 'нет ответа'}"
        time.sleep(0.75)
    return False, last_error



def safe_extract_zip(
    archive: zipfile.ZipFile,
    destination: Path,
    *,
    max_total_size: int = 2 * 1024 * 1024 * 1024,
    progress_callback=None,
) -> None:
    """Extract a source archive without allowing path traversal, symlinks or zip bombs."""
    root = destination.resolve()
    root.mkdir(parents=True, exist_ok=True)
    total_size = 0
    seen: set[str] = set()
    members = archive.infolist()
    extractable_count = sum(1 for item in members if not item.is_dir())
    extracted_count = 0
    for member in members:
        normalized = member.filename.replace("\\", "/")
        posix_path = PurePosixPath(normalized)
        windows_path = PureWindowsPath(member.filename)
        if (not normalized or posix_path.is_absolute() or windows_path.is_absolute()
                or windows_path.drive or any(part in {"", ".", ".."} for part in posix_path.parts)
                or len(normalized) > 4096):
            raise RuntimeError(f"Недопустимый путь в архиве обновления: {member.filename!r}")
        collision_key = normalized.casefold()
        if collision_key in seen:
            raise RuntimeError(f"Повторяющийся путь в архиве обновления: {member.filename!r}")
        seen.add(collision_key)
        total_size += int(member.file_size or 0)
        if total_size > max_total_size:
            raise RuntimeError("Архив обновления превышает допустимый распакованный размер (2 ГБ).")
        target = root.joinpath(*posix_path.parts).resolve()
        if target != root and root not in target.parents:
            raise RuntimeError(f"Путь обновления выходит за пределы каталога: {member.filename!r}")
        if stat.S_ISLNK(member.external_attr >> 16):
            raise RuntimeError(f"Символические ссылки в архиве обновления запрещены: {member.filename!r}")
        if member.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(member, "r") as source, target.open("wb") as output:
            shutil.copyfileobj(source, output)
        extracted_count += 1
        if progress_callback is not None:
            progress_callback(extracted_count, extractable_count, normalized)



def start_update_handoff(snapshot: dict, version: str, log, attempt_id: str = "", update_started_at: float | None = None) -> int:
    """Start a tiny independent coordinator that relaunches the freshly updated supervisor."""
    script = ROOT / "scripts" / "update_handoff.py"
    if not script.is_file():
        raise RuntimeError("Не найден scripts/update_handoff.py; безопасная передача новому апдейтеру невозможна.")
    # Fail before shutting down the current supervisor if the handoff script is malformed.
    compile(script.read_text(encoding="utf-8-sig"), str(script), "exec")
    handoff_file = SERVICE_DIR / "update-handoff.json"
    write_json(handoff_file, {
        "version": version,
        "attempt_id": attempt_id,
        "update_started_at": update_started_at,
        "snapshot": snapshot,
        "old_manager_pid": os.getpid(),
        "created_at": utc_now(),
    })
    python = _windowless_interpreter(Path(sys.executable))
    env = os.environ.copy()
    env["ROSH_PROJECT_ROOT"] = str(ROOT)
    env["ROSH_SERVICE_DIR"] = str(SERVICE_DIR)
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    proc = subprocess.Popen(
        [str(python), str(script), "--project-root", str(ROOT),
         "--service-dir", str(SERVICE_DIR), "--handoff-file", str(handoff_file)],
        cwd=str(ROOT), env=env, stdin=subprocess.DEVNULL,
        stdout=log, stderr=subprocess.STDOUT, creationflags=flags, close_fds=True,
    )
    log.write(f"[{utc_now()}] update handoff coordinator started pid={proc.pid}; it will relaunch the new supervisor after this process exits\n")
    log.flush()
    return proc.pid


def start_rollback_handoff(snapshot: dict, recovery: dict, log, request_metadata: dict | None = None) -> int:
    """Restore the saved predecessor only after the user explicitly accepts the offer."""
    script = ROOT / "scripts" / "update_handoff.py"
    if not script.is_file():
        raise RuntimeError("Не найден scripts/update_handoff.py; безопасный откат невозможен.")
    compile(script.read_text(encoding="utf-8-sig"), str(script), "exec")
    request_metadata = request_metadata if isinstance(request_metadata, dict) else {}
    handoff_file = SERVICE_DIR / "rollback-handoff.json"
    rollback_attempt_id = str(request_metadata.get("attempt_id") or f"rollback-{time.time_ns()}")
    server_version = str(request_metadata.get("server_version") or recovery.get("server_version") or "unknown")
    write_json(handoff_file, {
        "operation": "restore_last_good",
        "version": str(recovery.get("previous_version") or "unknown"),
        "installed_version": str(recovery.get("installed_version") or project_version(ROOT)),
        "attempt_id": rollback_attempt_id,
        "source_attempt_id": str(recovery.get("attempt_id") or ""),
        "server_version": server_version,
        "rollback_request": request_metadata,
        "snapshot": snapshot,
        "recovery": recovery,
        "old_manager_pid": os.getpid(),
        "created_at": utc_now(),
    })
    python = _windowless_interpreter(Path(sys.executable))
    env = os.environ.copy()
    env["ROSH_PROJECT_ROOT"] = str(ROOT)
    env["ROSH_SERVICE_DIR"] = str(SERVICE_DIR)
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    proc = subprocess.Popen(
        [str(python), str(script), "--project-root", str(ROOT),
         "--service-dir", str(SERVICE_DIR), "--handoff-file", str(handoff_file)],
        cwd=str(ROOT), env=env, stdin=subprocess.DEVNULL,
        stdout=log, stderr=subprocess.STDOUT, creationflags=flags, close_fds=True,
    )
    log.write(f"[{utc_now()}] user-approved rollback coordinator started pid={proc.pid}; target={recovery.get('previous_version')}\n")
    log.flush()
    return proc.pid


def _updater_python_path(project_root: Path, *, windows: bool | None = None) -> Path:
    """Return the platform-specific venv interpreter path without string path arithmetic."""
    use_windows_rules = os.name == "nt" if windows is None else windows
    scripts_dir = "Scripts" if use_windows_rules else "bin"
    executable = "python.exe" if use_windows_rules else "python"
    return project_root / "backend" / ".venv" / scripts_dir / executable


def _start_update_status_server(progress: dict, log) -> subprocess.Popen | None:
    """Launch a detached WebSocket bridge that survives Uvicorn and supervisor restarts."""
    try:
        port = int(progress.get("status_ws_port") or 0)
        token = str(progress.get("status_ws_token") or "")
        attempt_id = str(progress.get("attempt_id") or "")
        if not (1 <= port <= 65535) or len(token) < 24 or not attempt_id:
            log.write(f"[{utc_now()}] [WARNING] updater WebSocket credentials are missing; REST progress polling remains available\n")
            log.flush()
            return None
        script = ROOT / "scripts" / "update_status_server.py"
        if not script.is_file():
            raise FileNotFoundError(f"Missing updater progress server: {script}")
        compile(script.read_text(encoding="utf-8-sig"), str(script), "exec")
        python = _windowless_interpreter(
            _updater_python_path(ROOT)
        )
        if not python.is_file():
            python = _windowless_interpreter(Path(sys.executable))
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        proc = subprocess.Popen(
            [str(python), str(script), "--service-dir", str(SERVICE_DIR),
             "--host", "0.0.0.0", "--port", str(port), "--token", token],
            cwd=str(ROOT),
            env={**os.environ, "ROSH_PROJECT_ROOT": str(ROOT), "ROSH_SERVICE_DIR": str(SERVICE_DIR)},
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=flags,
            close_fds=True,
        )
        # Do not stop the old API/frontend until the independent progress bridge
        # has completed its TCP bind. Popen() alone only confirms process creation.
        deadline = time.monotonic() + 8.0
        ready = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                    ready = True
                    break
            except OSError:
                time.sleep(0.10)
        if not ready:
            if proc.poll() is None:
                log.write(f"[{utc_now()}] [ERROR] updater WebSocket did not bind port={port} within 8s; keeping REST fallback available\n")
            else:
                log.write(f"[{utc_now()}] [ERROR] updater WebSocket exited before binding port={port}; rc={proc.returncode}\n")
            log.flush()
            return None
        log.write(f"[{utc_now()}] [SYSTEM_EVENT] detached update WebSocket is listening pid={proc.pid} port={port} attempt={attempt_id}\n")
        log.flush()
        return proc
    except Exception as exc:
        log.write(f"[{utc_now()}] [WARNING] could not start detached update WebSocket; using REST progress polling: {exc!r}\n")
        log.flush()
        return None


def _write_update_phase(
    attempt_id: str,
    phase: str,
    phase_label: str,
    message: str,
    progress_percent: int | None,
    *,
    detail: str = "",
    **extra,
) -> dict:
    payload = {
        "attempt_id": attempt_id,
        "status": "installing",
        "phase": phase,
        "phase_label": phase_label,
        "message": message,
        "progress_percent": progress_percent,
        "detail": detail,
        **extra,
    }
    try:
        return write_update_progress(SERVICE_DIR, payload)
    except Exception:
        return payload


def _run_update_phase(
    args: list[str],
    *,
    cwd: Path,
    log,
    timeout: int,
    attempt_id: str,
    phase: str,
    phase_label: str,
    progress_percent: int,
):
    """Run a slow installer while publishing honest indeterminate heartbeats."""
    stop_heartbeat = threading.Event()

    def heartbeat():
        started = time.monotonic()
        while not stop_heartbeat.wait(2.0):
            elapsed = int(time.monotonic() - started)
            _write_update_phase(
                attempt_id,
                phase,
                phase_label,
                phase_label,
                None,
                detail=f"Команда выполняется {elapsed} с. Точный процент этой операции определить нельзя.",
                elapsed_seconds=elapsed,
                progress_determinate=False,
            )

    _write_update_phase(
        attempt_id,
        phase,
        phase_label,
        phase_label,
        progress_percent,
        detail="Подготовка команды…",
    )
    thread = threading.Thread(target=heartbeat, name=f"update-progress-{phase}", daemon=True)
    thread.start()
    try:
        _run_hidden(args, cwd=cwd, log=log, timeout=timeout)
    finally:
        stop_heartbeat.set()
        thread.join(timeout=3.0)


def apply_project_update(manifest: dict, log) -> dict:
    """Download, snapshot, install and build an update; caller validates startup before commit."""
    url = str(manifest.get("download_url") or "https://github.com/RomanKarb/GraphSieve/archive/refs/heads/main.zip")
    # GitHub branch archives can also be CDN-cached; make each release download unique.
    separator = "&" if "?" in url else "?"
    url = f"{url}{separator}cachebust={time.time_ns()}"
    parsed_url = urlparse(url)
    if (parsed_url.scheme != "https" or parsed_url.hostname not in {"github.com", "codeload.github.com"}
            or "RomanKarb/GraphSieve" not in parsed_url.path or "/archive/" not in parsed_url.path):
        raise RuntimeError("Источник обновления не прошёл проверку домена и репозитория GitHub.")
    updates_dir = RUNTIME / "updates"
    updates_dir.mkdir(parents=True, exist_ok=True)
    archive_path = updates_dir / "release.zip"
    extract_dir = updates_dir / "extracted"
    backup_dir = updates_dir / f"rollback-{int(time.time())}"
    if extract_dir.exists():
        shutil.rmtree(extract_dir, ignore_errors=True)
    if backup_dir.exists():
        shutil.rmtree(backup_dir, ignore_errors=True)
    backup_dir.mkdir(parents=True, exist_ok=True)
    previous_version = project_version(ROOT)
    attempted_version = str(manifest.get("version") or "unknown")
    snapshot = {
        "backup_dir": str(backup_dir),
        "backed_up": [],
        "created": [],
        "dist_backed_up": False,
        "dist_existed": (FRONTEND / "dist").is_dir(),
        "python_dependencies_touched": False,
        "frontend_dependencies_touched": False,
        "previous_version": previous_version,
        "attempted_version": attempted_version,
        "server_version": attempted_version,
        "attempt_id": str(manifest.get("attempt_id") or ""),
    }
    transaction_file = SERVICE_DIR / "update-transaction.json"
    attempt_id = str(snapshot.get("attempt_id") or "")

    def report(phase: str, label: str, message: str, percent: int | None, *, detail: str = "", **extra) -> None:
        if attempt_id:
            _write_update_phase(attempt_id, phase, label, message, percent, detail=detail, **extra)

    def persist_transaction() -> None:
        # Persist the recovery list before touching each installed destination.
        write_json(backup_dir / "snapshot.json", snapshot)
        write_json(transaction_file, {
            "operation": "interrupted_update",
            "version": attempted_version,
            "attempt_id": snapshot.get("attempt_id") or "",
            "old_manager_pid": os.getpid(),
            "snapshot": snapshot,
            "updated_at": utc_now(),
        })

    try:
        persist_transaction()
        report("download", "Загрузка архива", "Подключаюсь к GitHub и загружаю архив обновления…", 2)
        log.write(f"[{utc_now()}] downloading update archive: {url}\n"); log.flush()
        request = urllib.request.Request(url, headers={"User-Agent": "GraphSieve-Updater"})
        max_archive_bytes = 1024 * 1024 * 1024
        with urllib.request.urlopen(request, timeout=120) as response, archive_path.open("wb") as target:
            final_url = urlparse(response.geturl())
            if final_url.scheme != "https" or final_url.hostname not in {"github.com", "codeload.github.com"}:
                raise RuntimeError("GitHub перенаправил загрузку обновления на недоверенный домен.")
            declared_size = int(response.headers.get("Content-Length") or 0)
            if declared_size > max_archive_bytes:
                raise RuntimeError("Сжатый архив обновления превышает допустимый размер (1 ГБ).")
            downloaded = 0
            last_report = 0.0
            report("download", "Загрузка архива", "Загружаю архив обновления…", 3 if declared_size else None)
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                downloaded += len(chunk)
                if downloaded > max_archive_bytes:
                    raise RuntimeError("Сжатый архив обновления превысил допустимый размер (1 ГБ).")
                target.write(chunk)
                now = time.monotonic()
                if now - last_report >= 0.35:
                    percent = (3 + min(17, int(downloaded * 17 / declared_size))) if declared_size else None
                    report(
                        "download",
                        "Загрузка архива",
                        "Загружаю архив обновления…",
                        percent,
                        detail=(
                            f"{downloaded / 1024 / 1024:.1f} МБ из {declared_size / 1024 / 1024:.1f} МБ"
                            if declared_size > 0 else f"Загружено {downloaded / 1024 / 1024:.1f} МБ"
                        ),
                        downloaded_bytes=downloaded,
                        total_bytes=declared_size or None,
                    )
                    last_report = now
        report("extract", "Проверка и распаковка", "Проверяю архив и распаковываю файлы…", 21)
        with zipfile.ZipFile(archive_path) as archive:
            def extraction_progress(done: int, total: int, relative_path: str) -> None:
                percent = 21 + int(10 * done / max(1, total))
                report(
                    "extract",
                    "Проверка и распаковка",
                    f"Распаковано {done} из {total} файлов",
                    min(31, percent),
                    detail=relative_path,
                    completed_items=done,
                    total_items=total,
                )
            safe_extract_zip(archive, extract_dir, progress_callback=extraction_progress)
        roots = [p for p in extract_dir.iterdir() if p.is_dir()]
        if len(roots) != 1:
            raise RuntimeError("В архиве обновления не найдена корневая папка проекта.")
        source_root = roots[0]
        dist_target = FRONTEND / "dist"
        if dist_target.is_dir():
            shutil.copytree(dist_target, backup_dir / "frontend-dist")
            snapshot["dist_backed_up"] = True
            persist_transaction()
        protected = {".runtime", ".git", "__pycache__", "node_modules", ".venv", "data", "dist"}
        update_file_total = 0
        for walk_current, walk_dirs, walk_files in os.walk(source_root):
            walk_dirs[:] = [d for d in walk_dirs if d not in protected and not d.startswith(".pytest_cache")]
            update_file_total += sum(1 for name in walk_files if name not in {".env", ".env.local"})
        update_file_done = 0
        report("snapshot", "Замена файлов", f"Подготовлено к обновлению файлов: {update_file_total}", 32,
               completed_items=0, total_items=update_file_total)
        for current, dirs, files in os.walk(source_root):
            current_path = Path(current)
            relative = current_path.relative_to(source_root)
            dirs[:] = [d for d in dirs if d not in protected and not d.startswith(".pytest_cache")]
            destination = ROOT / relative
            destination.mkdir(parents=True, exist_ok=True)
            for filename in files:
                if filename in {".env", ".env.local"}:
                    continue
                src = current_path / filename
                dst = destination / filename
                dst.parent.mkdir(parents=True, exist_ok=True)
                rel = str((relative / filename).as_posix())
                if dst.is_file():
                    backup = backup_dir / "files" / rel
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(dst, backup)
                    snapshot["backed_up"].append(rel)
                else:
                    snapshot["created"].append(rel)
                persist_transaction()

                # Each destination is replaced atomically. A power loss cannot leave
                # a half-written Python module or updater helper on disk.
                temporary_destination = dst.with_name(f".gs-update-{os.getpid()}-{time.time_ns()}.tmp")
                try:
                    shutil.copy2(src, temporary_destination)
                    temporary_destination.replace(dst)
                finally:
                    temporary_destination.unlink(missing_ok=True)
                update_file_done += 1
                percent = 32 + int(20 * update_file_done / max(1, update_file_total))
                if update_file_done == update_file_total or update_file_done % 5 == 0:
                    report(
                        "snapshot",
                        "Замена файлов",
                        f"Обновляю файлы проекта: {update_file_done} из {update_file_total}",
                        min(52, percent),
                        completed_items=update_file_done,
                        total_items=update_file_total,
                        detail=rel,
                    )

        # The complete file list is durable before package installers can mutate environments.
        persist_transaction()
        python = ROOT / "backend" / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if python.is_file():
            requirements = ROOT / "backend" / "requirements.txt"
            if requirements.is_file():
                freeze_file = backup_dir / "python-freeze.txt"
                log.write(f"[{utc_now()}] snapshotting exact pre-update Python packages\n"); log.flush()
                with freeze_file.open("w", encoding="utf-8") as freeze_output:
                    options = {
                        "cwd": str(ROOT / "backend"), "check": True, "timeout": 300,
                        "stdin": subprocess.DEVNULL, "stdout": freeze_output, "stderr": log,
                    }
                    if os.name == "nt":
                        options["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    subprocess.run([str(python), "-m", "pip", "freeze"], **options)
                snapshot["python_freeze_file"] = str(freeze_file)
                log.write(f"[{utc_now()}] updating backend dependencies in background\n"); log.flush()
                snapshot["python_dependencies_touched"] = True
                persist_transaction()
                _run_update_phase(
                    [str(python), "-m", "ensurepip", "--upgrade"],
                    cwd=ROOT / "backend", log=log, timeout=300,
                    attempt_id=attempt_id, phase="python_runtime",
                    phase_label="Подготовка Python",
                    progress_percent=53,
                )
                _run_update_phase(
                    [str(python), "-m", "pip", "install", "-r", str(requirements)],
                    cwd=ROOT / "backend", log=log, timeout=1800,
                    attempt_id=attempt_id, phase="python_dependencies",
                    phase_label="Установка Python-зависимостей",
                    progress_percent=55,
                )
        npm = os.environ.get("ROSH_NPM_EXE") or shutil.which("npm.cmd") or shutil.which("npm")
        if not npm:
            raise RuntimeError("Node.js/npm не найден. Обновление остановлено.")
        log.write(f"[{utc_now()}] installing frontend dependencies in background\n"); log.flush()
        snapshot["frontend_dependencies_touched"] = True
        persist_transaction()
        _run_update_phase(
            [npm, "install", "--include=dev", "--no-audit", "--no-fund"],
            cwd=FRONTEND, log=log, timeout=1800,
            attempt_id=attempt_id, phase="frontend_dependencies",
            phase_label="Установка frontend-зависимостей",
            progress_percent=67,
        )
        log.write(f"[{utc_now()}] building updated production frontend in background\n"); log.flush()
        _run_update_phase(
            [npm, "run", "build"],
            cwd=FRONTEND, log=log, timeout=1800,
            attempt_id=attempt_id, phase="frontend_build",
            phase_label="Сборка интерфейса",
            progress_percent=79,
        )
        if not (FRONTEND / "dist" / "index.html").is_file():
            raise RuntimeError("Frontend build completed without frontend/dist/index.html.")
        report(
            "handoff",
            "Проверка запуска",
            "Файлы установлены. Передаю управление новому менеджеру и проверяю API и интерфейс…",
            86,
        )
        log.write(f"[{utc_now()}] update files installed; waiting for startup validation\n"); log.flush()
        archive_path.unlink(missing_ok=True)
        shutil.rmtree(extract_dir, ignore_errors=True)
        return snapshot
    except Exception as update_error:
        snapshot_has_changes = bool(
            snapshot.get("backed_up") or snapshot.get("created") or snapshot.get("dist_backed_up")
            or snapshot.get("python_dependencies_touched") or snapshot.get("frontend_dependencies_touched")
        )
        if not snapshot_has_changes:
            # DNS/TLS/download/ZIP errors happen before touching installed files.
            # Do not replace a valid last-known-good backup with an empty snapshot.
            shutil.rmtree(backup_dir, ignore_errors=True)
            transaction_file.unlink(missing_ok=True)
            raise
        try:
            restore_project_update(snapshot, log)
            previous_version = str(snapshot.get("previous_version") or project_version(ROOT))
            promote_last_good_snapshot(
                snapshot, ROOT, SERVICE_DIR,
                previous_version=previous_version,
                installed_version=project_version(ROOT),
                attempted_version=str(snapshot.get("attempted_version") or manifest.get("version") or "unknown"),
                server_version=str(snapshot.get("server_version") or manifest.get("version") or "unknown"),
                attempt_id=str(snapshot.get("attempt_id") or ""),
                status="rolled_back",
                log=log,
            )
            transaction_file.unlink(missing_ok=True)
        except Exception as rollback_error:
            log.write(f"[{utc_now()}] CRITICAL: update rollback failed; backup retained at {backup_dir}: {rollback_error!r}\n")
            log.flush()
            raise RuntimeError(f"UPDATE_ROLLBACK_FAILED: update error={update_error!r}; rollback error={rollback_error!r}; backup={backup_dir}") from update_error
        raise


_MANAGER_INSTANCE_LOCK = None


def serve() -> int:
    global _MANAGER_INSTANCE_LOCK
    SERVICE_DIR.mkdir(parents=True, exist_ok=True)
    _MANAGER_INSTANCE_LOCK = acquire_single_instance_lock(manager_instance_lock_path())
    if _MANAGER_INSTANCE_LOCK is None:
        try:
            with (SERVICE_DIR / "service.log").open("a", encoding="utf-8", buffering=1) as duplicate_log:
                duplicate_log.write(
                    f"[{utc_now()}] [SYSTEM_EVENT] duplicate supervisor start rejected; "
                    f"pid={os.getpid()} existing instance retains the manager lock\n"
                )
        except OSError:
            pass
        return 0

    stop_file = SERVICE_DIR / "stop.request"
    restart_file = SERVICE_DIR / "restart.request"
    update_file = UPDATE_REQUEST
    rollback_file = ROLLBACK_REQUEST
    pid_file = SERVICE_DIR / "manager.pid"
    watchdog_stop_file = SERVICE_DIR / "watchdog.stop"
    watchdog_stop_file.unlink(missing_ok=True)
    state_file = SERVICE_DIR / "state.json"
    for log_name in ("service.log", "backend.log", "frontend.log", "watchdog.log"):
        rotate_log(SERVICE_DIR / log_name)
    manager_log = (SERVICE_DIR / "service.log").open("a", encoding="utf-8", buffering=1)
    backend_log = (SERVICE_DIR / "backend.log").open("a", encoding="utf-8", buffering=1)
    frontend_log = (SERVICE_DIR / "frontend.log").open("a", encoding="utf-8", buffering=1)
    pid_file.write_text(str(os.getpid()), encoding="ascii")
    base_env = os.environ.copy()
    base_env["ROSH_PROJECT_ROOT"] = str(ROOT)
    base_env["ROSH_SERVICE_DIR"] = str(SERVICE_DIR)
    base_env["PYTHONPATH"] = str(BACKEND)
    base_env.setdefault("PYTHONUTF8", "1")
    # Supervisor/watchdog are GUI-subsystem processes; Uvicorn must use
    # python.exe with CREATE_NO_WINDOW and redirected stdout/stderr log files.
    supervisor_python = _windowless_interpreter(Path(sys.executable))
    python = _console_interpreter(supervisor_python)
    node_exe = base_env.get("ROSH_NODE_EXE") or shutil.which("node") or shutil.which("node.exe")
    vite = FRONTEND / "node_modules" / "vite" / "bin" / "vite.js"
    if not node_exe or not vite.is_file() or not (FRONTEND / "dist" / "index.html").is_file():
        write_json(state_file, {"running": False, "error": "Не найдены Node.js или production-сборка frontend. Запусти УСТАНОВИТЬ.bat.", "updated_at": utc_now()})
        pid_file.unlink(missing_ok=True)
        manager_log.close(); backend_log.close(); frontend_log.close()
        return 2

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    watchdog_process = None
    crash_restarts: list[float] = []
    update_snapshot: dict | None = None
    update_version: str | None = None
    update_attempt_id: str = ""
    update_started_at: float | None = None
    try:
        # Ollama is an independently managed local service. GraphSieve only connects to it.

        while True:
            if recovery_enabled() and (watchdog_process is None or watchdog_process.poll() is not None):
                watchdog_process = start_watchdog(supervisor_python, base_env, manager_log)
            stop_file.unlink(missing_ok=True)
            restart_file.unlink(missing_ok=True)
            cfg = read_network()
            client_port = cfg["client_port"]
            api_port = cfg["api_port"]
            api_bind_host = "127.0.0.1"  # Never expose the API port directly to LAN clients.
            client_bind_host = "0.0.0.0" if cfg["lan_enabled"] else "127.0.0.1"
            addresses = local_addresses() if cfg["lan_enabled"] else []
            allowed = sorted(set(["localhost", "127.0.0.1", socket.gethostname(), *addresses]))
            env = base_env.copy()
            env.update({
                "ROSH_API_PORT": str(api_port),
                "ROSH_CLIENT_PORT": str(client_port),
                "ROSH_API_TARGET": f"http://127.0.0.1:{api_port}",
                "ROSH_ALLOWED_HOSTS": ",".join(allowed),
                "ROSH_PREVIEW_HOST": client_bind_host,
            })
            backend_cmd = [str(python), "-m", "uvicorn", "app.main:app", "--host", api_bind_host,
                           "--port", str(api_port), "--proxy-headers", "--forwarded-allow-ips", "127.0.0.1"]
            frontend_cmd = [str(node_exe), str(vite), "preview", "--host", client_bind_host, "--port", str(client_port), "--strictPort"]
            children: dict[str, subprocess.Popen] = {}
            manager_log.write(f"[{utc_now()}] [SYSTEM_EVENT] starting stack: client_host={client_bind_host} client={client_port} api_host={api_bind_host} api={api_port} lan={cfg['lan_enabled']}\n")
            manager_log.flush()
            try:
                children["backend"] = subprocess.Popen(backend_cmd, cwd=str(BACKEND), env=env,
                    stdin=subprocess.DEVNULL, stdout=backend_log, stderr=subprocess.STDOUT, creationflags=flags)
                children["frontend"] = subprocess.Popen(frontend_cmd, cwd=str(FRONTEND), env=env,
                    stdin=subprocess.DEVNULL, stdout=frontend_log, stderr=subprocess.STDOUT, creationflags=flags)
                stack_ready, startup_error = wait_for_stack_ready(api_port, client_port, children)
                if not stack_ready:
                    manager_log.write(f"[{utc_now()}] [SYSTEM_EVENT] startup health check failed: {startup_error}\n")
                    manager_log.flush()
                    stop_child(children.get("frontend"), "frontend", manager_log)
                    stop_child(children.get("backend"), "backend", manager_log)
                    if update_snapshot is not None:
                        restore_project_update(update_snapshot, manager_log)
                        previous_version = str(update_snapshot.get("previous_version") or project_version(ROOT))
                        promote_last_good_snapshot(
                            update_snapshot, ROOT, SERVICE_DIR,
                            previous_version=previous_version,
                            installed_version=project_version(ROOT),
                            attempted_version=update_version or "unknown",
                            server_version=str(update_snapshot.get("server_version") or update_version or "unknown"),
                            attempt_id=update_attempt_id, status="rolled_back", log=manager_log,
                        )
                        (SERVICE_DIR / "update-transaction.json").unlink(missing_ok=True)
                        write_json(SERVICE_DIR / "update-result.json", {
                            "status": "rolled_back", "version": update_version or "unknown",
                            "installed_version": project_version(ROOT), "previous_version": previous_version,
                            "attempted_version": update_version or "unknown", "server_version": update_version or "unknown",
                            "attempt_id": update_attempt_id, "rollback_completed": True,
                            "message": str(startup_error)[:1000],
                            "error_log": update_log_tail(SERVICE_DIR / "service.log", 120),
                            "completed_at": utc_now(),
                        })
                        if update_attempt_id:
                            try:
                                write_update_progress(SERVICE_DIR, {
                                    "attempt_id": update_attempt_id,
                                    "status": "rolled_back",
                                    "phase": "rollback_completed",
                                    "phase_label": "Предыдущая версия восстановлена",
                                    "message": f"Обновление не прошло запуск. Восстановлена версия {previous_version}.",
                                    "progress_percent": 100,
                                })
                            except Exception:
                                manager_log.write(f"[{utc_now()}] [WARNING] could not write terminal rollback progress\n")
                        update_snapshot = None
                        update_version = None
                        update_attempt_id = ""
                        update_started_at = None
                        write_json(state_file, {"running": False, "update_error": startup_error,
                                                "updated_at": utc_now(), "recovered_previous_version": True})
                        manager_log.write(f"[{utc_now()}] [SYSTEM_EVENT] update rolled back; starting previous version\n")
                        manager_log.flush()
                        continue
                    write_json(state_file, {"running": False, "error": startup_error, "updated_at": utc_now()})
                    break
                if update_snapshot is not None:
                    manager_log.write(f"[{utc_now()}] update {update_version or 'unknown'} passed startup health checks; handing off to the updated supervisor\n")
                    manager_log.flush()
                    # The currently running Python interpreter has the OLD service.py loaded in
                    # memory. Stop the old watchdog and children, then let a separate process wait
                    # for this PID to exit and launch the new service.py from disk. The rollback
                    # snapshot stays intact until that new supervisor reports healthy.
                    watchdog_stop_file.write_text("updater handoff", encoding="utf-8")
                    if watchdog_process is not None:
                        stop_child(watchdog_process, "watchdog", manager_log)
                        (SERVICE_DIR / "watchdog.pid").unlink(missing_ok=True)
                        watchdog_process = None
                    stop_child(children.get("frontend"), "frontend", manager_log)
                    stop_child(children.get("backend"), "backend", manager_log)
                    try:
                        helper_pid = start_update_handoff(update_snapshot, update_version or "unknown", manager_log, update_attempt_id, update_started_at)
                    except Exception as handoff_error:
                        manager_log.write(f"[{utc_now()}] update handoff could not start; rolling back: {handoff_error!r}\n")
                        manager_log.flush()
                        restore_project_update(update_snapshot, manager_log)
                        previous_version = str(update_snapshot.get("previous_version") or project_version(ROOT))
                        promote_last_good_snapshot(
                            update_snapshot, ROOT, SERVICE_DIR,
                            previous_version=previous_version,
                            installed_version=project_version(ROOT),
                            attempted_version=update_version or "unknown",
                            server_version=str(update_snapshot.get("server_version") or update_version or "unknown"),
                            attempt_id=update_attempt_id, status="rolled_back", log=manager_log,
                        )
                        (SERVICE_DIR / "update-transaction.json").unlink(missing_ok=True)
                        write_json(SERVICE_DIR / "update-result.json", {
                            "status": "rolled_back", "version": update_version or "unknown",
                            "installed_version": project_version(ROOT), "previous_version": previous_version,
                            "attempted_version": update_version or "unknown", "server_version": update_version or "unknown",
                            "attempt_id": update_attempt_id, "rollback_completed": True,
                            "message": str(handoff_error)[:1000],
                            "error_log": update_log_tail(SERVICE_DIR / "service.log", 120),
                            "completed_at": utc_now(),
                        })
                        if update_attempt_id:
                            try:
                                write_update_progress(SERVICE_DIR, {
                                    "attempt_id": update_attempt_id,
                                    "status": "rolled_back",
                                    "phase": "rollback_completed",
                                    "phase_label": "Предыдущая версия восстановлена",
                                    "message": f"Не удалось передать управление updater’у: {handoff_error}. Предыдущая версия восстановлена.",
                                    "progress_percent": 100,
                                })
                            except Exception:
                                manager_log.write(f"[{utc_now()}] [WARNING] could not persist update handoff failure progress\n")
                        update_snapshot = None
                        update_version = None
                        update_attempt_id = ""
                        update_started_at = None
                        write_json(state_file, {"running": False, "error": f"Не удалось перезапустить обновлённый диспетчер: {handoff_error}", "updated_at": utc_now(), "recovered_previous_version": True})
                        continue
                    write_json(state_file, {"running": False, "updating": True, "update_version": update_version,
                                            "handoff_pid": helper_pid, "updated_at": utc_now()})
                    manager_log.write(f"[{utc_now()}] [SYSTEM_EVENT] old supervisor exiting; handoff pid={helper_pid} owns relaunch and rollback\n")
                    manager_log.flush()
                    break
                state = {
                    "running": True, "manager_pid": os.getpid(),
                    "backend_pid": children["backend"].pid, "frontend_pid": children["frontend"].pid,
                    "ollama_pid": None,
                    "started_at": utc_now(), "updated_at": utc_now(), "lan_enabled": cfg["lan_enabled"],
                    "stopping": False, "restart_requested": False,
                    "client_port": client_port, "api_port": api_port,
                    "urls": {"admin": f"http://127.0.0.1:{client_port}",
                             "lan": [f"http://{ip}:{client_port}" for ip in addresses]},
                }
                write_json(state_file, state)
                should_restart = False
                should_update = False
                should_rollback = False
                failure = None
                while True:
                    if stop_file.exists():
                        watchdog_stop_file.write_text("intentional shutdown", encoding="ascii")
                        manager_log.write(f"[{utc_now()}] [SYSTEM_EVENT] stop request received\n")
                        state["stopping"] = True
                        state["updated_at"] = utc_now()
                        write_json(state_file, state)
                        break
                    if restart_file.exists() or update_file.exists() or rollback_file.exists():
                        should_rollback = rollback_file.exists()
                        should_update = update_file.exists() and not should_rollback
                        if should_update:
                            try:
                                update_result = json.loads((SERVICE_DIR / "update-result.json").read_text(encoding="utf-8"))
                                update_attempt_id = str(update_result.get("attempt_id") or "")
                            except Exception:
                                update_attempt_id = ""
                            progress_state = read_update_progress(SERVICE_DIR) or {}
                            if progress_state.get("attempt_id") == update_attempt_id:
                                status_bridge = _start_update_status_server(progress_state, manager_log)
                                if status_bridge is None:
                                    # Never take the application offline if the independent
                                    # browser progress channel failed to start. The user can
                                    # retry while the current version remains fully available.
                                    message = "Не удалось запустить независимый WebSocket-канал обновления. Старые службы оставлены работать; повтори обновление позже."
                                    now = utc_now()
                                    write_json(SERVICE_DIR / "update-result.json", {
                                        "status": "failed",
                                        "version": progress_state.get("version", "unknown"),
                                        "attempt_id": update_attempt_id,
                                        "message": message,
                                        "completed_at": time.time(),
                                    })
                                    write_update_progress(SERVICE_DIR, {
                                        "attempt_id": update_attempt_id,
                                        "status": "failed",
                                        "phase": "status_channel_failed",
                                        "phase_label": "Не удалось запустить канал обновления",
                                        "message": message,
                                        "detail": "Backend и frontend не останавливались.",
                                    })
                                    update_file.unlink(missing_ok=True)
                                    manager_log.write(f"[{now}] [ERROR] update aborted before service shutdown because updater WebSocket is unavailable\n")
                                    manager_log.flush()
                                    continue
                                _write_update_phase(
                                    update_attempt_id,
                                    "stop_services",
                                    "Остановка служб",
                                    "Останавливаю старые backend и frontend перед установкой…",
                                    1,
                                )
                        update_started_at = None
                        manager_log.write(f"[{utc_now()}] [SYSTEM_EVENT] {'user-approved rollback' if should_rollback else 'update' if should_update else 'restart'} request received\n")
                        state["stopping"] = True
                        state["restart_requested"] = True
                        state["updating"] = should_update or should_rollback
                        state["rollback_requested"] = should_rollback
                        state["updated_at"] = utc_now()
                        write_json(state_file, state)
                        should_restart = True
                        break
                    dead = [(name, proc.returncode) for name, proc in children.items() if proc.poll() is not None]
                    if dead:
                        failure = f"Child process exited unexpectedly: {dead}"
                        manager_log.write(f"[{utc_now()}] {failure}\n")
                        break
                    state["updated_at"] = utc_now()
                    write_json(state_file, state)
                    time.sleep(0.7)
                # The supervisor owns both child processes. The API only writes a control
                # marker and returns its HTTP response; after a short grace period the manager
                # closes Vite and Uvicorn itself. This avoids self-signalling Uvicorn, which can
                # leave the detached stack orphaned on some Windows/PowerShell combinations.
                if stop_file.exists() or restart_file.exists() or update_file.exists() or rollback_file.exists():
                    time.sleep(1.8)  # Let the API response reach the browser and pending DB commits settle.
                stop_child(children.get("frontend"), "frontend", manager_log)
                stop_child(children.get("backend"), "backend", manager_log)
                if should_restart and update_file.exists():
                    # Start timing after both previous application processes have stopped.
                    update_started_at = time.time()
                if failure:
                    if recovery_enabled():
                        now = time.time()
                        crash_restarts = [value for value in crash_restarts if now - value < 3600]
                        if len(crash_restarts) < 5:
                            crash_restarts.append(now)
                            manager_log.write(f"[{utc_now()}] [WARNING] child crash detected; restarting stack ({len(crash_restarts)}/5 per hour): {failure}\n")
                            manager_log.flush()
                            state.update({"running": False, "recovering": True, "error": failure, "updated_at": utc_now()})
                            write_json(state_file, state)
                            time.sleep(min(15, 2 ** len(crash_restarts)))
                            continue
                        watchdog_stop_file.write_text("restart limit reached", encoding="ascii")
                        manager_log.write(f"[{utc_now()}] [CRITICAL] restart limit reached; automatic recovery stopped to prevent crash loop\n")
                        manager_log.flush()
                    state.update({"running": False, "error": failure, "stopped_at": utc_now(), "updated_at": utc_now()})
                    write_json(state_file, state)
                    break
                if should_restart:
                    restart_file.unlink(missing_ok=True)
                    stop_file.unlink(missing_ok=True)
                    if should_rollback:
                        try:
                            marker = json.loads(rollback_file.read_text(encoding="utf-8"))
                            snapshot, recovery = load_last_good_snapshot(ROOT)
                            expected_restore = str(recovery.get("previous_version") or "")
                            expected_installed = str(recovery.get("installed_version") or "")
                            if str(marker.get("restore_version") or "") != expected_restore:
                                raise RuntimeError("Запрошенная версия отката не совпадает с сохранённой резервной копией.")
                            if project_version(ROOT) != expected_installed:
                                raise RuntimeError("Установленная версия изменилась после показа предложения отката. Обнови страницу и проверь состояние.")
                            watchdog_stop_file.write_text("user-approved rollback handoff", encoding="utf-8")
                            if watchdog_process is not None:
                                stop_child(watchdog_process, "watchdog", manager_log)
                                (SERVICE_DIR / "watchdog.pid").unlink(missing_ok=True)
                                watchdog_process = None
                            helper_pid = start_rollback_handoff(snapshot, recovery, manager_log, marker)
                            rollback_file.unlink(missing_ok=True)
                            write_json(state_file, {
                                "running": False, "updating": True, "rollback": True,
                                "restore_version": expected_restore, "handoff_pid": helper_pid,
                                "updated_at": utc_now(),
                            })
                            manager_log.write(f"[{utc_now()}] [SYSTEM_EVENT] rollback handoff pid={helper_pid}; restoring version {expected_restore}\n")
                            manager_log.flush()
                            break
                        except Exception as rollback_request_error:
                            rollback_file.unlink(missing_ok=True)
                            manager_log.write(f"[{utc_now()}] [ERROR] user-approved rollback could not start: {rollback_request_error!r}\n")
                            manager_log.flush()
                            write_json(SERVICE_DIR / "update-result.json", {
                                "status": "failed",
                                "version": str(project_version(ROOT)),
                                "installed_version": str(project_version(ROOT)),
                                "message": str(rollback_request_error)[:1000],
                                "completed_at": utc_now(),
                                "error_log": update_log_tail(SERVICE_DIR / "service.log", 120),
                            })
                            continue
                    if should_update:
                        try:
                            manifest = json.loads(UPDATE_MANIFEST.read_text(encoding="utf-8"))
                            update_version = str(manifest.get("version") or "unknown")
                            update_snapshot = apply_project_update(manifest, manager_log)
                            update_file.unlink(missing_ok=True)
                            UPDATE_MANIFEST.unlink(missing_ok=True)
                        except Exception as exc:
                            rollback_failed = str(exc).startswith("UPDATE_ROLLBACK_FAILED:")
                            manager_log.write(f"[{utc_now()}] update failed; rollback_failed={rollback_failed}: {exc!r}\n")
                            manager_log.flush()
                            previous_version = str(read_recovery_json(SERVICE_DIR / "update-state.json", {}).get("previous_version") or project_version(ROOT))
                            installed_after_failure = project_version(ROOT)
                            failure_status = "failed" if rollback_failed else "rolled_back"
                            rollback_backup = (
                                str(exc).split("backup=", 1)[1].strip()
                                if rollback_failed and "backup=" in str(exc) else ""
                            )
                            write_json(SERVICE_DIR / "update-result.json", {
                                "status": failure_status,
                                "version": update_version or "unknown",
                                "installed_version": installed_after_failure,
                                "previous_version": previous_version,
                                "attempted_version": update_version or "unknown",
                                "server_version": update_version or "unknown",
                                "attempt_id": update_attempt_id,
                                "rollback_completed": not rollback_failed,
                                "rollback_backup": rollback_backup,
                                "message": str(exc)[:1000],
                                "error_log": update_log_tail(SERVICE_DIR / "service.log", 120),
                                "completed_at": utc_now(),
                            })
                            if update_attempt_id:
                                try:
                                    write_update_progress(SERVICE_DIR, {
                                        "attempt_id": update_attempt_id,
                                        "status": "failed" if rollback_failed else "rolled_back",
                                        "phase": "rollback_failed" if rollback_failed else "rollback_completed",
                                        "phase_label": "Откат не завершён" if rollback_failed else "Предыдущая версия восстановлена",
                                        "message": str(exc)[:1000],
                                        "progress_percent": None if rollback_failed else 100,
                                        "detail": str(rollback_backup or ""),
                                    })
                                except Exception:
                                    manager_log.write(f"[{utc_now()}] [WARNING] could not write terminal update failure progress\n")
                            write_json(SERVICE_DIR / "update-state.json", {
                                **(read_recovery_json(SERVICE_DIR / "update-state.json", {}) or {}),
                                "installed_version": installed_after_failure,
                                "server_version": update_version or "unknown",
                                "last_checked_server_version": update_version or "unknown",
                                "last_update_status": failure_status,
                                "rollback_pending": False,
                            })
                            update_file.unlink(missing_ok=True)
                            UPDATE_MANIFEST.unlink(missing_ok=True)
                            update_snapshot = None
                            update_version = None
                            if rollback_failed:
                                watchdog_stop_file.write_text("update rollback failed", encoding="utf-8")
                                if watchdog_process is not None:
                                    stop_child(watchdog_process, "watchdog", manager_log)
                                    (SERVICE_DIR / "watchdog.pid").unlink(missing_ok=True)
                                    watchdog_process = None
                            write_json(state_file, {"running": False, "error": f"Обновление не установлено: {exc}",
                                                    "updated_at": utc_now(), "recovered_previous_version": not rollback_failed,
                                                    "critical": rollback_failed})
                            if rollback_failed:
                                manager_log.write(f"[{utc_now()}] CRITICAL: supervisor will remain stopped; inspect rollback backup path in service.log\n")
                                manager_log.flush()
                                break
                            time.sleep(1.0)
                            continue
                    manager_log.write(f"[{utc_now()}] [SYSTEM_EVENT] restarting service stack\n")
                    manager_log.flush()
                    time.sleep(1.0)
                    continue
                state.update({"running": False, "stopped_at": utc_now(), "updated_at": utc_now()})
                write_json(state_file, state)
                break
            except Exception as exc:
                manager_log.write(f"[{utc_now()}] stack error: {exc!r}\n")
                manager_log.flush()
                for name, proc in locals().get("children", {}).items():
                    stop_child(proc, name, manager_log)
                if update_snapshot is not None:
                    try:
                        restore_project_update(update_snapshot, manager_log)
                        previous_version = str(update_snapshot.get("previous_version") or project_version(ROOT))
                        promote_last_good_snapshot(
                            update_snapshot, ROOT, SERVICE_DIR,
                            previous_version=previous_version,
                            installed_version=project_version(ROOT),
                            attempted_version=update_version or "unknown",
                            server_version=str(update_snapshot.get("server_version") or update_version or "unknown"),
                            attempt_id=update_attempt_id, status="rolled_back", log=manager_log,
                        )
                        (SERVICE_DIR / "update-transaction.json").unlink(missing_ok=True)
                        write_json(SERVICE_DIR / "update-result.json", {
                            "status": "rolled_back", "version": update_version or "unknown",
                            "installed_version": project_version(ROOT), "previous_version": previous_version,
                            "attempted_version": update_version or "unknown", "server_version": update_version or "unknown",
                            "attempt_id": update_attempt_id, "message": str(exc)[:1000],
                            "error_log": update_log_tail(SERVICE_DIR / "service.log", 120),
                            "completed_at": utc_now(),
                        })
                        update_snapshot = None
                        update_version = None
                        update_attempt_id = ""
                        update_started_at = None
                        write_json(state_file, {"running": False, "error": str(exc), "updated_at": utc_now(), "recovered_previous_version": True})
                        manager_log.write(f"[{utc_now()}] update startup exception rolled back; restarting previous version\n")
                        manager_log.flush()
                        time.sleep(1.0)
                        continue
                    except Exception as rollback_error:
                        manager_log.write(f"[{utc_now()}] CRITICAL: rollback after startup exception failed: {rollback_error!r}\n")
                        manager_log.flush()
                        watchdog_stop_file.write_text("update rollback failed", encoding="utf-8")
                        if watchdog_process is not None:
                            stop_child(watchdog_process, "watchdog", manager_log)
                            (SERVICE_DIR / "watchdog.pid").unlink(missing_ok=True)
                            watchdog_process = None
                        write_json(state_file, {"running": False, "error": str(exc), "rollback_error": str(rollback_error),
                                                "rollback_backup": update_snapshot.get("backup_dir"), "updated_at": utc_now(),
                                                "recovered_previous_version": False, "critical": True})
                        break
                write_json(state_file, {"running": False, "error": str(exc), "updated_at": utc_now()})
                break
    finally:
        if watchdog_process is not None and watchdog_process.poll() is None:
            if stop_file.exists() or UPDATE_REQUEST.exists() or ROLLBACK_REQUEST.exists() or watchdog_stop_file.exists():
                stop_child(watchdog_process, "watchdog", manager_log)
                (SERVICE_DIR / "watchdog.pid").unlink(missing_ok=True)
        pid_file.unlink(missing_ok=True)
        state = {}
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except Exception:
            pass
        state.update({"running": False, "updated_at": utc_now()})
        write_json(state_file, state)
        manager_log.write(f"[{utc_now()}] [SYSTEM_EVENT] GraphSieve supervisor stopped\n")
        manager_log.flush()
        backend_log.close(); frontend_log.close()
        manager_log.close()
    return 0


if __name__ == "__main__":
    command = sys.argv[1].lower() if len(sys.argv) > 1 else "serve"
    if command == "serve":
        raise SystemExit(serve())
    if command == "health":
        raise SystemExit(0 if health_ok("http://127.0.0.1:8000/api/auth/status") else 1)
    raise SystemExit("Usage: service.py [serve|health]")
