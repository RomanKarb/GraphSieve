# SPDX-License-Identifier: GPL-3.0-only
"""Safe runtime configuration handoff between the API and active analysis workers.

Analysis-affecting settings are persisted immediately but become visible to workers
only at durable operation boundaries. A running Ollama request therefore always
finishes with the model/options it started with.
"""
from __future__ import annotations

import logging
import threading
from typing import Any

from app.core.config import settings

logger = logging.getLogger(__name__)
_LOCK = threading.RLock()
_PENDING: dict[str, Any] = {}
_REVISION = 0

# Settings are grouped by the pipeline work they can affect. They are never
# hot-swapped in the middle of an operation; Processor applies them at its next
# safe checkpoint, after the current OCR/Whisper/Vision/embedding operation ends.
ANALYSIS_RUNTIME_KEYS = {
    "vision_model", "vision_image_size", "text_model", "chat_model",
    "embedding_model", "whisper_model", "video_frame_interval", "video_max_frames",
    "enable_ocr", "ocr_profile", "enable_face_detection",
    "enable_scene_detection", "scene_detection_threshold", "scene_min_seconds",
    "enable_perceptual_hash", "enable_nudenet", "nudenet_threshold",
    "nsfw_score_threshold", "enable_ollama_nsfw_review", "nsfw_ollama_full_check",
    "auto_classify_adult", "adult_classification_threshold", "enable_reverse_geocoding",
    "enable_siglip", "siglip_model", "siglip_device", "compute_device_mode",
    "resource_cpu_limit", "resource_memory_limit", "resource_gpu_free_mb",
    "pause_heavy_on_pressure", "low_resource_mode", "ollama_keep_alive",
    "vision_thinking", "assistant_thinking", "grouping_thinking",
    "auto_create_groups", "auto_fill_groups", "auto_grouping",
    "block_analysis_on_stage_errors",
}

_STAGE_CONFIG_KEYS = {
    "metadata": {"enable_reverse_geocoding", "enable_perceptual_hash"},
    "preprocessing": {"vision_image_size", "video_frame_interval", "video_max_frames", "enable_scene_detection", "scene_detection_threshold", "scene_min_seconds"},
    "transcription": {"whisper_model", "compute_device_mode", "resource_cpu_limit", "resource_memory_limit", "resource_gpu_free_mb"},
    "ocr": {"enable_ocr", "ocr_profile", "compute_device_mode"},
    "visual_analysis": {"vision_model", "vision_image_size", "vision_thinking", "ollama_keep_alive", "enable_ollama_nsfw_review", "nsfw_ollama_full_check", "nsfw_score_threshold", "auto_classify_adult", "adult_classification_threshold", "enable_nudenet", "nudenet_threshold"},
    "summarization": {"text_model", "chat_model", "vision_thinking", "ollama_keep_alive"},
    "grouping": {"auto_create_groups", "auto_fill_groups", "auto_grouping", "grouping_thinking", "text_model", "chat_model", "low_resource_mode", "block_analysis_on_stage_errors"},
    "embedding": {"embedding_model", "enable_siglip", "siglip_model", "siglip_device", "compute_device_mode"},
    "graph": {"auto_create_groups", "auto_fill_groups", "auto_grouping"},
    "stage_8_wait": {"enable_face_detection"},
}


def pending_config_snapshot() -> dict[str, Any]:
    with _LOCK:
        return dict(_PENDING)


def runtime_guard_status(current_stage: str | None = None) -> dict[str, Any]:
    with _LOCK:
        keys = sorted(_PENDING)
        affected = sorted(
            stage for stage, stage_keys in _STAGE_CONFIG_KEYS.items()
            if stage_keys.intersection(keys)
        )
        return {
            "pending": bool(keys),
            "pending_count": len(keys),
            "pending_keys": keys,
            "affected_stages": affected,
            "current_stage": str(current_stage or ""),
            "revision": _REVISION,
            "apply_policy": "next_safe_checkpoint",
            "message": (
                "Изменения сохранены и будут применены на безопасной границе текущей операции."
                if keys else "Все настройки анализа применены."
            ),
        }


def stage_runtime_config_changes(
    changes: dict[str, Any],
    deferred_keys: set[str] | frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Apply non-analysis settings now and stage analysis settings for a safe boundary."""
    global _REVISION
    with _LOCK:
        for key, value in changes.items():
            if key in deferred_keys:
                if getattr(settings, key, None) == value:
                    _PENDING.pop(key, None)
                else:
                    _PENDING[key] = value
            else:
                setattr(settings, key, value)
                _PENDING.pop(key, None)
        _REVISION += 1
        return dict(_PENDING)


def apply_pending_runtime_config() -> dict[str, Any]:
    """Atomically publish staged settings after the current worker operation completes."""
    global _REVISION
    with _LOCK:
        if not _PENDING:
            return {}
        changes = dict(_PENDING)
        previous = {key: getattr(settings, key, None) for key in changes}
        for key, value in changes.items():
            setattr(settings, key, value)
        try:
            from app.services.policy import save_config
            save_config()
        except Exception:
            for key, value in previous.items():
                setattr(settings, key, value)
            logger.exception("Could not commit staged analysis configuration; keeping it pending.")
            return {}

        _PENDING.clear()
        _REVISION += 1

        if "auto_fill_groups" in changes:
            try:
                from sqlalchemy import select
                from app.db.database import SessionLocal
                from app.db.models import Group
                with SessionLocal() as db:
                    groups = db.scalars(select(Group).where(
                        Group.kind == "semantic",
                        Group.is_auto_generated.is_(True),
                    )).all()
                    for group in groups:
                        group.auto_enabled = bool(settings.auto_fill_groups)
                    db.commit()
            except Exception:
                logger.exception("Could not synchronize generated groups after staged settings were applied.")

        siglip_keys = {"enable_siglip", "siglip_model", "siglip_device", "compute_device_mode"}
        if siglip_keys.intersection(changes):
            try:
                from app.services.siglip import siglip_encoder
                siglip_encoder.unload()
            except Exception:
                logger.warning("Could not refresh SigLIP after staged settings were applied.", exc_info=True)

        logger.info(
            "Applied staged analysis settings at a safe checkpoint: revision=%s keys=%s",
            _REVISION, ",".join(sorted(changes)),
        )
        return changes
