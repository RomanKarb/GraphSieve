# SPDX-License-Identifier: GPL-3.0-only
"""GraphSieve MCP server.

The server delegates retrieval to the existing SQLite, Qdrant, SigLIP 2 and
KùzuDB services. Mutating and system tools are opt-in through MCP settings.
"""

from __future__ import annotations

import asyncio
import functools
import ipaddress
import json
import logging
import os
import shutil
import time
from collections import Counter, defaultdict
from datetime import date, datetime, time as datetime_time
from io import BytesIO
from pathlib import Path
from typing import Any, Callable

from mcp.server.fastmcp import FastMCP, Image as MCPImage
from PIL import Image as PILImage
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.core.config import resolve_data_path, settings
from app.db.database import SessionLocal
from app.db.models import (
    Catalog,
    Event,
    FaceProfile,
    FaceRegion,
    Group,
    GroupFile,
    Job,
    MediaEvent,
    MediaFile,
    MediaOCRBlock,
    TranscriptSegment,
)
from app.services.ai import OllamaService
from app.services.content_access import _has_adult_marker
from app.services.mcp_core import (
    KNOWN_TOOLS,
    TOOL_GROUPS,
    get_mcp_config,
    is_path_allowed,
    media_query,
    record_mcp_audit,
)
from app.workers.processor import processor

logger = logging.getLogger(__name__)

mcp = FastMCP(
    "GraphSieve",
    instructions=(
        "GraphSieve is a local-first personal photo/video archive. Start with "
        "get_library_stats and search_media. Use read_media_preview only to "
        "inspect a small set of selected results. Respect disabled tools, "
        "folder scope and the NSFW policy; never attempt to bypass them."
    ),
)


class MCPAccessDenied(PermissionError):
    """Raised when a GraphSieve MCP permission or folder boundary is violated."""


def _safe_json(value: Any, fallback: Any) -> Any:
    try:
        result = json.loads(value or "")
        return result
    except (TypeError, ValueError, json.JSONDecodeError):
        return fallback


def _tags(raw: Any) -> list[str]:
    value = _safe_json(raw, [])
    if isinstance(value, dict):
        value = value.get("tags", [])
    if not isinstance(value, list):
        return []
    output: list[str] = []
    seen: set[str] = set()
    for item in value:
        if isinstance(item, dict):
            item = item.get("name") or item.get("tag") or item.get("text") or ""
        label = str(item or "").strip()[:160]
        key = label.casefold()
        if label and key not in seen:
            seen.add(key)
            output.append(label)
    return output[:100]


def _parse_datetime(value: str | None, *, end_of_day: bool = False) -> datetime | None:
    if not value:
        return None
    raw = str(value).strip()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone().replace(tzinfo=None)
        return parsed
    except ValueError:
        try:
            parsed_date = date.fromisoformat(raw[:10])
            return datetime.combine(parsed_date, datetime_time.max if end_of_day else datetime_time.min)
        except ValueError as exc:
            raise ValueError(f"Некорректная дата: {value}") from exc


def _folder_root(db: Session, folder: str, config: dict[str, Any]) -> str:
    """Resolve a folder name or absolute path and verify it against MCP folder scope."""
    raw = str(folder or "").strip()
    if not raw:
        raise ValueError("Папка не может быть пустой.")
    catalog = db.scalar(
        select(Catalog).where(or_(Catalog.path == raw, Catalog.name == raw)).order_by(Catalog.id.desc())
    )
    candidate = catalog.path if catalog else raw
    path = Path(candidate).expanduser()
    if not path.is_absolute():
        raise ValueError("Укажи абсолютный путь или точное имя проиндексированного каталога.")
    resolved = str(path.resolve(strict=False))
    if not is_path_allowed(resolved, config):
        raise MCPAccessDenied("Access denied: the requested folder is outside allowed_folders.")
    return resolved


def _folder_clause(root: str):
    clean = root.rstrip("/\\")
    clauses = [MediaFile.path == clean]
    for separator in (os.sep, "/", "\\"):
        clauses.append(MediaFile.path.startswith(clean + separator))
    return or_(*clauses)


def _visible_media_ids(db: Session, ids: list[int], config: dict[str, Any]) -> list[int]:
    unique = sorted({int(value) for value in ids if str(value).isdigit()})
    if not unique:
        return []
    rows = db.scalars(media_query(config).where(MediaFile.id.in_(unique))).all()
    return [int(row.id) for row in rows]


def _require_visible_media(db: Session, media_id: int, config: dict[str, Any]) -> MediaFile:
    media = db.scalar(media_query(config).where(MediaFile.id == int(media_id)))
    if media is None:
        raise MCPAccessDenied(f"Media {media_id} is unavailable under the current MCP privacy and folder rules.")
    if not is_path_allowed(media.path, config):
        raise MCPAccessDenied(f"Access denied: media {media_id} is outside allowed_folders.")
    return media


def _snippet(media: MediaFile, query: str) -> tuple[str, str]:
    terms = [part for part in query.casefold().split() if len(part) > 1]
    sources = (
        ("OCR", str(media.ocr_text or "")),
        ("Whisper", str(media.transcript or "")),
        ("AI description", str(media.description or "")),
        ("Semantic note", str(media.semantic_note or "")),
    )
    for source, value in sources:
        folded = value.casefold()
        match_at = next((folded.find(term) for term in terms if folded.find(term) >= 0), -1)
        if match_at >= 0:
            start = max(0, match_at - 100)
            end = min(len(value), match_at + 220)
            prefix = "…" if start else ""
            suffix = "…" if end < len(value) else ""
            return source, prefix + value[start:end].strip() + suffix
    fallback = str(media.description or media.semantic_note or "")[:260]
    return ("AI description" if media.description else "Semantic note", fallback)


def _result_payload(media: MediaFile, score: float, query: str) -> dict[str, Any]:
    source, fragment = _snippet(media, query)
    return {
        "id": int(media.id),
        "path": media.path,
        "media_type": media.media_type,
        "description": media.description or "",
        "tags": _tags(media.tags),
        "matched_fragment": fragment,
        "match_source": source,
        "score": round(max(0.0, min(1.0, float(score))), 4),
    }



