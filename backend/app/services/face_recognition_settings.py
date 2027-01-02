# SPDX-License-Identifier: GPL-3.0-only
"""Validated, database-backed settings for the face-recognition pipeline."""

from __future__ import annotations

import json
import math
import threading
from typing import Any

from app.core.config import settings
from app.db.database import SessionLocal
from app.db.models import FaceRecognitionSettings

DEFAULT_FACE_RECOGNITION_SETTINGS: dict[str, Any] = {
    "enabled": False,
    "video_enabled": False,
    "video_frame_limit": 4,
    "max_keyfaces_per_person": 2,
    "det_score": 0.68,
    "min_face_size_px": 28,
    "min_sharpness": 7.0,
    "similarity_threshold": 0.48,
    "min_appearances": 2,
}

_BOOL_KEYS = {"enabled", "video_enabled"}
_INT_RANGES = {
    "video_frame_limit": (1, 10),
    "max_keyfaces_per_person": (1, 2),
    "min_face_size_px": (24, 128),
    "min_appearances": (1, 5),
}
_FLOAT_RANGES = {
    "det_score": (0.40, 0.90),
    "min_sharpness": (0.0, 100.0),
    "similarity_threshold": (0.35, 0.70),
}
_LOCK = threading.RLock()
_CACHE: dict[str, Any] | None = None


def validate_face_recognition_settings(
    payload: dict[str, Any],
    current: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Strictly validate a partial update; reject unknown keys and out-of-range values."""
    if not isinstance(payload, dict):
        raise ValueError("Ожидается объект настроек распознавания лиц.")
    unknown = sorted(set(payload) - set(DEFAULT_FACE_RECOGNITION_SETTINGS))
    if unknown:
        raise ValueError("Неизвестные параметры распознавания лиц: " + ", ".join(unknown))

    result = dict(DEFAULT_FACE_RECOGNITION_SETTINGS)
    if current:
        result.update(current)

    for key, value in payload.items():
        if key in _BOOL_KEYS:
            if type(value) is not bool:
                raise ValueError(f"{key}: ожидается логическое значение.")
            result[key] = value
        elif key in _INT_RANGES:
            if type(value) is not int:
                raise ValueError(f"{key}: ожидается целое число.")
            low, high = _INT_RANGES[key]
            if not low <= value <= high:
                raise ValueError(f"{key}: допустимый диапазон {low}–{high}.")
            result[key] = value
        elif key in _FLOAT_RANGES:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{key}: ожидается число.")
            number = float(value)
            if not math.isfinite(number):
                raise ValueError(f"{key}: значение должно быть конечным числом.")
            low, high = _FLOAT_RANGES[key]
            if not low <= number <= high:
                raise ValueError(f"{key}: допустимый диапазон {low:.2f}–{high:.2f}.")
            result[key] = number
    return result


def _read_from_database() -> dict[str, Any]:
    row = None
    try:
        with SessionLocal() as db:
            row = db.get(FaceRecognitionSettings, 1)
            if row is None:
                value = dict(DEFAULT_FACE_RECOGNITION_SETTINGS)
            else:
                try:
                    stored = json.loads(row.config_json or "{}")
                    value = validate_face_recognition_settings(stored)
                except (TypeError, ValueError, json.JSONDecodeError):
                    value = dict(DEFAULT_FACE_RECOGNITION_SETTINGS)
    except Exception:
        # Helpers are also imported by offline unit tests before FastAPI has
        # created the application tables. Fall back safely until the DB is ready.
        value = dict(DEFAULT_FACE_RECOGNITION_SETTINGS)
        row = None
    # Migrate the legacy master switch only when this database has no
    # dedicated settings row. Once created, this structured row is authoritative.
    if row is None:
        value["enabled"] = bool(settings.enable_face_detection)
    return value


def get_face_recognition_settings(*, refresh: bool = False) -> dict[str, Any]:
    """Return a copy so callers cannot mutate the shared in-process snapshot."""
    global _CACHE
    with _LOCK:
        if _CACHE is None or refresh:
            _CACHE = _read_from_database()
        return dict(_CACHE)


def save_face_recognition_settings(payload: dict[str, Any]) -> dict[str, Any]:
    """Persist validated values atomically in the singleton SQLite settings row."""
    global _CACHE
    with _LOCK:
        current = get_face_recognition_settings(refresh=True)
        updated = validate_face_recognition_settings(payload, current)
        with SessionLocal() as db:
            row = db.get(FaceRecognitionSettings, 1)
            if row is None:
                row = FaceRecognitionSettings(id=1, config_json="{}")
                db.add(row)
            row.config_json = json.dumps(updated, ensure_ascii=False, sort_keys=True)
            db.commit()
        _CACHE = dict(updated)
        return dict(updated)


def reset_face_recognition_settings() -> dict[str, Any]:
    """Restore recommended values while preserving the user's master on/off choice."""
    current = get_face_recognition_settings()
    defaults = dict(DEFAULT_FACE_RECOGNITION_SETTINGS)
    defaults["enabled"] = bool(current["enabled"])
    return save_face_recognition_settings(defaults)


def invalidate_face_recognition_settings_cache() -> None:
    global _CACHE
    with _LOCK:
        _CACHE = None
