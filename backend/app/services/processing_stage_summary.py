# SPDX-License-Identifier: GPL-3.0-only
"""Database projections shared by the processing-stage dashboard and tests."""
from sqlalchemy import select
from sqlalchemy.orm import load_only

from app.db.models import Job, MediaFile


def processing_stage_rows_query(latest_jobs, scope_filter=None):
    """Select only fields used by the dashboard.

    Do not hydrate whole MediaFile/Job ORM rows here. Older SQLite databases may
    not yet contain unrelated columns added by newer releases; selecting every
    mapped column turns a read-only dashboard request into an HTTP 500 even
    though the queue and core media fields are still readable.
    """
    query = (
        select(MediaFile, Job)
        .options(
            load_only(
                MediaFile.id,
                MediaFile.name,
                MediaFile.media_type,
                MediaFile.size,
                MediaFile.duration,
                MediaFile.is_missing,
                MediaFile.is_hidden,
                MediaFile.stage,
            ),
            load_only(
                Job.id,
                Job.file_id,
                Job.status,
                Job.stage,
                Job.error,
            ),
        )
        .outerjoin(latest_jobs, latest_jobs.c.file_id == MediaFile.id)
        .outerjoin(Job, Job.id == latest_jobs.c.job_id)
        .where(MediaFile.is_missing.is_(False))
    )
    if scope_filter is not None:
        query = query.where(scope_filter)
    return query
