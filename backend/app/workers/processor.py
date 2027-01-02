# SPDX-License-Identifier: GPL-3.0-only
import asyncio, hashlib, json, os, shutil, subprocess, logging, time, traceback
from datetime import datetime, timedelta
from pathlib import Path
from PIL import Image, ImageOps
from sqlalchemy import select, or_, and_, func, case
from app.db.database import SessionLocal
from app.db.models import MediaFile, Job, Catalog, Group, GroupFile, Event, MediaEvent, FaceRegion, FaceProfile, MediaOCRBlock, TranscriptSegment, ProcessingStageRecord, ArchiveGroupingState
from app.services.ai import OllamaService, VisionAnalysisError
from app.services.stores import VectorStore, GraphStore
from app.services.metadata import extract_metadata, IMAGE_EXT, VIDEO_EXT, AUDIO_EXT
from app.services.analysis import extract_ocr, extract_ocr_detailed, detect_faces_detailed
from app.core.config import settings, resolve_data_path
from app.services.resource_scheduler import scheduler
from app.services.processing_scope import processing_scope, catalog_path_filter, catalog_id_for_path
from app.services.advanced_media import scene_frames
from app.services.modules import module_registry
from app.services.analytics import record_operation, record_operation_in_session
from app.services.runtime_config_guard import apply_pending_runtime_config
from app.services.face_stage import face_stage_media_types, face_stage_skip_reason

IMAGE = IMAGE_EXT
VIDEO = VIDEO_EXT
AUDIO = AUDIO_EXT
logger = logging.getLogger(__name__)


def _is_deterministic_worker_bug(error: BaseException) -> bool:
    """Programming name-resolution failures must not be replayed against every file."""
    return isinstance(error, NameError)


