# SPDX-License-Identifier: GPL-3.0-only
import asyncio, hashlib, json, os, shutil, subprocess, logging, time, traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from PIL import Image, ImageOps
from sqlalchemy import select, or_, func, and_
from app.db.database import SessionLocal
from app.db.models import MediaFile, Job, Catalog, Group, GroupFile, Event, MediaEvent, FaceRegion, FaceProfile, MediaOCRBlock, MediaObjectBox, TranscriptSegment, ProcessingStageRecord, ArchiveGroupingState
from app.services.metadata import extract_metadata, IMAGE_EXT, VIDEO_EXT, AUDIO_EXT, RAW_EXT
from app.services.audio_analysis import analyze_audio, whisper_vad_filter_for_path
from app.services.media_preview import create_media_thumbnail, create_video_thumbnail
from app.services.analysis import extract_ocr, extract_ocr_detailed, extract_ocr_blocks_detailed, detect_faces_detailed
from app.services.multimodal import (
    parse_transcript_segments, store_adult_ai_vote, apply_ai_adult_vote,
)
from app.core.config import settings, resolve_data_path
from app.services.resource_scheduler import scheduler
from app.services.content_access import _has_adult_marker
from app.services.processing_scope import processing_scope, catalog_path_filter, catalog_id_for_path
from app.services.advanced_media import scene_frames
from app.services.face_engine import persist_face_detections
from app.services.modules import module_registry
from app.services.analytics import record_operation, record_operation_in_session
from app.services.processing_status import (
    PROCESSING_ACTIVE_JOB_STATUSES,
    PROCESSING_FAILED_JOB_STATUSES,
    normalize_processing_job_status,
)
from app.services.ai import (
    ensure_str, ensure_list_of_str, ensure_bool, ensure_float,
    normalize_llm_payload, fallback_media_description, fallback_media_tags,
)

IMAGE = IMAGE_EXT
VIDEO = VIDEO_EXT
AUDIO = AUDIO_EXT
logger = logging.getLogger(__name__)

# Uploaded-file queries and the background pipeline must never use one Whisper instance concurrently.
_WHISPER_TRANSCRIBE_LOCK = asyncio.Lock()


def _safe_metadata_value(value, depth=0):
    """Make EXIF/container metadata JSON-safe, bounded and free of unserializable objects."""
    if depth >= 5:
        return ensure_str(value, max_length=400)
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return ensure_float(value, 0.0)
    if isinstance(value, str):
        return ensure_str(value, max_length=1200)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return bytes(value[:1200]).decode("utf-8", errors="replace")
    if isinstance(value, dict):
        result = {}
        for key, child in list(value.items())[:80]:
            clean_key = ensure_str(key, max_length=120)
            if not clean_key:
                continue
            result[clean_key] = _safe_metadata_value(child, depth + 1)
        return result
    if isinstance(value, (list, tuple, set)):
        return [_safe_metadata_value(item, depth + 1) for item in list(value)[:80]]
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        try:
            return ensure_str(isoformat(), max_length=120)
        except Exception:
            pass
    return ensure_str(value, max_length=400)


def _metadata_json(value) -> str:
    """Serialize arbitrary metadata into a bounded JSON object for later Chat recovery."""
    safe = _safe_metadata_value(value if isinstance(value, dict) else {})
    if not isinstance(safe, dict):
        safe = {}
    encoded = json.dumps(safe, ensure_ascii=False, separators=(",", ":"))
    if len(encoded) > 24000:
        compact = {}
        for index, (key, item) in enumerate(safe.items()):
            if index >= 35:
                break
            if isinstance(item, str):
                compact[key] = item[:500]
            elif isinstance(item, list):
                compact[key] = item[:12]
            elif isinstance(item, dict):
                compact[key] = dict(list(item.items())[:12])
            else:
                compact[key] = item
        compact["_truncated"] = True
        encoded = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
    return encoded[:24000] if len(encoded) <= 24000 else "{}"


def _is_partial_analysis_recovery_candidate(media, record, target) -> bool:
    """Select a partial stage-4 result for one Chat repair after the catalog reaches stage 5."""
    try:
        return bool(
            target is not None
            and int(target) >= 5
            and ensure_str(getattr(media, "analysis_quality", "")).casefold() == "partial"
            and int(getattr(record, "stage_index", 0) or 0) == 4
            and ensure_str(getattr(record, "status", "")).casefold() in {"completed", "skipped"}
            and ensure_str(getattr(record, "recovery_status", "pending") or "pending").casefold() in {"", "pending"}
        )
    except Exception:
        return False


class ProcessingYield(Exception):
    """Raised when an operator switches the active catalog at a safe checkpoint."""


class ProcessingReset(Exception):
    """Raised when the operator asks to restart the currently active AI file."""

_STAGE_PROGRESS = {
    "metadata": (1, "Метаданные и дата съёмки"),
    "preprocessing": (2, "Создание миниатюры"),
    "audio_analysis": (2, "Акустический анализ аудио"),
    "transcription": (3, "Whisper — субтитры с таймкодами"),
    "video_frames": (3, "Извлечение кадров видео"),
    "ocr": (3, "OCR — распознавание текста"),
    "visual_analysis": (4, "Ollama Vision — визуальный анализ"),
    "summarization": (4, "Ollama — итоговая сводка"),
    "grouping": (5, "События и локальные связи"),
    "embedding": (6, "Embeddings и семантический индекс"),
    "graph": (7, "Граф связей"),
    "completed": (8, "Завершено"),
}