def _qdrant_privacy_filter(config: dict[str, Any]):
    """Create a server-side Qdrant filter for media marked NSFW in the canonical index payload."""
    if not config.get("hide_nsfw", True):
        return None
    from qdrant_client.models import FieldCondition, Filter, MatchValue

    return Filter(must=[FieldCondition(key="is_nsfw", match=MatchValue(value=False))])


def _embedding_value(point: Any) -> list[float] | None:
    vector = getattr(point, "vector", None)
    if isinstance(vector, dict):
        vector = vector.get("default") or next(iter(vector.values()), None)
    if not isinstance(vector, (list, tuple)) or not vector:
        return None
    try:
        return [float(item) for item in vector]
    except (TypeError, ValueError):
        return None


def mcp_guard(tool_name: str, is_write: bool = False):
    """Enforce global/tool/folder permissions and persist bounded invocation audit logs."""
    if tool_name not in KNOWN_TOOLS:
        raise ValueError(f"Unknown GraphSieve MCP tool: {tool_name}")

    def decorate(function: Callable):
        if asyncio.iscoroutinefunction(function):
            @functools.wraps(function)
            async def async_wrapper(*args, **kwargs):
                started = time.perf_counter()
                status = "error"
                arguments = dict(kwargs)
                try:
                    config = get_mcp_config()
                    if not config["mcp_enabled"]:
                        raise MCPAccessDenied("Access denied: MCP server is globally disabled in GraphSieve settings.")
                    if not config["tools_permissions"].get(tool_name, False):
                        raise MCPAccessDenied(f"Access denied: tool '{tool_name}' is disabled in GraphSieve MCP settings.")
                    if tool_name == "read_media_preview" and not config["allow_image_preview"]:
                        raise MCPAccessDenied("Access denied: tool 'read_media_preview' is disabled in GraphSieve MCP settings.")
                    _validate_tool_folders(tool_name, arguments, config)
                    result = await function(*args, **kwargs)
                    status = "allowed"
                    return result
                except MCPAccessDenied:
                    status = "denied"
                    raise
                except Exception:
                    status = "error"
                    raise
                finally:
                    elapsed = int((time.perf_counter() - started) * 1000)
                    record_mcp_audit(tool_name, arguments, status, elapsed)
            return async_wrapper

        @functools.wraps(function)
        def sync_wrapper(*args, **kwargs):
            started = time.perf_counter()
            status = "error"
            arguments = dict(kwargs)
            try:
                config = get_mcp_config()
                if not config["mcp_enabled"]:
                    raise MCPAccessDenied("Access denied: MCP server is globally disabled in GraphSieve settings.")
                if not config["tools_permissions"].get(tool_name, False):
                    raise MCPAccessDenied(f"Access denied: tool '{tool_name}' is disabled in GraphSieve MCP settings.")
                if tool_name == "read_media_preview" and not config["allow_image_preview"]:
                    raise MCPAccessDenied("Access denied: tool 'read_media_preview' is disabled in GraphSieve MCP settings.")
                _validate_tool_folders(tool_name, arguments, config)
                result = function(*args, **kwargs)
                status = "allowed"
                return result
            except MCPAccessDenied:
                status = "denied"
                raise
            except Exception:
                status = "error"
                raise
            finally:
                elapsed = int((time.perf_counter() - started) * 1000)
                record_mcp_audit(tool_name, arguments, status, elapsed)
        return sync_wrapper
    return decorate


def _validate_tool_folders(tool_name: str, arguments: dict[str, Any], config: dict[str, Any]) -> None:
    """Reject explicit paths and media IDs outside configured folder scope before tool execution."""
    if not config.get("allowed_folders"):
        return
    if tool_name in {"search_media", "get_timeline_events"}:
        folder = arguments.get("folder")
        if folder:
            with SessionLocal() as db:
                _folder_root(db, str(folder), config)
    elif tool_name == "trigger_processing":
        raw = arguments.get("path_or_media_ids")
        if isinstance(raw, str) and raw.strip() and not raw.strip().isdigit():
            if not is_path_allowed(raw, config):
                with SessionLocal() as db:
                    _folder_root(db, raw, config)
    elif tool_name in {"find_similar_media", "get_media_details", "read_media_preview"}:
        with SessionLocal() as db:
            _require_visible_media(db, int(arguments["media_id"]), config)
    elif tool_name in {"search_by_person", "export_selected_media", "manage_groups", "update_media_metadata"}:
        media_ids = arguments.get("media_ids") or (
            [arguments["media_id"]] if arguments.get("media_id") is not None else []
        )
        if media_ids:
            with SessionLocal() as db:
                visible = set(_visible_media_ids(db, list(media_ids), config))
            requested = {int(value) for value in media_ids if str(value).isdigit()}
            if requested != visible:
                raise MCPAccessDenied("Access denied: one or more requested media files are outside allowed_folders.")


