# SPDX-License-Identifier: GPL-3.0-only
"""Shared catalog scope for the hashing and AI workers.

A None scope preserves the historical global FIFO behavior. Selecting a catalog
limits both workers to files below that catalog root; switching catalogs never
interrupts an in-flight file operation.
"""
from __future__ import annotations

import os
import threading

from sqlalchemy import false, or_

from app.db.models import Catalog, MediaFile


class ProcessingScope:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._active_catalog_id: int | None = None

    def get_active_catalog_id(self) -> int | None:
        with self._lock:
            return self._active_catalog_id

    def set_active_catalog_id(self, catalog_id: int | None) -> None:
        with self._lock:
            self._active_catalog_id = int(catalog_id) if catalog_id is not None else None


processing_scope = ProcessingScope()


def catalog_path_filter(db, catalog_id: int | None):
    """Return a SQLAlchemy predicate for a catalog and all nested files."""
    if catalog_id is None:
        return None
    catalog = db.get(Catalog, int(catalog_id))
    if catalog is None:
        return false()

    root = str(catalog.path).rstrip("/\\")
    predicates = [MediaFile.path == root]
    # Catalog paths are stored in the platform's native form. Include both
    # separators so migrated Windows paths remain queryable on another host.
    for separator in {os.sep, "/", "\\"}:
        predicates.append(MediaFile.path.startswith(root + separator, autoescape=True))
    return or_(*predicates)


def catalog_id_for_path(db, path: str | None) -> int | None:
    """Resolve the most-specific registered catalog containing a media path."""
    if not path:
        return None
    try:
        candidate = os.path.normcase(os.path.abspath(path))
    except (OSError, TypeError, ValueError):
        return None

    matches: list[tuple[int, int]] = []
    for catalog in db.query(Catalog.id, Catalog.path).all():
        try:
            root = os.path.normcase(os.path.abspath(catalog.path))
            if os.path.commonpath([candidate, root]) == root:
                matches.append((len(root), int(catalog.id)))
        except (OSError, ValueError):
            continue
    return max(matches)[1] if matches else None