class ProcessingPipelineMixin:
    def _activate_catalog_stage_clock(self, catalog_id, stage_index, *, now=None):
        """Keep a stable start time while the catalog-wide worker remains on one stage."""
        try:
            normalized_catalog_id = int(catalog_id) if catalog_id is not None else None
        except (TypeError, ValueError, OverflowError):
            normalized_catalog_id = None
        try:
            normalized_stage_index = int(stage_index)
        except (TypeError, ValueError, OverflowError):
            normalized_stage_index = 0

        key = (normalized_catalog_id, normalized_stage_index)
        if getattr(self, "_catalog_stage_clock_key", None) != key:
            self._catalog_stage_clock_key = key
            self._catalog_stage_started_at = float(now if now is not None else time.time())
        return float(getattr(self, "_catalog_stage_started_at", now if now is not None else time.time()))

    async def _record_analytics(self, operation, media_type, size_bytes, media_duration_seconds, started_at):
        """Best-effort timing aggregation; must never fail or block the media pipeline."""
        try:
            elapsed = max(0.0, time.perf_counter() - float(started_at))
            await asyncio.to_thread(
                record_operation, operation, media_type, size_bytes, elapsed, media_duration_seconds
            )
        except Exception:
            logger.debug("Could not record local analytics sample for %s", operation, exc_info=True)

    def _stage(self, db, job_id, media, stage, progress, stage_label=None):
        now = datetime.utcnow()
        stage_index, default_label = _STAGE_PROGRESS.get(stage, (1, stage))
        label = stage_label or default_label
        catalog_stage_id = processing_scope.get_active_catalog_id()
        catalog_stage_started_at = self._activate_catalog_stage_clock(catalog_stage_id, stage_index)
        job = db.get(Job, job_id)
        previous = self.current or {}
        same_file = int(previous.get("job_id") or 0) == int(job_id)
        new_stage_entry = (
            not same_file
            or int(previous.get("stage_index") or 0) != stage_index
            or not previous.get("stage_started_at")
        )
        def finish_record(record):
            if record and record.status in {"pending", "processing"} and record.started_at:
                elapsed = max(0.0, (now - record.started_at).total_seconds())
                if elapsed > 0:
                    record_operation_in_session(
                        db, f"stage_{int(record.stage_index)}", media.media_type, media.size,
                        elapsed, media.duration
                    )
            if record:
                record.status = "completed"
                record.completed_at = now
                record.message = record.message or "Этап завершён"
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
                    finish_record(record)
        else:
            for required_index in range(1, stage_index):
                previous_record = db.scalar(select(ProcessingStageRecord).where(
                    ProcessingStageRecord.job_id == job_id,
                    ProcessingStageRecord.stage_index == required_index
                ))
                if previous_record is None or previous_record.status not in {"completed", "skipped"}:
                    previous_status = previous_record.status if previous_record is not None else "отсутствует"
                    raise RuntimeError(
                        f"Этап {stage_index}/9 заблокирован: этап {required_index}/9 "
                        f"не подтверждён (статус: {previous_status})."
                    )
            for record in db.scalars(select(ProcessingStageRecord).where(
                ProcessingStageRecord.job_id == job_id,
                ProcessingStageRecord.stage_index < stage_index
            )).all():
                if record.status in {"pending", "processing"}:
                    finish_record(record)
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
                if record.status == "failed":
                    record.attempts = max(1, int(record.attempts or 0)) + 1
                else:
                    record.attempts = max(1, int(record.attempts or 0))
                record.status = record_status
                record.message = label
                if record_status != "processing" or record.started_at is None or new_stage_entry:
                    record.started_at = now
                record.completed_at = now if record_status in {"skipped", "failed"} else None
        media.stage = stage
        media.progress = progress
        if job:
            job.stage = stage
            job.updated_at = now
            job.heartbeat_at = now
            job.lease_until = now + timedelta(minutes=15)
        stage_record = db.scalar(select(ProcessingStageRecord).where(
            ProcessingStageRecord.job_id == job_id,
            ProcessingStageRecord.stage_index == stage_index,
        )) if stage != "completed" else None
        # Timers describe this live worker run, not the age of a persisted Job
        # or an old stage-1 record from a previous attempt.
        file_started_at = (
            previous.get("file_started_at")
            if same_file and previous.get("file_started_at")
            else time.time()
        )
        # The live clock belongs to this worker attempt. Never seed it from a
        # durable SQLite timestamp: old rows may have been written by versions
        # that mixed local-naive and UTC-naive datetimes (e.g. an exact +8h drift).
        # Keep the existing clock only while this same file remains in this stage.
        stage_started_at = (
            previous.get("stage_started_at")
            if same_file and int(previous.get("stage_index") or 0) == stage_index and previous.get("stage_started_at")
            else time.time()
        )
        db.commit()
        self.current = {
            **(previous if same_file else {}),
            "job_id": job_id,
            "file_id": media.id,
            "path": media.path,
            "name": media.name,
            "stage": stage,
            "progress": progress,
            "stage_index": stage_index,
            "stage_total": 9,
            "stage_label": label,
            "file_started_at": file_started_at,
            "stage_started_at": stage_started_at,
            "catalog_stage_started_at": catalog_stage_started_at,
            "media_type": media.media_type,
            "size_bytes": int(media.size or 0),
            "media_duration_seconds": float(media.duration or 0),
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

    def _migrate_legacy_video_transcription_stage(self, db, job, media):
        """Move old combined thumbnail+Whisper journal entries to the new stage layout."""
        if not media or media.extension not in VIDEO:
            return False
        legacy = db.scalar(select(ProcessingStageRecord).where(
            ProcessingStageRecord.job_id == job.id,
            ProcessingStageRecord.stage_index == 2,
        ))
        if not legacy or legacy.stage_key != "transcription":
            return False
        thumbnail_name = str(media.thumbnail or "").strip()
        if not thumbnail_name:
            return False
        thumbnail_path = Path(thumbnail_name)
        if not thumbnail_path.is_file():
            thumbnail_path = resolve_data_path(settings.data_dir) / "thumbnails" / Path(thumbnail_name).name
        if not thumbnail_path.is_file():
            return False
        stage_three = db.scalar(select(ProcessingStageRecord).where(
            ProcessingStageRecord.job_id == job.id,
            ProcessingStageRecord.stage_index == 3,
        ))
        if stage_three is not None:
            return False

        old_status = str(legacy.status or "pending")
        old_message = str(legacy.message or "")
        now = datetime.utcnow()
        # The old stage was marked before thumbnail generation, but Whisper ran
        # only after the thumbnail had been persisted. A real thumbnail file is
        # therefore proof that stage 2 succeeded; carry any Whisper failure to 3.
        legacy.stage_key = "preprocessing"
        legacy.status = "completed"
        legacy.message = "Миниатюра видео создана; запись перенесена из старого журнала."
        legacy.completed_at = legacy.completed_at or now
        if old_status not in {"completed", "skipped"}:
            migrated_status = "pending" if old_status == "processing" else old_status
            db.add(ProcessingStageRecord(
                job_id=job.id,
                file_id=media.id,
                stage_index=3,
                stage_key="transcription",
                status=migrated_status,
                message=old_message or "Whisper перенесён из старого этапа 2.",
                attempts=max(0, int(legacy.attempts or 0)),
                started_at=legacy.started_at,
                completed_at=legacy.completed_at if migrated_status == "failed" else None,
            ))
        if str(job.stage or "") in {"transcription", "resume:2"}:
            job.stage = "resume:3"
            media.stage = "resume:3"
        db.flush()
        logger.info("Migrated legacy video stage journal for job %s: thumbnail -> stage 2, Whisper -> stage 3", job.id)
        return True

    def _catalog_stage_barrier(self, db, catalog_id):
        """Keep all files phase-aligned; retry failed files only after their stage's main pass ends."""
        latest_jobs = select(func.max(Job.id).label("job_id")).group_by(Job.file_id).subquery()
        active_query = (
            select(Job)
            .join(latest_jobs, Job.id == latest_jobs.c.job_id)
            .join(MediaFile, Job.file_id == MediaFile.id)
            .where(Job.status.in_(PROCESSING_ACTIVE_JOB_STATUSES), MediaFile.is_missing.is_(False))
        )
        failed_query = (
            select(Job)
            .join(latest_jobs, Job.id == latest_jobs.c.job_id)
            .join(MediaFile, Job.file_id == MediaFile.id)
            .where(Job.status.in_(PROCESSING_FAILED_JOB_STATUSES), MediaFile.is_missing.is_(False))
        )
        scope = catalog_path_filter(db, catalog_id)
        if scope is not None:
            active_query = active_query.where(scope)
            failed_query = failed_query.where(scope)
        total_query = (
            select(func.count(Job.id))
            .join(latest_jobs, Job.id == latest_jobs.c.job_id)
            .join(MediaFile, Job.file_id == MediaFile.id)
            .where(MediaFile.is_missing.is_(False))
        )
        if scope is not None:
            total_query = total_query.where(scope)
        total_files = max(1, int(db.scalar(total_query) or 0))
        jobs = db.scalars(active_query.order_by(Job.id)).all()
        failed_jobs = db.scalars(failed_query.order_by(Job.id)).all()
        barrier_now = datetime.utcnow()
        retry_status_normalized = False
        for job in jobs:
            normalized_status = normalize_processing_job_status(job.status)
            if normalized_status != job.status:
                # Keep retry_after intact: the worker sees the row in the
                # correct stage, but must not claim it before its retry time.
                job.status = normalized_status
                if str(job.stage or "").strip().lower() == "retry_wait":
                    # Legacy workers did not persist a trustworthy resume point.
                    job.stage = "queued"
                job.updated_at = barrier_now
                retry_status_normalized = True
        if retry_status_normalized:
            db.flush()

        migrated_legacy_records = False
        for job in jobs:
            media = db.get(MediaFile, job.file_id)
            if self._migrate_legacy_video_transcription_stage(db, job, media):
                migrated_legacy_records = True
        if migrated_legacy_records:
            db.commit()

        active_ids = [int(job.id) for job in jobs]
        active_records = db.scalars(select(ProcessingStageRecord).where(
            ProcessingStageRecord.job_id.in_(active_ids)
        )).all() if active_ids else []
        records_by_job = {}
        for record in active_records:
            records_by_job.setdefault(int(record.job_id), {})[int(record.stage_index)] = record
        stages = {
            int(job.id): self._stage_index_for_job(job, records_by_job)
            for job in jobs
        }
        target = min(stages.values()) if stages else None

        # A partial Vision/audio result is useful evidence, but must be repaired before
        # later catalog stages consume it. Convert stage-4 partials into exhausted
        # failures only after every active file has reached stage 5 or later; the
        # existing durable recovery journal then guarantees one Chat attempt.
        partials_queued_for_recovery = False
        if target is not None and target >= 5:
            now = datetime.utcnow()
            for active_job in jobs:
                job_key = int(active_job.id)
                stage4_record = records_by_job.get(job_key, {}).get(4)
                media = db.get(MediaFile, active_job.file_id)
                if not _is_partial_analysis_recovery_candidate(media, stage4_record, target):
                    continue
                message = ensure_str(
                    getattr(media, "analysis_error", "")
                    or getattr(media, "error", "")
                    or "Vision/audio analysis produced only partial metadata.",
                    max_length=16000,
                )
                stage4_record.status = "failed"
                stage4_record.attempts = max(3, int(stage4_record.attempts or 0))
                stage4_record.message = message
                stage4_record.completed_at = now
                stage4_record.recovery_status = "pending"
                stage4_record.recovery_message = "Частичный результат Vision передан в Chat-восстановление после общего прохода каталога."
                active_job.status = "error"
                active_job.stage = "self_heal_pending:4"
                active_job.error = message[:4000]
                active_job.retry_after = None
                active_job.lease_until = None
                active_job.worker_id = ""
                if media:
                    media.status = "error"
                    media.stage = "self_heal_pending:4"
                    media.error = message[:4000]
                partials_queued_for_recovery = True

        if partials_queued_for_recovery:
            db.commit()
            return self._catalog_stage_barrier(db, catalog_id)

        # A failed record is retried only when no queued/processing file remains in
        # that stage. This is the end-of-stage retry queue, not an inline file retry.
        failed_ids = [int(job.id) for job in failed_jobs]
        failed_records = db.scalars(select(ProcessingStageRecord).where(
            ProcessingStageRecord.job_id.in_(failed_ids),
            ProcessingStageRecord.status == "failed",
        )).all() if failed_ids else []
        failed_by_job = {}
        for record in failed_records:
            current = failed_by_job.get(int(record.job_id))
            if current is None or int(record.stage_index) > int(current.stage_index):
                failed_by_job[int(record.job_id)] = record

        # Older/corrupt queue rows may have no journal row at all. Create one
        # deterministically so recovery can be attempted and never loops forever.
        for job in failed_jobs:
            job_key = int(job.id)
            if job_key in failed_by_job:
                continue
            stage_index = max(1, min(7, int(self._stage_index_for_job(job) or 1)))
            record = ProcessingStageRecord(
                job_id=job.id,
                file_id=job.file_id,
                stage_index=stage_index,
                stage_key=ensure_str(job.stage, "unknown", 50),
                status="failed",
                message=ensure_str(job.error, "Ошибка этапа без записи журнала", 16000),
                attempts=max(1, int(job.attempts or 1)),
                recovery_status="pending",
                recovery_message="Журнал этапа восстановлен автоматически для self-healing.",
                started_at=job.updated_at or datetime.utcnow(),
                completed_at=datetime.utcnow(),
            )
            db.add(record)
            failed_by_job[job_key] = record
        db.flush()

        failures_by_stage = {}
        job_by_id = {int(job.id): job for job in failed_jobs}
        for job in failed_jobs:
            record = failed_by_job.get(int(job.id))
            if record is not None:
                index = max(1, min(7, int(record.stage_index)))
            else:
                index = self._stage_index_for_job(job)
            failures_by_stage.setdefault(index, []).append((job, record))

        for failed_stage in sorted(failures_by_stage):
            # A stage is still in its main pass while any active file is on it.
            if target is not None and failed_stage >= target:
                continue
            candidates = failures_by_stage[failed_stage]
            exhausted = [
                {
                    "job_id": int(job.id),
                    "file_id": int(job.file_id),
                    "stage_index": failed_stage,
                    "name": ensure_str(db.get(MediaFile, job.file_id).name if db.get(MediaFile, job.file_id) else ""),
                    "path": ensure_str(db.get(MediaFile, job.file_id).path if db.get(MediaFile, job.file_id) else ""),
                    "attempts": int(record.attempts or 0) if record is not None else int(job.attempts or 0),
                    "error": ensure_str(record.message if record is not None else job.error or "Ошибка этапа", max_length=4000),
                }
                for job, record in candidates
            ]

            # Detect a systemic stage outage BEFORE retrying. Otherwise a single
            # programming/dependency failure can make the whole catalog churn
            # through three identical passes before the mass-failure guard runs.
            failure_ratio = len(candidates) / float(total_files)
            if failure_ratio > 0.5:
                return {
                    "blocked": True,
                    "mass_failure": True,
                    "stage_index": failed_stage,
                    "queued_ids": [],
                    "processing_ids": [],
                    "stage_by_job": stages,
                    "failed_files": exhausted,
                    "failure_ratio": failure_ratio,
                    "stage_label": (
                        f"Массовый сбой этапа {failed_stage}/9: {len(candidates)} из {total_files} файлов "
                        f"({failure_ratio:.0%}). Повторный проход остановлен, чтобы не запускать те же ошибки по кругу."
                    ),
                }

            retry_candidates = [
                (job, record) for job, record in candidates
                if record is not None and int(record.attempts or 0) < 3
            ]
            if retry_candidates:
                now = datetime.utcnow()
                for job, record in retry_candidates:
                    media = db.get(MediaFile, job.file_id)
                    job.status = "queued"
                    job.stage = f"resume:{failed_stage}"
                    job.error = ""
                    job.retry_after = None
                    job.lease_until = None
                    job.worker_id = ""
                    job.heartbeat_at = now
                    if media:
                        media.status = "queued"
                        media.stage = f"resume:{failed_stage}"
                        media.progress = max(0, (failed_stage - 1) * 12)
                        media.error = ""
                db.commit()
                logger.warning(
                    "Stage %s end-of-pass retry: requeued %s failed file(s), max 3 attempts per file",
                    failed_stage, len(retry_candidates),
                )
                return self._catalog_stage_barrier(db, catalog_id)

            pending_recovery = []
            recovery_running = []
            for (job, record), item in zip(candidates, exhausted):
                if record is None:
                    pending_recovery.append(item)
                    continue
                recovery_state = ensure_str(getattr(record, "recovery_status", "pending") or "pending")
                if recovery_state == "processing":
                    updated = record.updated_at or record.started_at or datetime.min
                    if updated < datetime.utcnow() - timedelta(minutes=10):
                        record.recovery_status = "pending"
                        record.recovery_message = "Повтор восстановления после аварийного завершения воркера."
                        recovery_state = "pending"
                    else:
                        recovery_running.append(item)
                if recovery_state in {"", "pending"}:
                    pending_recovery.append(item)

            if pending_recovery:
                db.commit()
                return {
                    "blocked": False,
                    "recovery_required": True,
                    "stage_index": failed_stage,
                    "queued_ids": [],
                    "processing_ids": [],
                    "stage_by_job": stages,
                    "failed_files": pending_recovery,
                    "total_files": total_files,
                    "failure_ratio": failure_ratio,
                    "stage_label": f"ИИ-восстановление ошибок · этап {failed_stage}/9 · {len(pending_recovery)} файл(ов)",
                }
            if recovery_running:
                return {
                    "blocked": False,
                    "recovery_running": True,
                    "stage_index": failed_stage,
                    "queued_ids": [],
                    "processing_ids": [],
                    "stage_by_job": stages,
                    "failed_files": recovery_running,
                    "total_files": total_files,
                    "stage_label": f"Ожидание восстановления файлов на этапе {failed_stage}/9",
                }

            if bool(getattr(settings, "block_analysis_on_stage_errors", True)):
                return {
                    "blocked": True,
                    "mass_failure": False,
                    "stage_index": failed_stage,
                    "queued_ids": [],
                    "processing_ids": [],
                    "stage_by_job": stages,
                    "failed_files": exhausted,
                    "failure_ratio": failure_ratio,
                    "stage_label": (
                        f"Этап {failed_stage}/9 заблокирован: Chat-модель не смогла восстановить "
                        f"{len(exhausted)} файл(ов) после трёх попыток."
                    ),
                }

            # Non-strict mode: retain the error in the durable stage journal, but
            # skip this failed stage as partial so the rest of the catalog proceeds.
            now = datetime.utcnow()
            for (job, record), item in zip(candidates, exhausted):
                media = db.get(MediaFile, job.file_id)
                if record is None:
                    record = ProcessingStageRecord(
                        job_id=job.id, file_id=job.file_id,
                        stage_index=failed_stage, stage_key="self_heal_fallback",
                        status="skipped", message=item["error"],
                        attempts=int(item["attempts"] or 0),
                        recovery_status="failed",
                        recovery_message="Не удалось восстановить после Chat; этап пропущен в partial-режиме.",
                        started_at=now, completed_at=now,
                    )
                    db.add(record)
                else:
                    record.status = "skipped"
                    record.completed_at = now
                    record.recovery_status = "failed"
                    record.recovery_message = (
                        ensure_str(record.recovery_message)
                        or "Не удалось восстановить после Chat; этап пропущен в partial-режиме."
                    )
                    record.message = ensure_str(record.message or item["error"], max_length=16000)
                if media:
                    media.analysis_quality = "partial"
                    if not ensure_str(media.description):
                        media.description = fallback_media_description(
                            media.name,
                            Path(media.path).parent.name,
                            media.taken_at.isoformat() if media.taken_at else "",
                        )
                    if not ensure_list_of_str(media.tags):
                        media.tags = json.dumps(
                            fallback_media_tags(media.name, Path(media.path).parent.name),
                            ensure_ascii=False,
                        )
                    if not ensure_str(media.ai_media_type):
                        media.ai_media_type = ensure_str(media.media_type, "unknown", 80)
                    media.status = "completed" if failed_stage >= 7 else "queued"
                    media.stage = "completed" if failed_stage >= 7 else f"resume:{failed_stage + 1}"
                    media.progress = 100 if failed_stage >= 7 else max(0, failed_stage * 12)
                    media.error = ensure_str(item["error"], max_length=4000)
                job.status = "completed" if failed_stage >= 7 else "queued"
                job.stage = "completed" if failed_stage >= 7 else f"resume:{failed_stage + 1}"
                job.error = ensure_str(item["error"], max_length=4000)
                job.attempts = 0
                job.retry_after = None
                job.lease_until = None
                job.worker_id = ""
                job.heartbeat_at = now
            db.commit()
            logger.warning(
                "Stage %s: skipped %s unrecoverable files as partial because strict blocking is disabled",
                failed_stage, len(candidates),
            )
            return self._catalog_stage_barrier(db, catalog_id)

        if not jobs:
            return None

        queued = [
            job for job in jobs
            if stages[int(job.id)] == target
            and job.status == "queued"
            and (job.retry_after is None or job.retry_after <= barrier_now)
        ]
        retry_waiting = [
            job for job in jobs
            if stages[int(job.id)] == target
            and job.status == "queued"
            and job.retry_after is not None
            and job.retry_after > barrier_now
        ]
        processing = [job for job in jobs if stages[int(job.id)] == target and job.status == "processing"]
        retry_after_epoch = min(
            (
                (job.retry_after.replace(tzinfo=timezone.utc)
                 if job.retry_after.tzinfo is None else job.retry_after).timestamp()
                for job in retry_waiting
            ),
            default=None,
        )
        return {
            "stage_index": target,
            "queued_ids": [int(job.id) for job in queued],
            "processing_ids": [int(job.id) for job in processing],
            "retry_wait_ids": [int(job.id) for job in retry_waiting],
            "retry_after": retry_after_epoch,
            "stage_by_job": stages,
            "blocked": False,
        }

    async def _recover_failed_files(self, stage_index, failed_files, total_files, failure_ratio=0.0, catalog_id=None):
        """Use the configured Chat model to repair exhausted per-file stages exactly once."""
        from app.services.ai import (
            ensure_str, ensure_list_of_str, ensure_bool, ensure_float,
            normalize_llm_payload, fallback_media_description, fallback_media_tags,
        )

        total_files = max(1, int(total_files or 1))
        failure_ratio = float(failure_ratio or (len(failed_files) / total_files))
        if failure_ratio > 0.5:
            logger.error(
                "Self-healing skipped: %.1f%% of catalog files failed at stage %s (%s/%s)",
                failure_ratio * 100, stage_index, len(failed_files), total_files,
            )
            return {"recovered": 0, "failed": len(failed_files), "mass_failure": True}

        chat_model = ensure_str(getattr(settings, "chat_model", "") or getattr(settings, "text_model", ""))
        if not chat_model:
            message = "ИИ-восстановление невозможно: Chat model и fallback Text model не настроены."
            logger.error(message)
            with SessionLocal() as db:
                for item in failed_files:
                    record = db.scalar(select(ProcessingStageRecord).where(
                        ProcessingStageRecord.job_id == int(item.get("job_id") or 0),
                        ProcessingStageRecord.stage_index == int(stage_index),
                    ))
                    if record:
                        record.recovery_status = "failed"
                        record.recovery_message = message
                db.commit()
            return {"recovered": 0, "failed": len(failed_files), "mass_failure": False}

        recovered_count = 0
        failed_count = 0
        now = datetime.utcnow()
        self.current = {
            **(self.current or {}),
            "stage": "self_healing",
            "stage_index": int(stage_index),
            "stage_total": 9,
            "progress": 0,
            "catalog_id": catalog_id,
            "stage_label": f"ИИ-восстановление ошибок · {len(failed_files)} файл(ов) · Chat: {chat_model}",
            "recovery_total": len(failed_files),
            "recovery_completed": 0,
            "recovery_failed": 0,
        }

        for index, failed_item in enumerate(failed_files, start=1):
            await self._pause_checkpoint()
            job_id = int(failed_item.get("job_id") or 0)
            file_id = int(failed_item.get("file_id") or 0)
            if not job_id or not file_id:
                failed_count += 1
                continue

            with SessionLocal() as db:
                job = db.get(Job, job_id)
                media = db.get(MediaFile, file_id)
                record = db.scalar(select(ProcessingStageRecord).where(
                    ProcessingStageRecord.job_id == job_id,
                    ProcessingStageRecord.stage_index == int(stage_index),
                ))
                if not job or not media or not record:
                    logger.error(
                        "Self-healing skipped missing database rows: job_id=%s media_id=%s stage=%s",
                        job_id, file_id, stage_index,
                    )
                    failed_count += 1
                    continue
                if ensure_str(record.recovery_status, "pending") not in {"", "pending"}:
                    continue

                record.recovery_status = "processing"
                record.recovery_message = "Chat-модель анализирует сохранённые метаданные и исходный ответ."
                record.updated_at = datetime.utcnow()
                db.commit()

                try:
                    taken_at = media.taken_at.isoformat() if media.taken_at else ""
                except Exception:
                    taken_at = ""
                try:
                    audio_metadata = json.loads(media.audio_metadata or "{}")
                    if not isinstance(audio_metadata, dict):
                        audio_metadata = {}
                except Exception:
                    audio_metadata = {}
                try:
                    audio_features = json.loads(media.audio_features or "{}")
                    if not isinstance(audio_features, dict):
                        audio_features = {}
                except Exception:
                    audio_features = {}
                try:
                    source_metadata = json.loads(media.source_metadata or "{}")
                    if not isinstance(source_metadata, dict):
                        source_metadata = {}
                except Exception:
                    logger.warning(
                        "Stored source EXIF/container metadata is malformed during recovery: media_id=%s",
                        file_id,
                        exc_info=True,
                    )
                    source_metadata = {}

                context_data = {
                    "file_name": ensure_str(media.name, max_length=512),
                    "path": ensure_str(media.path, max_length=4096),
                    "folder": Path(ensure_str(media.path)).parent.name,
                    "media_type": ensure_str(media.media_type),
                    "extension": ensure_str(media.extension),
                    "date": taken_at,
                    "width": ensure_float(media.width),
                    "height": ensure_float(media.height),
                    "duration_seconds": ensure_float(media.duration),
                    "gps": {
                        "latitude": ensure_float(media.gps_lat) if media.gps_lat is not None else None,
                        "longitude": ensure_float(media.gps_lon) if media.gps_lon is not None else None,
                    },
                    "exif_and_container_metadata": source_metadata,
                    "audio_metadata": audio_metadata,
                    "audio_features": audio_features,
                    "ocr_text": ensure_str(media.ocr_text, max_length=12000),
                    "whisper_transcript": ensure_str(media.transcript, max_length=12000),
                    "existing_description": ensure_str(media.description, max_length=6000),
                    "existing_tags": ensure_list_of_str(media.tags, max_items=24, max_length=100),
                    "existing_scene": ensure_str(media.scene, max_length=255),
                    "existing_semantic_note": ensure_str(media.semantic_note, max_length=500),
                    "vision_raw_response": ensure_str(media.ai_raw_response, max_length=16000),
                    "stage_error": ensure_str(record.message or job.error, max_length=5000),
                    "stage_index": int(stage_index),
                    "stage_key": ensure_str(record.stage_key),
                }

            prompt = (
                "Ты выполняешь восстановление одного повреждённого элемента медиаархива GraphSieve. "
                "Нужно восстановить структуру и поисковые метаданные, а не придумывать содержимое. "
                "Используй только переданные метаданные, OCR, транскрипцию Whisper, существующее описание "
                "и сырой ответ Vision. Не утверждай, что видел изображение или кадры, если исходные данные "
                "этого не подтверждают. Если визуальная информация отсутствует, честно сформулируй описание "
                "по имени файла, каталогу, дате, OCR и аудио-контексту. "
                "Верни только валидный JSON-объект со строковым description, массивами tags и objects, "
                "строками scene, semantic_note, media_type, видимым текстом visible_text, булевым adult_content, "
                "числом adult_confidence от 0 до 1 и строкой adult_reason. "
                "Не возвращай координаты, bbox или Markdown. "
                "Если значение неизвестно, используй пустую строку или пустой массив.\\n\\n"
                "КОНТЕКСТ ФАЙЛА И ОШИБКИ:\\n"
                + json.dumps(context_data, ensure_ascii=False, separators=(",", ":"))[:30000]
                + "\\n\\nСОЗДАЙ НОРМАЛИЗОВАННЫЙ JSON ДЛЯ ИНДЕКСАЦИИ."
            )

            try:
                raw = await self.ai.generate(
                    prompt,
                    model=chat_model,
                    thinking_role="assistant",
                    thinking_override=False,
                    options={
                        "temperature": 0.1,
                        "num_ctx": 4096,
                        "num_predict": 700,
                        "repeat_penalty": 1.15,
                        "repeat_last_n": 96,
                    },
                    response_format="json",
                    stream_context={
                        "media_id": file_id,
                        "file_name": context_data["file_name"],
                        "is_final": True,
                        "recovery": True,
                        "stage_index": int(stage_index),
                    },
                )
                raw = ensure_str(raw, max_length=24000)
                if not raw:
                    raise ValueError("Chat-модель вернула пустой ответ.")
                parsed = self.ai.parse_json(raw, strict=False)
                parsed_description = ensure_str(parsed.get("description")) if isinstance(parsed, dict) else ""
                parse_level = ensure_str(parsed.get("_parse_level")) if isinstance(parsed, dict) else ""
                if not parsed_description or parse_level in {"", "empty", "plain_text"}:
                    raise ValueError(
                        f"Chat-модель не вернула восстанавливаемый JSON (parse_level={parse_level or 'unknown'})."
                    )

                repaired = normalize_llm_payload(
                    parsed,
                    file_name=context_data["file_name"],
                    folder_name=context_data["folder"],
                    date_text=context_data["date"],
                    default_media_type=context_data["media_type"],
                )
                repaired["tags"] = ensure_list_of_str(repaired.get("tags"), max_items=24, max_length=100)
                if not repaired["tags"]:
                    repaired["tags"] = fallback_media_tags(context_data["file_name"], context_data["folder"])
                repaired["objects"] = ensure_list_of_str(repaired.get("objects"), max_items=12, max_length=120)
                repaired["adult_content"] = ensure_bool(repaired.get("adult_content"), False)
                repaired["adult_confidence"] = ensure_float(repaired.get("adult_confidence"), 0.0, minimum=0.0, maximum=1.0)
                repaired["_raw_response"] = ensure_str(raw, max_length=24000)
                repaired["_quality"] = "recovered" if ensure_str(repaired.get("_quality")) != "partial" else "partial"

                with SessionLocal() as db:
                    job = db.get(Job, job_id)
                    media = db.get(MediaFile, file_id)
                    record = db.scalar(select(ProcessingStageRecord).where(
                        ProcessingStageRecord.job_id == job_id,
                        ProcessingStageRecord.stage_index == int(stage_index),
                    ))
                    if not job or not media or not record:
                        raise RuntimeError("Строки задания/медиа/журнала исчезли во время Chat-восстановления.")

                    media.description = ensure_str(repaired.get("description"), fallback_media_description(
                        context_data["file_name"], context_data["folder"], context_data["date"]
                    ), 8000)
                    media.tags = json.dumps(repaired["tags"], ensure_ascii=False)
                    media.objects = json.dumps(repaired["objects"], ensure_ascii=False)
                    media.scene = ensure_str(repaired.get("scene"), max_length=255)
                    media.semantic_note = ensure_str(repaired.get("semantic_note"), max_length=500)
                    media.ai_media_type = ensure_str(repaired.get("media_type") or context_data["media_type"], max_length=80)
                    media.ocr_text = ensure_str(repaired.get("visible_text") or media.ocr_text, max_length=12000)
                    media.source_metadata = store_adult_ai_vote(
                        media.source_metadata,
                        repaired["adult_content"],
                        repaired["adult_confidence"],
                        repaired.get("adult_reason"),
                    )
                    apply_ai_adult_vote(
                        media,
                        repaired["adult_content"],
                        repaired["adult_confidence"],
                        adult_threshold=settings.adult_classification_threshold,
                        nudenet_threshold=settings.nsfw_score_threshold,
                        enabled=settings.auto_classify_adult,
                        path_hint=_has_adult_marker(media.path) and media.adult_source not in {"reviewed", "manual"},
                        reason=repaired.get("adult_reason"),
                    )
                    media.analysis_quality = ensure_str(repaired.get("_quality"), "recovered", 24)
                    media.analysis_error = ""
                    media.ai_raw_response = ensure_str(repaired.get("_raw_response"), max_length=24000)
                    media.error = ""
                    now = datetime.utcnow()

                    # Embeddings and graph need one final real execution after metadata
                    # repair. Earlier stages are considered repaired from the durable
                    # Chat result; optional grouping can be skipped safely.
                    rerun_same_stage = int(stage_index) in {6, 7}
                    if rerun_same_stage:
                        record.status = "failed"
                        record.attempts = min(2, max(0, int(record.attempts or 0)))
                        record.completed_at = now
                        record.recovery_status = "recovered"
                        record.recovery_message = "Chat восстановил метаданные; исходный этап запускается ещё один раз."
                        next_stage = int(stage_index)
                    else:
                        record.status = "skipped" if int(stage_index) == 5 else "completed"
                        record.completed_at = now
                        record.recovery_status = "recovered"
                        record.recovery_message = (
                            "Chat восстановил метаданные; группировка пропущена." if int(stage_index) == 5
                            else "Chat восстановил и сохранил метаданные; этап отмечен исправленным."
                        )
                        next_stage = min(7, int(stage_index) + 1)

                    job.status = "queued"
                    job.stage = f"resume:{next_stage}"
                    job.error = ""
                    job.attempts = 0
                    job.retry_after = None
                    job.lease_until = None
                    job.worker_id = ""
                    job.heartbeat_at = now
                    media.status = "queued"
                    media.stage = f"resume:{next_stage}"
                    media.progress = max(0, (next_stage - 1) * 12)
                    db.commit()

                recovered_count += 1
                logger.warning(
                    "Self-healed media_id=%s job_id=%s stage=%s with Chat model=%s quality=%s",
                    file_id, job_id, stage_index, chat_model, repaired.get("_quality"),
                )
            except asyncio.CancelledError:
                with SessionLocal() as db:
                    record = db.scalar(select(ProcessingStageRecord).where(
                        ProcessingStageRecord.job_id == job_id,
                        ProcessingStageRecord.stage_index == int(stage_index),
                    ))
                    if record:
                        record.recovery_status = "pending"
                        record.recovery_message = "Chat-восстановление отменено при остановке воркера."
                        db.commit()
                raise
            except Exception as exc:
                error_trace = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
                logger.exception(
                    "Chat self-healing failed for media_id=%s job_id=%s stage=%s; applying strict/partial policy",
                    file_id, job_id, stage_index,
                )
                with SessionLocal() as db:
                    job = db.get(Job, job_id)
                    media = db.get(MediaFile, file_id)
                    record = db.scalar(select(ProcessingStageRecord).where(
                        ProcessingStageRecord.job_id == job_id,
                        ProcessingStageRecord.stage_index == int(stage_index),
                    ))
                    if record:
                        record.recovery_status = "failed"
                        record.recovery_message = (
                            f"{ensure_str(exc, max_length=2000)}\\n\\nTraceback:\\n{error_trace}"
                        )[-12000:]
                    if media:
                        media.analysis_quality = "partial"
                        if not ensure_str(media.description):
                            media.description = fallback_media_description(
                                media.name, Path(media.path).parent.name,
                                media.taken_at.isoformat() if media.taken_at else "",
                            )
                        if not ensure_list_of_str(media.tags):
                            media.tags = json.dumps(fallback_media_tags(media.name, Path(media.path).parent.name), ensure_ascii=False)
                    if not bool(getattr(settings, "block_analysis_on_stage_errors", True)):
                        now = datetime.utcnow()
                        if record:
                            record.status = "skipped"
                            record.completed_at = now
                            record.message = ensure_str(record.message or "Stage failed", max_length=16000)
                        if job:
                            if int(stage_index) >= 7:
                                job.status = "completed"
                                job.stage = "completed"
                            else:
                                job.status = "queued"
                                job.stage = f"resume:{int(stage_index) + 1}"
                            job.error = ensure_str(exc, max_length=4000)
                            job.attempts = 0
                            job.retry_after = None
                            job.lease_until = None
                            job.worker_id = ""
                            job.heartbeat_at = now
                        if media:
                            if int(stage_index) >= 7:
                                media.status = "completed"
                                media.stage = "completed"
                                media.progress = 100
                            else:
                                media.status = "queued"
                                media.stage = f"resume:{int(stage_index) + 1}"
                                media.progress = max(0, int(stage_index) * 12)
                            media.error = ensure_str(exc, max_length=4000)
                    db.commit()
                failed_count += 1

            self.current = {
                **(self.current or {}),
                "stage": "self_healing",
                "stage_index": int(stage_index),
                "stage_total": 9,
                "catalog_id": catalog_id,
                "recovery_total": len(failed_files),
                "recovery_completed": index,
                "recovery_failed": failed_count,
                "progress": int(index / max(1, len(failed_files)) * 100),
                "stage_label": f"ИИ-восстановление ошибок · обработано {index}/{len(failed_files)} · восстановлено {recovered_count}",
            }

        return {
            "recovered": recovered_count,
            "failed": failed_count,
            "mass_failure": False,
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
                raise RuntimeError(f"Этап {stage_index}/9 не записан в журнал; следующий этап заблокирован.")
            if record.status == "processing":
                record.status = "completed"
                record.completed_at = datetime.utcnow()
                record.message = record.message or "Этап завершён"
            elif record.status not in {"completed", "skipped"}:
                raise RuntimeError(
                    f"Этап {stage_index}/9 не завершён (статус: {record.status}). "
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
            media.progress = int(stage_index / 8 * 100)
            db.commit()
            self.ai.trace(
                "-> Этап сохранён в SQLite; задача возвращена в очередь",
                media_id=file_id,
                file_name=media.name,
                stage=stage_index,
                next_stage=next_stage,
            )

    @staticmethod
    def _ocr_is_enabled():
        if not settings.enable_ocr:
            return False
        try:
            from app.services.modules import module_registry
            import importlib.util
            return module_registry.is_enabled('tesseract') or importlib.util.find_spec("rapidocr_onnxruntime") is not None
        except Exception as exc:
            logger.warning("OCR availability probe failed; OCR will be treated as disabled.", exc_info=True)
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
            logger.warning("Whisper availability probe failed; Whisper will be treated as disabled.", exc_info=True)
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
            logger.debug("Python garbage collection after Whisper release failed.", exc_info=True)
        try:
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            logger.debug("CUDA cache cleanup after Whisper release failed.", exc_info=True)

    async def _release_whisper_model_safely(self):
        """Release the cached Whisper engine while excluding concurrent transcriptions."""
        async with _WHISPER_TRANSCRIBE_LOCK:
            self._release_whisper_model()

    def _thumbnail_image(self, path, file_id):
        return create_media_thumbnail(path, file_id, max_side=640, quality=82)

    def _thumbnail_video(self, path, file_id):
        """Create a bounded 640px WebP poster directly from an FFmpeg memory pipe."""
        return create_video_thumbnail(path, file_id, frame_time=0.2)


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
            pipeline_version = "whisper-ocr-before-ollama-v4-streaming-vision"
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
                raw_meta = await asyncio.to_thread(extract_metadata, path, file_id)
                meta = raw_meta if isinstance(raw_meta, dict) else {}
                if not isinstance(raw_meta, dict):
                    logger.warning(
                        "Metadata extractor returned %s for media_id=%s; continuing with safe defaults",
                        type(raw_meta).__name__, file_id,
                    )

                taken_at = meta.get("taken_at")
                if isinstance(taken_at, str):
                    try:
                        taken_at = datetime.fromisoformat(taken_at.strip().replace("Z", "+00:00"))
                    except (TypeError, ValueError):
                        taken_at = None
                elif isinstance(taken_at, (int, float)):
                    try:
                        taken_at = datetime.fromtimestamp(ensure_float(taken_at, 0.0, minimum=0.0))
                    except (OverflowError, OSError, ValueError):
                        taken_at = None
                if not isinstance(taken_at, datetime):
                    taken_at = datetime.fromtimestamp(Path(path).stat().st_mtime)
                    meta["date_source"] = "filesystem_mtime"
                if taken_at.tzinfo is not None:
                    taken_at = taken_at.replace(tzinfo=None)
                meta["taken_at"] = taken_at

                media.taken_at = taken_at
                media.date_source = ensure_str(meta.get("date_source"), "unknown", 40)
                media.duration = ensure_float(meta.get("duration"), 0.0, minimum=0.0, maximum=31536000.0)
                media.width = int(ensure_float(meta.get("width"), 0.0, minimum=0.0, maximum=200000.0))
                media.height = int(ensure_float(meta.get("height"), 0.0, minimum=0.0, maximum=200000.0))
                media.gps_lat = (
                    ensure_float(meta.get("gps_lat"), 0.0, minimum=-90.0, maximum=90.0)
                    if meta.get("gps_lat") is not None else None
                )
                media.gps_lon = (
                    ensure_float(meta.get("gps_lon"), 0.0, minimum=-180.0, maximum=180.0)
                    if meta.get("gps_lon") is not None else None
                )
                media.source_metadata = _metadata_json(meta)
                # Downstream stages only read these canonical types, while source_metadata
                # retains the complete EXIF/container dictionary for future repair.
                meta.update({
                    "duration": media.duration,
                    "width": media.width,
                    "height": media.height,
                    "gps_lat": media.gps_lat,
                    "gps_lon": media.gps_lon,
                })
                media.is_raw = ext in RAW_EXT
                if ext in AUDIO:
                    media.audio_title = ensure_str(meta.get("title"), max_length=512)
                    media.audio_artist = ensure_str(meta.get("artist"), max_length=512)
                    media.audio_album = ensure_str(meta.get("album"), max_length=512)
                    media.audio_genre = ensure_str(meta.get("genre"), max_length=255)
                    media.audio_year = ensure_str(meta.get("year"), max_length=32)
                    media.audio_bitrate = int(ensure_float(meta.get("bitrate"), 0.0, minimum=0.0, maximum=100000000.0))
                    media.audio_sample_rate = int(ensure_float(meta.get("sample_rate"), 0.0, minimum=0.0, maximum=1000000.0))
                    media.audio_metadata = _metadata_json({
                        key: meta.get(key) for key in (
                            "title", "artist", "album", "genre", "year",
                            "bitrate", "sample_rate", "channels",
                        )
                    })
                    if meta.get("thumbnail"):
                        media.thumbnail = ensure_str(meta["thumbnail"], max_length=4096)
                if (
                    settings.enable_reverse_geocoding and media.gps_lat is not None and
                    media.gps_lon is not None and not media.location_label
                ):
                    try:
                        from app.services.geocoding import reverse_geocode
                        geodata=await asyncio.to_thread(reverse_geocode,media.gps_lat,media.gps_lon)
                        if geodata:
                            media.location_country=geodata.get("country","")
                            media.location_region=geodata.get("region","")
                            media.location_city=geodata.get("city","")
                            media.location_label=geodata.get("label","")
                    except Exception as geocode_error:
                        logger.warning("Reverse geocoding skipped for media %s: %s",file_id,geocode_error)
                await self._pause_checkpoint()
            else:
                try:
                    stored_metadata = json.loads(media.source_metadata or "{}")
                    meta = stored_metadata if isinstance(stored_metadata, dict) else {}
                except (TypeError, ValueError):
                    logger.warning(
                        "Stored source metadata is invalid for media_id=%s; rebuilding from typed columns",
                        file_id,
                        exc_info=True,
                    )
                    meta = {}
                meta.update({
                    "taken_at": media.taken_at.isoformat() if media.taken_at else "",
                    "duration": ensure_float(media.duration),
                    "width": int(ensure_float(media.width)),
                    "height": int(ensure_float(media.height)),
                    "gps_lat": ensure_float(media.gps_lat) if media.gps_lat is not None else None,
                    "gps_lon": ensure_float(media.gps_lon) if media.gps_lon is not None else None,
                    "title": ensure_str(media.audio_title),
                    "artist": ensure_str(media.audio_artist),
                    "album": ensure_str(media.audio_album),
                    "genre": ensure_str(media.audio_genre),
                    "year": ensure_str(media.audio_year),
                    "bitrate": ensure_float(media.audio_bitrate),
                    "sample_rate": ensure_float(media.audio_sample_rate),
                })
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
            linked_groups = db.scalars(select(Group).join(GroupFile, GroupFile.group_id == Group.id).where(GroupFile.file_id == media.id)).all()
            protected_group = any(g.is_adult or _has_adult_marker(g.name, g.description, g.rules, g.auto_created_from) for g in linked_groups)
            path_adult_hint = _has_adult_marker(path) and media.adult_source != 'reviewed'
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
        result={"description":"","objects":[],"tags":[],"scene":"","semantic_note":"","visible_text":"","adult_content":False,"adult_confidence":0.0,"adult_reason":""}
        transcript=''; thumbnail=''; ocr=''; ocr_blocks=[]; faces=[]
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
                ocr_started = time.perf_counter()
                try:
                    ocr, ocr_status, ocr_message, ocr_blocks = await asyncio.to_thread(extract_ocr_blocks_detailed,path)
                finally:
                    await self._record_analytics("ocr", media.media_type, media.size, meta.get("duration"), ocr_started)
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
                    raise RuntimeError(f"Этап 3/9 остановлен: {ocr_message}")
                if settings.enable_face_detection:
                    # Stage 3 also performs inline face detection after OCR. Keep
                    # the live label honest so a slow detector is not presented
                    # as OCR still running.
                    with SessionLocal() as stage_db:
                        stage_media = stage_db.get(MediaFile, file_id)
                        if stage_media:
                            self._stage(
                                stage_db, job_id, stage_media, "ocr", 33,
                                stage_label="OCR завершён · обнаружение лиц",
                            )
                    face_detection_started = time.perf_counter()
                    try:
                        faces, face_status, face_message = await asyncio.to_thread(
                            detect_faces_detailed, path, media_id=file_id, frame_time=None
                        )
                    finally:
                        await self._record_analytics(
                            "inline_face_detection", media.media_type, media.size,
                            meta.get("duration"), face_detection_started,
                        )
                    if face_status != "completed":
                        raise RuntimeError(f"Этап 3/9 остановлен: обнаружение лиц не выполнено: {face_message}")
                    with SessionLocal() as stage_db:
                        stage_media = stage_db.get(MediaFile, file_id)
                        if stage_media:
                            self._stage(
                                stage_db, job_id, stage_media, "ocr", 34,
                                stage_label="OCR и обнаружение лиц завершены",
                            )
                else:
                    faces = []
                with SessionLocal() as evidence_db:
                    evidence_media=evidence_db.get(MediaFile,file_id)
                    if evidence_media:
                        from app.services.analysis import normalize_ocr_text
                        evidence_media.ocr_text=normalize_ocr_text(ocr)
                        evidence_db.query(MediaOCRBlock).filter(MediaOCRBlock.media_id==file_id).delete(synchronize_session=False)
                        for block in ocr_blocks:
                            evidence_db.add(MediaOCRBlock(
                                media_id=file_id, text=str(block.get("text") or "")[:4000],
                                x=float(block.get("x") or 0), y=float(block.get("y") or 0),
                                width=float(block.get("width") or 0), height=float(block.get("height") or 0),
                                confidence=float(block.get("confidence") or 0),
                            ))
                        if settings.enable_face_detection:
                            persist_face_detections(evidence_db, file_id, faces)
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
                image_context = ensure_str(context, max_length=1200)
                if ocr:
                    image_context += "\\nТекст, предварительно распознанный OCR: " + ensure_str(ocr, max_length=4800)
                image_context = image_context[:6000]
                self.ai.trace("-> Передаю изображение в Vision", media_id=file_id, file_name=name)
                vision_started = time.perf_counter()
                try:
                    result = await self.ai.describe_image(
                        path, context=image_context, media_id=file_id, file_name=name,
                        is_final=True,
                    )
                finally:
                    await self._record_analytics("ollama_vision", media.media_type, media.size, meta.get("duration"), vision_started)
                self.ai.trace("-> Vision вернула результат в pipeline", media_id=file_id, file_name=name)
                await self._pause_checkpoint()
                if not ocr:
                    ocr=ensure_str(result.get("visible_text"), max_length=12000)
            else:
                result={"description":media.description or "", "objects":ensure_list_of_str(media.objects, max_items=12, max_length=120),
                        "tags":ensure_list_of_str(media.tags, max_items=24, max_length=100), "scene":media.scene or "", "semantic_note":media.semantic_note or "",
                        "media_type":media.ai_media_type or ("аудио" if ext in AUDIO else "видеозапись" if ext in VIDEO else "фото"),
                        "visible_text":ocr, "adult_content":bool(media.is_adult),
                        "adult_confidence":float(media.adult_confidence or 0),
                        "adult_reason":media.adult_reason or ""}
        elif ext in VIDEO:
            # Stage 2 is deliberately limited to thumbnail generation. Whisper is
            # part of stage 3 (evidence extraction) and must not invalidate a
            # successfully generated thumbnail when audio decoding fails.
            if start_stage <= 2 and end_stage >= 2:
                with SessionLocal() as stage_db:
                    stage_media=stage_db.get(MediaFile,file_id)
                    if stage_media:
                        self._stage(stage_db,job_id,stage_media,'preprocessing',12,
                                    stage_label="Создание миниатюры видео")
                thumbnail = await asyncio.to_thread(self._thumbnail_video, path, file_id)
                with SessionLocal() as preview_db:
                    preview_media = preview_db.get(MediaFile, file_id)
                    if preview_media:
                        preview_media.thumbnail = thumbnail
                        preview_db.commit()
            else:
                thumbnail = media.thumbnail or ''

            if end_stage == 2:
                self._finish_stage_slice(file_id, job_id, 2)
                return

            # Whisper is an optional module, but when enabled its failure is a
            # real stage-3 error. Keep its output durable so a later stage-4
            # retry does not decode the same audio again.
            if start_stage <= 3 and end_stage >= 3:
                with SessionLocal() as stage_db:
                    stage_media=stage_db.get(MediaFile,file_id)
                    if stage_media:
                        whisper_label = (
                            "Whisper — распознавание речи"
                            if self._whisper_is_enabled()
                            else "Whisper отключён — пропуск"
                        )
                        self._stage(stage_db,job_id,stage_media,'transcription',24,
                                    stage_label=whisper_label)
                whisper_started = time.perf_counter()
                try:
                    transcript = await self._transcribe(path)
                except asyncio.CancelledError:
                    raise
                except Exception as whisper_error:
                    logger.warning(
                        "Whisper failed for video %s; continuing with visual metadata and frames: %s",
                        name, whisper_error, exc_info=True,
                    )
                    transcript = ""
                finally:
                    await asyncio.to_thread(self._release_whisper_model)
                    await self._record_analytics("whisper", media.media_type, media.size, meta.get("duration"), whisper_started)
                whisper_result_label = (
                    "Whisper завершён — речь распознана"
                    if transcript else
                    "Whisper завершён — речь не обнаружена"
                    if self._whisper_is_enabled() else
                    "Whisper отключён — пропуск"
                )
                with SessionLocal() as evidence_db:
                    evidence_media=evidence_db.get(MediaFile,file_id)
                    if evidence_media:
                        evidence_media.transcript=transcript or ""
                        evidence_db.query(TranscriptSegment).filter(TranscriptSegment.media_id==file_id).delete(synchronize_session=False)
                        for segment in parse_transcript_segments(file_id, transcript):
                            evidence_db.add(TranscriptSegment(**segment))
                        evidence_db.commit()
                with SessionLocal() as stage_db:
                    stage_media=stage_db.get(MediaFile,file_id)
                    if stage_media:
                        self._stage(stage_db,job_id,stage_media,'transcription',26,
                                    stage_label=whisper_result_label)
                await self._pause_checkpoint()
            else:
                transcript = media.transcript or ''

            if start_stage <= 4 and end_stage >= 3:
                result=await self._analyze_video(
                    path,context,file_id,duration=float(meta.get('duration') or 0),
                    transcript=transcript,job_id=job_id,
                    existing_ocr=media.ocr_text or "",skip_ocr=start_stage>3,
                    run_vision=end_stage >= 4,end_stage=end_stage,
                    media_type=media.media_type,
                    size_bytes=int(media.size or Path(path).stat().st_size),
                )
                await self._pause_checkpoint()
                transcript=result.pop('transcript','')
                thumbnail=result.pop('thumbnail','') or thumbnail
                ocr=result.pop('ocr_text','')
            else:
                result={"description":media.description or "", "objects":ensure_list_of_str(media.objects, max_items=12, max_length=120),
                        "tags":ensure_list_of_str(media.tags, max_items=24, max_length=100), "scene":media.scene or "", "semantic_note":media.semantic_note or "",
                        "media_type":media.ai_media_type or ("аудио" if ext in AUDIO else "видеозапись" if ext in VIDEO else "фото"),
                        "visible_text":media.ocr_text or "", "adult_content":bool(media.is_adult),
                        "adult_confidence":float(media.adult_confidence or 0),
                        "adult_reason":media.adult_reason or ""}
                ocr=media.ocr_text or ''

            if end_stage == 3:
                self._finish_stage_slice(file_id, job_id, 3)
                return
        elif ext in AUDIO:
            thumbnail = media.thumbnail or ""
            ocr = media.ocr_text or ""
            try:
                audio_features = json.loads(media.audio_features or "{}")
                if not isinstance(audio_features, dict):
                    audio_features = {}
            except Exception:
                logger.warning(
                    "Stored audio_features JSON is invalid for media_id=%s; recomputing acoustic analysis.",
                    file_id,
                    exc_info=True,
                )
                audio_features = {}
            if start_stage <= 2 and end_stage >= 2:
                with SessionLocal() as stage_db:
                    stage_media=stage_db.get(MediaFile,file_id)
                    if stage_media:
                        self._stage(stage_db,job_id,stage_media,'audio_analysis',16,
                                    stage_label="Акустический анализ центрального 30-секундного фрагмента")
                audio_analysis_started = time.perf_counter()
                try:
                    audio_features = await asyncio.to_thread(analyze_audio, path, float(meta.get('duration') or 0))
                finally:
                    await self._record_analytics("audio_analysis", media.media_type, media.size, meta.get("duration"), audio_analysis_started)
                with SessionLocal() as feature_db:
                    feature_media=feature_db.get(MediaFile,file_id)
                    if feature_media:
                        feature_media.audio_features=json.dumps(audio_features,ensure_ascii=False)
                        feature_media.audio_bpm=audio_features.get('bpm')
                        feature_media.audio_key=str(audio_features.get('key') or '')
                        feature_media.audio_scale=str(audio_features.get('scale') or '')
                        feature_media.audio_type=str(audio_features.get('audio_type') or '')[:80]
                        feature_media.audio_mood=str(audio_features.get('mood') or '')[:255]
                        feature_media.audio_energy=float(audio_features.get('energy') or 0)
                        feature_media.audio_rms=float(audio_features.get('rms') or 0)
                        feature_media.audio_spectral_centroid=float(audio_features.get('spectral_centroid') or 0)
                        feature_media.audio_has_vocals=bool(audio_features.get('voice_present'))
                        feature_db.commit()
            if end_stage == 2:
                self._finish_stage_slice(file_id, job_id, 2)
                return

            if start_stage <= 3 and end_stage >= 3:
                with SessionLocal() as stage_db:
                    stage_media=stage_db.get(MediaFile,file_id)
                    if stage_media:
                        label = (
                            "VAD обнаружил голос/вокал — Whisper"
                            if audio_features.get('voice_present') and self._whisper_is_enabled()
                            else "VAD не обнаружил речь/вокал — пропуск"
                            if not audio_features.get('voice_present')
                            else "Whisper отключён — пропуск"
                        )
                        self._stage(stage_db,job_id,stage_media,'transcription',28,stage_label=label)
                transcript = ""
                if audio_features.get('voice_present') and self._whisper_is_enabled():
                    whisper_started = time.perf_counter()
                    try:
                        transcript = await self._transcribe(path)
                    except asyncio.CancelledError:
                        raise
                    except Exception as whisper_error:
                        logger.warning("Whisper failed for audio %s; continuing without transcript: %s", name, whisper_error, exc_info=True)
                        transcript = ""
                    finally:
                        await asyncio.to_thread(self._release_whisper_model)
                        await self._record_analytics("whisper", media.media_type, media.size, meta.get("duration"), whisper_started)
                with SessionLocal() as evidence_db:
                    evidence_media=evidence_db.get(MediaFile,file_id)
                    if evidence_media:
                        evidence_media.transcript=transcript or ""
                        evidence_db.query(TranscriptSegment).filter(TranscriptSegment.media_id==file_id).delete(synchronize_session=False)
                        for segment in parse_transcript_segments(file_id, transcript):
                            evidence_db.add(TranscriptSegment(**segment))
                        evidence_db.commit()
                with SessionLocal() as stage_db:
                    stage_media=stage_db.get(MediaFile,file_id)
                    if stage_media:
                        status_label = (
                            "Whisper завершён — получены таймкодированные фрагменты"
                            if transcript else
                            "VAD не обнаружил речь/вокал — пропуск"
                            if not audio_features.get('voice_present') else
                            "Whisper завершён — речь не распознана"
                        )
                        self._stage(stage_db,job_id,stage_media,'transcription',32,stage_label=status_label)
                await self._pause_checkpoint()
            else:
                transcript = media.transcript or ""

            if end_stage == 3:
                self._finish_stage_slice(file_id, job_id, 3)
                return

            if start_stage <= 4 and end_stage >= 4:
                with SessionLocal() as stage_db:
                    stage_media=stage_db.get(MediaFile,file_id)
                    if stage_media:
                        self._stage(stage_db,job_id,stage_media,'summarization',52,
                                    stage_label="Формирование смыслового паспорта аудио")
                metadata_text = (
                    f"Название: {meta.get('title') or name}; исполнитель: {meta.get('artist') or 'неизвестен'}; "
                    f"альбом: {meta.get('album') or 'неизвестен'}; жанр из тегов: {meta.get('genre') or 'не указан'}; "
                    f"год: {meta.get('year') or 'не указан'}; длительность: {float(meta.get('duration') or 0):.1f} сек."
                )
                feature_text = json.dumps(audio_features,ensure_ascii=False)
                prompt = (
                    "Ты анализируешь личную аудиотеку. Составь краткий паспорт аудиофайла на русском языке. "
                    "Не выдумывай исполнителя, жанр или события; отличай голосовую запись от музыки. "
                    "Используй только признаки и текст ниже. Верни строго JSON с полями description, genre, "
                    "mood, audio_type, tags (массив коротких тегов). "
                    f"Метаданные: {metadata_text}\nАкустические признаки: {feature_text}\n"
                    f"Расшифровка Whisper: {(transcript or 'не получена')[:9000]}"
                )
                summary = {}
                try:
                    ollama_started = time.perf_counter()
                    try:
                        raw_summary = await self.ai.generate(
                            prompt,
                            thinking_role="summarization",
                            options={"temperature": 0.2, "num_ctx": 4096, "num_predict": 650},
                            thinking_override=False,
                            keep_alive=-1,
                            response_format="json",
                            stream_context={"media_id": file_id, "file_name": name, "is_final": True},
                        )
                    finally:
                        await self._record_analytics("ollama_summary", media.media_type, media.size, meta.get("duration"), ollama_started)
                    parsed = self.ai.parse_json(raw_summary, strict=True)
                    if isinstance(parsed, dict):
                        summary = parsed
                    self.ai.trace("-> JSON сводки аудио распарсен успешно", media_id=file_id, file_name=name)
                except Exception as summary_error:
                    summary = {"_quality": "partial"}
                    logger.exception("Audio LLM summary failed for %s; retaining acoustic metadata and Whisper evidence: %s", name, summary_error)
                tags = ensure_list_of_str(summary.get("tags"), max_items=24, max_length=80)
                combined_tags = tags + ensure_list_of_str(audio_features.get("tags"), max_items=24, max_length=80)
                tags = ensure_list_of_str(combined_tags, max_items=24, max_length=80)
                genre = ensure_str(summary.get("genre") or meta.get("genre") or "", max_length=255)
                mood = ensure_str(summary.get("mood") or audio_features.get("mood") or "", max_length=255)
                audio_type = ensure_str(summary.get("audio_type") or audio_features.get("audio_type") or "аудио", max_length=80)
                description = ensure_str(
                    summary.get("description") or (
                        f"{audio_type}. {genre + '. ' if genre else ''}{mood + '.' if mood else ''}"
                    ),
                    fallback_media_description(name, Path(path).parent.name),
                    8000,
                )
                result = {
                    "description": description, "objects": [], "tags": tags,
                    "scene": mood, "media_type": audio_type,
                    "visible_text": "", "adult_content": False,
                    "adult_confidence": 0.0, "adult_reason": "",
                    "genre": genre, "mood": mood,
                }
            else:
                result={"description":media.description or "", "objects":ensure_list_of_str(media.objects, max_items=12, max_length=120),
                        "tags":ensure_list_of_str(media.tags, max_items=24, max_length=100), "scene":media.scene or "", "semantic_note":media.semantic_note or "",
                        "media_type":media.ai_media_type or media.audio_type or "аудио",
                        "visible_text":"", "adult_content":bool(media.is_adult),
                        "adult_confidence":float(media.adult_confidence or 0),
                        "adult_reason":media.adult_reason or "",
                        "genre":media.audio_genre or "", "mood":media.audio_mood or ""}
        else:
            raise ValueError(f'Неподдерживаемый тип файла: {ext}')

        result = normalize_llm_payload(
            result,
            file_name=name,
            folder_name=Path(path).parent.name,
            date_text=ensure_str(meta.get("date") or meta.get("taken_at") or ""),
            default_media_type="аудио" if ext in AUDIO else "видеозапись" if ext in VIDEO else "фото",
        )
        if not result["tags"]:
            result["tags"] = fallback_media_tags(name, Path(path).parent.name)
        description = ensure_str(result.get("description"), fallback_media_description(name, Path(path).parent.name), 8000)
        audio_context_text = ""
        if ext in AUDIO:
            audio_context_text = " ".join(filter(None,[
                meta.get('title') or name, meta.get('artist') or "", meta.get('album') or "",
                result.get('genre') or meta.get('genre') or "", result.get('mood') or "",
                str(audio_features.get('bpm') or ""), str(audio_features.get('audio_type') or ""),
            ]))
        semantic_note = ensure_str(result.get("semantic_note"), max_length=500)
        objects = ensure_list_of_str(result.get("objects"), max_items=12, max_length=120)
        object_boxes = result.get("object_boxes") if ext in IMAGE else []
        object_boxes = object_boxes if isinstance(object_boxes, list) else []
        tags = ensure_list_of_str(result.get("tags"), max_items=24, max_length=100)
        all_text='\n'.join(x for x in [description, semantic_note, ocr, transcript, audio_context_text, context, ' '.join(tags)] if x)
        self._check_stop_boundary()
        await self._pause_checkpoint()
        if start_stage <= 4 and end_stage >= 4:
            self.ai.trace("-> Начинаю запись результата Vision в SQLite", media_id=file_id, file_name=name)
            db_write_started = time.monotonic()
            with SessionLocal() as db:
                media=db.get(MediaFile,file_id)
                self._stage(db,job_id,media,'summarization',62)
                media.description=description
                media.transcript=transcript
                media.ocr_text=ocr
                media.tags=json.dumps(tags,ensure_ascii=False)
                media.objects=json.dumps(objects,ensure_ascii=False)
                if ext in IMAGE:
                    db.query(MediaObjectBox).filter(
                        MediaObjectBox.media_id == file_id
                    ).delete(synchronize_session=False)
                    for object_box in object_boxes[:32]:
                        db.add(MediaObjectBox(
                            media_id=file_id,
                            label=ensure_str(object_box.get("label"), max_length=255),
                            description=ensure_str(object_box.get("description"), max_length=1000),
                            x=ensure_float(object_box.get("x"), 0.0, minimum=0.0, maximum=1.0),
                            y=ensure_float(object_box.get("y"), 0.0, minimum=0.0, maximum=1.0),
                            width=ensure_float(object_box.get("width"), 0.0, minimum=0.0, maximum=1.0),
                            height=ensure_float(object_box.get("height"), 0.0, minimum=0.0, maximum=1.0),
                            confidence=ensure_float(object_box.get("confidence"), 0.0, minimum=0.0, maximum=1.0),
                        ))
                media.scene=ensure_str(result.get("scene"), max_length=255)
                media.semantic_note=semantic_note
                media.analysis_quality=ensure_str(result.get("_quality"), "complete", 24)
                media.analysis_error=ensure_str(result.get("_analysis_error"), max_length=4000)
                media.ai_raw_response=ensure_str(result.get("_raw_response"), max_length=24000)
                media.ai_media_type=ensure_str(result.get("media_type") or media.ai_media_type or ("аудио" if ext in AUDIO else "видеозапись" if ext in VIDEO else "фото"), max_length=80)
                if ext in AUDIO:
                    media.audio_type=ensure_str(result.get("audio_type") or result.get("media_type") or media.audio_type or "", max_length=80)
                    media.audio_genre=ensure_str(result.get("genre") or media.audio_genre or "", max_length=255)
                    media.audio_mood=ensure_str(result.get("mood") or media.audio_mood or "", max_length=255)
                media.thumbnail=thumbnail
                vision_face_audit = result.get("vision_face_audit")
                if isinstance(vision_face_audit, dict) and vision_face_audit.get("available"):
                    try:
                        stored_source_metadata = json.loads(media.source_metadata or "{}")
                    except (TypeError, ValueError):
                        stored_source_metadata = {}
                    if not isinstance(stored_source_metadata, dict):
                        stored_source_metadata = {}
                    audit = {
                        **vision_face_audit,
                        "model": ensure_str(settings.vision_model, max_length=120),
                        "stage": 4,
                        "updated_at": datetime.utcnow().isoformat(),
                    }
                    # For still images, compare Ollama's independent estimate with
                    # the persisted YuNet count. Keep both values; never overwrite
                    # MediaFile.face_count with a language-model guess.
                    if ext in IMAGE:
                        detector_count = max(0, int(media.face_count or 0))
                        audit["yunet_face_count"] = detector_count
                        audit["count_delta"] = int(audit["face_count"]) - detector_count
                        audit["review_recommended"] = bool(
                            float(audit["confidence"] or 0.0) >= 0.65
                            and int(audit["count_delta"]) != 0
                        )
                    # Keep the compact audit at the front so oversized EXIF
                    # metadata cannot evict it from _metadata_json's bounded form.
                    stored_source_metadata = {
                        "vision_face_audit": audit,
                        **stored_source_metadata,
                    }
                    media.source_metadata = _metadata_json(stored_source_metadata)
                    logger.info(
                        "Vision face audit media_id=%s: ollama=%s (confidence=%.2f), yunet=%s, review=%s",
                        file_id,
                        audit["face_count"],
                        float(audit["confidence"] or 0.0),
                        audit.get("yunet_face_count", "not-compared"),
                        audit.get("review_recommended", False),
                    )
                adult_confidence = ensure_float(result.get("adult_confidence"), 0.0, minimum=0.0, maximum=1.0)
                adult_content = ensure_bool(result.get("adult_content"), False)
                adult_reason = ensure_str(result.get("adult_reason"), max_length=1000)
                media.source_metadata = store_adult_ai_vote(
                    media.source_metadata, adult_content, adult_confidence, adult_reason
                )
                apply_ai_adult_vote(
                    media,
                    adult_content,
                    adult_confidence,
                    adult_threshold=settings.adult_classification_threshold,
                    nudenet_threshold=settings.nsfw_score_threshold,
                    enabled=settings.auto_classify_adult,
                    path_hint=_has_adult_marker(path) and media.adult_source not in {"reviewed", "manual"},
                    reason=adult_reason,
                )
                db.commit()
            self.ai.trace(
                "-> Записано в БД",
                media_id=file_id,
                file_name=name,
                db_commit_seconds=round(time.monotonic() - db_write_started, 3),
            )
            if end_stage == 4:
                self._finish_stage_slice(file_id, job_id, 4)
                return
        else:
            with SessionLocal() as db:
                media=db.get(MediaFile,file_id)
                tags=ensure_list_of_str(media.tags, max_items=24, max_length=100)
                result={"description":media.description or "", "objects":ensure_list_of_str(media.objects, max_items=12, max_length=120),
                        "tags":tags, "scene":media.scene or "", "semantic_note":media.semantic_note or "",
                        "visible_text":media.ocr_text or "",
                        "adult_content":bool(media.is_adult), "adult_confidence":float(media.adult_confidence or 0),
                        "adult_reason":media.adult_reason or ""}
                description=ensure_str(media.description, max_length=8000)
                ocr=media.ocr_text or ''
                transcript=media.transcript or ''
                thumbnail=media.thumbnail or ''
        audio_context_text = ""
        if ext in AUDIO:
            audio_context_text = " ".join(filter(None,[
                meta.get('title') or name, meta.get('artist') or "", meta.get('album') or "",
                result.get('genre') or meta.get('genre') or "", result.get('mood') or "",
                str(audio_features.get('bpm') or ""), str(audio_features.get('audio_type') or ""),
            ]))
        result = normalize_llm_payload(
            result,
            file_name=name,
            folder_name=Path(path).parent.name,
            date_text=ensure_str(meta.get("date") or meta.get("taken_at") or ""),
            default_media_type="аудио" if ext in AUDIO else "видеозапись" if ext in VIDEO else "фото",
        )
        description = ensure_str(result.get("description"), fallback_media_description(name, Path(path).parent.name), 8000)
        semantic_note = ensure_str(result.get("semantic_note"), max_length=500)
        result["objects"] = ensure_list_of_str(result.get("objects"), max_items=12, max_length=120)
        result["tags"] = ensure_list_of_str(result.get("tags"), max_items=24, max_length=100)
        all_text='\n'.join(x for x in [description, semantic_note, ensure_str(ocr), ensure_str(transcript), audio_context_text, context, ' '.join(result["tags"])] if x)
        self._check_stop_boundary()
        await self._pause_checkpoint()

        event_id=None; event_name=''; event_date=''
        if start_stage <= 5 and end_stage >= 5:
            with SessionLocal() as db:
                media=db.get(MediaFile,file_id)
                self._stage(db,job_id,media,'grouping',70)
                media.status='processing'
                media.error=''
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
                tags=ensure_list_of_str(result.get("tags"))
                # Stage 5 is data preparation only. Rule-derived semantic groups and
                # archive albums are deferred until the Qdrant + Kùzu + face barriers.
                self._apply_folder_group_membership(db, media)
                group_links=[(row.group_id,db.get(Group,row.group_id).name) for row in db.scalars(select(GroupFile).where(GroupFile.file_id==file_id)).all() if db.get(Group,row.group_id)]
                db.commit()
        else:
            with SessionLocal() as db:
                media=db.get(MediaFile,file_id)
                tags=ensure_list_of_str(result.get("tags"))
                link=db.scalar(select(MediaEvent).where(MediaEvent.file_id==file_id).order_by(MediaEvent.id.desc()).limit(1))
                if link:
                    event=db.get(Event,link.event_id)
                    if event:
                        event_id=event.id
                        event_name=event.name
                        event_date=event.date_start.strftime('%Y-%m-%d') if event.date_start else ''
                group_links=[(row.group_id,db.get(Group,row.group_id).name) for row in db.scalars(select(GroupFile).where(GroupFile.file_id==file_id)).all() if db.get(Group,row.group_id)]
        # Stage 5 is local-only; archive-wide smart albums are created at stage 9.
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
                await self._pause_checkpoint()
                with SessionLocal() as context_db:
                    context_media=context_db.get(MediaFile,file_id)
                    people_rows=context_db.scalars(
                        select(FaceProfile).join(FaceRegion,FaceRegion.profile_id==FaceProfile.id)
                        .where(FaceRegion.file_id==file_id,FaceProfile.name!='').distinct()
                    ).all()
                    linked_rows=context_db.scalars(
                        select(Group).join(GroupFile,GroupFile.group_id==Group.id).where(GroupFile.file_id==file_id)
                    ).all()
                    rich_people=[{"id":str(person.id),"name":person.name} for person in people_rows]
                    rich_groups=[{"id":str(group.id),"name":group.name,"kind":group.kind} for group in linked_rows]
                    location={
                        "country":context_media.location_country if context_media else "",
                        "region":context_media.location_region if context_media else "",
                        "city":context_media.location_city if context_media else "",
                        "label":context_media.location_label if context_media else "",
                        "lat":context_media.gps_lat if context_media else None,
                        "lon":context_media.gps_lon if context_media else None,
                    }
                    transcript_segments=parse_transcript_segments(file_id,transcript)
                    ai_media_type=ensure_str(result.get("media_type") or ("аудио" if ext in AUDIO else "видеозапись" if ext in VIDEO else "фото"), max_length=80)
                    folder={"path":str(Path(path).parent),"name":Path(path).parent.name}
                    people_names=[item["name"] for item in rich_people]
                    group_names=[item["name"] for item in rich_groups]
                    audio_index_text = ""
                    if context_media and context_media.media_type == "audio":
                        audio_index_text = " ".join(filter(None,[
                            context_media.audio_title, context_media.audio_artist, context_media.audio_album,
                            context_media.audio_genre, context_media.audio_type, context_media.audio_mood,
                            f"BPM {context_media.audio_bpm}" if context_media.audio_bpm else "",
                            context_media.audio_key, context_media.audio_scale,
                        ]))
                    enriched_text="\n".join(filter(None,[
                        all_text,
                        audio_index_text,
                        "Люди: "+", ".join(people_names) if people_names else "",
                        "Место: "+", ".join(str(location.get(key) or "") for key in ("country","region","city","label")) if any(location.get(key) for key in ("country","region","city","label")) else "",
                        "Группы: "+", ".join(group_names) if group_names else "",
                        "Тип: "+ai_media_type,
                    ]))
                    payload={
                        "path":path,"name":name,"type":'audio' if ext in AUDIO else 'video' if ext in VIDEO else 'image',
                        "media_type":ai_media_type,"tags":ensure_list_of_str(result.get("tags")),
                        "audio":{"title":context_media.audio_title if context_media else "",
                                 "artist":context_media.audio_artist if context_media else "",
                                 "album":context_media.audio_album if context_media else "",
                                 "genre":context_media.audio_genre if context_media else "",
                                 "type":context_media.audio_type if context_media else "",
                                 "bpm":context_media.audio_bpm if context_media else None,
                                 "key":context_media.audio_key if context_media else "",
                                 "scale":context_media.audio_scale if context_media else "",
                                 "mood":context_media.audio_mood if context_media else "",
                                 "energy":context_media.audio_energy if context_media else 0,
                                 "has_vocals":bool(context_media.audio_has_vocals) if context_media else False},
                        "catalog":catalog_name,"folder":folder,"folder_path":folder["path"],
                        "folder_name":folder.get("name") or Path(folder["path"]).name,
                        "media_type":context_media.media_type if context_media else ("audio" if ext in AUDIO else "video" if ext in VIDEO else "image"),
                        "is_nsfw":bool(context_media.is_nsfw) if context_media else False,
                        "year":(
                            context_media.taken_at.year if context_media and context_media.taken_at else
                            datetime.fromtimestamp(float(context_media.mtime or 0)).year if context_media and context_media.mtime is not None else
                            context_media.created_at.year if context_media and context_media.created_at else None
                        ),
                        "description":description[:4000],"ocr_text":ocr[:8000],
                        "transcript":transcript[:8000],"transcript_segments":transcript_segments[:200],
                        "people":rich_people,"people_names":people_names,
                        "people_ids":[str(item["id"]) for item in rich_people],
                        "groups":rich_groups,"group_names":group_names,
                        "group_ids":[str(item["id"]) for item in rich_groups],
                        "ai_groups":[item["name"] for item in rich_groups if item["kind"]=="semantic"],
                        "location":location,"country":location["country"],"region":location["region"],
                        "location_region":location["region"],
                        "city":location["city"],"location_label":location["label"],
                        "gps_lat":location["lat"],"gps_lon":location["lon"],
                        "taken_at":context_media.taken_at.isoformat() if context_media and context_media.taken_at else "",
                        "season":(
                            "зима" if context_media and context_media.taken_at and context_media.taken_at.month in (12,1,2) else
                            "весна" if context_media and context_media.taken_at and context_media.taken_at.month in (3,4,5) else
                            "лето" if context_media and context_media.taken_at and context_media.taken_at.month in (6,7,8) else
                            "осень" if context_media and context_media.taken_at else ""
                        ),
                    }
                vector=await self.ai.embed(enriched_text[:24000])
                await self._pause_checkpoint()
                self.vectors.upsert(file_id,vector,payload)
                # Queue the cross-modal vector as part of stage 6/9. It runs in its
                # own durable worker so a SigLIP/CUDA failure never destroys the
                # already committed text embedding or blocks unrelated files.
                if settings.enable_siglip and module_registry.is_enabled("siglip"):
                    try:
                        from app.workers.visual_worker import visual_worker
                        visual_worker.enqueue_file(file_id)
                    except Exception:
                        logger.exception(
                            "Could not queue SigLIP visual embedding for media_id=%s",
                            file_id,
                        )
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
                raise RuntimeError(f"Этап 6/9 не выполнен: семантический индекс не создан: {exc}") from exc
        if end_stage == 6:
            self._finish_stage_slice(file_id, job_id, 6)
            return

    
    

        if 'rich_people' not in locals():
            with SessionLocal() as context_db:
                context_media=context_db.get(MediaFile,file_id)
                people_rows=context_db.scalars(
                    select(FaceProfile).join(FaceRegion,FaceRegion.profile_id==FaceProfile.id)
                    .where(FaceRegion.file_id==file_id,FaceProfile.name!='').distinct()
                ).all()
                linked_rows=context_db.scalars(
                    select(Group).join(GroupFile,GroupFile.group_id==Group.id).where(GroupFile.file_id==file_id)
                ).all()
                rich_people=[{"id":str(person.id),"name":person.name} for person in people_rows]
                rich_groups=[{"id":str(group.id),"name":group.name,"kind":group.kind} for group in linked_rows]
                location={
                    "country":context_media.location_country if context_media else "",
                    "region":context_media.location_region if context_media else "",
                    "city":context_media.location_city if context_media else "",
                    "label":context_media.location_label if context_media else "",
                    "lat":context_media.gps_lat if context_media else None,
                    "lon":context_media.gps_lon if context_media else None,
                }
                transcript_segments=parse_transcript_segments(file_id,transcript)
                ai_media_type=ensure_str(result.get("media_type") or ("аудио" if ext in AUDIO else "видеозапись" if ext in VIDEO else "фото"), max_length=80)
                folder={"path":str(Path(path).parent),"name":Path(path).parent.name}

        with SessionLocal() as stage_db:
            stage_media=stage_db.get(MediaFile,file_id)
            if stage_media: self._stage(stage_db,job_id,stage_media,'graph',92)
        try:
            if not getattr(self.graph, "conn", None):
                raise RuntimeError(
                    f"Kuzu GraphStore недоступен: {getattr(self.graph, 'error', '') or 'соединение не установлено'}"
                )
            audio_fields = None
            if ext in AUDIO:
                with SessionLocal() as audio_db:
                    audio_media = audio_db.get(MediaFile, file_id)
                    if audio_media:
                        audio_fields = {
                            "artist": audio_media.audio_artist,
                            "genre": audio_media.audio_genre,
                            "mood": audio_media.audio_mood,
                        }

            self.graph.add_processed_media(
                str(file_id),
                media_fields={
                    "path": path,
                    "name": name,
                    "description": description,
                    "catalog_name": catalog_name,
                    "catalog_path": catalog_path,
                    "tags": tags,
                    "event_id": event_id,
                    "event_name": event_name,
                    "event_date": event_date,
                    "objects": ensure_list_of_str(
                        result.get("objects"),
                        max_items=12,
                        max_length=120,
                    ),
                    "taken_at": media.taken_at.strftime("%Y-%m-%d") if media.taken_at else "",
                    "gps_lat": media.gps_lat,
                    "gps_lon": media.gps_lon,
                },
                group_links=group_links,
                multimodal_fields={
                    "people": rich_people,
                    "location": location,
                    "folder": folder,
                    "groups": rich_groups,
                    "media_type": ai_media_type,
                    "transcript_segments": transcript_segments,
                },
                audio_fields=audio_fields,
            )
        except Exception as exc:
            raise RuntimeError(f"Этап 7/9 не выполнен: графовый индекс не обновлён: {exc}") from exc

        # Persist the three nearest semantic neighbours in Kùzu as real edges.
        # The Qdrant HNSW index already contains every file's text embedding.
        try:
            stored_points = self.vectors.retrieve_visual_vectors([file_id], batch_size=1)
            source_vector = getattr(stored_points[0], "vector", None) if stored_points else None
            if isinstance(source_vector, dict):
                source_vector = next(iter(source_vector.values()), None)
            use_visual_similarity = isinstance(source_vector, (list, tuple)) and bool(source_vector)
            if not use_visual_similarity:
                stored_points = self.vectors.retrieve_vectors([file_id], batch_size=1)
                source_vector = getattr(stored_points[0], "vector", None) if stored_points else None
                if isinstance(source_vector, dict):
                    source_vector = next(iter(source_vector.values()), None)
            if isinstance(source_vector, (list, tuple)) and source_vector:
                nearest = (
                    self.vectors.search_visual(list(source_vector), limit=12)
                    if use_visual_similarity else self.vectors.search(list(source_vector), limit=12)
                )
                neighbours = []
                for match in nearest or []:
                    try:
                        neighbour_id = str(int(match.id))
                        similarity = float(match.score or 0.0)
                    except (AttributeError, TypeError, ValueError):
                        continue
                    if neighbour_id != str(file_id) and similarity > 0.72:
                        neighbours.append((neighbour_id, similarity))
                neighbours.sort(key=lambda item: item[1], reverse=True)
                self.graph.replace_similar_links(str(file_id), neighbours[:3])
                logger.debug(
                    "Persisted %s SIMILAR_TO neighbors for media_id=%s",
                    "SigLIP" if use_visual_similarity else "text-vector",
                    file_id,
                )
        except Exception:
            # Missing embeddings must not invalidate an otherwise complete graph row.
            logger.warning(
                "Could not persist Kùzu SIMILAR_TO edges for media_id=%s",
                file_id,
                exc_info=True,
            )

        await self._pause_checkpoint()
        # AI inputs are prepared in memory. Remove any legacy sidecar from older builds.
        if ext in IMAGE:
            try:
                (resolve_data_path(settings.data_dir) / "analysis_previews" / f"{file_id}.jpg").unlink(missing_ok=True)
            except OSError:
                logger.debug(
                    "Could not remove legacy analysis preview sidecar for media_id=%s",
                    file_id,
                    exc_info=True,
                )
        # Only report "completed" after semantic indexing and graph work have run.
        with SessionLocal() as complete_db:
            completed_media=complete_db.get(MediaFile,file_id)
            completed_job=complete_db.get(Job,job_id)
            if completed_media and completed_job:
                graph_record = complete_db.scalar(select(ProcessingStageRecord).where(
                    ProcessingStageRecord.job_id == job_id,
                    ProcessingStageRecord.stage_index == 7,
                ))
                if graph_record is None:
                    graph_record = ProcessingStageRecord(
                        job_id=job_id,
                        file_id=file_id,
                        stage_index=7,
                        stage_key="graph",
                        status="completed",
                        message="Граф связей и связи каталога сохранены.",
                        started_at=datetime.utcnow(),
                        completed_at=datetime.utcnow(),
                    )
                    complete_db.add(graph_record)
                else:
                    graph_record.stage_key = "graph"
                    graph_record.status = "completed"
                    graph_record.message = graph_record.message or "Граф связей и связи каталога сохранены."
                    graph_record.completed_at = datetime.utcnow()
                # Stage 7 has finished, but image/video files stay visibly in
                # processing until the separate stage-8 YuNet/SFace queue completes.
                needs_face_stage = bool(
                    settings.enable_face_detection and completed_media.media_type in {"image", "video"}
                )
                completed_media.status = "processing" if needs_face_stage else "completed"
                completed_media.progress = 88 if needs_face_stage else 100
                # Do not expose a file to the independent face worker until the
                # catalog-wide stages 1–7 barrier has drained in Processor.
                # Processor moves stage_7_wait -> face_detection atomically when
                # it enqueues the completed catalog batch.
                completed_media.stage = "stage_7_wait" if needs_face_stage else "completed"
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
            hub.publish_threadsafe({'type':'library.changed','reason':'media-analysis-complete','catalogs':[],'files':[{'id':file_id,'path':path,'name':name,'media_type':'audio' if ext in AUDIO else 'video' if ext in VIDEO else 'image'}]})
        except Exception:
            logger.exception(
                "Media analysis committed but library.changed realtime notification failed: media_id=%s file=%s",
                file_id, name,
            )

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
                logger.debug(
                    "Could not resolve folder membership for media path=%s catalog_id=%s",
                    media.path, catalog.id,
                    exc_info=True,
                )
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

    async def _create_ai_groups_from_vectors(self, catalog_id=None, force=False):
        """Create archive-wide AI albums after stages 1-8 have completed.

        Vectors are retrieved from Qdrant in bounded batches and clustered in RAM
        with an O(N*K) spherical macro-clustering pass. No N-by-N distance matrix
        or per-file Ollama call is used. SQL membership and Kùzu graph edges are
        written in resumable batches of at most 500 records.
        """
        if not settings.auto_create_groups and not force:
            return {"status": "disabled", "groups": 0, "files": 0}

        import hashlib
        import os
        from collections import Counter
        from difflib import SequenceMatcher
        import numpy as np
        from app.db.models import Group, GroupFile, Catalog, ArchiveGroupingState, FaceRegion
        from app.services.archive_grouping import (
            archive_grouping_scope_key,
            compact_grouping_excerpt,
            extract_grouping_terms,
            macro_cluster_vectors,
            normalize_group_text,
        )

        scope_key = archive_grouping_scope_key(catalog_id)
        scope_marker = f"ai-album:{scope_key}:"
        legacy_scope_marker = f"ai-archive:{scope_key}:"
        batch_size = 500

        def update_state(**values):
            with SessionLocal() as state_db:
                state = state_db.get(ArchiveGroupingState, scope_key)
                if state is None:
                    state = ArchiveGroupingState(scope_key=scope_key, catalog_id=catalog_id)
                    state_db.add(state)
                was_completed = str(state.status or "") in {"completed", "empty", "cached"}
                attempt_started = state.last_attempt_at
                media_count = int(state.last_media_count or 0)
                for key, value in values.items():
                    setattr(state, key, value)
                completed_now = str(values.get("status") or "") in {"completed", "empty"}
                elapsed = (
                    max(0.0, (datetime.utcnow() - attempt_started).total_seconds())
                    if completed_now and not was_completed and attempt_started is not None
                    else 0.0
                )
                state_db.commit()
                if elapsed >= 0.1:
                    # One aggregate sample per catalogue generation, not one
                    # synthetic sample per file or per generated group.
                    record_operation("stage_9", "catalog", max(1, media_count) * 1024, elapsed)
                current = self.current or {}
                if int(current.get("stage_index") or 0) == 9:
                    self.current = {
                        **current,
                        "progress": int(state.progress or current.get("progress") or 0),
                        "stage_label": current.get("stage_label") or "Этап 9/9 · Финальные ИИ-альбомы",
                        "album_groups": int(state.group_count or 0),
                        "album_clusters": int(state.cluster_count or 0),
                        "album_vectors": int(state.processed_vectors or 0),
                        "album_total_vectors": int(state.total_vectors or 0),
                        "album_state": str(state.status or ""),
                        "error": str(state.error or ""),
                    }

        try:
            # Snapshot only files whose stage-6 vectorization is durably complete.
            with SessionLocal() as db:
                catalog = db.get(Catalog, int(catalog_id)) if catalog_id is not None else None
                if catalog_id is not None and catalog is None:
                    return {"status": "missing_catalog", "groups": 0, "files": 0}
                catalog_label = ensure_str(catalog.name if catalog else "Вся библиотека", "Вся библиотека", 255)
                latest_jobs = (
                    select(Job.file_id.label("file_id"), func.max(Job.id).label("job_id"))
                    .group_by(Job.file_id).subquery()
                )
                stage6_ready_ids = (
                    select(ProcessingStageRecord.file_id)
                    .join(Job, ProcessingStageRecord.job_id == Job.id)
                    .join(
                        latest_jobs,
                        and_(
                            latest_jobs.c.file_id == Job.file_id,
                            latest_jobs.c.job_id == Job.id,
                        ),
                    )
                    .where(
                        ProcessingStageRecord.stage_index == 6,
                        ProcessingStageRecord.status.in_(("completed", "skipped")),
                    )
                )
                # Load only compact per-file metadata here. OCR, Whisper and Vision
                # text can be megabytes per catalog and is fetched later in bounded
                # 500-file batches only for each cluster dossier.
                query = select(
                    MediaFile.id, MediaFile.path, MediaFile.name, MediaFile.media_type,
                    MediaFile.content_fingerprint, MediaFile.analysis_fingerprint,
                    MediaFile.taken_at, MediaFile.location_city, MediaFile.gps_lat, MediaFile.gps_lon,
                ).where(
                    MediaFile.is_missing.is_(False),
                    MediaFile.is_hidden.is_(False),
                    MediaFile.is_adult.is_(False),
                    or_(MediaFile.status == "completed", MediaFile.id.in_(stage6_ready_ids)),
                )
                scope_filter = catalog_path_filter(db, catalog_id)
                if scope_filter is not None:
                    query = query.where(scope_filter)

                # A nested catalog owns its files independently. Do not duplicate its
                # media in the parent catalog's album run.
                if catalog_id is not None and catalog is not None:
                    parent_root = os.path.normcase(os.path.abspath(str(catalog.path or "")))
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
                        for separator in {os.sep, "/", "\\"}:
                            prefix = child_root if child_root.endswith(separator) else child_root + separator
                            query = query.where(~MediaFile.path.startswith(prefix, autoescape=True))

                rows = db.execute(query.order_by(MediaFile.id)).all()
                state = db.get(ArchiveGroupingState, scope_key)
                if state is None:
                    state = ArchiveGroupingState(scope_key=scope_key, catalog_id=catalog_id)
                    db.add(state)
                    db.flush()

                signature_hasher = hashlib.sha256()
                signature_hasher.update(str(settings.embedding_model).encode("utf-8", "ignore"))
                signature_hasher.update(b"|archive-albums-v2|")
                for row in rows:
                    payload = [
                        int(row.id), str(row.content_fingerprint or ""),
                        str(row.analysis_fingerprint or ""),
                        row.taken_at.isoformat() if row.taken_at else "",
                        str(row.location_city or ""),
                        round(float(row.gps_lat), 5) if row.gps_lat is not None else None,
                        round(float(row.gps_lon), 5) if row.gps_lon is not None else None,
                    ]
                    signature_hasher.update(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                    signature_hasher.update(b"\n")

                # OCR/Whisper changes must also invalidate the album revision.
                # Hash them in small SQL batches instead of selecting all full text
                # columns with the archive-wide metadata snapshot.
                signature_file_ids = [int(row.id) for row in rows]
                for text_offset in range(0, len(signature_file_ids), 50):
                    text_ids = signature_file_ids[text_offset:text_offset + 50]
                    text_rows = db.execute(
                        select(MediaFile.id, MediaFile.ocr_text, MediaFile.transcript)
                        .where(MediaFile.id.in_(text_ids))
                        .order_by(MediaFile.id)
                    ).all()
                    for text_row in text_rows:
                        ocr_hash = hashlib.sha256(
                            str(text_row.ocr_text or "").encode("utf-8", errors="replace")
                        ).hexdigest()
                        transcript_hash = hashlib.sha256(
                            str(text_row.transcript or "").encode("utf-8", errors="replace")
                        ).hexdigest()
                        signature_hasher.update(
                            f"{int(text_row.id)}:{ocr_hash}:{transcript_hash}\n".encode("ascii")
                        )
                signature = signature_hasher.hexdigest()
                force = bool(force or state.force_requested)

                # A killed worker can safely resume. The same signature is not
                # considered complete until SQL and Kùzu membership writes finish.
                if (
                    not force
                    and state.last_signature == signature
                    and state.status in {"completed", "empty", "cached", "disabled"}
                    and int(state.progress or 0) >= 100
                ):
                    return {"status": "cached", "groups": int(state.group_count or 0),
                            "files": len(rows), "signature": signature}

                state.status = "processing"
                state.error = ""
                state.progress = 3
                state.total_vectors = 0
                state.processed_vectors = 0
                state.group_count = 0
                state.cluster_count = 0
                state.last_attempt_at = datetime.utcnow()
                state.force_requested = False
                state.catalog_id = catalog_id
                state.last_media_count = len(rows)
                state.last_signature = signature
                db.commit()

                existing_group_scope_conditions = [
                    Group.auto_created_from.like(f"{scope_marker}%"),
                    Group.auto_created_from.like(f"{legacy_scope_marker}%"),
                ]
                if scope_key == "all":
                    # Preserve the unscoped legacy identifiers used by older
                    # global album generators. They must be presented to Ollama
                    # as protected context, never silently duplicated/replaced.
                    existing_group_scope_conditions.extend([
                        Group.auto_created_from == "ai",
                        (
                            Group.auto_created_from.like("ai-archive:%")
                            & ~Group.auto_created_from.like("ai-archive:catalog:%")
                            & ~Group.auto_created_from.like("ai-archive:all:%")
                        ),
                    ])
                existing_groups = db.scalars(select(Group).where(
                    Group.is_auto_generated.is_(True),
                    or_(*existing_group_scope_conditions),
                )).all()
                protected_groups = [
                    group for group in existing_groups
                    if bool(group.is_user_modified or group.is_pinned)
                ]
                protected_group_ids = [int(group.id) for group in protected_groups]
                protected_file_ids = {
                    int(value) for value in db.scalars(
                        select(GroupFile.file_id).where(GroupFile.group_id.in_(protected_group_ids))
                    ).all()
                } if protected_group_ids else set()
                mutable_existing = [group for group in existing_groups if group not in protected_groups]
                protected_album_context = [
                    {
                        "name": ensure_str(group.name, max_length=100),
                        "description": compact_grouping_excerpt(group.description, 140),
                        "keywords": compact_grouping_excerpt(group.rules, 120),
                    }
                    for group in protected_groups
                ]

                recognized_file_ids = {
                    int(value) for value in db.scalars(
                        select(FaceRegion.file_id).where(
                            FaceRegion.status == "clustered",
                            FaceRegion.profile_id.is_not(None),
                        ).distinct()
                    ).all()
                }
                # Keep the last published album count visible while a new
                # revision is being analysed or recovered.
                state.group_count = len(existing_groups)
                db.commit()

            if len(rows) < 15:
                update_state(
                    status="empty", progress=100, total_vectors=0, processed_vectors=0,
                    group_count=len(existing_groups), cluster_count=0,
                    error=f"Для макро-альбомов нужно минимум 15 файлов; найдено {len(rows)}.",
                    last_success_at=datetime.utcnow(),
                )
                return {"status": "empty", "groups": len(existing_groups), "files": len(rows), "signature": signature}

            file_ids = [int(row.id) for row in rows]
            if not getattr(self.vectors, "client", None):
                raise RuntimeError(
                    f"Qdrant недоступен для финальной генерации альбомов: "
                    f"{getattr(self.vectors, 'mode', 'клиент не инициализирован')}"
                )
            try:
                if not self.vectors.client.collection_exists(self.vectors.collection_name):
                    raise RuntimeError("Коллекция эмбеддингов Qdrant ещё не создана.")
            except Exception as qdrant_error:
                raise RuntimeError(f"Не удалось проверить коллекцию Qdrant: {qdrant_error}") from qdrant_error
            row_by_id = {int(row.id): row for row in rows}
            position_by_id = {media_id: position for position, media_id in enumerate(file_ids)}
            vector_present = np.zeros(len(file_ids), dtype=np.bool_)
            matrix = None
            vector_dimension = None
            vector_batch_count = (len(file_ids) + 499) // 500
            for batch_index, offset in enumerate(range(0, len(file_ids), 500), start=1):
                batch_ids = file_ids[offset:offset + 500]
                points = self.vectors.retrieve_vectors(batch_ids, batch_size=500)
                for point in points:
                    try:
                        media_id = int(point.id)
                        row_position = position_by_id.get(media_id)
                    except (TypeError, ValueError):
                        continue
                    if row_position is None:
                        continue
                    vector = getattr(point, "vector", None)
                    if isinstance(vector, dict):
                        vector = next(iter(vector.values()), None)
                    if not isinstance(vector, (list, tuple)) or not vector:
                        continue
                    try:
                        values = np.asarray(vector, dtype=np.float32)
                    except (TypeError, ValueError):
                        continue
                    if values.ndim != 1 or not np.all(np.isfinite(values)):
                        continue
                    norm = float(np.linalg.norm(values))
                    if norm <= 1e-12:
                        continue
                    if vector_dimension is None:
                        vector_dimension = int(values.shape[0])
                        matrix = np.empty(
                            (len(file_ids), vector_dimension),
                            dtype=np.float32,
                        )
                    elif int(values.shape[0]) != vector_dimension:
                        raise RuntimeError(
                            f"Несовместимая размерность embedding для файла {media_id}: "
                            f"{values.shape[0]} вместо {vector_dimension}."
                        )
                    matrix[row_position] = values / norm
                    vector_present[row_position] = True
                # Do not keep full Qdrant point objects alive for the next chunk.
                del points
                if batch_index == 1 or batch_index % 10 == 0 or batch_index == vector_batch_count:
                    update_state(
                        progress=3 + int(17 * min(offset + len(batch_ids), len(file_ids)) / max(1, len(file_ids))),
                        total_vectors=len(file_ids),
                        processed_vectors=int(vector_present.sum()),
                        error=(
                            f"Чтение эмбеддингов Qdrant: "
                            f"{int(vector_present.sum()):,} / {len(file_ids):,}."
                        ),
                    )

            missing_vector_count = int((~vector_present).sum())
            if missing_vector_count:
                raise RuntimeError(
                    f"В Qdrant отсутствуют векторы для {missing_vector_count} из {len(file_ids)} "
                    "файлов выбранного архива. Проверь stage 6 и повтори индексацию до генерации альбомов."
                )
            if matrix is None or len(file_ids) < 15:
                raise RuntimeError(
                    f"Для генерации макро-альбомов нужно не менее 15 векторов; "
                    f"в Qdrant подтверждено {int(vector_present.sum())}."
                )

            ordered_ids = file_ids
            clustering = macro_cluster_vectors(matrix, max_clusters=45, tail_similarity=0.72, seed=42)
            clusters = clustering["clusters"]
            if not clusters:
                update_state(
                    status="empty", progress=100, total_vectors=len(ordered_ids),
                    processed_vectors=len(ordered_ids), group_count=len(existing_groups), cluster_count=0,
                    error="Не удалось сформировать ни одного макро-кластера минимального размера.",
                    last_success_at=datetime.utcnow(),
                )
                return {"status": "empty", "groups": len(existing_groups), "files": len(ordered_ids), "signature": signature}

            update_state(
                progress=22, total_vectors=len(ordered_ids), processed_vectors=len(ordered_ids),
                cluster_count=len(clusters), error="",
            )

            # Keep archive-wide metadata small. Full OCR/transcript text is fetched
            # only in 500-file chunks per cluster; only 3–5 medoid rows are kept
            # with their full descriptions/tags for the Ollama dossier.
            # Kùzu adds its already-built people, event, topic and location edges.
            if not getattr(self.graph, "conn", None):
                raise RuntimeError("Kùzu недоступен для подготовки досье ИИ-альбомов.")

            dossiers = []
            cluster_files = {}
            with SessionLocal() as evidence_db:
                for cluster_number, member_indices in enumerate(clusters, start=1):
                    indices = np.asarray(member_indices, dtype=np.int64)
                    cluster_vectors = matrix[indices]
                    centroid = np.asarray(clustering["centroids"][cluster_number - 1], dtype=np.float32)
                    centrality = cluster_vectors @ centroid
                    medoid_positions = np.argsort(centrality)[-min(5, len(indices)):][::-1]
                    members = [ordered_ids[int(index)] for index in indices]
                    cluster_files[cluster_number] = members
                    member_count = max(1, len(members))
                    medoid_ids = [
                        ordered_ids[int(indices[int(position)])]
                        for position in medoid_positions
                    ]
                    medoid_id_set = set(medoid_ids)
                    graph_medoid_context = {}

                    years = Counter()
                    seasons = Counter()
                    cities = Counter()
                    geo_points = Counter()
                    keywords = Counter()
                    for media_id in members:
                        row = row_by_id[media_id]
                        taken_at = getattr(row, "taken_at", None)
                        if taken_at:
                            years[str(taken_at.year)] += 1
                            month = int(taken_at.month)
                            seasons[("зима", "весна", "лето", "осень")[(month % 12) // 3]] += 1
                        city = compact_grouping_excerpt(getattr(row, "location_city", ""), 60)
                        if city:
                            cities[city] += 1
                        lat, lon = getattr(row, "gps_lat", None), getattr(row, "gps_lon", None)
                        if lat is not None and lon is not None:
                            try:
                                geo_points[f"{float(lat):.2f},{float(lon):.2f}"] += 1
                            except (TypeError, ValueError):
                                pass

                    # Aggregate SQL OCR/Whisper and Kùzu graph evidence in the
                    # same bounded chunks. No full-archive graph or text payload
                    # is materialized in memory.
                    for offset in range(0, len(members), 500):
                        member_batch = members[offset:offset + 500]
                        text_rows = evidence_db.execute(
                            select(
                                MediaFile.id,
                                func.substr(MediaFile.ocr_text, 1, 2400).label("ocr_excerpt"),
                                func.substr(MediaFile.transcript, 1, 2400).label("transcript_excerpt"),
                            ).where(MediaFile.id.in_(member_batch))
                        ).all()
                        for text_row in text_rows:
                            text_source = " ".join((
                                compact_grouping_excerpt(text_row.ocr_excerpt, 2400),
                                compact_grouping_excerpt(text_row.transcript_excerpt, 2400),
                            ))
                            for term in extract_grouping_terms(text_source):
                                if term in keywords or len(keywords) < 5000:
                                    keywords[term] += 1

                        graph_context = self.graph.album_context_for_media(
                            member_batch,
                            batch_size=500,
                        )
                        for media_id, context in graph_context.items():
                            media_numeric_id = int(media_id)
                            if media_numeric_id in medoid_id_set:
                                graph_medoid_context[media_numeric_id] = context
                            for field in ("people", "events", "topics"):
                                for value in context.get(field, []):
                                    for term in extract_grouping_terms(value):
                                        if term in keywords or len(keywords) < 5000:
                                            keywords[term] += 1
                            for location in context.get("locations", []):
                                city = compact_grouping_excerpt(location.get("city"), 60)
                                if city:
                                    cities[city] += 1
                                location_text = " ".join(
                                    str(location.get(key) or "")
                                    for key in ("country", "region", "label")
                                )
                                for term in extract_grouping_terms(location_text):
                                    if term in keywords or len(keywords) < 5000:
                                        keywords[term] += 1
                                lat, lon = location.get("lat"), location.get("lon")
                                if lat is not None and lon is not None:
                                    try:
                                        geo_points[f"{float(lat):.2f},{float(lon):.2f}"] += 1
                                    except (TypeError, ValueError):
                                        pass
                            for place in context.get("places", []):
                                lat, lon = place.get("lat"), place.get("lon")
                                if lat is not None and lon is not None:
                                    try:
                                        geo_points[f"{float(lat):.2f},{float(lon):.2f}"] += 1
                                    except (TypeError, ValueError):
                                        pass

                    medoid_rows = evidence_db.execute(
                        select(
                            MediaFile.id,
                            MediaFile.name,
                            func.substr(MediaFile.description, 1, 1000).label("description"),
                            func.substr(MediaFile.semantic_note, 1, 500).label("semantic_note"),
                            func.substr(MediaFile.tags, 1, 2000).label("tags"),
                            func.substr(MediaFile.ocr_text, 1, 1200).label("ocr_text"),
                            func.substr(MediaFile.transcript, 1, 1200).label("transcript"),
                        ).where(MediaFile.id.in_(medoid_ids))
                    ).all()
                    medoid_by_id = {int(row.id): row for row in medoid_rows}

                    temporal = []
                    if years:
                        year, year_count = years.most_common(1)[0]
                        temporal.append(year if year_count / member_count >= 0.45 else f"период {year}")
                    if seasons:
                        season, season_count = seasons.most_common(1)[0]
                        if season_count / member_count >= 0.40:
                            temporal.append(season)

                    medoids = []
                    for media_id in medoid_ids:
                        row = medoid_by_id.get(int(media_id))
                        if row is None:
                            continue
                        try:
                            tags_value = json.loads(row.tags or "[]") if isinstance(row.tags, str) else row.tags
                        except (TypeError, ValueError):
                            tags_value = []
                        graph_context = graph_medoid_context.get(int(media_id), {})
                        medoids.append({
                            "file": ensure_str(row.name, max_length=90),
                            "description": compact_grouping_excerpt(row.description, 150),
                            "note": compact_grouping_excerpt(row.semantic_note, 100),
                            "tags": ensure_list_of_str(tags_value, max_items=5, max_length=40),
                            "ocr": compact_grouping_excerpt(row.ocr_text, 100),
                            "whisper": compact_grouping_excerpt(row.transcript, 100),
                            "people": ensure_list_of_str(graph_context.get("people"), max_items=5, max_length=80),
                            "events": ensure_list_of_str(graph_context.get("events"), max_items=3, max_length=80),
                            "graph_topics": ensure_list_of_str(graph_context.get("topics"), max_items=8, max_length=60),
                        })

                    people_share = sum(1 for media_id in members if media_id in recognized_file_ids) / member_count
                    dossiers.append({
                        "cluster_id": cluster_number,
                        "files": len(members),
                        "time": ", ".join(temporal) if temporal else "дата не определена",
                        "people_share": round(people_share, 3),
                        "cities": [name for name, _count in cities.most_common(4)],
                        "geo": [point for point, _count in geo_points.most_common(3)],
                        "keywords": [word for word, _count in keywords.most_common(12)],
                        "medoids": medoids,
                    })

            update_state(progress=34, cluster_count=len(dossiers), error="")

            # Name clusters in compact batches so every dossier reaches Ollama even
            # for a 45-album archive. A final merge pass consolidates repeated themes.
            cluster_suggestions = []
            dossier_batch_size = 8
            batch_count = max(1, (len(dossiers) + dossier_batch_size - 1) // dossier_batch_size)
            for batch_index, offset in enumerate(range(0, len(dossiers), dossier_batch_size), start=1):
                dossier_batch = dossiers[offset:offset + dossier_batch_size]
                prompt_payload = {
                    "catalog": catalog_label,
                    "macro_clusters": dossier_batch,
                    "protected_user_albums": protected_album_context,
                }
                prompt = (
                    "Ты организуешь личный медиаархив GraphSieve. Для каждого macro-кластера "
                    "определи одну доказанную тему по медоидам, периоду, OCR/Whisper, людям и географии. "
                    "Напиши живое короткое русское название ровно из 1–3 слов, например "
                    "«МЖД 2023», «Пейзажи», «Скриншоты», «Друзья», «Поездка», «Природа», «Документы». "
                    "Не выдумывай людей, город, даты или событие. Не используй «Разное». "
                    "Не повторяй темы защищённых пользовательских альбомов. Слабый кластер можно пропустить. "
                    "Верни только JSON вида "
                    '{"clusters":[{"cluster_id":1,"keep":true,"name":"Название 1-3 слова",'
                    '"description":"Краткое описание","keywords":["слово1","слово2"]}]}. '
                    "Сохрани cluster_id без изменений.\n"
                    + json.dumps(prompt_payload, ensure_ascii=False, separators=(",", ":"))
                )
                update_state(
                    progress=42 + int(22 * (batch_index - 1) / batch_count),
                    error=f"Ollama: анализ досье макро-кластеров {batch_index}/{batch_count}.",
                )
                raw = await self.ai.generate(
                    prompt,
                    thinking_role="grouping",
                    thinking_override=False,
                    keep_alive=-1,
                    options={"temperature": 0.12, "num_ctx": 8192, "num_predict": 900, "repeat_penalty": 1.12},
                    response_format="json",
                    stream_context={
                        "media_id": f"archive-albums:{scope_key}:batch:{batch_index}",
                        "file_name": f"ИИ-альбомы · {catalog_label} · пакет {batch_index}/{batch_count}",
                        "is_final": True,
                    },
                )
                try:
                    batch_response = self.ai.parse_json(raw, strict=True)
                except Exception as exc:
                    raise RuntimeError(
                        f"Ollama вернула некорректный JSON при анализе пакета кластеров {batch_index}: {exc}"
                    ) from exc
                batch_suggestions = batch_response.get("clusters", []) if isinstance(batch_response, dict) else []
                if not isinstance(batch_suggestions, list):
                    raise RuntimeError(f"Ollama вернула clusters не в виде массива в пакете {batch_index}.")
                valid_batch_ids = {int(item["cluster_id"]) for item in dossier_batch}
                for item in batch_suggestions:
                    if not isinstance(item, dict):
                        continue
                    try:
                        cluster_id = int(item.get("cluster_id"))
                    except (TypeError, ValueError):
                        continue
                    if cluster_id not in valid_batch_ids or item.get("keep") is False:
                        continue
                    name = ensure_str(item.get("name"), max_length=120).strip()
                    if not name:
                        continue
                    cluster_suggestions.append({
                        "cluster_id": cluster_id,
                        "name": " ".join(name.split()[:3]),
                        "description": ensure_str(item.get("description"), max_length=300).strip(),
                        "keywords": ensure_list_of_str(item.get("keywords"), max_items=8, max_length=80),
                    })

            if not cluster_suggestions:
                raise RuntimeError("Ollama не предложила ни одной подтверждённой темы для макро-кластеров.")

            merge_payload = {
                "clusters": cluster_suggestions,
                "protected_user_albums": protected_album_context,
            }
            merge_prompt = (
                "Ты выполняешь финальное семантическое слияние альбомов GraphSieve. "
                "Объедини кластеры, которые явно имеют одну и ту же тему или категорию: "
                "например, все скриншоты в один альбом, все пейзажи в один альбом. "
                "Не объединяй разные поездки, события или людей без доказательств. "
                "Если совпадает общая тема, но отличаются год, город или люди и это разные события, "
                "оставь их отдельными и уточни названия годом/городом/именем. "
                "Не дублируй и не переименовывай альбомы из protected_user_albums: "
                "они закреплены или изменены пользователем. Такие темы пропускай. "
                "Название каждого результата — на русском, строго 1–3 слова. "
                "Верни только JSON вида "
                '{"albums":[{"name":"Название 1-3 слова","description":"Краткое описание",'
                '"cluster_ids":[1,2],"keywords":["слово1","слово2"]}]}. '
                "Каждый cluster_id допускается только в одном альбоме; слабые темы пропускай.\n"
                + json.dumps(merge_payload, ensure_ascii=False, separators=(",", ":"))
            )
            update_state(progress=68, error="Ollama объединяет похожие темы в общие альбомы.")
            raw = await self.ai.generate(
                merge_prompt,
                thinking_role="grouping",
                thinking_override=False,
                keep_alive=-1,
                options={"temperature": 0.10, "num_ctx": 8192, "num_predict": 1500, "repeat_penalty": 1.12},
                response_format="json",
                stream_context={
                    "media_id": f"archive-albums:{scope_key}:merge",
                    "file_name": f"ИИ-альбомы · {catalog_label} · семантическое слияние",
                    "is_final": True,
                },
            )
            try:
                response = self.ai.parse_json(raw, strict=True)
            except Exception as exc:
                raise RuntimeError(f"Ollama вернула некорректный JSON при слиянии альбомов: {exc}") from exc
            suggestions = response.get("albums", []) if isinstance(response, dict) else []
            if not isinstance(suggestions, list):
                raise RuntimeError("Ollama вернула albums не в виде массива.")

            # Validate model output and merge duplicate names again locally. This
            # protects against malformed IDs or duplicate categories in the response.
            normalized_plans = []
            assigned_cluster_ids = set()
            protected_texts = [
                normalize_group_text(" ".join((item["name"], item["description"], item["keywords"])))
                for item in protected_album_context
            ]
            for suggestion in suggestions[:60]:
                if not isinstance(suggestion, dict):
                    continue
                name = ensure_str(suggestion.get("name"), max_length=120).strip()
                words = name.split()
                if not words:
                    continue
                name = " ".join(words[:3])
                description = ensure_str(suggestion.get("description"), max_length=600).strip()
                keywords = ensure_list_of_str(suggestion.get("keywords"), max_items=10, max_length=80)
                try:
                    candidate_ids = sorted({
                        int(value) for value in suggestion.get("cluster_ids", [])
                        if str(value).isdigit() and int(value) in cluster_files
                    })
                except (TypeError, ValueError):
                    candidate_ids = []
                candidate_ids = [value for value in candidate_ids if value not in assigned_cluster_ids]
                if not candidate_ids:
                    continue

                name_norm = normalize_group_text(name)
                candidate_text = normalize_group_text(" ".join((name, description, " ".join(keywords))))
                protected_match = False
                for protected_text in protected_texts:
                    if not protected_text:
                        continue
                    ratio = SequenceMatcher(None, name_norm, protected_text[:len(name_norm) + 60]).ratio()
                    left = set(name_norm.split())
                    right = set(protected_text.split())
                    overlap = len(left & right) / max(1, len(left | right))
                    if ratio >= 0.82 or overlap >= 0.65 or (
                        name_norm and name_norm in protected_text
                    ):
                        protected_match = True
                        break
                if protected_match:
                    assigned_cluster_ids.update(candidate_ids)
                    continue

                # Fold accidental duplicate names into one album even if Ollama
                # returned separate objects for the same semantic theme.
                name_numbers = {
                    token for token in name_norm.split()
                    if token.isdigit()
                }
                duplicate = next((
                    item for item in normalized_plans
                    if (
                        {
                            token for token in normalize_group_text(item["name"]).split()
                            if token.isdigit()
                        } == name_numbers
                        and SequenceMatcher(
                            None,
                            normalize_group_text(item["name"]),
                            name_norm,
                        ).ratio() >= 0.86
                    )
                ), None)
                if duplicate:
                    duplicate["cluster_ids"] = sorted(set(duplicate["cluster_ids"] + candidate_ids))
                    duplicate["keywords"] = list(dict.fromkeys(duplicate["keywords"] + keywords))[:12]
                    if len(description) > len(duplicate["description"]):
                        duplicate["description"] = description
                else:
                    normalized_plans.append({
                        "name": name,
                        "description": description or name,
                        "keywords": keywords,
                        "cluster_ids": candidate_ids,
                    })
                assigned_cluster_ids.update(candidate_ids)

            if not normalized_plans:
                # A weak LLM result must never erase the last usable albums.
                update_state(
                    status="empty", progress=100, total_vectors=len(ordered_ids),
                    processed_vectors=len(ordered_ids), group_count=len(existing_groups),
                    cluster_count=len(dossiers),
                    error="Ollama не нашла достаточно сильных тем; ранее созданные альбомы сохранены.",
                    last_success_at=datetime.utcnow(),
                )
                return {"status": "empty", "groups": len(existing_groups), "files": len(ordered_ids),
                        "clusters": len(dossiers), "signature": signature}

            plans = []
            for plan in normalized_plans:
                media_ids = sorted({
                    media_id
                    for cluster_id in plan["cluster_ids"]
                    for media_id in cluster_files.get(cluster_id, [])
                    if media_id not in protected_file_ids
                })
                # Respect the archive-relative core size even after excluding
                # files whose album membership was manually changed or pinned.
                if len(media_ids) < int(clustering["min_cluster_size"]):
                    continue
                cluster_identity = hashlib.sha1(
                    ",".join(str(value) for value in media_ids).encode("ascii")
                ).hexdigest()[:14]
                plans.append({
                    **plan,
                    "media_ids": media_ids,
                    "identity": f"{scope_marker}{signature}:{cluster_identity}",
                })

            if not plans:
                # The current revision produced no safely publishable groups
                # (for example, because pinned albums own most cluster members).
                # Keep the last successful automatic albums available.
                update_state(
                    status="empty", progress=100,
                    total_vectors=len(ordered_ids), processed_vectors=len(ordered_ids),
                    group_count=len(existing_groups), cluster_count=len(dossiers),
                    error="После защиты пользовательских альбомов не осталось достаточно крупных групп; прежние альбомы сохранены.",
                    last_success_at=datetime.utcnow(),
                )
                return {
                    "status": "empty", "groups": len(existing_groups),
                    "files": len(ordered_ids), "clusters": len(dossiers),
                    "signature": signature,
                }

            # User-edited/pinned groups stay untouched. Existing generated group IDs
            # for this exact revision are reused, making a restart idempotent.
            protected_ids = {int(group.id) for group in protected_groups}
            existing_by_identity = {
                str(group.auto_created_from): group
                for group in mutable_existing
            }
            created = []
            mutable_group_ids = {int(group.id) for group in mutable_existing}
            obsolete_ids = set(mutable_group_ids)
            with SessionLocal() as db:
                for plan in plans:
                    group = existing_by_identity.get(plan["identity"])
                    if group is None:
                        group = Group(
                            name=plan["name"],
                            description=plan["description"],
                            kind="semantic",
                            rules=" ".join(plan["keywords"]),
                            auto_enabled=False,
                            threshold=0.72,
                            is_auto_generated=True,
                            is_user_modified=False,
                            is_pinned=False,
                            auto_created_from=plan["identity"],
                        )
                        db.add(group)
                        db.flush()
                    else:
                        group.name = plan["name"]
                        group.description = plan["description"]
                        group.rules = " ".join(plan["keywords"])
                        group.kind = "semantic"
                        group.auto_enabled = False
                        group.threshold = 0.72
                    plan["group_id"] = int(group.id)
                    created.append(plan)
                    mutable_group_ids.add(int(group.id))
                    obsolete_ids.discard(int(group.id))
                state = db.get(ArchiveGroupingState, scope_key)
                if state:
                    state.status = "writing"
                    state.progress = 55
                    state.group_count = len(created) + len(protected_groups)
                    state.cluster_count = len(dossiers)
                    state.total_vectors = len(ordered_ids)
                    state.processed_vectors = 0
                    state.error = "Сохранение альбомов и связей в SQLite."
                db.commit()

            # Persist the new revision first. Existing successful albums remain
            # visible until SQLite, Qdrant and Kùzu have all accepted the new set.
            # Reused deterministic IDs are idempotent; manual memberships are never
            # removed by this worker.
            membership_pairs = [
                (int(plan["group_id"]), int(media_id))
                for plan in created for media_id in plan["media_ids"]
            ]
            written_pairs = 0
            for offset in range(0, len(membership_pairs), batch_size):
                chunk = membership_pairs[offset:offset + batch_size]
                with SessionLocal() as db:
                    group_ids = sorted({pair[0] for pair in chunk})
                    file_chunk_ids = sorted({pair[1] for pair in chunk})
                    existing_pairs = {
                        (int(group_id), int(file_id))
                        for group_id, file_id in db.execute(
                            select(GroupFile.group_id, GroupFile.file_id).where(
                                GroupFile.group_id.in_(group_ids),
                                GroupFile.file_id.in_(file_chunk_ids),
                            )
                        ).all()
                    }
                    for group_id, file_id in chunk:
                        if (group_id, file_id) not in existing_pairs:
                            db.add(GroupFile(group_id=group_id, file_id=file_id, source="ai_album"))
                            existing_pairs.add((group_id, file_id))
                    db.commit()
                written_pairs += len(chunk)
                update_state(
                    progress=55 + int(22 * written_pairs / max(1, len(membership_pairs))),
                    processed_vectors=min(
                        len(ordered_ids),
                        int(len(ordered_ids) * written_pairs / max(1, len(membership_pairs))),
                    ),
                    error=(
                        f"Сохранение связей SQLite: "
                        f"{min(written_pairs, len(membership_pairs)):,} / {len(membership_pairs):,}."
                    ),
                )

            # Dedicated Qdrant keys are updated without touching the existing
            # groups payload. Set memberships first, then clear stale album fields
            # only for non-protected files that are not in any new album.
            assigned_media_ids = sorted({
                int(media_id)
                for plan in created
                for media_id in plan["media_ids"]
            })
            for plan in created:
                self.vectors.set_album_payload_batch(
                    plan["group_id"],
                    plan["name"],
                    plan["media_ids"],
                    batch_size=batch_size,
                )
            assigned_media_set = set(assigned_media_ids)
            unassigned_media_ids = [
                media_id for media_id in file_ids
                if media_id not in protected_file_ids and media_id not in assigned_media_set
            ]
            self.vectors.clear_album_payload_batch(
                unassigned_media_ids,
                batch_size=batch_size,
            )

            # Add new Kùzu links idempotently. Old album nodes/edges remain until
            # every new link has been written successfully.
            for plan_index, plan in enumerate(created, start=1):
                self.graph.sync_album_links_batch(
                    plan["group_id"],
                    plan["name"],
                    plan["media_ids"],
                    batch_size=batch_size,
                )
                update_state(
                    progress=min(96, 78 + int(18 * plan_index / max(1, len(created)))),
                    error=f"Kùzu: сохранён альбом «{plan['name']}» ({plan_index}/{len(created)}).",
                )

            # The replacement is now fully materialized in SQLite/Qdrant/Kùzu.
            # Remove obsolete auto-owned graph nodes first; keep SQL identities
            # until Kùzu succeeds so a restart can rediscover and clean them.
            if obsolete_ids:
                self.graph.delete_group_links_batch(
                    sorted(obsolete_ids),
                    batch_size=batch_size,
                )
                while True:
                    with SessionLocal() as db:
                        stale_ids = db.scalars(
                            select(GroupFile.id).where(
                                GroupFile.group_id.in_(sorted(obsolete_ids)),
                                GroupFile.source == "ai_album",
                            ).limit(batch_size)
                        ).all()
                        if not stale_ids:
                            break
                        db.query(GroupFile).filter(GroupFile.id.in_(stale_ids)).delete(
                            synchronize_session=False
                        )
                        db.commit()
                with SessionLocal() as db:
                    db.query(Group).filter(Group.id.in_(sorted(obsolete_ids))).delete(
                        synchronize_session=False
                    )
                    db.commit()

            update_state(
                status="completed", progress=100,
                total_vectors=len(ordered_ids), processed_vectors=len(ordered_ids),
                group_count=len(created) + len(protected_groups),
                cluster_count=len(dossiers), error="",
                last_success_at=datetime.utcnow(),
            )
            self.ai.trace(
                "-> Финальные ИИ-альбомы построены после Qdrant, Kùzu и этапа распознавания лиц",
                media_id=f"archive-albums:{scope_key}",
                file_name=f"ИИ-альбомы · {catalog_label}",
                catalog_id=catalog_id,
                embedded_files=len(ordered_ids),
                min_cluster_size=int(clustering["min_cluster_size"]),
                vector_clusters=len(dossiers),
                groups=len(created),
                user_protected_groups=len(protected_groups),
                signature=signature,
            )
            return {
                "status": "completed", "groups": len(created) + len(protected_groups),
                "files": len(ordered_ids), "clusters": len(dossiers),
                "signature": signature,
            }
        except asyncio.CancelledError:
            update_state(
                status="failed", progress=0,
                error="Генерация ИИ-альбомов остановлена; запуск безопасно продолжится при повторе.",
            )
            raise
        except Exception as exc:
            update_state(status="failed", progress=0, error=ensure_str(exc, max_length=4000))
            logger.exception("Stage-9 AI album generation failed: catalog_id=%s", catalog_id)
            return {"status": "failed", "groups": 0, "error": str(exc)[:1000]}

    def _apply_rule_groups(self,db,media,text,tags):
        from app.db.models import Group, GroupFile
        if not settings.auto_fill_groups: return
        normalized=(text+' '+' '.join(tags)).casefold()
        for group in db.scalars(select(Group).where(
            Group.auto_enabled.is_(True),
            Group.is_auto_generated.is_(False),
        )).all():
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
            groups=db.scalars(select(Group).where(
                Group.auto_enabled.is_(True),
                Group.kind=='semantic',
                Group.is_auto_generated.is_(False),
            )).all()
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

    async def _apply_semantic_groups_catalog(self, catalog_id=None) -> dict:
        """Assign stored catalog embeddings to generated and explicitly enabled semantic groups."""
        # AI groups are generated and filled as one stage-7 operation. The
        # auto_fill_groups toggle controls legacy/manual rules, not generated
        # groups that were just created from these same embeddings.
        if not getattr(self.vectors, "client", None):
            return {"matched": 0, "files": 0, "groups": 0}

        import math
        from app.db.models import Group, GroupFile
        from app.services.archive_grouping import archive_grouping_scope_key

        scope_key = archive_grouping_scope_key(catalog_id)
        scope_marker = f"ai-archive:{scope_key}:"
        with SessionLocal() as db:
            latest_grouping_jobs = (
                select(
                    Job.file_id.label("file_id"),
                    func.max(Job.id).label("job_id"),
                )
                .group_by(Job.file_id)
                .subquery()
            )
            completed_stage6_file_ids = (
                select(ProcessingStageRecord.file_id)
                .join(Job, ProcessingStageRecord.job_id == Job.id)
                .join(
                    latest_grouping_jobs,
                    and_(
                        latest_grouping_jobs.c.job_id == Job.id,
                        latest_grouping_jobs.c.file_id == Job.file_id,
                    ),
                )
                .where(
                    ProcessingStageRecord.stage_index == 6,
                    ProcessingStageRecord.status.in_(("completed", "skipped")),
                    Job.status.in_(("queued", "processing", "completed")),
                )
            )
            media_query = select(MediaFile.id).where(
                MediaFile.is_missing.is_(False),
                MediaFile.is_hidden.is_(False),
                MediaFile.is_adult.is_(False),
                or_(
                    MediaFile.status == "completed",
                    MediaFile.id.in_(completed_stage6_file_ids),
                ),
                or_(MediaFile.description != "", MediaFile.semantic_note != "", MediaFile.tags != "[]"),
            )
            scope_filter = catalog_path_filter(db, catalog_id)
            if scope_filter is not None:
                media_query = media_query.where(scope_filter)
            file_ids = [int(value) for value in db.scalars(media_query.order_by(MediaFile.id)).all()]

            group_query = select(Group).where(
                Group.kind == "semantic",
                Group.auto_enabled.is_(True),
                Group.is_adult.is_(False),
                or_(
                    Group.is_auto_generated.is_(False),
                    Group.auto_created_from.like(f"{scope_marker}%"),
                ),
            )
            group_rows = db.scalars(group_query).all()
            groups = [{
                "id": int(group.id),
                "name": ensure_str(group.name, max_length=120),
                "description": ensure_str(group.description, max_length=1200),
                "rules": ensure_str(group.rules, max_length=2000),
                "threshold": ensure_float(group.threshold, 0.38, minimum=0.25, maximum=0.85),
            } for group in group_rows if ensure_str(group.name)]

        if not file_ids or not groups:
            return {"matched": 0, "files": len(file_ids), "groups": len(groups)}

        group_vectors = {}
        for group in groups:
            prompt = (
                f"{group['name']}. {group['description']}. "
                f"Ключевые слова и правила: {group['rules']}."
            )
            key = (
                settings.embedding_model,
                group["id"],
                group["name"],
                group["description"],
                group["rules"],
            )
            if key not in self._group_vectors:
                try:
                    self._group_vectors[key] = await self.ai.embed(prompt)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Could not embed semantic group %s", group["id"])
                    continue
            vector = self._group_vectors.get(key)
            if not isinstance(vector, (list, tuple)) or not vector:
                continue
            values = [float(value) for value in vector]
            norm = math.sqrt(sum(value * value for value in values))
            if norm > 1e-12:
                group_vectors[group["id"]] = ([value / norm for value in values], group)

        if not group_vectors:
            return {"matched": 0, "files": 0, "groups": 0}

        matched_total = 0
        files_with_vectors = 0
        group_ids = list(group_vectors)
        for offset in range(0, len(file_ids), 256):
            batch_ids = file_ids[offset:offset + 256]
            points = self.vectors.retrieve_vectors(batch_ids, batch_size=256)
            if not points:
                continue

            point_vectors = {}
            payloads = {}
            for point in points:
                try:
                    file_id = int(point.id)
                except (TypeError, ValueError):
                    continue
                vector = getattr(point, "vector", None)
                if isinstance(vector, dict):
                    vector = next(iter(vector.values()), None)
                if not isinstance(vector, (list, tuple)) or not vector:
                    continue
                values = [float(value) for value in vector]
                norm = math.sqrt(sum(value * value for value in values))
                if norm <= 1e-12:
                    continue
                point_vectors[file_id] = [value / norm for value in values]
                payloads[file_id] = dict(getattr(point, "payload", None) or {})

            if not point_vectors:
                continue
            files_with_vectors += len(point_vectors)
            existing_pairs = set()
            batch_file_ids = list(point_vectors)
            with SessionLocal() as db:
                existing_pairs.update(
                    (int(file_id), int(group_id))
                    for file_id, group_id in db.execute(
                        select(GroupFile.file_id, GroupFile.group_id).where(
                            GroupFile.file_id.in_(batch_file_ids),
                            GroupFile.group_id.in_(group_ids),
                        )
                    ).all()
                )

                matched_pairs = []
                for file_id, vector in point_vectors.items():
                    for group_id, (group_vector, group) in group_vectors.items():
                        if len(vector) != len(group_vector):
                            continue
                        score = sum(left * right for left, right in zip(vector, group_vector))
                        pair = (file_id, group_id)
                        if score < group["threshold"] or pair in existing_pairs:
                            continue
                        db.add(GroupFile(group_id=group_id, file_id=file_id, source="semantic"))
                        existing_pairs.add(pair)
                        matched_pairs.append((file_id, group_id, group["name"]))
                db.commit()

            additions_by_file = {}
            for file_id, group_id, group_name in matched_pairs:
                additions_by_file.setdefault(file_id, []).append({
                    "id": str(group_id),
                    "name": group_name,
                    "kind": "semantic",
                })
                try:
                    self.graph.add_group_link(str(file_id), str(group_id), group_name)
                except Exception:
                    logger.debug(
                        "Pre-graph semantic group graph link failed: group=%s media=%s",
                        group_id,
                        file_id,
                        exc_info=True,
                    )

            for file_id, additions in additions_by_file.items():
                old_groups = payloads.get(file_id, {}).get("groups")
                if not isinstance(old_groups, list):
                    old_groups = []
                by_id = {
                    str(item.get("id")): dict(item)
                    for item in old_groups
                    if isinstance(item, dict) and item.get("id") is not None
                }
                for item in additions:
                    by_id[item["id"]] = item
                merged = list(by_id.values())
                try:
                    self.vectors.update_payload(file_id, {
                        "groups": merged,
                        "group_names": [item.get("name", "") for item in merged],
                        "ai_groups": [
                            item.get("name", "")
                            for item in merged
                            if item.get("kind") == "semantic"
                        ],
                    })
                except Exception:
                    logger.debug(
                        "Semantic group Qdrant payload update failed: media=%s",
                        file_id,
                        exc_info=True,
                    )

            matched_total += len(matched_pairs)

        return {
            "matched": matched_total,
            "files": files_with_vectors,
            "groups": len(group_vectors),
        }

    async def _analyze_video(self,path,context,file_id,duration=0.0,transcript='',job_id=None,existing_ocr='',skip_ocr=False,run_vision=True,end_stage=7,media_type='video',size_bytes=0):
        """Stage 3 extracts timed speech, frames and OCR; stage 4 runs Ollama Vision."""
        frame_dir=resolve_data_path(settings.data_dir)/'frames'/str(file_id)
        frame_dir.mkdir(parents=True,exist_ok=True)
        for old in frame_dir.glob("*.jpg"):
            try:
                old.unlink()
            except OSError:
                logger.debug("Could not remove stale video frame %s", old, exc_info=True)
        frames=[]
        try:
            await self._pause_checkpoint()
            try:
                frames=await asyncio.to_thread(
                    scene_frames, path, str(frame_dir),
                    interval_seconds=max(1,int(settings.video_frame_interval)),
                    max_frames=max(1,min(100,int(settings.video_max_frames))),
                    min_scene_seconds=float(settings.scene_min_seconds),
                    threshold=float(settings.scene_detection_threshold),
                    use_scenes=bool(settings.enable_scene_detection),
                    duration_seconds=float(duration or 0),
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Video frame extraction failed for media_id=%s path=%s", file_id, path)
                frames = []
            await self._pause_checkpoint()
            if not frames:
                with SessionLocal() as fallback_db:
                    fallback_media = fallback_db.get(MediaFile, file_id)
                    fallback_thumbnail = ensure_str(fallback_media.thumbnail if fallback_media else "")
                fallback = normalize_llm_payload({
                    "description": fallback_media_description(Path(path).name, Path(path).parent.name),
                    "tags": fallback_media_tags(Path(path).name, Path(path).parent.name),
                    "visible_text": existing_ocr,
                    "_quality": "partial",
                    "_parse_level": "no_video_frames",
                }, file_name=Path(path).name, folder_name=Path(path).parent.name, default_media_type="видеозапись")
                fallback.update({
                    "transcript": ensure_str(transcript),
                    "thumbnail": fallback_thumbnail,
                    "ocr_text": ensure_str(existing_ocr),
                    "scene_frames": [],
                })
                logger.warning(
                    "Video %s has no decodable frames; returning a partial metadata record instead of failing the file.",
                    Path(path).name,
                )
                return fallback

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
                        logger.debug(
                            "Could not hash video frame %s for duplicate detection; retaining it",
                            frame_path,
                            exc_info=True,
                        )
                        unique.append((frame_path,stamp))
            except Exception:
                logger.debug(
                    "Perceptual image hashing is unavailable; retaining all extracted frames",
                    exc_info=True,
                )
                unique=frames

            if not unique:
                raise RuntimeError("После удаления повторяющихся кадров не осталось кадров для анализа.")

            # Face detection belongs to the early local evidence pass (stage 3).
            # Each selected video frame keeps its timestamp, while aligned crops
            # are persisted so stage 8 never needs to decode the original video.
            video_quality = "complete"
            if settings.enable_face_detection and not skip_ocr:
                video_faces = []
                for frame_path, stamp in unique:
                    try:
                        detected, face_status, face_message = await asyncio.to_thread(
                            detect_faces_detailed, frame_path, media_id=file_id, frame_time=float(stamp)
                        )
                    except Exception as face_error:
                        logger.warning("Face detection failed for video frame %s: %s", frame_path, face_error, exc_info=True)
                        video_quality = "partial"
                        continue
                    if face_status != "completed":
                        video_quality = "partial"
                        logger.warning(
                            "Face detection skipped for video frame %s (%ss): %s",
                            frame_path, stamp, face_message,
                        )
                        continue
                    video_faces.extend(detected)
                with SessionLocal() as face_db:
                    persist_face_detections(face_db, file_id, video_faces)
                    face_db.commit()

            # Generate the same 512px WebP gallery poster used by still images.
            try:
                thumb = create_media_thumbnail(unique[0][0], file_id, max_side=640, quality=82)
            except Exception:
                logger.exception("Could not create video thumbnail; reusing existing thumbnail: media_id=%s", file_id)
                video_quality = "partial"
                with SessionLocal() as thumb_db:
                    thumb_media = thumb_db.get(MediaFile, file_id)
                    thumb = ensure_str(thumb_media.thumbnail if thumb_media else "")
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
                    logger.warning("OCR is enabled but unavailable; continuing video indexing without OCR: media_id=%s", file_id)
                    video_quality = "partial"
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
                        try:
                            frame_text,ocr_status,ocr_message=await asyncio.to_thread(extract_ocr_detailed,frame_path)
                        except asyncio.CancelledError:
                            raise
                        except Exception as ocr_error:
                            logger.warning("OCR exception on video frame %s: %s", frame_path, ocr_error, exc_info=True)
                            ocr_failures.append(str(ocr_error))
                            video_quality = "partial"
                            continue
                        await self._pause_checkpoint()
                        if ocr_status in {"error","unavailable"}:
                            ocr_failures.append(ensure_str(ocr_message, max_length=500))
                            video_quality = "partial"
                        elif ensure_str(frame_text):
                            ocr_parts.append(f"[{int(stamp)}s] {ensure_str(frame_text, max_length=8000)}")
                    final_ocr_label = (
                        "OCR частично недоступен — пропуск" if ocr_failures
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
                    video_quality = "partial"
                    logger.warning(
                        "OCR failed for %s of %s video frames; retaining successful OCR and continuing: %s",
                        len(ocr_failures), len(unique), "; ".join(ocr_failures[:3]),
                    )

            if not run_vision:
                # Stage 3 persists speech, extracted-frame OCR and the poster.
                # Vision must remain a separate stage 4 operation.
                return {
                    "description": "",
                    "objects": [],
                    "tags": [],
                    "scene": "",
                    "semantic_note": "",
                    "_quality": video_quality,
                    "visible_text": ocr_context,
                    "adult_content": False,
                    "adult_confidence": 0.0,
                    "adult_reason": "",
                    "transcript": transcript,
                    "thumbnail": thumb,
                    "ocr_text": ocr_context,
                    "scene_frames": [int(stamp) for _, stamp in unique],
                }

            # Only now load the Ollama Vision model. Whisper was explicitly
            # released before entering this method.
            if job_id is not None:
                with SessionLocal() as stage_db:
                    stage_media=stage_db.get(MediaFile,file_id)
                    if stage_media:
                        self._stage(stage_db,job_id,stage_media,'visual_analysis',48)
            descriptions=[]
            if not transcript and self._whisper_is_enabled():
                video_quality = "partial"
            speech_context=transcript[:2800] if transcript else "Whisper отключён или речь не обнаружена."
            # Limit expensive LLM Vision calls to representative frames. Other extracted
            # frames remain available to OCR and the visual embedding/indexing pipeline.
            vision_frames = unique if len(unique) <= 3 else [unique[0], unique[len(unique) // 2], unique[-1]]
            for frame_path,stamp in vision_frames:
                await self._pause_checkpoint()
                nearby_context=""
                if ocr_context:
                    nearby_context="\\nТекст OCR из кадров с таймкодами:\\n"+ocr_context[:2200]
                frame_context=(
                    (context[:500]
                    + f"\\nТаймкод кадра: {int(stamp)} секунд."
                    + "\\nПредварительная транскрипция речи с таймкодами:\\n"
                    + speech_context
                    + nearby_context)[:6500]
                )
                self.ai.trace(
                    "-> Передаю кадр видео в Vision",
                    media_id=file_id, file_name=Path(path).name, timestamp=int(stamp),
                )
                try:
                    vision_frame_started = time.perf_counter()
                    try:
                        description = await self.ai.describe_image(
                            frame_path, context=frame_context, media_id=file_id,
                            file_name=Path(path).name, is_final=False,
                        )
                    finally:
                        await self._record_analytics("ollama_vision", media_type, size_bytes, duration, vision_frame_started)
                    description = normalize_llm_payload(
                        description,
                        file_name=Path(path).name,
                        folder_name=Path(path).parent.name,
                        default_media_type="видеозапись",
                    )
                    visual_text = ensure_str(description.get("description"), max_length=5000)
                    if visual_text:
                        descriptions.append(f"[{int(stamp)}s] {visual_text}")
                except asyncio.CancelledError:
                    raise
                except Exception as frame_error:
                    video_quality = "partial"
                    logger.warning(
                        "Vision failed for one video frame; keeping other evidence: media_id=%s file=%s timestamp=%s error=%s",
                        file_id, Path(path).name, int(stamp), frame_error,
                        exc_info=True,
                    )
                    continue
                self.ai.trace(
                    "-> Vision вернула результат кадра",
                    media_id=file_id, file_name=Path(path).name, timestamp=int(stamp),
                )
                await self._pause_checkpoint()

            if not descriptions:
                video_quality = "partial"
                descriptions.append(
                    f"[visual fallback] {fallback_media_description(Path(path).name, Path(path).parent.name)}"
                )
                logger.warning(
                    "No video frame received a Vision description; final summary will use metadata, OCR and Whisper: media_id=%s file=%s",
                    file_id, Path(path).name,
                )

            # The final text-model pass now has the complete evidence set:
            # timestamps, speech, on-screen OCR and per-frame visual descriptions.
            if job_id is not None:
                with SessionLocal() as stage_db:
                    stage_media=stage_db.get(MediaFile,file_id)
                    if stage_media:
                        self._stage(stage_db,job_id,stage_media,'summarization',60)
            prompt=(
                "Суммируй видео для личного архива на русском языке. Верни строго JSON: "
                "description (3–4 содержательных предложения о действии и развитии сцены), "
                "tags (6–12 точных поисковых тегов), objects (до 8 названий без координат), "
                "scene, semantic_note (одна короткая фраза о теме/событии), "
                "adult_content (true только при явной наготе/сексуальном контенте для взрослых), "
                "adult_confidence (0..1), adult_reason. Не считай купальники, обычную одежду и медицинские/художественные изображения 18+. "
                "Не выдумывай место, личности или события. Отмечай неопределённость.\n"
                + context
                + "\nКадры с таймкодами:\n" + "\n".join(descriptions[:15])
                + "\nРечь Whisper с таймкодами:\n" + (transcript[:4000] or "[транскрипция не получена]")
                + "\nТекст OCR с таймкодами:\n" + (ocr_context[:1800] or "[текст на кадрах не обнаружен]")
            )[:6800]
            await self._pause_checkpoint()
            summary_stream_context = {
                "media_id": file_id,
                "file_name": Path(path).name,
                "is_final": (end_stage < 5 or not bool(settings.auto_create_groups)),
            }
            summary_options = {
                "temperature": 0.2,
                "num_ctx": 4096,
                "num_predict": 760,
                "repeat_penalty": 1.25,
                "repeat_last_n": 128,
            }
            raw = ""
            ollama_summary_started = time.perf_counter()
            try:
                raw = await self.ai.generate(
                    prompt,
                    thinking_role="vision",
                    thinking_override=False,
                    keep_alive=-1,
                    options=summary_options,
                    response_format="json",
                    stream_context=summary_stream_context,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                video_quality = "partial"
                logger.exception(
                    "Video summary generation failed; deriving a summary from durable frame/OCR/Whisper evidence: media_id=%s file=%s frames=%s transcript_chars=%s ocr_chars=%s",
                    file_id, Path(path).name, len(descriptions), len(transcript or ""), len(ocr_context or ""),
                )
            finally:
                await self._record_analytics("ollama_summary", media_type, size_bytes, duration, ollama_summary_started)
            await self._pause_checkpoint()

            retry_compact = summary_stream_context.get("done_reason") == "length"
            summary = normalize_llm_payload(
                self.ai.parse_json(raw, strict=False),
                file_name=Path(path).name,
                folder_name=Path(path).parent.name,
                default_media_type="видеозапись",
            )
            if summary.get("_quality") == "partial" or not ensure_str(summary.get("description")):
                retry_compact = bool(ensure_str(raw)) or retry_compact
                video_quality = "partial"
            if not ensure_str(raw):
                retry_compact = False

            if retry_compact:
                compact_prompt = (
                    prompt
                    + "\n\nПредыдущий ответ оборвался или не образовал полный JSON. Ответь максимально кратко: "
                    "ровно 2 коротких предложения в description, не более 4 объектов (только названия), "
                    "3–5 тегов и одна короткая semantic_note. Не повторяй объекты и не добавляй координаты. "
                    "Верни только завершённый валидный JSON."
                )
                retry_context = {
                    "media_id": file_id,
                    "file_name": Path(path).name,
                    "is_final": (end_stage < 5 or not bool(settings.auto_create_groups)),
                }
                ollama_retry_started = time.perf_counter()
                try:
                    retry_options = {**summary_options, "num_predict": 700}
                    retry_raw = await self.ai.generate(
                        compact_prompt,
                        model=getattr(settings, "text_model", None) or settings.vision_model,
                        thinking_role="vision",
                        thinking_override=False,
                        keep_alive=-1,
                        options=retry_options,
                        response_format="json",
                        stream_context=retry_context,
                    )
                    summary = normalize_llm_payload(
                        self.ai.parse_json(retry_raw, strict=False),
                        file_name=Path(path).name,
                        folder_name=Path(path).parent.name,
                        default_media_type="видеозапись",
                    )
                    if summary.get("_quality") == "partial":
                        video_quality = "partial"
                except asyncio.CancelledError:
                    raise
                except Exception:
                    video_quality = "partial"
                    logger.exception(
                        "Video compact summary retry failed; preserving partial evidence summary: media_id=%s file=%s retry_done_reason=%s",
                        file_id, Path(path).name, retry_context.get("done_reason"),
                    )
                finally:
                    await self._record_analytics("ollama_summary_retry", media_type, size_bytes, duration, ollama_retry_started)

            summary = normalize_llm_payload(
                summary,
                file_name=Path(path).name,
                folder_name=Path(path).parent.name,
                default_media_type="видеозапись",
            )
            if not ensure_str(summary.get("description")):
                summary["description"] = " ".join(
                    [ensure_str(item) for item in descriptions[:5] if ensure_str(item)]
                    + ([f"Речь: {ensure_str(transcript)[:1200]}"] if ensure_str(transcript) else [])
                    + ([f"Текст в кадрах: {ensure_str(ocr_context)[:1200]}"] if ensure_str(ocr_context) else [])
                ) or fallback_media_description(Path(path).name, Path(path).parent.name)
                video_quality = "partial"
            if not ensure_list_of_str(summary.get("tags")):
                summary["tags"] = fallback_media_tags(Path(path).name, Path(path).parent.name)
            summary["_quality"] = "partial" if video_quality == "partial" else ensure_str(summary.get("_quality"), "complete", 24)
            summary["_raw_response"] = ensure_str(raw, max_length=24000)
            self.ai.trace("-> JSON сводки видео распарсен/восстановлен", media_id=file_id, file_name=Path(path).name)
            summary["transcript"] = ensure_str(transcript, max_length=20000)
            summary["thumbnail"] = ensure_str(thumb)
            summary["ocr_text"] = ensure_str(ocr_context, max_length=20000)
            summary["scene_frames"] = [int(stamp) for _,stamp in unique]
            return summary
        finally:
            # Temporary frame files are disposable. Do not retain hundreds of
            # extracted images when a user resets or a model call fails.
            for frame_path, _stamp in frames:
                try:
                    Path(frame_path).unlink(missing_ok=True)
                except OSError:
                    logger.debug("Could not remove temporary video frame %s", frame_path, exc_info=True)
            try:
                frame_dir.rmdir()
            except OSError:
                logger.debug("Could not remove non-empty temporary frame directory %s", frame_dir, exc_info=True)

    async def _transcribe(self,path):
        async with _WHISPER_TRANSCRIBE_LOCK:
            return await self._transcribe_locked(path)

    async def _transcribe_locked(self,path):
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
                        spoken=ensure_str(segment.get("text"), max_length=8000)
                        speaker=ensure_str(segment.get("speaker"), max_length=80)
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
                # Music vocals are often misclassified as non-speech by VAD when the
                # instrumental is louder than the singer. Always transcribe complete
                # audio tracks without a VAD gate; keep VAD for video dialogue.
                use_vad = whisper_vad_filter_for_path(path)
                segments,info=self._whisper_model.transcribe(
                    path, language=None, vad_filter=use_vad, beam_size=5,
                    condition_on_previous_text=False,
                )
                return '\n'.join(f"{s.start:.2f}-{s.end:.2f}: {s.text.strip()}" for s in segments),info.language
            text,language=await asyncio.to_thread(run)
            return f"[language: {language}]\n{text}" if text else ''
        except Exception as exc:
            # The worker boundary logs the full exception once together with
            # job/file/stage/retry context. Do not duplicate the traceback here.
            raise RuntimeError(f'Ошибка {engine} для файла {Path(path).name}: {exc}') from exc
