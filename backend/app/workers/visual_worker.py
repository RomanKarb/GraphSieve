# SPDX-License-Identifier: GPL-3.0-only
"""Durable optional SigLIP backfill worker, independent from Ollama analysis."""
from __future__ import annotations
import os, threading, time, hashlib
from datetime import datetime, timedelta
from pathlib import Path
from sqlalchemy import select, or_, func
from app.db.database import SessionLocal
from app.db.models import VisualEmbeddingJob, MediaFile
from app.core.config import settings, resolve_data_path
from app.services.siglip import siglip_encoder
from app.services.resource_scheduler import scheduler

class VisualEmbeddingWorker:
    def __init__(self):
        self._stop=threading.Event(); self._wake=threading.Event(); self._thread=None
        self.current=None; self.vectors=None

    def start(self):
        if self._thread and self._thread.is_alive(): self._wake.set(); return
        self._stop.clear(); self._wake.set()
        self._thread=threading.Thread(target=self._run,name='rosh-siglip-worker',daemon=True); self._thread.start()

    def stop(self):
        self._stop.set(); self._wake.set()
        if self._thread and self._thread.is_alive(): self._thread.join(timeout=5)

    def wake(self): self._wake.set()

    def enqueue_all(self):
        """Queue missing/stale image and video vectors in bounded DB batches."""
        queued = 0
        with SessionLocal() as db:
            last_id = 0
            while True:
                rows = db.scalars(
                    select(MediaFile)
                    .where(
                        MediaFile.id > last_id,
                        MediaFile.media_type.in_(("image", "video")),
                        MediaFile.is_missing.is_(False),
                        MediaFile.hash_status == "done",
                    )
                    .order_by(MediaFile.id)
                    .limit(500)
                ).all()
                if not rows:
                    break
                file_ids = [int(media.id) for media in rows]
                jobs = db.scalars(
                    select(VisualEmbeddingJob).where(VisualEmbeddingJob.file_id.in_(file_ids))
                ).all()
                jobs_by_file = {int(job.file_id): job for job in jobs}
                for media in rows:
                    fingerprint = hashlib.sha256(
                        f"{media.content_fingerprint}|{settings.siglip_model}".encode()
                    ).hexdigest()
                    job = jobs_by_file.get(int(media.id))
                    if job and job.model_fingerprint == fingerprint:
                        if job.status in ("done", "pending", "processing"):
                            continue
                        # Failed jobs are eligible for a deliberate bulk rebuild.
                    if job:
                        job.status = "pending"
                        job.error = ""
                        job.retry_after = None
                        job.attempts = 0
                        job.model_fingerprint = fingerprint
                    else:
                        db.add(VisualEmbeddingJob(
                            file_id=media.id,
                            status="pending",
                            model_fingerprint=fingerprint,
                        ))
                    media.visual_embedding_status = "pending"
                    queued += 1
                db.commit()
                last_id = int(rows[-1].id)
        self.wake()
        return queued

    def enqueue_file(self, file_id: int) -> bool:
        """Queue one new/stale image or video, without duplicating live work."""
        if not settings.enable_siglip:
            return False
        with SessionLocal() as db:
            media = db.get(MediaFile, int(file_id))
            if not media or media.is_missing or media.media_type not in ("image", "video"):
                return False
            fingerprint = hashlib.sha256(
                f"{media.content_fingerprint}|{settings.siglip_model}".encode()
            ).hexdigest()
            job = db.scalar(
                select(VisualEmbeddingJob).where(VisualEmbeddingJob.file_id == media.id)
            )
            if job and job.model_fingerprint == fingerprint:
                if job.status in ("done", "pending", "processing"):
                    return False
            if job:
                job.status = "pending"
                job.error = ""
                job.retry_after = None
                job.attempts = 0
                job.model_fingerprint = fingerprint
            else:
                db.add(VisualEmbeddingJob(
                    file_id=media.id,
                    status="pending",
                    model_fingerprint=fingerprint,
                ))
            media.visual_embedding_status = "pending"
            db.commit()
        self.wake()
        return True

    def status(self):
        with SessionLocal() as db:
            counts={row[0]:int(row[1]) for row in db.query(VisualEmbeddingJob.status,func.count(VisualEmbeddingJob.id)).group_by(VisualEmbeddingJob.status).all()}
        return {'running':bool(self._thread and self._thread.is_alive()),'current':self.current,'counts':counts,'encoder':siglip_encoder.status()}

    def _run(self):
        while not self._stop.is_set():
            if not settings.enable_siglip:
                siglip_encoder.unload()
                self._wake.wait(5.0); self._wake.clear(); continue
            try:
                from app.services.modules import module_registry
                if not module_registry.is_enabled("siglip"):
                    siglip_encoder.unload()
                    self._wake.wait(10.0); self._wake.clear(); continue
            except Exception:
                self._wake.wait(10.0); self._wake.clear(); continue

            # An empty queue is the common idle state. Do not import torch,
            # transformers or sentencepiece until a visual job actually exists.
            with SessionLocal() as db:
                now=datetime.utcnow()
                job=db.scalar(select(VisualEmbeddingJob).where(VisualEmbeddingJob.status=='pending',or_(VisualEmbeddingJob.retry_after.is_(None),VisualEmbeddingJob.retry_after<=now)).order_by(VisualEmbeddingJob.id).limit(1))
                if not job:
                    siglip_encoder.unload()
                    self._wake.wait(3.0); self._wake.clear(); continue
                job_id=int(job.id)

            allowed,delay,resources=scheduler.allow_heavy_task(low_resource_mode=settings.low_resource_mode)
            if not allowed and settings.pause_heavy_on_pressure:
                self._wake.wait(delay); self._wake.clear(); continue

            try:
                import torch, transformers  # noqa: F401
                import sentencepiece  # noqa: F401
                import google.protobuf  # noqa: F401
            except Exception:
                self._wake.wait(10.0); self._wake.clear(); continue

            with SessionLocal() as db:
                job=db.get(VisualEmbeddingJob,job_id)
                if job is None or job.status != 'pending':
                    continue
                now=datetime.utcnow()
                if job.retry_after is not None and job.retry_after > now:
                    continue
                job.status='processing'; job.attempts+=1; file_id=job.file_id; db.commit()
            try:
                self.current={'job_id':job_id,'file_id':file_id,'stage':'embedding'}
                with SessionLocal() as db:
                    media=db.get(MediaFile,file_id)
                    if not media: raise FileNotFoundError(f'Media {file_id} not found')
                    path=media.path; expected=(media.size,media.mtime); duration=float(media.duration or 0); content_fingerprint=media.content_fingerprint; is_nsfw=bool(media.is_nsfw)
                stat=Path(path).stat()
                if (stat.st_size,stat.st_mtime)!=(expected[0],expected[1]): raise RuntimeError('Файл изменился после индексации; обнови индекс каталога.')
                from app.workers.processor import processor
                self.vectors=processor.vectors
                if Path(path).suffix.lower() in {'.mp4','.mov','.mkv','.avi','.webm','.m4v','.3gp','.mts','.m2ts'}:
                    from app.services.advanced_media import scene_frames
                    import math
                    frame_dir=resolve_data_path(settings.data_dir)/'frames'/'siglip'/str(file_id)
                    frames=scene_frames(path,str(frame_dir),interval_seconds=max(1,int(duration/4)) if duration>0 else 1,max_frames=5,min_scene_seconds=float(settings.scene_min_seconds),threshold=float(settings.scene_detection_threshold),use_scenes=False,duration_seconds=duration)
                    vectors=[]
                    try:
                        for frame_path,_stamp in frames:
                            with scheduler.inference_lock(): vectors.append(siglip_encoder.image_vector(frame_path))
                    finally:
                        for frame_path,_stamp in frames:
                            try: Path(frame_path).unlink(missing_ok=True)
                            except OSError: pass
                        try: frame_dir.rmdir()
                        except OSError: pass
                    if not vectors: raise RuntimeError('FFmpeg не смог извлечь кадры для SigLIP.')
                    vector=[sum(row[i] for row in vectors)/len(vectors) for i in range(len(vectors[0]))]
                    norm=math.sqrt(sum(x*x for x in vector)) or 1.0; vector=[x/norm for x in vector]
                    media_kind='video'
                else:
                    with scheduler.inference_lock(): vector=siglip_encoder.image_vector(path)
                    media_kind='image'
                self.vectors.upsert_visual(
                    file_id, vector,
                    {'path':path,'name':Path(path).name,'type':media_kind,'media_type':media_kind,'is_nsfw':is_nsfw}
                )
                # Refresh Kùzu visual similarity after the async vector flush. This
                # makes SIMILAR_TO visual-first even when stage 7 ran before backfill.
                try:
                    nearest = self.vectors.search_visual(vector, limit=12)
                    neighbours = []
                    for point in nearest or []:
                        try:
                            neighbour_id = str(int(point.id))
                            score = float(getattr(point, 'score', 0) or 0)
                        except (AttributeError, TypeError, ValueError):
                            continue
                        if neighbour_id != str(file_id) and score > 0.72:
                            neighbours.append((neighbour_id, score))
                    from app.workers.processor import processor
                    if processor.graph:
                        neighbours.sort(key=lambda item: item[1], reverse=True)
                        processor.graph.replace_similar_links(str(file_id), neighbours[:3])
                except Exception:
                    import logging
                    logging.getLogger(__name__).warning(
                        "Could not refresh SigLIP SIMILAR_TO edges for media_id=%s",
                        file_id, exc_info=True
                    )
                with SessionLocal() as db:
                    job=db.get(VisualEmbeddingJob,job_id); media=db.get(MediaFile,file_id)
                    if job: job.status='done'; job.error=''; job.retry_after=None; job.model_fingerprint=hashlib.sha256(f'{content_fingerprint}|{settings.siglip_model}'.encode()).hexdigest()
                    if media: media.visual_embedding_status='done'
                    db.commit()
            except Exception as exc:
                with SessionLocal() as db:
                    job=db.get(VisualEmbeddingJob,job_id); media=db.get(MediaFile,file_id)
                    if job:
                        retry=int(job.attempts or 0)<3
                        job.status='pending' if retry else 'failed'; job.error=str(exc)[:3000]
                        job.retry_after=datetime.utcnow()+timedelta(seconds=30*max(1,int(job.attempts or 1))) if retry else None
                    if media: media.visual_embedding_status='pending' if job and job.status=='pending' else 'error'
                    db.commit()
            self.current=None
            time.sleep(.2 if settings.low_resource_mode else .03)

visual_worker=VisualEmbeddingWorker()

[executed on device: ROSHKAM-PC (8158b889-95d4-46b5-9fb7-d67cca21929b)]