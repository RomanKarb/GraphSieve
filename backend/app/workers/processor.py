# SPDX-License-Identifier: GPL-3.0-only
import asyncio, hashlib, json, os, shutil, subprocess, logging
from datetime import datetime, timedelta
from pathlib import Path
from PIL import Image, ImageOps
from sqlalchemy import select, or_
from app.db.database import SessionLocal
from app.db.models import MediaFile, Job, Catalog, Group, GroupFile, Event, MediaEvent, FaceRegion, ProcessingStageRecord
from app.services.ai import OllamaService
from app.services.stores import VectorStore, GraphStore
from app.services.metadata import extract_metadata, IMAGE_EXT, VIDEO_EXT
from app.services.analysis import extract_ocr, extract_ocr_detailed, detect_faces_detailed
from app.core.config import settings, resolve_data_path
from app.services.resource_scheduler import scheduler
from app.services.processing_scope import processing_scope, catalog_path_filter, catalog_id_for_path
from app.services.advanced_media import scene_frames
from app.services.modules import module_registry

IMAGE = IMAGE_EXT
VIDEO = VIDEO_EXT
logger = logging.getLogger(__name__)

class ProcessingYield(Exception):
    """Raised when an operator switches the active catalog at a safe checkpoint."""


class ProcessingReset(Exception):
    """Raised when the operator asks to restart the currently active AI file."""


_STAGE_PROGRESS = {
    "metadata": (1, "Метаданные и дата съёмки"),
    "preprocessing": (2, "Создание миниатюры"),
    "transcription": (2, "Whisper — субтитры с таймкодами"),
    "video_frames": (3, "Извлечение кадров видео"),
    "ocr": (3, "OCR — распознавание текста"),
    "visual_analysis": (4, "Ollama Vision — визуальный анализ"),
    "summarization": (4, "Ollama — итоговая сводка"),
    "grouping": (5, "Правила и тематические группы"),
    "embedding": (6, "Embeddings и семантический индекс"),
    "graph": (7, "Граф связей"),
    "completed": (7, "Завершено"),
}

