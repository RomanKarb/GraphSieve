# SPDX-License-Identifier: GPL-3.0-only
"""Throttled, pausable full-disk media discovery. It indexes paths only; originals are never changed."""
from __future__ import annotations
import ctypes
import os
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Iterable
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from app.core.config import settings
from app.db.database import SessionLocal
from app.db.models import Catalog, MediaFile, Job, HashJob, Group, GroupFile
from app.workers.hash_worker import hash_worker
from app.services.metadata import IMAGE_EXT, VIDEO_EXT, AUDIO_EXT, media_type_for_extension
from app.workers.processor import processor

MEDIA_EXT = IMAGE_EXT | VIDEO_EXT | AUDIO_EXT
SKIP_DIRS = {
    "$recycle.bin", "system volume information", "windows", "program files", "program files (x86)",
    "programdata", "recovery", "perflogs", "appdata", "node_modules", ".git", ".venv",
    "__pycache__", ".runtime", "$windows.~bt", "$windows.~ws", "msocache",
}


def discover_roots(include_removable: bool = True) -> list[str]:
    roots: set[str] = set()
    if os.name == "nt":
        try:
            get_drive_type = ctypes.windll.kernel32.GetDriveTypeW
            for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
                root = f"{letter}:\\"
                if not os.path.exists(root):
                    continue
                drive_type = int(get_drive_type(root))  # 2 removable, 3 fixed
                if drive_type == 3 or (include_removable and drive_type == 2):
                    roots.add(root)
        except Exception:
            for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
                root = f"{letter}:\\"
                if os.path.isdir(root):
                    roots.add(root)
    else:
        try:
            import psutil
            for part in psutil.disk_partitions(all=False):
                mount = part.mountpoint
                fs = (part.fstype or "").lower()
                if not mount or fs in {"", "squashfs", "overlay", "tmpfs", "proc", "sysfs", "devtmpfs"}:
                    continue
                if part.device.startswith(("/dev/loop", "//", "\\\\")):
                    continue
                roots.add(mount)
        except Exception:
            roots.add(str(Path.home().anchor or "/"))
    return sorted(roots, key=lambda x: x.casefold())


