# SPDX-License-Identifier: GPL-3.0-only
"""
Safely remove GraphSieve analysis/index rows for one folder that was removed
from the Catalogs page before the safe catalog-removal flow existed.

Dry run (default):
    python scripts/cleanup_orphaned_catalog_data.py --root "E:\\Photos\\RemovedFolder"

Apply after reviewing the preview:
    python scripts/cleanup_orphaned_catalog_data.py --root "E:\\Photos\\RemovedFolder" --apply

This script NEVER deletes original photo/video files from the source folder.
Stop GraphSieve before using --apply so SQLite, Qdrant and Kuzu are not in use.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path
from typing import Iterable

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
os.chdir(BACKEND_DIR)
sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import select, func  # noqa: E402
from app.db.database import SessionLocal  # noqa: E402
from app.db.models import (  # noqa: E402
    Catalog,
    MediaFile,
    Job,
    HashJob,
    ProcessingStageRecord,
    VisualEmbeddingJob,
    NudeDetectionJob,
    FaceRegion,
    GroupFile,
    MediaEvent,
    Event,
)
from app.core.config import settings, resolve_data_path  # noqa: E402
from app.services.stores import VectorStore, GraphStore  # noqa: E402


def normalized_path(value: str | Path) -> str:
    absolute = os.path.normcase(os.path.abspath(os.path.expanduser(str(value))))
    drive, tail = os.path.splitdrive(absolute)
    if drive and tail in ("\\", "/"):
        return drive + os.sep
    if not drive and absolute == os.path.abspath(os.sep):
        return absolute
    return absolute.rstrip("\\/")


def is_filesystem_root(value: str) -> bool:
    path = Path(value)
    try:
        anchor = path.anchor
        return bool(anchor) and normalized_path(value) == normalized_path(anchor)
    except Exception:
        return False


def is_under(path_value: str, root_value: str) -> bool:
    path_norm = normalized_path(path_value)
    root_norm = normalized_path(root_value)
    return path_norm == root_norm or path_norm.startswith(root_norm + os.sep)


def batched(values: list[int], size: int = 400) -> Iterable[list[int]]:
    for start in range(0, len(values), size):
        yield values[start:start + size]


def find_targets(root: str):
    with SessionLocal() as db:
        rows = db.scalars(select(MediaFile).order_by(MediaFile.id)).all()
        candidates = [row for row in rows if is_under(row.path, root)]
        other_catalogs = db.scalars(
            select(Catalog).where(func.lower(Catalog.path) != normalized_path(root).lower())
        ).all()

        delete_rows = []
        shared_rows = []
        for media in candidates:
            if any(is_under(media.path, item.path) for item in other_catalogs):
                shared_rows.append(media)
            else:
                delete_rows.append(media)

        ids = [int(item.id) for item in delete_rows]
        job_count = hash_count = stage_count = face_count = group_count = event_link_count = 0
        for batch in batched(ids):
            job_count += int(db.scalar(select(func.count(Job.id)).where(Job.file_id.in_(batch))) or 0)
            hash_count += int(db.scalar(select(func.count(HashJob.id)).where(HashJob.file_id.in_(batch))) or 0)
            stage_count += int(db.scalar(select(func.count(ProcessingStageRecord.id)).where(ProcessingStageRecord.file_id.in_(batch))) or 0)
            face_count += int(db.scalar(select(func.count(FaceRegion.id)).where(FaceRegion.file_id.in_(batch))) or 0)
            group_count += int(db.scalar(select(func.count(GroupFile.id)).where(GroupFile.file_id.in_(batch))) or 0)
            event_link_count += int(db.scalar(select(func.count(MediaEvent.id)).where(MediaEvent.file_id.in_(batch))) or 0)

        existing_catalog = db.scalar(select(Catalog).where(func.lower(Catalog.path) == normalized_path(root).lower()))
        bytes_total = sum(int(item.size or 0) for item in delete_rows)
        return {
            "rows": delete_rows,
            "shared_rows": shared_rows,
            "ids": ids,
            "bytes": bytes_total,
            "jobs": job_count,
            "hash_jobs": hash_count,
            "stage_records": stage_count,
            "faces": face_count,
            "group_links": group_count,
            "event_links": event_link_count,
            "catalog_id": int(existing_catalog.id) if existing_catalog else None,
            "catalog_name": existing_catalog.name if existing_catalog else None,
        }


def remove_derived_indexes(media_rows: list[MediaFile]) -> tuple[int, int, list[str]]:
    vectors = VectorStore()
    graph = GraphStore()
    vector_ready = vectors.connect()
    graph_ready = graph.connect()
    vector_errors = 0
    graph_errors = 0
    warnings: list[str] = []

    for media in media_rows:
        if vector_ready:
            try:
                vectors.delete(int(media.id))
            except Exception as exc:
                vector_errors += 1
                warnings.append(f"Qdrant file #{media.id}: {exc}")
        else:
            vector_errors += 1
            if len(warnings) < 10:
                warnings.append("Qdrant не подключился; удаление векторных точек не подтверждено.")

    if graph_ready:
        try:
            # Compare the complete graph against the current SQLite source of truth.
            # This also removes Kuzu leftovers when the catalog/media rows were
            # already deleted by an older cleanup run.
            with SessionLocal() as db:
                valid_media_ids = db.scalars(select(MediaFile.id)).all()
                valid_catalog_paths = db.scalars(select(Catalog.path)).all()
            graph.prune_orphaned(valid_media_ids, valid_catalog_paths)
        except Exception as exc:
            graph_errors = 1
            warnings.append(f"Очистка осиротевшего графа Kuzu не выполнена: {exc}")
    else:
        graph_errors = 1
        warnings.append("Kuzu не подключился; очистка осиротевших узлов графа не подтверждена.")

    return vector_errors, graph_errors, warnings


def apply_cleanup(root: str, preview: dict) -> dict:
    rows: list[MediaFile] = preview["rows"]
    ids: list[int] = preview["ids"]
    event_ids: set[int] = set()

    thumbnails_dir = resolve_data_path(settings.data_dir) / "thumbnails"
    frames_dir = resolve_data_path(settings.data_dir) / "frames"

    # Capture event IDs before unlinking media/event relationships.
    with SessionLocal() as db:
        for batch in batched(ids):
            event_ids.update(
                int(value) for value in db.scalars(
                    select(MediaEvent.event_id).where(MediaEvent.file_id.in_(batch))
                ).all()
            )

        for batch in batched(ids):
            db.query(ProcessingStageRecord).filter(ProcessingStageRecord.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(Job).filter(Job.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(HashJob).filter(HashJob.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(VisualEmbeddingJob).filter(VisualEmbeddingJob.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(NudeDetectionJob).filter(NudeDetectionJob.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(FaceRegion).filter(FaceRegion.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(GroupFile).filter(GroupFile.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(MediaEvent).filter(MediaEvent.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(MediaFile).filter(MediaFile.id.in_(batch)).delete(synchronize_session=False)

        deleted_events = 0
        for event_id in event_ids:
            if not db.scalar(select(MediaEvent.id).where(MediaEvent.event_id == event_id).limit(1)):
                event = db.get(Event, event_id)
                if event:
                    db.delete(event)
                    deleted_events += 1

        # The catalog row may already have been deleted in the UI.
        root_norm = normalized_path(root).lower()
        catalog = db.scalar(select(Catalog).where(func.lower(Catalog.path) == root_norm))
        if catalog:
            db.delete(catalog)
        db.commit()

    # Remove app-generated previews only. The originals are never unlinked.
    cache_errors = []
    for media in rows:
        try:
            if media.thumbnail:
                (thumbnails_dir / Path(media.thumbnail).name).unlink(missing_ok=True)
            (thumbnails_dir / f"{media.id}.jpg").unlink(missing_ok=True)
            shutil.rmtree(frames_dir / str(media.id), ignore_errors=True)
        except OSError as exc:
            cache_errors.append(f"{media.name}: {exc}")

    vector_errors, graph_errors, index_warnings = remove_derived_indexes(rows)
    return {
        "deleted_media": len(ids),
        "deleted_events": deleted_events,
        "vector_errors": vector_errors,
        "graph_errors": graph_errors,
        "cache_errors": len(cache_errors),
        "warnings": (index_warnings + cache_errors)[:20],
        "source_files_deleted": 0,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Clean GraphSieve derived data for one removed folder.")
    parser.add_argument("--root", required=True, help="Absolute path of the folder that was removed from GraphSieve.")
    parser.add_argument("--apply", action="store_true", help="Apply cleanup. Without this flag, only a preview is shown.")
    args = parser.parse_args()

    root = normalized_path(args.root)
    if not root or is_filesystem_root(root) or root == normalized_path(Path.home()):
        print("Refusing to clean a drive root, filesystem root, or home root.")
        return 2

    preview = find_targets(root)
    rows = preview["rows"]
    print("\nGraphSieve orphan cleanup")
    print(f"Folder: {root}")
    print(f"Indexed media rows to remove: {len(rows)}")
    print(f"Media rows shared with another catalog (preserved): {len(preview['shared_rows'])}")
    print(f"Original source size represented by removable rows: {preview['bytes']:,} bytes")
    print(f"AI jobs/errors: {preview['jobs']}")
    print(f"Hash jobs/errors: {preview['hash_jobs']}")
    print(f"Per-stage records: {preview['stage_records']}")
    print(f"Face regions: {preview['faces']}")
    print(f"Group links: {preview['group_links']}")
    print(f"Event links: {preview['event_links']}")
    print(f"Catalog row still present: {preview['catalog_id'] or 'no'}")
    print("\nSample media:")
    for item in rows[:12]:
        print(f"  #{item.id}  {item.path}")
    if len(rows) > 12:
        print(f"  ... and {len(rows) - 12} more")

    if not args.apply:
        print("\nDRY RUN ONLY. Nothing was changed.")
        print("Review the path and counts, then rerun with --apply to delete only derived data.")
        return 0

    print("\nWARNING: GraphSieve analysis, hash records, queue errors, and derived indexes will be removed.")
    print("Original photo/video files on the source disk will NOT be deleted.")
    confirmation = input(f"Type the exact folder path to confirm: ").strip()
    if normalized_path(confirmation) != root:
        print("Confirmation did not match. Nothing was changed.")
        return 2

    if not rows and not preview["catalog_id"]:
        print("No matching SQLite rows or catalog entry. The apply step will still reconcile Kuzu against the current library and remove orphaned graph nodes.")

    result = apply_cleanup(root, preview)
    print("\nCleanup finished.")
    print(f"Removed media rows: {result['deleted_media']}")
    print(f"Removed orphan events: {result['deleted_events']}")
    print(f"Original source files deleted: {result['source_files_deleted']}")
    print(f"Qdrant cleanup failures: {result['vector_errors']}")
    print(f"Graph cleanup failures: {result['graph_errors']}")
    print(f"Preview/cache cleanup failures: {result['cache_errors']}")
    for warning in result["warnings"]:
        print(f"WARNING: {warning}")
    print("Restart GraphSieve and refresh the library.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
