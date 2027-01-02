# SPDX-License-Identifier: GPL-3.0-only
"""Admin API for GraphSieve MCP settings and invocation audit history."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select

from app.db.database import SessionLocal
from app.db.models import Catalog
from app.services.mcp_core import (
    MCPAuditLog,
    TOOL_GROUPS,
    get_mcp_config,
    normalize_mcp_config,
    save_mcp_config,
)
from app.security.auth import require_admin
from app.services.realtime import hub

router = APIRouter(
    prefix="/api/mcp",
    tags=["MCP"],
    dependencies=[Depends(require_admin)],
)


class MCPSettingsPayload(BaseModel):
    """Partial settings update; omitted fields retain their persisted values."""

    model_config = ConfigDict(extra="forbid")

    mcp_enabled: bool | None = None
    hide_nsfw: bool | None = None
    allow_image_preview: bool | None = None
    allowed_folders: list[str] | None = None
    tools_permissions: dict[str, bool] | None = None


@router.get("/settings")
def read_mcp_settings(request: Request) -> dict[str, Any]:
    """Return MCP state, indexed folders, permissions and local client launch details."""
    config = get_mcp_config()
    # The settings page is served by the frontend port (e.g. 7261), but
    # the MCP ASGI apps are mounted only on the backend/API server. Advertise
    # that backend port explicitly instead of reusing the browser's Host header.
    from app.api.routes import _get_network_config
    from app.services.mcp_endpoint import build_backend_mcp_origin
    network = _get_network_config()
    base_url = build_backend_mcp_origin(
        request.url.scheme,
        request.url.hostname or "127.0.0.1",
        int(network["api_port"]),
    )

    project_root = Path(
        os.environ.get("ROSH_PROJECT_ROOT") or Path(__file__).resolve().parents[3]
    ).expanduser().resolve()
    backend_root = project_root / "backend"
    windows_python = backend_root / ".venv" / "Scripts" / "python.exe"
    unix_python = backend_root / ".venv" / "bin" / "python"
    preferred_python = windows_python if windows_python.is_file() else unix_python
    python_executable = str(preferred_python if preferred_python.is_file() else Path(sys.executable).resolve())

    with SessionLocal() as db:
        catalogs = db.scalars(select(Catalog).order_by(Catalog.name)).all()
        folders = [
            {"id": int(catalog.id), "name": catalog.name, "path": str(Path(catalog.path).resolve())}
            for catalog in catalogs
        ]

    return {
        "settings": config,
        "server": {
            "running": True,
            "enabled": bool(config["mcp_enabled"]),
            "status": "active" if config["mcp_enabled"] else "stopped",
            "transport": "SSE + Streamable HTTP + stdio",
        },
        "sse_url": f"{base_url}/mcp/sse",
        "streamable_http_url": f"{base_url}/mcp/streamable/mcp",
        "python_executable": python_executable,
        "project_root": str(project_root),
        "backend_root": str(backend_root),
        "folders": folders,
        "tool_groups": TOOL_GROUPS,
    }


@router.post("/settings")
def update_mcp_settings(payload: MCPSettingsPayload) -> dict[str, Any]:
    """Save settings, validating the selectable roots against indexed GraphSieve catalogs."""
    updates = {
        key: value
        for key, value in payload.model_dump(exclude_unset=True).items()
        if value is not None
    }
    if "allowed_folders" in updates:
        with SessionLocal() as db:
            indexed_paths = {
                str(Path(path).expanduser().resolve())
                for path in db.scalars(select(Catalog.path)).all()
            }
        requested = {
            str(Path(path).expanduser().resolve())
            for path in (updates.get("allowed_folders") or [])
            if str(path).strip()
        }
        unknown = sorted(requested - indexed_paths)
        if unknown:
            raise HTTPException(
                status_code=400,
                detail="Разрешённые каталоги должны быть подключёнными каталогами GraphSieve: "
                + "; ".join(unknown[:5]),
            )
        updates["allowed_folders"] = sorted(requested)

    try:
        current = get_mcp_config()
        merged = {**current, **updates}
        if isinstance(updates.get("tools_permissions"), dict):
            merged["tools_permissions"] = {
                **current["tools_permissions"],
                **updates["tools_permissions"],
            }
        saved = save_mcp_config(merged)
        try:
            hub.publish_threadsafe({
                "type": "settings.updated",
                "source": "mcp",
                "keys": sorted(str(key) for key in updates),
            })
        except Exception:
            pass
        return {"ok": True, "settings": saved}
    except (TypeError, ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/logs")
def read_mcp_logs() -> list[dict[str, Any]]:
    """Return the latest 100 MCP audit records, newest first."""
    with SessionLocal() as db:
        rows = db.scalars(
            select(MCPAuditLog).order_by(MCPAuditLog.id.desc()).limit(100)
        ).all()
        return [
            {
                "id": int(row.id),
                "timestamp": row.timestamp.isoformat() if row.timestamp else None,
                "tool_name": row.tool_name,
                "arguments": _decode_arguments(row.arguments_json),
                "status": row.status,
                "execution_time_ms": int(row.execution_time_ms or 0),
            }
            for row in rows
        ]


def _decode_arguments(value: str) -> dict[str, Any]:
    """Decode audit arguments safely for the settings UI."""
    import json

    try:
        decoded = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return decoded if isinstance(decoded, dict) else {"value": decoded}


@router.delete("/logs")
def clear_mcp_logs() -> dict[str, Any]:
    """Remove all MCP audit rows without changing MCP server settings."""
    with SessionLocal() as db:
        result = db.execute(delete(MCPAuditLog))
        db.commit()
        return {"ok": True, "deleted": int(result.rowcount or 0)}
