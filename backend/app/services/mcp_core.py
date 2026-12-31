# SPDX-License-Identifier: GPL-3.0-only
"""Shared MCP configuration, permission and audit primitives for GraphSieve."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Index, Integer, String, Text, DateTime, Boolean, delete, select, or_
from sqlalchemy.orm import Mapped, mapped_column
import threading

from app.db.database import Base, SessionLocal, engine
from app.db.models import MediaFile

logger = logging.getLogger(__name__)

TOOL_GROUPS: list[dict[str, Any]] = [
    {
        "key": "read",
        "label": "Чтение и поиск",
        "default_enabled": True,
        "tools": [
            {"name": "search_media", "description": "Гибридный поиск фото и видео: текст, Ollama/Qdrant и SigLIP 2."},
            {"name": "find_similar_media", "description": "Поиск визуально и семантически похожих материалов по эмбеддингам."},
            {"name": "search_by_person", "description": "Поиск материалов по имени или ID профиля распознанного человека."},
            {"name": "get_media_details", "description": "Полные метаданные, EXIF, OCR, Whisper, теги, группы и лица."},
            {"name": "get_library_stats", "description": "Статистика архива, каталоги, события, популярные теги и очередь."},
            {"name": "read_media_preview", "description": "JPEG-превью выбранного изображения или кадра видео в base64."},
        ],
    },
    {
        "key": "graph",
        "label": "Граф знаний",
        "default_enabled": True,
        "tools": [
            {"name": "explore_graph_connections", "description": "Обход связей KùzuDB: события, теги, люди, группы и геолокации."},
            {"name": "get_timeline_events", "description": "Хронология событий и поездок с группировкой по датам."},
        ],
    },
    {
        "key": "edit",
        "label": "Редактирование",
        "default_enabled": False,
        "tools": [
            {"name": "manage_groups", "description": "Просмотр, создание групп и изменение состава их файлов."},
            {"name": "update_media_metadata", "description": "Изменение тегов и пользовательской semantic_note."},
            {"name": "manage_person_cluster", "description": "Переименование или объединение кластеров распознанных лиц."},
        ],
    },
    {
        "key": "system",
        "label": "Системные действия",
        "default_enabled": False,
        "tools": [
            {"name": "trigger_processing", "description": "Добавление файлов или папки в существующую очередь обработки."},
            {"name": "export_selected_media", "description": "Безопасное копирование выбранных оригиналов в каталог экспорта."},
        ],
    },
]

TOOL_DEFAULTS = {
    tool["name"]: bool(group["default_enabled"])
    for group in TOOL_GROUPS
    for tool in group["tools"]
}
KNOWN_TOOLS = frozenset(TOOL_DEFAULTS)

DEFAULT_MCP_CONFIG: dict[str, Any] = {
    "mcp_enabled": True,
    "hide_nsfw": True,
    "allow_image_preview": True,
    "allowed_folders": [],
    "tools_permissions": TOOL_DEFAULTS.copy(),
}


class MCPSettingsRecord(Base):
    """Single-row JSON settings record; additive create_all migration keeps old databases intact."""

    __tablename__ = "mcp_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    settings_json: Mapped[str] = mapped_column(Text, default="{}")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class MCPAuditLog(Base):
    """One bounded MCP invocation audit entry."""

    __tablename__ = "mcp_audit_logs"
    __table_args__ = (Index("ix_mcp_audit_timestamp", "timestamp"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    tool_name: Mapped[str] = mapped_column(String(100), index=True)
    arguments_json: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[str] = mapped_column(String(16), default="allowed", index=True)
    execution_time_ms: Mapped[int] = mapped_column(Integer, default=0)



_MCP_SCHEMA_LOCK = threading.Lock()
_MCP_SCHEMA_READY = False


def ensure_mcp_tables() -> None:
    """Create only the two MCP-owned tables when the stdio process runs outside main.py."""
    global _MCP_SCHEMA_READY
    if _MCP_SCHEMA_READY:
        return
    with _MCP_SCHEMA_LOCK:
        if _MCP_SCHEMA_READY:
            return
        MCPSettingsRecord.__table__.create(bind=engine, checkfirst=True)
        MCPAuditLog.__table__.create(bind=engine, checkfirst=True)
        _MCP_SCHEMA_READY = True

def normalize_mcp_config(value: Any) -> dict[str, Any]:
    """Validate persisted/user-provided settings and fill every missing permission safely."""
    raw = value if isinstance(value, dict) else {}
    config = dict(DEFAULT_MCP_CONFIG)
    config["tools_permissions"] = TOOL_DEFAULTS.copy()
    for key in ("mcp_enabled", "hide_nsfw", "allow_image_preview"):
        if key in raw:
            config[key] = bool(raw[key])
    folders = raw.get("allowed_folders", [])
    if isinstance(folders, list):
        normalized: list[str] = []
        seen: set[str] = set()
        for folder in folders:
            if not isinstance(folder, str) or not folder.strip():
                continue
            try:
                path = str(Path(folder).expanduser().resolve())
            except (OSError, RuntimeError, ValueError):
                continue
            key = os.path.normcase(path)
            if key not in seen:
                seen.add(key)
                normalized.append(path)
        config["allowed_folders"] = normalized
    permissions = raw.get("tools_permissions")
    if isinstance(permissions, dict):
        for name in KNOWN_TOOLS:
            if name in permissions:
                config["tools_permissions"][name] = bool(permissions[name])
    return config


def get_mcp_config() -> dict[str, Any]:
    """Read the singleton MCP config, creating its default row on first access."""
    ensure_mcp_tables()
    with SessionLocal() as db:
        row = db.get(MCPSettingsRecord, 1)
        if row is None:
            config = normalize_mcp_config(DEFAULT_MCP_CONFIG)
            db.add(MCPSettingsRecord(id=1, settings_json=json.dumps(config, ensure_ascii=False)))
            db.commit()
            return config
        try:
            stored = json.loads(row.settings_json or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            logger.error("Stored MCP settings JSON is invalid; defaults are being used.")
            stored = {}
        return normalize_mcp_config(stored)


def save_mcp_config(value: dict[str, Any]) -> dict[str, Any]:
    """Persist validated MCP settings without dropping permissions unknown to the caller."""
    current = get_mcp_config()
    merged = {**current, **(value if isinstance(value, dict) else {})}
    incoming_permissions = value.get("tools_permissions") if isinstance(value, dict) else None
    if isinstance(incoming_permissions, dict):
        merged["tools_permissions"] = {**current["tools_permissions"], **incoming_permissions}
    config = normalize_mcp_config(merged)
    with SessionLocal() as db:
        row = db.get(MCPSettingsRecord, 1)
        serialized = json.dumps(config, ensure_ascii=False, separators=(",", ":"))
        if row is None:
            row = MCPSettingsRecord(id=1, settings_json=serialized)
            db.add(row)
        else:
            row.settings_json = serialized
            row.updated_at = datetime.utcnow()
        db.commit()
    return config


def is_path_allowed(path: str | Path, config: dict[str, Any]) -> bool:
    """Check canonical path containment against configured folder roots."""
    roots = config.get("allowed_folders") or []
    if not roots:
        return True
    try:
        candidate = Path(path).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return False
    for root in roots:
        try:
            if candidate == Path(root).expanduser().resolve(strict=False) or candidate.is_relative_to(
                Path(root).expanduser().resolve(strict=False)
            ):
                return True
        except (OSError, RuntimeError, ValueError):
            continue
    return False


def media_query(config: dict[str, Any]):
    """Return the mandatory privacy/scope SQL predicate for every MCP media selection."""
    statement = select(MediaFile).where(
        MediaFile.is_missing.is_(False),
        MediaFile.is_hidden.is_(False),
    )
    if config.get("hide_nsfw", True):
        statement = statement.where(
            MediaFile.is_nsfw.is_(False),
            MediaFile.is_adult.is_(False),
        )
    roots = config.get("allowed_folders") or []
    if roots:
        folder_clauses = []
        for root in roots:
            clean = str(root).rstrip("/\\")
            if not clean:
                continue
            folder_clauses.append(MediaFile.path == clean)
            for separator in (os.sep, "/", "\\"):
                folder_clauses.append(MediaFile.path.startswith(clean + separator))
        if not folder_clauses:
            statement = statement.where(False)
        else:
            statement = statement.where(or_(*folder_clauses))
    return statement


def record_mcp_audit(
    tool_name: str,
    arguments: dict[str, Any],
    status: str,
    execution_time_ms: int,
) -> None:
    """Persist an invocation and prune old rows so the audit table never exceeds 100 entries."""
    if status not in {"allowed", "denied", "error"}:
        status = "error"
    ensure_mcp_tables()
    try:
        with SessionLocal() as db:
            db.add(
                MCPAuditLog(
                    timestamp=datetime.utcnow(),
                    tool_name=str(tool_name)[:100],
                    arguments_json=json.dumps(arguments, ensure_ascii=False, default=str)[:20000],
                    status=status,
                    execution_time_ms=max(0, int(execution_time_ms)),
                )
            )
            db.flush()
            keep_ids = db.scalars(
                select(MCPAuditLog.id).order_by(MCPAuditLog.id.desc()).limit(100)
            ).all()
            if keep_ids:
                db.execute(delete(MCPAuditLog).where(MCPAuditLog.id.not_in(keep_ids)))
            db.commit()
    except Exception:
        logger.exception("Could not write MCP audit record for %s", tool_name)
