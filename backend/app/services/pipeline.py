# SPDX-License-Identifier: GPL-3.0-only
"""Shared canonical media pipeline stages and legacy error-stage inference."""
from __future__ import annotations

IMAGE_PIPELINE = (
    "metadata",
    "preprocessing",
    "ocr",
    "visual_analysis",
    "summarization",
    "grouping",
    "embedding",
    "graph",
)

VIDEO_PIPELINE = (
    "metadata",
    "transcription",
    "video_frames",
    "ocr",
    "visual_analysis",
    "summarization",
    "grouping",
    "embedding",
    "graph",
)

STAGE_LABELS = {
    "metadata": "Метаданные и GPS / дата съёмки",
    "preprocessing": "Подготовка изображения и превью",
    "transcription": "Whisper — речь и субтитры с таймкодами",
    "video_frames": "Извлечение и отбор кадров видео",
    "ocr": "OCR — распознавание текста",
    "visual_analysis": "Ollama Vision — визуальный анализ",
    "summarization": "Итоговая сводка и описание",
    "grouping": "Группы, события и классификация",
    "embedding": "Векторный / семантический индекс",
    "graph": "Граф связей",
}


def pipeline_stages(media_type: str) -> tuple[str, ...]:
    return VIDEO_PIPELINE if str(media_type or "").casefold() == "video" else IMAGE_PIPELINE


def infer_legacy_failed_stage(error: str, media_type: str) -> str | None:
    """Best-effort stage inference for old jobs created before the stage ledger."""
    value = str(error or "").casefold()
    if any(token in value for token in ("whisper", "transcrib", "ctranslate2", "faster-whisper")):
        return "transcription" if media_type == "video" else None
    if any(token in value for token in ("tesseract", "ocr", "распознаван")):
        return "ocr"
    if any(token in value for token in ("embedding", "/api/embed", "вектор")):
        return "embedding"
    if any(token in value for token in ("graph", "neo4j", "граф")):
        return "graph"
    if any(token in value for token in ("/api/generate", "/api/chat", "ollama", "model not found", "модель не найдена")):
        return "visual_analysis"
    return None
