# SPDX-License-Identifier: GPL-3.0-only
"""Persistent opt-in NudeNet evidence worker; it never runs the general AI pipeline."""
from __future__ import annotations
import asyncio, hashlib, threading, time, logging
from datetime import datetime, timedelta
from pathlib import Path
from sqlalchemy import select, or_, func
from app.db.database import SessionLocal
from app.db.models import NudeDetectionJob, MediaFile
from app.core.config import settings, resolve_data_path
from app.services.advanced_media import detect_nudity, scene_frames
from app.services.multimodal import nudenet_risk_score, combine_nsfw_scores
from app.services.ai import OllamaService
from app.services.resource_scheduler import scheduler

logger = logging.getLogger(__name__)

class NudeDetectionWorker:
    def __init__(self):
        self._stop=threading.Event(); self._wake=threading.Event(); self._thread=None; self.current=None
        self._nudenet_import_error_logged = False
        self.ai = OllamaService()
        self._ollama_stage_active = False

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
                fingerprint=hashlib.sha256(f'{media.content_fingerprint}|nudenet:{settings.nudenet_threshold}|nsfw:{settings.nsfw_score_threshold}|vision:{settings.enable_ollama_nsfw_review}:{settings.nsfw_ollama_full_check}'.encode()).hexdigest()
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

    def _begin_ollama_stage(self):
        if not self._ollama_stage_active:
            self.ai.begin_stage("nudenet-worker")
            self._ollama_stage_active = True

    def _release_stage_models(self, reason="nudenet_queue_drained"):
        released = False
        try:
            from app.services.advanced_media import release_nudenet_detector
            released = release_nudenet_detector()
        except Exception:
            logger.warning("Could not release the cached NudeNet detector.", exc_info=True)
        if self._ollama_stage_active:
            try:
                asyncio.run(self.ai.end_stage("nudenet-worker", reason=reason))
            except Exception:
                logger.warning("Could not release Ollama after NudeNet queue drained.", exc_info=True)
            finally:
                self._ollama_stage_active = False
        if released:
            logger.info("Released cached NudeNet detector after %s.", reason)

    def _run(self):
        while not self._stop.is_set():
            if not settings.enable_nudenet:
                if self._ollama_stage_active:
                    self._release_stage_models("nudenet_disabled")
                self._wake.wait(5.0); self._wake.clear(); continue
            # Query the durable queue before importing ONNX/NudeNet; idle workers
            # must not load a heavyweight inference runtime just to discover no work.
            with SessionLocal() as db:
                now=datetime.utcnow()
                job=db.scalar(select(NudeDetectionJob).where(NudeDetectionJob.status=='pending',or_(NudeDetectionJob.retry_after.is_(None),NudeDetectionJob.retry_after<=now)).order_by(NudeDetectionJob.id).limit(1))
                if not job:
                    if self._ollama_stage_active:
                        self._release_stage_models("nudenet_queue_drained")
                    self._wake.wait(3.0); self._wake.clear(); continue
                job_id=int(job.id)

            allowed,delay,_resources=scheduler.allow_heavy_task(low_resource_mode=settings.low_resource_mode)
            if not allowed and settings.pause_heavy_on_pressure:
                self._wake.wait(delay); self._wake.clear(); continue

            try:
                from nudenet import NudeDetector  # noqa: F401
                self._nudenet_import_error_logged = False
            except Exception:
                if self._ollama_stage_active:
                    self._release_stage_models("nudenet_runtime_unavailable")
                if not self._nudenet_import_error_logged:
                    logger.warning(
                        "NudeNet worker is enabled but its runtime cannot be imported; retrying every 10 seconds",
                        exc_info=True,
                    )
                    self._nudenet_import_error_logged = True
                self._wake.wait(10.0); self._wake.clear(); continue

            with SessionLocal() as db:
                job=db.get(NudeDetectionJob,job_id)
                if job is None or job.status != 'pending':
                    continue
                now=datetime.utcnow()
                if job.retry_after is not None and job.retry_after > now:
                    continue
                job.status='processing'; job.attempts+=1; file_id=job.file_id; db.commit()
            self._begin_ollama_stage()
            try:
                self.current={'job_id':job_id,'file_id':file_id,'stage':'nudenet'}
                with SessionLocal() as db:
                    media=db.get(MediaFile,file_id)
                    if not media: raise FileNotFoundError(f'Media {file_id} not found')
                    path=media.path; size=media.size; mtime=media.mtime; kind=media.media_type; duration=float(media.duration or 0); content_fingerprint=media.content_fingerprint
                stat=Path(path).stat()
                if (stat.st_size,stat.st_mtime)!=(size,mtime): raise RuntimeError('Файл изменился после индексации; обнови каталог.')
                frame_dir=None
                if kind=='image':
                    frames=[(path,0.0)]
                else:
                    frame_dir=resolve_data_path(settings.data_dir)/'frames'/'nudenet'/str(file_id)
                    frames=scene_frames(path,str(frame_dir),interval_seconds=max(1,int(settings.video_frame_interval)),max_frames=min(16,max(1,int(settings.video_max_frames))),min_scene_seconds=float(settings.scene_min_seconds),threshold=float(settings.scene_detection_threshold),use_scenes=bool(settings.enable_scene_detection),duration_seconds=duration)
                frame_votes=[]
                try:
                    for frame_path,stamp in frames:
                        with scheduler.inference_lock():
                            detector=detect_nudity(frame_path,float(settings.nudenet_threshold))
                        detections=detector.get('detections',[]) or []
                        nudenet_score=nudenet_risk_score(detections)
                        llm_vote=None
                        should_review=bool(
                            settings.enable_ollama_nsfw_review and
                            (settings.nsfw_ollama_full_check or 20.0 <= nudenet_score <= 75.0)
                        )
                        if should_review:
                            try:
                                # OllamaService owns a cross-loop async-safe inference gate.
                                # Never hold scheduler's threading.RLock while asyncio.run awaits HTTP.
                                llm_vote = asyncio.run(self.ai.classify_nsfw_image(frame_path))
                            except Exception:
                                logger.exception(
                                    "NudeNet Ollama review failed: media_id=%s frame=%s; keeping detector-only result",
                                    file_id, frame_path,
                                )
                                llm_vote = None
                        final_score=combine_nsfw_scores(
                            nudenet_score,
                            llm_vote.get('score') if llm_vote else None,
                            llm_vote.get('confidence',0) if llm_vote else 0,
                            llm_vote.get('category','') if llm_vote else '',
                            full_check=bool(settings.nsfw_ollama_full_check),
                            threshold=float(settings.nsfw_score_threshold),
                        )
                        frame_votes.append({
                            'nudenet_score':nudenet_score,
                            'llm_score':llm_vote.get('score') if llm_vote else None,
                            'llm_confidence':llm_vote.get('confidence',0) if llm_vote else 0,
                            'category':llm_vote.get('category','unknown') if llm_vote else 'unknown',
                            'reason':llm_vote.get('reason','') if llm_vote else '',
                            'final_score':final_score,
                            'detector_confidence':float(detector.get('confidence') or 0),
                            'detections':detections,
                            'timestamp':float(stamp or 0),
                        })
                finally:
                    if kind=='video':
                        for frame_path, _stamp in frames:
                            try:
                                Path(frame_path).unlink(missing_ok=True)
                            except OSError:
                                logger.debug("Could not remove temporary NudeNet frame %s", frame_path, exc_info=True)
                        try:
                            if frame_dir:
                                frame_dir.rmdir()
                        except OSError:
                            logger.debug("Could not remove non-empty NudeNet frame directory %s", frame_dir, exc_info=True)
                best_vote=max(frame_votes,key=lambda item:item['final_score'],default={
                    'nudenet_score':0,'llm_score':None,'llm_confidence':0,'category':'unknown',
                    'reason':'','final_score':0,'detector_confidence':0,'detections':[],
                })
                nudenet_score=max((v['nudenet_score'] for v in frame_votes),default=0.0)
                llm_scores=[v['llm_score'] for v in frame_votes if v['llm_score'] is not None]
                llm_score=max(llm_scores) if llm_scores else None
                final_score=max((v['final_score'] for v in frame_votes),default=0.0)
                confidence=max((v['detector_confidence'] for v in frame_votes),default=0.0)
                evidence=[item for vote in frame_votes for item in vote['detections']][:40]
                fingerprint=hashlib.sha256(f'{content_fingerprint}|nudenet:{settings.nudenet_threshold}|nsfw:{settings.nsfw_score_threshold}|vision:{settings.enable_ollama_nsfw_review}:{settings.nsfw_ollama_full_check}'.encode()).hexdigest()
                with SessionLocal() as db:
                    media=db.get(MediaFile,file_id); job=db.get(NudeDetectionJob,job_id)
                    if media:
                        media.adult_detector_confidence=confidence
                        media.nsfw_nudenet_score=nudenet_score
                        media.nsfw_llm_score=float(llm_score or 0.0)
                        media.nsfw_final_score=final_score
                        media.nsfw_category=str(best_vote.get('category') or 'unknown')[:40]
                        threshold=max(0.0,min(100.0,float(settings.nsfw_score_threshold)))
                        protected_source=media.adult_source in {'reviewed','folder','group'}
                        if not protected_source:
                            media.is_nsfw=final_score>=threshold
                            media.is_adult=media.is_nsfw
                            media.adult_classification='confirmed' if (
                                media.is_nsfw and float(best_vote.get('llm_confidence') or 0)>=0.90
                            ) else ('suspected' if media.is_nsfw else 'safe')
                            media.adult_source='hybrid_nsfw' if llm_score is not None else 'nudenet_score'
                            media.adult_confidence=final_score/100.0
                            labels=', '.join(sorted({str(x.get('label') or '') for x in evidence if x.get('label')}))[:500]
                            reason=str(best_vote.get('reason') or 'Совместная оценка локального детектора и Vision-модели.')
                            media.adult_reason=(reason+' '+labels).strip()[:1000]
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
        if self._ollama_stage_active:
            self._release_stage_models("nudenet_worker_stopped")

nude_worker=NudeDetectionWorker()

[executed on device: ROSHKAM-PC (8158b889-95d4-46b5-9fb7-d67cca21929b)]