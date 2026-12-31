# SPDX-License-Identifier: GPL-3.0-only
"""Durable, cross-process progress state for the GraphSieve updater.

The supervisor, handoff helper and standalone WebSocket bridge all share this
small JSON protocol. Writes are atomic so a browser can reconnect at any point.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ACTIVE_STATUSES = {"installing", "rolling_back"}
TERMINAL_STATUSES = {"completed", "rolled_back", "failed", "restored"}
PROGRESS_SCHEMA = 1


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def progress_path(service_dir: str | Path) -> Path:
    return Path(service_dir) / "update-progress.json"


def read_update_progress(service_dir: str | Path) -> dict[str, Any] | None:
    try:
        value = json.loads(progress_path(service_dir).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def write_update_progress(service_dir: str | Path, payload: dict[str, Any]) -> dict[str, Any]:
    """Merge a progress event into the durable state and atomically publish it.

    Progress for one attempt never moves backwards. A terminal state cannot be
    replaced by a late heartbeat from an older worker.
    """
    if not isinstance(payload, dict):
        raise TypeError("Update progress payload must be a dictionary.")

    service_dir = Path(service_dir)
    service_dir.mkdir(parents=True, exist_ok=True)
    path = progress_path(service_dir)
    attempt_id = str(payload.get("attempt_id") or "").strip()
    if not attempt_id:
        raise ValueError("Update progress requires attempt_id.")

    previous = read_update_progress(service_dir) or {}
    same_attempt = str(previous.get("attempt_id") or "") == attempt_id
    if not same_attempt:
        previous = {}

    previous_status = str(previous.get("status") or "")
    next_status = str(payload.get("status") or previous_status or "installing")
    if same_attempt and previous_status in TERMINAL_STATUSES and next_status in ACTIVE_STATUSES:
        return previous

    merged: dict[str, Any] = {
        **previous,
        **payload,
        "schema": PROGRESS_SCHEMA,
        "attempt_id": attempt_id,
        "status": next_status,
        "updated_at": utc_now(),
    }
    merged.setdefault("started_at", previous.get("started_at") or merged["updated_at"])

    raw_percent = payload.get("progress_percent", previous.get("progress_percent"))
    if raw_percent is None:
        merged["progress_percent"] = previous.get("progress_percent")
        merged["progress_determinate"] = False
    else:
        try:
            numeric_percent = max(0, min(100, int(round(float(raw_percent)))))
        except (TypeError, ValueError, OverflowError):
            numeric_percent = previous.get("progress_percent")
        if same_attempt and previous_status in ACTIVE_STATUSES and next_status in ACTIVE_STATUSES:
            try:
                numeric_percent = max(int(previous.get("progress_percent") or 0), int(numeric_percent))
            except (TypeError, ValueError, OverflowError):
                pass
        merged["progress_percent"] = numeric_percent
        merged["progress_determinate"] = True

    for key, limit in (("message", 1000), ("phase_label", 160), ("detail", 1000), ("last_output", 1200)):
        if key in merged and merged[key] is not None:
            merged[key] = str(merged[key])[:limit]

    if next_status in TERMINAL_STATUSES:
        merged["completed_at"] = payload.get("completed_at") or utc_now()
        merged["progress_percent"] = 100 if next_status in {"completed", "rolled_back", "restored"} else merged.get("progress_percent")
        merged["progress_determinate"] = merged["progress_percent"] is not None
    else:
        merged.pop("completed_at", None)

    temporary = path.with_name(path.name + f".{os.getpid()}.{time.time_ns()}.tmp")
    try:
        temporary.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return merged


def public_update_progress(value: dict[str, Any] | None) -> dict[str, Any] | None:
    """Remove the one-time WebSocket secret before exposing progress to the UI."""
    if not isinstance(value, dict):
        return None
    return {key: item for key, item in value.items() if key != "status_ws_token"}
