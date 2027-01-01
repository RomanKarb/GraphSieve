# SPDX-License-Identifier: GPL-3.0-only
"""Persisted workload presets and runtime policy helpers."""
from __future__ import annotations
import json
from pathlib import Path
from app.core.config import settings, resolve_data_path

PRESETS = {
    "server_full": {
        "label": "Сервер · автоматический",
        "description": "Постоянное наблюдение, новые папки и автоматический AI-анализ. Подходит для отдельного сервера.",
        "monitor_folders": True, "auto_discover_folders": True, "auto_ai_analysis": True,
        "auto_create_groups": True, "auto_fill_groups": True, "discovery_throttle_ms": 8,
        "low_resource_mode": False, "auto_grouping": True,
    },
    "balanced": {
        "label": "Сбалансированный",
        "description": "Следит за каталогами и анализирует новые материалы последовательно, без параллельной нагрузки на GPU.",
        "monitor_folders": True, "auto_discover_folders": True, "auto_ai_analysis": True,
        "auto_create_groups": True, "auto_fill_groups": True, "discovery_throttle_ms": 35,
        "low_resource_mode": True, "auto_grouping": True,
    },
    "quiet": {
        "label": "Тихий фон",
        "description": "Лёгкое наблюдение за изменениями и добавление метаданных. AI-анализ запускается вручную.",
        "monitor_folders": True, "auto_discover_folders": True, "auto_ai_analysis": False,
        "auto_create_groups": False, "auto_fill_groups": False, "discovery_throttle_ms": 120,
        "low_resource_mode": True, "auto_grouping": False,
    },
    "media_server": {
        "label": "Медиа-сервер",
        "description": "Быстро отдаёт уже добавленные материалы, фиксирует новые файлы без тяжёлого AI-анализа.",
        "monitor_folders": True, "auto_discover_folders": False, "auto_ai_analysis": False,
        "auto_create_groups": True, "auto_fill_groups": True, "discovery_throttle_ms": 150,
        "low_resource_mode": True, "auto_grouping": False,
    },
    "manual": {
        "label": "Ручной режим",
        "description": "Никакого постоянного наблюдения и автоматического AI. Сам добавляешь каталоги и запускаешь анализ.",
        "monitor_folders": False, "auto_discover_folders": False, "auto_ai_analysis": False,
        "auto_create_groups": False, "auto_fill_groups": False, "discovery_throttle_ms": 0,
        "low_resource_mode": True, "auto_grouping": False,
    },
}

POLICY_KEYS = {
    "workload_preset", "monitor_folders", "auto_discover_folders", "auto_ai_analysis",
    "auto_create_groups", "auto_fill_groups", "auto_classify_adult", "adult_classification_threshold",
    "adult_shield_enabled", "adult_password_required", "adult_visibility_mode", "adult_unlock_mode", "adult_unlock_minutes", "adult_settings_auth_mode", "discovery_throttle_ms",
    "monitor_debounce_seconds", "low_resource_mode", "full_scan_include_removable",
    "block_analysis_on_stage_errors", "hidden_album_unlock_mode", "hidden_album_unlock_minutes",
}
MODEL_KEYS = {
    "vision_model", "vision_image_size", "text_model", "chat_model", "embedding_model", "whisper_model", "video_frame_interval",
    "video_max_frames", "enable_ocr", "ocr_profile", "enable_face_detection", "auto_grouping",
    "enable_scene_detection", "scene_detection_threshold", "scene_min_seconds", "enable_perceptual_hash",
    "enable_nudenet", "nudenet_threshold", "nsfw_score_threshold",
    "enable_ollama_nsfw_review", "nsfw_ollama_full_check",
    "enable_reverse_geocoding", "enable_siglip", "siglip_model", "siglip_device", "compute_device_mode",
    "resource_cpu_limit", "resource_memory_limit", "resource_gpu_free_mb", "pause_heavy_on_pressure",
    "ollama_keep_alive", "vision_thinking", "assistant_thinking", "grouping_thinking",
}


def config_path() -> Path:
    path = resolve_data_path(settings.data_dir) / "model_config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def load_config() -> dict:
    path = config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_config(overrides: dict | None = None) -> None:
    path = config_path()
    payload = {key: getattr(settings, key) for key in MODEL_KEYS | POLICY_KEYS}
    if isinstance(overrides, dict):
        payload.update({key: value for key, value in overrides.items() if key in MODEL_KEYS | POLICY_KEYS})
    # Secrets are stored only as hashes. Never expose them from config APIs.
    payload["adult_vault_password_hash"] = getattr(settings, "adult_vault_password_hash", "")
    payload["adult_pin_hash"] = getattr(settings, "adult_pin_hash", "")
    payload["hidden_album_pin_hash"] = getattr(settings, "hidden_album_pin_hash", "")
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def public_config(overrides: dict | None = None) -> dict:
    data = {key: getattr(settings, key) for key in MODEL_KEYS | POLICY_KEYS}
    if isinstance(overrides, dict):
        data.update({key: value for key, value in overrides.items() if key in MODEL_KEYS | POLICY_KEYS})
    data["adult_vault_password_set"] = bool(getattr(settings, "adult_vault_password_hash", ""))
    data["presets"] = PRESETS
    return data


def apply_preset(name: str) -> dict:
    if name not in PRESETS:
        raise ValueError(f"Неизвестный пресет: {name}")
    values = PRESETS[name]
    settings.workload_preset = name
    for key, value in values.items():
        if key in POLICY_KEYS:
            setattr(settings, key, value)
    save_config()
    return public_config()
