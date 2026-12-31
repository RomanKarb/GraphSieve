# SPDX-License-Identifier: GPL-3.0-only
"""Hybrid photo similarity primitives shared by the API and tests.

The service deliberately does not load AI models. It combines precomputed signals
from the hash worker, SigLIP and the existing SFace face index.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any


def parse_perceptual_hash(value: str | None) -> tuple[int | None, int | None]:
    """Return (pHash, dHash) as 64-bit integers.

    Older database rows contain a single 16-hex-character pHash. New rows store
    pHash followed by dHash (32 hex characters), so old archives remain readable.
    """
    raw = str(value or "").strip().lower()
    if len(raw) not in (16, 32):
        return None, None
    try:
        phash = int(raw[:16], 16)
        dhash = int(raw[16:32], 16) if len(raw) == 32 else None
        return phash, dhash
    except ValueError:
        return None, None


def perceptual_hash_distances(
    left: str | None, right: str | None
) -> tuple[int | None, int | None, float | None]:
    """Return pHash distance, dHash distance and their available-signal mean."""
    left_p, left_d = parse_perceptual_hash(left)
    right_p, right_d = parse_perceptual_hash(right)
    p_distance = (left_p ^ right_p).bit_count() if left_p is not None and right_p is not None else None
    d_distance = (left_d ^ right_d).bit_count() if left_d is not None and right_d is not None else None
    available = [float(value) for value in (p_distance, d_distance) if value is not None]
    combined = sum(available) / len(available) if available else None
    return p_distance, d_distance, combined


def capture_datetime(media: Any) -> datetime | None:
    """Resolve capture time using EXIF-derived taken_at, then file mtime/created_at."""
    taken_at = getattr(media, "taken_at", None)
    if isinstance(taken_at, datetime):
        return taken_at
    mtime = getattr(media, "mtime", None)
    try:
        if mtime:
            return datetime.utcfromtimestamp(float(mtime))
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    created_at = getattr(media, "created_at", None)
    return created_at if isinstance(created_at, datetime) else None


def _unit(value: float | None) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:
        return None
    return max(0.0, min(1.0, number))


def hybrid_similarity(
    *,
    visual_similarity: float | None = None,
    face_similarity: float | None = None,
    phash_distance: int | None = None,
    dhash_distance: int | None = None,
    time_delta_seconds: float | None = None,
    same_folder: bool = False,
) -> dict[str, Any]:
    """Calculate a normalized weighted score using only signals that exist.

    Weights: SigLIP 55%, face 25%, hashes 15%, same-folder/time 5%.
    Missing models/signals are omitted and the remaining weights are renormalized.
    """
    visual = _unit(visual_similarity)
    face = _unit(face_similarity)

    hash_distances = [
        float(value)
        for value in (phash_distance, dhash_distance)
        if value is not None and 0 <= int(value) <= 64
    ]
    hash_distance = sum(hash_distances) / len(hash_distances) if hash_distances else None
    hash_score = _unit(1.0 - hash_distance / 64.0) if hash_distance is not None else None

    delta = None
    time_score = None
    if same_folder and time_delta_seconds is not None:
        try:
            delta = max(0.0, float(time_delta_seconds))
            if delta <= 180.0:
                time_score = 1.0 - delta / 180.0
        except (TypeError, ValueError):
            delta = None

    components = (
        (visual, 0.55),
        (face, 0.25),
        (hash_score, 0.15),
        (time_score, 0.05),
    )
    weight_sum = sum(weight for value, weight in components if value is not None)
    score = (
        sum(float(value) * weight for value, weight in components if value is not None) / weight_sum
        if weight_sum
        else 0.0
    )

    if (
        same_folder
        and delta is not None
        and delta <= 180.0
        and visual is not None
        and visual >= 0.80
    ):
        kind = "series"
        label = "Серия"
    elif visual is not None and visual >= 0.88:
        # A high SigLIP cosine score is itself strong visual evidence; do not
        # require a pHash match because camera angle/orientation can change it.
        kind = "near_duplicate"
        label = "Почти дубль"
    elif face is not None and face >= 0.65 and visual is not None and visual >= 0.55:
        kind = "same_person"
        label = "Тот же человек"
    else:
        kind = "similar"
        label = "Визуально похоже"

    return {
        "score": round(max(0.0, min(1.0, score)), 4),
        "visual_similarity": round(visual, 4) if visual is not None else 0.0,
        "face_similarity": round(face, 4) if face is not None else 0.0,
        "hash_similarity": round(hash_score, 4) if hash_score is not None else 0.0,
        "hash_distance": round(hash_distance, 2) if hash_distance is not None else None,
        "time_delta_seconds": round(delta, 1) if delta is not None else None,
        "kind": kind,
        "label": label,
    }
