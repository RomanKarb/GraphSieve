# SPDX-License-Identifier: GPL-3.0-only
"""Shared scoring and normalization helpers for multimodal media indexing."""
from __future__ import annotations
import hashlib
import json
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


NSFW_SCORING_REVISION = "hybrid-evidence-v2"
_PROTECTED_ADULT_SOURCES = {"reviewed", "manual", "folder", "group"}


def nudenet_job_fingerprint(
    content_fingerprint: Any,
    *,
    nudenet_threshold: Any,
    nsfw_score_threshold: Any,
    enable_ollama_nsfw_review: Any,
    nsfw_ollama_full_check: Any,
) -> str:
    """One canonical fingerprint shared by the hash and NudeNet queue writers."""
    payload = (
        f"{content_fingerprint}|revision:{NSFW_SCORING_REVISION}"
        f"|nudenet:{nudenet_threshold}|nsfw:{nsfw_score_threshold}"
        f"|vision:{bool(enable_ollama_nsfw_review)}:{bool(nsfw_ollama_full_check)}"
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _confidence(value: Any) -> float:
    try:
        result = float(value or 0.0)
        if result > 1.0 and result <= 100.0:
            result /= 100.0
        return round(max(0.0, min(1.0, result)), 4)
    except (TypeError, ValueError):
        return 0.0


def should_review_nsfw_score(
    nudenet_score: Any, *, enabled: bool = True, full_check: bool = False
) -> bool:
    """Review every meaningful NudeNet signal, including strong scores above 75."""
    return bool(enabled and (full_check or clamp_score(nudenet_score) >= 20.0))


def load_adult_ai_vote(source_metadata: Any, raw_response: Any = "") -> dict | None:
    """Read Stage-4 evidence from metadata, then recover legacy raw Ollama JSON if needed."""
    vote = None
    try:
        metadata = json.loads(source_metadata or "{}") if isinstance(source_metadata, str) else source_metadata
    except (TypeError, ValueError):
        metadata = {}
    if isinstance(metadata, dict):
        candidate = metadata.get("adult_ai_vote")
        if isinstance(candidate, dict) and "adult_content" in candidate:
            vote = candidate

    if vote is None:
        raw = str(raw_response or "")[:24000].strip()
        if raw:
            candidates = [raw]
            first, last = raw.find("{"), raw.rfind("}")
            if first >= 0 and last >= first:
                candidates.append(raw[first:last + 1])
            for candidate in candidates:
                try:
                    parsed = json.loads(candidate)
                except (TypeError, ValueError):
                    continue
                if isinstance(parsed, dict) and "adult_content" in parsed:
                    vote = {
                        "adult_content": parsed.get("adult_content"),
                        "confidence": parsed.get("adult_confidence", parsed.get("confidence", 0.0)),
                        "reason": parsed.get("adult_reason", parsed.get("reason", "")),
                    }
                    break
            if vote is None:
                flag_match = re.search(
                    r'["\']adult_content["\']\s*:\s*(true|false|1|0)',
                    raw,
                    flags=re.IGNORECASE,
                )
                if flag_match:
                    confidence_match = re.search(
                        r'["\'](?:adult_confidence|confidence)["\']\s*:\s*([0-9]+(?:\.[0-9]+)?)',
                        raw,
                        flags=re.IGNORECASE,
                    )
                    reason_match = re.search(
                        r'["\'](?:adult_reason|reason)["\']\s*:\s*["\']([^"\']{0,500})',
                        raw,
                        flags=re.IGNORECASE,
                    )
                    vote = {
                        "adult_content": flag_match.group(1).casefold() in {"true", "1"},
                        "confidence": confidence_match.group(1) if confidence_match else 0.0,
                        "reason": reason_match.group(1) if reason_match else "",
                    }
    if vote is None:
        return None

    raw_flag = vote.get("adult_content")
    if isinstance(raw_flag, bool):
        flag = raw_flag
    else:
        flag = str(raw_flag or "").strip().casefold() in {"1", "true", "yes", "да", "adult", "nsfw"}
    return {
        "adult_content": flag,
        "confidence": _confidence(vote.get("confidence")),
        "reason": str(vote.get("reason") or "")[:500],
    }


def store_adult_ai_vote(
    source_metadata: Any, adult_content: Any, confidence: Any, reason: Any = ""
) -> str:
    """Persist Stage-4 evidence without replacing EXIF or other source metadata."""
    try:
        metadata = json.loads(source_metadata or "{}") if isinstance(source_metadata, str) else source_metadata
    except (TypeError, ValueError):
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    metadata = dict(metadata)
    flag = adult_content if isinstance(adult_content, bool) else (
        str(adult_content or "").strip().casefold() in {"1", "true", "yes", "да", "adult", "nsfw"}
    )
    vote = {
        "adult_content": bool(flag),
        "confidence": _confidence(confidence),
        "reason": str(reason or "")[:500],
    }
    metadata["adult_ai_vote"] = vote
    encoded = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
    if len(encoded) > 24000:
        compact = {"adult_ai_vote": vote}
        audit = metadata.get("vision_face_audit")
        if isinstance(audit, dict):
            compact["vision_face_audit"] = audit
        for key, value in metadata.items():
            if key in compact:
                continue
            candidate = {**compact, str(key): value}
            if len(json.dumps(candidate, ensure_ascii=False, separators=(",", ":"))) <= 24000:
                compact = candidate
        encoded = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
    return encoded


def resolve_adult_evidence(
    nudenet_score: Any,
    ai_adult_content: Any = False,
    ai_confidence: Any = 0.0,
    *,
    nudenet_threshold: Any = 60.0,
    ai_threshold: Any = 0.86,
    corroboration_nudenet_score: Any = 20.0,
    corroboration_ai_confidence: Any = 0.60,
    llm_confidence: Any = 0.0,
) -> dict:
    """Resolve two independent adult signals without promoting either weak vote alone."""
    nude = clamp_score(nudenet_score)
    try:
        threshold = max(0.0, min(100.0, float(nudenet_threshold)))
    except (TypeError, ValueError):
        threshold = 60.0
    try:
        ai_limit = max(0.0, min(1.0, float(ai_threshold)))
    except (TypeError, ValueError):
        ai_limit = 0.86
    ai_flag = bool(ai_adult_content)
    ai_conf = _confidence(ai_confidence)
    llm_conf = _confidence(llm_confidence)
    nudenet_positive = nude >= threshold
    ai_strong = ai_flag and ai_conf >= ai_limit
    ai_corroborated = (
        ai_flag
        and ai_conf >= _confidence(corroboration_ai_confidence)
        and nude >= clamp_score(corroboration_nudenet_score)
    )
    is_adult = bool(nudenet_positive or ai_strong or ai_corroborated)
    confirmed = bool(ai_strong or (nudenet_positive and llm_conf >= 0.90))
    return {
        "is_adult": is_adult,
        "confirmed": confirmed,
        "classification": "confirmed" if confirmed else "suspected" if is_adult else "safe",
        "nudenet_positive": nudenet_positive,
        "ai_strong": ai_strong,
        "ai_corroborated": ai_corroborated,
        "ai_confidence": ai_conf,
        "nudenet_score": nude,
    }


def apply_ai_adult_vote(
    media: Any,
    adult_content: Any,
    confidence: Any,
    *,
    adult_threshold: Any = 0.86,
    nudenet_threshold: Any = 60.0,
    enabled: bool = True,
    path_hint: bool = False,
    reason: Any = "",
) -> bool:
    """Apply Stage-4 output without erasing independently confirmed NudeNet evidence."""
    source = str(getattr(media, "adult_source", "") or "").casefold()
    if source in _PROTECTED_ADULT_SOURCES:
        return False

    ai_flag = bool(adult_content)
    ai_conf = _confidence(confidence)
    detector_score = clamp_score(getattr(media, "nsfw_final_score", 0.0))
    try:
        detector_threshold = max(0.0, min(100.0, float(nudenet_threshold)))
    except (TypeError, ValueError):
        detector_threshold = 60.0
    detector_positive = bool(getattr(media, "is_nsfw", False)) or detector_score >= detector_threshold
    corroborated = ai_flag and ai_conf >= 0.60 and detector_score >= 20.0
    detector_positive = detector_positive or corroborated

    if path_hint:
        media.is_adult = True
        media.adult_classification = "confirmed"
        media.adult_confidence = 1.0
        media.adult_reason = "Обнаружен маркер 18+ в пути каталога."
        media.adult_source = "folder"
        return True

    if not enabled:
        return False

    try:
        ai_limit = max(0.0, min(1.0, float(adult_threshold)))
    except (TypeError, ValueError):
        ai_limit = 0.86

    clean_reason = str(reason or "")[:1000]
    if ai_flag and ai_conf >= ai_limit:
        media.is_adult = True
        media.adult_classification = "confirmed"
        media.adult_confidence = max(ai_conf, detector_score / 100.0 if detector_positive else 0.0)
        media.adult_reason = clean_reason or "Автоматическая локальная классификация AI."
        media.adult_source = "hybrid_nsfw" if detector_positive else "ai"
    elif detector_positive:
        media.is_adult = True
        if str(getattr(media, "adult_classification", "") or "") not in {"confirmed", "suspected"}:
            media.adult_classification = "suspected"
        media.adult_confidence = max(
            _confidence(getattr(media, "adult_confidence", 0.0)),
            detector_score / 100.0,
        )
        if source not in {"nudenet_score", "hybrid_nsfw"}:
            media.adult_source = "hybrid_nsfw" if float(getattr(media, "nsfw_llm_score", 0.0) or 0.0) > 0 else "nudenet_score"
        if clean_reason and not getattr(media, "adult_reason", ""):
            media.adult_reason = clean_reason
        elif not getattr(media, "adult_reason", ""):
            media.adult_reason = "Положительное обнаружение NudeNet сохранено при записи результата Vision."
    else:
        # A weak Stage-4-only positive remains evidence, not an adult classification.
        # The independent vote stays in source_metadata for the NudeNet corroboration pass.
        media.is_adult = False
        media.adult_classification = "safe"
        media.adult_confidence = ai_conf
        media.adult_reason = clean_reason or "Сигнал ниже порога классификации 18+."
        media.adult_source = "ai_below_threshold"
    return True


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
