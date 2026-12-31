# SPDX-License-Identifier: GPL-3.0-only
"""Local Windows desktop notifications for completed GraphSieve analysis runs."""
from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any

from app.core.config import resolve_data_path, settings

logger = logging.getLogger(__name__)
_lock = threading.Lock()
_DEFAULTS = {"analysis_complete": False}


def _preferences_path() -> Path:
    path = resolve_data_path(settings.data_dir) / "system_notifications.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _state_path() -> Path:
    path = resolve_data_path(settings.data_dir) / "analysis_notification_state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def get_notification_settings() -> dict[str, bool]:
    value: dict[str, Any] = dict(_DEFAULTS)
    try:
        stored = json.loads(_preferences_path().read_text(encoding="utf-8"))
        if isinstance(stored, dict):
            value.update(stored)
    except (OSError, ValueError, TypeError):
        pass
    return {"analysis_complete": bool(value.get("analysis_complete", False))}


def save_notification_settings(payload: dict[str, Any]) -> dict[str, bool]:
    value = {"analysis_complete": bool(payload.get("analysis_complete", False))}
    path = _preferences_path()
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)
    return value


def notify_analysis_completed(
    scope_key: str,
    signature: str,
    *,
    title: str,
    message: str,
) -> bool:
    """Send one native toast for a completed run, even across backend restarts."""
    if os.name != "nt" or not get_notification_settings()["analysis_complete"]:
        return False

    safe_scope = str(scope_key or "library")[:160]
    safe_signature = str(signature or "")[:128]
    if not safe_signature:
        return False

    with _lock:
        try:
            state_path = _state_path()
            state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
            if not isinstance(state, dict):
                state = {}
            if state.get(safe_scope) == safe_signature:
                return False
        except (OSError, ValueError, TypeError):
            state = {}

        try:
            from winotify import Notification

            toast = Notification(
                app_id="GraphSieve",
                title=str(title or "GraphSieve")[:128],
                msg=str(message or "Анализ завершён.")[:500],
            )
            toast.show()
        except Exception:
            logger.exception("Could not display the GraphSieve Windows completion notification.")
            return False

        # Persist only after the toast call succeeds; a transient notification
        # failure must not permanently suppress the completion alert.
        state[safe_scope] = safe_signature
        try:
            state_path = _state_path()
            temporary = state_path.with_suffix(state_path.suffix + ".tmp")
            temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temporary, state_path)
        except OSError:
            logger.exception("Could not persist the GraphSieve completion notification marker.")
        return True
