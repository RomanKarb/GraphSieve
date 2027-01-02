# SPDX-License-Identifier: GPL-3.0-only
"""Persistent low-priority hashing queue, separate from AI inference."""
from __future__ import annotations
import hashlib, logging, os, threading, time, uuid
from datetime import datetime, timedelta
from pathlib import Path
from sqlalchemy import select, or_
from app.db.database import SessionLocal
from app.db.models import HashJob, MediaFile, Job, NudeDetectionJob
from app.core.config import settings
from app.services.multimodal import nudenet_job_fingerprint
from app.services.processing_scope import processing_scope, catalog_path_filter, catalog_id_for_path

try:
    import xxhash
except Exception:  # graceful fallback; XXH3 is an optional acceleration
    xxhash = None

class HashYield(Exception):
    """Raised when a catalog switch reaches a safe hashing checkpoint."""


class HashStopped(Exception):
    """Raised when the operator stops hashing at a safe chunk boundary."""


class HashCancelled(Exception):
    """Raised when the current catalog is hidden or removed."""


logger = logging.getLogger(__name__)


class HashWorker:
    def __init__(self):
        self._thread = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._resume_gate = threading.Event()
        self._resume_gate.set()
        self.paused = False
        self._loop = None
        self.worker_id = f"hash-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.current = None
        self._cancelled_file_ids: set[int] = set()

    def start(self, loop=None):
        self._loop = loop or self._loop
        if self._thread and self._thread.is_alive():
            self._wake.set(); return
        self._stop.clear()
        if not self.paused:
            self._resume_gate.set()
        self._wake.set()
        self._thread = threading.Thread(target=self._run, name="rosh-hash-worker", daemon=True)
        self._thread.start()

    def pause(self):
        self.paused = True
        self._resume_gate.clear()
        self._wake.set()

    def resume(self):
        self.paused = False
        # A stopped worker may still be alive while it unwinds the current file.
        # Clear the stop flag so that it can return to the durable pending queue.
        self._stop.clear()
        self._resume_gate.set()
        self._wake.set()
        if not self._thread or not self._thread.is_alive():
            self.start(self._loop)

    def cancel_file(self, file_id: int):
        self._cancelled_file_ids.add(int(file_id))
        self._wake.set()

    def cancel_catalog(self, catalog_id: int, keep_file_ids=None):
        current = self.current or {}
        file_id=current.get("file_id")
        if file_id is not None and keep_file_ids and int(file_id) in keep_file_ids:
            return
        if file_id is not None and int(current.get("catalog_id") or 0) == int(catalog_id):
            self.cancel_file(int(file_id))

    def _pause_checkpoint(self):
        current_file_id = (self.current or {}).get("file_id")
        if current_file_id is not None and int(current_file_id) in self._cancelled_file_ids:
            raise HashCancelled("Каталог скрыт или удалён; хеширование текущего файла отменено.")
        if self._stop.is_set():
            if current_file_id is not None:
                raise HashStopped("Хеширование остановлено пользователем.")
            return
        active_catalog_id = processing_scope.get_active_catalog_id()
        current_catalog_id = (self.current or {}).get("catalog_id")
        if active_catalog_id is not None and (self.current or {}).get("file_id") is not None and current_catalog_id != active_catalog_id:
            raise HashYield("Оператор переключил активный каталог")
        waiting = False
        while not self._stop.is_set() and not self._resume_gate.wait(0.25):
            if not waiting and self.current is not None:
                self.current = {**self.current, "waiting_for_pause": True}
                waiting = True
            active_catalog_id = processing_scope.get_active_catalog_id()
            current_catalog_id = (self.current or {}).get("catalog_id")
            current_file_id = (self.current or {}).get("file_id")
            if current_file_id is not None and int(current_file_id) in self._cancelled_file_ids:
                raise HashCancelled("Каталог скрыт или удалён; хеширование текущего файла отменено.")
            if self._stop.is_set() and current_file_id is not None:
                raise HashStopped("Хеширование остановлено пользователем.")
            if active_catalog_id is not None and current_file_id is not None and current_catalog_id != active_catalog_id:
                raise HashYield("Оператор переключил активный каталог")
        if waiting and self.current is not None:
            self.current = {key: value for key, value in self.current.items() if key != "waiting_for_pause"}

    def stop(self):
        self._stop.set(); self._resume_gate.set(); self._wake.set()
        if self._thread and self._thread.is_alive(): self._thread.join(timeout=5)

    def wake(self):
        self._wake.set()
        # stop() intentionally terminates the worker thread. A later enqueue/rebuild
        # must clear that stop event and create a fresh thread instead of leaving
        # durable pending jobs stranded forever.
        if not self._thread or not self._thread.is_alive():
            self.start(self._loop)

    def enqueue(self, db, media: MediaFile, queue_ai: bool = False):
        job = db.scalar(select(HashJob).where(HashJob.file_id == media.id))
        if job is None:
            job=HashJob(file_id=media.id, status="pending", queue_ai=bool(queue_ai), perceptual_only=False)
            db.add(job)
        else:
            job.status="pending"; job.error=""; job.lease_until=None; job.retry_after=None; job.worker_id=""; job.queue_ai=bool(queue_ai or job.queue_ai)
            job.perceptual_only=False; job.updated_at=datetime.utcnow()
        media.hash_status="pending"

    def status(self):
        with SessionLocal() as db:
            from sqlalchemy import func
            counts = {row[0]: int(row[1]) for row in db.query(HashJob.status, func.count(HashJob.id)).group_by(HashJob.status).all()}
        return {"running": bool(self._thread and self._thread.is_alive()), "paused": self.paused, "current": self.current, "counts": counts}

    def _claim(self):
        now=datetime.utcnow()
        with SessionLocal() as db:
            query=select(HashJob).join(MediaFile, HashJob.file_id == MediaFile.id).where(
                or_((HashJob.status == "pending") & or_(HashJob.retry_after.is_(None), HashJob.retry_after <= now),
                    (HashJob.status == "processing") & or_(HashJob.lease_until.is_(None), HashJob.lease_until <= now)))
            scope_filter=catalog_path_filter(db, processing_scope.get_active_catalog_id())
            if scope_filter is not None:
                query=query.where(scope_filter)
            job=db.scalar(query.order_by(HashJob.id).limit(1))
            if not job: return None
            job.status="processing"; job.attempts=int(job.attempts or 0)+1; job.retry_after=None
            job.worker_id=self.worker_id; job.heartbeat_at=now; job.lease_until=now+timedelta(minutes=10)
            db.commit(); return job.id, job.file_id

    @staticmethod
    def _hash(path: str, progress_callback=None, checkpoint=None, stop_event=None):
        sha=hashlib.sha256()
        fast=xxhash.xxh3_128() if xxhash else hashlib.blake2b(digest_size=16)
        bytes_read=0
        last_callback=time.monotonic()
        with open(path,"rb",buffering=1024*1024) as stream:
            for chunk in iter(lambda: stream.read(4*1024*1024), b""):
                if checkpoint:
                    checkpoint()
                if stop_event is not None and stop_event.is_set():
                    raise HashStopped("Хеширование остановлено пользователем.")
                bytes_read += len(chunk)
                sha.update(chunk); fast.update(chunk)
                now=time.monotonic()
                if progress_callback and now-last_callback >= 5:
                    progress_callback(bytes_read)
                    last_callback=now
        if progress_callback:
            progress_callback(bytes_read)
        return fast.hexdigest(), sha.hexdigest()

    def _process(self, job_id: int, file_id: int):
        with SessionLocal() as db:
            job=db.get(HashJob,job_id); media=db.get(MediaFile,file_id)
            if not job or not media: return
            path=media.path; expected_size=media.size; expected_mtime=media.mtime; perceptual_only=bool(job.perceptual_only)
        self.current={"job_id":job_id,"file_id":file_id,"path":path,"catalog_id":None,
                      "stage":"hashing","stage_index":1,"stage_total":7,"stage_label":"Хеширование",
                      "bytes_done":0,"bytes_total":expected_size,"progress":0}
        try:
            with SessionLocal() as scope_db:
                current_catalog_id = processing_scope.get_active_catalog_id() or catalog_id_for_path(scope_db, path)
            self.current={**self.current,"catalog_id":current_catalog_id}
            stat=Path(path).stat()
            if stat.st_size != expected_size or stat.st_mtime != expected_mtime:
                raise RuntimeError("Файл изменился после индексации; требуется повторная индексация")
            if perceptual_only:
                self._pause_checkpoint()
                from app.services.advanced_media import perceptual_hash
                phash=perceptual_hash(path)
                self._pause_checkpoint()
                if not phash: raise RuntimeError('Не удалось вычислить perceptual hash. Проверь ImageHash и формат изображения.')
                with SessionLocal() as db:
                    job=db.get(HashJob,job_id); media=db.get(MediaFile,file_id)
                    if job and media:
                        media.perceptual_hash=phash; job.status='done'; job.error=''; job.lease_until=None; job.heartbeat_at=datetime.utcnow(); job.perceptual_only=False
                        db.commit()
                return
            def heartbeat(bytes_done):
                total=max(1,int(expected_size or 0))
                self.current={**(self.current or {}),"bytes_done":int(bytes_done),
                              "bytes_total":int(expected_size or 0),
                              "progress":min(100,int(bytes_done*100/total))}
                now=datetime.utcnow()
                with SessionLocal() as heartbeat_db:
                    active=heartbeat_db.get(HashJob,job_id)
                    if active and active.status=="processing" and active.worker_id==self.worker_id:
                        active.heartbeat_at=now
                        active.lease_until=now+timedelta(minutes=10)
                        active.updated_at=now
                        heartbeat_db.commit()
            fast,sha=self._hash(path,progress_callback=heartbeat,checkpoint=self._pause_checkpoint,stop_event=self._stop)
            phash=None
            self._pause_checkpoint()
            if settings.enable_perceptual_hash and Path(path).suffix.lower() in {'.jpg','.jpeg','.png','.webp','.bmp','.gif','.tif','.tiff','.heic','.cr2','.cr3','.nef','.arw','.dng','.orf','.rw2','.raf','.pef','.srw'}:
                from app.services.advanced_media import perceptual_hash
                phash=perceptual_hash(path)
                self._pause_checkpoint()
            stat_after=Path(path).stat()
            if stat_after.st_size != stat.st_size or stat_after.st_mtime != stat.st_mtime:
                raise RuntimeError("Файл изменился во время хеширования; задание будет повторено")
            fingerprint=f"{stat.st_size}:{stat.st_mtime_ns}:{sha}"
            with SessionLocal() as db:
                job=db.get(HashJob,job_id); media=db.get(MediaFile,file_id)
                if not job or not media: return
                media.fast_hash=fast; media.sha256=sha; media.content_fingerprint=fingerprint; media.hash_status="done"
                if phash: media.perceptual_hash=phash
                canonical=db.scalar(select(MediaFile).where(MediaFile.fast_hash==fast, MediaFile.sha256==sha, MediaFile.id!=file_id).order_by(MediaFile.id).limit(1))
                media.duplicate_of=canonical.id if canonical else None
                was_cancelled = job.status == "cancelled"
                job.status="done"; job.error=""; job.lease_until=None; job.heartbeat_at=datetime.utcnow()
                # A catalog cancel may mark the in-flight hash row while this
                # file is being read. Preserve the hash result, but do not enqueue AI.
                # The old AI image path failed with NameError after calling a
                # pHash function that was never imported. Recover that exact class
                # of failed AI task once the primary file hashes are complete.
                failed_phash_job=db.scalar(
                    select(Job).where(
                        Job.file_id==file_id,
                        Job.status=='error',
                        Job.error.ilike("%perceptual_hash%not defined%"),
                    ).order_by(Job.id.desc()).limit(1)
                )
                auto_ai=bool(not was_cancelled and (
                    job.queue_ai or (settings.auto_ai_analysis and not media.analyzed_at) or failed_phash_job
                ))
                job.queue_ai=False
                if auto_ai:
                    ai_job=db.scalar(select(Job).where(Job.file_id==file_id, Job.status.in_(["queued","processing"])).limit(1))
                    if not ai_job:
                        if failed_phash_job:
                            failed_phash_job.status='queued'
                            failed_phash_job.stage='queued'
                            failed_phash_job.error=''
                            failed_phash_job.attempts=0
                            failed_phash_job.retry_after=None
                            failed_phash_job.lease_until=None
                            failed_phash_job.worker_id=''
                            failed_phash_job.heartbeat_at=datetime.utcnow()
                            media.status='queued'
                            media.stage='queued'
                            media.progress=0
                            media.error=''
                        else:
                            db.add(Job(file_id=file_id,status="queued",stage="queued"))
                if settings.enable_nudenet and media.adult_source not in {'reviewed','manual','folder','group'}:
                    nude_fingerprint=nudenet_job_fingerprint(
                        fingerprint,
                        nudenet_threshold=settings.nudenet_threshold,
                        nsfw_score_threshold=settings.nsfw_score_threshold,
                        enable_ollama_nsfw_review=settings.enable_ollama_nsfw_review,
                        nsfw_ollama_full_check=settings.nsfw_ollama_full_check,
                    )
                    nude_job=db.scalar(select(NudeDetectionJob).where(NudeDetectionJob.file_id==file_id))
                    if nude_job is None:
                        db.add(NudeDetectionJob(file_id=file_id,status='pending',model_fingerprint=nude_fingerprint))
                    elif nude_job.status!='done' or nude_job.model_fingerprint!=nude_fingerprint:
                        nude_job.status='pending'; nude_job.attempts=0; nude_job.error=''; nude_job.retry_after=None; nude_job.model_fingerprint=nude_fingerprint
                if settings.enable_siglip and media.media_type in ('image','video'):
                    from app.db.models import VisualEmbeddingJob
                    visual_fingerprint=hashlib.sha256(f'{fingerprint}|{settings.siglip_model}'.encode()).hexdigest()
                    visual_job=db.scalar(select(VisualEmbeddingJob).where(VisualEmbeddingJob.file_id==file_id))
                    if visual_job is None:
                        db.add(VisualEmbeddingJob(file_id=file_id,status='pending',model_fingerprint=visual_fingerprint))
                    elif visual_job.status!='done' or visual_job.model_fingerprint!=visual_fingerprint:
                        visual_job.status='pending'; visual_job.attempts=0; visual_job.error=''; visual_job.retry_after=None; visual_job.model_fingerprint=visual_fingerprint
                    media.visual_embedding_status='pending'
                db.commit()
            if settings.enable_nudenet:
                try:
                    from app.workers.nude_worker import nude_worker
                    nude_worker.wake()
                except Exception: pass
            if settings.enable_siglip:
                try:
                    from app.workers.visual_worker import visual_worker
                    visual_worker.wake()
                except Exception: pass
            if auto_ai and self._loop and self._loop.is_running():
                from app.workers.processor import processor
                self._loop.call_soon_threadsafe(processor.start)
        except HashCancelled:
            with SessionLocal() as db:
                job=db.get(HashJob,job_id); media=db.get(MediaFile,file_id)
                if job:
                    job.status="cancelled"; job.error="Каталог скрыт или удалён"
                    job.lease_until=None; job.retry_after=None; job.worker_id=""
                    job.heartbeat_at=datetime.utcnow()
                if media:
                    media.status="cancelled"; media.stage="cancelled"
                    if not perceptual_only: media.hash_status="cancelled"
                db.commit()
            self._cancelled_file_ids.discard(int(file_id))
        except HashStopped:
            # Global stop keeps the unfinished task durable and retryable.
            with SessionLocal() as db:
                job=db.get(HashJob,job_id); media=db.get(MediaFile,file_id)
                if job:
                    if job.status != "cancelled":
                        job.status="pending"
                        job.error="Остановлено пользователем; файл можно продолжить."
                        job.attempts=max(0,int(job.attempts or 0)-1)
                    job.lease_until=None; job.retry_after=None; job.worker_id=""
                    job.heartbeat_at=datetime.utcnow()
                if media and job and job.status!="cancelled":
                    if not perceptual_only: media.hash_status="pending"
                db.commit()
        except HashYield:
            # Catalog switching is not a failure: make this hash job claimable later.
            with SessionLocal() as db:
                job = db.get(HashJob, job_id)
                media = db.get(MediaFile, file_id)
                was_cancelled = bool(job and job.status == "cancelled")
                if job:
                    job.status = "cancelled" if was_cancelled else "pending"
                    job.error = "Отменено пользователем" if was_cancelled else ""
                    if not was_cancelled:
                        job.attempts = max(0, int(job.attempts or 0) - 1)
                    job.lease_until = None
                    job.retry_after = None
                    job.worker_id = ""
                    job.heartbeat_at = datetime.utcnow()
                if media and not perceptual_only:
                    media.hash_status = "cancelled" if was_cancelled else "pending"
                db.commit()
        except Exception as exc:
            with SessionLocal() as db:
                job=db.get(HashJob,job_id); media=db.get(MediaFile,file_id)
                if job:
                    job.status="pending" if job.attempts < 3 else "failed"
                    job.error=str(exc); job.lease_until=None; job.heartbeat_at=datetime.utcnow()
                    job.worker_id=""
                    job.updated_at=datetime.utcnow()
                    job.retry_after=datetime.utcnow()+timedelta(seconds=min(60, 5 * max(1, job.attempts))) if job.status=="pending" else None
                if media and not perceptual_only: media.hash_status="pending" if job and job.status=="pending" else "error"
                db.commit()
        finally:
            self.current=None

    def _run(self):
        # Recover leases left behind by a crash. Only expired processing leases are reclaimed.
        with SessionLocal() as db:
            db.query(HashJob).filter(HashJob.status=="processing", or_(HashJob.lease_until.is_(None), HashJob.lease_until <= datetime.utcnow())).update({"status":"pending","worker_id":"","lease_until":None}, synchronize_session=False)
            db.commit()
        while not self._stop.is_set():
            self._pause_checkpoint()
            if self._stop.is_set():
                break
            # SHA-256 and XXH3 are CPU/disk workloads, not CUDA kernels. Keep
            # them responsive to the same pressure governor as AI inference.
            try:
                from app.services.resource_scheduler import scheduler
                allowed, wait_seconds, _ = scheduler.allow_cpu_hash_task(low_resource_mode=settings.low_resource_mode)
                if not allowed:
                    self._wake.wait(max(0.5, wait_seconds)); self._wake.clear()
                    continue
            except Exception:
                pass
            try:
                claimed=self._claim()
            except Exception as exc:
                logger.exception("Не удалось получить следующее задание хеширования: %s", exc)
                self._wake.wait(1.0)
                self._wake.clear()
                continue
            if claimed:
                try:
                    self._process(*claimed)
                except Exception as exc:
                    # No single malformed row/path is allowed to terminate the worker thread.
                    logger.exception("Неперехваченная ошибка HashWorker для задания %s: %s", claimed[0], exc)
                    with SessionLocal() as db:
                        job=db.get(HashJob,claimed[0])
                        media=db.get(MediaFile,claimed[1])
                        if job and job.status=="processing":
                            job.status="pending" if int(job.attempts or 0)<3 else "failed"
                            job.error=str(exc)[:4000]
                            job.worker_id=""
                            job.lease_until=None
                            job.heartbeat_at=datetime.utcnow()
                            job.retry_after=datetime.utcnow()+timedelta(seconds=10) if job.status=="pending" else None
                        if media and job and job.status!="processing":
                            media.hash_status="pending" if job.status=="pending" else "error"
                        db.commit()
                    self.current=None
                time.sleep(0.03 if not settings.low_resource_mode else 0.15)
                continue
            self._wake.wait(1.0); self._wake.clear()

hash_worker=HashWorker()
