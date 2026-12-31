# SPDX-License-Identifier: GPL-3.0-only
"""Shared, durable metadata and last-known-good snapshot management.

The snapshot contains application files, the production frontend build and a
Python package freeze. It deliberately excludes .runtime, databases, catalogs,
media originals, node_modules and the active virtual environment.
"""
from __future__ import annotations

import json
import math
import re
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
BACKUP_NAME = "last-known-good"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def version_tuple(value: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?\s*", str(value or ""))
    if not match:
        raise ValueError(f"Некорректный номер версии: {value!r}")
    return tuple(int(part or 0) for part in match.groups())


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return default


def write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".{time.time_ns()}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        for attempt in range(5):
            try:
                temporary.replace(path)
                return
            except PermissionError:
                if attempt >= 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        temporary.unlink(missing_ok=True)


def project_version(root: Path) -> str:
    payload = read_json(root / "version.json", {})
    return str(payload.get("version") or "unknown") if isinstance(payload, dict) else "unknown"


def update_paths(root: Path) -> tuple[Path, Path, Path]:
    updates = (root / ".runtime" / "updates").resolve()
    service = (root / ".runtime" / "service").resolve()
    return updates, service / "update-state.json", updates / BACKUP_NAME


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except (OSError, ValueError):
        return False


def append_log(log, message: str) -> None:
    # Diagnostics must never turn a successfully committed backup into a failed
    # transaction. The main supervisor/handoff log remains the primary record.
    if log is not None:
        try:
            log.write(f"[{utc_now()}] [UPDATE-RECOVERY] {message}\n")
            log.flush()
        except (OSError, ValueError):
            pass


def promote_last_good_snapshot(
    snapshot: dict,
    root: Path,
    service_dir: Path,
    *,
    previous_version: str,
    installed_version: str,
    attempted_version: str,
    server_version: str,
    attempt_id: str = "",
    status: str = "completed",
    log=None,
) -> dict:
    """Atomically replace the single durable rollback snapshot after validation."""
    root = root.resolve()
    updates_root = (root / ".runtime" / "updates").resolve()
    updates_root.mkdir(parents=True, exist_ok=True)
    source = Path(str(snapshot.get("backup_dir") or "")).resolve()
    if not _inside(source, updates_root) or source == updates_root or not source.is_dir():
        raise RuntimeError("Временный rollback-снимок отсутствует или находится вне .runtime/updates.")
    backed_up = snapshot.get("backed_up") or []
    if not isinstance(backed_up, list):
        raise RuntimeError("Список файлов резервной копии имеет некорректный формат.")
    for relative in backed_up:
        relative_path = Path(str(relative))
        if relative_path.is_absolute() or ".." in relative_path.parts:
            raise RuntimeError(f"Небезопасный путь в резервной копии: {relative}")
        stored_file = (source / "files" / relative_path).resolve()
        if not _inside(stored_file, source / "files") or not stored_file.is_file():
            raise FileNotFoundError(f"В резервной копии отсутствует файл: {relative}")
    if snapshot.get("dist_existed") is True and not snapshot.get("dist_backed_up"):
        raise FileNotFoundError("До обновления существовал frontend/dist, но его резервная копия не отмечена.")
    if snapshot.get("dist_backed_up") and not (source / "frontend-dist" / "index.html").is_file():
        raise FileNotFoundError("В резервной копии отсутствует production-сборка frontend/dist.")
    if snapshot.get("python_dependencies_touched"):
        freeze_file = Path(str(snapshot.get("python_freeze_file") or "")).resolve()
        if not _inside(freeze_file, source) or not freeze_file.is_file():
            raise FileNotFoundError("В резервной копии отсутствует полный список Python-зависимостей.")
    stable = updates_root / BACKUP_NAME
    # Recover the previous directory if power loss happened between the two
    # Windows-safe renames used to replace a non-empty last-known-good folder.
    if not stable.exists():
        interrupted = sorted(
            updates_root.glob(f".{BACKUP_NAME}-previous-*"),
            key=lambda item: item.stat().st_mtime if item.is_dir() else 0,
            reverse=True,
        )
        if interrupted and interrupted[0].is_dir():
            interrupted[0].replace(stable)
    staging = updates_root / f".{BACKUP_NAME}-{time.time_ns()}.tmp"
    previous_stable = updates_root / f".{BACKUP_NAME}-previous-{time.time_ns()}"
    try:
        shutil.copytree(source, staging)
        staged_snapshot = dict(snapshot)
        staged_snapshot["backup_dir"] = str(staging)
        freeze_file = snapshot.get("python_freeze_file")
        if freeze_file:
            old_freeze = Path(str(freeze_file)).resolve()
            if _inside(old_freeze, source):
                relative_freeze = old_freeze.relative_to(source)
                new_freeze = staging / relative_freeze
                if not new_freeze.is_file():
                    raise FileNotFoundError(f"В снимке отсутствует список Python-пакетов: {relative_freeze}")
                staged_snapshot["python_freeze_file"] = str(new_freeze)
        write_json_atomic(staging / "snapshot.json", staged_snapshot)
        recovery = {
            "schema_version": SCHEMA_VERSION,
            "created_at": utc_now(),
            "previous_version": str(previous_version or "unknown"),
            "installed_version": str(installed_version or "unknown"),
            "attempted_version": str(attempted_version or "unknown"),
            "server_version": str(server_version or attempted_version or "unknown"),
            "attempt_id": str(attempt_id or ""),
            "status": status,
            "snapshot": "snapshot.json",
            "scope": ["application_files", "frontend_dist", "python_dependencies"],
            "excluded": [".runtime", "database", "media_originals", "catalogs", "user_data"],
        }
        write_json_atomic(staging / "recovery.json", recovery)

        if stable.exists():
            stable.replace(previous_stable)
        try:
            staging.replace(stable)
        except Exception:
            if previous_stable.exists() and not stable.exists():
                previous_stable.replace(stable)
            raise

        final_snapshot = dict(snapshot)
        final_snapshot["backup_dir"] = str(stable)
        freeze_file = staged_snapshot.get("python_freeze_file")
        if freeze_file:
            try:
                final_snapshot["python_freeze_file"] = str(stable / Path(freeze_file).relative_to(staging))
            except ValueError:
                final_snapshot["python_freeze_file"] = str(stable / Path(freeze_file).name)
        write_json_atomic(stable / "snapshot.json", final_snapshot)
        write_json_atomic(stable / "recovery.json", recovery)

        # Keep both the source snapshot and previous durable backup until all
        # metadata is committed. A failed state write must not consume the only
        # rollback copy before the updater has a chance to restore the project.
        state_path = service_dir / "update-state.json"
        current_state = read_json(state_path, {})
        if not isinstance(current_state, dict):
            current_state = {}
        current_state.update({
            "schema_version": SCHEMA_VERSION,
            "installed_version": str(installed_version or "unknown"),
            "previous_version": str(previous_version or "unknown"),
            "attempted_version": str(attempted_version or "unknown"),
            "server_version": str(server_version or attempted_version or "unknown"),
            "last_checked_server_version": str(server_version or attempted_version or "unknown"),
            "last_successful_update_version": str(installed_version or "unknown") if status == "completed" else current_state.get("last_successful_update_version"),
            "last_successful_update_at": utc_now() if status == "completed" else current_state.get("last_successful_update_at"),
            "rollback_backup_version": str(previous_version or "unknown"),
            "rollback_backup_path": str(stable),
            "last_attempt_id": str(attempt_id or ""),
            "last_update_status": status,
            "rollback_offer": None,
        })
        if status == "completed":
            current_state["dismissed_server_rollback_version"] = ""
        write_json_atomic(state_path, current_state)

        # The new backup and its metadata are durable now. Only at this point may
        # the previous backup and temporary pre-update snapshot be removed.
        if previous_stable.exists():
            shutil.rmtree(previous_stable, ignore_errors=True)
        for older_previous in updates_root.glob(f".{BACKUP_NAME}-previous-*"):
            if older_previous.is_dir():
                shutil.rmtree(older_previous, ignore_errors=True)
        if source != stable and source.exists():
            shutil.rmtree(source, ignore_errors=True)
        for old_attempt in updates_root.glob("rollback-*"):
            if old_attempt.is_dir() and old_attempt.resolve() != stable.resolve():
                shutil.rmtree(old_attempt, ignore_errors=True)

        append_log(log, f"last-known-good snapshot committed: previous={previous_version}; installed={installed_version}; status={status}")
        return {"backup_dir": str(stable), "recovery": recovery, "snapshot": final_snapshot}
    except Exception:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        # If the new stable directory was already installed but metadata could
        # not be committed, restore the previous stable directory first.
        if previous_stable.exists():
            if stable.exists():
                failed_new = updates_root / f".{BACKUP_NAME}-failed-{time.time_ns()}"
                try:
                    stable.replace(failed_new)
                    previous_stable.replace(stable)
                    shutil.rmtree(failed_new, ignore_errors=True)
                except OSError:
                    # Preserve both directories for load_last_good_snapshot recovery.
                    pass
            elif not stable.exists():
                previous_stable.replace(stable)
        elif source != stable and source.exists() and stable.exists():
            failed_new = updates_root / f".{BACKUP_NAME}-failed-{time.time_ns()}"
            try:
                stable.replace(failed_new)
                shutil.rmtree(failed_new, ignore_errors=True)
            except OSError:
                pass
        raise


def load_last_good_snapshot(root: Path) -> tuple[dict, dict]:
    updates_root, _, stable = update_paths(root.resolve())
    candidates = [stable]
    candidates.extend(sorted(
        updates_root.glob(f".{BACKUP_NAME}-previous-*"),
        key=lambda item: item.stat().st_mtime if item.is_dir() else 0,
        reverse=True,
    ))
    errors: list[str] = []
    for candidate in candidates:
        if not candidate.is_dir() or not _inside(candidate, updates_root):
            continue
        recovery = read_json(candidate / "recovery.json")
        snapshot = read_json(candidate / "snapshot.json")
        if not isinstance(recovery, dict) or int(recovery.get("schema_version") or 0) != SCHEMA_VERSION:
            errors.append(f"{candidate.name}: recovery metadata is missing or unsupported")
            continue
        if not isinstance(snapshot, dict):
            errors.append(f"{candidate.name}: snapshot metadata is missing")
            continue
        recorded_backup = Path(str(snapshot.get("backup_dir") or "")).resolve()
        # If power failed after the old stable directory was renamed but before
        # the new staged directory took its place, its metadata still references
        # the canonical path. Rebind only this known atomic-rename recovery case.
        if recorded_backup != candidate.resolve():
            interrupted_staging_path = (
                candidate == stable
                and _inside(recorded_backup, updates_root)
                and recorded_backup.name.startswith(f".{BACKUP_NAME}-")
                and recorded_backup.suffix == ".tmp"
            )
            renamed_previous_path = candidate != stable and recorded_backup == stable.resolve()
            if interrupted_staging_path or renamed_previous_path:
                snapshot["backup_dir"] = str(candidate.resolve())
                freeze_file = snapshot.get("python_freeze_file")
                if freeze_file:
                    try:
                        relative = Path(str(freeze_file)).resolve().relative_to(recorded_backup)
                        snapshot["python_freeze_file"] = str(candidate / relative)
                    except (OSError, ValueError):
                        pass
            else:
                errors.append(f"{candidate.name}: snapshot path does not match the backup directory")
                continue
        if not isinstance(snapshot.get("backed_up"), list) or not isinstance(snapshot.get("created"), list):
            errors.append(f"{candidate.name}: snapshot file lists are invalid")
            continue
        try:
            for relative in snapshot.get("backed_up", []):
                relative_path = Path(str(relative))
                if relative_path.is_absolute() or ".." in relative_path.parts:
                    raise RuntimeError(f"unsafe backup path: {relative}")
                stored_file = (candidate / "files" / relative_path).resolve()
                if not _inside(stored_file, candidate / "files") or not stored_file.is_file():
                    raise FileNotFoundError(f"missing backup file: {relative}")
            if snapshot.get("dist_existed") is True and not snapshot.get("dist_backed_up"):
                raise FileNotFoundError("pre-update frontend/dist existed but was not backed up")
            if snapshot.get("dist_backed_up") and not (candidate / "frontend-dist" / "index.html").is_file():
                raise FileNotFoundError("missing frontend/dist/index.html")
            if snapshot.get("python_dependencies_touched"):
                freeze_file = Path(str(snapshot.get("python_freeze_file") or "")).resolve()
                if not _inside(freeze_file, candidate) or not freeze_file.is_file():
                    raise FileNotFoundError("missing Python dependency freeze file")
        except (OSError, RuntimeError, ValueError) as exc:
            errors.append(f"{candidate.name}: incomplete snapshot: {exc}")
            continue
        missing = [key for key in ("previous_version", "installed_version", "attempted_version") if not recovery.get(key)]
        if missing:
            errors.append(f"{candidate.name}: recovery metadata misses {', '.join(missing)}")
            continue
        return snapshot, recovery
    detail = "; ".join(errors[-3:])
    raise FileNotFoundError("Сохранённая рабочая версия отсутствует или повреждена." + (f" Детали: {detail}" if detail else ""))


def detect_server_rollback(
    root: Path,
    *,
    installed_version: str,
    server_version: str,
    dismissed_server_version: str = "",
) -> dict | None:
    """Offer restoration only when GitHub has returned exactly to the saved predecessor."""
    try:
        if version_tuple(server_version) >= version_tuple(installed_version):
            return None
        snapshot, recovery = load_last_good_snapshot(root)
        previous = str(recovery.get("previous_version") or "")
        updated_to = str(recovery.get("installed_version") or "")
        if (version_tuple(previous) != version_tuple(server_version)
                or version_tuple(updated_to) != version_tuple(installed_version)
                or version_tuple(server_version) >= version_tuple(updated_to)
                or server_version == dismissed_server_version):
            return None
        return {
            "server_version": server_version,
            "installed_version": installed_version,
            "restore_version": previous,
            "attempted_version": str(recovery.get("attempted_version") or updated_to),
            "attempt_id": str(recovery.get("attempt_id") or ""),
            "backup_created_at": recovery.get("created_at"),
            "backup_available": bool(Path(snapshot["backup_dir"]).is_dir()),
            "safe_scope": "Будут восстановлены только файлы GraphSieve, frontend/dist и Python-зависимости. База данных, каталоги и оригиналы медиа не изменяются.",
        }
    except (OSError, ValueError, RuntimeError, TypeError):
        return None


def tail_log(path: Path, limit: int = 100) -> list[str]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-max(1, min(200, int(limit))):]
    except OSError:
        return []
    cleaned = []
    for line in lines:
        line = re.sub(
            r"(?i)(authorization|access[_-]?token|refresh[_-]?token|password|secret|api[_-]?key)\s*[:=]\s*[^\s,;]+",
            r"\1=[REDACTED]",
            line,
        )
        line = re.sub(r"(https?://[^\s?]+)\?[^\s]+", r"\1?[REDACTED]", line)
        cleaned.append(line[:2000])
    return cleaned