@mcp.tool()
@mcp_guard("search_media")
async def search_media(
    query: str,
    mode: str = "hybrid",
    media_type: str | None = None,
    folder: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    person: str | None = None,
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Search the indexed archive with lexical, Ollama/Qdrant and optional SigLIP 2 retrieval.

    The SQL media scope is authoritative: missing/hidden items, adult content when
    hide_nsfw is enabled, and files outside allowed_folders are never returned.
    Each result includes a useful OCR/Whisper/description fragment and a normalized score.
    """
    clean_query = str(query or "").strip()
    if len(clean_query) < 2:
        raise ValueError("Укажи поисковый запрос длиной не менее двух символов.")
    selected_mode = str(mode or "hybrid").lower()
    if selected_mode not in {"hybrid", "text", "visual", "strict"}:
        raise ValueError("mode должен быть hybrid, text, visual или strict.")
    take = max(1, min(100, int(limit)))
    config = get_mcp_config()
    scores: dict[int, dict[str, float]] = defaultdict(dict)

    with SessionLocal() as db:
        statement = media_query(config)
        if media_type in {"image", "video", "audio"}:
            statement = statement.where(MediaFile.media_type == media_type)
        elif media_type:
            raise ValueError("media_type должен быть image, video, audio или null.")
        if folder:
            statement = statement.where(_folder_clause(_folder_root(db, folder, config)))
        start_date = _parse_datetime(date_from)
        end_date = _parse_datetime(date_to, end_of_day=True)
        if start_date:
            statement = statement.where(func.coalesce(MediaFile.taken_at, MediaFile.created_at) >= start_date)
        if end_date:
            statement = statement.where(func.coalesce(MediaFile.taken_at, MediaFile.created_at) <= end_date)
        if person:
            profiles = db.scalars(
                select(FaceProfile).where(
                    FaceProfile.id == int(person) if str(person).isdigit()
                    else FaceProfile.name.ilike(f"%{str(person).strip()}%")
                )
            ).all()
            profile_ids = [profile.id for profile in profiles]
            if not profile_ids:
                return []
            statement = statement.where(
                MediaFile.id.in_(select(FaceRegion.file_id).where(FaceRegion.profile_id.in_(profile_ids)))
            )

        if selected_mode in {"hybrid", "text", "strict"}:
            tokens = [token for token in clean_query.split() if len(token) > 1][:12]
            predicates = [
                column.ilike(f"%{token.replace('%', '')}%")
                for token in tokens
                for column in (
                    MediaFile.name,
                    MediaFile.path,
                    MediaFile.description,
                    MediaFile.semantic_note,
                    MediaFile.ocr_text,
                    MediaFile.transcript,
                    MediaFile.tags,
                )
            ]
            if predicates:
                lexical_rows = db.scalars(
                    statement.where(or_(*predicates)).order_by(MediaFile.taken_at.desc()).limit(350)
                ).unique().all()
                for row in lexical_rows:
                    scores[int(row.id)]["lexical"] = 1.0

    if selected_mode in {"hybrid", "text"}:
        try:
            vector = await OllamaService().embed(clean_query[:4000])
            vector_filter = _qdrant_privacy_filter(config)
            points = await asyncio.to_thread(
                processor.vectors.search,
                vector,
                180,
                query_filter=vector_filter,
                include_legacy=False,
            )
            for point in points:
                if str(point.id).isdigit():
                    scores[int(point.id)]["semantic"] = max(0.0, min(1.0, float(getattr(point, "score", 0) or 0)))
        except Exception as exc:
            logger.info("MCP text-vector search unavailable; lexical candidates remain: %s", exc)

    if selected_mode in {"hybrid", "visual"} and bool(getattr(settings, "enable_siglip", False)):
        try:
            from app.services.siglip import siglip_encoder
            vector = await asyncio.to_thread(siglip_encoder.text_vector, clean_query)
            points = await asyncio.to_thread(
                processor.vectors.search_visual,
                vector,
                180,
                query_filter=_qdrant_privacy_filter(config),
            )
            for point in points:
                if str(point.id).isdigit():
                    scores[int(point.id)]["visual"] = max(0.0, min(1.0, float(getattr(point, "score", 0) or 0)))
        except Exception as exc:
            logger.info("MCP SigLIP search unavailable; remaining sources are used: %s", exc)

    if not scores:
        return []
    with SessionLocal() as db:
        visible_rows = db.scalars(
            media_query(config).where(MediaFile.id.in_(list(scores.keys())))
        ).all()
        by_id = {int(row.id): row for row in visible_rows}
        weighted: list[tuple[float, MediaFile]] = []
        for media_id, row_scores in scores.items():
            media = by_id.get(media_id)
            if media is None or not is_path_allowed(media.path, config):
                continue
            weights = {"lexical": 0.25, "semantic": 0.50, "visual": 0.25}
            active_weight = sum(weights[key] for key in row_scores if key in weights)
            score = sum(row_scores[key] * weights[key] for key in row_scores if key in weights)
            weighted.append((score / active_weight if active_weight else 0.0, media))
        weighted.sort(key=lambda pair: pair[0], reverse=True)
        return [_result_payload(media, score, clean_query) for score, media in weighted[:take]]


@mcp.tool()
@mcp_guard("find_similar_media")
async def find_similar_media(media_id: int, limit: int = 10) -> list[dict[str, Any]]:
    """Find visually/semantically similar photos or videos using stored Qdrant embeddings.

    Existing text embeddings and SigLIP visual embeddings are both queried when present;
    results are merged, deduplicated and revalidated against current MCP privacy scope.
    """
    config = get_mcp_config()
    take = max(1, min(50, int(limit)))
    with SessionLocal() as db:
        _require_visible_media(db, media_id, config)
    scores: dict[int, float] = {}
    text_points = await asyncio.to_thread(processor.vectors.retrieve_vectors, [media_id])
    visual_points = await asyncio.to_thread(processor.vectors.retrieve_visual_vectors, [media_id])
    if text_points:
        vector = _embedding_value(text_points[0])
        if vector:
            points = await asyncio.to_thread(
                processor.vectors.search,
                vector,
                take * 4,
                query_filter=_qdrant_privacy_filter(config),
                include_legacy=False,
            )
            for point in points:
                if str(point.id).isdigit() and int(point.id) != int(media_id):
                    scores[int(point.id)] = max(scores.get(int(point.id), 0.0), float(getattr(point, "score", 0) or 0) * 0.85)
    if visual_points:
        vector = _embedding_value(visual_points[0])
        if vector:
            points = await asyncio.to_thread(
                processor.vectors.search_visual,
                vector,
                take * 4,
                query_filter=_qdrant_privacy_filter(config),
            )
            for point in points:
                if str(point.id).isdigit() and int(point.id) != int(media_id):
                    scores[int(point.id)] = max(scores.get(int(point.id), 0.0), float(getattr(point, "score", 0) or 0))
    if not scores:
        return []
    with SessionLocal() as db:
        rows = db.scalars(media_query(config).where(MediaFile.id.in_(list(scores.keys())))).all()
        rows = [row for row in rows if is_path_allowed(row.path, config)]
        rows.sort(key=lambda row: scores.get(int(row.id), 0.0), reverse=True)
        return [
            {
                "id": int(row.id),
                "path": row.path,
                "media_type": row.media_type,
                "description": row.description or "",
                "tags": _tags(row.tags),
                "score": round(max(0.0, min(1.0, scores[int(row.id)])), 4),
            }
            for row in rows[:take]
        ]


@mcp.tool()
@mcp_guard("search_by_person")
def search_by_person(person_name_or_id: str, limit: int = 20) -> list[dict[str, Any]]:
    """Return all accessible media associated with a named FaceProfile or numeric profile ID."""
    config = get_mcp_config()
    person = str(person_name_or_id or "").strip()
    if not person:
        raise ValueError("Укажи имя человека или ID профиля.")
    with SessionLocal() as db:
        profile_statement = select(FaceProfile)
        profile_statement = profile_statement.where(
            FaceProfile.id == int(person) if person.isdigit()
            else FaceProfile.name.ilike(f"%{person}%")
        )
        profiles = db.scalars(profile_statement.order_by(FaceProfile.id).limit(50)).all()
        if not profiles:
            return []
        ids = db.scalars(
            select(FaceRegion.file_id)
            .where(FaceRegion.profile_id.in_([profile.id for profile in profiles]))
            .distinct()
        ).all()
        rows = db.scalars(media_query(config).where(MediaFile.id.in_(ids)).order_by(MediaFile.taken_at.desc()).limit(max(1, min(100, int(limit))))).all()
        return [
            {
                "id": int(row.id),
                "path": row.path,
                "media_type": row.media_type,
                "description": row.description or "",
                "people": [{"id": profile.id, "name": profile.name} for profile in profiles],
            }
            for row in rows if is_path_allowed(row.path, config)
        ]


@mcp.tool()
@mcp_guard("get_media_details")
def get_media_details(media_id: int) -> dict[str, Any]:
    """Return complete accessible metadata, EXIF/source metadata, OCR, Whisper, faces and groups."""
    config = get_mcp_config()
    with SessionLocal() as db:
        media = _require_visible_media(db, media_id, config)
        segments = db.scalars(
            select(TranscriptSegment).where(TranscriptSegment.media_id == media.id).order_by(TranscriptSegment.start_seconds)
        ).all()
        ocr_blocks = db.scalars(
            select(MediaOCRBlock).where(MediaOCRBlock.media_id == media.id).order_by(MediaOCRBlock.id)
        ).all()
        faces = db.execute(
            select(FaceRegion, FaceProfile)
            .outerjoin(FaceProfile, FaceProfile.id == FaceRegion.profile_id)
            .where(FaceRegion.file_id == media.id)
            .order_by(FaceRegion.face_index, FaceRegion.id)
        ).all()
        group_statement = (
            select(Group.id, Group.name, Group.description)
            .join(GroupFile, GroupFile.group_id == Group.id)
            .where(GroupFile.file_id == media.id)
        )
        if config.get("hide_nsfw", True):
            group_statement = group_statement.where(Group.is_adult.is_(False))
        groups = db.execute(group_statement).all()
        if config.get("hide_nsfw", True):
            groups = [
                row for row in groups
                if not _has_adult_marker(row[1], row[2])
            ]
        events = db.execute(
            select(Event.id, Event.name, Event.date_start, Event.date_end)
            .join(MediaEvent, MediaEvent.event_id == Event.id)
            .where(MediaEvent.file_id == media.id)
        ).all()
        face_payload = [
            {
                "face_index": int(region.face_index),
                "profile_id": profile.id if profile else None,
                "person": profile.name if profile else "",
                "anonymous_cluster": region.anonymous_cluster or "",
                "status": region.status,
                "confidence": float(region.score or 0),
                "frame_time": region.frame_time,
                "verified": bool(region.is_verified),
            }
            for region, profile in faces
        ]
        return {
            "id": int(media.id),
            "path": media.path,
            "name": media.name,
            "media_type": media.media_type,
            "extension": media.extension,
            "size": int(media.size or 0),
            "taken_at": media.taken_at.isoformat() if media.taken_at else None,
            "created_at": media.created_at.isoformat() if media.created_at else None,
            "duration": float(media.duration or 0),
            "dimensions": {"width": int(media.width or 0), "height": int(media.height or 0)},
            "gps": {"latitude": media.gps_lat, "longitude": media.gps_lon},
            "location": {
                "country": media.location_country or "",
                "region": media.location_region or "",
                "city": media.location_city or "",
                "label": media.location_label or "",
            },
            "exif": _safe_json(media.source_metadata, {}),
            "description": media.description or "",
            "semantic_note": media.semantic_note or "",
            "ocr_text": media.ocr_text or "",
            "ocr_blocks": [
                {"text": block.text, "x": block.x, "y": block.y, "width": block.width, "height": block.height, "confidence": block.confidence}
                for block in ocr_blocks
            ],
            "transcript": media.transcript or "",
            "transcript_segments": [
                {"start_seconds": segment.start_seconds, "end_seconds": segment.end_seconds, "text": segment.text, "speaker": segment.speaker}
                for segment in segments
            ],
            "tags": _tags(media.tags),
            "objects": _tags(media.objects),
            "scene": media.scene or "",
            "faces": face_payload,
            "groups": [{"id": row[0], "name": row[1], "description": row[2]} for row in groups],
            "events": [
                {
                    "id": row[0],
                    "name": row[1],
                    "date_start": row[2].isoformat() if row[2] else None,
                    "date_end": row[3].isoformat() if row[3] else None,
                }
                for row in events
            ],
            "analysis_status": media.status,
            "analysis_stage": media.stage,
        }


@mcp.tool()
@mcp_guard("get_library_stats")
def get_library_stats() -> dict[str, Any]:
    """Summarize accessible photo/video counts, indexed folders, events, tags and queue state."""
    config = get_mcp_config()
    with SessionLocal() as db:
        visible = media_query(config)
        total = db.scalar(select(func.count()).select_from(visible.subquery())) or 0
        photos = db.scalar(select(func.count()).select_from(visible.where(MediaFile.media_type == "image").subquery())) or 0
        videos = db.scalar(select(func.count()).select_from(visible.where(MediaFile.media_type == "video").subquery())) or 0
        visible_ids = select(MediaFile.id).where(media_query(config).whereclause)
        catalogs = db.scalars(select(Catalog).order_by(Catalog.name)).all()
        folders = [
            {"id": catalog.id, "name": catalog.name, "path": catalog.path}
            for catalog in catalogs
            if is_path_allowed(catalog.path, config)
            and not (config.get("hide_nsfw", True) and _has_adult_marker(catalog.path, catalog.name))
        ]
        event_count = db.scalar(
            select(func.count(func.distinct(MediaEvent.event_id)))
            .where(MediaEvent.file_id.in_(visible_ids))
        ) or 0
        tag_rows = db.scalars(
            select(MediaFile.tags).where(media_query(config).whereclause).limit(50000)
        ).all()
        counter: Counter[str] = Counter()
        for raw in tag_rows:
            counter.update(tag.casefold() for tag in _tags(raw))
        queue = {
            str(status): int(count)
            for status, count in db.execute(
                select(Job.status, func.count(Job.id))
                .where(Job.file_id.in_(visible_ids))
                .group_by(Job.status)
            ).all()
        }
        current = processor.current
        if current and current.get("file_id") is not None:
            current_media = db.scalar(
                media_query(config).where(MediaFile.id == int(current["file_id"]))
            )
            if current_media is None or not is_path_allowed(current_media.path, config):
                current = None
        processing = {
            "running": bool(processor.running),
            "paused": bool(processor.paused),
            "current": current,
            "queue": queue,
        }
        return {
            "total_media": int(total),
            "photos": int(photos),
            "videos": int(videos),
            "indexed_folders": folders,
            "events": int(event_count),
            "top_tags": [{"tag": tag, "count": count} for tag, count in counter.most_common(20)],
            "processing": processing,
            "privacy": {
                "hide_nsfw": bool(config["hide_nsfw"]),
                "allowed_folders": list(config["allowed_folders"]),
            },
        }


@mcp.tool()
@mcp_guard("read_media_preview")
def read_media_preview(media_id: int) -> MCPImage:
    """Create a compact JPEG preview (max 768 px, quality 85) for a selected photo/video frame.

    Returns a native MCP image content block with JPEG data. Original source files are never modified.
    """
    config = get_mcp_config()
    with SessionLocal() as db:
        media = _require_visible_media(db, media_id, config)
        source_path = Path(media.path)
    if not source_path.is_file():
        raise FileNotFoundError("Оригинальный файл сейчас недоступен.")
    if media.media_type == "video":
        import cv2
        capture = cv2.VideoCapture(str(source_path))
        try:
            if not capture.isOpened():
                raise RuntimeError("Не удалось открыть видеозапись для создания превью.")
            duration_ms = float(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0) * 1000.0 / max(
                1.0, float(capture.get(cv2.CAP_PROP_FPS) or 1.0)
            )
            capture.set(cv2.CAP_PROP_POS_MSEC, max(0.0, duration_ms / 2.0))
            ok, frame = capture.read()
            if not ok or frame is None:
                raise RuntimeError("Не удалось извлечь кадр для превью.")
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            image = PILImage.fromarray(rgb)
        finally:
            capture.release()
    else:
        from app.services.media_preview import open_media_image
        image = open_media_image(source_path, "vision")
    buffer = BytesIO()
    try:
        image.thumbnail((768, 768), PILImage.Resampling.LANCZOS)
        rgb_image = image.convert("RGB")
        try:
            rgb_image.save(buffer, format="JPEG", quality=85, optimize=True)
        finally:
            rgb_image.close()
    finally:
        image.close()
    return MCPImage(data=buffer.getvalue(), format="jpeg")


@mcp.tool()
@mcp_guard("explore_graph_connections")
def explore_graph_connections(entity_or_media_id: str, depth: int = 2) -> dict[str, Any]:
    """Explore a Media node and its typed KùzuDB connections, with SQL privacy revalidation.

    For a media node pass its numeric ID or 'media:<id>'. Related media is expanded
    through shared topics, catalogs, events, groups, dates, places and detected objects.
    """
    raw = str(entity_or_media_id or "").strip()
    media_text = raw.split(":", 1)[1] if raw.lower().startswith("media:") else raw
    if not media_text.isdigit():
        raise ValueError("Для обхода графа укажи числовой media ID или media:<id>.")
    media_id = int(media_text)
    level = max(1, min(3, int(depth)))
    config = get_mcp_config()
    with SessionLocal() as db:
        seed = _require_visible_media(db, media_id, config)
        person_ids = db.scalars(
            select(FaceProfile.id)
            .join(FaceRegion, FaceRegion.profile_id == FaceProfile.id)
            .where(FaceRegion.file_id == media_id, FaceProfile.name != "")
            .distinct()
        ).all()
        group_rows = db.scalars(
            select(Group)
            .join(GroupFile, GroupFile.group_id == Group.id)
            .where(GroupFile.file_id == media_id)
        ).all()
        group_ids = [
            group.id for group in group_rows
            if not (
                config.get("hide_nsfw", True)
                and (group.is_adult or _has_adult_marker(group.name, group.description, group.rules))
            )
        ]
    graph = processor.graph
    if not graph.conn:
        raise RuntimeError(f"KùzuDB недоступна: {graph.error or 'соединение не установлено'}")
    node_queries = {
        "topics": "MATCH (m:Media {id:$id})-[:ABOUT]->(n:Topic) RETURN n.name LIMIT 100",
        "catalogs": "MATCH (m:Media {id:$id})-[:IN_CATALOG]->(n:CatalogNode) RETURN n.name, n.path LIMIT 20",
        "events": "MATCH (m:Media {id:$id})-[:IN_EVENT]->(n:EventNode) RETURN n.id, n.name, n.date LIMIT 50",
        "groups": "MATCH (m:Media {id:$id})-[:IN_GROUP]->(n:GroupNode) WHERE n.id IN $group_ids RETURN n.id, n.name LIMIT 50",
        "people": "MATCH (m:Media {id:$id})-[:APPEARS_IN]->(n:PersonNode) WHERE n.id IN $person_ids RETURN n.id, n.name LIMIT 100",
        "places": "MATCH (m:Media {id:$id})-[:AT_PLACE]->(n:PlaceNode) RETURN n.id, n.lat, n.lon LIMIT 30",
        "locations": "MATCH (m:Media {id:$id})-[:AT_LOCATION]->(n:LocationNode) RETURN n.id, n.country, n.region, n.city, n.label LIMIT 30",
        "objects": "MATCH (m:Media {id:$id})-[:DEPICTS]->(n:ObjectNode) RETURN n.name LIMIT 100",
    }
    connections: dict[str, list[Any]] = {}
    for key, query in node_queries.items():
        parameters: dict[str, Any] = {"id": str(media_id)}
        if key == "people":
            parameters["person_ids"] = [str(value) for value in person_ids]
        elif key == "groups":
            parameters["group_ids"] = [str(value) for value in group_ids]
        if (key == "people" and not person_ids) or (key == "groups" and not group_ids):
            connections[key] = []
            continue
        result = graph._execute(query, parameters)
        rows = []
        while result.has_next():
            row = result.get_next()
            if key == "catalogs" and (
                not is_path_allowed(str(row[1] or ""), config)
                or (config.get("hide_nsfw", True) and _has_adult_marker(str(row[1] or ""), str(row[0] or "")))
            ):
                continue
            rows.append(row)
        connections[key] = [list(row) for row in rows]
    related_ids = graph.related_media([media_id], limit=120)
    if level > 1 and related_ids:
        related_ids.extend(graph.related_media(related_ids[:20], limit=160))
    related_ids = list(dict.fromkeys(int(value) for value in related_ids if str(value).isdigit()))
    with SessionLocal() as db:
        visible = db.scalars(
            media_query(config).where(MediaFile.id.in_(related_ids)).limit(200)
        ).all() if related_ids else []
        related = [
            {"id": int(row.id), "path": row.path, "media_type": row.media_type, "description": row.description or ""}
            for row in visible if is_path_allowed(row.path, config)
        ]
    return {
        "seed": {"id": int(seed.id), "path": seed.path, "name": seed.name},
        "depth": level,
        "connections": connections,
        "related_media": related,
        "graph_database": graph.database_path,
    }


@mcp.tool()
@mcp_guard("get_timeline_events")
def get_timeline_events(folder: str | None = None) -> dict[str, Any]:
    """Return accessible archive events and trips grouped by event start date."""
    config = get_mcp_config()
    with SessionLocal() as db:
        visible_ids = select(MediaFile.id).where(media_query(config).whereclause)
        if folder:
            visible_ids = visible_ids.where(_folder_clause(_folder_root(db, folder, config)))
        rows = db.execute(
            select(Event, MediaEvent.file_id)
            .join(MediaEvent, MediaEvent.event_id == Event.id)
            .where(MediaEvent.file_id.in_(visible_ids))
            .order_by(Event.date_start, Event.name)
        ).all()
        grouped: dict[str, dict[str, Any]] = {}
        for event, file_id in rows:
            key = event.date_start.date().isoformat() if event.date_start else "undated"
            item = grouped.setdefault(
                key,
                {"date": key, "events": {},},
            )
            event_data = item["events"].setdefault(
                int(event.id),
                {
                    "id": int(event.id),
                    "name": event.name,
                    "description": event.description or "",
                    "date_start": event.date_start.isoformat() if event.date_start else None,
                    "date_end": event.date_end.isoformat() if event.date_end else None,
                    "media_ids": [],
                },
            )
            event_data["media_ids"].append(int(file_id))
        return {
            "timeline": [
                {
                    "date": day,
                    "events": list(group["events"].values()),
                }
                for day, group in sorted(grouped.items())
            ],
            "event_count": sum(len(group["events"]) for group in grouped.values()),
        }


@mcp.tool()
@mcp_guard("manage_groups", is_write=True)
def manage_groups(
    action: str,
    group_name: str | None = None,
    description: str | None = None,
    media_ids: list[int] | None = None,
) -> dict[str, Any]:
    """List, create, add media to, or remove media from GraphSieve groups.

    Supported actions are list, create, add_media and remove_media. Writes are disabled
    by default and each media ID is rechecked against current privacy/folder scope.
    """
    operation = str(action or "").strip().lower()
    if operation not in {"list", "create", "add_media", "remove_media"}:
        raise ValueError("action должен быть list, create, add_media или remove_media.")
    config = get_mcp_config()
    with SessionLocal() as db:
        if operation == "list":
            groups = db.scalars(select(Group).order_by(Group.name)).all()
            output = []
            for group in groups:
                if config["hide_nsfw"] and (
                    group.is_adult or _has_adult_marker(group.name, group.description, group.rules)
                ):
                    continue
                ids = db.scalars(select(GroupFile.file_id).where(GroupFile.group_id == group.id)).all()
                visible_ids = _visible_media_ids(db, list(ids), config)
                output.append({
                    "id": int(group.id),
                    "name": group.name,
                    "description": group.description or "",
                    "media_count": len(visible_ids),
                })
            return {"groups": output}
        if operation == "create":
            name = str(group_name or "").strip()
            if not name:
                raise ValueError("Для создания группы укажи group_name.")
            existing = db.scalar(select(Group).where(func.lower(Group.name) == name.casefold()))
            if existing:
                raise ValueError("Группа с таким названием уже существует.")
            group = Group(name=name[:255], description=str(description or "")[:4000], kind="manual", auto_enabled=False)
            db.add(group)
            db.commit()
            db.refresh(group)
            return {"created": True, "group_id": int(group.id), "name": group.name}
        if not media_ids:
            raise ValueError("Для этого действия передай media_ids.")
        visible = _visible_media_ids(db, media_ids, config)
        requested = sorted({int(value) for value in media_ids})
        if visible != requested:
            raise MCPAccessDenied("Access denied: one or more media files are hidden or outside allowed folders.")
        if not group_name:
            raise ValueError("Для add_media/remove_media укажи group_name как название группы или её числовой ID.")
        group = db.get(Group, int(group_name)) if str(group_name).isdigit() else db.scalar(
            select(Group).where(func.lower(Group.name) == str(group_name).casefold())
        )
        if not group:
            raise ValueError("Группа не найдена.")
        if config["hide_nsfw"] and (
            group.is_adult or _has_adult_marker(group.name, group.description, group.rules)
        ):
            raise MCPAccessDenied("Access denied: adult-only groups are hidden by MCP privacy settings.")
        changed = 0
        for media_id in requested:
            link = db.scalar(select(GroupFile).where(GroupFile.group_id == group.id, GroupFile.file_id == media_id))
            if operation == "add_media" and link is None:
                db.add(GroupFile(group_id=group.id, file_id=media_id, source="mcp"))
                changed += 1
            elif operation == "remove_media" and link is not None:
                db.delete(link)
                changed += 1
        db.commit()
        for media_id in requested:
            try:
                if operation == "add_media":
                    processor.graph.add_group_link(str(media_id), str(group.id), group.name)
                else:
                    processor.graph.remove_group_link(str(media_id), str(group.id))
            except Exception:
                logger.warning("MCP group graph synchronization failed for media %s", media_id, exc_info=True)
        return {"action": operation, "group_id": int(group.id), "group_name": group.name, "changed": changed}


@mcp.tool()
@mcp_guard("update_media_metadata", is_write=True)
def update_media_metadata(
    media_id: int,
    add_tags: list[str] | None = None,
    remove_tags: list[str] | None = None,
    semantic_note: str | None = None,
) -> dict[str, Any]:
    """Update tags and/or the user-authored semantic_note for one accessible media item.

    Tag updates are synchronized to Qdrant payload and KùzuDB topic edges without
    rebuilding unrelated graph links or changing the original file.
    """
    config = get_mcp_config()
    with SessionLocal() as db:
        media = _require_visible_media(db, media_id, config)
        tags = _tags(media.tags)
        remove_keys = {str(value).strip().casefold() for value in (remove_tags or []) if str(value).strip()}
        current = [tag for tag in tags if tag.casefold() not in remove_keys]
        seen = {tag.casefold() for tag in current}
        for value in add_tags or []:
            tag = str(value or "").strip()[:160]
            if tag and tag.casefold() not in seen:
                current.append(tag)
                seen.add(tag.casefold())
        media.tags = json.dumps(current, ensure_ascii=False)
        if semantic_note is not None:
            media.semantic_note = str(semantic_note)[:20000]
        db.commit()
        result = {"media_id": int(media.id), "tags": current, "semantic_note": media.semantic_note or ""}
    try:
        graph = processor.graph
        if graph.conn:
            with graph.transaction():
                graph._execute(
                    "MATCH (m:Media {id:$id})-[r:ABOUT]->() DELETE r",
                    {"id": str(media_id)},
                )
                for tag in current:
                    graph._execute("MERGE (t:Topic {name:$name})", {"name": tag})
                    graph._execute(
                        "MATCH (m:Media {id:$id}), (t:Topic {name:$name}) MERGE (m)-[:ABOUT]->(t)",
                        {"id": str(media_id), "name": tag},
                    )
        processor.vectors.update_payload(media_id, {"tags": current, "semantic_note": result["semantic_note"]})
    except Exception:
        logger.warning("MCP metadata index synchronization failed for media %s", media_id, exc_info=True)
    return result


@mcp.tool()
@mcp_guard("manage_person_cluster", is_write=True)
def manage_person_cluster(
    action: str,
    cluster_id: int,
    new_name: str | None = None,
    target_cluster_id: int | None = None,
) -> dict[str, Any]:
    """Rename a FaceProfile or merge its face regions into another profile.

    Merge recomputes the target centroid from stored SFace features and refreshes the
    KùzuDB PersonNode/Qdrant people payload after the SQL transaction is committed.
    """
    operation = str(action or "").strip().lower()
    if operation not in {"rename", "merge"}:
        raise ValueError("action должен быть rename или merge.")
    config = get_mcp_config()
    with SessionLocal() as db:
        source = db.get(FaceProfile, int(cluster_id))
        if source is None:
            raise ValueError("Профиль человека не найден.")
        source_ids = db.scalars(select(FaceRegion.file_id).where(FaceRegion.profile_id == source.id).distinct()).all()
        visible_source_ids = set(_visible_media_ids(db, list(source_ids), config))
        if visible_source_ids != {int(value) for value in source_ids}:
            raise MCPAccessDenied("Access denied: this person cluster contains media outside the current MCP scope.")
        if operation == "rename":
            name = str(new_name or "").strip()
            if not name:
                raise ValueError("Для переименования укажи new_name.")
            source.name = name[:120]
            source.manual_name = True
            db.commit()
            affected_ids = sorted(visible_source_ids)
            result = {"action": operation, "cluster_id": int(source.id), "name": source.name, "media_count": len(affected_ids)}
        else:
            if target_cluster_id is None or int(target_cluster_id) == int(cluster_id):
                raise ValueError("Для merge укажи другой target_cluster_id.")
            target = db.get(FaceProfile, int(target_cluster_id))
            if target is None:
                raise ValueError("Целевой профиль человека не найден.")
            target_ids = db.scalars(select(FaceRegion.file_id).where(FaceRegion.profile_id == target.id).distinct()).all()
            visible_target_ids = set(_visible_media_ids(db, list(target_ids), config))
            if visible_target_ids != {int(value) for value in target_ids}:
                raise MCPAccessDenied("Access denied: target cluster contains media outside the current MCP scope.")
            affected_ids = sorted(visible_source_ids | visible_target_ids)
            db.query(FaceRegion).filter(FaceRegion.profile_id == source.id).update(
                {FaceRegion.profile_id: target.id}, synchronize_session=False
            )
            from app.workers.face_worker import recompute_profile_centroid
            recompute_profile_centroid(db, target)
            if source.manual_name and source.name:
                target.name = source.name
                target.manual_name = True
            db.delete(source)
            db.commit()
            result = {
                "action": operation,
                "source_cluster_id": int(cluster_id),
                "target_cluster_id": int(target.id),
                "name": target.name,
                "media_count": len(affected_ids),
            }
    if affected_ids:
        processor._sync_face_stage_graph(affected_ids)
    return result


@mcp.tool()
@mcp_guard("trigger_processing", is_write=True)
async def trigger_processing(path_or_media_ids: str | list[int], stage: str = "all") -> dict[str, Any]:
    """Queue indexed files or an indexed folder in GraphSieve's durable processing pipeline.

    stage='all' restarts from the first stage. A numeric 1..7 or an existing pipeline
    stage key resumes from that stage using the job journal; no parallel worker is created.
    """
    config = get_mcp_config()
    stage_value = str(stage or "all").strip().lower()
    job_stage = "queued"
    if stage_value != "all":
        if stage_value.isdigit():
            index = int(stage_value)
        else:
            from app.workers.processing_pipeline import _STAGE_PROGRESS
            entry = next(
                (value for key, value in _STAGE_PROGRESS.items() if key.casefold() == stage_value),
                None,
            )
            if entry is None:
                raise ValueError("stage должен быть all, числом 1..7 или именем существующего этапа.")
            index = int(entry[0])
        if not 1 <= index <= 7:
            raise ValueError("Для stage поддерживаются этапы 1..7; распознавание лиц Stage 8 запускается штатным face worker.")
        job_stage = f"resume:{index}"

    with SessionLocal() as db:
        if isinstance(path_or_media_ids, list):
            requested = sorted({int(value) for value in path_or_media_ids})
            visible = _visible_media_ids(db, requested, config)
            if requested != visible:
                raise MCPAccessDenied("Access denied: one or more media IDs are hidden or outside allowed folders.")
            media_ids = requested
        else:
            raw = str(path_or_media_ids or "").strip().strip('"')
            if not raw:
                raise ValueError("Укажи абсолютный путь к индексированному файлу/папке или список media IDs.")
            if raw.isdigit():
                media_ids = _visible_media_ids(db, [int(raw)], config)
            else:
                target = Path(raw).expanduser().resolve(strict=False)
                if not is_path_allowed(target, config):
                    raise MCPAccessDenied("Access denied: requested path is outside allowed_folders.")
                if target.is_dir():
                    indexed = db.scalar(select(Catalog).where(Catalog.path == str(target)))
                    if indexed is None:
                        raise ValueError("Папка не является подключённым каталогом GraphSieve.")
                    media_ids = db.scalars(
                        select(MediaFile.id).where(_folder_clause(str(target)), MediaFile.is_missing.is_(False))
                    ).all()
                    media_ids = _visible_media_ids(db, list(media_ids), config)
                else:
                    media = db.scalar(media_query(config).where(MediaFile.path == str(target)))
                    media_ids = [int(media.id)] if media else []
        if not media_ids:
            return {"queued": 0, "message": "Нет доступных проиндексированных файлов для обработки."}
        queued = 0
        for media_id in media_ids:
            media = db.get(MediaFile, int(media_id))
            if media is None or not is_path_allowed(media.path, config):
                continue
            existing = db.scalar(
                select(Job).where(Job.file_id == media_id, Job.status.in_(("queued", "processing", "running")))
                .order_by(Job.id.desc())
            )
            if existing:
                if existing.status == "queued":
                    existing.stage = job_stage
                    existing.retry_after = None
                continue
            db.add(Job(file_id=media_id, status="queued", stage=job_stage))
            media.status = "queued"
            media.stage = "queued"
            media.error = ""
            queued += 1
        db.commit()
    processor.bind_loop(asyncio.get_running_loop())
    processor.start()
    return {"queued": queued, "matched": len(media_ids), "stage": stage_value, "worker_running": bool(processor.running)}


@mcp.tool()
@mcp_guard("export_selected_media", is_write=True)
def export_selected_media(media_ids: list[int], target_subfolder: str) -> dict[str, Any]:
    """Copy accessible originals to data/exports/<target_subfolder> with path-traversal protection.

    Absolute paths, '..' components and symlink escapes are rejected. Source originals
    remain in place; exported filenames are prefixed with their media IDs.
    """
    if not media_ids:
        raise ValueError("Передай хотя бы один media_id.")
    raw_subfolder = str(target_subfolder or "").strip().replace("\\", "/")
    subfolder = Path(raw_subfolder)
    if not raw_subfolder or subfolder.is_absolute() or any(part in {"..", ""} for part in subfolder.parts):
        raise ValueError("target_subfolder должен быть относительным путём без '..'.")
    config = get_mcp_config()
    with SessionLocal() as db:
        requested = sorted({int(value) for value in media_ids})
        visible = _visible_media_ids(db, requested, config)
        if requested != visible:
            raise MCPAccessDenied("Access denied: one or more selected files are hidden or outside allowed folders.")
        rows = db.scalars(media_query(config).where(MediaFile.id.in_(requested))).all()
    export_root = (resolve_data_path(settings.data_dir) / "exports").resolve()
    target = (export_root / subfolder).resolve()
    if target != export_root and not target.is_relative_to(export_root):
        raise ValueError("target_subfolder escapes the export directory.")
    target.mkdir(parents=True, exist_ok=True)
    exported: list[dict[str, Any]] = []
    for media in rows:
        source = Path(media.path).resolve(strict=True)
        if not source.is_file() or not is_path_allowed(source, config):
            raise MCPAccessDenied(f"Access denied: source file {media.id} is no longer available in the allowed scope.")
        destination = target / f"{int(media.id)}_{source.name}"
        if destination.resolve().parent != target:
            raise ValueError("Export destination escaped the selected subfolder.")
        shutil.copy2(source, destination)
        exported.append({"media_id": int(media.id), "path": str(destination), "size": destination.stat().st_size})
    return {"exported": len(exported), "directory": str(target), "files": exported}


class LocalOnlyASGI:
    """Keep unauthenticated HTTP MCP transports loopback-only; stdio remains local by design."""

    def __init__(self, application):
        self.application = application

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            client = scope.get("client")
            host = str(client[0]) if client else ""
            try:
                local = ipaddress.ip_address(host).is_loopback
            except ValueError:
                local = False
            if not local:
                from starlette.responses import JSONResponse
                response = JSONResponse(
                    {"detail": "GraphSieve MCP HTTP transport is restricted to localhost. Use stdio for local agents."},
                    status_code=403,
                )
                await response(scope, receive, send)
                return
        await self.application(scope, receive, send)


def sse_app():
    """Return the FastMCP SSE ASGI app protected by the loopback transport boundary."""
    return LocalOnlyASGI(mcp.sse_app())


def streamable_http_app():
    """Return the optional Streamable HTTP ASGI app with the same local-only boundary."""
    return LocalOnlyASGI(mcp.streamable_http_app())


if __name__ == "__main__":
    mcp.run(transport="stdio")
