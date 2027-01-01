# SPDX-License-Identifier: GPL-3.0-only
"""Shared scoring and normalization helpers for multimodal media indexing."""
from __future__ import annotations
import re
from typing import Any

_EXPLICIT_LABELS = {
    "FEMALE_GENITALIA_EXPOSED": 1.0, "MALE_GENITALIA_EXPOSED": 1.0,
    "ANUS_EXPOSED": 1.0, "FEMALE_BREAST_EXPOSED": 0.94,
    "BUTTOCKS_EXPOSED": 0.78,
}
_PARTIAL_LABELS = {
    "BELLY_EXPOSED": 0.18, "ARMPITS_EXPOSED": 0.08, "FEET_EXPOSED": 0.02,
    "FEMALE_BREAST_COVERED": 0.12, "BUTTOCKS_COVERED": 0.10,
    "FEMALE_GENITALIA_COVERED": 0.08, "ANUS_COVERED": 0.08,
}
_SAFE_CATEGORIES = {
    "safe", "безопасно", "beach_sport", "beach", "пляж/спорт", "спорт",
    "art", "искусство", "meme", "мем", "ordinary", "обычный",
}
_EXPLICIT_CATEGORIES = {
    "explicit", "explicit_nudity", "adult", "эротика", "явный контент 18+",
    "порнография", "nude", "nsfw",
}


def clamp_score(value: Any) -> float:
    try:
        return round(max(0.0, min(100.0, float(value or 0.0))), 2)
    except (TypeError, ValueError):
        return 0.0


def nudenet_risk_score(detections: list[dict] | None) -> float:
    """Translate NudeNet class confidence into an explainable 0..100 risk score."""
    scores = []
    for item in detections or []:
        label = str(item.get("label") or item.get("class") or "").upper()
        try:
            confidence = max(0.0, min(1.0, float(item.get("score") or 0.0)))
        except (TypeError, ValueError):
            continue
        weight = _EXPLICIT_LABELS.get(label, _PARTIAL_LABELS.get(label, 0.0))
        if weight:
            scores.append(100.0 * confidence * weight)
    return clamp_score(max(scores, default=0.0))


def combine_nsfw_scores(nudenet_score: Any, llm_score: Any = None,
                        llm_confidence: Any = 0.0, category: str = "",
                        *, full_check: bool = False, threshold: float = 60.0) -> float:
    """Fuse both voters with high-confidence overrides for explicit or safe contexts."""
    nude = clamp_score(nudenet_score)
    if llm_score is None:
        return nude
    vision = clamp_score(llm_score)
    try:
        confidence = max(0.0, min(1.0, float(llm_confidence or 0.0)))
        if confidence > 1.0:
            confidence /= 100.0
    except (TypeError, ValueError):
        confidence = 0.0
    category_key = str(category or "").strip().casefold()
    if confidence >= 0.90 and (category_key in _EXPLICIT_CATEGORIES or vision >= 85.0):
        return clamp_score(max(85.0, vision))
    if confidence >= 0.95 and category_key in _SAFE_CATEGORIES:
        safe_ceiling = max(0.0, min(100.0, float(threshold)) - 1.0)
        return clamp_score(min(nude, vision, safe_ceiling))
    if full_check or 20.0 <= nude <= 75.0:
        return clamp_score(nude * 0.45 + vision * 0.55)
    return nude


def _transcript_timecode_seconds(value: str) -> float | None:
    """Convert M:SS[.mmm] or H:MM:SS[.mmm] into seconds."""
    try:
        parts = value.replace(",", ".").split(":")
        if len(parts) == 2:
            minutes, seconds = parts
            if int(seconds.split(".")[0]) >= 60:
                return None
            return float(int(minutes) * 60 + float(seconds))
        if len(parts) == 3:
            hours, minutes, seconds = parts
            if int(minutes) >= 60 or int(seconds.split(".")[0]) >= 60:
                return None
            return float(int(hours) * 3600 + int(minutes) * 60 + float(seconds))
    except (TypeError, ValueError):
        return None
    return None


def parse_transcript_segments(media_id: int, transcript: str) -> list[dict]:
    """Parse timestamped Whisper text, including legacy inline and start-only formats."""
    source = re.sub(r"^\s*\[language\s*:\s*[^\]]+\]\s*", "", str(transcript or ""), count=1, flags=re.IGNORECASE)
    segments: list[dict] = []

    # Canonical faster-whisper / WhisperX format. Older records may contain
    # several timestamped chunks on one line, so parse globally, not line-by-line.
    interval_pattern = re.compile(
        r"(?<![\w.])(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?):\s*(?:\[([^\]]+)\]\s*)?"
    )
    interval_matches = list(interval_pattern.finditer(source))
    if interval_matches:
        for index, match in enumerate(interval_matches):
            start, end = float(match.group(1)), float(match.group(2))
            if end < start:
                continue
            text_end = interval_matches[index + 1].start() if index + 1 < len(interval_matches) else len(source)
            chunk = source[match.end():text_end].splitlines()
            spoken = chunk[0].strip() if chunk else ""
            if not spoken:
                continue
            segments.append({
                "id": f"{int(media_id)}:{start:.3f}:{index}", "media_id": int(media_id),
                "start_seconds": start, "end_seconds": end, "text": spoken,
                "speaker": (match.group(3) or "").strip()[:80],
            })
        return segments

    # Legacy Whisper.cpp/VTT-like exports may concatenate cues as
    # "0:07Text...0:10Next text", without a hyphen or separator.
    start_pattern = re.compile(
        r"(?<![\d:])(\d{1,2}:([0-5]\d)(?:[.,]\d{1,3})?)(?=\s*[^\d\s])\s*"
    )
    starts = list(start_pattern.finditer(source))
    for index, match in enumerate(starts):
        start = _transcript_timecode_seconds(match.group(1))
        if start is None:
            continue
        text_end = starts[index + 1].start() if index + 1 < len(starts) else len(source)
            chunk = source[match.end():text_end].splitlines()
            spoken = chunk[0].strip() if chunk else ""
        if not spoken:
            continue
        next_start = _transcript_timecode_seconds(starts[index + 1].group(1)) if index + 1 < len(starts) else start
        end = max(start, next_start if next_start is not None else start)
        segments.append({
            "id": f"{int(media_id)}:{start:.3f}:{index}", "media_id": int(media_id),
            "start_seconds": start, "end_seconds": end, "text": spoken, "speaker": "",
        })
    return segments
