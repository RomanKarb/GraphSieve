# SPDX-License-Identifier: GPL-3.0-only
"""Database operations for collection/group management."""
from __future__ import annotations

import logging
from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Group, GroupFile, GroupPermission, GroupUnlock, MediaFile

logger = logging.getLogger(__name__)

_ADULT_GROUP_MARKERS = (
    "18+", "18 plus", "nsfw", "adult", "xxx",
    "эротик", "порно", "для взрослых",
)


def delete_all_groups(
    db: Session,
    delete_graph_links: Callable[[str], None],
) -> dict:
    """Delete every collection while preserving original media and adult protections."""
    groups = db.scalars(select(Group).order_by(Group.id)).all()
    if not groups:
        return {
            "ok": True,
            "deleted": 0,
            "protected_media": 0,
            "graph_cleanup_errors": 0,
        }

    group_ids = [group.id for group in groups]
    adult_group_ids = [
        group.id
        for group in groups
        if group.is_adult or any(
            marker in " ".join(
                (group.name or "", group.description or "", group.rules or "")
            ).casefold()
            for marker in _ADULT_GROUP_MARKERS
        )
    ]

    # Deleting a protected group must never make its media public. Preserve the
    # same file-level adult marking performed by delete_group() before removing links.
    protected_media_ids: set[int] = set()
    if adult_group_ids:
        protected_media_ids = set(db.scalars(
            select(GroupFile.file_id).where(GroupFile.group_id.in_(adult_group_ids))
        ).all())

    protected_media = 0
    if protected_media_ids:
        for media in db.scalars(
            select(MediaFile).where(MediaFile.id.in_(protected_media_ids))
        ).all():
            if not media.is_adult:
                media.is_adult = True
                media.adult_classification = "confirmed"
                media.adult_source = "group"
                media.adult_confidence = 1.0
                media.adult_reason = "Защита сохранена после удаления группы 18+."
                protected_media += 1

    # Delete dependent rows explicitly instead of relying on SQLite FK cascade settings.
    db.query(GroupUnlock).filter(GroupUnlock.group_id.in_(group_ids)).delete(synchronize_session=False)
    db.query(GroupPermission).filter(GroupPermission.group_id.in_(group_ids)).delete(synchronize_session=False)
    db.query(GroupFile).filter(GroupFile.group_id.in_(group_ids)).delete(synchronize_session=False)
    for group in groups:
        db.delete(group)
    db.commit()

    # Graph storage is separate from SQLite. A graph cleanup failure must be visible,
    # but must not roll back an already committed deletion or leave remaining groups.
    graph_cleanup_errors = 0
    for group_id in group_ids:
        try:
            delete_graph_links(str(group_id))
        except Exception:
            graph_cleanup_errors += 1
            logger.exception(
                "Could not remove knowledge-graph links for deleted group_id=%s",
                group_id,
            )

    return {
        "ok": True,
        "deleted": len(group_ids),
        "protected_media": protected_media,
        "graph_cleanup_errors": graph_cleanup_errors,
    }
