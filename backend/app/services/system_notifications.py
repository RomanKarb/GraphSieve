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
_DEFAULTS = {"enabled": False}


def _preferences_path() -> Path:
    path = resolve_data_path(settings.data_dir) / "system_notifications.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _state_path() -> Path:
    path = resolve_data_path(settings.data_dir) / "analysis_notification_state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def notification_preferences_path() -> Path:
    """Expose the resolved preference file to the updater's PowerShell fallback."""
    return _preferences_path()


def get_notification_settings() -> dict[str, bool]:
    """Return one master switch for every GraphSieve Windows toast.

    Older releases stored only analysis_complete. Migrate that value to the
    global switch so an existing opt-in is preserved.
    """
    value: dict[str, Any] = dict(_DEFAULTS)
    try:
        stored = json.loads(_preferences_path().read_text(encoding="utf-8"))
        if isinstance(stored, dict):
            value.update(stored)
            if "enabled" not in stored:
                value["enabled"] = bool(stored.get("analysis_complete", False))
    except (OSError, ValueError, TypeError):
        pass
    return {"enabled": bool(value.get("enabled", False))}


def save_notification_settings(payload: dict[str, Any]) -> dict[str, bool]:
    """Persist one global Windows-notifications preference."""
    value = {"enabled": bool(payload.get("enabled", payload.get("analysis_complete", False)))}
    path = _preferences_path()
    temporary = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return value


def notify_analysis_completed(
    scope_key: str,
    signature: str,
    *,
    title: str,
    message: str,
) -> bool:
    """Send one native toast for a completed run, even across backend restarts."""
    if os.name != "nt" or not get_notification_settings()["enabled"]:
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


def notify_update_completed(version: str, attempt_id: str) -> str:
    """Send one successful-update toast through the same global Windows switch."""
    if os.name != "nt" or not get_notification_settings()["enabled"]:
        return "disabled"

    safe_version = str(version or "").strip()[:64]
    safe_attempt = str(attempt_id or "").strip()[:160]
    if not safe_version or not safe_attempt:
        return "invalid"

    with _lock:
        try:
            state_path = _update_state_path()
            state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
            if not isinstance(state, dict):
                state = {}
            if state.get(safe_attempt) == safe_version:
                return "duplicate"
        except (OSError, ValueError, TypeError):
            state = {}

        try:
            from winotify import Notification

            toast = Notification(
                app_id="GraphSieve",
                title="Обновление успешно установлено",
                msg=f"GraphSieve успешно обновлена до версии {safe_version} и готова к работе.",
            )
            toast.show()
        except Exception:
            logger.exception("Could not display the GraphSieve Windows update notification.")
            return "failed"

        state[safe_attempt] = safe_version
        try:
            state_path = _update_state_path()
            temporary = state_path.with_name(
                state_path.name + f".{os.getpid()}.{threading.get_ident()}.tmp"
            )
            try:
                temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(temporary, state_path)
            finally:
                temporary.unlink(missing_ok=True)
        except OSError:
            # The toast was already submitted successfully. Do not send it twice
            # merely because persisting the duplicate-suppression marker failed.
            logger.exception("Could not persist the GraphSieve update-notification marker.")
        return "shown"



def notify_update_result(status: str, version: str, attempt_id: str, message: str = "") -> str:
    """Send one Windows toast for any terminal updater outcome."""
    if os.name != "nt" or not get_notification_settings()["enabled"]:
        return "disabled"
    safe_status = str(status or "").strip().lower()[:32]
    safe_version = str(version or "unknown").strip()[:64]
    safe_attempt = str(attempt_id or "").strip()[:160]
    if safe_status not in {"completed", "rolled_back", "failed", "restored"} or not safe_attempt:
        return "invalid"
    titles = {
        "completed": "Обновление успешно установлено",
        "rolled_back": "Обновление не удалось — версия восстановлена",
        "failed": "Ошибка обновления GraphSieve",
        "restored": "Рабочая версия GraphSieve восстановлена",
    }
    defaults = {
        "completed": f"GraphSieve обновлена до версии {safe_version} и готова к работе.",
        "rolled_back": f"Установка {safe_version} не прошла проверку. Предыдущая рабочая версия восстановлена.",
        "failed": f"Не удалось установить GraphSieve {safe_version}. Требуется проверка журнала обновления.",
        "restored": f"GraphSieve восстановлена до рабочей версии {safe_version}.",
    }
    safe_message = str(message or defaults[safe_status]).strip()[:500]
    signature = f"{safe_status}:{safe_version}"
    with _lock:
        try:
            state_path = _update_state_path()
            state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
            if not isinstance(state, dict):
                state = {}
            if state.get(safe_attempt) == signature:
                return "duplicate"
        except (OSError, ValueError, TypeError):
            state = {}
        try:
            from winotify import Notification
            Notification(app_id="GraphSieve", title=titles[safe_status], msg=safe_message).show()
        except Exception:
            logger.exception("Could not display the GraphSieve Windows update notification.")
            return "failed"
        state[safe_attempt] = signature
        try:
            state_path = _update_state_path()
            temporary = state_path.with_name(state_path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(temporary, state_path)
            finally:
                temporary.unlink(missing_ok=True)
        except OSError:
            logger.exception("Could not persist the GraphSieve update-notification marker.")
        return "shown"


def _update_state_path() -> Path:
    path = resolve_data_path(settings.data_dir) / "update_notification_state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path
