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


def parse_transcript_segments(media_id: int, transcript: str) -> list[dict]:
    """Parse GraphSieve's stored Whisper timestamp and speaker representation."""
    segments: list[dict] = []
    pattern = re.compile(r"^\s*(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?):\s*(?:\[([^\]]+)\]\s*)?(.*)$")
    for index, line in enumerate(str(transcript or "").splitlines()):
        match = pattern.match(line)
        if not match:
            continue
        start, end = float(match.group(1)), float(match.group(2))
        if end < start:
            continue
        text = (match.group(4) or "").strip()
        if not text:
            continue
        segments.append({
            "id": f"{int(media_id)}:{start:.3f}:{index}", "media_id": int(media_id),
            "start_seconds": start, "end_seconds": end, "text": text,
            "speaker": (match.group(3) or "").strip()[:80],
        })
    return segments
