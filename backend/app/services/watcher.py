# SPDX-License-Identifier: GPL-3.0-only
"""Low-overhead filesystem event watcher for explicitly connected catalogs."""
import asyncio
import os
import threading
from pathlib import Path
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
try:
    from watchdog.observers import Observer
    from watchdog.events import FileSystemEventHandler
except Exception:
    Observer = None
    class FileSystemEventHandler: pass
from app.core.config import settings
from app.db.database import SessionLocal
from app.db.models import Catalog, MediaFile, Job, HashJob, Group, GroupFile
from app.workers.hash_worker import hash_worker
from app.services.metadata import IMAGE_EXT, VIDEO_EXT, AUDIO_EXT
from app.workers.processor import processor
from app.services.realtime import hub

ALLOWED = IMAGE_EXT | VIDEO_EXT | AUDIO_EXT

class _Handler(FileSystemEventHandler):
    def __init__(self, owner): self.owner = owner
    def on_created(self, event):
        if event.is_directory: self.owner.enqueue_directory(event.src_path)
        else: self.owner.enqueue_path(event.src_path)
    def on_moved(self, event):
        if event.is_directory:
            self.owner.mark_missing(event.src_path)
            self.owner.enqueue_directory(event.dest_path, force_scan=True)
        else:
            self.owner.mark_missing(event.src_path)
            self.owner.enqueue_path(event.dest_path)
    def on_modified(self, event):
        if not event.is_directory: self.owner.enqueue_path(event.src_path)
    def on_deleted(self, event):
        self.owner.mark_missing(event.src_path)