class DiscoveryManager:
    def __init__(self):
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._pause = threading.Event()
        self._pause.set()
        self._stop = threading.Event()
        self._state = self._blank_state()
        self._last_publish = 0.0

    @staticmethod
    def _blank_state():
        return {"running": False, "paused": False, "stop_requested": False, "roots": [],
                "root_index": 0, "current_root": "", "current_path": "", "directories_scanned": 0,
                "files_checked": 0, "media_found": 0, "added": 0, "updated": 0,
                "skipped": 0, "errors": 0, "started_at": None, "finished_at": None,
                "message": "Полный поиск не запускался."}

    def status(self) -> dict:
        with self._lock:
            return dict(self._state)

    def start(self, roots: Iterable[str] | None = None) -> dict:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return {**self._state, "message": "Поиск дисков уже выполняется."}
            chosen = [str(Path(x).resolve()) for x in roots] if roots else discover_roots(settings.full_scan_include_removable)
            if not chosen:
                raise RuntimeError("Не найдено доступных локальных дисков.")
            self._stop.clear(); self._pause.set()
            self._state = self._blank_state()
            self._state.update({"running": True, "roots": chosen, "started_at": datetime.utcnow().isoformat(),
                                "message": "Поиск медиафайлов по дискам запущен."})
            self._thread = threading.Thread(target=self._run, name="rosh-disk-discovery", daemon=True)
            self._thread.start()
            return dict(self._state)

    def pause(self):
        self._pause.clear()
        self._update(force_publish=True, paused=True, message="Поиск приостановлен. Уже добавленные записи сохранены.")
        return self.status()

    def resume(self):
        self._pause.set()
        self._update(force_publish=True, paused=False, message="Поиск продолжен.")
        return self.status()

    def stop(self):
        self._stop.set(); self._pause.set()
        self._update(force_publish=True, stop_requested=True, message="Останавливаю поиск на безопасной границе.")
        return self.status()

    def _update(self, force_publish: bool = False, **values):
        with self._lock:
            self._state.update(values)
            snapshot = dict(self._state)
            now = time.monotonic()
            should_publish = force_publish or now - self._last_publish >= 2.0 or not snapshot.get("running")
            if should_publish:
                self._last_publish = now
        if should_publish:
            # One compact progress event every ~2s, never one event per media file.
            try:
                from app.services.realtime import hub
                hub.publish_threadsafe({"type": "discovery.progress", "data": snapshot})
                hub.publish_threadsafe({"type": "library.changed", "source": "discovery", "batch": True,
                                        "files_checked": snapshot.get("files_checked", 0),
                                        "added": snapshot.get("added", 0),
                                        "updated": snapshot.get("updated", 0)})
            except Exception:
                pass

    def _ensure_catalog(self, root: str) -> int:
        with SessionLocal() as db:
            resolved = str(Path(root).resolve())
            item = db.scalar(select(Catalog).where(Catalog.path == resolved))
            if not item:
                item = Catalog(path=resolved, name=Path(resolved.rstrip("\\/")).name or resolved,
                               enabled=True, recursive=True, watch=bool(settings.monitor_folders and settings.auto_discover_folders), auto_discovered=True)
                db.add(item); db.commit(); db.refresh(item)
            return item.id

    def _ensure_folder_group(self, db, folder_path: str):
        if not settings.auto_create_groups:
            return None
        normalized = os.path.normcase(os.path.abspath(folder_path))
        group = db.scalar(select(Group).where(Group.kind == "folder", Group.auto_created_from == normalized))
        path = Path(folder_path)
        adult_markers = ('18+', '18 plus', 'nsfw', 'adult', 'xxx', 'эротик', 'порно', 'для взрослых')
        adult_hint = any(token in (path.name + ' ' + folder_path).casefold() for token in adult_markers)
        if group:
            if adult_hint and not group.is_adult:
                group.is_adult = True
                group.adult_access_mode = 'owner_admin'
            return group
        generated_count = db.scalar(select(__import__("sqlalchemy").func.count(Group.id)).where(Group.is_auto_generated.is_(True), Group.kind == 'folder')) or 0
        if generated_count >= 100:
            return None
        name = path.name.strip() or str(path)
        group = Group(name=name[:255], description=f"Материалы из каталога {folder_path}", kind="folder",
                      rules=folder_path, auto_enabled=True, threshold=0.95, is_adult=adult_hint,
                      adult_access_mode='owner_admin', is_auto_generated=True, auto_created_from=normalized)
        db.add(group); db.flush()
        return group

    def _index_file(self, path: Path, catalog_id: int) -> str:
        try:
            stat = path.stat()
            resolved = str(path.resolve())
            adult_markers = ('18+', '18 plus', 'nsfw', 'adult', 'xxx', 'эротик', 'порно', 'для взрослых')
            with SessionLocal() as db:
                media = db.scalar(select(MediaFile).where(MediaFile.path == resolved))
                if media is None and os.name == "nt":
                    # SQLite UNIQUE(path) is case-sensitive, while Windows paths are not.
                    # Reuse an existing row if the same path was indexed with different casing.
                    media = db.scalar(select(MediaFile).where(func.lower(MediaFile.path) == resolved.lower()).limit(1))
                created = media is None
                unchanged = False
                if media:
                    unchanged = media.size == stat.st_size and media.mtime == stat.st_mtime and not media.is_missing
                    if not unchanged:
                        media.size = stat.st_size; media.mtime = stat.st_mtime; media.is_missing = False
                        media.status = 'pending'; media.progress = 0; media.error = ''; media.stage = 'hashing'; media.sha256 = None; media.fast_hash = None; media.content_fingerprint = ''; media.hash_status = 'pending'; media.analysis_fingerprint = ''; media.analyzed_at = None
                        db.query(Job).filter(Job.file_id == media.id, Job.status.in_(['queued', 'error'])).delete(synchronize_session=False)
                else:
                    kind = media_type_for_extension(path.suffix.lower())
                    media = MediaFile(path=resolved, name=path.name, extension=path.suffix.lower(), media_type=kind,
                                      size=stat.st_size, mtime=stat.st_mtime, status='pending', is_missing=False)
                    db.add(media); db.flush()
                if any(token in resolved.casefold() for token in adult_markers) and media.adult_source != 'reviewed':
                    media.is_adult = True; media.adult_classification = 'confirmed'; media.adult_source = 'folder'
                    media.adult_confidence = 1.0; media.adult_reason = 'Обнаружен маркер 18+ в пути каталога.'
                media_catalog = db.get(Catalog, catalog_id)
                if media_catalog:
                    catalog_root = os.path.normcase(str(Path(media_catalog.path).resolve()))
                    for folder in path.resolve().parents:
                        folder_text = os.path.normcase(str(folder))
                        if folder_text == catalog_root:
                            break
                        try:
                            if os.path.normcase(os.path.commonpath([catalog_root, folder_text])) != catalog_root:
                                continue
                        except (OSError, ValueError):
                            continue
                        normalized_folder = os.path.normcase(os.path.abspath(str(folder)))
                        group = db.scalar(select(Group).where(Group.kind == 'folder', Group.auto_created_from == normalized_folder)) if settings.auto_fill_groups or settings.auto_create_groups else None
                        # Automatically create folder collections only for direct
                        # children of the connected catalog. Deep directory trees
                        # must not turn into hundreds of tiny groups.
                        if group is None and settings.auto_create_groups and os.path.dirname(folder_text) == catalog_root:
                            group = self._ensure_folder_group(db, str(folder))
                        if group and group.auto_enabled and settings.auto_fill_groups:
                            if not db.scalar(select(GroupFile.id).where(GroupFile.group_id == group.id, GroupFile.file_id == media.id)):
                                db.add(GroupFile(group_id=group.id, file_id=media.id, source='discovery-folder'))
                            if (group.is_adult or any(token in (group.name + ' ' + group.description + ' ' + (group.rules or '')).casefold() for token in adult_markers)) and not media.is_adult:
                                media.is_adult = True; media.adult_classification = 'confirmed'; media.adult_source = 'group'
                                media.adult_confidence = 1.0; media.adult_reason = 'Материал входит в защищённую группу 18+.'
                if not unchanged:
                    hash_worker.enqueue(db, media, queue_ai=bool(settings.auto_ai_analysis))
                db.commit()
            if not unchanged:
                hash_worker.wake()
            if unchanged: return 'skipped'
            return 'added' if created else 'updated'
        except IntegrityError:
            # Watcher, manual scan and full-disk discovery can encounter the same file
            # concurrently. The unique path constraint is intentional; treat the race
            # as an already-indexed file and preserve the winning transaction.
            try:
                resolved = str(path.resolve())
                with SessionLocal() as db:
                    existing = db.scalar(select(MediaFile).where(MediaFile.path == resolved))
                    if existing is None and os.name == "nt":
                        existing = db.scalar(select(MediaFile).where(func.lower(MediaFile.path) == resolved.lower()).limit(1))
                    if existing is not None:
                        if existing.is_missing:
                            stat = path.stat()
                            existing.is_missing = False
                            existing.size = stat.st_size
                            existing.mtime = stat.st_mtime
                            existing.status = "pending"
                            existing.hash_status = "pending"
                            hash_worker.enqueue(db, existing, queue_ai=bool(settings.auto_ai_analysis))
                            db.commit()
                            hash_worker.wake()
                        return "skipped"
            except Exception:
                pass
            return "error"
        except (OSError, PermissionError):
            return 'error'

    def _run(self):
        roots = list(self._state["roots"])
        try:
            for root_index, root in enumerate(roots):
                if self._stop.is_set(): break
                while not self._pause.wait(0.25):
                    if self._stop.is_set(): break
                if self._stop.is_set(): break
                self._update(root_index=root_index + 1, current_root=root, current_path=root)
                try:
                    catalog_id = self._ensure_catalog(root)
                    if settings.monitor_folders:
                        try:
                            from app.services.watcher import watcher
                            watcher.refresh()
                        except Exception:
                            pass
                except Exception:
                    self._update(errors=self._state["errors"] + 1)
                    continue
                stack = [Path(root)]
                root_real = os.path.normcase(os.path.abspath(root))
                while stack and not self._stop.is_set():
                    if not self._pause.wait(0.25):
                        if self._stop.is_set(): break
                        continue
                    folder = stack.pop()
                    self._update(current_path=str(folder))
                    try:
                        with os.scandir(folder) as entries:
                            for entry in entries:
                                if self._stop.is_set(): break
                                while not self._pause.wait(0.25):
                                    if self._stop.is_set(): break
                                if self._stop.is_set(): break
                                try:
                                    if entry.is_dir(follow_symlinks=False):
                                        if entry.name.casefold() in SKIP_DIRS or entry.name.startswith("."):
                                            continue
                                        stack.append(Path(entry.path))
                                    elif entry.is_file(follow_symlinks=False):
                                        ext = Path(entry.name).suffix.lower()
                                        if ext in MEDIA_EXT:
                                            self._update(files_checked=self._state["files_checked"] + 1)
                                            result = self._index_file(Path(entry.path), catalog_id)
                                            key = {"added": "added", "updated": "updated", "skipped": "skipped", "error": "errors"}[result]
                                            self._update(**{key: self._state[key] + 1}, media_found=self._state["media_found"] + (1 if result in {"added", "updated"} else 0))
                                    throttle = max(0, min(2000, int(settings.discovery_throttle_ms)))
                                    if throttle: time.sleep(throttle / 1000.0)
                                except (PermissionError, OSError):
                                    self._update(errors=self._state["errors"] + 1)
                                except Exception as exc:
                                    # A malformed metadata row or concurrent DB race must never
                                    # terminate a multi-hour disk traversal.
                                    import logging
                                    logging.getLogger("rosh.discovery").exception("Не удалось индексировать %s", entry.path)
                                    self._update(errors=self._state["errors"] + 1,
                                                 message=f"Пропущен проблемный файл: {entry.name} ({type(exc).__name__})")
                        self._update(directories_scanned=self._state["directories_scanned"] + 1)
                    except (PermissionError, OSError):
                        self._update(errors=self._state["errors"] + 1)
        except Exception as exc:
            self._update(message=f"Поиск завершился с ошибкой: {exc}", errors=self._state["errors"] + 1)
        finally:
            stopped = self._stop.is_set()
            self._update(force_publish=True, running=False, paused=False, stop_requested=False, finished_at=datetime.utcnow().isoformat(),
                         message="Поиск остановлен. Результаты сохранены." if stopped else "Поиск всех доступных дисков завершён.")


discovery = DiscoveryManager()
