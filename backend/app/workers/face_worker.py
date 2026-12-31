# SPDX-License-Identifier: GPL-3.0-only
"""Durable background stage 8 for SFace feature extraction and face clustering."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import shutil
import uuid
import threading
from datetime import datetime
from pathlib import Path

import numpy as np
from sqlalchemy import func, select

from app.core.config import resolve_data_path, settings
from app.db.database import SessionLocal
from app.db.models import FaceProfile, FaceRegion, FaceScanJob, MediaFile, Job, ProcessingStageRecord
from app.services.advanced_media import scene_frames
from app.services.face_engine import (
    AUTOMATIC_PROFILE_THRESHOLD,
    MANUAL_PROFILE_THRESHOLD,
    cosine_similarity,
    detect_faces_detailed,
    extract_embedding,
    feature_from_blob,
    feature_to_blob,
    face_models_status,
    persist_face_detections,
)

logger = logging.getLogger(__name__)
BATCH_SIZE = 64
MAX_VIDEO_FACE_FRAMES = 80


def _profile_count(db, profile_id: int) -> tuple[int, int]:
    row = db.execute(
        select(func.count(FaceRegion.id), func.count(func.distinct(FaceRegion.file_id)))
        .where(FaceRegion.profile_id == profile_id, FaceRegion.status == "clustered")
    ).one()
    return int(row[0] or 0), int(row[1] or 0)


def recompute_profile_centroid(db, profile: FaceProfile) -> np.ndarray | None:
    regions = db.scalars(
        select(FaceRegion).where(
            FaceRegion.profile_id == profile.id,
            FaceRegion.feature.is_not(None),
            FaceRegion.status == "clustered",
        )
    ).all()
    weighted = []
    for region in regions:
        vector = feature_from_blob(region.feature)
        if vector is not None:
            weighted.append((vector, 2.5 if region.is_verified else 1.0))
    if not weighted:
        profile.centroid = None
        profile.is_single = True
        profile.updated_at = datetime.utcnow()
        return None
    average = np.average(
        np.stack([item[0] for item in weighted]),
        axis=0,
        weights=np.asarray([item[1] for item in weighted], dtype=np.float32),
    )
    norm = float(np.linalg.norm(average))
    centroid = (average / norm).astype(np.float32) if norm > 1e-12 else None
    profile.centroid = centroid.tobytes() if centroid is not None else None
    _face_count, media_count = _profile_count(db, profile.id)
    profile.is_single = media_count <= 1
    for region in regions:
        region.is_single = profile.is_single
    profile.updated_at = datetime.utcnow()
    return centroid


def _next_person_name(db) -> str:
    rows = db.execute(select(FaceProfile.id, FaceProfile.name)).all()
    largest = max((int(row[0]) for row in rows), default=0)
    for _profile_id, name in rows:
        text = str(name or "")
        if text.startswith("Человек "):
            try:
                largest = max(largest, int(text.split(" ", 1)[1]))
            except ValueError:
                continue
    return f"Человек {largest + 1}"


def create_face_profile(db, name: str | None = None, manual_name: bool = False) -> FaceProfile:
    clean = str(name or "").strip()[:120]
    if not clean:
        clean = _next_person_name(db)
    profile = FaceProfile(name=clean, manual_name=bool(manual_name))
    db.add(profile)
    db.flush()
    return profile


def _normalized_centroid(profile: FaceProfile) -> np.ndarray | None:
    if not profile.centroid:
        return None
    vector = np.frombuffer(profile.centroid, dtype=np.float32).copy()
    norm = float(np.linalg.norm(vector))
    return vector / norm if vector.size == 128 and norm > 1e-12 else None


class FaceWorker:
    def __init__(self):
        self.task: asyncio.Task | None = None
        self.loop_ref = None
        self.running = False
        self.paused = False
        self.current: dict | None = None
        self.last_error = ""
        self._stop = False
        self._mutation_lock = threading.RLock()
        self.ai = None

    def start(self, loop=None):
        if loop is not None:
            self.loop_ref = loop
        elif self.loop_ref is None:
            self.loop_ref = asyncio.get_running_loop()
        if self.loop_ref is None or not self.loop_ref.is_running():
            return
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if current_loop is self.loop_ref:
            self._start_on_loop()
        else:
            self.loop_ref.call_soon_threadsafe(self._start_on_loop)

    def _start_on_loop(self):
        if self.task and not self.task.done():
            return
        self._stop = False
        self.task = self.loop_ref.create_task(self._run())

    def stop(self):
        self._stop = True
        if self.task and not self.task.done():
            self.task.cancel()

    def resume(self):
        self.paused = False
        if not self.task or self.task.done():
            self.start()

    def pause(self):
        self.paused = True

    def wake(self):
        if not self.task or self.task.done():
            self.start()

    def status(self) -> dict:
        with SessionLocal() as db:
            scan_counts = {
                str(state): int(count)
                for state, count in db.execute(
                    select(FaceScanJob.status, func.count(FaceScanJob.id)).group_by(FaceScanJob.status)
                ).all()
            }
            region_counts = {
                str(state): int(count)
                for state, count in db.execute(
                    select(FaceRegion.status, func.count(FaceRegion.id)).group_by(FaceRegion.status)
                ).all()
            }
        models = face_models_status()
        pending_scan = scan_counts.get("pending", 0) + scan_counts.get("processing", 0)
        pending_vector = region_counts.get("detected", 0)
        with SessionLocal() as db:
            stage8_vector_pending = int(db.scalar(
                select(func.count(FaceRegion.id))
                .join(MediaFile, MediaFile.id == FaceRegion.file_id)
                .where(
                    FaceRegion.status == "detected",
                    MediaFile.stage == "face_detection",
                    MediaFile.is_missing.is_(False),
                    MediaFile.is_hidden.is_(False),
                )
            ) or 0)
            stage8_unqueued = int(db.scalar(
                select(func.count(MediaFile.id))
                .where(
                    MediaFile.stage == "face_detection",
                    MediaFile.media_type.in_(("image", "video")),
                    MediaFile.is_missing.is_(False),
                    MediaFile.is_hidden.is_(False),
                    ~MediaFile.id.in_(select(FaceScanJob.file_id)),
                )
            ) or 0)
        stage8_active = bool(
            self.current
            or pending_scan
            or stage8_vector_pending
        )
        stage8_failed = bool(scan_counts.get("error", 0) or region_counts.get("error", 0))
        stage8_complete = bool(
            scan_counts.get("completed", 0)
            and not stage8_active
            and not stage8_unqueued
            and not stage8_failed
        )
        stage8_state = (
            "processing" if stage8_active else
            "completed" if stage8_complete else
            "failed" if stage8_failed else
            "pending"
        )
        return {
            "running": self.running,
            "paused": self.paused,
            "current": self.current,
            "last_error": self.last_error,
            "stage": "8",
            "stage_label": "Полный ИИ-анализ и группировка лиц · YuNet + SFace + Vision",
            "stage8_state": stage8_state,
            "stage8_active": stage8_active,
            "stage8_unqueued": stage8_unqueued,
            "stage8_vector_pending": stage8_vector_pending,
            "scan": scan_counts,
            "regions": region_counts,
            "pending_scan": pending_scan,
            "pending_vectorization": pending_vector,
            "models": models,
            "progress": {
                "scan_total": sum(scan_counts.values()),
                "scan_done": scan_counts.get("completed", 0),
                "vector_pending": pending_vector,
            },
        }

    def enqueue_file_ids(self, db, file_ids) -> int:
        """Queue stage-8 face analysis for completed stage-7 files without resetting prior success."""
        if not settings.enable_face_detection:
            return 0
        ids = sorted({int(value) for value in (file_ids or []) if str(value).isdigit()})
        if not ids:
            return 0
        queued = 0
        work_pending = 0
        for offset in range(0, len(ids), 500):
            batch = ids[offset:offset + 500]
            media_rows = db.scalars(
                select(MediaFile).where(
                    MediaFile.id.in_(batch),
                    MediaFile.is_missing.is_(False),
                    MediaFile.is_hidden.is_(False),
                    MediaFile.media_type.in_(("image", "video")),
                )
            ).all()
            batch_media_ids = [int(media.id) for media in media_rows]
            existing_jobs = {
                int(job.file_id): job
                for job in db.scalars(
                    select(FaceScanJob).where(FaceScanJob.file_id.in_(batch_media_ids))
                ).all()
            }
            unvectorized_ids = set(db.scalars(
                select(FaceRegion.file_id).where(
                    FaceRegion.file_id.in_(batch_media_ids),
                    FaceRegion.status == "detected",
                ).distinct()
            ).all())
            for media in media_rows:
                job = existing_jobs.get(int(media.id))
                if job is None:
                    db.add(FaceScanJob(file_id=media.id, status="pending", attempts=0, error=""))
                    queued += 1
                    needs_stage8 = True
                elif job.status == "cancelled":
                    job.status = "pending"
                    job.attempts = 0
                    job.error = ""
                    job.updated_at = datetime.utcnow()
                    queued += 1
                    needs_stage8 = True
                else:
                    needs_stage8 = job.status in {"pending", "processing"} or int(media.id) in unvectorized_ids
                if needs_stage8:
                    work_pending += 1
                    media.status = "processing"
                    media.stage = "face_detection"
                    media.progress = max(88, int(media.progress or 0))
                    latest_job_id = db.scalar(
                        select(func.max(Job.id)).where(Job.file_id == media.id)
                    )
                    if latest_job_id:
                        stage_record = db.scalar(select(ProcessingStageRecord).where(
                            ProcessingStageRecord.job_id == latest_job_id,
                            ProcessingStageRecord.stage_index == 8,
                        ))
                        if stage_record is None:
                            db.add(ProcessingStageRecord(
                                job_id=latest_job_id,
                                file_id=media.id,
                                stage_index=8,
                                stage_key="face_ai",
                                status="pending",
                                message="Ожидает полного анализа и группировки лиц.",
                            ))
                        else:
                            stage_record.stage_key = "face_ai"
                            stage_record.status = "pending"
                            stage_record.started_at = None
                            stage_record.completed_at = None
                            stage_record.message = "Повторный запуск полного анализа лиц после этапа 7."
        db.commit()
        if work_pending:
            self.wake()
        return queued

    def progress_for_file_ids(self, file_ids) -> dict:
        """Return stage-8 readiness, including the SFace vectorization backlog."""
        ids = sorted({int(value) for value in (file_ids or []) if str(value).isdigit()})
        if not ids:
            return {"total": 0, "completed": 0, "pending": 0, "processing": 0, "errors": 0, "detected": 0}
        scan_states = {}
        scan_errors = {}
        detected_file_ids = set()
        error_file_ids = set()
        error_details = {}
        detected_regions = 0
        with SessionLocal() as db:
            for offset in range(0, len(ids), 500):
                batch = ids[offset:offset + 500]
                for file_id, status, error in db.execute(
                    select(FaceScanJob.file_id, FaceScanJob.status, FaceScanJob.error).where(FaceScanJob.file_id.in_(batch))
                ).all():
                    scan_states[int(file_id)] = str(status or "")
                    if status == "error":
                        scan_errors[int(file_id)] = str(error or "Ошибка обнаружения лиц.")[:2000]
                detected_file_ids.update(int(value) for value in db.scalars(
                    select(FaceRegion.file_id).where(
                        FaceRegion.file_id.in_(batch), FaceRegion.status == "detected"
                    ).distinct()
                ).all())
                region_error_rows = db.execute(
                    select(FaceRegion.file_id, FaceRegion.error).where(
                        FaceRegion.file_id.in_(batch), FaceRegion.status == "error"
                    )
                ).all()
                for region_file_id, region_error in region_error_rows:
                    region_file_id = int(region_file_id)
                    error_file_ids.add(region_file_id)
                    error_details.setdefault(
                        region_file_id,
                        str(region_error or "Ошибка построения вектора лица.")[:2000],
                    )
                detected_regions += int(db.scalar(
                    select(func.count(FaceRegion.id)).where(
                        FaceRegion.file_id.in_(batch), FaceRegion.status == "detected"
                    )
                ) or 0)

        processing_ids = {file_id for file_id, state in scan_states.items() if state == "processing"}
        scan_error_ids = {file_id for file_id, state in scan_states.items() if state == "error"}
        scan_pending_ids = {file_id for file_id, state in scan_states.items() if state == "pending"}
        scan_completed_ids = {file_id for file_id, state in scan_states.items() if state == "completed"}
        missing_ids = set(ids) - set(scan_states)
        errors_ids = scan_error_ids | error_file_ids
        for file_id, error in scan_errors.items():
            error_details.setdefault(file_id, error)
        pending_ids = (
            missing_ids
            | scan_pending_ids
            | (detected_file_ids - processing_ids - errors_ids)
        ) - errors_ids
        completed_ids = scan_completed_ids - detected_file_ids - errors_ids
        return {
            "total": len(ids),
            "completed": len(completed_ids),
            "pending": len(pending_ids),
            "processing": len(processing_ids),
            "errors": len(errors_ids),
            "detected": detected_regions,
            "error_file_ids": sorted(errors_ids),
            "error_details": error_details,
        }

    def enqueue_all(self, db) -> int:
        media_rows = db.scalars(
            select(MediaFile).where(
                MediaFile.is_missing.is_(False),
                MediaFile.is_hidden.is_(False),
                MediaFile.media_type.in_(("image", "video")),
            )
        ).all()
        queued = 0
        for media in media_rows:
            job = db.scalar(select(FaceScanJob).where(FaceScanJob.file_id == media.id))
            if job is None:
                db.add(FaceScanJob(file_id=media.id, status="pending", attempts=0, error=""))
            else:
                job.status = "pending"
                job.attempts = 0
                job.error = ""
                job.updated_at = datetime.utcnow()
            queued += 1
        db.commit()
        self.wake()
        return queued

    async def _run(self):
        self.running = True
        try:
            while not self._stop:
                if self.paused:
                    await asyncio.sleep(0.35)
                    continue
                scan = await asyncio.to_thread(self._take_next_scan)
                if scan:
                    try:
                        self.current = {
                            "kind": "detection",
                            "file_id": scan["file_id"],
                            "name": scan["name"],
                            "stage": "8/8 · YuNet backfill",
                        }
                        await asyncio.to_thread(self._scan_media, scan["file_id"])
                        await asyncio.to_thread(self._finish_scan, scan["job_id"], "")
                        self.last_error = ""
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        self.last_error = str(exc)
                        logger.exception("Face scan failed for media_id=%s", scan.get("file_id"))
                        await asyncio.to_thread(self._finish_scan, scan["job_id"], str(exc))
                    finally:
                        self.current = None
                    continue

                pending = await asyncio.to_thread(self._pending_regions)
                if pending:
                    self.current = {
                        "kind": "vectorization",
                        "stage": "8/8 · SFace",
                        "processed_in_batch": 0,
                        "batch_size": len(pending),
                    }
                    try:
                        await asyncio.to_thread(self._vectorize_and_cluster, [row["id"] for row in pending])
                        self.last_error = ""
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        self.last_error = str(exc)
                        logger.exception("SFace vectorization batch failed")
                    finally:
                        self.current = None
                    continue
                await asyncio.sleep(0.65)
        except asyncio.CancelledError:
            pass
        finally:
            self.running = False
            self.current = None

    def _take_next_scan(self):
        with SessionLocal() as db:
            job = db.scalar(
                select(FaceScanJob).where(FaceScanJob.status == "pending").order_by(FaceScanJob.id).limit(1)
            )
            if not job:
                return None
            job.status = "processing"
            job.attempts = int(job.attempts or 0) + 1
            job.error = ""
            job.updated_at = datetime.utcnow()
            media = db.get(MediaFile, job.file_id)
            if not media or media.is_missing or not Path(media.path).is_file():
                job.status = "completed"
                job.error = "Исходный файл отсутствует; пропущен."
                db.commit()
                return None
            result = {"job_id": job.id, "file_id": media.id, "path": media.path, "media_type": media.media_type, "name": media.name, "duration": float(media.duration or 0)}
            latest_job_id = db.scalar(select(func.max(Job.id)).where(Job.file_id == media.id))
            if latest_job_id:
                stage_record = db.scalar(select(ProcessingStageRecord).where(
                    ProcessingStageRecord.job_id == latest_job_id,
                    ProcessingStageRecord.stage_index == 8,
                ))
                if stage_record:
                    stage_record.status = "processing"
                    stage_record.started_at = datetime.utcnow()
                    stage_record.completed_at = None
                    stage_record.message = "YuNet: обнаружение и SFace: векторизация/группировка."
            db.commit()
            return result

    def _finish_scan(self, job_id: int, error: str):
        with SessionLocal() as db:
            job = db.get(FaceScanJob, job_id)
            if not job:
                return
            if error and int(job.attempts or 0) < 3:
                # A transient decoder / ONNX / filesystem failure gets two
                # bounded retries before being isolated to this one media file.
                job.status = "pending"
                job.error = (
                    f"Повтор {int(job.attempts or 0)}/3 после ошибки: {str(error)}"
                )[:2000]
            else:
                job.status = "error" if error else "completed"
                job.error = str(error or "")[:2000]
            job.updated_at = datetime.utcnow()
            db.commit()

    def _scan_media(self, media_id: int):
        if not settings.enable_face_detection:
            raise RuntimeError("Включи «Обнаружение лиц» в настройках анализа перед пересканированием.")
        with SessionLocal() as db:
            media = db.get(MediaFile, media_id)
            if not media or media.is_missing or not Path(media.path).is_file():
                return
            path = media.path
            media_type = media.media_type
            duration = float(media.duration or 0)

        detections = []
        if media_type == "image":
            faces, state, message = detect_faces_detailed(path, media_id=media_id, frame_time=None)
            if state != "completed":
                raise RuntimeError(message)
            detections.extend(faces)
        elif media_type == "video":
            data_root = resolve_data_path(settings.data_dir)
            frame_dir = data_root / "frames" / f"faces_{media_id}_{uuid.uuid4().hex[:8]}"
            frame_dir.mkdir(parents=True, exist_ok=True)
            frames = []
            try:
                frames = scene_frames(
                    path, str(frame_dir),
                    interval_seconds=max(1, int(settings.video_frame_interval)),
                    max_frames=MAX_VIDEO_FACE_FRAMES,
                    min_scene_seconds=float(settings.scene_min_seconds),
                    threshold=float(settings.scene_detection_threshold),
                    use_scenes=bool(settings.enable_scene_detection),
                    duration_seconds=duration,
                )
                for frame_path, timestamp in frames:
                    faces, state, message = detect_faces_detailed(
                        frame_path, media_id=media_id, frame_time=float(timestamp)
                    )
                    if state != "completed":
                        raise RuntimeError(message)
                    detections.extend(faces)
            finally:
                shutil.rmtree(frame_dir, ignore_errors=True)
        else:
            return

        with SessionLocal() as db:
            persist_face_detections(db, media_id, detections)
            db.commit()

    def _pending_regions(self):
        with SessionLocal() as db:
            # Stage 3 may persist raw YuNet detections, but stage 8 must not
            # vectorize them until the file has completed the graph stage.
            rows = db.scalars(
                select(FaceRegion)
                .join(MediaFile, MediaFile.id == FaceRegion.file_id)
                .where(
                    FaceRegion.status == "detected",
                    MediaFile.stage == "face_detection",
                    MediaFile.is_missing.is_(False),
                    MediaFile.is_hidden.is_(False),
                )
                .order_by(FaceRegion.id)
                .limit(BATCH_SIZE)
            ).all()
            return [{"id": row.id} for row in rows]

    def _vectorize_and_cluster(self, region_ids: list[int]):
        with self._mutation_lock:
            return self._vectorize_and_cluster_locked(region_ids)

    def _vectorize_and_cluster_locked(self, region_ids: list[int]):
        vectors: dict[int, np.ndarray] = {}
        errors: dict[int, str] = {}
        with SessionLocal() as db:
            rows = db.scalars(select(FaceRegion).where(FaceRegion.id.in_(region_ids))).all()
            snapshots = [(row.id, row.aligned_path, row.feature) for row in rows]

        for region_id, aligned_path, stored_feature in snapshots:
            if stored_feature:
                vector = feature_from_blob(stored_feature)
                if vector is not None:
                    vectors[region_id] = vector
                    continue
            try:
                if not aligned_path:
                    raise RuntimeError("Не найден выровненный кроп лица.")
                full_path = resolve_data_path(settings.data_dir) / Path(aligned_path)
                vectors[region_id] = extract_embedding(full_path)
            except Exception as exc:
                errors[region_id] = str(exc)

        with SessionLocal() as db:
            rows = db.scalars(select(FaceRegion).where(FaceRegion.id.in_(region_ids))).all()
            by_id = {row.id: row for row in rows}
            for region_id, vector in vectors.items():
                row = by_id.get(region_id)
                if row and row.status == "detected":
                    row.feature = feature_to_blob(vector)
            for region_id, error in errors.items():
                row = by_id.get(region_id)
                if row:
                    row.status = "error"
                    row.error = error[:1000]
            db.flush()

            candidates = [
                (by_id[region_id], vectors[region_id])
                for region_id in vectors
                if region_id in by_id and by_id[region_id].status == "detected"
            ]
            if not candidates:
                db.commit()
                return

            profiles = db.scalars(select(FaceProfile).order_by(FaceProfile.id)).all()
            profile_centroids = {}
            for profile in profiles:
                centroid = _normalized_centroid(profile)
                if centroid is None:
                    centroid = recompute_profile_centroid(db, profile)
                if centroid is not None:
                    profile_centroids[profile.id] = (profile, centroid)

            unmatched = []
            for region, vector in candidates:
                scored = []
                for profile_id, (profile, centroid) in profile_centroids.items():
                    try:
                        score = cosine_similarity(vector, centroid)
                    except Exception:
                        score = float(np.dot(vector, centroid))
                    threshold = MANUAL_PROFILE_THRESHOLD if profile.manual_name else AUTOMATIC_PROFILE_THRESHOLD
                    scored.append((score, threshold, profile_id))
                scored.sort(reverse=True)
                if scored:
                    best_score, threshold, best_id = scored[0]
                    margin = best_score - (scored[1][0] if len(scored) > 1 else -1.0)
                    if best_score >= threshold and margin >= 0.025:
                        region.profile_id = best_id
                        region.status = "clustered"
                        region.is_single = False
                        region.error = ""
                        continue
                unmatched.append((region, vector))

            # Batch-level density grouping: compare each pending face with the
            # running centroid of newly formed groups. This is equivalent to a
            # conservative online cosine-DBSCAN pass and avoids a new profile
            # for every frame of the same person in a short batch.
            new_clusters: list[dict] = []
            for region, vector in unmatched:
                best_cluster = None
                best_score = -1.0
                for cluster in new_clusters:
                    score = float(np.dot(vector, cluster["centroid"]))
                    if score > best_score:
                        best_score, best_cluster = score, cluster
                if best_cluster is not None and best_score >= AUTOMATIC_PROFILE_THRESHOLD:
                    best_cluster["members"].append((region, vector))
                    all_vectors = [item[1] for item in best_cluster["members"]]
                    centroid = np.mean(np.stack(all_vectors), axis=0)
                    best_cluster["centroid"] = centroid / max(float(np.linalg.norm(centroid)), 1e-12)
                else:
                    new_clusters.append({"members": [(region, vector)], "centroid": vector})

            for cluster in new_clusters:
                profile = create_face_profile(db)
                for region, _vector in cluster["members"]:
                    region.profile_id = profile.id
                    region.status = "clustered"
                    region.is_single = False
                    region.error = ""
                recompute_profile_centroid(db, profile)

            changed_ids = {region.profile_id for region, _vector in candidates if region.profile_id}
            for profile_id in changed_ids:
                profile = db.get(FaceProfile, profile_id)
                if profile:
                    recompute_profile_centroid(db, profile)
            db.commit()

    def recompute_and_reevaluate(self, profile_ids: list[int] | None = None) -> int:
        with self._mutation_lock:
            return self._recompute_and_reevaluate_locked(profile_ids)

    def _recompute_and_reevaluate_locked(self, profile_ids: list[int] | None = None) -> int:
        """Rebuild weighted centroids and pull matching, non-verified singleton faces."""
        moved = 0
        with SessionLocal() as db:
            if profile_ids is None:
                profiles = db.scalars(select(FaceProfile)).all()
            else:
                profiles = db.scalars(select(FaceProfile).where(FaceProfile.id.in_(profile_ids))).all()
            centroids = {}
            for profile in profiles:
                centroid = recompute_profile_centroid(db, profile)
                if centroid is not None:
                    centroids[profile.id] = (profile, centroid)
            if not centroids:
                db.commit()
                return 0

            singles = db.scalars(
                select(FaceRegion).where(
                    FaceRegion.status == "clustered",
                    FaceRegion.is_single.is_(True),
                    FaceRegion.feature.is_not(None),
                    FaceRegion.is_verified.is_(False),
                ).order_by(FaceRegion.id)
            ).all()
            for region in singles:
                vector = feature_from_blob(region.feature)
                if vector is None:
                    continue
                scored = []
                for profile_id, (profile, centroid) in centroids.items():
                    if region.profile_id == profile_id:
                        continue
                    score = float(np.dot(vector, centroid))
                    threshold = MANUAL_PROFILE_THRESHOLD if profile.manual_name else AUTOMATIC_PROFILE_THRESHOLD
                    scored.append((score, threshold, profile_id))
                scored.sort(reverse=True)
                if not scored:
                    continue
                best_score, threshold, best_id = scored[0]
                margin = best_score - (scored[1][0] if len(scored) > 1 else -1.0)
                if best_score >= threshold and margin >= 0.04:
                    region.profile_id = best_id
                    region.is_single = False
                    moved += 1
            for profile_id in set(centroids) | {region.profile_id for region in singles if region.profile_id}:
                profile = db.get(FaceProfile, profile_id)
                if profile:
                    recompute_profile_centroid(db, profile)
            db.commit()
        return moved


face_worker = FaceWorker()
