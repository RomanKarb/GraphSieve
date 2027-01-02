# SPDX-License-Identifier: GPL-3.0-only
"""Catalog-scoped cleanup for derived face data.

Source media is never touched here. Hiding a catalog clears face derivatives but
leaves a pending face scan so they can be rebuilt if the catalog is re-enabled.
"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from sqlalchemy import func, select

from app.core.config import resolve_data_path, settings
from app.db.models import (
    FaceProfile,
    FaceRegion,
    FaceScanJob,
    IgnoredFace,
    Job,
    MediaFile,
    ProcessingStageRecord,
)

logger = logging.getLogger(__name__)
_BATCH_SIZE = 500


def clear_face_data_for_media(
    db,
    media_ids,
    *,
    rescan_on_restore: bool,
) -> dict:
    """Remove face regions and orphan profiles for only the supplied media IDs."""
    ids = sorted({int(value) for value in (media_ids or []) if str(value).isdigit()})
    if not ids:
        return {"media": 0, "regions": 0, "profiles": 0, "queued_scans": 0}

    touched_profile_ids: set[int] = set()
    deleted_regions = 0
    queued_scans = 0
    now = datetime.utcnow()

    for offset in range(0, len(ids), _BATCH_SIZE):
        batch = ids[offset:offset + _BATCH_SIZE]
        touched_profile_ids.update(
            int(value)
            for value in db.scalars(
                select(FaceRegion.profile_id)
                .where(
                    FaceRegion.file_id.in_(batch),
                    FaceRegion.profile_id.is_not(None),
                )
                .distinct()
            ).all()
            if value is not None
        )
        deleted_regions += int(
            db.query(FaceRegion)
            .filter(FaceRegion.file_id.in_(batch))
            .delete(synchronize_session=False)
            or 0
        )
        db.query(IgnoredFace).filter(IgnoredFace.file_id.in_(batch)).delete(
            synchronize_session=False
        )

        media_rows = db.scalars(
            select(MediaFile).where(MediaFile.id.in_(batch))
        ).all()
        for media in media_rows:
            media.face_count = 0
            if rescan_on_restore:
                # A hidden catalog is excluded by is_missing=True. Keep a pending
                # Stage-8 job so re-enabling the catalog can recreate its faces
                # without repeating unrelated analysis stages 1–7.
                media.stage = "face_detection"
                scan = db.scalar(
                    select(FaceScanJob).where(FaceScanJob.file_id == media.id)
                )
                if scan is None:
                    scan = FaceScanJob(
                        file_id=media.id,
                        status="pending",
                        attempts=0,
                        error="",
                    )
                    db.add(scan)
                else:
                    scan.status = "pending"
                    scan.attempts = 0
                    scan.error = ""
                    scan.updated_at = now

                latest_job_id = db.scalar(
                    select(func.max(Job.id)).where(Job.file_id == media.id)
                )
                if latest_job_id:
                    stage_record = db.scalar(
                        select(ProcessingStageRecord).where(
                            ProcessingStageRecord.job_id == latest_job_id,
                            ProcessingStageRecord.stage_index == 8,
                        )
                    )
                    if stage_record is not None:
                        stage_record.stage_key = "face_ai"
                        stage_record.status = "pending"
                        stage_record.attempts = 0
                        stage_record.started_at = None
                        stage_record.completed_at = None
                        stage_record.message = (
                            "Ожидает повторного анализа лиц после восстановления каталога."
                        )
                        stage_record.updated_at = now
                queued_scans += 1
            else:
                db.query(FaceScanJob).filter(
                    FaceScanJob.file_id == media.id
                ).delete(synchronize_session=False)

    # Face profiles are global across catalogs. Keep a profile if another
    # catalog still owns any of its regions; otherwise remove it completely,
    # including manually named empty profiles that would pollute face search.
    profiles_deleted = 0
    for profile_id in sorted(touched_profile_ids):
        profile = db.get(FaceProfile, profile_id)
        if profile is None:
            continue
        remaining_region_id = db.scalar(
            select(FaceRegion.id)
            .where(FaceRegion.profile_id == profile_id)
            .limit(1)
        )
        if remaining_region_id is None:
            db.delete(profile)
            profiles_deleted += 1
            continue

        # The profile remains used by another media item. Rebuild its centroid
        # and passerby flags from the surviving regions only.
        from app.workers.face_worker import recompute_profile_centroid

        recompute_profile_centroid(db, profile)

    profiles_deleted += prune_orphaned_face_profiles(db)

    db.flush()
    return {
        "media": len(ids),
        "regions": deleted_regions,
        "profiles": profiles_deleted,
        "queued_scans": queued_scans,
    }


def prune_orphaned_face_crops(db, *, data_root: Path | None = None) -> dict:
    """Delete unreferenced face previews/aligned crops without touching source media."""
    root = Path(data_root or resolve_data_path(settings.data_dir)).expanduser().resolve()
    references: set[str] = set()
    for thumbnail_path, aligned_path in db.execute(
        select(FaceRegion.thumbnail_path, FaceRegion.aligned_path)
    ).all():
        for raw in (thumbnail_path, aligned_path):
            value = str(raw or "").strip()
            if not value:
                continue
            try:
                candidate = (root / Path(value)).resolve()
                candidate.relative_to(root)
            except (OSError, ValueError):
                continue
            references.add(str(candidate).casefold())

    removed_files = 0
    removed_bytes = 0
    directories = (root / "thumbnails" / "faces", root / "faces" / "aligned")
    for directory in directories:
        if not directory.is_dir():
            continue
        try:
            candidates = list(directory.iterdir())
        except OSError:
            logger.warning("Could not list face crop directory %s", directory, exc_info=True)
            continue
        for candidate in candidates:
            if (
                not candidate.is_file()
                or not candidate.name.casefold().startswith("face_")
                or candidate.suffix.casefold() not in {".jpg", ".jpeg", ".png", ".webp"}
            ):
                continue
            try:
                resolved = candidate.resolve()
                resolved.relative_to(root)
                if str(resolved).casefold() in references:
                    continue
                size = int(candidate.stat().st_size)
                candidate.unlink(missing_ok=True)
                removed_files += 1
                removed_bytes += size
            except (OSError, ValueError):
                logger.warning("Could not remove orphaned face crop %s", candidate, exc_info=True)

    return {"files": removed_files, "bytes": removed_bytes}


def prune_orphaned_face_profiles(db) -> int:
    """Remove only automatically generated profiles with no remaining face region."""
    empty_profile_ids = db.scalars(
        select(FaceProfile.id)
        .outerjoin(FaceRegion, FaceRegion.profile_id == FaceProfile.id)
        .where(
            FaceRegion.id.is_(None),
            FaceProfile.manual_name.is_(False),
        )
    ).all()
    for profile_id in empty_profile_ids:
        profile = db.get(FaceProfile, int(profile_id))
        if profile is not None:
            db.delete(profile)
    return len(empty_profile_ids)

[executed on device: ROSHKAM-PC (8158b889-95d4-46b5-9fb7-d67cca21929b)]