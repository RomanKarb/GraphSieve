# SPDX-License-Identifier: GPL-3.0-only
"""Database tuning, bounded maintenance and SQLite -> Kuzu reconciliation."""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from app.core.config import resolve_data_path, settings

logger = logging.getLogger(__name__)

DEFAULT_SETTINGS: dict[str, Any] = {
    "version": 1,
    "profile": "standard",
    "batch_size": 32,
    "sqlite_cache_mb": 64,
    "qdrant_int8": False,
    "search_mode": "hybrid",
    "score_threshold": 0.30,
    "weights": {"whisper": 1.5, "ocr": 1.0, "vision": 1.0, "graph": 0.9},
}

PRESETS = {
    "standard": {"batch_size": 32, "sqlite_cache_mb": 64, "qdrant_int8": False},
    "large": {"batch_size": 64, "sqlite_cache_mb": 128, "qdrant_int8": True},
}
BATCH_CHOICES = {16, 32, 64, 128}
CACHE_CHOICES = {32, 64, 128}
SEARCH_MODES = {"hybrid", "strict", "wide"}

_SETTINGS_LOCK = threading.RLock()
_GRAPH_LOCK = threading.RLock()
_GRAPH_RESYNC_STATE: dict[str, Any] = {
    "running": False, "processed": 0, "total": 0, "error": "", "finished_at": None,
}


def _settings_path() -> Path:
    return resolve_data_path(settings.data_dir) / "database_search_settings.json"


def normalize_database_settings(raw: Any = None) -> dict[str, Any]:
    """Validate persisted/user settings and preserve safe defaults for partial legacy files."""
    source = raw if isinstance(raw, dict) else {}
    profile = source.get("profile", DEFAULT_SETTINGS["profile"])
    if profile not in {"standard", "large", "custom"}:
        profile = "custom"

    result = {
        **DEFAULT_SETTINGS,
        "weights": dict(DEFAULT_SETTINGS["weights"]),
    }
    if profile in PRESETS:
        result.update(PRESETS[profile])
    else:
        try:
            batch = int(source.get("batch_size", result["batch_size"]))
            if batch in BATCH_CHOICES:
                result["batch_size"] = batch
        except (TypeError, ValueError):
            pass
        try:
            cache = int(source.get("sqlite_cache_mb", result["sqlite_cache_mb"]))
            if cache in CACHE_CHOICES:
                result["sqlite_cache_mb"] = cache
        except (TypeError, ValueError):
            pass
        if isinstance(source.get("qdrant_int8"), bool):
            result["qdrant_int8"] = source["qdrant_int8"]

    result["profile"] = profile
    mode = source.get("search_mode")
    if mode in SEARCH_MODES:
        result["search_mode"] = mode
    try:
        threshold = float(source.get("score_threshold", result["score_threshold"]))
        result["score_threshold"] = round(max(0.20, min(0.80, threshold)), 2)
    except (TypeError, ValueError):
        pass

    weights = source.get("weights")
    if isinstance(weights, dict):
        for key in ("whisper", "ocr", "vision", "graph"):
            try:
                value = float(weights.get(key, result["weights"][key]))
                result["weights"][key] = round(max(0.0, min(3.0, value)), 2)
            except (TypeError, ValueError):
                continue
    result["version"] = 1
    return result


def load_database_settings() -> dict[str, Any]:
    """Read settings on demand so SQLite connection hooks see the latest cache size."""
    path = _settings_path()
    with _SETTINGS_LOCK:
        try:
            raw = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("Cannot read database tuning settings; using defaults: %s", exc)
            raw = {}
        return normalize_database_settings(raw)


