# SPDX-License-Identifier: GPL-3.0-only
"""Paged API for the hierarchical AI knowledge graph."""
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select

from app.db.database import get_db
from app.db.models import Catalog, MediaFile
from app.security.auth import require_user, require_admin
from app.services.content_access import _has_adult_marker
from app.services.graph_intelligence import graph_intelligence
from app.workers.processor import processor

router = APIRouter(prefix="/api", dependencies=[Depends(require_user)])


def _graph():
    graph = processor.graph
    if not graph.conn and not graph.connect():
        raise HTTPException(503, f"Kuzu недоступна: {graph.error}")
    return graph


def _allowed_catalog_paths(db):
    catalogs = db.scalars(select(Catalog).where(Catalog.enabled.is_(True))).all()
    return {
        item.path for item in catalogs
        if not _has_adult_marker(item.path, item.name)
    }


@router.get("/graph/hierarchy")
def graph_hierarchy(
    parent_id: str = Query("", max_length=128),
    offset: int = Query(0, ge=0),
    limit: int = Query(48, ge=1, le=100),
    db=Depends(get_db),
):
    graph = _graph()
    allowed_paths = _allowed_catalog_paths(db)
    parent = None
    if parent_id:
        row = graph.ai_cluster(parent_id)
        if not row:
            raise HTTPException(404, "Узел графа не найден.")
        parent = {
            "id": row[0], "name": row[1], "summary": row[2],
            "level": int(row[3] or 0), "parent_id": row[4],
            "catalog_path": row[5],
        }
        if parent["catalog_path"] not in allowed_paths:
            raise HTTPException(404, "Узел графа не найден.")

    children_all = graph.ai_cluster_children(
        parent_id, limit=limit, offset=offset,
        catalog_paths=allowed_paths,
    )
    children = []
    for item in children_all:
        if item["catalog_path"] not in allowed_paths:
            continue
        children.append({
            **item,
            "type": "group",
        })

    raw_files = graph.ai_cluster_media(parent_id, limit=limit, offset=offset) if parent_id else []
    ids = []
    for item in raw_files:
        try:
            ids.append(int(item["id"]))
        except (TypeError, ValueError):
            continue
    allowed_media = {}
    if ids:
        rows = db.scalars(select(MediaFile).where(
            MediaFile.id.in_(ids),
            MediaFile.is_adult.is_(False),
            MediaFile.is_hidden.is_(False),
            MediaFile.is_missing.is_(False),
        )).all()
        allowed_media = {int(row.id): row for row in rows}
    files = []
    for item in raw_files:
        try:
            media_id = int(item["id"])
        except (TypeError, ValueError):
            continue
        media = allowed_media.get(media_id)
        if not media:
            continue
        files.append({
            "id": media_id,
            "name": media.name,
            "path": media.path,
            "media_type": media.media_type,
            "description": (media.description or "")[:240],
            "thumbnail": media.thumbnail or "",
        })

    child_count = graph.ai_cluster_child_count(parent_id, catalog_paths=allowed_paths)
    file_count = graph.ai_cluster_media_count(parent_id) if parent_id else 0
    overview = {
        "media_nodes": graph.ai_media_count(allowed_paths),
        "ai_cluster_nodes": graph.ai_cluster_count(allowed_paths),
    }
    return {
        "available": True,
        "parent": parent,
        "children": children,
        "files": files,
        "offset": offset,
        "limit": limit,
        "total_children": child_count,
        "total_files": file_count,
        "has_more_children": offset + len(children_all) < child_count,
        "has_more_files": offset + len(raw_files) < file_count,
        "overview": {
            "media_nodes": overview.get("media_nodes", 0),
            "ai_groups": overview.get("ai_cluster_nodes", 0),
        },
        "build": graph_intelligence.status(),
    }


@router.get("/graph/build/status")
def graph_build_status():
    return graph_intelligence.status()


@router.post("/graph/build", dependencies=[Depends(require_admin)])
async def start_graph_build(payload: dict | None = None):
    data = payload or {}
    resume = bool(data.get("resume", False))
    incremental = bool(data.get("incremental", False))
    return await graph_intelligence.start(resume=resume, incremental=incremental)


@router.post("/graph/build/stop", dependencies=[Depends(require_admin)])
async def stop_graph_build():
    return graph_intelligence.stop()


@router.post("/graph/cleanup/legacy", dependencies=[Depends(require_admin)])
def cleanup_legacy_flat_graph():
    if graph_intelligence.status().get("active"):
        raise HTTPException(409, "Сначала останови AI-построение графа, затем запускай очистку старых узлов.")
    graph = _graph()
    try:
        result = graph.clear_legacy_flat_graph()
    except Exception as exc:
        raise HTTPException(500, f"Не удалось удалить старый плоский граф Kuzu: {exc}") from exc
    return {"ok": True, **result}


@router.post("/graph/cleanup", dependencies=[Depends(require_admin)])
def cleanup_graph_orphans(db=Depends(get_db)):
    if graph_intelligence.status().get("active"):
        raise HTTPException(409, "Сначала останови AI-построение графа, затем запускай очистку.")
    graph = _graph()
    media_ids = db.scalars(select(MediaFile.id)).all()
    catalog_paths = db.scalars(select(Catalog.path)).all()
    try:
        result = graph.prune_orphaned(media_ids, catalog_paths)
    except Exception as exc:
        raise HTTPException(500, f"Не удалось очистить осиротевшие узлы Kuzu: {exc}") from exc
    return {"ok": True, **result}