class CatalogWatcher:
    def __init__(self):
        self.observer = None
        self.loop = None
        self.watch_handles = {}
        self.pending = {}
        self.lock = threading.Lock()
        self.enabled = False

    def start(self, loop):
        self.loop = loop
        self.refresh()

    def refresh(self):
        should_watch = bool(settings.monitor_folders)
        if Observer is None:
            return
        if should_watch and self.observer is None:
            try:
                self.observer = Observer()
                self.observer.start()
                self.enabled = True
            except Exception:
                self.observer = None
                self.enabled = False
                return
        if not should_watch and self.observer is not None:
            self.stop()
            return
        if not self.observer:
            return
        with SessionLocal() as db:
            roots = [c.path for c in db.scalars(select(Catalog).where(Catalog.enabled.is_(True), Catalog.watch.is_(True))).all() if Path(c.path).is_dir()]
        wanted = set(roots)
        current = set(self.watch_handles)
        for path in current - wanted:
            handle = self.watch_handles.pop(path, None)
            if handle:
                try: self.observer.unschedule(handle)
                except Exception: pass
        for path in wanted - current:
            try: self.watch_handles[path] = self.observer.schedule(_Handler(self), path, recursive=True)
            except Exception: pass

    def enqueue_path(self, path):
        if not settings.monitor_folders or not self.loop:
            return
        p = Path(path)
        if p.suffix.lower() not in ALLOWED:
            return
        key = str(p)
        with self.lock:
            timer = self.pending.pop(key, None)
            if timer: timer.cancel()
            delay = max(0.5, min(30.0, float(settings.monitor_debounce_seconds)))
            timer = threading.Timer(delay, lambda: self.loop.call_soon_threadsafe(lambda: asyncio.create_task(self._add_file(key))))
            self.pending[key] = timer
            timer.daemon = True
            timer.start()

    def enqueue_directory(self, path, force_scan=False):
        if not settings.monitor_folders or not self.loop:
            return
        if not settings.auto_discover_folders and not force_scan:
            return
        self.loop.call_soon_threadsafe(lambda: asyncio.create_task(self._register_directory(str(path), force_scan=force_scan)))

    def mark_missing(self, path):
        if not self.loop:
            return
        self.loop.call_soon_threadsafe(lambda: asyncio.create_task(self._mark_missing(str(path))))

    async def _mark_missing(self, path):
        try:
            resolved = os.path.normcase(str(Path(path).resolve()))
            prefix = resolved.rstrip('/\\') + os.sep
            with SessionLocal() as db:
                rows = db.scalars(select(MediaFile).where(
                    (MediaFile.path == resolved) | MediaFile.path.startswith(prefix)
                )).all()
                for item in rows:
                    item.is_missing = True
                if rows:
                    db.commit()
                    hub.publish_threadsafe({'type':'library.changed','reason':'filesystem-deleted','catalogs':[],'files':[],'removed_count':len(rows)})
        except Exception:
            pass

    async def _register_directory(self, path, force_scan=False):
        folder = Path(path)
        if not folder.is_dir(): return
        if folder.name.startswith('.') or folder.name.casefold() in {'$recycle.bin', 'system volume information', 'node_modules', '.git', '.venv', '__pycache__', 'appdata', 'windows'}:
            return
        try:
            resolved = str(folder.resolve())
            with SessionLocal() as db:
                existing = db.scalar(select(Catalog).where(Catalog.path == resolved))
                # Directory create notifications can arrive repeatedly while a large
                # folder is being copied. Existing discovered catalogs are already
                # covered by the parent recursive watcher; don't walk them again.
                if existing and existing.auto_discovered and not force_scan:
                    return
                parents = db.scalars(select(Catalog).where(Catalog.enabled.is_(True), Catalog.watch.is_(True))).all()
                parent = max((x for x in parents if resolved.casefold().startswith(x.path.rstrip('/\\').casefold() + os.sep.casefold())), key=lambda x: len(x.path), default=None)
                if not parent: return
                if settings.auto_discover_folders and not existing:
                    auto_catalog_count = db.scalar(select(__import__('sqlalchemy').func.count(Catalog.id)).where(Catalog.auto_discovered.is_(True))) or 0
                    if auto_catalog_count < 5000:
                        existing = Catalog(path=resolved, name=folder.name, enabled=True, recursive=True, watch=False,
                                           auto_discovered=True, parent_catalog_id=parent.id)
                        db.add(existing); db.flush()
                if existing and settings.auto_discover_folders and not existing.auto_discovered:
                    # Respect a user-created catalog at this path; never replace its settings.
                    pass
                db.commit()
                if existing:
                    hub.publish_threadsafe({'type':'library.changed','reason':'filesystem-directory','catalogs':[{'id':existing.id,'path':resolved,'name':existing.name}],'files':[]})
            # Index the newly created subtree with metadata only unless automatic AI is enabled.
            for current, dirs, filenames in os.walk(resolved, topdown=True, followlinks=False):
                dirs[:] = [d for d in dirs if not d.startswith('.') and d.casefold() not in {'node_modules', '.git', '.venv', '__pycache__'}]
                for name in filenames:
                    candidate = Path(current) / name
                    if candidate.suffix.lower() in ALLOWED:
                        await self._add_file(str(candidate))
                await asyncio.sleep(max(0.01, settings.discovery_throttle_ms / 1000.0))
        except Exception:
            return

    async def _add_file(self, path):
        with self.lock:
            timer = self.pending.pop(path, None)
        if timer: timer.cancel()
        p = Path(path)
        try:
            if not p.is_file():
                return
            previous = -1
            for _ in range(5):
                size = p.stat().st_size
                if size == previous and size > 0:
                    break
                previous = size
                await asyncio.sleep(.5)
            with SessionLocal() as db:
                resolved = str(p.resolve())
                stat = p.stat()
                item = db.scalar(select(MediaFile).where(MediaFile.path == resolved))
                created = item is None
                unchanged = False
                if item:
                    unchanged = item.size == stat.st_size and item.mtime == stat.st_mtime and not item.is_missing
                    if not unchanged:
                        item.size = stat.st_size; item.mtime = stat.st_mtime; item.is_missing = False
                        item.status = 'pending'; item.progress = 0; item.error = ''; item.stage = 'hashing'; item.sha256=None; item.fast_hash=None; item.content_fingerprint=''; item.hash_status='pending'; item.analysis_fingerprint=''; item.analyzed_at=None
                        db.query(Job).filter(Job.file_id == item.id, Job.status.in_(['queued', 'error'])).delete(synchronize_session=False)
                else:
                    kind = 'audio' if p.suffix.lower() in AUDIO_EXT else 'video' if p.suffix.lower() in VIDEO_EXT else 'image'
                    item = MediaFile(path=resolved, name=p.name, extension=p.suffix.lower(), media_type=kind,
                                     size=stat.st_size, mtime=stat.st_mtime, status='pending', is_missing=False)
                    # Filesystem watcher, manual scans and full-disk discovery can
                    # discover the same path concurrently. The UNIQUE constraint is
                    # the final arbiter; isolate the insert in a savepoint so a race
                    # does not poison the outer transaction.
                    try:
                        with db.begin_nested():
                            db.add(item)
                            db.flush()
                    except IntegrityError:
                        item = db.scalar(select(MediaFile).where(MediaFile.path == resolved))
                        if item is None:
                            raise
                        created = False
                        unchanged = item.size == stat.st_size and item.mtime == stat.st_mtime and not item.is_missing
                        if not unchanged:
                            item.size = stat.st_size; item.mtime = stat.st_mtime; item.is_missing = False
                            item.status = 'pending'; item.progress = 0; item.error = ''; item.stage = 'hashing'
                            item.sha256 = None; item.fast_hash = None; item.content_fingerprint = ''
                            item.hash_status = 'pending'; item.analysis_fingerprint = ''; item.analyzed_at = None
                            db.query(Job).filter(Job.file_id == item.id, Job.status.in_(['queued', 'error'])).delete(synchronize_session=False)

                adult_markers = ('18+', '18 plus', 'nsfw', 'adult', 'xxx', 'эротик', 'порно', 'для взрослых')
                if any(token in resolved.casefold() for token in adult_markers) and item.adult_source != 'reviewed':
                    item.is_adult = True; item.adult_classification = 'confirmed'; item.adult_source = 'folder'
                    item.adult_confidence = 1.0; item.adult_reason = 'Обнаружен маркер 18+ в пути каталога.'

                if settings.auto_create_groups or settings.auto_fill_groups:
                    monitored = db.scalars(select(Catalog).where(Catalog.enabled.is_(True), Catalog.watch.is_(True))).all()
                    generated_count = db.scalar(select(__import__('sqlalchemy').func.count(Group.id)).where(Group.is_auto_generated.is_(True), Group.kind == 'folder')) or 0
                    for parent in p.resolve().parents:
                        parent_norm = os.path.normcase(os.path.abspath(str(parent)))
                        roots = []
                        for catalog in monitored:
                            root_norm = os.path.normcase(os.path.abspath(catalog.path))
                            try:
                                if os.path.normcase(os.path.commonpath([root_norm, parent_norm])) == root_norm and parent_norm != root_norm:
                                    roots.append(root_norm)
                            except (OSError, ValueError):
                                continue
                        if not roots:
                            continue
                        normalized_parent = parent_norm
                        group = db.scalar(select(Group).where(Group.kind == 'folder', Group.auto_created_from == normalized_parent))
                        adult_hint = any(token in (parent.name + ' ' + str(parent)).casefold() for token in adult_markers)
                        if not group and settings.auto_create_groups and any(os.path.dirname(normalized_parent) == root for root in roots) and generated_count < 100:
                            group = Group(name=parent.name[:255], description=f'Материалы из каталога {parent}', kind='folder',
                                          rules=str(parent), auto_enabled=True, is_adult=adult_hint, adult_access_mode='owner_admin',
                                          is_auto_generated=True, auto_created_from=normalized_parent)
                            db.add(group); db.flush(); generated_count += 1
                        elif group and adult_hint and not group.is_adult:
                            group.is_adult = True; group.adult_access_mode = 'owner_admin'
                        if group and group.auto_enabled and settings.auto_fill_groups:
                            if not db.scalar(select(GroupFile.id).where(GroupFile.group_id == group.id, GroupFile.file_id == item.id)):
                                db.add(GroupFile(group_id=group.id, file_id=item.id, source='watch-folder'))
                            if (group.is_adult or any(token in (group.name + ' ' + group.description + ' ' + (group.rules or '')).casefold() for token in adult_markers)) and not item.is_adult:
                                item.is_adult = True; item.adult_classification = 'confirmed'; item.adult_source = 'group'
                                item.adult_confidence = 1.0; item.adult_reason = 'Материал входит в защищённую группу 18+.'

                if not unchanged:
                    hash_worker.enqueue(db, item, queue_ai=bool(settings.auto_ai_analysis))
                db.commit()
                if created:
                    hub.publish_threadsafe({'type':'library.changed','reason':'filesystem-created','catalogs':[],'files':[{'id':item.id,'path':resolved,'name':item.name,'media_type':item.media_type}]})
            if not unchanged:
                hash_worker.wake()
        except (OSError, PermissionError):
            return

    def stop(self):
        if self.observer:
            try:
                self.observer.stop(); self.observer.join(timeout=3)
            except Exception: pass
            self.observer = None
        with self.lock:
            for timer in self.pending.values():
                try: timer.cancel()
                except Exception: pass
            self.pending.clear()
        self.watch_handles.clear()
        self.enabled = False

watcher = CatalogWatcher()