class Processor:
    def __init__(self):
        self.paused = False
        self.stop_requested = False
        self.running = False
        self.current = None
        self.reset_target_job_id = None
        self.task = None
        self.ai = OllamaService()
        self.vectors = VectorStore(); self.vectors.connect()
        self.graph = GraphStore(); self.graph.connect()
        self._group_vectors = {}
        self._whisper_model = None
        self._whisper_name = None
        self._event_loop = None
        self.ollama_blocked_reason = ""
        self.ollama_retry_at = 0.0
        self.ollama_preflight_at = 0.0
        self.cancelled_job_ids: set[int] = set()

    def bind_loop(self, loop):
        """Remember FastAPI's loop so sync endpoints can safely enqueue work."""
        self._event_loop = loop

    def start(self):
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        loop = running_loop or self._event_loop
        if loop is None or not loop.is_running():
            raise RuntimeError('Очередь ещё не привязана к event loop приложения')
        if running_loop is loop:
            self._start_on_loop()
        else:
            loop.call_soon_threadsafe(self._start_on_loop)

    def _start_on_loop(self):
        # Enqueue/wake calls must never resume a queue that an operator paused.
        if self.task and not self.task.done():
            return
        if self.paused:
            return
        self.stop_requested = False
        self.task = asyncio.create_task(self.loop())

    def pause(self):
        self.paused = True

    def resume(self):
        self.stop_requested = False
        self.paused = False
        if not self.task or self.task.done():
            self.start()

    def stop(self):
        """Cancel the in-flight async inference at its next await and keep its resume marker."""
        self.stop_requested = True
        self.paused = False
        if self.task and not self.task.done():
            loop=self._event_loop
            if loop and loop.is_running():
                loop.call_soon_threadsafe(self.task.cancel)
            else:
                self.task.cancel()

    def cancel_catalog(self, catalog_id: int, keep_file_ids=None) -> bool:
        """Interrupt active exclusive work; shared files remain owned by other catalogs."""
        current = self.current or {}
        job_id = current.get("job_id")
        file_id = current.get("file_id")
        if file_id is not None and keep_file_ids and int(file_id) in keep_file_ids:
            return False
        if not job_id or int(current.get("catalog_id") or 0) != int(catalog_id):
            return False
        self.cancelled_job_ids.add(int(job_id))
        if self.task and not self.task.done():
            loop=self._event_loop
            if loop and loop.is_running():
                loop.call_soon_threadsafe(self.task.cancel)
            else:
                self.task.cancel()
        return True

    def _check_reset_request(self):
        current_job_id = (self.current or {}).get("job_id")
        if self.reset_target_job_id is not None and current_job_id == self.reset_target_job_id:
            raise ProcessingReset("Оператор запросил полный перезапуск текущего AI-файла")

    async def _pause_checkpoint(self):
        """Pause, reset or yield a file only at safe boundaries."""
        self._check_reset_request()
        active_catalog_id = processing_scope.get_active_catalog_id()
        current_catalog_id = (self.current or {}).get("catalog_id")
        if active_catalog_id is not None and (self.current or {}).get("file_id") is not None and current_catalog_id != active_catalog_id:
            raise ProcessingYield("Оператор переключил активный каталог")

        while self.paused and not self.stop_requested:
            self._check_reset_request()
            if self.current is not None:
                self.current = {**self.current, "waiting_for_pause": True}
            await asyncio.sleep(0.25)
            self._check_reset_request()
            active_catalog_id = processing_scope.get_active_catalog_id()
            current_catalog_id = (self.current or {}).get("catalog_id")
            if active_catalog_id is not None and (self.current or {}).get("file_id") is not None and current_catalog_id != active_catalog_id:
                raise ProcessingYield("Оператор переключил активный каталог")
        if self.current is not None and self.current.get("waiting_for_pause"):
            self.current = {key: value for key, value in self.current.items() if key != "waiting_for_pause"}

    def reset_current_file(self, job_id: int, file_id: int) -> None:
        """Clear partial AI products and put this exact file back at queue start."""
        with SessionLocal() as db:
            job = db.get(Job, job_id)
            media = db.get(MediaFile, file_id)
            if job:
                job.status = "queued"
                job.stage = "queued"
                job.error = ""
                job.attempts = max(0, int(job.attempts or 0) - 1)
                job.retry_after = None
                job.lease_until = None
                job.worker_id = ""
                job.heartbeat_at = datetime.utcnow()
            if media:
                media.status = "queued"
                media.stage = "queued"
                media.progress = 0
                media.error = ""
                media.description = ""
                media.transcript = ""
                media.ocr_text = ""
                media.tags = "[]"
                media.objects = "[]"
                media.scene = ""
                media.face_count = 0
                media.analysis_fingerprint = ""
                media.analyzed_at = None
                db.query(FaceRegion).filter(FaceRegion.file_id == file_id).delete()
            if job:
                db.query(ProcessingStageRecord).filter(ProcessingStageRecord.job_id == job_id).delete()
            db.commit()
        try:
            self.vectors.delete(file_id)
        except Exception as exc:
            logger.warning("Не удалось удалить старые векторы файла %s перед повторным анализом: %s", file_id, exc)
        if self.reset_target_job_id == job_id:
            self.reset_target_job_id = None

    def request_reset_current(self, expected_job_id: int | None = None) -> dict:
        current = self.current or {}
        job_id = current.get("job_id")
        file_id = current.get("file_id")
        if not job_id or not file_id:
            raise RuntimeError("Сейчас нет активного AI-файла, который можно перезапустить.")
        if expected_job_id is not None and int(job_id) != int(expected_job_id):
            raise RuntimeError("Активный файл уже сменился. Обнови страницу и проверь текущую задачу.")
        if self.reset_target_job_id is not None:
            raise RuntimeError("Перезапуск текущего файла уже запрошен.")
        self.reset_target_job_id = int(job_id)
        return {"job_id": int(job_id), "file_id": int(file_id), "name": current.get("name") or Path(current.get("path") or "").name}


    async def loop(self):
        self.running = True
        try:
            while not self.stop_requested:
                if self.paused:
                    await asyncio.sleep(.4); continue
                # Hashing is an independent first-stage queue. Drain it before
                # starting another expensive AI file, without consulting VRAM.
                try:
                    from app.workers.hash_worker import hash_worker
                    hash_status = hash_worker.status()
                    hash_counts = hash_status.get("counts") or {}
                    if not hash_worker.paused and int(hash_counts.get("pending", 0)) > 0 and not hash_status.get("running"):
                        hash_worker.wake()
                    if not hash_worker.paused and (int(hash_counts.get("pending", 0)) > 0 or int(hash_counts.get("processing", 0)) > 0):
                        self.current = {
                            "stage": "waiting_for_hashes", "stage_index": 1, "stage_total": 7,
                            "stage_label": "Приоритетный пересчёт недостающих хешей",
                            "hash_pending": int(hash_counts.get("pending", 0)),
                            "hash_processing": int(hash_counts.get("processing", 0)),
                        }
                        await asyncio.sleep(.5)
                        continue
                except Exception:
                    logger.exception("Не удалось проверить очередь хеширования перед AI-анализом")
                active_catalog_id = processing_scope.get_active_catalog_id()
                with SessionLocal() as gate_db:
                    stage_barrier = self._catalog_stage_barrier(gate_db, active_catalog_id)
                if stage_barrier and stage_barrier["blocked_ids"]:
                    blocked_count = len(stage_barrier["blocked_ids"])
                    blocked_stage = int(stage_barrier["stage_index"])
                    self.current = {
                        "stage": "stage_blocked",
                        "stage_index": blocked_stage,
                        "stage_total": 7,
                        "stage_label": f"Этап {blocked_stage}/7 заблокирован ошибкой",
                        "warning": (
                            f"{blocked_count} файл(ов) завершили этап {blocked_stage}/7 с ошибкой. "
                            f"Этап {blocked_stage + 1}/7 не будет запущен, пока ошибки не исправлены."
                        ),
                        "catalog_id": active_catalog_id,
                    }
                    await asyncio.sleep(2.0)
                    continue
                if stage_barrier and stage_barrier["processing_ids"] and not stage_barrier["queued_ids"]:
                    self.current = {
                        "stage": "stage_barrier_wait",
                        "stage_index": int(stage_barrier["stage_index"]),
                        "stage_total": 7,
                        "stage_label": f"Ожидание завершения этапа {stage_barrier['stage_index']}/7",
                        "catalog_id": active_catalog_id,
                    }
                    await asyncio.sleep(1.0)
                    continue
                stage_target = int(stage_barrier["stage_index"]) if stage_barrier else 1

                loop_now = asyncio.get_running_loop().time()
                # Validate Ollama only after the catalog has completed local stages 1-3.
                with SessionLocal() as availability_db:
                    pending_query = select(Job.id).where(
                        Job.status == "queued",
                        or_(Job.retry_after.is_(None), Job.retry_after <= datetime.utcnow())
                    )
                    availability_scope = catalog_path_filter(
                        availability_db, processing_scope.get_active_catalog_id()
                    )
                    if availability_scope is not None:
                        pending_query = pending_query.join(
                            MediaFile, Job.file_id == MediaFile.id
                        ).where(availability_scope)
                    has_pending_ai = availability_db.scalar(pending_query.limit(1)) is not None

                model_stage_required = stage_target >= 4
                if has_pending_ai and model_stage_required and self.ollama_blocked_reason and loop_now < self.ollama_retry_at:
                    self.current = {"stage": "waiting_for_ollama", "stage_index": 4, "stage_total": 7,
                                    "stage_label": "Ожидание восстановления Ollama",
                                    "warning": self.ollama_blocked_reason}
                    await asyncio.sleep(1.0)
                    continue

                if has_pending_ai and model_stage_required and loop_now >= self.ollama_preflight_at:
                    try:
                        required_models = []
                        if stage_target >= 4 and settings.vision_model:
                            required_models.append(settings.vision_model)
                        if stage_target >= 5 and settings.auto_create_groups and settings.text_model:
                            required_models.append(settings.text_model)
                        if stage_target >= 6 and settings.embedding_model:
                            required_models.append(settings.embedding_model)
                        for model_name in dict.fromkeys(required_models):
                            await self.ai.preflight(model_name)
                        self.ollama_blocked_reason = ""
                        self.ollama_retry_at = 0.0
                        self.ollama_preflight_at = asyncio.get_running_loop().time() + 300.0
                    except Exception as exc:
                        self.ollama_blocked_reason = str(exc)[:1000]
                        self.ollama_retry_at = asyncio.get_running_loop().time() + 60.0
                        self.ollama_preflight_at = self.ollama_retry_at
                        self.current = {"stage": "waiting_for_ollama", "stage_index": 4, "stage_total": 7,
                                        "stage_label": "Ollama недоступна — AI-очередь приостановлена",
                                        "warning": self.ollama_blocked_reason}
                        await asyncio.sleep(2.0)
                        continue
                needs_model_resources = (
                    stage_target == 4
                    or (stage_target == 5 and settings.auto_create_groups)
                    or stage_target == 6
                )
                if needs_model_resources:
                    allowed, wait_seconds, resource_state = scheduler.allow_heavy_task(
                        low_resource_mode=settings.low_resource_mode
                    )
                    if not allowed and settings.pause_heavy_on_pressure:
                        self.current = {
                            "stage": "waiting_for_resources",
                            "stage_index": stage_target,
                            "stage_total": 7,
                            "progress": 0,
                            "resources": resource_state,
                            "stage_label": f"Ожидание ресурсов перед этапом {stage_target}/7",
                            "catalog_id": active_catalog_id,
                        }
                        await asyncio.sleep(wait_seconds)
                        continue
                with SessionLocal() as db:
                    now=datetime.utcnow()
                    query = select(Job).join(MediaFile, Job.file_id == MediaFile.id).where(
                        Job.status == 'queued',
                        or_(Job.retry_after.is_(None), Job.retry_after <= now)
                    )
                    scope_filter = catalog_path_filter(db, processing_scope.get_active_catalog_id())
                    if scope_filter is not None:
                        query = query.where(scope_filter)
                    queued_jobs = db.scalars(query.order_by(Job.id)).all()
                    effective_stage_by_job = stage_barrier.get("stage_by_job", {}) if stage_barrier else {}
                    job = next((
                        candidate for candidate in queued_jobs
                        if effective_stage_by_job.get(int(candidate.id), self._stage_index_for_job(candidate)) == stage_target
                    ), None)
                    if not job:
                        await asyncio.sleep(1.0)
                        continue
                    requested_stage = str(job.stage or "")
                    start_stage = (
                        int(requested_stage.split(":", 1)[1])
                        if requested_stage.startswith("resume:") and requested_stage.split(":", 1)[1].isdigit()
                        else self._stage_index_for_job(job)
                    )
                    start_stage = max(1, min(7, start_stage))
                    if start_stage > 1:
                        prior_records = db.scalars(select(ProcessingStageRecord).where(
                            ProcessingStageRecord.job_id == job.id,
                            ProcessingStageRecord.stage_index < start_stage
                        )).all()
                        prior_by_index = {int(record.stage_index): record for record in prior_records}
                        if any(
                            idx not in prior_by_index or prior_by_index[idx].status not in {"completed", "skipped"}
                            for idx in range(1, start_stage)
                        ):
                            start_stage = 1
                    job.status='processing'; job.stage='starting'; job.attempts += 1; job.retry_after=None
                    job.worker_id=f'ai-{os.getpid()}'; job.heartbeat_at=now; job.lease_until=now+timedelta(minutes=15)
                    file_id=job.file_id; job_id=job.id; db.commit()
                with SessionLocal() as scope_db:
                    queued_media = scope_db.get(MediaFile, file_id)
                    queued_path = queued_media.path if queued_media else ""
                    queued_catalog_id = processing_scope.get_active_catalog_id() or catalog_id_for_path(scope_db, queued_path)
                self.current = {"job_id":job_id,"file_id":file_id,"path":queued_path,"name":Path(queued_path).name if queued_path else "", "catalog_id":queued_catalog_id,"stage":"starting","progress":0,"stage_index":start_stage,"stage_total":7,"stage_label":f"Продолжение с этапа {start_stage}/7"}
                try:
                    await self.process(file_id, job_id, start_stage=start_stage, end_stage=stage_target)
                except asyncio.CancelledError:
                    # Stop requests cancel long HTTP/FFmpeg awaits rather than waiting
                    # for the entire media file. Preserve the current stage for resume.
                    cancelled_for_catalog = int(job_id) in self.cancelled_job_ids
                    resume_at = int((self.current or {}).get("stage_index") or start_stage or 1)
                    resume_marker = f"resume:{max(1, min(7, resume_at))}"
                    with SessionLocal() as db:
                        job=db.get(Job,job_id); media=db.get(MediaFile,file_id)
                        if job:
                            job.status='cancelled' if cancelled_for_catalog else 'queued'
                            job.stage=resume_marker
                            job.error='Каталог скрыт или удалён' if cancelled_for_catalog else 'Остановлено пользователем; файл сохранён для продолжения.'
                            job.attempts=max(0,int(job.attempts or 0)-1)
                            job.lease_until=None; job.worker_id=''; job.retry_after=None
                            job.heartbeat_at=datetime.utcnow()
                        if media:
                            media.status='cancelled' if cancelled_for_catalog else 'queued'
                            media.stage=resume_marker
                            media.progress=max(0,(resume_at-1)*12)
                            media.error=''
                        active_record=db.scalar(select(ProcessingStageRecord).where(
                            ProcessingStageRecord.job_id==job_id,
                            ProcessingStageRecord.status=='processing'
                        ))
                        if active_record:
                            active_record.status='cancelled' if cancelled_for_catalog else 'pending'
                            active_record.message='Каталог скрыт или удалён' if cancelled_for_catalog else 'Остановлено; можно продолжить с этого этапа.'
                            active_record.completed_at=datetime.utcnow() if cancelled_for_catalog else None
                        db.commit()
                    self.cancelled_job_ids.discard(int(job_id))
                    self.current=None
                    if self.stop_requested:
                        self.stop_requested=False
                        break
                    continue
                except ProcessingReset:
                    self.reset_current_file(job_id, file_id)
                    logger.info("AI-анализ файла %s сброшен и возвращён в начало очереди по запросу оператора", file_id)
                except ProcessingYield:
                    # Put the partially processed file back without counting an error.
                    with SessionLocal() as db:
                        job = db.get(Job, job_id); media = db.get(MediaFile, file_id)
                        resume_at = int((self.current or {}).get("stage_index") or start_stage or 1)
                        resume_marker = f"resume:{max(1, min(7, resume_at))}"
                        if job:
                            job.status = 'queued'; job.stage = resume_marker; job.error = ''
                            job.attempts = max(0, int(job.attempts or 0) - 1)
                            job.lease_until = None; job.worker_id = ''; job.retry_after = None
                        if media:
                            media.status = 'queued'; media.stage = resume_marker; media.progress = max(0, (resume_at - 1) * 12); media.error = ''
                        stage_record = db.scalar(select(ProcessingStageRecord).where(
                            ProcessingStageRecord.job_id == job_id,
                            ProcessingStageRecord.status == 'processing'
                        ))
                        if stage_record:
                            stage_record.status = 'pending'
                            stage_record.started_at = None
                        db.commit()
                except Exception as exc:
                    if self.reset_target_job_id == job_id:
                        self.reset_current_file(job_id, file_id)
                        logger.info("AI-анализ файла %s сброшен после безопасного выхода из неудачного этапа: %s", file_id, exc)
                    else:
                        with SessionLocal() as db:
                            job=db.get(Job,job_id); media=db.get(MediaFile,file_id)
                            active_stage = str((self.current or {}).get("stage") or (job.stage if job else "error"))
                            stage_index = int(
                                (self.current or {}).get("stage_index")
                                or _STAGE_PROGRESS.get(active_stage, (1, ""))[0]
                            )
                            if active_stage not in _STAGE_PROGRESS:
                                if stage_index == 2 and media and media.extension in VIDEO:
                                    active_stage = "transcription"
                                else:
                                    active_stage = {
                                        1: "metadata", 2: "preprocessing", 3: "ocr",
                                        4: "visual_analysis", 5: "grouping",
                                        6: "embedding", 7: "graph",
                                    }.get(stage_index, "metadata")
                            error_text = str(exc)[:4000]
                            lowered_error = error_text.casefold()
                            is_ollama_failure = any(token in lowered_error for token in ("ollama", "/api/generate", "/api/chat", "/api/embed", "/v1/embeddings")) and any(marker in lowered_error for marker in ("404", "not found", "endpoint", "не найдена", "не установлен", "недоступ"))
                            if is_ollama_failure:
                                self.ollama_blocked_reason = error_text[:1000]
                                self.ollama_retry_at = asyncio.get_running_loop().time() + 60.0
                            if job:
                                retryable = int(job.attempts or 0) < 3 and not is_ollama_failure
                                job.status='queued' if retryable else 'error'
                                job.error=error_text
                                job.stage=f"resume:{stage_index}" if retryable else active_stage
                                job.lease_until=None; job.heartbeat_at=datetime.utcnow()
                                job.retry_after=datetime.utcnow()+timedelta(seconds=min(300,15*(2**max(0,int(job.attempts or 1)-1)))) if retryable else None
                            if media:
                                media.status='queued' if job and job.status=='queued' else 'error'
                                media.error=error_text
                                media.stage=f"resume:{stage_index}" if job and job.status=='queued' else active_stage
                            stage_record = db.scalar(select(ProcessingStageRecord).where(
                                ProcessingStageRecord.job_id == job_id,
                                ProcessingStageRecord.stage_index == stage_index
                            ))
                            if stage_record:
                                stage_record.status = 'pending' if job and job.status == 'queued' else 'failed'
                                stage_record.message = error_text
                                stage_record.completed_at = None if job and job.status == 'queued' else datetime.utcnow()
                            db.commit()
                self.current=None
                # In quiet/server modes, yield between files to avoid pegging the CPU/GPU.
                await asyncio.sleep(0.65 if settings.low_resource_mode else 0.05)
        except asyncio.CancelledError:
            # The stop button can also be pressed while the worker is idle
            # (waiting for a queue/resource/hash). Clear the flag so the UI
            # does not remain in "stopping" state after the task is gone.
            self.stop_requested=False
            self.current=None
            return
        finally:
            self.running=False

    def _stage(self, db, job_id, media, stage, progress, stage_label=None):
        now = datetime.utcnow()
        stage_index, default_label = _STAGE_PROGRESS.get(stage, (1, stage))
        label = stage_label or default_label
        job = db.get(Job, job_id)
        if stage == "completed":
            for index in range(1, 8):
                record = db.scalar(select(ProcessingStageRecord).where(
                    ProcessingStageRecord.job_id == job_id,
                    ProcessingStageRecord.stage_index == index
                ))
                if record is None:
                    # Do not backfill a successful status for legacy steps that were
                    # never recorded. Their output may exist, but execution is unverified.
                    record = ProcessingStageRecord(job_id=job_id, file_id=media.id, stage_index=index,
                                                   stage_key="legacy_unverified", status="unverified",
                                                   message="Ранее этап не журналировался; выполнение не подтверждено.")
                    db.add(record)
                elif record.status not in {"skipped", "failed", "unverified"}:
                    record.status = "completed"
                    record.completed_at = now
                    record.message = record.message or "Этап завершён"
        else:
            for required_index in range(1, stage_index):
                previous_record = db.scalar(select(ProcessingStageRecord).where(
                    ProcessingStageRecord.job_id == job_id,
                    ProcessingStageRecord.stage_index == required_index
                ))
                if previous_record is None or previous_record.status not in {"completed", "skipped"}:
                    previous_status = previous_record.status if previous_record is not None else "отсутствует"
                    raise RuntimeError(
                        f"Этап {stage_index}/7 заблокирован: этап {required_index}/7 "
                        f"не подтверждён (статус: {previous_status})."
                    )
            for record in db.scalars(select(ProcessingStageRecord).where(
                ProcessingStageRecord.job_id == job_id,
                ProcessingStageRecord.stage_index < stage_index
            )).all():
                if record.status in {"pending", "processing"}:
                    record.status = "completed"
                    record.completed_at = now
            record = db.scalar(select(ProcessingStageRecord).where(
                ProcessingStageRecord.job_id == job_id,
                ProcessingStageRecord.stage_index == stage_index
            ))
            normalized_label = label.casefold().strip()
            skipped = (
                normalized_label.startswith(("ocr отключён", "whisper отключён"))
                or normalized_label.endswith("— пропуск")
                or (stage == "ocr" and "ocr отключён" in normalized_label)
                or (stage == "transcription" and "whisper отключён" in normalized_label)
            )
            failed = normalized_label.startswith((
                "ocr ошибка", "ocr недоступен", "embeddings ошибка", "ошибка embedding"
            ))
            record_status = "failed" if failed else "skipped" if skipped else "processing"
            if record is None:
                record = ProcessingStageRecord(job_id=job_id, file_id=media.id,
                                               stage_index=stage_index, stage_key=stage,
                                               status=record_status,
                                               message=label, attempts=1,
                                               started_at=now, completed_at=now if record_status in {"skipped", "failed"} else None)
                db.add(record)
            else:
                record.stage_key = stage
                record.status = record_status
                record.message = label
                record.attempts = max(1, int(record.attempts or 0))
                record.started_at = record.started_at or now
                record.completed_at = now if record_status in {"skipped", "failed"} else None
        media.stage = stage
        media.progress = progress
        if job:
            job.stage = stage
            job.updated_at = now
            job.heartbeat_at = now
            job.lease_until = now + timedelta(minutes=15)
        db.commit()
        previous = self.current or {}
        self.current = {
            **previous,
            "job_id": job_id,
            "file_id": media.id,
            "path": media.path,
            "name": media.name,
            "stage": stage,
            "progress": progress,
            "stage_index": stage_index,
            "stage_total": 7,
            "stage_label": label,
        }

    @staticmethod
    def _stage_index_for_job(job, records_by_job=None):
        stage = str(getattr(job, "stage", "") or "")
        if stage.startswith("resume:"):
            try:
                index = max(1, min(7, int(stage.split(":", 1)[1])))
            except (TypeError, ValueError):
                index = 1
        else:
            index = _STAGE_PROGRESS.get(stage, (1, ""))[0]
        if records_by_job is not None and index > 1:
            records = records_by_job.get(int(job.id), {})
            for required in range(1, index):
                record = records.get(required)
                if record is None or record.status not in {"completed", "skipped"}:
                    return 1
        return max(1, min(7, int(index)))

    def _catalog_stage_barrier(self, db, catalog_id):
        """Return the earliest stage still required by any file in the selected catalog scope."""
        query = select(Job).join(MediaFile, Job.file_id == MediaFile.id).where(
            Job.status.in_(("queued", "error", "processing")),
            MediaFile.is_missing.is_(False),
        )
        scope = catalog_path_filter(db, catalog_id)
        if scope is not None:
            query = query.where(scope)
        jobs = db.scalars(query.order_by(Job.id)).all()
        if not jobs:
            return None
        records = db.scalars(select(ProcessingStageRecord).where(
            ProcessingStageRecord.job_id.in_([int(job.id) for job in jobs])
        )).all()
        records_by_job = {}
        for record in records:
            records_by_job.setdefault(int(record.job_id), {})[int(record.stage_index)] = record
        stages = {int(job.id): self._stage_index_for_job(job, records_by_job) for job in jobs}
        target = min(stages.values())
        return {
            "stage_index": target,
            "queued_ids": [int(job.id) for job in jobs if stages[int(job.id)] == target and job.status == "queued"],
            "processing_ids": [int(job.id) for job in jobs if stages[int(job.id)] == target and job.status == "processing"],
            "blocked_ids": [int(job.id) for job in jobs if stages[int(job.id)] == target and job.status == "error"],
            "stage_by_job": stages,
        }

    def _finish_stage_slice(self, file_id, job_id, stage_index):
        """Persist a successful stage and return the file to the queue for the next catalog phase."""
        with SessionLocal() as db:
            job = db.get(Job, job_id)
            media = db.get(MediaFile, file_id)
            if not job or not media:
                raise RuntimeError("Невозможно сохранить границу этапа: задача или медиафайл отсутствуют.")
            record = db.scalar(select(ProcessingStageRecord).where(
                ProcessingStageRecord.job_id == job_id,
                ProcessingStageRecord.stage_index == stage_index
            ))
            if record is None:
                raise RuntimeError(f"Этап {stage_index}/7 не записан в журнал; следующий этап заблокирован.")
            if record.status == "processing":
                record.status = "completed"
                record.completed_at = datetime.utcnow()
                record.message = record.message or "Этап завершён"
            elif record.status not in {"completed", "skipped"}:
                raise RuntimeError(
                    f"Этап {stage_index}/7 не завершён (статус: {record.status}). "
                    "Переход к следующему этапу запрещён."
                )
            next_stage = min(7, int(stage_index) + 1)
            job.status = "queued"
            job.stage = f"resume:{next_stage}"
            job.error = ""
            job.attempts = 0
            job.retry_after = None
            job.lease_until = None
            job.worker_id = ""
            job.heartbeat_at = datetime.utcnow()
            media.status = "queued"
            media.stage = f"resume:{next_stage}"
            media.error = ""
            media.progress = int(stage_index / 7 * 100)
            db.commit()

    @staticmethod
    def _ocr_is_enabled():
        if not settings.enable_ocr:
            return False
        try:
            from app.services.modules import module_registry
            return module_registry.is_enabled('tesseract')
        except Exception:
            return False

    @staticmethod
    def _whisper_is_enabled():
        try:
            from app.services.modules import module_registry
            engine = module_registry.state.get('audio_engine', 'faster_whisper')
            if engine not in {'faster_whisper', 'whisperx', 'vosk', 'whisper_cpp'}:
                return False
            return module_registry.is_enabled(engine)
        except Exception:
            return False

    def _release_whisper_model(self):
        # CTranslate2/Whisper can hold a CUDA context after transcription. Drop
        # the cached model before loading Ollama Vision so GPU memory is available.
        self._whisper_model = None
        self._whisper_name = None
        try:
            import gc
            gc.collect()
        except Exception:
            pass
        try:
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass

    def _thumbnail_image(self, path, file_id):
        thumb_dir=resolve_data_path(settings.data_dir)/'thumbnails'; thumb_dir.mkdir(parents=True,exist_ok=True)
        target=thumb_dir/f'{file_id}.jpg'
        with Image.open(path) as im:
            im=ImageOps.exif_transpose(im); im.thumbnail((720,720))
            if im.mode not in ('RGB','L'): im=im.convert('RGB')
            im.convert('RGB').save(target,'JPEG',quality=84,optimize=True)
        return target.name

    def _thumbnail_video(self, path, file_id):
        """Create a lightweight poster frame before video scene/OCR analysis."""
        from app.services.modules import module_registry
        ffmpeg = module_registry.binary_path("ffmpeg", "ffmpeg")
        thumb_dir = resolve_data_path(settings.data_dir) / "thumbnails"
        thumb_dir.mkdir(parents=True, exist_ok=True)
        target = thumb_dir / f"{file_id}.jpg"
        command = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-ss", "0", "-i", str(path), "-frames:v", "1",
            "-vf", "scale=720:-2", "-q:v", "4", str(target),
        ]
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, timeout=60,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:
            raise RuntimeError(f"FFmpeg не смог создать миниатюру видео: {exc}") from exc
        if result.returncode != 0 or not target.is_file() or target.stat().st_size <= 0:
            detail = (result.stderr or result.stdout or "FFmpeg не создал JPEG-кадр").strip()[-1200:]
            raise RuntimeError(f"Не удалось создать миниатюру видео: {detail}")
        return target.name

    async def process(self, file_id, job_id, start_stage=1, end_stage=7):
        start_stage = max(1, min(7, int(start_stage or 1)))
        end_stage = max(start_stage, min(7, int(end_stage or 7)))
        with SessionLocal() as db:
            media=db.get(MediaFile,file_id)
            if not media: raise FileNotFoundError(f'Media id {file_id} not found')
            path=media.path; name=media.name; ext=media.extension
            video_fingerprint=(f"{settings.video_frame_interval}|{settings.video_max_frames}|scenes={settings.enable_scene_detection}:{settings.scene_detection_threshold}:{settings.scene_min_seconds}" if ext in VIDEO else "not-video")
            # Bump this whenever the order or semantics of the analysis pipeline changes.
            # Older "completed" records must not be skipped under the new evidence-first flow.
            pipeline_version = "whisper-ocr-before-ollama-v3-location-aware"
            model_fingerprint=hashlib.sha256((
                f"{pipeline_version}|{media.content_fingerprint}|{settings.vision_model}|{settings.text_model}|"
                f"{settings.embedding_model}|{settings.whisper_model}|{video_fingerprint}|"
                f"gps={media.gps_lat},{media.gps_lon}|"
                f"ocr={settings.enable_ocr}|faces={settings.enable_face_detection}|"
                f"audio_engine={module_registry.state.get('audio_engine','faster_whisper') if module_registry else 'unknown'}"
            ).encode('utf-8')).hexdigest()
            if start_stage == 1 and media.status == 'completed' and media.analysis_fingerprint == model_fingerprint:
                job=db.get(Job,job_id)
                if job:
                    job.status='completed'; job.stage='skipped_cached'; job.error=''; job.lease_until=None
                db.commit()
                return
            if not Path(path).is_file(): raise FileNotFoundError(path)
            if start_stage <= 1:
                self._stage(db,job_id,media,'metadata',5)
                size=Path(path).stat().st_size
                if size > settings.max_file_size_mb * 1024 * 1024: raise ValueError(f'Файл больше лимита {settings.max_file_size_mb} МБ')
                meta=await asyncio.to_thread(extract_metadata,path)
                if not meta.get('taken_at'):
                    meta['taken_at']=datetime.fromtimestamp(Path(path).stat().st_mtime)
                    meta['date_source']='filesystem_mtime'
                media.taken_at=meta.get('taken_at')
                media.date_source=meta.get('date_source','unknown')
                media.duration=float(meta.get('duration') or 0)
                media.width=int(meta.get('width') or 0); media.height=int(meta.get('height') or 0)
                media.gps_lat=meta.get('gps_lat'); media.gps_lon=meta.get('gps_lon')
                await self._pause_checkpoint()
            else:
                meta={'taken_at':media.taken_at,'duration':media.duration,'width':media.width,
                      'height':media.height,'gps_lat':media.gps_lat,'gps_lon':media.gps_lon}
            # Hashing is a separate durable stage. Keep a compatibility fallback for
            # files imported manually by older API paths that have no hash record yet.
            if not media.sha256:
                digest=hashlib.sha256()
                with open(path,'rb') as stream:
                    for chunk in iter(lambda:stream.read(1024*1024),b''): digest.update(chunk)
                media.sha256=digest.hexdigest()
                canonical=db.scalar(select(MediaFile).where(MediaFile.sha256==media.sha256,MediaFile.id!=media.id).order_by(MediaFile.id).limit(1))
                media.duplicate_of=canonical.id if canonical else None
            catalogs=db.scalars(select(Catalog)).all()
            catalog=max((c for c in catalogs if path==c.path or path.startswith(c.path.rstrip('/\\')+os.sep)),key=lambda c:len(c.path),default=None)
            catalog_path=catalog.path if catalog else str(Path(path).parent)
            catalog_name=catalog.name if catalog else Path(catalog_path).name
            catalog_id=catalog.id if catalog else None
            adult_markers = ('18+', '18 plus', 'nsfw', 'adult', 'xxx', 'эротик', 'порно', 'для взрослых')
            linked_groups = db.scalars(select(Group).join(GroupFile, GroupFile.group_id == Group.id).where(GroupFile.file_id == media.id)).all()
            protected_group = any(g.is_adult or any(marker in (g.name + ' ' + g.description + ' ' + g.rules + ' ' + g.auto_created_from).casefold() for marker in adult_markers) for g in linked_groups)
            path_adult_hint = any(marker in path.casefold() for marker in adult_markers) and media.adult_source != 'reviewed'
            if (protected_group or path_adult_hint) and not media.is_adult:
                media.is_adult=True; media.adult_classification='confirmed'; media.adult_source='folder' if path_adult_hint else 'group'
                media.adult_confidence=1.0; media.adult_reason='Материал находится в защищённом каталоге или группе 18+.'
            if media.gps_lat is not None and media.gps_lon is not None:
                location_context=(
                    f"GPS-локация из EXIF: широта {float(media.gps_lat):.6f}, долгота {float(media.gps_lon):.6f}. "
                    "Учитывай координаты как достоверный пространственный контекст при интерпретации пейзажа, "
                    "архитектуры, погоды и окружающей среды. Не выдумывай адрес или название места; "
                    "называй город/регион только если он однозначно подтверждается визуальными признаками. "
                    "Не выводи сами точные координаты в текстовое описание."
                )
            else:
                location_context=(
                    "GPS-координаты в метаданных отсутствуют. Не угадывай город или точное место "
                    "по имени файла или каталога."
                )
            context=(f"Имя файла: {name}. Путь: {path}. Каталог: {catalog_name}. "
                     "Имя каталога является подсказкой контекста, а не доказательством содержания. "
                     +location_context)
            # Metadata and its derived catalog context must survive a resume from stage 2+.
            db.commit()
        await self._pause_checkpoint()
        if end_stage == 1:
            self._finish_stage_slice(file_id, job_id, 1)
            return
        result={"description":"","objects":[],"tags":[],"scene":"","visible_text":"","adult_content":False,"adult_confidence":0.0,"adult_reason":""}
        transcript=''; thumbnail=''; ocr=''; faces=[]
        if ext in IMAGE:
            if start_stage <= 2 and end_stage >= 2:
                with SessionLocal() as stage_db:
                    stage_media=stage_db.get(MediaFile,file_id)
                    if stage_media: self._stage(stage_db,job_id,stage_media,'preprocessing',12)
                thumbnail=await asyncio.to_thread(self._thumbnail_image,path,file_id)
                with SessionLocal() as preview_db:
                    preview_media=preview_db.get(MediaFile,file_id)
                    if preview_media:
                        preview_media.thumbnail=thumbnail
                        preview_db.commit()
            else:
                thumbnail=media.thumbnail or ''
            if end_stage == 2:
                self._finish_stage_slice(file_id, job_id, 2)
                return
            if start_stage <= 3 and end_stage >= 3:
                with SessionLocal() as stage_db:
                    stage_media=stage_db.get(MediaFile,file_id)
                    if stage_media:
                        ocr_label="OCR — выполнение" if self._ocr_is_enabled() else "OCR отключён — пропуск"
                        self._stage(stage_db,job_id,stage_media,'ocr',28,stage_label=ocr_label)
                ocr, ocr_status, ocr_message = await asyncio.to_thread(extract_ocr_detailed,path)
                if ocr_status == "skipped":
                    final_ocr_label = "OCR отключён — пропуск"
                elif ocr_status in {"error", "unavailable"}:
                    final_ocr_label = f"OCR недоступен — {ocr_message[:300]}"
                else:
                    final_ocr_label = "OCR завершён — текст распознан" if ocr else "OCR завершён — текст не обнаружен"
                with SessionLocal() as stage_db:
                    stage_media=stage_db.get(MediaFile,file_id)
                    if stage_media: self._stage(stage_db,job_id,stage_media,'ocr',32,stage_label=final_ocr_label)
                await self._pause_checkpoint()
                if ocr_status in {"error", "unavailable"}:
                    raise RuntimeError(f"Этап 3/7 остановлен: {ocr_message}")
                if settings.enable_face_detection:
                    faces, face_status, face_message = await asyncio.to_thread(detect_faces_detailed, path)
                    if face_status != "completed":
                        raise RuntimeError(f"Этап 3/7 остановлен: обнаружение лиц не выполнено: {face_message}")
                else:
                    faces = []
                with SessionLocal() as evidence_db:
                    evidence_media=evidence_db.get(MediaFile,file_id)
                    if evidence_media:
                        evidence_media.ocr_text=ocr or ""
                        evidence_media.face_count=len(faces)
                        evidence_db.query(FaceRegion).filter(FaceRegion.file_id==file_id).delete()
                        for idx,face in enumerate(faces[:50]):
                            evidence_db.add(FaceRegion(file_id=file_id,face_index=idx,**face))
                        evidence_db.commit()
                await self._pause_checkpoint()
            else:
                ocr=media.ocr_text or ''
                faces=[]
            if end_stage == 3:
                self._finish_stage_slice(file_id, job_id, 3)
                return
            if start_stage <= 4 and end_stage >= 4:
                with SessionLocal() as stage_db:
                    stage_media=stage_db.get(MediaFile,file_id)
                    if stage_media: self._stage(stage_db,job_id,stage_media,'visual_analysis',48)
                image_context=context
                if ocr:
                    image_context += "\\nТекст, предварительно распознанный OCR: " + ocr[:8000]
                with scheduler.inference_lock():
                    result=await self.ai.describe_image(path, context=image_context)
                await self._pause_checkpoint()
                if not ocr:
                    ocr=str(result.get('visible_text') or '')
            else:
                result={"description":media.description or "", "objects":json.loads(media.objects or "[]"),
                        "tags":json.loads(media.tags or "[]"), "scene":media.scene or "",
                        "visible_text":ocr, "adult_content":bool(media.is_adult),
                        "adult_confidence":float(media.adult_confidence or 0),
                        "adult_reason":media.adult_reason or ""}
        elif ext in VIDEO:
            if start_stage <= 2 and end_stage >= 2:
                with SessionLocal() as stage_db:
                    stage_media=stage_db.get(MediaFile,file_id)
                    if stage_media:
                        whisper_label="Создание миниатюры видео и Whisper" if self._whisper_is_enabled() else "Создание миниатюры видео; Whisper отключён — пропуск"
                        self._stage(stage_db,job_id,stage_media,'transcription',20,stage_label=whisper_label)
                thumbnail = await asyncio.to_thread(self._thumbnail_video, path, file_id)
                with SessionLocal() as preview_db:
                    preview_media = preview_db.get(MediaFile, file_id)
                    if preview_media:
                        preview_media.thumbnail = thumbnail
                        preview_db.commit()
                try:
                    transcript=await self._transcribe(path)
                finally:
                    await asyncio.to_thread(self._release_whisper_model)
                if self._whisper_is_enabled():
                    whisper_result_label = (
                        "Миниатюра видео готова; Whisper завершён — речь распознана"
                        if transcript else "Миниатюра видео готова; Whisper завершён — речь не обнаружена"
                    )
                else:
                    whisper_result_label = "Миниатюра видео готова; Whisper отключён — пропуск"
                with SessionLocal() as evidence_db:
                    evidence_media=evidence_db.get(MediaFile,file_id)
                    if evidence_media:
                        evidence_media.transcript=transcript or ""
                        evidence_db.commit()
                with SessionLocal() as stage_db:
                    stage_media=stage_db.get(MediaFile,file_id)
                    if stage_media: self._stage(stage_db,job_id,stage_media,'transcription',22,stage_label=whisper_result_label)
                await self._pause_checkpoint()
            else:
                transcript=media.transcript or ''
            if end_stage == 2:
                self._finish_stage_slice(file_id, job_id, 2)
                return
            if start_stage <= 4 and end_stage >= 3:
                result=await self._analyze_video(
                    path,context,file_id,duration=float(meta.get('duration') or 0),
                    transcript=transcript,job_id=job_id,
                    existing_ocr=media.ocr_text or "",skip_ocr=start_stage>3,
                    run_vision=end_stage >= 4
                )
                await self._pause_checkpoint()
                transcript=result.pop('transcript','')
                thumbnail=result.pop('thumbnail','')
                ocr=result.pop('ocr_text','')
            else:
                result={"description":media.description or "", "objects":json.loads(media.objects or "[]"),
                        "tags":json.loads(media.tags or "[]"), "scene":media.scene or "",
                        "visible_text":media.ocr_text or "", "adult_content":bool(media.is_adult),
                        "adult_confidence":float(media.adult_confidence or 0),
                        "adult_reason":media.adult_reason or ""}
                thumbnail=media.thumbnail or ''
                ocr=media.ocr_text or ''
            if end_stage == 3:
                self._finish_stage_slice(file_id, job_id, 3)
                return
        else:
            raise ValueError(f'Неподдерживаемый тип файла: {ext}')

        description=(result.get('description') or '').strip()
        all_text='\n'.join(x for x in [description, ocr, transcript, context, ' '.join(result.get('tags') or [])] if x)
        self._check_stop_boundary()
        await self._pause_checkpoint()
        if start_stage <= 4 and end_stage >= 4:
            with SessionLocal() as db:
                media=db.get(MediaFile,file_id)
                self._stage(db,job_id,media,'summarization',62)
                media.description=description
                media.transcript=transcript
                media.ocr_text=ocr
                media.tags=json.dumps(result.get('tags') or [],ensure_ascii=False)
                media.objects=json.dumps(result.get('objects') or [],ensure_ascii=False)
                media.scene=result.get('scene') or ''
                media.thumbnail=thumbnail
                if start_stage <= 3:
                    media.face_count=len(faces)
                adult_confidence = max(0.0, min(1.0, float(result.get('adult_confidence') or 0.0)))
                adult_flag = bool(media.adult_source != 'reviewed' and settings.auto_classify_adult and result.get('adult_content') and adult_confidence >= float(settings.adult_classification_threshold))
                adult_path_tokens = ('18+', '18 plus', 'nsfw', 'adult', 'xxx', 'эротик', 'порно', 'для взрослых')
                path_hint = any(token in path.casefold() for token in adult_path_tokens) and media.adult_source != 'reviewed'
                if path_hint:
                    adult_flag = True
                if adult_flag:
                    media.is_adult = True
                    media.adult_classification = 'confirmed'
                    media.adult_confidence = 1.0 if path_hint else adult_confidence
                    media.adult_reason = ('Обнаружен маркер 18+ в пути каталога.' if path_hint else str(result.get('adult_reason') or 'Автоматическая локальная классификация AI.'))[:1000]
                    media.adult_source = 'folder' if path_hint else 'ai'
                elif media.adult_source != 'reviewed' and settings.auto_classify_adult and result.get("adult_content"):
                    media.is_adult = True
                    media.adult_classification = "suspected"
                    media.adult_confidence = adult_confidence
                    media.adult_reason = str(result.get("adult_reason") or "Нужна ручная проверка.")[:1000]
                    media.adult_source = "ai_suspected"
                db.commit()
            if end_stage == 4:
                self._finish_stage_slice(file_id, job_id, 4)
                return
        else:
            with SessionLocal() as db:
                media=db.get(MediaFile,file_id)
                tags=json.loads(media.tags or "[]")
                result={"description":media.description or "", "objects":json.loads(media.objects or "[]"),
                        "tags":tags, "scene":media.scene or "", "visible_text":media.ocr_text or "",
                        "adult_content":bool(media.is_adult), "adult_confidence":float(media.adult_confidence or 0),
                        "adult_reason":media.adult_reason or ""}
                description=(media.description or '').strip()
                ocr=media.ocr_text or ''
                transcript=media.transcript or ''
                thumbnail=media.thumbnail or ''
        all_text='\n'.join(x for x in [description, ocr, transcript, context, ' '.join(result.get('tags') or [])] if x)
        self._check_stop_boundary()
        await self._pause_checkpoint()

        event_id=None; event_name=''; event_date=''
        if start_stage <= 5 and end_stage >= 5:
            with SessionLocal() as db:
                media=db.get(MediaFile,file_id)
                self._stage(db,job_id,media,'grouping',70)
                media.status='processing'
                media.error=''
                if start_stage <= 3:
                    db.query(FaceRegion).filter(FaceRegion.file_id==file_id).delete()
                    for idx,face in enumerate(faces[:50]):
                        db.add(FaceRegion(file_id=file_id,face_index=idx,**face))
                if media.taken_at:
                    day=media.taken_at.strftime('%Y-%m-%d')
                    event_key=f"catalog:{catalog_id or catalog_path}|day:{day}"
                    event=db.scalar(select(Event).where(Event.event_key==event_key))
                    if not event:
                        event=Event(event_key=event_key,name=f"{catalog_name} · {day}",date_start=media.taken_at,date_end=media.taken_at,description='Автоматически сгруппировано по каталогу и дате съёмки.',source='folder-date')
                        db.add(event); db.flush()
                    else:
                        event.date_start=min(event.date_start or media.taken_at,media.taken_at)
                        event.date_end=max(event.date_end or media.taken_at,media.taken_at)
                    if not db.scalar(select(MediaEvent.id).where(MediaEvent.event_id==event.id,MediaEvent.file_id==file_id)):
                        db.add(MediaEvent(event_id=event.id,file_id=file_id,confidence=0.55))
                    event_id=event.id; event_name=event.name; event_date=day
                tags=result.get('tags') or []
                self._apply_rule_groups(db,media,all_text,tags)
                self._apply_folder_group_membership(db, media)
                group_links=[(row.group_id,db.get(Group,row.group_id).name) for row in db.scalars(select(GroupFile).where(GroupFile.file_id==file_id)).all() if db.get(Group,row.group_id)]
                db.commit()
        else:
            with SessionLocal() as db:
                media=db.get(MediaFile,file_id)
                tags=result.get('tags') or []
                link=db.scalar(select(MediaEvent).where(MediaEvent.file_id==file_id).order_by(MediaEvent.id.desc()).limit(1))
                if link:
                    event=db.get(Event,link.event_id)
                    if event:
                        event_id=event.id
                        event_name=event.name
                        event_date=event.date_start.strftime('%Y-%m-%d') if event.date_start else ''
                group_links=[(row.group_id,db.get(Group,row.group_id).name) for row in db.scalars(select(GroupFile).where(GroupFile.file_id==file_id)).all() if db.get(Group,row.group_id)]
        # AI-based topic assignment consumes the completed OCR/transcript/Vision
        # context. It belongs before vector indexing, not hidden inside that step.
        await self._pause_checkpoint()
        with SessionLocal() as adult_check_db:
            current_media = adult_check_db.get(MediaFile, file_id)
            can_create_ai_groups = bool(current_media and not current_media.is_adult)
        if start_stage <= 5 and end_stage >= 5 and settings.auto_create_groups and can_create_ai_groups:
            await self._create_ai_groups(file_id,context,description,tags)
            await self._pause_checkpoint()
        if end_stage == 5:
            self._finish_stage_slice(file_id, job_id, 5)
            return

        if start_stage <= 6 and end_stage >= 6:
            with SessionLocal() as stage_db:
                stage_media=stage_db.get(MediaFile,file_id)
                if stage_media: self._stage(stage_db,job_id,stage_media,'embedding',78)
            try:
                if not getattr(self.vectors, "client", None):
                    raise RuntimeError(
                        f"Qdrant недоступен: {getattr(self.vectors, 'mode', 'клиент не инициализирован')}"
                    )
                vector=await self.ai.embed(all_text[:16000])
                if not vector:
                    raise RuntimeError("Embedding-модель вернула пустой вектор.")
                await self._pause_checkpoint()
                self.vectors.upsert(file_id,vector,{"path":path,"name":name,"type":'video' if ext in VIDEO else 'image',"tags":result.get('tags') or [],"catalog":catalog_name})
                await self._apply_semantic_groups(file_id,vector)
                await self._pause_checkpoint()
            except ProcessingYield:
                raise
            except Exception as exc:
                with SessionLocal() as stage_db:
                    stage_media=stage_db.get(MediaFile,file_id)
                    if stage_media:
                        self._stage(
                            stage_db, job_id, stage_media, 'embedding', 78,
                            stage_label=f"Embeddings ошибка — {str(exc)[:300]}"
                        )
                raise RuntimeError(f"Этап 6/7 не выполнен: семантический индекс не создан: {exc}") from exc
        if end_stage == 6:
            self._finish_stage_slice(file_id, job_id, 6)
            return

    
    

        with SessionLocal() as stage_db:
            stage_media=stage_db.get(MediaFile,file_id)
            if stage_media: self._stage(stage_db,job_id,stage_media,'graph',92)
        try:
            if not getattr(self.graph, "conn", None):
                raise RuntimeError(
                    f"Kuzu GraphStore недоступен: {getattr(self.graph, 'error', '') or 'соединение не установлено'}"
                )
            self.graph.add_media(str(file_id),path,name,description,catalog_name,catalog_path,tags,event_id,event_name,event_date,objects=result.get('objects') or [],taken_at=(media.taken_at.strftime('%Y-%m-%d') if media.taken_at else ''),gps_lat=media.gps_lat,gps_lon=media.gps_lon)
            for group_id,group_name in group_links: self.graph.add_group_link(str(file_id),str(group_id),group_name)
        except Exception as exc:
            raise RuntimeError(f"Этап 7/7 не выполнен: графовый индекс не обновлён: {exc}") from exc

        await self._pause_checkpoint()
        # Only report "completed" after semantic indexing and graph work have run.
        with SessionLocal() as complete_db:
            completed_media=complete_db.get(MediaFile,file_id)
            completed_job=complete_db.get(Job,job_id)
            if completed_media and completed_job:
                self._stage(complete_db,job_id,completed_media,'completed',100)
                completed_media.status='completed'
                completed_media.progress=100
                completed_media.stage='completed'
                completed_media.error=''
                completed_media.analysis_fingerprint=model_fingerprint
                completed_media.analyzed_at=datetime.utcnow()
                completed_job.status='completed'
                completed_job.stage='completed'
                completed_job.error=''
                completed_job.lease_until=None
                completed_job.heartbeat_at=datetime.utcnow()
                complete_db.commit()
        try:
            from app.services.realtime import hub
            hub.publish_threadsafe({'type':'library.changed','reason':'media-analysis-complete','catalogs':[],'files':[{'id':file_id,'path':path,'name':name,'media_type':'video' if ext in VIDEO else 'image'}]})
        except Exception:
            pass

    def _check_stop_boundary(self):
        # Stop means: finish the current stage safely and then stop before starting another file.
        return

    def _apply_folder_group_membership(self, db, media):
        if not settings.auto_fill_groups:
            return
        path = Path(media.path)
        catalogs = db.scalars(select(Catalog).where(Catalog.enabled.is_(True))).all()
        for catalog in catalogs:
            try:
                root = Path(catalog.path).resolve()
                if path.resolve() == root:
                    continue
                if root not in path.resolve().parents:
                    continue
            except Exception:
                continue
            for folder in path.resolve().parents:
                if folder == root:
                    break
                normalized = os.path.normcase(str(folder))
                group = db.scalar(select(Group).where(Group.kind == 'folder', Group.auto_created_from == normalized))
                if group and group.auto_enabled:
                    if not db.scalar(select(GroupFile.id).where(GroupFile.group_id == group.id, GroupFile.file_id == media.id)):
                        db.add(GroupFile(group_id=group.id, file_id=media.id, source='folder-auto'))
                    if (group.is_adult or any(token in (group.name + ' ' + group.description + ' ' + (group.rules or '')).casefold() for token in ('18+', '18 plus', 'nsfw', 'adult', 'xxx', 'эротик', 'порно', 'для взрослых'))) and not media.is_adult:
                        media.is_adult=True; media.adult_classification='confirmed'; media.adult_source='group'
                        media.adult_confidence=1.0; media.adult_reason='Материал входит в защищённую группу 18+.'

    async def _create_ai_groups(self, file_id, context, description, tags):
        """Ask the local text model for at most two reusable topics; avoid one group per file."""
        if not settings.auto_create_groups:
            return
        # A fixed, broad taxonomy prevents the model from inventing hundreds of
        # near-duplicate micro-groups (for example "grass", "trees", "leaves").
        taxonomy = {
            'Природа': 'Пейзажи, растения, леса, вода, погода и природные явления.',
            'Люди и портреты': 'Люди, портреты, семейные и групповые фотографии.',
            'Животные': 'Домашние и дикие животные, птицы и насекомые.',
            'Город и архитектура': 'Улицы, здания, интерьеры общественных мест и городские виды.',
            'Транспорт': 'Автомобили, мотоциклы, поезда, самолёты и другой транспорт.',
            'Путешествия': 'Поездки, достопримечательности, отдых и туристические места.',
            'Еда': 'Блюда, продукты, напитки и приготовление пищи.',
            'Документы': 'Сканы, чеки, удостоверения, записи и рабочие документы.',
            'Искусство': 'Картины, дизайн, музыка, сцена, творчество и визуальные работы.',
            'Технологии': 'Компьютеры, гаджеты, техника и цифровые устройства.',
            'Спорт': 'Спортивные занятия, соревнования, тренировки и инвентарь.',
            'События': 'Праздники, встречи, концерты и значимые мероприятия.',
            'Дом и интерьер': 'Домашняя обстановка, мебель, декор и бытовые пространства.',
            'Работа и учёба': 'Рабочие процессы, занятия, лекции и учебные материалы.',
        }
        prompt = (
            'Ты классификатор личной медиатеки. Выбери не более двух групп ТОЛЬКО из списка ниже. '
            'Не создавай новые названия, подкатегории, группы по отдельным предметам, датам или именам. '
            'Не создавай группу 18+: приватность обрабатывается отдельно. '
            'Если ни одна группа не подходит, верни пустой массив. Верни строго JSON: '
            '{"groups":[{"name":"точное название из списка","confidence":0.0}]}.\n'
            + '\n'.join(f'- {name}: {description}' for name, description in taxonomy.items())
            + f'\nКонтекст: {context[:1800]}\nОписание: {description[:2500]}\nТеги: {", ".join(map(str, tags[:20]))}'
        )
        try:
            raw = await self.ai.generate(prompt)
            start, end = raw.find('{'), raw.rfind('}') + 1
            data = json.loads(raw[start:end]) if start >= 0 and end > start else None
            if not isinstance(data, dict) or not isinstance(data.get('groups'), list):
                raise ValueError("Текстовая модель вернула некорректный JSON групп.")
            suggestions = data["groups"]
        except Exception as exc:
            raise RuntimeError(f"Этап 5/7: AI-группировка не завершена: {exc}") from exc
        with SessionLocal() as db:
            auto_count = db.scalar(select(__import__('sqlalchemy').func.count(Group.id)).where(Group.is_auto_generated.is_(True), Group.kind == 'semantic')) or 0
            for suggestion in suggestions[:2]:
                if auto_count >= len(taxonomy) or not isinstance(suggestion, dict):
                    break
                name = str(suggestion.get('name') or '').strip()
                if name not in taxonomy:
                    continue
                desc = taxonomy[name]
                confidence = max(0.0, min(1.0, float(suggestion.get('confidence') or 0)))
                if confidence < 0.78:
                    continue
                adult_markers = ('18+', '18 plus', 'nsfw', 'adult', 'xxx', 'эротик', 'порно', 'для взрослых')
                if any(marker in (name + ' ' + desc).casefold() for marker in adult_markers):
                    continue
                folded = ' '.join(name.casefold().split())
                groups = db.scalars(select(Group).where(Group.kind == 'semantic')).all()
                existing = next((g for g in groups if ' '.join(g.name.casefold().split()) == folded), None)
                if existing:
                    group = existing
                else:
                    group = Group(name=name, description=desc or f'Автоматическая тематическая группа: {name}',
                                  kind='semantic', rules='', auto_enabled=bool(settings.auto_fill_groups), threshold=0.82,
                                  is_auto_generated=True, auto_created_from='ai')
                    db.add(group); db.flush(); auto_count += 1
                if settings.auto_fill_groups and group.auto_enabled and not db.scalar(select(GroupFile.id).where(GroupFile.group_id == group.id, GroupFile.file_id == file_id)):
                    db.add(GroupFile(group_id=group.id, file_id=file_id, source='ai-group'))
            db.commit()

    def _apply_rule_groups(self,db,media,text,tags):
        from app.db.models import Group, GroupFile
        if not settings.auto_fill_groups: return
        normalized=(text+' '+' '.join(tags)).casefold()
        for group in db.scalars(select(Group).where(Group.auto_enabled.is_(True))).all():
            if group.kind == 'folder':
                folder_root=(group.rules or '').strip().strip('\"')
                matches=bool(folder_root) and (os.path.normcase(media.path)==os.path.normcase(folder_root) or os.path.normcase(media.path).startswith(os.path.normcase(folder_root.rstrip('/\\')+os.sep)))
                if matches and not db.scalar(select(GroupFile.id).where(GroupFile.group_id==group.id,GroupFile.file_id==media.id)):
                    db.add(GroupFile(group_id=group.id,file_id=media.id,source='folder-rule'))
                continue
            rule_text=' '.join([group.name,group.description,group.rules or '']).casefold()
            tokens=[x.strip('.,:;!?()[]{}"\'') for x in rule_text.split() if len(x.strip())>=4]
            hits=sum(1 for token in set(tokens) if token in normalized)
            score=hits/max(1,min(8,len(set(tokens))))
            if score >= max(0.1,min(1.0,group.threshold)):
                if not db.scalar(select(GroupFile.id).where(GroupFile.group_id==group.id,GroupFile.file_id==media.id)):
                    db.add(GroupFile(group_id=group.id,file_id=media.id,source='rules'))
                if (group.is_adult or any(token in (group.name + ' ' + group.description + ' ' + (group.rules or '')).casefold() for token in ('18+', '18 plus', 'nsfw', 'adult', 'xxx', 'эротик', 'порно', 'для взрослых'))) and not media.is_adult:
                    media.is_adult=True; media.adult_classification='confirmed'; media.adult_source='group'
                    media.adult_confidence=1.0; media.adult_reason='Материал добавлен в защищённую группу 18+.'

    async def _apply_semantic_groups(self,file_id,vector):
        # Optional semantic group auto-assignment; group vectors are cached for this run.
        if not settings.auto_fill_groups: return
        import math
        from app.db.models import Group, GroupFile
        with SessionLocal() as db:
            groups=db.scalars(select(Group).where(Group.auto_enabled.is_(True),Group.kind=='semantic')).all()
            for group in groups:
                prompt=f"{group.name}. {group.description}. Правила: {group.rules}. Примеры содержания этой группы."
                key=(settings.embedding_model,group.id,group.name,group.description,group.rules)
                if key not in self._group_vectors:
                    self._group_vectors[key] = await self.ai.embed(prompt)
                gv=self._group_vectors[key]
                if len(gv)!=len(vector): continue
                dot=sum(a*b for a,b in zip(gv,vector)); na=math.sqrt(sum(a*a for a in gv)); nb=math.sqrt(sum(b*b for b in vector))
                score=dot/(na*nb) if na and nb else 0
                if score >= group.threshold:
                    if not db.scalar(select(GroupFile.id).where(GroupFile.group_id==group.id,GroupFile.file_id==file_id)):
                        db.add(GroupFile(group_id=group.id,file_id=file_id,source='semantic'))
                    if group.is_adult:
                        media = db.get(MediaFile, file_id)
                        if media and not media.is_adult:
                            media.is_adult=True; media.adult_classification='confirmed'; media.adult_source='group'
                            media.adult_confidence=1.0; media.adult_reason='Материал добавлен в защищённую группу 18+.'
            db.commit()

    async def _analyze_video(self,path,context,file_id,duration=0.0,transcript='',job_id=None,existing_ocr='',skip_ocr=False):
        """Video pipeline: extract timed speech, then frames/OCR, then Ollama Vision."""
        frame_dir=resolve_data_path(settings.data_dir)/'frames'/str(file_id)
        frame_dir.mkdir(parents=True,exist_ok=True)
        for old in frame_dir.glob('*.jpg'):
            try: old.unlink()
            except OSError: pass
        frames=[]
        try:
            await self._pause_checkpoint()
            frames=await asyncio.to_thread(
                scene_frames, path, str(frame_dir),
                interval_seconds=max(1,int(settings.video_frame_interval)),
                max_frames=max(1,min(100,int(settings.video_max_frames))),
                min_scene_seconds=float(settings.scene_min_seconds),
                threshold=float(settings.scene_detection_threshold),
                use_scenes=bool(settings.enable_scene_detection),
                duration_seconds=float(duration or 0),
            )
            await self._pause_checkpoint()
            if not frames:
                raise RuntimeError("FFmpeg не смог извлечь кадры. Проверь модуль FFmpeg и доступность исходного видео.")

            if job_id is not None and not skip_ocr:
                with SessionLocal() as stage_db:
                    stage_media=stage_db.get(MediaFile,file_id)
                    if stage_media:
                        self._stage(stage_db,job_id,stage_media,'video_frames',30)

            # Remove nearly identical frames before expensive OCR/Vision calls.
            unique=[]; hashes=[]
            try:
                import imagehash
                for frame_path,stamp in frames:
                    try:
                        with Image.open(frame_path) as image:
                            current=imagehash.phash(image)
                        if any((current-old) <= 5 for old in hashes):
                            Path(frame_path).unlink(missing_ok=True)
                            continue
                        hashes.append(current)
                        unique.append((frame_path,stamp))
                    except Exception:
                        unique.append((frame_path,stamp))
            except Exception:
                unique=frames

            if not unique:
                raise RuntimeError("После удаления повторяющихся кадров не осталось кадров для анализа.")

            # Generate the poster immediately; gallery/timeline do not wait for AI.
            thumb_dir=resolve_data_path(settings.data_dir)/'thumbnails'
            thumb_dir.mkdir(parents=True,exist_ok=True)
            target=thumb_dir/f'{file_id}.jpg'
            with Image.open(unique[0][0]) as image:
                image.thumbnail((720,720))
                image.convert('RGB').save(target,'JPEG',quality=84,optimize=True)
            thumb=target.name
            with SessionLocal() as preview_db:
                preview_media=preview_db.get(MediaFile,file_id)
                if preview_media:
                    preview_media.thumbnail=thumb
                    preview_db.commit()

            # OCR comes before Vision. On a stage-4 retry, reuse the durable OCR
            # evidence instead of paying to recognize every video frame again.
            ocr_parts=[]
            if skip_ocr:
                ocr_context=existing_ocr or ""
                final_ocr_label="OCR сохранён на предыдущем запуске"
            else:
                if settings.enable_ocr and not self._ocr_is_enabled():
                    raise RuntimeError(
                        "Этап 3/7 остановлен: OCR включён в настройках, но модуль Tesseract отключён или недоступен."
                    )
                if job_id is not None:
                    with SessionLocal() as stage_db:
                        stage_media=stage_db.get(MediaFile,file_id)
                        if stage_media:
                            label="OCR — распознавание текста в кадрах" if self._ocr_is_enabled() else "Кадры извлечены; OCR отключён"
                            self._stage(stage_db,job_id,stage_media,'ocr',38,stage_label=label)
                ocr_failures=[]
                if self._ocr_is_enabled():
                    for frame_path,stamp in unique:
                        await self._pause_checkpoint()
                        frame_text,ocr_status,ocr_message=await asyncio.to_thread(extract_ocr_detailed,frame_path)
                        await self._pause_checkpoint()
                        if ocr_status in {"error","unavailable"}:
                            ocr_failures.append(ocr_message)
                        elif frame_text:
                            ocr_parts.append(f"[{int(stamp)}s] {frame_text}")
                    final_ocr_label = (
                        f"OCR ошибка — {ocr_failures[0][:300]}" if ocr_failures
                        else "Кадры извлечены; OCR завершён, текст распознан" if ocr_parts
                        else "Кадры извлечены; OCR завершён, текст не обнаружен"
                    )
                else:
                    final_ocr_label = "Кадры извлечены; OCR отключён"
                ocr_context='\n'.join(ocr_parts)
                with SessionLocal() as evidence_db:
                    evidence_media=evidence_db.get(MediaFile,file_id)
                    if evidence_media:
                        evidence_media.transcript=transcript or ""
                        evidence_media.ocr_text=ocr_context
                        evidence_media.thumbnail=thumb
                        evidence_db.commit()
                if job_id is not None:
                    with SessionLocal() as stage_db:
                        stage_media=stage_db.get(MediaFile,file_id)
                        if stage_media: self._stage(stage_db,job_id,stage_media,'ocr',40,stage_label=final_ocr_label)
                if ocr_failures:
                    raise RuntimeError(
                        "Этап 3/7 остановлен: OCR завершился с ошибкой хотя бы на одном кадре: "
                        + "; ".join(ocr_failures[:3])
                    )

            # Only now load the Ollama Vision model. Whisper was explicitly
            # released before entering this method.
            if job_id is not None:
                with SessionLocal() as stage_db:
                    stage_media=stage_db.get(MediaFile,file_id)
                    if stage_media:
                        self._stage(stage_db,job_id,stage_media,'visual_analysis',48)
            descriptions=[]
            speech_context=transcript[:10000] if transcript else "Whisper отключён или речь не обнаружена."
            for frame_path,stamp in unique:
                await self._pause_checkpoint()
                nearby_context=""
                if ocr_context:
                    nearby_context="\\nТекст OCR из кадров с таймкодами:\\n"+ocr_context[:7000]
                frame_context=(
                    context
                    + f"\\nТаймкод кадра: {int(stamp)} секунд."
                    + "\\nПредварительная транскрипция речи с таймкодами:\\n"
                    + speech_context
                    + nearby_context
                )
                with scheduler.inference_lock():
                    description=await self.ai.describe_image(frame_path,context=frame_context)
                visual_text=(description.get('description') or '').strip()
                if visual_text:
                    descriptions.append(f"[{int(stamp)}s] {visual_text}")
                await self._pause_checkpoint()

            if not descriptions:
                raise RuntimeError("Ollama Vision не вернула описание ни одного кадра. Проверь адрес Ollama и назначенную Vision-модель.")

            # The final text-model pass now has the complete evidence set:
            # timestamps, speech, on-screen OCR and per-frame visual descriptions.
            if job_id is not None:
                with SessionLocal() as stage_db:
                    stage_media=stage_db.get(MediaFile,file_id)
                    if stage_media:
                        self._stage(stage_db,job_id,stage_media,'summarization',60)
            prompt=(
                "Суммируй видео для личного архива на русском языке. Верни строго JSON: "
                "description, tags, objects, scene, adult_content (true только при явной наготе/сексуальном контенте для взрослых), "
                "adult_confidence (0..1), adult_reason. Не считай купальники, обычную одежду и медицинские/художественные изображения 18+. "
                "Не выдумывай место, личности или события. Отмечай неопределённость.\n"
                +context
                +"\\nКадры с таймкодами:\\n"+'\\n'.join(descriptions)
                +"\\nРечь Whisper с таймкодами:\\n"+(transcript[:18000] or "[транскрипция не получена]")
                +"\\nТекст OCR с таймкодами:\\n"+(ocr_context[:12000] or "[текст на кадрах не обнаружен]")
            )
            await self._pause_checkpoint()
            with scheduler.inference_lock():
                raw=await self.ai.generate(prompt)
            await self._pause_checkpoint()
            summary=self.ai.parse_json(raw)
            summary['transcript']=transcript
            summary['thumbnail']=thumb
            summary['ocr_text']=ocr_context
            summary['scene_frames']=[int(stamp) for _,stamp in unique]
            return summary
        finally:
            # Temporary frame files are disposable. Do not retain hundreds of
            # extracted images when a user resets or a model call fails.
            for frame_path,_stamp in frames:
                try: Path(frame_path).unlink(missing_ok=True)
                except OSError: pass
            try: frame_dir.rmdir()
            except OSError: pass

    async def _transcribe(self,path):
        engine = "Whisper"
        try:
            from app.services.modules import module_registry
            registry=module_registry.state
            engine=registry.get('audio_engine','faster_whisper')
            model_name=settings.whisper_model
            if not module_registry.is_enabled(engine if engine in {'faster_whisper','whisperx','vosk','whisper_cpp'} else 'faster_whisper'):return ''
            # faster-whisper / WhisperX use CUDA through CTranslate2. Strict GPU
            # mode must never silently select CPU or use a CPU-only audio engine.
            compute_mode=getattr(settings,'compute_device_mode','auto')
            if compute_mode=='gpu' and engine in {'whisper_cpp','vosk'}:
                raise RuntimeError(f'В режиме GPU выбранный Whisper движок {engine} не использует CUDA в текущей конфигурации. Выбери faster-whisper/WhisperX с CUDA либо режим CPU/авто.')
            whisper_device='cpu'
            whisper_compute='int8'
            if compute_mode in {'auto','gpu','balanced'} and engine in {'faster_whisper','whisperx'}:
                try:
                    import ctranslate2
                    cuda_devices=int(ctranslate2.get_cuda_device_count())
                except Exception as exc:
                    cuda_devices=0
                    if compute_mode=='gpu':
                        raise RuntimeError(f'GPU Whisper требует CUDA-сборку CTranslate2. Сейчас CUDA недоступна: {exc}') from exc
                from app.services.resource_scheduler import scheduler
                snap=scheduler.snapshot()
                free_vram=(snap.gpu_total_mb-snap.gpu_used_mb) if snap.gpu_total_mb is not None and snap.gpu_used_mb is not None else 0
                required=max(settings.resource_gpu_free_mb,1200)
                if compute_mode=='gpu' and cuda_devices<1:
                    raise RuntimeError('GPU Whisper требует CUDA-сборку CTranslate2 и совместимые CUDA/cuDNN runtime-библиотеки. Установка PyTorch сама по себе этого не гарантирует.')
                if compute_mode=='gpu' and free_vram<required:
                    raise RuntimeError(f'Недостаточно свободной VRAM для Whisper GPU: {free_vram} МБ, требуется {required} МБ.')
                if cuda_devices>0 and free_vram>=required:
                    whisper_device='cuda'; whisper_compute='float16'
            if engine=='whisperx':
                import whisperx
                cache_key=f'whisperx:{model_name}:{whisper_device}:{whisper_compute}'
                if self._whisper_model is None or self._whisper_name!=cache_key:
                    try:
                        self._whisper_model=await asyncio.to_thread(whisperx.load_model,model_name,whisper_device,compute_type=whisper_compute)
                    except Exception as exc:
                        if getattr(settings,'compute_device_mode','auto')=='gpu':
                            raise RuntimeError(f'GPU WhisperX недоступен: нужна CUDA-сборка CTranslate2 и совместимые CUDA/cuDNN runtime-библиотеки. CPU fallback отключён в режиме GPU. Причина: {exc}') from exc
                        whisper_device='cpu'; whisper_compute='int8'; cache_key=f'whisperx:{model_name}:cpu:int8'
                        self._whisper_model=await asyncio.to_thread(whisperx.load_model,model_name,'cpu',compute_type='int8')
                    self._whisper_name=cache_key
                def run_whisperx():
                    result=self._whisper_model.transcribe(path,batch_size=2)
                    language=result.get('language','unknown')
                    hf_token=os.environ.get('HF_TOKEN') or os.environ.get('HUGGINGFACE_TOKEN')
                    # WhisperX diarization is optional and requires Hugging Face model access.
                    if hf_token and result.get('segments'):
                        try:
                            audio=whisperx.load_audio(path)
                            align_model,metadata=whisperx.load_align_model(language_code=language,device=whisper_device)
                            aligned=whisperx.align(result['segments'],align_model,metadata,audio,whisper_device,return_char_alignments=False)
                            diarization_model=whisperx.DiarizationPipeline(use_auth_token=hf_token,device=whisper_device)
                            diarized=diarization_model(audio)
                            result=whisperx.assign_word_speakers(diarized,aligned)
                        except Exception as diarization_error:
                            logger.warning('WhisperX diarization недоступна для %s: %s. Сохраняю транскрипцию без speaker labels.',path,diarization_error)
                    lines=[]
                    for segment in result.get('segments',[]):
                        start=float(segment.get('start') or 0)
                        end=float(segment.get('end') or start)
                        spoken=str(segment.get('text') or '').strip()
                        speaker=str(segment.get('speaker') or '').strip()
                        if spoken:
                            label=f"[{speaker}] " if speaker else ""
                            lines.append(f"{start:.2f}-{end:.2f}: {label}{spoken}")
                    return '\n'.join(lines),language
                text,language=await asyncio.to_thread(run_whisperx)
                return f"[language: {language}]\n{text}" if text else ''
            if engine=='vosk':
                import wave, tempfile
                from vosk import Model, KaldiRecognizer
                model_dir=registry.get('paths',{}).get('vosk')
                if not model_dir or not Path(model_dir).is_dir():return ''
                def run_vosk():
                    with tempfile.NamedTemporaryFile(suffix='.wav',delete=False) as tmp: wav=tmp.name
                    try:
                        subprocess.run([module_registry.binary_path('ffmpeg','ffmpeg'),'-y','-i',str(path),'-ac','1','-ar','16000','-f','wav',wav],capture_output=True,timeout=900,check=True)
                        model=Model(str(model_dir));wf=wave.open(wav,'rb');rec=KaldiRecognizer(model,wf.getframerate());parts=[]
                        while True:
                            data=wf.readframes(4000)
                            if not data:break
                            if rec.AcceptWaveform(data):parts.append(json.loads(rec.Result()).get('text',''))
                        parts.append(json.loads(rec.FinalResult()).get('text',''));wf.close()
                        return ' '.join(x for x in parts if x)
                    finally:Path(wav).unlink(missing_ok=True)
                text=await asyncio.to_thread(run_vosk)
                return text
            if engine=='whisper_cpp':
                binary=registry.get('paths',{}).get('whisper_cpp') or shutil.which('whisper-cli')
                runtime=Path(os.environ.get('ROSH_PROJECT_ROOT') or Path(__file__).resolve().parents[3]) / '.runtime' / 'models'
                model=runtime/f'ggml-{model_name}.bin'
                if not binary or not Path(binary).is_file() or not model.is_file():return ''
                def run_cpp():
                    p=subprocess.run([str(binary),'-m',str(model),'-f',str(path),'-nt','-np'],capture_output=True,text=True,timeout=1800,check=False)
                    return (p.stdout or '').strip() if p.returncode==0 else ''
                return await asyncio.to_thread(run_cpp)
            from faster_whisper import WhisperModel
            cache_key=f'faster-whisper:{model_name}:{whisper_device}:{whisper_compute}'
            if self._whisper_model is None or self._whisper_name!=cache_key:
                try:
                    self._whisper_model=await asyncio.to_thread(WhisperModel,model_name,device=whisper_device,compute_type=whisper_compute)
                except Exception as exc:
                    if getattr(settings,'compute_device_mode','auto')=='gpu':
                        raise RuntimeError(f'GPU Whisper недоступен: нужна CUDA-сборка CTranslate2 и совместимые CUDA/cuDNN runtime-библиотеки. CPU fallback отключён в режиме GPU. Причина: {exc}') from exc
                    whisper_device='cpu'; whisper_compute='int8'; cache_key=f'faster-whisper:{model_name}:cpu:int8'
                    self._whisper_model=await asyncio.to_thread(WhisperModel,model_name,device='cpu',compute_type='int8')
                self._whisper_name=cache_key
            def run():
                segments,info=self._whisper_model.transcribe(path,language=None,vad_filter=True,beam_size=3)
                return '\n'.join(f"{s.start:.2f}-{s.end:.2f}: {s.text.strip()}" for s in segments),info.language
            text,language=await asyncio.to_thread(run)
            return f"[language: {language}]\n{text}" if text else ''
        except Exception as exc:
            logger.exception('Ошибка транскрибации %s: %s',path,exc)
            raise RuntimeError(f'Ошибка {engine} для файла {Path(path).name}: {exc}') from exc

processor=Processor()