def save_database_settings(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Ожидается объект настроек базы данных.")
    path = _settings_path()
    with _SETTINGS_LOCK:
        current = load_database_settings()
        merged = {**current, **payload}
        if isinstance(current.get("weights"), dict) or isinstance(payload.get("weights"), dict):
            merged["weights"] = {**current["weights"], **(payload.get("weights") or {})}
        # Selecting a preset deliberately applies its database profile values.
        if payload.get("profile") in PRESETS:
            merged.update(PRESETS[payload["profile"]])
        elif any(key in payload for key in ("batch_size", "sqlite_cache_mb", "qdrant_int8")):
            merged["profile"] = "custom"
        normalized = normalize_database_settings(merged)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(normalized, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, path)
        return normalized


def sqlite_database_path() -> Path | None:
    url = str(settings.database_url or "")
    if not url.startswith("sqlite:///"):
        return None
    raw = url[len("sqlite:///"):].split("?", 1)[0]
    path = Path(raw)
    return path if path.is_absolute() else resolve_data_path(raw)


def _path_size(path: Path) -> int:
    try:
        if path.is_file():
            return path.stat().st_size
        if not path.is_dir():
            return 0
    except OSError:
        return 0
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def database_storage_stats() -> dict[str, Any]:
    data_dir = resolve_data_path(settings.data_dir)
    sqlite_path = sqlite_database_path()
    sqlite_bytes = 0
    if sqlite_path:
        for path in (sqlite_path, Path(str(sqlite_path) + "-wal"), Path(str(sqlite_path) + "-shm")):
            try:
                sqlite_bytes += path.stat().st_size
            except OSError:
                pass

    qdrant_path = resolve_data_path(settings.qdrant_local_path) if settings.qdrant_local else None
    qdrant_bytes = _path_size(qdrant_path) if qdrant_path else None

    try:
        from app.workers.processor import processor
        qdrant_mode = processor.vectors.mode
        graph_path = Path(processor.graph.database_path) if processor.graph.database_path else resolve_data_path(settings.kuzu_path)
    except Exception:
        qdrant_mode = "unknown"
        graph_path = resolve_data_path(settings.kuzu_path)
    if graph_path.is_dir():
        graph_bytes = _path_size(graph_path)
    else:
        graph_bytes = _path_size(graph_path)
        # Kuzu 0.11 may have moved a legacy directory to a sibling *.kuzu file.
        if graph_bytes == 0 and graph_path.suffix != ".kuzu":
            graph_bytes = _path_size(graph_path.with_name(graph_path.name + ".kuzu"))

    thumbnail_bytes = _path_size(data_dir / "thumbnails")
    return {
        "sqlite": {"bytes": sqlite_bytes, "path": str(sqlite_path) if sqlite_path else None},
        "qdrant": {"bytes": qdrant_bytes, "path": str(qdrant_path) if qdrant_path else None, "remote": not bool(settings.qdrant_local), "mode": qdrant_mode},
        "kuzu": {"bytes": graph_bytes, "path": str(graph_path)},
        "thumbnails": {"bytes": thumbnail_bytes, "path": str(data_dir / "thumbnails")},
    }


def optimize_database_storage() -> dict[str, Any]:
    """Run explicit, bounded maintenance. VACUUM is intentionally user-triggered."""
    operations: list[str] = []
    sqlite_path = sqlite_database_path()
    if sqlite_path and sqlite_path.exists():
        connection = sqlite3.connect(str(sqlite_path), timeout=60)
        try:
            connection.execute("PRAGMA busy_timeout=60000")
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            connection.execute("PRAGMA optimize")
            connection.execute("VACUUM")
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            operations.append("SQLite: PRAGMA optimize + VACUUM + WAL checkpoint")
        finally:
            connection.close()

    from app.workers.processor import processor
    if processor.vectors.client:
        processor.vectors.flush()
        processor.vectors.apply_collection_settings()
        operations.append("Qdrant: pending upserts flushed; payload indexes and collection settings verified")

    graph = processor.graph
    if graph.conn:
        try:
            graph.conn.execute("CHECKPOINT")
            operations.append("Kùzu: checkpoint")
        except Exception as exc:
            logger.info("Kùzu checkpoint is not available in this runtime: %s", exc)

    return {"ok": True, "operations": operations, "storage": database_storage_stats()}


def graph_resync_status() -> dict[str, Any]:
    with _GRAPH_LOCK:
        return dict(_GRAPH_RESYNC_STATE)


def mark_graph_resync_queued() -> bool:
    """Publish the queued state before the background task begins executing."""
    with _GRAPH_LOCK:
        if _GRAPH_RESYNC_STATE.get("running"):
            return False
        _GRAPH_RESYNC_STATE.update({
            "running": True, "processed": 0, "total": 0, "error": "",
            "started_at": datetime.utcnow().isoformat(), "finished_at": None,
        })
        return True


def _json_list(value: Any) -> list:
    try:
        parsed = json.loads(value or "[]")
        return parsed if isinstance(parsed, list) else []
    except (TypeError, ValueError):
        return []


def _catalog_for_path(path: str, catalogs: list) -> tuple[str, str]:
    candidate = os.path.normcase(os.path.abspath(path))
    best = None
    best_length = -1
    for catalog in catalogs:
        root = os.path.normcase(os.path.abspath(str(catalog.path or "")))
        if not root:
            continue
        try:
            if os.path.commonpath((candidate, root)) == root and len(root) > best_length:
                best = catalog
                best_length = len(root)
        except (OSError, ValueError):
            continue
    return (best.name, best.path) if best else ("", "")


def rebuild_graph_from_sqlite() -> dict[str, Any]:
    """Rebuild graph entities and edges from authoritative SQLite rows in bounded batches."""
    from sqlalchemy import func, select
    from app.db.database import SessionLocal
    from app.db.models import (
        Catalog, Event, FaceProfile, FaceRegion, Group, GroupFile, MediaEvent,
        MediaFile, TranscriptSegment,
    )
    from app.workers.processor import processor

    graph = processor.graph
    if not graph.conn and not graph.connect():
        raise RuntimeError(f"Kùzu недоступна: {graph.error or 'ошибка подключения'}")

    config = load_database_settings()
    batch_size = int(config["batch_size"])
    with SessionLocal() as db:
        # Disabled catalogs still own indexed media and graph edges; include all
        # configured roots so a rebuild never drops their catalog relationships.
        catalogs = db.scalars(select(Catalog).order_by(Catalog.path)).all()
        total = int(db.scalar(select(func.count(MediaFile.id)).where(MediaFile.is_missing.is_(False))) or 0)
        valid_ids = db.scalars(select(MediaFile.id).where(MediaFile.is_missing.is_(False))).all()
        valid_catalog_paths = [item.path for item in catalogs]

    with _GRAPH_LOCK:
        _GRAPH_RESYNC_STATE.update({
            "running": True, "processed": 0, "total": total, "error": "",
            "started_at": datetime.utcnow().isoformat(), "finished_at": None,
        })

    cursor = 0
    while True:
        with SessionLocal() as db:
            rows = db.scalars(
                select(MediaFile)
                .where(MediaFile.id > cursor, MediaFile.is_missing.is_(False))
                .order_by(MediaFile.id.asc())
                .limit(batch_size)
            ).all()
            if not rows:
                break
            ids = [int(item.id) for item in rows]
            face_map: dict[int, list] = {}
            for file_id, profile_id, name in db.execute(
                select(FaceRegion.file_id, FaceProfile.id, FaceProfile.name)
                .join(FaceProfile, FaceProfile.id == FaceRegion.profile_id)
                .where(FaceRegion.file_id.in_(ids), FaceRegion.profile_id.is_not(None), FaceProfile.name != "")
            ).all():
                face_map.setdefault(int(file_id), []).append({"id": str(profile_id), "name": name})

            group_map: dict[int, list] = {}
            group_rows = db.execute(
                select(GroupFile.file_id, Group.id, Group.name, Group.kind)
                .join(Group, Group.id == GroupFile.group_id)
                .where(GroupFile.file_id.in_(ids))
            ).all()
            for file_id, group_id, name, kind in group_rows:
                group_map.setdefault(int(file_id), []).append({"id": str(group_id), "name": name, "kind": kind})

            event_map: dict[int, tuple] = {}
            for file_id, event_id, name, date_start in db.execute(
                select(MediaEvent.file_id, Event.id, Event.name, Event.date_start)
                .join(Event, Event.id == MediaEvent.event_id)
                .where(MediaEvent.file_id.in_(ids))
            ).all():
                event_map.setdefault(int(file_id), (event_id, name, date_start))

            segment_map: dict[int, list] = {}
            for segment in db.scalars(
                select(TranscriptSegment).where(TranscriptSegment.media_id.in_(ids))
                .order_by(TranscriptSegment.media_id, TranscriptSegment.start_seconds)
            ).all():
                segment_map.setdefault(int(segment.media_id), []).append({
                    "id": segment.id, "start_seconds": segment.start_seconds,
                    "end_seconds": segment.end_seconds, "text": segment.text,
                    "speaker": segment.speaker,
                })

            # Rows are detached only after their scalar metadata has been copied into this batch.
            batch_rows = list(rows)
            catalog_lookup = catalogs

        with graph.transaction():
            for media in batch_rows:
                media_id = int(media.id)
                catalog_name, catalog_path = _catalog_for_path(media.path, catalog_lookup)
                taken_at = media.taken_at.strftime("%Y-%m-%d") if media.taken_at else ""
                event = event_map.get(media_id)
                event_id, event_name, event_date = event if event else (None, "", "")
                if event_date is not None and hasattr(event_date, "isoformat"):
                    event_date = event_date.isoformat()
                tags = _json_list(media.tags)
                objects = _json_list(media.objects)
                graph.add_media(
                    str(media_id), media.path, media.name, media.description or "",
                    catalog_name, catalog_path, tags,
                    event_id=event_id, event_name=event_name or "", event_date=event_date or "",
                    objects=objects, taken_at=taken_at, gps_lat=media.gps_lat, gps_lon=media.gps_lon,
                )
                groups = group_map.get(media_id, [])
                for group in groups:
                    graph.add_group_link(str(media_id), group["id"], group["name"])
                location = {
                    "country": media.location_country or "", "region": media.location_region or "",
                    "city": media.location_city or "", "label": media.location_label or "",
                    "lat": media.gps_lat, "lon": media.gps_lon,
                }
                folder_path = str(Path(media.path).parent)
                graph.add_multimodal_context(
                    str(media_id),
                    people=face_map.get(media_id, []),
                    location=location,
                    folder={"path": folder_path, "name": Path(folder_path).name},
                    groups=groups,
                    media_type=media.ai_media_type or media.media_type or "",
                    transcript_segments=segment_map.get(media_id, [])[:200],
                )
                if media.media_type == "audio":
                    graph.add_audio_context(
                        str(media_id), artist=media.audio_artist or "",
                        genre=media.audio_genre or "", mood=media.audio_mood or "",
                    )

        cursor = int(batch_rows[-1].id)
        with _GRAPH_LOCK:
            _GRAPH_RESYNC_STATE["processed"] = min(total, int(_GRAPH_RESYNC_STATE["processed"]) + len(batch_rows))

    graph.prune_orphaned(valid_ids, valid_catalog_paths)
    result = {"ok": True, "processed": total, "batch_size": batch_size}
    with _GRAPH_LOCK:
        _GRAPH_RESYNC_STATE.update({
            "running": False, "processed": total, "total": total,
            "error": "", "finished_at": datetime.utcnow().isoformat(), "result": result,
        })
    return result


def rebuild_graph_background() -> None:
    try:
        rebuild_graph_from_sqlite()
    except Exception as exc:
        logger.exception("SQLite -> Kùzu graph rebuild failed")
        with _GRAPH_LOCK:
            _GRAPH_RESYNC_STATE.update({
                "running": False, "error": str(exc)[:1000],
                "finished_at": datetime.utcnow().isoformat(),
            })