from app.workers.processing_pipeline import ProcessingPipelineMixin, ProcessingYield, ProcessingReset, _STAGE_PROGRESS
from app.services.archive_grouping import archive_grouping_scope_key, archive_grouping_catalog_scopes
from app.workers.face_worker import face_worker
class Processor(ProcessingPipelineMixin):
    def __init__(self):
        self.paused = False
        self.stop_requested = False
        self.running = False
        self.current = None
        self.reset_target_job_id = None
        self.reset_target_stage = 1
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
        self._last_logged_catalog_stage: tuple[int | None, int] | None = None
        self._last_archive_grouping_gate: str | None = None
        self._active_model_stage_key: tuple[int | None, int] | None = None
        self._catalog_stage_clock_key: tuple[int | None, int] | None = None
        self._catalog_stage_started_at: float | None = None
        self._notification_run_had_work = False
        self._last_face_stage8_log_signature = None
        self._last_face_stage8_log_at = 0.0

    def _analysis_completion_snapshot(self, catalog_id=None) -> dict | None:
        """Return a stable completed-run signature only when all file jobs are terminal."""
        with SessionLocal() as db:
            scope_filter = catalog_path_filter(db, catalog_id)
            latest_jobs = (
                select(
                    Job.file_id.label("file_id"),
                    func.max(Job.id).label("job_id"),
                )
                .group_by(Job.file_id)
                .subquery()
            )
            jobs_query = (
                select(
                    func.count(Job.id),
                    func.max(Job.id),
                    func.max(Job.updated_at),
                    func.sum(case((Job.status.in_(("queued", "processing", "retry_wait")), 1), else_=0)),
                    func.sum(case((Job.status.in_(("error", "failed", "cancelled")), 1), else_=0)),
                )
                .select_from(Job)
                .join(
                    latest_jobs,
                    and_(
                        latest_jobs.c.job_id == Job.id,
                        latest_jobs.c.file_id == Job.file_id,
                    ),
                )
                .join(MediaFile, MediaFile.id == Job.file_id)
            )
            if scope_filter is not None:
                jobs_query = jobs_query.where(scope_filter)
            total, max_job_id, max_job_updated, active_jobs, job_errors = db.execute(jobs_query).one()
            total = int(total or 0)
            if total <= 0 or int(active_jobs or 0) > 0:
                return None

            stage8_query = (
                select(
                    func.max(ProcessingStageRecord.updated_at),
                    func.sum(case((ProcessingStageRecord.status == "failed", 1), else_=0)),
                    func.sum(case((ProcessingStageRecord.status == "completed", 1), else_=0)),
                )
                .select_from(ProcessingStageRecord)
                .join(Job, Job.id == ProcessingStageRecord.job_id)
                .join(
                    latest_jobs,
                    and_(
                        latest_jobs.c.job_id == Job.id,
                        latest_jobs.c.file_id == Job.file_id,
                    ),
                )
                .join(MediaFile, MediaFile.id == Job.file_id)
                .where(ProcessingStageRecord.stage_index == 8)
            )
            if scope_filter is not None:
                stage8_query = stage8_query.where(scope_filter)
            stage8_updated, stage8_errors, stage8_completed = db.execute(stage8_query).one()
            catalog = db.get(Catalog, int(catalog_id)) if catalog_id is not None else None
            label = catalog.name if catalog else "Вся библиотека"
            errors = int(job_errors or 0) + int(stage8_errors or 0)
            signature_payload = {
                "scope": int(catalog_id) if catalog_id is not None else "all",
                "total_jobs": total,
                "max_job_id": int(max_job_id or 0),
                "job_updated": max_job_updated.isoformat() if max_job_updated else "",
                "stage8_updated": stage8_updated.isoformat() if stage8_updated else "",
                "job_errors": int(job_errors or 0),
                "stage8_errors": int(stage8_errors or 0),
                "stage8_completed": int(stage8_completed or 0),
            }
            signature = hashlib.sha256(
                json.dumps(signature_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
            ).hexdigest()
            return {
                "signature": signature,
                "scope_key": str(catalog_id) if catalog_id is not None else "all",
                "catalog_name": label,
                "total_jobs": total,
                "errors": errors,
            }

    async def _notify_analysis_completion(self, catalog_id=None) -> None:
        try:
            snapshot = await asyncio.to_thread(self._analysis_completion_snapshot, catalog_id)
            if not snapshot:
                return
            errors = int(snapshot["errors"])
            title = "Анализ завершён" if errors == 0 else "Анализ завершён с ошибками"
            message = (
                f"{snapshot['catalog_name']} · 9/9 этапов · "
                f"задач: {snapshot['total_jobs']} · ошибок: {errors}"
            )
            from app.services.system_notifications import notify_analysis_completed
            shown = await asyncio.to_thread(
                notify_analysis_completed,
                snapshot["scope_key"],
                snapshot["signature"],
                title=title,
                message=message,
            )
            if shown:
                logger.info(
                    "[SYSTEM_EVENT] Windows analysis completion notification shown: scope=%s jobs=%s errors=%s",
                    snapshot["scope_key"],
                    snapshot["total_jobs"],
                    errors,
                )
        except Exception:
            logger.exception("Could not finalize GraphSieve analysis completion notification.")

    def _stage7_ready_media_ids(
        self,
        catalog_id=None,
        media_types: tuple[str, ...] = ("image", "video"),
    ) -> list[int]:
        """Get visible files with a durable stage-7 success, respecting catalog ownership."""
        allowed_types = tuple(str(value).lower() for value in media_types if str(value).lower() in {"image", "video"})
        if not allowed_types:
            return []
        with SessionLocal() as db:
            latest_jobs = (
                select(func.max(Job.id).label("job_id"), Job.file_id.label("file_id"))
                .group_by(Job.file_id)
                .subquery()
            )
            query = (
                select(MediaFile.id)
                .join(latest_jobs, latest_jobs.c.file_id == MediaFile.id)
                .join(Job, Job.id == latest_jobs.c.job_id)
                .outerjoin(
                    ProcessingStageRecord,
                    (ProcessingStageRecord.job_id == Job.id)
                    & (ProcessingStageRecord.stage_index == 7),
                )
                .where(
                    MediaFile.is_missing.is_(False),
                    MediaFile.is_hidden.is_(False),
                    MediaFile.media_type.in_(allowed_types),
                    Job.status == "completed",
                    or_(
                        ProcessingStageRecord.status.in_(("completed", "skipped")),
                        and_(
                            ProcessingStageRecord.id.is_(None),
                            MediaFile.status == "completed",
                            MediaFile.analysis_fingerprint != "",
                        ),
                    ),
                )
            )
            scope_filter = catalog_path_filter(db, catalog_id)
            if scope_filter is not None:
                query = query.where(scope_filter)
            # A parent catalog never owns files assigned to an enabled nested catalog.
            if catalog_id is not None:
                selected_catalog = db.get(Catalog, int(catalog_id))
                parent_root = (
                    os.path.normcase(os.path.abspath(str(selected_catalog.path or "")))
                    if selected_catalog else ""
                )
                if parent_root:
                    children = db.scalars(select(Catalog).where(
                        Catalog.enabled.is_(True),
                        Catalog.id != int(catalog_id),
                    )).all()
                    for child in children:
                        child_root = os.path.normcase(os.path.abspath(str(child.path or "")))
                        if not child_root or child_root == parent_root:
                            continue
                        try:
                            if os.path.commonpath((child_root, parent_root)) != parent_root:
                                continue
                        except (OSError, ValueError):
                            continue
                        query = query.where(MediaFile.path != child_root)
                        for separator in {os.sep, "/", "\\\\"}:
                            prefix = child_root if child_root.endswith(separator) else child_root + separator
                            query = query.where(~MediaFile.path.startswith(prefix, autoescape=True))
            return [int(value) for value in db.scalars(query.order_by(MediaFile.id)).all()]

    def _completed_stage7_media_ids(self, catalog_id=None) -> list[int]:
        """Get only media types supported by the current face-recognition settings."""
        from app.services.face_recognition_settings import get_face_recognition_settings
        from app.services.face_stage import face_stage_media_types

        recognition = get_face_recognition_settings()
        return self._stage7_ready_media_ids(
            catalog_id,
            face_stage_media_types(bool(recognition.get("video_enabled"))),
        )

    def _mark_disabled_face_videos_skipped(self, catalog_id=None) -> int:
        """Persist a visible skipped Stage-8 result for completed videos when video search is off."""
        from app.services.face_recognition_settings import get_face_recognition_settings
        from app.services.face_stage import face_stage_skip_reason

        recognition = get_face_recognition_settings()
        if not settings.enable_face_detection or recognition.get("video_enabled"):
            return 0
        video_ids = self._stage7_ready_media_ids(catalog_id, ("video",))
        if not video_ids:
            return 0
        message = face_stage_skip_reason("video", video_enabled=False)
        now = datetime.utcnow()
        skipped = 0
        with SessionLocal() as db:
            for offset in range(0, len(video_ids), 500):
                media_rows = db.scalars(
                    select(MediaFile).where(MediaFile.id.in_(video_ids[offset:offset + 500]))
                ).all()
                for media in media_rows:
                    latest_job_id = db.scalar(
                        select(func.max(Job.id)).where(Job.file_id == media.id)
                    )
                    if not latest_job_id:
                        continue
                    record = db.scalar(select(ProcessingStageRecord).where(
                        ProcessingStageRecord.job_id == latest_job_id,
                        ProcessingStageRecord.stage_index == 8,
                    ))
                    if record is not None and record.status in {"completed", "failed"}:
                        continue
                    if record is None:
                        record = ProcessingStageRecord(
                            job_id=latest_job_id,
                            file_id=media.id,
                            stage_index=8,
                            stage_key="face_ai",
                            status="skipped",
                            message=message,
                            started_at=now,
                            completed_at=now,
                        )
                        db.add(record)
                    else:
                        record.stage_key = "face_ai"
                        record.status = "skipped"
                        record.message = message
                        record.completed_at = now
                        record.updated_at = now
                    media.status = "completed"
                    media.progress = 100
                    media.stage = "completed"
                    media.error = ""
                    media.analysis_error = ""
                    skipped += 1
            db.commit()
        return skipped

    @staticmethod
    def _mark_face_stage_completed    def _completed_stage7_media_ids(self, catalog_id=None) -> list[int]:
        """Get only visible images/videos with durable successful stage-7 records."""
        with SessionLocal() as db:
            latest_jobs = (
                select(func.max(Job.id).label("job_id"), Job.file_id.label("file_id"))
                .group_by(Job.file_id)
                .subquery()
            )
            query = (
                select(MediaFile.id)
                .join(latest_jobs, latest_jobs.c.file_id == MediaFile.id)
                .join(Job, Job.id == latest_jobs.c.job_id)
                .outerjoin(
                    ProcessingStageRecord,
                    (ProcessingStageRecord.job_id == Job.id)
                    & (ProcessingStageRecord.stage_index == 7),
                )
                .where(
                    MediaFile.is_missing.is_(False),
                    MediaFile.is_hidden.is_(False),
                    MediaFile.media_type.in_(("image", "video")),
                    Job.status == "completed",
                    or_(
                        ProcessingStageRecord.status.in_(("completed", "skipped")),
                        # Backfill media completed by older seven-stage releases.
                        and_(
                            ProcessingStageRecord.id.is_(None),
                            MediaFile.status == "completed",
                            MediaFile.analysis_fingerprint != "",
                        ),
                    ),
                )
            )
            scope_filter = catalog_path_filter(db, catalog_id)
            if scope_filter is not None:
                query = query.where(scope_filter)
            # Match archive grouping's catalog partitioning: a parent catalog
            # never owns files assigned to an enabled nested catalog.
            if catalog_id is not None:
                selected_catalog = db.get(Catalog, int(catalog_id))
                parent_root = (
                    os.path.normcase(os.path.abspath(str(selected_catalog.path or "")))
                    if selected_catalog else ""
                )
                if parent_root:
                    children = db.scalars(select(Catalog).where(
                        Catalog.enabled.is_(True),
                        Catalog.id != int(catalog_id),
                    )).all()
                    for child in children:
                        child_root = os.path.normcase(os.path.abspath(str(child.path or "")))
                        if not child_root or child_root == parent_root:
                            continue
                        try:
                            if os.path.commonpath((child_root, parent_root)) != parent_root:
                                continue
                        except (OSError, ValueError):
                            continue
                        query = query.where(MediaFile.path != child_root)
                        for separator in {os.sep, "/", "\\\\"}:
                            prefix = child_root if child_root.endswith(separator) else child_root + separator
                            query = query.where(~MediaFile.path.startswith(prefix, autoescape=True))
            return [int(value) for value in db.scalars(query.order_by(MediaFile.id)).all()]

    @staticmethod
    def _mark_face_stage_completed(file_ids) -> int:
        """Commit final 100% file status only after all stage-8 face vectors are ready."""
        ids = sorted({int(value) for value in (file_ids or []) if str(value).isdigit()})
        changed = 0
        with SessionLocal() as db:
            for offset in range(0, len(ids), 500):
                rows = db.scalars(select(MediaFile).where(MediaFile.id.in_(ids[offset:offset + 500]))).all()
                for media in rows:
                    if media.status != "completed" or int(media.progress or 0) < 100:
                        media.status = "completed"
                        media.progress = 100
                        media.stage = "completed"
                        media.error = ""
                        media.analysis_error = ""
                        changed += 1
                    latest_job_id = db.scalar(select(func.max(Job.id)).where(Job.file_id == media.id))
                    if latest_job_id:
                        stage_record = db.scalar(select(ProcessingStageRecord).where(
                            ProcessingStageRecord.job_id == latest_job_id,
                            ProcessingStageRecord.stage_index == 8,
                        ))
                        if stage_record:
                            completed_at = datetime.utcnow()
                            stage_record.stage_key = "face_ai"
                            stage_record.status = "completed"
                            stage_record.completed_at = completed_at
                            stage_record.message = "Распознавание и сопоставление лиц завершены: YuNet + AdaFace 512D + HDBSCAN."
            db.commit()
        return changed

    def _sync_face_stage_graph(self, file_ids) -> None:
        """Refresh Kùzu PersonNode/APPEARS_IN links and Qdrant people payload after stage 8."""
        ids = sorted({int(value) for value in (file_ids or []) if str(value).isdigit()})
        if not ids:
            return
        people_by_file = {media_id: [] for media_id in ids}
        with SessionLocal() as db:
            rows = db.execute(
                select(FaceRegion.file_id, FaceProfile.id, FaceProfile.name)
                .join(FaceProfile, FaceProfile.id == FaceRegion.profile_id)
                .where(
                    FaceRegion.file_id.in_(ids),
                    FaceRegion.status == "clustered",
                    FaceRegion.profile_id.is_not(None),
                    FaceProfile.name != "",
                )
                .distinct()
                .order_by(FaceProfile.id)
            ).all()
            for media_id, profile_id, name in rows:
                people_by_file.setdefault(int(media_id), []).append({
                    "id": str(profile_id),
                    "name": str(name or ""),
                })

        for media_id, people in people_by_file.items():
            try:
                # people=[] intentionally removes stale person edges from files
                # where Vision rejected all detections.
                self.graph.add_multimodal_context(str(media_id), people=people)
            except Exception:
                logger.warning(
                    "Kùzu face/person graph synchronization failed for media_id=%s",
                    media_id,
                    exc_info=True,
                )
            try:
                self.vectors.update_payload(media_id, {
                    "people": people,
                    "people_names": [item["name"] for item in people],
                })
            except Exception:
                logger.warning(
                    "Qdrant people payload synchronization failed for media_id=%s",
                    media_id,
                    exc_info=True,
                )

    @staticmethod
    def _mark_face_stage_failed(file_ids, error_by_file=None) -> int:
        """Isolate terminal stage-8 errors to their own media rows; never block sibling files."""
        ids = sorted({int(value) for value in (file_ids or []) if str(value).isdigit()})
        details = error_by_file if isinstance(error_by_file, dict) else {}
        changed = 0
        with SessionLocal() as db:
            for offset in range(0, len(ids), 500):
                rows = db.scalars(
                    select(MediaFile).where(MediaFile.id.in_(ids[offset:offset + 500]))
                ).all()
                for media in rows:
                    message = str(details.get(int(media.id)) or "Не удалось завершить обнаружение/векторизацию лиц.")[:2000]
                    media.status = "error"
                    media.stage = "face_detection"
                    media.progress = 88
                    media.error = message
                    media.analysis_error = message
                    latest_job_id = db.scalar(select(func.max(Job.id)).where(Job.file_id == media.id))
                    if latest_job_id:
                        stage_record = db.scalar(select(ProcessingStageRecord).where(
                            ProcessingStageRecord.job_id == latest_job_id,
                            ProcessingStageRecord.stage_index == 8,
                        ))
                        if stage_record:
                            stage_record.stage_key = "face_ai"
                            stage_record.status = "failed"
                            stage_record.completed_at = datetime.utcnow()
                            stage_record.message = message[:2000]
                    changed += 1
            db.commit()
        return changed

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
        # Stage 8 is an inline executor; it must observe the same pause gate.
        face_worker.paused = True

    def resume(self):
        self.stop_requested = False
        self.paused = False
        face_worker.paused = False
        if not self.task or self.task.done():
            self.start()

    def stop(self):
        """Cancel the unified pipeline at its next await and keep its durable resume marker."""
        self.stop_requested = True
        self.paused = False
        self._catalog_stage_clock_key = None
        self._catalog_stage_started_at = None
        face_worker.paused = False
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

    def _apply_pending_runtime_config_if_safe(self) -> None:
        """Publish staged settings only when the unified pipeline is at a safe stage boundary."""
        try:
            from app.workers.face_worker import face_worker
            face_status = face_worker.status()
            if face_status.get("stage8_active") or face_status.get("stage8_state") == "processing":
                return
            applied = apply_pending_runtime_config()
            if applied:
                keys = sorted(applied)
                self.ai.trace(
                    "-> Безопасно применены отложенные настройки анализа",
                    stage=(self.current or {}).get("stage"),
                    changed_keys=keys,
                )
        except Exception:
            logger.exception("Could not apply staged runtime configuration at a safe checkpoint.")

    async def _release_active_model_stage(self, *, reason: str) -> None:
        """Release stage-scoped models once the catalog-wide stage has fully drained."""
        stage_key = self._active_model_stage_key
        self._active_model_stage_key = None
        if stage_key is None:
            return
        stage_index = int(stage_key[1])
        if stage_index == 3:
            try:
                await self._release_whisper_model_safely()
            except Exception:
                logger.warning("Could not release Whisper after stage 3.", exc_info=True)
            try:
                from app.services.analysis import release_ocr_engine
                await asyncio.to_thread(release_ocr_engine)
            except Exception:
                logger.warning("Could not release RapidOCR after stage 3.", exc_info=True)
        if self.ai is not None:
            end_stage = getattr(self.ai, "end_stage", None)
            if callable(end_stage):
                try:
                    owner = f"processor:{stage_key[0]}:{stage_index}"
                    await end_stage(owner, reason=f"{reason}:catalog={stage_key[0]}:stage={stage_index}")
                except Exception:
                    logger.warning("Could not release Ollama stage lease at a catalog boundary.", exc_info=True)
        logger.info(
            "[SYSTEM_EVENT] Released models after catalog=%s stage=%s (%s).",
            stage_key[0], stage_index, reason,
        )

    def _check_reset_request(self):
        current_job_id = (self.current or {}).get("job_id")
        if self.reset_target_job_id is not None and current_job_id == self.reset_target_job_id:
            raise ProcessingReset("Оператор запросил полный перезапуск текущего AI-файла")

    async def _pause_checkpoint(self):
        """Pause, reset or yield a file only at safe boundaries."""
        self._apply_pending_runtime_config_if_safe()
        self._check_reset_request()
        active_catalog_id = processing_scope.get_active_catalog_id()
        current_catalog_id = (self.current or {}).get("catalog_id")
        if active_catalog_id is not None and (self.current or {}).get("file_id") is not None and current_catalog_id != active_catalog_id:
            raise ProcessingYield("Оператор переключил активный каталог")

        pause_logged = False
        while self.paused and not self.stop_requested:
            self._check_reset_request()
            if self.current is not None:
                self.current = {**self.current, "waiting_for_pause": True}
                if not pause_logged:
                    pause_logged = True
                    logger.warning(
                        "AI queue entered an operator pause checkpoint: media_id=%s file=%s stage=%s",
                        self.current.get("file_id"), self.current.get("name"), self.current.get("stage"),
                    )
                    self.ai.trace(
                        "-> Конвейер ожидает снятия паузы",
                        media_id=self.current.get("file_id"),
                        file_name=self.current.get("name"),
                        stage=self.current.get("stage"),
                    )
            await asyncio.sleep(0.25)
            self._check_reset_request()
            active_catalog_id = processing_scope.get_active_catalog_id()
            current_catalog_id = (self.current or {}).get("catalog_id")
            if active_catalog_id is not None and (self.current or {}).get("file_id") is not None and current_catalog_id != active_catalog_id:
                raise ProcessingYield("Оператор переключил активный каталог")
        if self.current is not None and self.current.get("waiting_for_pause"):
            self.current = {key: value for key, value in self.current.items() if key != "waiting_for_pause"}
            if pause_logged:
                self.ai.trace(
                    "-> Пауза снята, продолжаю обработку файла",
                    media_id=self.current.get("file_id"),
                    file_name=self.current.get("name"),
                    stage=self.current.get("stage"),
                )

    def reset_current_file(self, job_id: int, file_id: int, start_stage: int = 1) -> None:
        """Invalidate the selected stage and its descendants, preserving earlier outputs."""
        start_stage = max(1, min(7, int(start_stage or 1)))
        resume_marker = f"resume:{start_stage}" if start_stage > 1 else "queued"
        with SessionLocal() as db:
            job = db.get(Job, job_id)
            media = db.get(MediaFile, file_id)
            if job:
                job.status = "queued"
                job.stage = resume_marker
                job.error = ""
                job.attempts = max(0, int(job.attempts or 0) - 1)
                job.retry_after = None
                job.lease_until = None
                job.worker_id = ""
                job.heartbeat_at = datetime.utcnow()
            if media:
                media.status = "queued"
                media.stage = resume_marker
                media.progress = max(0, (start_stage - 1) * 12)
                media.error = ""
                if start_stage <= 1:
                    media.source_metadata = "{}"
                    media.taken_at = None
                    media.date_source = "unknown"
                    media.width = 0
                    media.height = 0
                    media.gps_lat = None
                    media.gps_lon = None
                    media.location_country = ""
                    media.location_region = ""
                    media.location_city = ""
                    media.location_label = ""
                    media.audio_title = ""
                    media.audio_artist = ""
                    media.audio_album = ""
                    media.audio_genre = ""
                    media.audio_year = ""
                    media.audio_type = ""
                    media.audio_metadata = "{}"
                if start_stage <= 2:
                    media.thumbnail = ""
                if start_stage <= 3:
                    media.transcript = ""
                    media.ocr_text = ""
                    media.audio_features = "{}"
                    media.audio_bpm = None
                    media.audio_key = ""
                    media.audio_scale = ""
                    media.audio_mood = ""
                    media.audio_energy = 0.0
                    media.audio_rms = 0.0
                    media.audio_spectral_centroid = 0.0
                    media.audio_sample_rate = 0
                    media.audio_bitrate = 0
                    media.audio_has_vocals = False
                    db.query(MediaOCRBlock).filter(MediaOCRBlock.media_id == file_id).delete(synchronize_session=False)
                    db.query(TranscriptSegment).filter(TranscriptSegment.media_id == file_id).delete(synchronize_session=False)
                if start_stage <= 4:
                    media.description = ""
                    media.tags = "[]"
                    media.objects = "[]"
                    media.scene = ""
                    media.semantic_note = ""
                    media.ai_media_type = ""
                    media.is_nsfw = False
                    media.nsfw_category = "unknown"
                    media.nsfw_nudenet_score = 0.0
                    media.nsfw_llm_score = 0.0
                    media.nsfw_final_score = 0.0
                    media.analysis_quality = "complete"
                    media.analysis_error = ""
                    media.ai_raw_response = ""
                    media.analysis_fingerprint = ""
                    media.analyzed_at = None
                if start_stage <= 5:
                    db.query(MediaEvent).filter(MediaEvent.file_id == file_id, MediaEvent.event_id.in_(select(Event.id).where(Event.source != "manual"))).delete(synchronize_session=False)
                    db.query(GroupFile).filter(GroupFile.file_id == file_id, GroupFile.source != "manual").delete(synchronize_session=False)
                if start_stage <= 6:
                    media.visual_embedding_status = "pending"
                if start_stage <= 8:
                    media.face_count = 0
                    if start_stage == 1:
                        db.query(FaceRegion).filter(FaceRegion.file_id == file_id).delete()
            if job:
                db.query(ProcessingStageRecord).filter(
                    ProcessingStageRecord.job_id == job_id,
                    ProcessingStageRecord.stage_index >= start_stage,
                ).delete(synchronize_session=False)
            db.commit()
        if start_stage <= 6:
            try:
                self.vectors.delete(file_id)
            except Exception as exc:
                logger.warning("Не удалось удалить старые векторы файла %s перед повторным анализом: %s", file_id, exc)
        if start_stage <= 7:
            try:
                self.graph.delete_media(file_id)
            except Exception as exc:
                logger.warning("Не удалось удалить старые связи графа файла %s перед повторным анализом: %s", file_id, exc)
        if self.reset_target_job_id == job_id:
            self.reset_target_job_id = None
            self.reset_target_stage = 1

    def request_restart_current_at_stage(self, stage_index: int, expected_job_id: int | None = None) -> dict:
        stage_index = max(1, min(7, int(stage_index or 1)))
        current = self.current or {}
        job_id = current.get("job_id")
        file_id = current.get("file_id")
        if not job_id or not file_id:
            raise RuntimeError("Сейчас нет активного AI-файла, который можно безопасно перезапустить.")
        if expected_job_id is not None and int(job_id) != int(expected_job_id):
            raise RuntimeError("Активный файл уже сменился. Обнови страницу и повтори запрос.")
        if self.reset_target_job_id is not None:
            raise RuntimeError("Перезапуск текущего файла уже запрошен.")
        self.reset_target_stage = stage_index
        self.reset_target_job_id = int(job_id)
        return {
            "job_id": int(job_id), "file_id": int(file_id), "stage_index": stage_index,
            "name": current.get("name") or Path(current.get("path") or "").name,
        }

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
        """Supervisor: restart the queue after an unexpected outer-loop exception."""
        if self.running:
            return
        while not self.stop_requested:
            try:
                await self._loop_once()
                self._apply_pending_runtime_config_if_safe()
                return
            except asyncio.CancelledError:
                self.stop_requested = False
                self.current = None
                return
            except Exception as worker_error:
                logger.exception(
                    "AI queue supervisor caught an uncaught worker exception; retrying the loop without losing queued jobs: %s",
                    worker_error,
                )
                self.running = False
                self.current = {
                    "stage": "worker_recovery_wait",
                    "stage_index": 0,
                    "stage_total": 9,
                    "stage_label": "Восстановление очереди после непредвиденной ошибки воркера",
                    "error": str(worker_error)[:2000],
                }
                await asyncio.sleep(1.0)

    async def _loop_once(self):
        self.running = True
        try:
            while not self.stop_requested:
                self._apply_pending_runtime_config_if_safe()
                if self.paused:
                    await asyncio.sleep(.4); continue
                # Resolve an existing AI error before yielding to the independent
                # hash queue. Hashing may continue, but it must not overwrite a
                # blocked/retry-wait AI state in the controller.
                active_catalog_id = processing_scope.get_active_catalog_id()
                with SessionLocal() as gate_db:
                    stage_barrier = self._catalog_stage_barrier(gate_db, active_catalog_id)

                if stage_barrier and stage_barrier.get("recovery_required"):
                    self.current = {
                        "stage": "self_healing",
                        "stage_index": int(stage_barrier.get("stage_index") or 1),
                        "stage_total": 9,
                        "progress": 0,
                        "stage_label": stage_barrier.get("stage_label") or "ИИ-восстановление ошибок",
                        "catalog_id": active_catalog_id,
                        "failed_files": stage_barrier.get("failed_files") or [],
                        "failure_ratio": stage_barrier.get("failure_ratio", 0.0),
                    }
                    await self._recover_failed_files(
                        int(stage_barrier.get("stage_index") or 1),
                        stage_barrier.get("failed_files") or [],
                        int(stage_barrier.get("total_files") or 1),
                        float(stage_barrier.get("failure_ratio") or 0.0),
                        active_catalog_id,
                    )
                    await asyncio.sleep(0.1)
                    continue

                if stage_barrier and stage_barrier.get("recovery_running"):
                    self.current = {
                        "stage": "self_healing",
                        "stage_index": int(stage_barrier.get("stage_index") or 1),
                        "stage_total": 9,
                        "stage_label": stage_barrier.get("stage_label") or "Ожидание восстановления",
                        "catalog_id": active_catalog_id,
                        "failed_files": stage_barrier.get("failed_files") or [],
                    }
                    await asyncio.sleep(1.0)
                    continue

                if stage_barrier and stage_barrier.get("blocked"):
                    mass_failure = bool(stage_barrier.get("mass_failure"))
                    self.current = {
                        "stage": "stage_blocked",
                        "stage_index": int(stage_barrier.get("stage_index") or 1),
                        "stage_total": 9,
                        "progress": 0,
                        "stage_label": stage_barrier.get("stage_label") or "Этап заблокирован после трёх попыток",
                        "catalog_id": active_catalog_id,
                        "failed_files": stage_barrier.get("failed_files") or [],
                        "mass_failure": mass_failure,
                        "failure_ratio": stage_barrier.get("failure_ratio", 0.0),
                        "error": (
                            "Массовый сбой: более половины файлов этапа завершились ошибкой. "
                            "Chat-восстановление отключено, проверь Ollama, диск и сетевые подключения."
                            if mass_failure else
                            "После трёх попыток и Chat-восстановления остались ошибки. Следующие этапы остановлены настройкой."
                        ),
                    }
                    await asyncio.sleep(1.0)
                    continue

                # Hashing is an independent preparation queue. Drain it before
                # starting another expensive AI file, without consulting VRAM.
                try:
                    from app.workers.hash_worker import hash_worker
                    hash_status = hash_worker.status()
                    hash_counts = hash_status.get("counts") or {}
                    if not hash_worker.paused and int(hash_counts.get("pending", 0)) > 0 and not hash_status.get("running"):
                        hash_worker.wake()
                    if not hash_worker.paused and (int(hash_counts.get("pending", 0)) > 0 or int(hash_counts.get("processing", 0)) > 0):
                        if (self.current or {}).get("stage") not in {"stage_blocked", "stage_retry_wait"}:
                            self.current = {
                                "stage": "waiting_for_hashes",
                                "stage_index": 1,
                                "stage_total": 9,
                                "stage_label": "Подготовка файлов · приоритетное хеширование",
                                "hash_pending": int(hash_counts.get("pending", 0)),
                                "hash_processing": int(hash_counts.get("processing", 0)),
                                "catalog_id": active_catalog_id,
                            }
                        await asyncio.sleep(.5)
                        continue
                except Exception:
                    logger.exception("Не удалось проверить очередь хеширования перед AI-анализом")
                # Stages 1-7 are durable per-file work. Stage 8 is the separate
                # YuNet/AdaFace queue and must drain before catalog-level AI grouping.
                stage_target = int(stage_barrier["stage_index"]) if stage_barrier else 9
                # A catalog stage begins when the barrier opens, not when each
                # successive file starts. Keep this timestamp stable for all
                # files processed while the same catalog/stage remains active.
                catalog_stage_started_at = self._activate_catalog_stage_clock(
                    active_catalog_id, stage_target
                )
                retry_wait_ids = stage_barrier.get("retry_wait_ids", []) if stage_barrier else []
                retry_after_epoch = stage_barrier.get("retry_after") if stage_barrier else None
                if retry_wait_ids and not stage_barrier.get("queued_ids") and not stage_barrier.get("processing_ids"):
                    retry_delay = max(0.25, min(2.5, float(retry_after_epoch or time.time()) - time.time()))
                    previous_retry_clock = (
                        (self.current or {}).get("stage_started_at")
                        if (self.current or {}).get("stage") == "stage_retry_wait"
                        and int((self.current or {}).get("stage_index") or 0) == stage_target
                        else None
                    )
                    self.current = {
                        "stage": "stage_retry_wait",
                        "stage_index": stage_target,
                        "stage_total": 9,
                        "stage_label": f"Этап {stage_target}/9 · ожидание отложенного повтора",
                        "catalog_id": active_catalog_id,
                        "retry_wait_count": len(retry_wait_ids),
                        "retry_after": retry_after_epoch,
                        "stage_started_at": float(previous_retry_clock or time.time()),
                        "catalog_stage_started_at": catalog_stage_started_at,
                    }
                    await asyncio.sleep(retry_delay)
                    continue
                with SessionLocal() as grouping_state_db:
                    grouping_scopes = archive_grouping_catalog_scopes(
                        grouping_state_db,
                        active_catalog_id,
                    )
                    force_scopes = set()
                    for grouping_scope in grouping_scopes:
                        grouping_key = archive_grouping_scope_key(grouping_scope)
                        state = grouping_state_db.get(ArchiveGroupingState, grouping_key)
                        if state and state.force_requested:
                            force_scopes.add(grouping_scope)

                force_grouping = bool(force_scopes)
                gate_key = (
                    "global:" + ",".join(str(item) for item in grouping_scopes)
                    if active_catalog_id is None else
                    archive_grouping_scope_key(active_catalog_id)
                )

                # Keep the transition explicit: Stage 8 owns no Ollama lease.
                # Release Stage 4 before face work, then acquire Stage 9's lease
                # only after the face queue has drained (immediately before grouping).
                stage8_without_ollama = (
                    stage_barrier is None
                    and settings.enable_face_detection
                    and self._last_archive_grouping_gate != gate_key
                )
                model_lease_stage = 8 if stage8_without_ollama else stage_target
                next_model_stage_key = (active_catalog_id, model_lease_stage)
                if (
                    self._active_model_stage_key is not None
                    and self._active_model_stage_key != next_model_stage_key
                ):
                    await self._release_active_model_stage(reason="catalog_stage_transition")
                self._active_model_stage_key = next_model_stage_key
                if self.ai is not None and not stage8_without_ollama:
                    begin_stage = getattr(self.ai, "begin_stage", None)
                    if callable(begin_stage):
                        begin_stage(f"processor:{active_catalog_id}:{stage_target}")

                # Stage 8 starts only after the stage-1..7 catalog barrier has
                # fully drained. Queue only files with a persisted successful graph record.
                stage8_errors_total = 0
                if stage_barrier is None and settings.enable_face_detection:
                    stage8_pending = None
                    for grouping_scope in grouping_scopes:
                        skipped_videos = self._mark_disabled_face_videos_skipped(grouping_scope)
                        if skipped_videos:
                            logger.info(
                                "[SYSTEM_EVENT] Stage 8 skipped videos because video face search is disabled: "
                                "catalog_id=%s files=%s.",
                                grouping_scope,
                                skipped_videos,
                            )
                        face_file_ids = self._completed_stage7_media_ids(grouping_scope)
                        if not face_file_ids:
                            continue
                        with SessionLocal() as face_db:
                            face_worker.enqueue_file_ids(face_db, face_file_ids)
                        stage8_started_epoch = (
                            float(self.current.get("stage_started_at"))
                            if isinstance(self.current, dict)
                            and self.current.get("stage_index") == 8
                            and self.current.get("stage_started_at")
                            else time.time()
                        )
                        self.current = {
                            "stage": "stage_8_run",
                            "stage_index": 8,
                            "stage_total": 9,
                            "progress": 0,
                            "stage_label": "Этап 8/9 · YuNet + AdaFace + HDBSCAN",
                            "catalog_id": grouping_scope,
                            "stage_started_at": stage8_started_epoch,
                        }
                        # Stage 8 is no longer a second background worker. Run
                        # its durable YuNet scan, AdaFace vectorization and local
                        # clustering queue here, then proceed to the stage-9 barrier.
                        face_worker.paused = self.paused
                        await face_worker.run_until_idle()
                        face_progress = face_worker.progress_for_file_ids(face_file_ids)
                        face_runtime_status = face_worker.status()
                        face_settings = get_face_recognition_settings()
                        progress_signature = (
                            int(grouping_scope or 0),
                            int(face_progress.get("total") or 0),
                            int(face_progress.get("completed") or 0),
                            int(face_progress.get("pending") or 0),
                            int(face_progress.get("processing") or 0),
                            int(face_progress.get("errors") or 0),
                            int(face_progress.get("detected") or 0),
                            bool(face_settings.get("video_enabled")),
                            str(face_runtime_status.get("blocked_reason") or ""),
                        )
                        progress_log_now = time.monotonic()
                        if (
                            progress_signature != self._last_face_stage8_log_signature
                            or progress_log_now - self._last_face_stage8_log_at >= 15.0
                        ):
                            logger.info(
                                "[SYSTEM_EVENT] Stage 8 progress: catalog_id=%s total=%s completed=%s "
                                "pending=%s processing=%s errors=%s detected_regions=%s video_enabled=%s "
                                "worker_running=%s blocked_reason=%s.",
                                grouping_scope,
                                face_progress.get("total", 0),
                                face_progress.get("completed", 0),
                                face_progress.get("pending", 0),
                                face_progress.get("processing", 0),
                                face_progress.get("errors", 0),
                                face_progress.get("detected", 0),
                                bool(face_settings.get("video_enabled")),
                                bool(face_runtime_status.get("running")),
                                str(face_runtime_status.get("blocked_reason") or "none")[:500],
                            )
                            self._last_face_stage8_log_signature = progress_signature
                            self._last_face_stage8_log_at = progress_log_now
                        error_ids = [
                            int(value) for value in face_progress.get("error_file_ids", [])
                            if str(value).isdigit()
                        ]
                        if error_ids:
                            self._mark_face_stage_failed(
                                error_ids,
                                face_progress.get("error_details", {}),
                            )
                            stage8_errors_total += len(error_ids)

                        if (
                            face_progress["pending"]
                            or face_progress["processing"]
                            or face_runtime_status.get("stage8_active")
                        ):
                            # Keep a stable catalog-stage clock across the wait loop.
                            # The per-file Face Worker timer is supplied independently
                            # by face_worker.current and must never inherit an old queue row.
                            stage8_started_epoch = (
                                float(self.current.get("stage_started_at"))
                                if isinstance(self.current, dict)
                                and self.current.get("stage_index") == 8
                                and self.current.get("stage_started_at")
                                else time.time()
                            )
                            stage8_pending = {
                                "catalog_id": grouping_scope,
                                "total": face_progress["total"],
                                "pending": face_progress["pending"],
                                "processing": face_progress["processing"],
                                "completed": face_progress["completed"],
                                "detected": face_progress["detected"],
                                "errors": face_progress["errors"],
                                "stage_started_at": stage8_started_epoch,
                                "blocked_reason": str(face_runtime_status.get("blocked_reason") or ""),
                            }
                            break

                        successful_ids = sorted(set(face_file_ids) - set(error_ids))
                        self._mark_face_stage_completed(successful_ids)
                        self._sync_face_stage_graph(successful_ids)

                    if stage8_pending:
                        self._notification_run_had_work = True
                        self.current = {
                            "stage": "stage_8_wait",
                            "stage_index": 8,
                            "stage_total": 9,
                            "progress": round(
                                (stage8_pending["completed"] + stage8_pending["errors"])
                                * 100 / max(1, stage8_pending["total"])
                            ),
                            "stage_label": "Этап 8/9 · YuNet + AdaFace 512D + HDBSCAN: кластеризация лиц",
                            "catalog_id": stage8_pending["catalog_id"],
                            "face_pending": stage8_pending["pending"],
                            "face_processing": stage8_pending["processing"],
                            "face_detected": stage8_pending["detected"],
                            "face_errors": stage8_pending["errors"],
                            "face_blocked_reason": stage8_pending["blocked_reason"],
                            "stage_started_at": stage8_pending["stage_started_at"],
                        }
                        await asyncio.sleep(1.0)
                        continue

                if stage8_without_ollama and stage_barrier is None:
                    stage9_key = (active_catalog_id, 9)
                    if self._active_model_stage_key != stage9_key:
                        await self._release_active_model_stage(reason="stage8_to_stage9")
                        self._active_model_stage_key = stage9_key
                        if self.ai is not None:
                            begin_stage = getattr(self.ai, "begin_stage", None)
                            if callable(begin_stage):
                                begin_stage(f"processor:{active_catalog_id}:9")

                # Stage 9 is a catalog-wide barrier: stages 1-7, Qdrant, Kùzu,
                # and the independent stage-8 face worker must all be drained first.
                if stage_barrier is not None:
                    self._last_archive_grouping_gate = None

                run_grouping_batch = (
                    stage_barrier is None
                    and (
                        force_grouping
                        or (bool(settings.auto_create_groups) and self._last_archive_grouping_gate != gate_key)
                    )
                )
                stage9_failed = []
                if stage_barrier is None and run_grouping_batch:
                    allowed, wait_seconds, resource_state = scheduler.allow_heavy_task(
                        low_resource_mode=settings.low_resource_mode
                    )
                    if not allowed and settings.pause_heavy_on_pressure:
                        self.current = {
                            **(self.current or {}),
                            "stage": "waiting_for_resources",
                            "stage_index": 9,
                            "stage_total": 9,
                            "job_id": None,
                            "file_id": None,
                            "path": "",
                            "name": "",
                            "file_started_at": None,
                            "media_type": "",
                            "size_bytes": 0,
                            "media_duration_seconds": 0,
                            "stage_started_at": time.time(),
                            "progress": 0,
                            "resources": resource_state,
                            "stage_label": "Ожидание ресурсов перед финальной генерацией ИИ-альбомов",
                            "catalog_id": active_catalog_id,
                        }
                        await asyncio.sleep(wait_seconds)
                        continue

                    batch_results = []
                    for grouping_scope in grouping_scopes:
                        with SessionLocal() as grouping_label_db:
                            grouping_catalog = (
                                grouping_label_db.get(Catalog, grouping_scope)
                                if grouping_scope is not None else None
                            )
                            grouping_label = (
                                f"каталог «{grouping_catalog.name}»"
                                if grouping_catalog else "вся библиотека"
                            )
                            state = grouping_label_db.get(
                                ArchiveGroupingState,
                                archive_grouping_scope_key(grouping_scope),
                            )
                            force_scope = bool(state and state.force_requested)
                            if state is None:
                                state = ArchiveGroupingState(
                                    scope_key=archive_grouping_scope_key(grouping_scope),
                                    catalog_id=grouping_scope,
                                    status="queued",
                                )
                                grouping_label_db.add(state)
                                grouping_label_db.commit()
                        self.current = {
                            **(self.current or {}),
                            "stage": "archive_grouping_batch",
                            "stage_index": 9,
                            "stage_total": 9,
                            "job_id": None,
                            "file_id": None,
                            "path": "",
                            "name": "",
                            "file_started_at": None,
                            "media_type": "",
                            "size_bytes": 0,
                            "media_duration_seconds": 0,
                            "progress": 0,
                            "stage_label": f"Этап 9/9 · ИИ-альбомы после Qdrant, Kùzu и лиц · {grouping_label}",
                            "catalog_id": grouping_scope,
                            "stage_started_at": time.time(),
                        }
                        album_started = time.perf_counter()
                        grouping_result = await self._create_ai_groups_from_vectors(
                            catalog_id=grouping_scope,
                            force=force_scope,
                        )
                        album_elapsed = max(0.0, time.perf_counter() - album_started)
                        result_status = str(grouping_result.get("status") or "failed")
                        album_file_count = max(0, int(grouping_result.get("files") or 0))
                        # Stage 9 is one catalog-wide operation, not a per-file stage.
                        # Encode catalog size as 1 KiB per media item so historical
                        # samples are matched by archive size without storing catalog IDs.
                        if result_status in {"completed", "empty"} and album_file_count >= 15 and album_elapsed >= 0.5:
                            record_operation(
                                "stage_9",
                                "catalog",
                                album_file_count * 1024,
                                album_elapsed,
                            )
                        batch_results.append({
                            "catalog_id": grouping_scope,
                            "status": result_status,
                            "groups": grouping_result.get("groups", 0),
                            "files": grouping_result.get("files", 0),
                            "clusters": grouping_result.get("clusters", 0),
                        })
                        if result_status == "failed":
                            stage9_failed.append({
                                "catalog_id": grouping_scope,
                                "error": grouping_result.get("error", "Неизвестная ошибка генерации альбомов."),
                            })

                    self._last_archive_grouping_gate = gate_key
                    logger.info("Stage-9 AI album generation completed: %s", batch_results)

                elif (
                    stage_barrier is None
                    and not settings.auto_create_groups
                    and not force_grouping
                    and self._last_archive_grouping_gate != gate_key
                ):
                    for grouping_scope in grouping_scopes:
                        with SessionLocal() as disabled_db:
                            state = disabled_db.get(
                                ArchiveGroupingState,
                                archive_grouping_scope_key(grouping_scope),
                            )
                            if state is None:
                                state = ArchiveGroupingState(
                                    scope_key=archive_grouping_scope_key(grouping_scope),
                                    catalog_id=grouping_scope,
                                )
                                disabled_db.add(state)
                            state.status = "disabled"
                            state.progress = 100
                            state.error = "Автоматическое создание ИИ-альбомов отключено в настройках."
                            disabled_db.commit()
                    self._last_archive_grouping_gate = gate_key
                    self.current = {
                        **(self.current or {}),
                        "stage": "album_stage_skipped",
                        "stage_index": 9,
                        "stage_total": 9,
                        "job_id": None,
                        "file_id": None,
                        "path": "",
                        "name": "",
                        "file_started_at": None,
                        "media_type": "",
                        "size_bytes": 0,
                        "media_duration_seconds": 0,
                        "stage_started_at": time.time(),
                        "progress": 100,
                        "stage_label": "Этап 9/9 · создание ИИ-альбомов отключено",
                        "catalog_id": active_catalog_id,
                    }

                if stage_barrier is None and not stage9_failed:
                    # Preserve a terminal album-stage failure across worker loop
                    # iterations. The one-shot gate prevents repeated Ollama calls,
                    # but must never turn a failed final stage into a false success.
                    with SessionLocal() as failed_album_db:
                        for grouping_scope in grouping_scopes:
                            failed_state = failed_album_db.get(
                                ArchiveGroupingState,
                                archive_grouping_scope_key(grouping_scope),
                            )
                            if failed_state and str(failed_state.status or "") == "failed":
                                stage9_failed.append({
                                    "catalog_id": grouping_scope,
                                    "error": str(failed_state.error or "Генерация ИИ-альбомов завершилась ошибкой."),
                                })

                if stage_barrier is None:
                    if stage9_failed:
                        self.current = {
                            "stage": "stage_9_failed",
                            "stage_index": 9,
                            "stage_total": 9,
                            "progress": 0,
                            "stage_label": "Этап 9/9 · генерация ИИ-альбомов не завершена",
                            "catalog_id": active_catalog_id,
                            "job_id": None,
                            "file_id": None,
                            "name": "",
                            "path": "",
                            "file_started_at": None,
                            "stage_started_at": None,
                            "media_type": "",
                            "size_bytes": 0,
                            "media_duration_seconds": 0,
                            "error": str(stage9_failed[0].get("error") or "Ошибка генерации альбомов."),
                            "failed_scopes": stage9_failed,
                        }
                    else:
                        if self._notification_run_had_work:
                            await self._notify_analysis_completion(active_catalog_id)
                            self._notification_run_had_work = False
                        # Freeze all live elapsed-time counters when the catalog
                        # reaches its terminal state. Completed stage timings have
                        # already been committed to analytics by their own workers.
                        self.current = {
                            "stage": "catalog_completed",
                            "stage_index": 9,
                            "stage_total": 9,
                            "progress": 100,
                            "stage_label": "Обработка каталога завершена · 9/9",
                            "catalog_id": active_catalog_id,
                            "job_id": None,
                            "file_id": None,
                            "name": "",
                            "path": "",
                            "file_started_at": None,
                            "stage_started_at": None,
                            "media_type": "",
                            "size_bytes": 0,
                            "media_duration_seconds": 0,
                            "face_errors": stage8_errors_total,
                            "partial": bool(stage8_errors_total),
                        }

                # Terminal errors belong to individual files, not the catalog gate.
                if stage_barrier and stage_barrier["processing_ids"] and not stage_barrier["queued_ids"]:
                    self.current = {
                        "stage": "stage_barrier_wait",
                        "stage_index": int(stage_barrier["stage_index"]),
                        "stage_total": 9,
                        "stage_label": f"Ожидание завершения этапа {stage_barrier['stage_index']}/9",
                        "catalog_id": active_catalog_id,
                    }
                    await asyncio.sleep(1.0)
                    continue
                if stage_barrier:
                    stage_log_signature = (active_catalog_id, stage_target)
                    if stage_log_signature != self._last_logged_catalog_stage:
                        logger.info(
                            "Каталог %s: начат этап %s/9",
                            active_catalog_id if active_catalog_id is not None else "без выбранного каталога",
                            stage_target,
                        )
                        self._last_logged_catalog_stage = stage_log_signature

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
                    self.current = {"stage": "waiting_for_ollama", "stage_index": 4, "stage_total": 9,
                                    "stage_label": "Ожидание восстановления Ollama",
                                    "warning": self.ollama_blocked_reason,
                                    "catalog_id": active_catalog_id,
                                    "catalog_stage_started_at": self._catalog_stage_started_at}
                    await asyncio.sleep(1.0)
                    continue

                if has_pending_ai and model_stage_required and loop_now >= self.ollama_preflight_at:
                    try:
                        # Only verify that the configured Ollama API answers HTTP.
                        # Model discovery is advisory: never block on a tags-list parser
                        # or Vision-name heuristic. Inference uses the selected setting
                        # directly and Ollama itself reports an invalid model name.
                        await self.ai.preflight()
                        self.ollama_blocked_reason = ""
                        self.ollama_retry_at = 0.0
                        self.ollama_preflight_at = asyncio.get_running_loop().time() + 300.0
                    except Exception as exc:
                        self.ollama_blocked_reason = str(exc)[:1000]
                        self.ollama_retry_at = asyncio.get_running_loop().time() + 60.0
                        self.ollama_preflight_at = self.ollama_retry_at
                        self.current = {"stage": "waiting_for_ollama", "stage_index": 4, "stage_total": 9,
                                        "stage_label": "Ollama недоступна — AI-очередь приостановлена",
                                        "warning": self.ollama_blocked_reason,
                                        "catalog_id": active_catalog_id,
                                        "catalog_stage_started_at": self._catalog_stage_started_at}
                        await asyncio.sleep(2.0)
                        continue
                # The stage-8 queue and any stage-9 grouping batch have both drained here.
                # Keep models hot across files, but do not retain them while the catalog is idle.
                if stage_barrier is None and not run_grouping_batch:
                    await self._release_active_model_stage(reason="catalog_stage_complete")
                needs_model_resources = (
                    stage_target == 4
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
                            "stage_total": 9,
                            "progress": 0,
                            "resources": resource_state,
                            "stage_label": f"Ожидание ресурсов перед этапом {stage_target}/9",
                            "catalog_id": active_catalog_id,
                            "catalog_stage_started_at": catalog_stage_started_at,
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
                        await asyncio.sleep(2.5)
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
                self._notification_run_had_work = True
                self.current = {
                    "job_id": job_id,
                    "file_id": file_id,
                    "path": queued_path,
                    "name": Path(queued_path).name if queued_path else "",
                    "catalog_id": queued_catalog_id,
                    "stage": "starting",
                    "progress": 0,
                    "stage_index": start_stage,
                    "stage_total": 9,
                    "stage_label": f"Продолжение с этапа {start_stage}/9",
                    # Start elapsed timers when this worker actually dequeues the file.
                    "file_started_at": time.time(),
                    "stage_started_at": None,
                    "catalog_stage_started_at": catalog_stage_started_at,
                }
                self.ai.trace(
                    "-> Следующий файл выбран из очереди",
                    media_id=file_id,
                    file_name=Path(queued_path).name if queued_path else "",
                    job_id=job_id,
                    stage=start_stage,
                )
                is_vision_analysis_failure = False
                try:
                    await self.process(file_id, job_id, start_stage=start_stage, end_stage=stage_target)
                    with SessionLocal() as completed_db:
                        completed_job = completed_db.get(Job, job_id)
                        completed_media = completed_db.get(MediaFile, file_id)
                        if completed_job and completed_job.status == "completed":
                            completed_name = completed_media.name if completed_media else Path(queued_path).name
                            logger.info(
                                "Файл успешно обработан: %s (file_id=%s, job_id=%s, каталог=%s)",
                                completed_name,
                                file_id,
                                job_id,
                                queued_catalog_id,
                            )
                            self.ai.trace(
                                "-> Записано в БД, перехожу к следующему файлу",
                                media_id=file_id,
                                file_name=completed_name,
                                job_id=job_id,
                            )
                        elif completed_job and completed_job.status == "queued":
                            queued_name = completed_media.name if completed_media else Path(queued_path).name
                            self.ai.trace(
                                "-> Этап сохранён; продолжаю конвейер с очередью",
                                media_id=file_id,
                                file_name=queued_name,
                                job_id=job_id,
                                next_stage=completed_job.stage,
                            )
                    # Preserve one stable catalog stage between files. Otherwise
                    # the UI sees current=None for a poll and incorrectly falls
                    # back to the independent hash worker's stage.
                    with SessionLocal() as next_stage_db:
                        next_barrier = self._catalog_stage_barrier(next_stage_db, queued_catalog_id)
                    if next_barrier:
                        next_index = int(next_barrier["stage_index"])
                        waiting_for_active = bool(
                            next_barrier["processing_ids"] and not next_barrier["queued_ids"]
                        )
                        self.current = {
                            "stage": "stage_barrier_wait" if waiting_for_active else "stage_queue_wait",
                            "stage_index": next_index,
                            "stage_total": 9,
                            "progress": 0,
                            "stage_label": (
                                f"Этап {next_index}/9 · ожидание завершения текущих файлов"
                                if waiting_for_active else
                                f"Этап {next_index}/9 · ожидание следующего файла"
                            ),
                            "catalog_id": queued_catalog_id,
                        }
                    elif next_barrier is None:
                        self.current = {
                            "stage": "catalog_completed",
                            "stage_index": 7,
                            "stage_total": 9,
                            "progress": 100,
                            "stage_label": "AI-конвейер каталога завершён",
                            "catalog_id": queued_catalog_id,
                        }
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
                    requested_stage = max(1, min(7, int(self.reset_target_stage or 1)))
                    self.reset_current_file(job_id, file_id, start_stage=requested_stage)
                    logger.info("AI-анализ файла %s возвращён на этап %s по запросу оператора", file_id, requested_stage)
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
                        db_write_started = time.monotonic()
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
                            error_summary = str(exc)[:4000]
                            traceback_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
                            error_text = (error_summary + "\n\nTraceback:\n" + traceback_text)[-16000:]
                            lowered_error = error_summary.casefold()
                            is_vision_analysis_failure = (
                                stage_index == 4 and isinstance(exc, VisionAnalysisError)
                            )
                            is_ollama_failure = (
                                any(token in lowered_error for token in ("ollama", "/api/generate", "/api/chat", "/api/embed", "/v1/embeddings"))
                                and any(marker in lowered_error for marker in ("404", "not found", "endpoint", "не найдена", "не установлен", "недоступ"))
                            )
                            if is_ollama_failure:
                                self.ollama_blocked_reason = error_summary[:1000]
                                self.ollama_retry_at = asyncio.get_running_loop().time() + 60.0
                            stage_record = db.scalar(select(ProcessingStageRecord).where(
                                ProcessingStageRecord.job_id == job_id,
                                ProcessingStageRecord.stage_index == stage_index
                            ))
                            stage_attempts = int(stage_record.attempts or 0) if stage_record else int(job.attempts or 0) if job else 0
                            deterministic_worker_bug = _is_deterministic_worker_bug(exc)
                            if deterministic_worker_bug:
                                # Re-running a programming NameError cannot repair the file.
                                # Preserve all completed stages and send this row directly
                                # through the single self-healing/blocking path instead.
                                stage_attempts = max(3, stage_attempts)
                            # Do not retry inline: mark this file failed and let the phase barrier
                            # finish every peer before it requeues failed files (max 3 total attempts).
                            if job:
                                job.status = "error"
                                job.error = error_text
                                job.stage = active_stage
                                job.lease_until = None
                                job.retry_after = None
                                job.heartbeat_at = datetime.utcnow()
                            if media:
                                media.status = "error"
                                media.error = error_text
                                media.stage = active_stage
                                raw_response = getattr(exc, "raw_response", "")
                                if raw_response:
                                    media.ai_raw_response = str(raw_response)[:24000]
                            if stage_record is None and job is not None:
                                # Keep failures retryable even if the stage journal itself
                                # was missing/corrupt when the worker raised the exception.
                                stage_record = ProcessingStageRecord(
                                    job_id=job_id,
                                    file_id=file_id,
                                    stage_index=stage_index,
                                    stage_key=active_stage,
                                    status="failed",
                                    message=error_text,
                                    attempts=3 if deterministic_worker_bug else 1,
                                    recovery_status="failed" if deterministic_worker_bug else "pending",
                                    recovery_message=(
                                        "Автовосстановление отключено: обнаружена ошибка кода NameError. "
                                        "Исправь worker и повтори только этот этап."
                                        if deterministic_worker_bug else ""
                                    ),
                                    started_at=datetime.utcnow(),
                                    completed_at=datetime.utcnow(),
                                )
                                db.add(stage_record)
                                stage_attempts = 3 if deterministic_worker_bug else 1
                            elif stage_record is not None:
                                stage_record.status = "failed"
                                stage_record.message = error_text
                                if deterministic_worker_bug:
                                    stage_record.attempts = max(3, int(stage_record.attempts or 0))
                                    stage_record.recovery_status = "failed"
                                    stage_record.recovery_message = (
                                        "Автовосстановление отключено: обнаружена ошибка кода NameError. "
                                        "Исправь worker и повтори только этот этап."
                                    )
                                stage_record.completed_at = datetime.utcnow()
                            db.commit()
                            retryable = stage_attempts < 3
                            retry_delay = 0
                            attempt_number = stage_attempts
                        self.ai.trace(
                            "-> Ошибка этапа записана в SQLite; файл исключён из основного прохода",
                            media_id=file_id,
                            file_name=Path(queued_path).name,
                            job_id=job_id,
                            stage=stage_index,
                            stage_attempt=attempt_number,
                            db_commit_seconds=round(time.monotonic() - db_write_started, 4),
                            exact_error=error_summary,
                            traceback=traceback_text[-8000:],
                        )
                        self.current = {
                            "stage": "stage_error_continue",
                            "stage_index": stage_index,
                            "stage_total": 9,
                            "progress": 0,
                            "stage_label": (
                                f"Этап {stage_index}/9: файл помечен ошибочным · продолжаю остальные файлы "
                                f"(попытка {attempt_number}/3)"
                            ),
                            "job_id": job_id,
                            "file_id": file_id,
                            "name": Path(queued_path).name,
                            "path": queued_path,
                            "catalog_id": queued_catalog_id,
                            "error": error_text,
                            "warning": error_text,
                            "retry_after_seconds": retry_delay,
                        }
                        logger.error(
                            "Файл %s завершил неудачную попытку %s/3 на этапе %s/9; основной проход продолжится. "
                            "Полная ошибка и traceback сохранены в БД: %s",
                            Path(queued_path).name or file_id,
                            attempt_number,
                            stage_index,
                            error_summary,
                            exc_info=(type(exc), exc, exc.__traceback__),
                        )
                finally:
                    if is_vision_analysis_failure:
                        self.ai.trace(
                            "-> finally: ошибка текущего Vision-файла зафиксирована; передаю управление следующему файлу",
                            media_id=file_id,
                            file_name=Path(queued_path).name,
                            job_id=job_id,
                        )
                if not ((self.current or {}).get("stage") in {
                    "stage_retry_wait", "stage_blocked", "stage_error_continue",
                    "stage_queue_wait", "stage_barrier_wait", "catalog_completed",
                }):
                    self.current=None
                # In quiet/server modes, yield between files to avoid pegging the CPU/GPU.
                await asyncio.sleep(0.65 if settings.low_resource_mode else 0.05)
        except asyncio.CancelledError:
            # Stop/cancel is a real stage boundary: do not leave model weights resident.
            try:
                await self._release_active_model_stage(reason="worker_cancelled")
            except Exception:
                logger.warning("Model release after worker cancellation failed.", exc_info=True)
            self.stop_requested=False
            self.current=None
            return
        finally:
            self.running=False



processor=Processor()
