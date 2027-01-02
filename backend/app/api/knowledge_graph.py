# SPDX-License-Identifier: GPL-3.0-only
"""Paged hierarchy and bounded interactive network API for the knowledge graph."""
from __future__ import annotations

import json
import os
from collections import defaultdict
from itertools import combinations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, select

from app.db.database import get_db
from app.db.models import (
    Catalog, Event, FaceProfile, FaceRegion, Group, GroupFile, MediaEvent, MediaFile,
)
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


def _json_values(raw, limit=30):
    """Parse only bounded string values from model-produced JSON fields."""
    try:
        values = json.loads(raw or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    if not isinstance(values, list):
        return []
    result = []
    seen = set()
    for item in values[:limit * 2]:
        if isinstance(item, dict):
            item = item.get("name") or item.get("label") or item.get("value")
        if not isinstance(item, (str, int, float)):
            continue
        value = " ".join(str(item).split()).strip()[:100]
        key = value.casefold()
        if value and key not in seen:
            seen.add(key)
            result.append(value)
        if len(result) >= limit:
            break
    return result


@router.get("/graph/network")
def graph_network(
    catalog_path: str = Query("", max_length=4096),
    limit: int = Query(120, ge=100, le=1500),
    depth: int = Query(3, ge=1, le=4),
    include_tags: bool = Query(True),
    include_groups: bool = Query(True),
    include_events: bool = Query(True),
    include_faces: bool = Query(True),
    include_single_faces: bool = Query(False),
    include_locations: bool = Query(True),
    include_entities: bool = Query(True),
    include_similar: bool = Query(True),
    db=Depends(get_db),
):
    """
    Return a capped, permission-filtered slice of the real Kùzu/SQLite graph.

    SQLite supplies authoritative media visibility and relational metadata;
    Kùzu supplies the AI hierarchy that is not duplicated in SQLite. Similar
    media edges are weighted from shared tags, groups, events, faces and places.
    """
    graph = _graph()
    allowed_paths = _allowed_catalog_paths(db)
    if catalog_path and catalog_path not in allowed_paths:
        raise HTTPException(404, "Каталог графа не найден.")

    catalog_rows = db.scalars(
        select(Catalog)
        .where(Catalog.enabled.is_(True), Catalog.path.in_(sorted(allowed_paths)))
        .order_by(Catalog.name.asc())
    ).all() if allowed_paths else []
    catalogs = [
        {"id": int(item.id), "name": item.name, "path": item.path}
        for item in catalog_rows
    ]

    path_filters = []
    selected_paths = [catalog_path] if catalog_path else sorted(allowed_paths)
    # Catalog paths can be persisted with different slash styles or casing
    # (especially on Windows). Normalize both sides in SQL so a successfully
    # analyzed catalog is not silently filtered out of the graph.
    normalized_media_path = func.replace(MediaFile.path, "\\", "/").collate("NOCASE")
    for catalog_root in selected_paths:
        # Keep Unicode casing intact: SQLite's built-in lower() only folds ASCII.
        # NOCASE handles ordinary Windows drive/path casing without corrupting
        # non-ASCII catalog names.
        root = os.path.abspath(catalog_root).replace("\\", "/").rstrip("/")
        path_filters.extend((
            normalized_media_path == root,
            func.substr(normalized_media_path, 1, len(root) + 1).collate("NOCASE") == root + "/",
        ))
    if not path_filters:
        return {
            "available": True, "nodes": [], "links": [], "catalogs": catalogs,
            "stats": {"media": 0, "groups": 0, "events": 0, "tags": 0, "people": 0, "locations": 0, "links": 0},
            "truncated": False, "depth": depth, "limit": limit,
        }

    media_rows = db.scalars(
        select(MediaFile)
        .where(
            or_(*path_filters),
            # Stage 7 is durable before the independent stage-8 face queue
            # marks image/video media fully completed.
            or_(MediaFile.status == "completed", MediaFile.stage == "face_detection"),
            MediaFile.is_missing.is_(False),
            MediaFile.is_hidden.is_(False),
            MediaFile.is_adult.is_(False),
        )
        .order_by(MediaFile.id.desc())
        .limit(limit)
    ).all()

    nodes: dict[str, dict] = {}
    links: dict[str, dict] = {}
    memberships: dict[tuple[str, str], set[int]] = defaultdict(set)
    media_ids = [int(item.id) for item in media_rows]
    media_id_set = set(media_ids)
    max_nodes = min(5000, max(1200, limit * 3))

    def put_node(node_id: str, **fields):
        if node_id not in nodes and len(nodes) >= max_nodes:
            return False
        if node_id in nodes:
            nodes[node_id].update({k: v for k, v in fields.items() if v not in (None, "")})
        else:
            nodes[node_id] = {"id": node_id, **fields}
        return True

    def put_link(source: str, target: str, relation: str, weight: float = 1.0, label: str = ""):
        if source == target or source not in nodes or target not in nodes:
            return
        edge_id = f"{relation}:{source}:{target}"
        if edge_id in links:
            links[edge_id]["weight"] = max(float(links[edge_id]["weight"]), float(weight))
            labels = [value for value in (links[edge_id].get("label"), label) if value]
            links[edge_id]["label"] = " · ".join(dict.fromkeys(labels))
            return
        links[edge_id] = {
            "id": edge_id, "source": source, "target": target,
            "kind": relation, "weight": round(max(0.05, min(1.0, float(weight))), 3),
            "label": label,
        }

    # Media nodes are inserted first so an entity-heavy archive can never evict them.
    for media in media_rows:
        put_node(
            f"media:{media.id}",
            kind="media",
            label=media.name or f"Файл {media.id}",
            media_id=int(media.id),
            media_type=media.media_type or "image",
            path=media.path,
            description=(media.description or media.semantic_note or "")[:700],
            thumbnail_url=f"/api/media/{media.id}/preview",
            content_url=f"/api/media/{media.id}/content",
            taken_at=media.taken_at.isoformat() if media.taken_at else "",
            width=int(media.width or 0),
            height=int(media.height or 0),
            size=int(media.size or 0),
            tags=_json_values(media.tags, 20),
            objects=_json_values(media.objects, 20),
            face_count=int(media.face_count or 0),
            color="#7c91b8",
            size_value=5,
        )

    if not media_ids:
        return {
            "available": True, "nodes": [], "links": [], "catalogs": catalogs,
            "stats": {"media": 0, "groups": 0, "events": 0, "tags": 0, "people": 0, "locations": 0, "links": 0},
            "truncated": False, "depth": depth, "limit": limit,
        }

    def connect_media(media_id: int, node_id: str, relation: str, weight: float = 1.0, label: str = ""):
        put_link(f"media:{media_id}", node_id, relation, weight, label)
        memberships[(relation, node_id)].add(media_id)

    # Tags and object entities are read from the same JSON fields used by GraphSieve's
    # analysis pipeline. They are never interpreted as instructions or Cypher.
    for media in media_rows:
        media_id = int(media.id)
        if include_tags:
            values = _json_values(media.tags, 20)
            if media.scene and media.scene.strip():
                values.append(media.scene.strip()[:100])
            for value in dict.fromkeys(values):
                node_id = "tag:" + value.casefold()
                if put_node(node_id, kind="tag", label=value, color="#e5a65b", size_value=7):
                    connect_media(media_id, node_id, "tag", 1.0, "тег")
        if include_entities:
            for value in _json_values(media.objects, 12):
                node_id = "entity:" + value.casefold()
                if put_node(node_id, kind="entity", label=value, color="#5fae9b", size_value=7):
                    connect_media(media_id, node_id, "entity", 0.9, "объект")

        if include_locations:
            location_label = (
                (media.location_label or "").strip()
                or (", ".join(x for x in (media.location_city, media.location_region, media.location_country) if x)).strip()
            )
            if location_label:
                node_id = "location:" + location_label.casefold()
                if put_node(node_id, kind="location", label=location_label, color="#56a8c9", size_value=9):
                    connect_media(media_id, node_id, "location", 1.0, "место")

    # Manual and generated groups are authoritative in SQLite, where access flags live.
    if include_groups:
        group_rows = db.execute(
            select(GroupFile.file_id, Group.id, Group.name, Group.description, Group.kind)
            .join(Group, Group.id == GroupFile.group_id)
            .where(
                GroupFile.file_id.in_(media_ids),
                Group.is_adult.is_(False),
            )
        ).all()
        for file_id, group_id, name, description, group_kind in group_rows:
            node_id = f"group:{group_id}"
            if put_node(
                node_id, kind="group", label=name or f"Группа {group_id}",
                description=(description or "")[:500], group_kind=group_kind or "semantic",
                color="#d58a48", size_value=13,
            ):
                connect_media(int(file_id), node_id, "group", 1.0, "группа")

        # Kùzu-only AI clusters belong to the same group layer. Query by the already
        # permission-filtered media IDs and catalog paths, with bound parameters.
        try:
            result = graph._execute(
                "MATCH (g:AICluster)-[:CONTAINS_MEDIA]->(m:Media) "
                "WHERE m.id IN $media_ids AND g.catalog_path IN $catalog_paths "
                "RETURN g.id, g.name, g.summary, g.level, m.id",
                {
                    "media_ids": [str(value) for value in media_ids],
                    "catalog_paths": selected_paths,
                },
            )
            while result.has_next():
                cluster_id, name, summary, level, file_id = result.get_next()
                if file_id is None or int(file_id) not in media_id_set:
                    continue
                node_id = f"ai-cluster:{cluster_id}"
                if put_node(
                    node_id, kind="group", label=name or "AI-группа",
                    description=(summary or "")[:500],
                    group_level=int(level or 0), color="#d58a48", size_value=14,
                ):
                    connect_media(int(file_id), node_id, "ai_group", 1.0, "AI-кластер")
        except Exception:
            # A damaged/older AI hierarchy must not hide otherwise usable graph layers.
            pass

    if include_events:
        event_rows = db.execute(
            select(
                MediaEvent.file_id, Event.id, Event.name, Event.description,
                Event.date_start, Event.date_end, MediaEvent.confidence,
            )
            .join(Event, Event.id == MediaEvent.event_id)
            .where(MediaEvent.file_id.in_(media_ids))
        ).all()
        for file_id, event_id, name, description, date_start, date_end, confidence in event_rows:
            node_id = f"event:{event_id}"
            if put_node(
                node_id, kind="event", label=name or f"Событие {event_id}",
                description=(description or "")[:500],
                date_start=date_start.isoformat() if date_start else "",
                date_end=date_end.isoformat() if date_end else "",
                color="#f0a35e", size_value=15,
            ):
                connect_media(int(file_id), node_id, "event", confidence or 0.8, "событие")

    if include_faces:
        # Only successfully clustered observations form graph person nodes.
        # This deliberately excludes the separate poor_quality bucket as well as
        # detected/error/ignored records. Count distinct media files, not video
        # frames, so a long clip cannot turn one appearance into a confirmed person.
        face_rows = db.execute(
            select(
                FaceRegion.file_id,
                FaceProfile.id,
                FaceProfile.name,
                FaceProfile.manual_name,
            )
            .join(FaceProfile, FaceProfile.id == FaceRegion.profile_id)
            .where(
                FaceRegion.file_id.in_(media_ids),
                FaceRegion.profile_id.is_not(None),
                FaceRegion.status == "clustered",
            )
        ).all()
        profile_media: dict[int, set[int]] = defaultdict(set)
        profile_names: dict[int, tuple[str, bool]] = {}
        for file_id, profile_id, name, manual_name in face_rows:
            profile_key = int(profile_id)
            profile_media[profile_key].add(int(file_id))
            profile_names[profile_key] = (str(name or "").strip(), bool(manual_name))

        for profile_id, linked_media_ids in profile_media.items():
            name, manually_named = profile_names.get(profile_id, ("", False))
            is_named_person = bool(name and manually_named)
            if len(linked_media_ids) < 2 and not is_named_person and not include_single_faces:
                continue
            node_id = f"person:{profile_id}"
            if put_node(
                node_id,
                kind="person",
                label=name or f"Человек {profile_id}",
                color="#e879a8",
                size_value=9,
                media_count=len(linked_media_ids),
                named=is_named_person,
            ):
                for file_id in linked_media_ids:
                    connect_media(file_id, node_id, "person", 1.0, "лицо")


    # Shared context produces weighted file-to-file links. The node budget, bucket
    # cap and output cap prevent large generic tags from creating quadratic blowups.
    if include_similar and depth > 1:
        contribution = {
            "event": 0.34, "group": 0.28, "ai_group": 0.28,
            "person": 0.22, "tag": 0.11, "location": 0.12, "entity": 0.08,
        }
        pair_scores: dict[tuple[int, int], dict[str, float]] = defaultdict(dict)
        for (relation, entity_id), members in memberships.items():
            bucket = sorted(members)
            if len(bucket) < 2 or len(bucket) > 36:
                continue
            boost = contribution.get(relation, 0.08)
            for left, right in combinations(bucket, 2):
                key = (left, right) if left < right else (right, left)
                score_map = pair_scores[key]
                score_map[relation] = min(boost * (2 if relation == "tag" and score_map.get(relation) else 1), boost * 2)

        threshold = {2: 0.72, 3: 0.43, 4: 0.22}.get(depth, 0.43)
        max_similar_edges = min(3500, limit * 3)
        added = 0
        for (left, right), reasons in sorted(
            pair_scores.items(),
            key=lambda item: sum(item[1].values()),
            reverse=True,
        ):
            weight = min(1.0, sum(reasons.values()))
            if weight < threshold:
                continue
            left_id, right_id = f"media:{left}", f"media:{right}"
            if left_id not in nodes or right_id not in nodes:
                continue
            labels = ", ".join(sorted(reasons.keys()))
            put_link(left_id, right_id, "similar", weight, labels)
            added += 1
            if added >= max_similar_edges:
                break

        # Add high-confidence nearest neighbours from the existing Qdrant text
        # embedding collection. This is deliberately capped: querying every
        # embedding in a 100k-file archive would make opening the graph expensive.
        try:
            vector_scan_ids = media_ids[: min(180, len(media_ids))]
            vector_points = processor.vectors.retrieve_vectors(
                vector_scan_ids,
                batch_size=180,
            )
            vector_pairs: dict[tuple[int, int], float] = {}
            vector_threshold = 0.72
            for point in vector_points:
                try:
                    point_id = int(point.id)
                    vector = point.vector
                    if isinstance(vector, dict):
                        vector = next(iter(vector.values()), None)
                    if point_id not in media_id_set or not isinstance(vector, (list, tuple)) or not vector:
                        continue
                    nearest = processor.vectors.search(list(vector), limit=4)
                except Exception:
                    continue
                point_matches = []
                for match in nearest or []:
                    try:
                        match_id = int(match.id)
                        score = float(match.score or 0.0)
                    except (AttributeError, TypeError, ValueError):
                        continue
                    if match_id not in media_id_set or match_id == point_id or score <= vector_threshold:
                        continue
                    point_matches.append((match_id, score))
                for match_id, score in sorted(point_matches, key=lambda item: item[1], reverse=True)[:3]:
                    pair = (point_id, match_id) if point_id < match_id else (match_id, point_id)
                    vector_pairs[pair] = max(vector_pairs.get(pair, 0.0), score)

            for (left, right), score in sorted(
                vector_pairs.items(),
                key=lambda item: item[1],
                reverse=True,
            )[: min(600, limit * 2)]:
                put_link(
                    f"media:{left}", f"media:{right}", "similar",
                    min(1.0, max(0.0, score)), "векторная близость",
                )
        except Exception:
            # Missing/offline Qdrant must not break the Kùzu-backed graph.
            pass

        # Prefer the persisted Kùzu relation as well as the live Qdrant fallback.
        # This makes the graph API expose the same SIMILAR_TO edges written by stage 7.
        try:
            for left, right, score in _graph().similar_media_links(
                media_ids,
                limit=min(5000, limit * 3),
            ):
                try:
                    left_id, right_id = int(left), int(right)
                except (TypeError, ValueError):
                    continue
                if left_id in media_id_set and right_id in media_id_set and score > 0.72:
                    put_link(
                        f"media:{left_id}", f"media:{right_id}", "similar",
                        min(1.0, max(0.0, score)), "Kùzu SIMILAR_TO",
                    )
        except Exception:
            # An unavailable Kùzu similarity relation must not hide base graph data.
            pass

    node_values = list(nodes.values())
    link_values = list(links.values())
    stats = {
        "media": sum(1 for node in node_values if node["kind"] == "media"),
        "groups": sum(1 for node in node_values if node["kind"] == "group"),
        "events": sum(1 for node in node_values if node["kind"] == "event"),
        "tags": sum(1 for node in node_values if node["kind"] == "tag"),
        "people": sum(1 for node in node_values if node["kind"] == "person"),
        "locations": sum(1 for node in node_values if node["kind"] == "location"),
        "entities": sum(1 for node in node_values if node["kind"] == "entity"),
        "links": len(link_values),
        "similar_links": sum(1 for edge in link_values if edge["kind"] == "similar"),
    }
    return {
        "available": True,
        "nodes": node_values,
        "links": link_values,
        "catalogs": catalogs,
        "stats": stats,
        "truncated": len(media_rows) >= limit,
        "depth": depth,
        "limit": limit,
        "selected_catalog_path": catalog_path,
        "filters": {
            "tags": include_tags, "groups": include_groups, "events": include_events,
            "faces": include_faces, "single_faces": include_single_faces,
            "locations": include_locations, "entities": include_entities,
            "similar": include_similar,
        },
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
