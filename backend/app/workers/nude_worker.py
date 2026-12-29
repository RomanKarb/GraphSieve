# SPDX-License-Identifier: GPL-3.0-only
"""Persistent opt-in NudeNet evidence worker; it never runs the general AI pipeline."""
from __future__ import annotations
import hashlib, threading, time
from datetime import datetime, timedelta
from pathlib import Path
from sqlalchemy import select, or_, func
from app.db.database import SessionLocal
from app.db.models import NudeDetectionJob, MediaFile
from app.core.config import settings, resolve_data_path
from app.services.advanced_media import detect_nudity, scene_frames
from app.services.resource_scheduler import scheduler

class NudeDetectionWorker:
    def __init__(self):
        self._stop=threading.Event(); self._wake=threading.Event(); self._thread=None; self.current=None

    def start(self):
        if self._thread and self._thread.is_alive(): self._wake.set(); return
        self._stop.clear(); self._wake.set(); self._thread=threading.Thread(target=self._run,name='rosh-nudenet-worker',daemon=True); self._thread.start()

    def stop(self):
        self._stop.set(); self._wake.set()
        if self._thread and self._thread.is_alive(): self._thread.join(timeout=5)

    def wake(self): self._wake.set()

    def enqueue_all(self):
        with SessionLocal() as db:
            rows=db.scalars(select(MediaFile).where(MediaFile.media_type.in_(['image','video']),MediaFile.is_missing.is_(False),MediaFile.hash_status=='done',MediaFile.adult_source!='reviewed')).all()
            count=0
            for media in rows:
                fingerprint=hashlib.sha256(f'{media.content_fingerprint}|nudenet:{settings.nudenet_threshold}'.encode()).hexdigest()
                job=db.scalar(select(NudeDetectionJob).where(NudeDetectionJob.file_id==media.id))
                if job and job.status=='done' and job.model_fingerprint==fingerprint: continue
                if job:
                    job.status='pending'; job.attempts=0; job.error=''; job.retry_after=None; job.model_fingerprint=fingerprint
                else: db.add(NudeDetectionJob(file_id=media.id,status='pending',model_fingerprint=fingerprint))
                count+=1
            db.commit()
        self.wake(); return count

    def status(self):
        with SessionLocal() as db:
            counts={row[0]:int(row[1]) for row in db.query(NudeDetectionJob.status,func.count(NudeDetectionJob.id)).group_by(NudeDetectionJob.status).all()}
        return {'running':bool(self._thread and self._thread.is_alive()),'current':self.current,'counts':counts}

    def _run(self):
        while not self._stop.is_set():
            if not settings.enable_nudenet:
                self._wake.wait(2.0); self._wake.clear(); continue
            try:
                from nudenet import NudeDetector  # noqa: F401
            except Exception:
                self._wake.wait(10.0); self._wake.clear(); continue
            allowed,delay,_resources=scheduler.allow_heavy_task(low_resource_mode=settings.low_resource_mode)
            if not allowed and settings.pause_heavy_on_pressure:
                self._wake.wait(delay); self._wake.clear(); continue
            with SessionLocal() as db:
                now=datetime.utcnow()
                job=db.scalar(select(NudeDetectionJob).where(NudeDetectionJob.status=='pending',or_(NudeDetectionJob.retry_after.is_(None),NudeDetectionJob.retry_after<=now)).order_by(NudeDetectionJob.id).limit(1))
                if not job:
                    self._wake.wait(1.0); self._wake.clear(); continue
                job.status='processing'; job.attempts+=1; file_id=job.file_id; job_id=job.id; db.commit()
            try:
                self.current={'job_id':job_id,'file_id':file_id,'stage':'nudenet'}
                with SessionLocal() as db:
                    media=db.get(MediaFile,file_id)
                    if not media: raise FileNotFoundError(f'Media {file_id} not found')
                    path=media.path; size=media.size; mtime=media.mtime; kind=media.media_type; duration=float(media.duration or 0); content_fingerprint=media.content_fingerprint
                stat=Path(path).stat()
                if (stat.st_size,stat.st_mtime)!=(size,mtime): raise RuntimeError('Файл изменился после индексации; обнови каталог.')
                results=[]
                if kind=='image':
                    with scheduler.inference_lock(): results=[detect_nudity(path,float(settings.nudenet_threshold))]
                else:
                    frame_dir=resolve_data_path(settings.data_dir)/'frames'/'nudenet'/str(file_id)
                    frames=scene_frames(path,str(frame_dir),interval_seconds=max(1,int(settings.video_frame_interval)),max_frames=min(16,max(1,int(settings.video_max_frames))),min_scene_seconds=float(settings.scene_min_seconds),threshold=float(settings.scene_detection_threshold),use_scenes=bool(settings.enable_scene_detection),duration_seconds=duration)
                    try:
                        for frame_path,_stamp in frames:
                            with scheduler.inference_lock(): results.append(detect_nudity(frame_path,float(settings.nudenet_threshold)))
                    finally:
                        for frame_path,_stamp in frames:
                            try: Path(frame_path).unlink(missing_ok=True)
                            except OSError: pass
                        try: frame_dir.rmdir()
                        except OSError: pass
                confidence=max((float(r.get('confidence') or 0) for r in results),default=0.0)
                evidence=[item for r in results for item in r.get('detections',[])][:40]
                fingerprint=hashlib.sha256(f'{content_fingerprint}|nudenet:{settings.nudenet_threshold}'.encode()).hexdigest()
                with SessionLocal() as db:
                    media=db.get(MediaFile,file_id); job=db.get(NudeDetectionJob,job_id)
                    if media:
                        media.adult_detector_confidence=confidence
                        # Detector-only positives are always marked suspected and hidden; they are not called confirmed.
                        if confidence>=float(settings.nudenet_threshold) and media.adult_source!='reviewed':
                            media.is_adult=True; media.adult_classification='suspected'; media.adult_source='nudenet_suspected'
                            media.adult_confidence=confidence
                            labels=', '.join(sorted({str(x.get('label') or '') for x in evidence if x.get('label')}))[:500]
                            media.adult_reason=('NudeNet обнаружил признаки; требуется контекстная проверка. '+labels)[:1000]
                    if job: job.status='done'; job.error=''; job.retry_after=None; job.model_fingerprint=fingerprint
                    db.commit()
            except Exception as exc:
                with SessionLocal() as db:
                    job=db.get(NudeDetectionJob,job_id)
                    if job:
                        retry=int(job.attempts or 0)<3; job.status='pending' if retry else 'failed'; job.error=str(exc)[:3000]
                        job.retry_after=datetime.utcnow()+timedelta(seconds=30*max(1,int(job.attempts or 1))) if retry else None
                    db.commit()
            self.current=None; time.sleep(.2 if settings.low_resource_mode else .03)

nude_worker=NudeDetectionWorker()
