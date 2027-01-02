# SPDX-License-Identifier: GPL-3.0-only
"""Stage-8 executor called inline by the single catalog Processing Worker."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import shutil
import uuid
import threading
import time
from datetime import datetime
from pathlib import Path

import numpy as np
from sqlalchemy import func, select, or_, and_
from sqlalchemy.orm import aliased

from app.core.config import resolve_data_path, settings
from app.db.database import SessionLocal
from app.db.models import FaceProfile, FaceRegion, FaceScanJob, MediaFile, Job, ProcessingStageRecord, IgnoredFace
from app.services.advanced_media import scene_frames
from app.services.face_stage import face_observation_key, is_face_media_type, resolve_face_stage_status, should_requeue_face_scan
from app.services.processing_scope import processing_scope, catalog_path_filter
from app.services.analytics import record_operation
from app.services.face_engine import (
    AUTOMATIC_PROFILE_THRESHOLD,
    MANUAL_PROFILE_THRESHOLD,
    cosine_similarity,
    detect_faces_detailed,
    feature_from_blob,
    feature_to_blob,
    face_models_status,
    persist_face_detections,
)

logger = logging.getLogger(__name__)
BATCH_SIZE = 64
MAX_VIDEO_FACE_FRAMES = 80
# The old cap of three pairs left most repeated soft-only identities unreviewed.
MAX_VISION_PAIR_REVIEWS_PER_BATCH = 12
MAX_VISION_QUALITY_IMAGES_PER_REQUEST = 2
MAX_VISION_PAIR_SAMPLES_PER_PROFILE = 1
VISION_FACE_MAX_IMAGE_SIDE = 384
FACE_REVIEW_SYSTEM_PROMPT = (
    "/no_think "
    "Выполняй только задачу, описанную в пользовательском сообщении. "
    "Верни ровно один валидный JSON-объект строго по указанной в нём схеме. "
    "Не подменяй запрошенную схему универсальным описанием изображения. "
    "Не добавляй description, tags, objects, visible_text и другие поля, "
    "если они не перечислены в требуемой схеме. Не используй Markdown, "
    "не добавляй пояснения вне JSON и не определяй личность людей."
)
FACE_QUALITY_PROMPT = (
    "Проверь каждый отдельный контекстный кроп. Оцени только то, что реально видно "
    "ВНУТРИ этого кропа. Не угадывай лицо по тому, что в исходной фотографии где-то "
    "может находиться человек. "
    "СТРОГОЕ ПРАВИЛО: valid_human_face=true только если внутри кропа отчётливо виден "
    "хотя бы один узнаваемый центральный признак человеческого лица: глаз, нос или рот, "
    "либо достаточно большая часть лица с различимой анатомией лица. "
    "Ухо само по себе, волосы, кожа, лоб без глаз, подбородок, челюсть, шея, плечо, "
    "грудь, спина, рука и одежда НЕ являются лицом. Если видно только шею/плечо/кофту, "
    "верни false, даже если на полной фотографии лицо человека расположено рядом, "
    "но не попало в данный кроп. "
    "Настоящее частично обрезанное лицо с видимым глазом, носом или ртом считай лицом. "
    "Очки, профиль, поворот головы, освещение или частичное перекрытие сами по себе "
    "не являются причиной для отказа, если виден хотя бы один настоящий признак лица. "
    "Не устанавливай личность и не делай выводов о чувствительных признаках. "
    "Верни ровно один объект в массиве items для каждого входного изображения. "
    "Порядок объектов в items строго совпадает с порядком изображений в запросе. "
    "Не добавляй поля index, id, file_id и не выдумывай номера. "
    "Уверенность оценивай именно в наличии лица внутри кропа, а не в наличии человека "
    "на исходной фотографии. Верни только JSON вида "
    '{"items":[{"valid_human_face":false,"confidence":0.98}]}'
)


def _is_vision_context_overflow(error: BaseException) -> bool:
    """Recognize Ollama context-budget errors so image batches can be retried smaller."""
    message = str(error).casefold()
    return any(
        marker in message
        for marker in (
            "exceeds the available context size",
            "context length",
            "context window",
            "context size",
        )
    )


def _filter_face_pairs_to_validated_profiles(candidate_pairs, validated_profile_ids):
    """Keep only profile pairs with at least one positively quality-validated face crop."""
    valid_ids = {int(value) for value in (validated_profile_ids or set())}
    return [
        item for item in candidate_pairs
        if len(item) >= 2
        and len(item[1]) == 2
        and int(item[1][0]) in valid_ids
        and int(item[1][1]) in valid_ids
    ]


def _profile_count(db, profile_id: int) -> tuple[int, int]:
    row = db.execute(
        select(func.count(FaceRegion.id), func.count(func.distinct(FaceRegion.file_id)))
        .where(FaceRegion.profile_id == profile_id, FaceRegion.status == "clustered")
    ).one()
    return int(row[0] or 0), int(row[1] or 0)


def _normalized_centroid(profile: FaceProfile) -> np.ndarray | None:
    """Decode and normalize a persisted FaceProfile centroid for cosine matching."""
    vector = feature_from_blob(profile.centroid)
    if vector is None:
        return None
    values = np.asarray(vector, dtype=np.float32).reshape(-1)
    if values.size == 0:
        return None
    norm = float(np.linalg.norm(values))
    return (values / norm).astype(np.float32) if norm > 1e-12 else None


def recompute_profile_centroid(db, profile: FaceProfile) -> np.ndarray | None:
    """Rebuild a core-only, L2-normalized 512D identity centroid and passerby state."""
    regions = db.scalars(
        select(FaceRegion).where(
            FaceRegion.profile_id == profile.id,
            FaceRegion.feature.is_not(None),
            FaceRegion.status == "clustered",
        )
    ).all()
    # Soft-assigned crops are useful observations for the person card, but must
    # never reshape the identity reference used for later matching.
    core_vectors = []
    for region in regions:
        vector = feature_from_blob(region.feature)
        if vector is not None and (region.is_verified or _is_core_face(region)):
            core_vectors.append(vector)
    centroid = _normalized_mean(core_vectors)
    profile.centroid = centroid.tobytes() if centroid is not None else None

    # Passerby state is based on every assigned observation, not just core crops.
    unique_frames = {
        face_observation_key(region.file_id, region.frame_time)
        for region in regions
    }
    is_passerby = len(unique_frames) == 1
    profile.is_single_passerby = is_passerby
    profile.is_single = is_passerby
    for region in regions:
        region.is_single = is_passerby
        region.is_single_passerby = is_passerby
    profile.updated_at = datetime.utcnow()
    return centroid


def _next_person_name(db) -> str:
    rows = db.execute(select(FaceProfile.id, FaceProfile.name)).all()
    largest = max((int(row[0]) for row in rows), default=0)
    for _profile_id, name in rows:
        text = str(name or "")
        if text.startswith("Человек "):
            try:
                largest = max(largest, int(text.split(" ", 1)[1]))
            except ValueError:
                continue
    return f"Человек {largest + 1}"


def create_face_profile(db, name: str | None = None, manual_name: bool = False) -> FaceProfile:
    clean = str(name or "").strip()[:120]
    if not clean:
        clean = _next_person_name(db)
    profile = FaceProfile(name=clean, manual_name=bool(manual_name))
    db.add(profile)
    db.flush()
    return profile


def _normalized_centroid(profile: FaceProfile) -> np.ndarray | None:
    if not profile.centroid:
        return None
    vector = np.frombuffer(profile.centroid, dtype=np.float32).copy()
    norm = float(np.linalg.norm(vector))
    return vector / norm if vector.size == 512 and norm > 1e-12 else None


# Stage 8.1: only these observations may create or shape a person's identity core.
CORE_FACE_SCORE_THRESHOLD = 0.75
CORE_FACE_MIN_SIZE = 48
CORE_CLUSTER_COSINE_THRESHOLD = 0.52

# Stage 8.2: weak/small/profile observations can only attach to a frozen core centroid.
SOFT_ASSIGNMENT_COSINE_THRESHOLD = 0.44
SOFT_ASSIGNMENT_MIN_MARGIN = 0.06
PROFILE_POSE_NOSE_OFFSET_RATIO = 0.22


def _is_extreme_profile_pose(region: FaceRegion) -> bool:
    """Conservatively identify strong yaw from the nose displacement between the eyes."""
    try:
        values = np.asarray(json.loads(str(region.landmarks or "[]")), dtype=np.float32).reshape(5, 2)
        if not np.isfinite(values).all():
            return False
        eye_distance = float(np.linalg.norm(values[1] - values[0]))
        if eye_distance <= 1e-6:
            return False
        eye_midpoint_x = float((values[0, 0] + values[1, 0]) / 2.0)
        nose_offset_ratio = abs(float(values[2, 0]) - eye_midpoint_x) / eye_distance
        return nose_offset_ratio >= PROFILE_POSE_NOSE_OFFSET_RATIO
    except (TypeError, ValueError, json.JSONDecodeError):
        return False


def _is_core_face(region: FaceRegion) -> bool:
    """Whether this face is sufficiently large, confident and frontal to seed a person."""
    return bool(
        float(region.score or 0.0) >= CORE_FACE_SCORE_THRESHOLD
        and int(region.width or 0) >= CORE_FACE_MIN_SIZE
        and int(region.height or 0) >= CORE_FACE_MIN_SIZE
        and not _is_extreme_profile_pose(region)
    )


def _normalized_mean(vectors) -> np.ndarray | None:
    usable = []
    for value in vectors or []:
        vector = np.asarray(value, dtype=np.float32).reshape(-1)
        if vector.size != 512 or not np.isfinite(vector).all():
            continue
        norm = float(np.linalg.norm(vector))
        if norm > 1e-12:
            usable.append(vector / norm)
    if not usable:
        return None
    average = np.mean(np.stack(usable), axis=0)
    norm = float(np.linalg.norm(average))
    return (average / norm).astype(np.float32) if norm > 1e-12 else None


def _core_centroids_from_rows(rows, vectors_by_id: dict[int, np.ndarray]) -> dict[int, np.ndarray]:
    """Build frozen identity centroids from core observations and explicit user confirmations only."""
    grouped: dict[int, list[np.ndarray]] = {}
    for row in rows:
        profile_id = int(row.profile_id or 0)
        if not profile_id or not (row.is_verified or _is_core_face(row)):
            continue
        vector = vectors_by_id.get(int(row.id))
        if vector is not None:
            grouped.setdefault(profile_id, []).append(vector)
    return {
        profile_id: centroid
        for profile_id, values in grouped.items()
        if (centroid := _normalized_mean(values)) is not None
    }


def _profile_core_centroids(db, profile_ids=None) -> dict[int, np.ndarray]:
    """Read profile centroids without allowing previously attached weak faces to reshape them."""
    query = select(FaceRegion).where(
        FaceRegion.profile_id.is_not(None),
        FaceRegion.status == "clustered",
        FaceRegion.feature.is_not(None),
    )
    if profile_ids is not None:
        ids = sorted({int(value) for value in profile_ids if value is not None})
        if not ids:
            return {}
        query = query.where(FaceRegion.profile_id.in_(ids))
    rows = db.scalars(query.order_by(FaceRegion.id)).all()
    vectors_by_id = {}
    for row in rows:
        vector = feature_from_blob(row.feature)
        if vector is not None:
            vectors_by_id[int(row.id)] = vector
    return _core_centroids_from_rows(rows, vectors_by_id)


def _best_centroid_match(
    vector: np.ndarray,
    centroids: dict[int, np.ndarray],
    threshold: float,
    min_margin: float,
) -> tuple[int, float] | None:
    scored = [
        (float(np.dot(vector, centroid)), int(profile_id))
        for profile_id, centroid in centroids.items()
    ]
    if not scored:
        return None
    scored.sort(key=lambda item: (-item[0], item[1]))
    best_score, best_profile_id = scored[0]
    second_score = scored[1][0] if len(scored) > 1 else -1.0
    if best_score >= threshold and (best_score - second_score) >= min_margin:
        return best_profile_id, best_score
    return None

# Faces below these identity-utility limits are retained for review, but
# cannot create people or influence any identity centroid. The detector still
# keeps its low candidate floor so a small-but-informative face can be rescued
# by a strong match against an established person.
POOR_FACE_MIN_SIDE = 18
POOR_FACE_BLUR_SIDE = 28
POOR_FACE_MIN_SHARPNESS = 5.0
POOR_FACE_LOW_SCORE = 0.52
POOR_FACE_LOW_SCORE_SIDE = 24


def _is_poor_quality_face(region: FaceRegion) -> bool:
    """Reject only crops with almost no recoverable identity information."""
    if bool(region.is_verified):
        return False
    min_side = min(int(region.width or 0), int(region.height or 0))
    score = float(region.score or 0.0)
    sharpness = float(region.sharpness or 0.0)
    if min_side < POOR_FACE_MIN_SIDE:
        return True
    if min_side < POOR_FACE_BLUR_SIDE and sharpness < POOR_FACE_MIN_SHARPNESS:
        return True
    if min_side < POOR_FACE_LOW_SCORE_SIDE and score < POOR_FACE_LOW_SCORE and sharpness < 10.0:
        return True
    # Severe blur can destroy identity details even on a larger detection.
    if min_side < 64 and sharpness < 2.5:
        return True
    return False


def _is_degraded_soft_face(region: FaceRegion) -> bool:
    """Borderline but still potentially identifiable observations need a stricter match."""
    min_side = min(int(region.width or 0), int(region.height or 0))
    return bool(
        min_side < CORE_FACE_MIN_SIZE
        or float(region.score or 0.0) < 0.62
        or float(region.sharpness or 0.0) < 12.0
        or _is_extreme_profile_pose(region)
    )


def _is_face_quality_review_candidate(region: FaceRegion, reviewed_ids: set[int] | None = None) -> bool:
    """Include soft/singleton profiles in quality review; identity-core membership is irrelevant."""
    try:
        region_id = int(region.id)
        return bool(
            region_id not in (reviewed_ids or set())
            and not bool(region.is_verified)
            and str(region.status or "") == "clustered"
            and (
                bool(str(region.thumbnail_path or "").strip())
                or bool(str(region.aligned_path or "").strip())
            )
        )
    except (AttributeError, TypeError, ValueError):
        return False


def _is_soft_singleton_probe(region: FaceRegion) -> bool:
    """Allow a usable non-core singleton to become a VLM pair candidate, never an auto-merge."""
    return bool(
        not bool(region.is_verified)
        and not _is_core_face(region)
        and not _is_poor_quality_face(region)
    )


def _vision_invalid_region_ids(
    valid_values,
    confidence_values,
    sample_ids: list[int],
    threshold: float = 0.85,
) -> set[int]:
    """Quarantine a VLM-rejected crop only when it has its own explicit high confidence."""
    if not isinstance(valid_values, list) or not isinstance(confidence_values, list):
        return set()
    invalid_ids = set()
    for index, region_id in enumerate(sample_ids):
        if index >= len(valid_values) or index >= len(confidence_values):
            continue
        if valid_values[index] is not False:
            continue
        try:
            confidence = float(confidence_values[index])
        except (TypeError, ValueError):
            continue
        if np.isfinite(confidence) and threshold <= confidence <= 1.0:
            invalid_ids.add(int(region_id))
    return invalid_ids


def _vision_pair_faces_valid(
    valid_values,
    confidence_values,
    expected_count: int,
    threshold: float = 0.85,
) -> bool:
    """Require a high-confidence positive face check for every crop before VLM may merge profiles."""
    if (
        not isinstance(valid_values, list)
        or not isinstance(confidence_values, list)
        or len(valid_values) < expected_count
        or len(confidence_values) < expected_count
    ):
        return False
    for valid, raw_confidence in zip(valid_values[:expected_count], confidence_values[:expected_count]):
        if valid is not True:
            return False
        try:
            confidence = float(raw_confidence)
        except (TypeError, ValueError):
            return False
        if not np.isfinite(confidence) or not threshold <= confidence <= 1.0:
            return False
    return True


def _profile_soft_singleton_probes(db) -> dict[int, np.ndarray]:
    """Build temporary probe vectors for usable soft-only profiles lacking a core centroid.

    These vectors are only used to shortlist possible VLM comparisons. They are
    never persisted as profile centroids and can never trigger an automatic merge.
    A VLM-confirmed profile may contain several soft observations and still have
    no core centroid, so probe eligibility must not depend on passerby status.
    """
    verified_profile_ids = select(FaceRegion.profile_id).where(
        FaceRegion.profile_id.is_not(None),
        FaceRegion.is_verified.is_(True),
    ).distinct()
    rows = db.scalars(
        select(FaceRegion)
        .join(FaceProfile, FaceProfile.id == FaceRegion.profile_id)
        .where(
            FaceProfile.manual_name.is_(False),
            FaceProfile.id.not_in(verified_profile_ids),
            FaceProfile.centroid.is_(None),
            FaceRegion.status == "clustered",
            FaceRegion.feature.is_not(None),
            FaceRegion.is_verified.is_(False),
        )
        .order_by(FaceRegion.id)
    ).all()
    best_by_profile: dict[int, tuple[tuple[float, int, float], np.ndarray]] = {}
    for region in rows:
        if not _is_soft_singleton_probe(region):
            continue
        vector = feature_from_blob(region.feature)
        if vector is None:
            continue
        profile_id = int(region.profile_id or 0)
        quality = (
            float(region.score or 0.0),
            min(int(region.width or 0), int(region.height or 0)),
            float(region.sharpness or 0.0),
        )
        previous = best_by_profile.get(profile_id)
        if previous is None or quality > previous[0]:
            best_by_profile[profile_id] = (quality, vector)
    return {profile_id: item[1] for profile_id, item in best_by_profile.items()}


def _profile_core_vectors(db, profiles_by_id: dict[int, FaceProfile]):
    """Return only high-utility face embeddings; never use dates or weak crops as identity evidence."""
    if not profiles_by_id:
        return {}
    rows = db.scalars(
        select(FaceRegion).where(
            FaceRegion.profile_id.in_(list(profiles_by_id)),
            FaceRegion.status == "clustered",
            FaceRegion.feature.is_not(None),
        ).order_by(FaceRegion.id)
    ).all()
    grouped: dict[int, list[tuple[tuple[float, int, float], np.ndarray]]] = {}
    for row in rows:
        profile_id = int(row.profile_id or 0)
        profile = profiles_by_id.get(profile_id)
        if profile is None or profile.manual_name or row.is_verified or not _is_core_face(row):
            continue
        vector = feature_from_blob(row.feature)
        if vector is None:
            continue
        quality = (
            float(row.score or 0.0),
            min(int(row.width or 0), int(row.height or 0)),
            float(row.sharpness or 0.0),
        )
        grouped.setdefault(profile_id, []).append((quality, vector))
    # Bound pairwise work for very large profiles while retaining their best
    # quality exemplars. Sorting is deterministic, independent of file dates.
    result = {}
    for profile_id, entries in grouped.items():
        entries.sort(key=lambda item: (-item[0][0], -item[0][1], -item[0][2]))
        result[profile_id] = [vector for _quality, vector in entries[:12]]
    return result


def _merge_duplicate_core_profiles(db, profiles_by_id: dict[int, FaceProfile]) -> int:
    """Apple-Photos-inspired conservative second pass over core-only profile exemplars.

    Uses median cross-cluster cosine linkage and reciprocal nearest-neighbour
    agreement. This consolidates repeated high-quality singleton identities
    without ever allowing soft/poor crops or capture dates to drive a merge.
    """
    merged = 0
    while True:
        vectors_by_profile = _profile_core_vectors(db, profiles_by_id)
        profile_ids = sorted(vectors_by_profile)
        if len(profile_ids) < 2:
            break
        pair_scores: dict[tuple[int, int], float] = {}
        best_by_profile: dict[int, list[tuple[float, int]]] = {pid: [] for pid in profile_ids}
        for left_index, left_id in enumerate(profile_ids):
            left_matrix = np.stack(vectors_by_profile[left_id]).astype(np.float32, copy=False)
            for right_id in profile_ids[left_index + 1:]:
                right_matrix = np.stack(vectors_by_profile[right_id]).astype(np.float32, copy=False)
                # One compact BLAS operation replaces Python-level nested dot
                # calls; this keeps the archive-wide second pass practical.
                similarities = (left_matrix @ right_matrix.T).reshape(-1)
                if similarities.size == 0:
                    continue
                score = float(np.median(similarities))
                # A profile with several exemplars needs broad agreement, not
                # one accidental high-scoring pair.
                if similarities.size >= 4 and float(np.percentile(similarities, 25)) < 0.48:
                    continue
                pair_scores[(left_id, right_id)] = score
                best_by_profile[left_id].append((score, right_id))
                best_by_profile[right_id].append((score, left_id))
        if not pair_scores:
            break
        ranked = {}
        for profile_id, candidates in best_by_profile.items():
            candidates.sort(key=lambda item: (-item[0], item[1]))
            if not candidates:
                continue
            best_score, best_id = candidates[0]
            second_score = candidates[1][0] if len(candidates) > 1 else -1.0
            ranked[profile_id] = (best_id, best_score, best_score - second_score)
        mutual_pairs = []
        for (left_id, right_id), score in pair_scores.items():
            left_best = ranked.get(left_id)
            right_best = ranked.get(right_id)
            # Single-exemplar identities require a higher bar than robust clusters.
            left_n = len(vectors_by_profile[left_id])
            right_n = len(vectors_by_profile[right_id])
            threshold = 0.60 if left_n == 1 and right_n == 1 else 0.57
            if (
                score >= threshold
                and left_best is not None and left_best[0] == right_id and left_best[2] >= 0.035
                and right_best is not None and right_best[0] == left_id and right_best[2] >= 0.035
            ):
                mutual_pairs.append((score, left_id, right_id))
        if not mutual_pairs:
            break
        mutual_pairs.sort(key=lambda item: (-item[0], item[1], item[2]))
        _score, left_id, right_id = mutual_pairs[0]
        left_profile = profiles_by_id.get(left_id)
        right_profile = profiles_by_id.get(right_id)
        if left_profile is None or right_profile is None:
            break
        left_count = int(db.scalar(select(func.count(FaceRegion.id)).where(
            FaceRegion.profile_id == left_id, FaceRegion.status == "clustered"
        )) or 0)
        right_count = int(db.scalar(select(func.count(FaceRegion.id)).where(
            FaceRegion.profile_id == right_id, FaceRegion.status == "clustered"
        )) or 0)
        target_id, source_id = (
            (left_id, right_id) if left_count >= right_count else (right_id, left_id)
        )
        target = profiles_by_id[target_id]
        source = profiles_by_id[source_id]
        db.query(FaceRegion).filter(
            FaceRegion.profile_id == source_id,
            FaceRegion.status == "clustered",
        ).update({"profile_id": target_id}, synchronize_session=False)
        recompute_profile_centroid(db, target)
        db.delete(source)
        profiles_by_id.pop(source_id, None)
        merged += 1
        logger.info(
            "Stage 8 core-profile HAC merge: %s -> %s (median cosine=%.4f)",
            source_id, target_id, _score,
        )
    return merged


def _quarantine_existing_poor_quality(db) -> int:
    """Move legacy unusable automatic observations out of person profiles."""
    profiles = db.scalars(select(FaceProfile)).all()
    profiles_by_id = {int(profile.id): profile for profile in profiles}
    verified_profile_ids = {
        int(value) for value in db.scalars(
            select(FaceRegion.profile_id).where(
                FaceRegion.profile_id.is_not(None),
                FaceRegion.is_verified.is_(True),
            ).distinct()
        ).all()
    }
    protected_ids = {
        profile_id for profile_id, profile in profiles_by_id.items()
        if profile.manual_name or profile_id in verified_profile_ids
    }
    rows = db.scalars(
        select(FaceRegion).where(
            FaceRegion.status == "clustered",
            FaceRegion.profile_id.is_not(None),
        )
    ).all()
    touched = set()
    moved = 0
    for row in rows:
        profile_id = int(row.profile_id or 0)
        if profile_id in protected_ids or row.is_verified or not _is_poor_quality_face(row):
            continue
        row.profile_id = None
        row.status = "poor_quality"
        row.is_single = False
        row.is_single_passerby = False
        row.error = "Недостаточно деталей для надёжного распознавания (размер/резкость/уверенность)."
        touched.add(profile_id)
        moved += 1
    for profile_id in sorted(touched):
        profile = profiles_by_id.get(profile_id)
        if profile is None:
            continue
        recompute_profile_centroid(db, profile)
        remaining = db.scalar(select(FaceRegion.id).where(
            FaceRegion.profile_id == profile_id,
            FaceRegion.status == "clustered",
        ).limit(1))
        if remaining is None and not profile.manual_name:
            db.delete(profile)
    if moved:
        db.flush()
    return moved


def _reevaluation_centroid_candidates(
    profiles_by_id: dict[int, FaceProfile],
    core_centroids: dict[int, np.ndarray],
) -> dict[int, tuple[FaceProfile, np.ndarray]]:
    """Keep every known core profile eligible, not just profiles touched by this batch."""
    return {
        int(profile_id): (profiles_by_id[int(profile_id)], centroid)
        for profile_id, centroid in core_centroids.items()
        if int(profile_id) in profiles_by_id
    }


def _split_cluster_by_cosine(
    members: list[FaceRegion],
    vectors_by_id: dict[int, np.ndarray],
    threshold: float = CORE_CLUSTER_COSINE_THRESHOLD,
) -> list[list[FaceRegion]]:
    """Apply a complete-link cosine guard so HDBSCAN cannot chain unrelated people together."""
    ordered = sorted(
        members,
        key=lambda row: (
            -float(row.score or 0.0),
            -min(int(row.width or 0), int(row.height or 0)),
            -float(row.sharpness or 0.0),
            int(row.id),
        ),
    )
    groups: list[list[FaceRegion]] = []
    for row in ordered:
        vector = vectors_by_id.get(int(row.id))
        if vector is None:
            continue
        best_group = None
        best_worst_similarity = -2.0
        for group in groups:
            similarities = [
                float(np.dot(vector, vectors_by_id[int(member.id)]))
                for member in group
                if int(member.id) in vectors_by_id
            ]
            if not similarities:
                continue
            worst_similarity = min(similarities)
            if worst_similarity >= threshold and worst_similarity > best_worst_similarity:
                best_group = group
                best_worst_similarity = worst_similarity
        if best_group is None:
            groups.append([row])
        else:
            best_group.append(row)
    return groups


class FaceWorker:
    def __init__(self):
        self.task: asyncio.Task | None = None
        self.loop_ref = None
        self.running = False
        self.paused = False
        self.current: dict | None = None
        self.last_error = ""
        self._stop = False
        self._mutation_lock = threading.RLock()
        self.ai = None
        self._vision_reviewed_regions: set[int] = set()
        self._vision_valid_regions: set[int] = set()
        self._vision_reviewed_pairs: set[tuple[int, int]] = set()

    def start(self, loop=None):
        """Compatibility entry point: wake the sole catalog Processing Worker."""
        if loop is not None:
            self.loop_ref = loop
        from app.workers.processor import processor
        processor.start()

    def _start_on_loop(self):
        # Kept for older integrations; never creates a second stage-8 task.
        self.start(self.loop_ref)

    def stop(self):
        """Stage 8 has no independent lifecycle; cancellation belongs to Processor."""
        self._stop = True

    def resume(self):
        self.paused = False
        self.start()

    def pause(self):
        self.paused = True

    def wake(self):
        # Enqueueing stage-8 work wakes the same owner that handles stages 1–7 and 9.
        self.start()

    def status(self) -> dict:
        with SessionLocal() as db:
            face_media_filter = (
                MediaFile.media_type.in_(("image", "video")),
                MediaFile.is_missing.is_(False),
                MediaFile.is_hidden.is_(False),
            )
            active_catalog_id = processing_scope.get_active_catalog_id()
            latest_jobs_for_barrier = (
                select(func.max(Job.id).label("job_id"))
                .group_by(Job.file_id)
                .subquery()
            )
            stage7_barrier_query = (
                select(Job.id)
                .join(latest_jobs_for_barrier, Job.id == latest_jobs_for_barrier.c.job_id)
                .join(MediaFile, MediaFile.id == Job.file_id)
                .where(
                    Job.status.in_(("queued", "processing", "retry_wait", "error", "failed")),
                    MediaFile.is_missing.is_(False),
                    MediaFile.is_hidden.is_(False),
                )
            )
            stage7_barrier_pending = bool(
                int(db.scalar(select(func.count()).select_from(stage7_barrier_query.subquery())) or 0)
            )
            scan_counts = {
                str(state): int(count)
                for state, count in db.execute(
                    select(FaceScanJob.status, func.count(FaceScanJob.id))
                    .join(MediaFile, MediaFile.id == FaceScanJob.file_id)
                    .where(*face_media_filter)
                    .group_by(FaceScanJob.status)
                ).all()
            }
            region_counts = {
                str(state): int(count)
                for state, count in db.execute(
                    select(FaceRegion.status, func.count(FaceRegion.id))
                    .join(MediaFile, MediaFile.id == FaceRegion.file_id)
                    .where(*face_media_filter)
                    .group_by(FaceRegion.status)
                ).all()
            }
            latest_face_jobs = (
                select(
                    Job.file_id.label("file_id"),
                    func.max(Job.id).label("job_id"),
                )
                .group_by(Job.file_id)
                .subquery()
            )
            latest_completed_stage8_files = (
                select(ProcessingStageRecord.file_id)
                .join(Job, ProcessingStageRecord.job_id == Job.id)
                .join(
                    latest_face_jobs,
                    and_(
                        latest_face_jobs.c.job_id == Job.id,
                        latest_face_jobs.c.file_id == Job.file_id,
                    ),
                )
                .where(
                    ProcessingStageRecord.stage_index == 8,
                    ProcessingStageRecord.status == "completed",
                )
            )
            stage8_scan_counts = {
                str(state): int(count)
                for state, count in db.execute(
                    select(FaceScanJob.status, func.count(FaceScanJob.id))
                    .join(MediaFile, MediaFile.id == FaceScanJob.file_id)
                    .where(
                        *face_media_filter,
                        or_(
                            MediaFile.stage == "face_detection",
                            FaceScanJob.file_id.in_(latest_completed_stage8_files),
                        )
                    )
                    .group_by(FaceScanJob.status)
                ).all()
            }
            stage8_region_errors = int(db.scalar(
                select(func.count(FaceRegion.id))
                .join(MediaFile, MediaFile.id == FaceRegion.file_id)
                .where(
                    FaceRegion.status == "error",
                    MediaFile.stage == "face_detection",
                    MediaFile.media_type.in_(("image", "video")),
                    MediaFile.is_missing.is_(False),
                    MediaFile.is_hidden.is_(False),
                )
            ) or 0)
        models = face_models_status()
        pending_scan = scan_counts.get("pending", 0) + scan_counts.get("processing", 0)
        pending_vector = region_counts.get("detected", 0)
        with SessionLocal() as db:
            stage8_vector_pending = int(db.scalar(
                select(func.count(FaceRegion.id))
                .join(MediaFile, MediaFile.id == FaceRegion.file_id)
                .where(
                    FaceRegion.status == "detected",
                    MediaFile.media_type.in_(("image", "video")),
                    MediaFile.is_missing.is_(False),
                    MediaFile.is_hidden.is_(False),
                )
            ) or 0)
            stage8_unqueued = int(db.scalar(
                select(func.count(MediaFile.id))
                .where(
                    MediaFile.stage == "face_detection",
                    MediaFile.media_type.in_(("image", "video")),
                    MediaFile.is_missing.is_(False),
                    MediaFile.is_hidden.is_(False),
                    ~MediaFile.id.in_(select(FaceScanJob.file_id)),
                )
            ) or 0)
        stage8_pending_scan = stage8_scan_counts.get("pending", 0) + stage8_scan_counts.get("processing", 0)
        # Pending face rows may exist from an older/manual queue, but they
        # are not "active stage 8" while the catalog-wide 1–7 barrier is open.
        stage8_active = bool(
            self.current
            or (
                not stage7_barrier_pending
                and (stage8_pending_scan or stage8_vector_pending)
            )
        )
        stage8_failed = bool(stage8_scan_counts.get("error", 0) or stage8_region_errors)
        stage8_complete = bool(
            stage8_scan_counts.get("completed", 0)
            and not stage8_active
            and not stage8_pending_scan
            and not stage8_vector_pending
            and not stage8_unqueued
            and not stage8_failed
        )
        stage8_state = (
            "processing" if stage8_active else
            "completed" if stage8_complete else
            "failed" if stage8_failed else
            "pending"
        )
        return {
            "running": self.running,
            "paused": self.paused,
            "current": self.current,
            "last_error": self.last_error,
            "stage": "8",
            "stage_label": "Полный ИИ-анализ лиц · YuNet + AdaFace PyTorch + HDBSCAN + Ollama",
            "stage8_state": stage8_state,
            "stage8_active": stage8_active,
            "stage8_unqueued": stage8_unqueued,
            "stage8_vector_pending": stage8_vector_pending,
            "stage7_barrier_pending": stage7_barrier_pending,
            "scan": scan_counts,
            "regions": region_counts,
            "pending_scan": pending_scan,
            "pending_vectorization": pending_vector,
            "models": models,
            "progress": {
                "scan_total": sum(scan_counts.values()),
                "scan_done": scan_counts.get("completed", 0),
                "vector_pending": pending_vector,
            },
        }

    def enqueue_file_ids(self, db, file_ids) -> int:
        """Queue stage-8 face analysis for completed stage-7 files without resetting prior success."""
        if not settings.enable_face_detection:
            return 0
        ids = sorted({int(value) for value in (file_ids or []) if str(value).isdigit()})
        if not ids:
            return 0
        queued = 0
        work_pending = 0
        for offset in range(0, len(ids), 500):
            batch = ids[offset:offset + 500]
            media_rows = db.scalars(
                select(MediaFile).where(
                    MediaFile.id.in_(batch),
                    MediaFile.is_missing.is_(False),
                    MediaFile.is_hidden.is_(False),
                    MediaFile.media_type.in_(("image", "video")),
                )
            ).all()
            batch_media_ids = [int(media.id) for media in media_rows]
            existing_jobs = {
                int(job.file_id): job
                for job in db.scalars(
                    select(FaceScanJob).where(FaceScanJob.file_id.in_(batch_media_ids))
                ).all()
            }
            unvectorized_ids = set(db.scalars(
                select(FaceRegion.file_id).where(
                    FaceRegion.file_id.in_(batch_media_ids),
                    FaceRegion.status == "detected",
                ).distinct()
            ).all())
            latest_job_rows = db.execute(
                select(Job.file_id, func.max(Job.id))
                .where(Job.file_id.in_(batch_media_ids))
                .group_by(Job.file_id)
            ).all()
            latest_job_id_by_media = {
                int(file_id): int(job_id) for file_id, job_id in latest_job_rows if job_id
            }
            latest_jobs_by_id = {}
            stage7_records_by_job = {}
            stage_records_by_job = {}
            if latest_job_id_by_media:
                latest_ids = list(latest_job_id_by_media.values())
                latest_jobs_by_id = {
                    int(job.id): job
                    for job in db.scalars(select(Job).where(Job.id.in_(latest_ids))).all()
                }
                stage7_records_by_job = {
                    int(record.job_id): record
                    for record in db.scalars(select(ProcessingStageRecord).where(
                        ProcessingStageRecord.job_id.in_(latest_ids),
                        ProcessingStageRecord.stage_index == 7,
                    )).all()
                }
                stage_records_by_job = {
                    int(record.job_id): record
                    for record in db.scalars(select(ProcessingStageRecord).where(
                        ProcessingStageRecord.job_id.in_(latest_ids),
                        ProcessingStageRecord.stage_index == 8,
                    )).all()
                }

            legacy_media_ids = []
            for media in media_rows:
                media_id = int(media.id)
                scan_job = existing_jobs.get(media_id)
                latest_job_id = latest_job_id_by_media.get(media_id)
                stage_record = stage_records_by_job.get(latest_job_id) if latest_job_id else None
                legacy_stage_record = (
                    stage_record is None
                    or str(stage_record.stage_key or "").strip().casefold() != "face_ai"
                )
                if (
                    scan_job is not None
                    and scan_job.status == "completed"
                    and legacy_stage_record
                    and (stage_record is None or stage_record.status not in {"completed", "failed"})
                ):
                    # Only migrate legacy successful YuNet runs whose stage-8
                    # history is missing/incomplete. A durable failure is terminal
                    # and must never be converted back into pending face regions.
                    legacy_media_ids.append(media_id)

            # Migrate legacy completed detections in one query per batch, not
            # one query per file. Manual/verified profiles remain untouched.
            affected_profile_ids = set()
            if legacy_media_ids:
                automatic_profiles = select(FaceProfile.id).where(
                    FaceProfile.manual_name.is_(False)
                )
                legacy_regions = db.scalars(select(FaceRegion).where(
                    FaceRegion.file_id.in_(legacy_media_ids),
                    FaceRegion.status == "clustered",
                    FaceRegion.is_verified.is_(False),
                    or_(
                        FaceRegion.profile_id.in_(automatic_profiles),
                        FaceRegion.profile_id.is_(None),
                    ),
                )).all()
                for region in legacy_regions:
                    if region.profile_id:
                        affected_profile_ids.add(int(region.profile_id))
                    region.profile_id = None
                    region.status = "detected"
                    region.is_single = True
                    region.error = ""
                for profile_id in affected_profile_ids:
                    profile = db.get(FaceProfile, profile_id)
                    if profile is None or profile.manual_name:
                        continue
                    remaining = db.scalar(select(FaceRegion.id).where(
                        FaceRegion.profile_id == profile_id,
                        FaceRegion.status == "clustered",
                    ).limit(1))
                    if remaining is None:
                        db.delete(profile)
                    else:
                        recompute_profile_centroid(db, profile)

            for media in media_rows:
                media_id = int(media.id)
                job = existing_jobs.get(media_id)
                latest_job_id = latest_job_id_by_media.get(media_id)
                latest_ai_job = latest_jobs_by_id.get(latest_job_id) if latest_job_id else None
                stage7_record = stage7_records_by_job.get(latest_job_id) if latest_job_id else None
                stage7_ready = bool(
                    latest_ai_job is not None
                    and latest_ai_job.status == "completed"
                    and (
                        (stage7_record is not None and stage7_record.status in {"completed", "skipped"})
                        or (
                            stage7_record is None
                            and bool(media.analysis_fingerprint)
                        )
                    )
                )
                if not stage7_ready:
                    # Stale/legacy scan rows must not leapfrog the catalog-wide
                    # 1–7 barrier. Keep them queued but invisible to YuNet.
                    if media.stage == "face_detection":
                        media.stage = "stage_7_wait"
                        media.status = "processing"
                    continue
                stage_record = stage_records_by_job.get(latest_job_id) if latest_job_id else None
                stage8_not_completed = (
                    stage_record is None or stage_record.status != "completed"
                )

                terminal_failure = bool(
                    (job is not None and job.status == "error")
                    or (stage_record is not None and stage_record.status == "failed")
                )
                if job is None:
                    # No scan journal exists: a real YuNet pass is required.
                    job = FaceScanJob(file_id=media.id, status="pending", attempts=0, error="")
                    db.add(job)
                    existing_jobs[media_id] = job
                    queued += 1
                elif should_requeue_face_scan(
                    job.status,
                    stage_record.status if stage_record is not None else None,
                ):
                    # Cancellation is resumable. A real error is not: it must
                    # remain visible until an operator explicitly retries stage 8.
                    job.status = "pending"
                    job.attempts = 0
                    job.error = ""
                    job.updated_at = datetime.utcnow()
                    queued += 1

                needs_stage8 = not terminal_failure and (
                    stage8_not_completed
                    or job.status in {"pending", "processing"}
                    or media_id in unvectorized_ids
                )
                if terminal_failure:
                    # Keep scan journal, stage journal and MediaFile in one terminal
                    # state. Otherwise progress_for_file_ids can see a stale pending
                    # YuNet job while the stage journal already says "failed".
                    if job is not None and job.status != "error":
                        job.status = "error"
                        job.error = (
                            (stage_record.message if stage_record is not None else "")
                            or "Полный анализ лиц завершился ошибкой; требуется ручной повтор этапа 8."
                        )[:2000]
                        job.updated_at = datetime.utcnow()
                        job.attempts = max(3, int(job.attempts or 0))
                    # Do not let the next catalog barrier overwrite a terminal
                    # stage-8 failure with "processing" and silently retry forever.
                    media.status = "error"
                    media.stage = "face_detection"
                    media.error = (
                        (job.error if job is not None else "")
                        or (stage_record.message if stage_record is not None else "")
                        or "Ошибка полного анализа лиц; требуется ручной повтор этапа 8."
                    )[:2000]
                    media.analysis_error = media.error
                    if latest_job_id:
                        if stage_record is None:
                            stage_record = ProcessingStageRecord(
                                job_id=latest_job_id,
                                file_id=media.id,
                                stage_index=8,
                                stage_key="face_ai",
                                status="failed",
                                message=media.error,
                                attempts=max(3, int(job.attempts or 0)) if job is not None else 3,
                                completed_at=datetime.utcnow(),
                            )
                            db.add(stage_record)
                            stage_records_by_job[latest_job_id] = stage_record
                        else:
                            stage_record.stage_key = "face_ai"
                            stage_record.status = "failed"
                            stage_record.message = media.error
                            stage_record.completed_at = datetime.utcnow()
                elif needs_stage8:
                    work_pending += 1
                    media.status = "processing"
                    media.stage = "face_detection"
                    media.progress = max(88, int(media.progress or 0))
                    if latest_job_id:
                        if stage_record is None:
                            new_record = ProcessingStageRecord(
                                job_id=latest_job_id,
                                file_id=media.id,
                                stage_index=8,
                                stage_key="face_ai",
                                status="pending",
                                message="Ожидает полного анализа и группировки лиц.",
                                started_at=datetime.utcnow(),
                            )
                            db.add(new_record)
                            stage_records_by_job[latest_job_id] = new_record
                        else:
                            stage_record.stage_key = "face_ai"
                            if stage_record.status not in {"pending", "processing"}:
                                # Re-open only a genuinely inactive journal row.
                                # Processor polls enqueue_file_ids repeatedly while
                                # stage 8 runs; never downgrade an active row to pending.
                                stage_record.status = "pending"
                                stage_record.started_at = datetime.utcnow()
                                stage_record.completed_at = None
                                stage_record.message = "Повторный запуск полного анализа лиц после этапа 7."
                            elif stage_record.status == "pending":
                                stage_record.started_at = stage_record.started_at or datetime.utcnow()
                                stage_record.completed_at = None
                                stage_record.message = stage_record.message or "Ожидает полного анализа и группировки лиц."
        db.commit()
        if work_pending:
            self.wake()
        return queued

    def progress_for_file_ids(self, file_ids) -> dict:
        """Return stage-8 readiness, including the AdaFace vectorization backlog."""
        ids = sorted({int(value) for value in (file_ids or []) if str(value).isdigit()})
        if not ids:
            return {"total": 0, "completed": 0, "pending": 0, "processing": 0, "errors": 0, "detected": 0}
        scan_states = {}
        scan_errors = {}
        detected_file_ids = set()
        error_file_ids = set()
        error_details = {}
        detected_regions = 0
        with SessionLocal() as db:
            for offset in range(0, len(ids), 500):
                batch = ids[offset:offset + 500]
                for file_id, status, error in db.execute(
                    select(FaceScanJob.file_id, FaceScanJob.status, FaceScanJob.error).where(FaceScanJob.file_id.in_(batch))
                ).all():
                    scan_states[int(file_id)] = str(status or "")
                    if status == "error":
                        scan_errors[int(file_id)] = str(error or "Ошибка обнаружения лиц.")[:2000]
                detected_file_ids.update(int(value) for value in db.scalars(
                    select(FaceRegion.file_id).where(
                        FaceRegion.file_id.in_(batch), FaceRegion.status == "detected"
                    ).distinct()
                ).all())
                region_error_rows = db.execute(
                    select(FaceRegion.file_id, FaceRegion.error).where(
                        FaceRegion.file_id.in_(batch), FaceRegion.status == "error"
                    )
                ).all()
                for region_file_id, region_error in region_error_rows:
                    region_file_id = int(region_file_id)
                    error_file_ids.add(region_file_id)
                    error_details.setdefault(
                        region_file_id,
                        str(region_error or "Ошибка построения вектора лица.")[:2000],
                    )
                detected_regions += int(db.scalar(
                    select(func.count(FaceRegion.id)).where(
                        FaceRegion.file_id.in_(batch), FaceRegion.status == "detected"
                    )
                ) or 0)

        # A detected face is not automatically an active file: only IDs in the
        # current AdaFace/Vision batch are "processing". The rest stay queued.
        active = self.current or {}
        active_vector_ids = {
            int(value) for value in (active.get("file_ids") or [])
            if str(value).isdigit()
        }
        active_file_id = active.get("file_id")
        if active_file_id is not None and str(active_file_id).isdigit():
            active_vector_ids.add(int(active_file_id))
        active_vector_ids.intersection_update(set(ids))

        statuses = {
            file_id: resolve_face_stage_status(
                scan_states.get(file_id),
                has_detected_faces=file_id in detected_file_ids,
                has_region_error=file_id in error_file_ids,
                active_batch=file_id in active_vector_ids,
            )
            for file_id in ids
        }
        errors_ids = {file_id for file_id, state in statuses.items() if state == "failed"}
        processing_ids = {file_id for file_id, state in statuses.items() if state == "processing"}
        pending_ids = {file_id for file_id, state in statuses.items() if state == "pending"}
        completed_ids = {file_id for file_id, state in statuses.items() if state == "completed"}
        for file_id, error in scan_errors.items():
            error_details.setdefault(file_id, error)
        return {
            "total": len(ids),
            "completed": len(completed_ids),
            "pending": len(pending_ids),
            "processing": len(processing_ids),
            "errors": len(errors_ids),
            "detected": detected_regions,
            "error_file_ids": sorted(errors_ids),
            "error_details": error_details,
        }

    def enqueue_all(self, db) -> int:
        # Manual rescan is still stage 8: never enqueue media whose latest AI
        # job has not durably completed stage 7.
        latest_jobs = (
            select(Job.file_id.label("file_id"), func.max(Job.id).label("job_id"))
            .group_by(Job.file_id)
            .subquery()
        )
        stage7 = aliased(ProcessingStageRecord)
        media_query = (
            select(MediaFile)
            .join(latest_jobs, latest_jobs.c.file_id == MediaFile.id)
            .join(Job, Job.id == latest_jobs.c.job_id)
            .outerjoin(stage7, and_(stage7.job_id == Job.id, stage7.stage_index == 7))
            .where(
                MediaFile.is_missing.is_(False),
                MediaFile.is_hidden.is_(False),
                MediaFile.media_type.in_(("image", "video")),
                Job.status == "completed",
                or_(
                    stage7.status.in_(("completed", "skipped")),
                    and_(
                        stage7.id.is_(None),
                        MediaFile.status == "completed",
                        MediaFile.analysis_fingerprint != "",
                    ),
                ),
            )
        )
        scope_filter = catalog_path_filter(db, processing_scope.get_active_catalog_id())
        if scope_filter is not None:
            media_query = media_query.where(scope_filter)
        media_rows = db.scalars(media_query).all()
        queued = 0
        for media in media_rows:
            job = db.scalar(select(FaceScanJob).where(FaceScanJob.file_id == media.id))
            if job is None:
                db.add(FaceScanJob(file_id=media.id, status="pending", attempts=0, error=""))
            else:
                job.status = "pending"
                job.attempts = 0
                job.error = ""
                job.updated_at = datetime.utcnow()
            media.status = "processing"
            media.stage = "face_detection"
            media.progress = max(88, int(media.progress or 0))
            latest_job_id = db.scalar(select(func.max(Job.id)).where(Job.file_id == media.id))
            if not latest_job_id:
                job.status = "pending"
                job.error = "Ожидает подтверждённого завершения этапа 7."
                media.stage = "stage_7_wait"
                media.status = "processing"
                db.commit()
                return None
            latest_ai_job = db.get(Job, latest_job_id)
            stage7_record = db.scalar(select(ProcessingStageRecord).where(
                ProcessingStageRecord.job_id == latest_job_id,
                ProcessingStageRecord.stage_index == 7,
            ))
            if (
                latest_ai_job is None
                or latest_ai_job.status != "completed"
                or (
                    stage7_record is not None
                    and stage7_record.status not in {"completed", "skipped"}
                )
                or (
                    stage7_record is None
                    and not bool(media.analysis_fingerprint)
                )
            ):
                job.status = "pending"
                job.error = "Ожидает подтверждённого завершения этапа 7."
                db.commit()
                return None
            if latest_job_id:
                stage_record = db.scalar(select(ProcessingStageRecord).where(
                    ProcessingStageRecord.job_id == latest_job_id,
                    ProcessingStageRecord.stage_index == 8,
                ))
                if stage_record is None:
                    db.add(ProcessingStageRecord(
                        job_id=latest_job_id, file_id=media.id, stage_index=8,
                        stage_key="face_ai", status="pending",
                        message="Ручной повторный запуск полного анализа лиц.",
                        started_at=datetime.utcnow(),
                    ))
                else:
                    stage_record.status = "pending"
                    stage_record.started_at = datetime.utcnow()
                    stage_record.completed_at = None
                    stage_record.message = "Ручной повторный запуск полного анализа лиц."
            queued += 1
        db.commit()
        self.wake()
        return queued

    def _recover_interrupted_scan_jobs(self) -> dict:
        """Requeue only orphaned YuNet jobs when the face worker has no live task."""
        recovered = 0
        failed = 0
        now = datetime.utcnow()
        with SessionLocal() as db:
            jobs = db.scalars(
                select(FaceScanJob)
                .join(MediaFile, MediaFile.id == FaceScanJob.file_id)
                .where(
                    FaceScanJob.status == "processing",
                    MediaFile.media_type.in_(("image", "video")),
                    MediaFile.is_missing.is_(False),
                    MediaFile.is_hidden.is_(False),
                )
            ).all()
            for job in jobs:
                if int(job.attempts or 0) >= 3:
                    job.status = "error"
                    job.error = "Обработка YuNet прерывалась три раза; требуется повтор этапа 8."
                    failed += 1
                else:
                    job.status = "pending"
                    job.error = "Восстановлено после прерывания face-worker; файл возвращён в очередь."
                    recovered += 1
                job.updated_at = now
            if jobs:
                db.commit()
        return {"recovered": recovered, "failed": failed}

    def _recover_interrupted_scan_job(self, job_id: int, reason: str) -> None:
        """Release one scan claim when its coroutine is cancelled before finalization."""
        with SessionLocal() as db:
            job = db.get(FaceScanJob, int(job_id))
            if not job or job.status != "processing":
                return
            now = datetime.utcnow()
            if int(job.attempts or 0) >= 3:
                job.status = "error"
                job.error = (str(reason or "YuNet interrupted") + " · исчерпаны попытки")[:2000]
            else:
                job.status = "pending"
                job.error = (str(reason or "YuNet interrupted") + " · повтор в очереди")[:2000]
            job.updated_at = now
            media = db.get(MediaFile, job.file_id)
            if media:
                latest_job_id = db.scalar(select(func.max(Job.id)).where(Job.file_id == media.id))
                stage_record = db.scalar(select(ProcessingStageRecord).where(
                    ProcessingStageRecord.job_id == latest_job_id,
                    ProcessingStageRecord.stage_index == 8,
                )) if latest_job_id else None
                if stage_record:
                    stage_record.status = "failed" if job.status == "error" else "pending"
                    stage_record.completed_at = now if job.status == "error" else None
                    stage_record.message = job.error
            db.commit()

    def _record_vectorization_analytics(self, region_ids: list[int], elapsed_seconds: float) -> None:
        """Attribute one AdaFace batch duration to source files by their face-crop counts."""
        ids = sorted({int(value) for value in (region_ids or []) if str(value).isdigit()})
        elapsed = max(0.0, float(elapsed_seconds or 0.0))
        if not ids or elapsed <= 0:
            return
        with SessionLocal() as db:
            rows = db.execute(
                select(FaceRegion.file_id, func.count(FaceRegion.id))
                .where(FaceRegion.id.in_(ids))
                .group_by(FaceRegion.file_id)
            ).all()
            media_ids = [int(file_id) for file_id, _count in rows]
            media_rows = db.scalars(select(MediaFile).where(MediaFile.id.in_(media_ids))).all() if media_ids else []
            media_by_id = {int(media.id): media for media in media_rows}
        counts = {int(file_id): int(count) for file_id, count in rows}
        total_faces = sum(counts.values())
        if total_faces <= 0:
            return
        for file_id, count in counts.items():
            media = media_by_id.get(file_id)
            if media is not None:
                record_operation(
                    "face_vectorization", media.media_type, media.size,
                    elapsed * count / total_faces, media.duration,
                )

    def _fail_region_batch(self, region_ids: list[int], message: str) -> int:
        """Persist a fatal AdaFace batch failure instead of retrying the same faces forever."""
        ids = sorted({int(value) for value in (region_ids or []) if str(value).isdigit()})
        if not ids:
            return 0
        safe_message = str(message or "Неизвестная ошибка AdaFace")[:1800]
        now = datetime.utcnow()
        with SessionLocal() as db:
            regions = db.scalars(select(FaceRegion).where(
                FaceRegion.id.in_(ids),
                FaceRegion.status == "detected",
            )).all()
            file_ids = sorted({int(row.file_id) for row in regions})
            for region in regions:
                region.status = "error"
                region.error = safe_message
            for file_id in file_ids:
                media = db.get(MediaFile, file_id)
                if not media:
                    continue
                media.status = "error"
                media.stage = "face_detection"
                media.progress = max(88, int(media.progress or 0))
                media.error = safe_message
                media.analysis_error = safe_message
                latest_job_id = db.scalar(select(func.max(Job.id)).where(Job.file_id == file_id))
                if latest_job_id:
                    record = db.scalar(select(ProcessingStageRecord).where(
                        ProcessingStageRecord.job_id == latest_job_id,
                        ProcessingStageRecord.stage_index == 8,
                    ))
                    if record:
                        record.stage_key = "face_ai"
                        record.status = "failed"
                        record.completed_at = now
                        record.message = safe_message
            db.commit()
            return len(file_ids)

    async def run_until_idle(self):
        """Execute stage 8 inside the main Processing Worker until its durable queue drains."""
        if self.running:
            raise RuntimeError("Этап 8 уже выполняется в текущем Processing Worker.")
        self._stop = False
        await self._run(stop_when_idle=True)

    async def _run(self, *, stop_when_idle: bool = False):
        self.running = True
        if self.ai is not None:
            begin_stage = getattr(self.ai, "begin_stage", None)
            if callable(begin_stage):
                begin_stage("face-worker:stage8")
        logger.info("[SYSTEM_EVENT] Stage 8 executor entered by the main Processing Worker.")
        try:
            try:
                recovery = await asyncio.to_thread(self._recover_interrupted_scan_jobs)
                if recovery["recovered"] or recovery["failed"]:
                    logger.warning(
                        "[SYSTEM_EVENT] Stage 8 startup recovery: requeued=%s failed=%s.",
                        recovery["recovered"], recovery["failed"],
                    )
            except Exception:
                logger.exception("Stage 8 startup recovery failed; the worker will still enter its recovery loop.")

            if settings.enable_face_detection:
                try:
                    model_status = await asyncio.to_thread(face_models_status)
                    if model_status.get("ready"):
                        logger.info("[SYSTEM_EVENT] YuNet/AdaFace model files are verified and ready.")
                    else:
                        missing = [
                            str(item.get("filename") or key)
                            for key, item in (model_status.get("models") or {}).items()
                            if not item.get("installed")
                        ]
                        logger.warning(
                            "Stage 8 model preflight: YuNet/AdaFace weights are not verified; "
                            "the worker will attempt the managed local download. Missing: %s",
                            ", ".join(missing) or "unknown",
                        )
                except Exception:
                    logger.exception("Stage 8 model preflight failed; the worker will still process and record the per-file error.")
            while not self._stop:
                try:
                    if self.paused:
                        await asyncio.sleep(0.25)
                        continue
                    if not settings.enable_face_detection:
                        if stop_when_idle:
                            break
                        await asyncio.sleep(0.5)
                        continue

                    scan = await asyncio.to_thread(self._take_next_scan)
                    if scan:
                        try:
                            self.current = {
                                "kind": "detection",
                                "file_id": scan["file_id"],
                                "file_ids": [int(scan["file_id"])],
                                "scan_job_id": scan["job_id"],
                                "name": scan["name"],
                                "path": scan.get("path", ""),
                                "media_type": scan.get("media_type", "image"),
                                "size_bytes": scan.get("size_bytes", 0),
                                "media_duration_seconds": scan.get("duration", 0),
                                "file_started_at": scan.get("file_started_at"),
                                "stage_started_at": scan.get("stage_started_at"),
                                "stage_index": 8,
                                "stage_total": 8,
                                "stage": "stage_8",
                                "stage_label": "8/8 · YuNet: обнаружение лиц",
                            }
                            logger.info("[SYSTEM_EVENT] YuNet started file_id=%s.", scan["file_id"])
                            if self.ai is not None:
                                self.ai.trace(
                                    "-> Этап 8: начато обнаружение лиц YuNet",
                                    media_id=scan["file_id"],
                                    file_name=scan.get("name"),
                                )
                            scan_started = time.perf_counter()
                            await asyncio.to_thread(self._scan_media, scan["file_id"])
                            scan_elapsed = max(0.0, time.perf_counter() - scan_started)
                            await asyncio.to_thread(self._finish_scan, scan["job_id"], "")
                            await asyncio.to_thread(
                                record_operation, "face_detection",
                                scan.get("media_type", "image"), scan.get("size_bytes", 0),
                                scan_elapsed, scan.get("duration", 0),
                            )
                            if self.ai is not None:
                                self.ai.trace(
                                    "<- Этап 8: обнаружение лиц завершено",
                                    media_id=scan["file_id"],
                                    file_name=scan.get("name"),
                                )
                            self.last_error = ""
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            self.last_error = str(exc)
                            logger.exception("Stage 8 YuNet failed for media_id=%s", scan.get("file_id"))
                            await asyncio.to_thread(self._finish_scan, scan["job_id"], str(exc))
                        finally:
                            self.current = None
                        continue

                    pending = await asyncio.to_thread(self._pending_regions)
                    if pending:
                        region_ids = [int(row["id"]) for row in pending]
                        active_file_ids = sorted({
                            int(row["file_id"]) for row in pending if row.get("file_id") is not None
                        })
                        first_region = pending[0]
                        self.current = {
                            "kind": "vectorization",
                            "file_id": first_region.get("file_id"),
                            "file_ids": active_file_ids,
                            "name": first_region.get("name", ""),
                            "path": first_region.get("path", ""),
                            "media_type": first_region.get("media_type", "image"),
                            "size_bytes": first_region.get("size_bytes", 0),
                            "media_duration_seconds": first_region.get("duration", 0),
                            "file_started_at": first_region.get("file_started_at"),
                            "stage_started_at": first_region.get("stage_started_at"),
                            "stage_index": 8,
                            "stage_total": 8,
                            "stage": "stage_8",
                            "stage_label": "8/8 · PyTorch AdaFace: векторизация 512D",
                            "phase": "vectorization",
                            "phase_label": "PyTorch AdaFace: векторизация 512D",
                            "phase_progress": 0,
                            "processed_in_batch": 0,
                            "batch_size": len(region_ids),
                        }
                        try:
                            logger.info(
                                "[SYSTEM_EVENT] AdaFace batch started: regions=%s files=%s.",
                                len(region_ids), len(active_file_ids),
                            )
                            if self.ai is not None:
                                self.ai.trace(
                                    "-> Этап 8: начата PyTorch AdaFace векторизация 512D",
                                    media_id=first_region.get("file_id"),
                                    file_name=first_region.get("name"),
                                    regions=len(region_ids),
                                    files=len(active_file_ids),
                                )
                            vectorization_started = time.perf_counter()
                            try:
                                changed_profile_ids = await asyncio.to_thread(
                                    self._vectorize_and_cluster, region_ids
                                )
                                vectorization_elapsed = max(0.0, time.perf_counter() - vectorization_started)
                                await asyncio.to_thread(
                                    self._record_vectorization_analytics, region_ids, vectorization_elapsed
                                )
                            except asyncio.CancelledError:
                                raise
                            except Exception as exc:
                                self.last_error = str(exc)
                                logger.exception("AdaFace vectorization batch failed; isolating affected files.")
                                failed_files = await asyncio.to_thread(
                                    self._fail_region_batch, region_ids, str(exc)
                                )
                                logger.error(
                                    "[SYSTEM_EVENT] AdaFace batch failed and was isolated: failed_files=%s.",
                                    failed_files,
                                )
                                continue

                            if self.ai is not None and settings.vision_model:
                                self.current = {
                                    **self.current,
                                    "kind": "vision_review",
                                    "stage": "stage_8",
                                    "stage_label": "8/8 · Ollama VLM: проверка спорных кластеров",
                                    "phase": "vlm_arbitration",
                                    "phase_label": "Ollama VLM: проверка спорных кластеров",
                                    "phase_progress": 0,
                                    "processed_in_batch": len(region_ids),
                                    "batch_size": len(region_ids),
                                }
                                logger.info(
                                    "[SYSTEM_EVENT] Stage 8 Ollama VLM review started: regions=%s files=%s.",
                                    len(region_ids), len(active_file_ids),
                                )
                                if self.ai is not None:
                                    self.ai.trace(
                                        "-> Этап 8: начата Ollama VLM-проверка качества и схожести лиц",
                                        media_id=first_region.get("file_id"),
                                        file_name=first_region.get("name"),
                                    )
                                try:
                                    await asyncio.wait_for(
                                        self._review_faces_with_vision(region_ids),
                                        timeout=120.0,
                                    )
                                    self._set_stage8_phase("vlm_arbitration", "Ollama VLM: спорные пары проверены", 100)
                                    logger.info("[SYSTEM_EVENT] Stage 8 Ollama VLM review completed.")
                                except asyncio.CancelledError:
                                    raise
                                except Exception as exc:
                                    logger.exception(
                                        "Stage-8 Ollama VLM review failed or timed out; keeping AdaFace clusters."
                                    )
                                    self.last_error = (
                                        "Ollama VLM-проверка лиц не завершилась; сохранены результаты AdaFace: "
                                        + str(exc)[:500]
                                    )
                            # Reconsider the global singleton backlog against only
                            # centroids touched by this batch. This lets a person seen
                            # in earlier files join a profile created in a later batch.
                            if changed_profile_ids:
                                moved = await asyncio.to_thread(
                                    self.recompute_and_reevaluate, changed_profile_ids
                                )
                                logger.info(
                                    "[SYSTEM_EVENT] Stage 8 singleton reconciliation: profiles=%s moved=%s.",
                                    len(changed_profile_ids), moved,
                                )
                            self._set_stage8_phase("profile_assembly", "Финальная сборка профилей и аватаров", 100)
                            logger.info(
                                "[SYSTEM_EVENT] AdaFace batch completed: regions=%s files=%s.",
                                len(region_ids), len(active_file_ids),
                            )
                            if self.ai is not None:
                                self.ai.trace(
                                    "<- Этап 8: AdaFace/HDBSCAN глобальная группировка завершена",
                                    media_id=first_region.get("file_id"),
                                    file_name=first_region.get("name"),
                                    regions=len(region_ids),
                                    files=len(active_file_ids),
                                )
                            if not self.last_error.startswith("Ollama VLM-проверка"):
                                self.last_error = ""
                        except asyncio.CancelledError:
                            raise
                        finally:
                            self.current = None
                        continue
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.last_error = str(exc)
                    logger.exception("Unhandled Stage-8 worker iteration error; worker will recover and continue.")
                    await asyncio.sleep(1.0)
                if stop_when_idle:
                    break
                await asyncio.sleep(0.25)
        except asyncio.CancelledError:
            logger.info("[SYSTEM_EVENT] Stage 8 face-worker cancellation requested.")
            raise
        finally:
            active = self.current or {}
            scan_job_id = active.get("scan_job_id")
            if scan_job_id:
                try:
                    await asyncio.to_thread(
                        self._recover_interrupted_scan_job,
                        int(scan_job_id),
                        "YuNet worker was interrupted",
                    )
                    logger.warning(
                        "[SYSTEM_EVENT] Released interrupted YuNet scan job_id=%s.",
                        scan_job_id,
                    )
                except Exception:
                    logger.exception("Could not release interrupted YuNet job_id=%s", scan_job_id)
            try:
                from app.services.face_engine import unload_runtime as unload_yunet_runtime
                from app.services.face_adaface import unload_runtime as unload_adaface_runtime
                await asyncio.to_thread(unload_yunet_runtime)
                await asyncio.to_thread(unload_adaface_runtime)
                if self.ai is not None:
                    end_stage = getattr(self.ai, "end_stage", None)
                    if callable(end_stage):
                        await end_stage("face-worker:stage8", reason="face_stage_complete")
            except Exception:
                logger.warning("Could not release local face/VLM models after Stage 8.", exc_info=True)
            self.running = False
            self.current = None
            logger.info("[SYSTEM_EVENT] Stage 8 face-worker stopped.")


    def _take_next_scan(self):
        with SessionLocal() as db:
            # The main Processing Worker owns stage 8. Enforce the catalog-wide
            # 1–7 barrier here as well, so stale/manual scan rows cannot bypass it.
            active_catalog_id = processing_scope.get_active_catalog_id()
            latest_jobs = (
                select(func.max(Job.id).label("job_id"))
                .group_by(Job.file_id)
                .subquery()
            )
            active_jobs_query = (
                select(Job.id)
                .join(latest_jobs, Job.id == latest_jobs.c.job_id)
                .join(MediaFile, MediaFile.id == Job.file_id)
                .where(
                    Job.status.in_(("queued", "processing", "retry_wait", "error", "failed")),
                    MediaFile.is_missing.is_(False),
                    MediaFile.is_hidden.is_(False),
                )
            )
            scope_filter = catalog_path_filter(db, active_catalog_id)
            if scope_filter is not None:
                active_jobs_query = active_jobs_query.where(scope_filter)
            if int(db.scalar(select(func.count()).select_from(active_jobs_query.subquery())) or 0):
                return None

            scan_query = (
                select(FaceScanJob)
                .join(MediaFile, MediaFile.id == FaceScanJob.file_id)
                .where(
                    FaceScanJob.status == "pending",
                    MediaFile.stage == "face_detection",
                    MediaFile.media_type.in_(("image", "video")),
                    MediaFile.is_missing.is_(False),
                    MediaFile.is_hidden.is_(False),
                )
                .order_by(FaceScanJob.id)
            )
            if scope_filter is not None:
                scan_query = scan_query.where(scope_filter)
            job = db.scalar(scan_query.limit(1))
            if not job:
                return None
            job.status = "processing"
            job.attempts = int(job.attempts or 0) + 1
            job.error = ""
            job.updated_at = datetime.utcnow()
            media = db.get(MediaFile, job.file_id)
            if not media or media.is_missing or not Path(media.path).is_file():
                job.status = "error"
                job.error = "Исходный файл отсутствует или недоступен для YuNet."
                job.updated_at = datetime.utcnow()
                db.commit()
                logger.error("[SYSTEM_EVENT] YuNet input missing: face_scan_job_id=%s.", job.id)
                return None
            result = {
                "job_id": job.id, "file_id": media.id, "path": media.path,
                "media_type": media.media_type, "name": media.name,
                "duration": float(media.duration or 0), "size_bytes": int(media.size or 0),
            }
            latest_job_id = db.scalar(select(func.max(Job.id)).where(Job.file_id == media.id))
            latest_ai_job = db.get(Job, latest_job_id) if latest_job_id else None
            stage7_record = db.scalar(select(ProcessingStageRecord).where(
                ProcessingStageRecord.job_id == latest_job_id,
                ProcessingStageRecord.stage_index == 7,
            )) if latest_job_id else None
            if (
                latest_ai_job is None
                or latest_ai_job.status != "completed"
                or (
                    stage7_record is not None
                    and stage7_record.status not in {"completed", "skipped"}
                )
                or (
                    stage7_record is None
                    and not bool(media.analysis_fingerprint)
                )
            ):
                job.status = "pending"
                job.error = "Ожидает подтверждённого завершения этапа 7."
                media.stage = "stage_7_wait"
                media.status = "processing"
                db.commit()
                logger.info(
                    "[SYSTEM_EVENT] Stage 8 scan deferred until stage 7 is complete: media_id=%s.",
                    media.id,
                )
                return None
            if latest_job_id:
                stage_record = db.scalar(select(ProcessingStageRecord).where(
                    ProcessingStageRecord.job_id == latest_job_id,
                    ProcessingStageRecord.stage_index == 8,
                ))
                stage_started = datetime.utcnow()
                if stage_record:
                    # Each retry starts a fresh measured Stage-8 attempt.
                    stage_record.status = "processing"
                    stage_record.started_at = stage_started
                    stage_record.completed_at = None
                    stage_record.message = "YuNet: обнаружение и AdaFace: векторизация/группировка."
                # Stage 1 may have completed hours earlier; the visible timer
                # starts when this face-analysis attempt is actually claimed.
                result["file_started_at"] = time.time()
                result["stage_started_at"] = result["file_started_at"]
            db.commit()
            return result

    def _finish_scan(self, job_id: int, error: str):
        with SessionLocal() as db:
            job = db.get(FaceScanJob, job_id)
            if not job:
                return
            if error and int(job.attempts or 0) < 3:
                # A transient decoder / ONNX / filesystem failure gets two
                # bounded retries before being isolated to this one media file.
                job.status = "pending"
                job.error = (
                    f"Повтор {int(job.attempts or 0)}/3 после ошибки: {str(error)}"
                )[:2000]
            else:
                job.status = "error" if error else "completed"
                job.error = str(error or "")[:2000]
            job.updated_at = datetime.utcnow()
            db.commit()

    def _scan_media(self, media_id: int):
        if not settings.enable_face_detection:
            raise RuntimeError("Включи «Обнаружение лиц» в настройках анализа перед пересканированием.")
        with SessionLocal() as db:
            media = db.get(MediaFile, media_id)
            if not media or media.is_missing or not Path(media.path).is_file():
                return
            path = media.path
            media_type = media.media_type
            duration = float(media.duration or 0)

        if not is_face_media_type(media_type):
            raise RuntimeError(f"Этап 8 поддерживает только изображения и видео; получен тип: {media_type!r}.")
        detections = []
        if media_type == "image":
            faces, state, message = detect_faces_detailed(path, media_id=media_id, frame_time=None)
            if state != "completed":
                raise RuntimeError(message)
            detections.extend(faces)
        elif media_type == "video":
            data_root = resolve_data_path(settings.data_dir)
            frame_dir = data_root / "frames" / f"faces_{media_id}_{uuid.uuid4().hex[:8]}"
            frame_dir.mkdir(parents=True, exist_ok=True)
            frames = []
            try:
                frames = scene_frames(
                    path, str(frame_dir),
                    interval_seconds=max(1, int(settings.video_frame_interval)),
                    max_frames=MAX_VIDEO_FACE_FRAMES,
                    min_scene_seconds=float(settings.scene_min_seconds),
                    threshold=float(settings.scene_detection_threshold),
                    use_scenes=bool(settings.enable_scene_detection),
                    duration_seconds=duration,
                )
                for frame_path, timestamp in frames:
                    faces, state, message = detect_faces_detailed(
                        frame_path, media_id=media_id, frame_time=float(timestamp)
                    )
                    if state != "completed":
                        raise RuntimeError(message)
                    detections.extend(faces)
            finally:
                shutil.rmtree(frame_dir, ignore_errors=True)
        else:
            return

        with SessionLocal() as db:
            persist_face_detections(db, media_id, detections)
            db.commit()

    def _pending_regions(self):
        with SessionLocal() as db:
            # AdaFace has its own queue, so it must obey the same catalog barrier
            # as YuNet. Otherwise stale detections could vectorize during stages 1–7.
            # Stage 8 is archive-global: vectorize every persisted detection
            # after the global stages 1–7 barrier, regardless of selected catalog.
            latest_jobs = (
                select(func.max(Job.id).label("job_id"))
                .group_by(Job.file_id)
                .subquery()
            )
            active_jobs_query = (
                select(Job.id)
                .join(latest_jobs, Job.id == latest_jobs.c.job_id)
                .join(MediaFile, MediaFile.id == Job.file_id)
                .where(
                    Job.status.in_(("queued", "processing", "retry_wait", "error", "failed")),
                    MediaFile.is_missing.is_(False),
                    MediaFile.is_hidden.is_(False),
                )
            )
            if int(db.scalar(select(func.count()).select_from(active_jobs_query.subquery())) or 0):
                return []

            # Stage 3 may persist raw YuNet detections, but stage 8 must not
            # vectorize them until the file has completed the graph stage.
            regions_query = (
                select(FaceRegion)
                .join(MediaFile, MediaFile.id == FaceRegion.file_id)
                .where(
                    FaceRegion.status == "detected",
                    MediaFile.media_type.in_(("image", "video")),
                    MediaFile.is_missing.is_(False),
                    MediaFile.is_hidden.is_(False),
                )
                .order_by(FaceRegion.id)
            )
            rows = db.scalars(regions_query.limit(BATCH_SIZE)).all()
            if not rows:
                return []

            media_ids = sorted({int(row.file_id) for row in rows})
            latest_jobs = db.execute(
                select(Job.file_id, func.max(Job.id))
                .where(Job.file_id.in_(media_ids))
                .group_by(Job.file_id)
            ).all()
            job_id_by_media = {int(media_id): int(job_id) for media_id, job_id in latest_jobs}
            latest_job_ids = list(job_id_by_media.values())
            if not latest_job_ids:
                return []
            latest_ai_jobs = {
                int(job.id): job
                for job in db.scalars(select(Job).where(Job.id.in_(latest_job_ids))).all()
            }
            stage7_records = {
                int(record.job_id): record
                for record in db.scalars(select(ProcessingStageRecord).where(
                    ProcessingStageRecord.job_id.in_(latest_job_ids),
                    ProcessingStageRecord.stage_index == 7,
                )).all()
            }
            media_by_id = {
                int(media.id): media
                for media in db.scalars(select(MediaFile).where(MediaFile.id.in_(media_ids))).all()
            }
            stage7_ready_ids = set()
            for media_id, job_id in job_id_by_media.items():
                ai_job = latest_ai_jobs.get(job_id)
                stage7_record = stage7_records.get(job_id)
                media = media_by_id.get(media_id)
                if (
                    ai_job is not None
                    and ai_job.status == "completed"
                    and (
                        (stage7_record is not None and stage7_record.status in {"completed", "skipped"})
                        or (stage7_record is None and media is not None and bool(media.analysis_fingerprint))
                    )
                ):
                    stage7_ready_ids.add(media_id)
            rows = [row for row in rows if int(row.file_id) in stage7_ready_ids]
            if not rows:
                return []
            media_ids = sorted({int(row.file_id) for row in rows})
            active_job_ids = {job_id_by_media[media_id] for media_id in media_ids}
            stage_records = db.scalars(select(ProcessingStageRecord).where(
                ProcessingStageRecord.job_id.in_(list(active_job_ids)),
                ProcessingStageRecord.stage_index == 8,
            )).all()
            stage_by_job = {int(record.job_id): record for record in stage_records}

            # A terminally failed file is not eligible for background retries.
            # Its residual detected regions stay queued only after an explicit retry
            # resets stage-8 journal state to pending.
            failed_media_ids = {
                media_id for media_id, job_id in job_id_by_media.items()
                if stage_by_job.get(job_id) is not None
                and stage_by_job[job_id].status == "failed"
            }
            rows = [row for row in rows if int(row.file_id) not in failed_media_ids]
            if not rows:
                return []
            media_ids = sorted({int(row.file_id) for row in rows})
            active_job_ids = {job_id_by_media[media_id] for media_id in media_ids if media_id in job_id_by_media}
            stage_records = [record for record in stage_records if int(record.job_id) in active_job_ids]
            stage_by_job = {int(record.job_id): record for record in stage_records}

            # Update the stage journal in a batch rather than doing per-face queries.
            vector_batch_started = datetime.utcnow()
            for record in stage_records:
                record.stage_key = "face_ai"
                if record.status != "processing" or record.started_at is None:
                    record.started_at = vector_batch_started
                record.status = "processing"
                record.completed_at = None
                record.message = "AdaFace PyTorch: построение 512D эмбеддингов и глобальная кластеризация."

            # The dashboard needs timing details for only the first active file in
            # this vectorization batch. All region IDs remain available to AdaFace.
            first_file_id = int(rows[0].file_id)
            first_media = db.get(MediaFile, first_file_id)
            first_job_id = job_id_by_media.get(first_file_id)
            batch_started_epoch = time.time()
            result = [{"id": row.id, "file_id": int(row.file_id)} for row in rows]
            result[0].update({
                "name": first_media.name if first_media else "",
                "path": first_media.path if first_media else "",
                "media_type": first_media.media_type if first_media else "image",
                "size_bytes": int(first_media.size or 0) if first_media else 0,
                "duration": float(first_media.duration or 0) if first_media else 0,
                # Display the active AdaFace batch duration, not source-file age.
                "file_started_at": batch_started_epoch,
                "stage_started_at": batch_started_epoch,
            })
            db.commit()
            return result

    def _vectorize_and_cluster(self, region_ids: list[int]):
        with self._mutation_lock:
            return self._vectorize_and_cluster_locked(region_ids)

    def _vectorize_and_cluster_locked(self, region_ids: list[int]):
        """Vectorize the current batch, then deterministically re-cluster the entire face archive."""
        from app.services.face_adaface import ADA_MODEL, extract_embeddings

        requested_ids = sorted({int(value) for value in (region_ids or []) if str(value).isdigit()})
        if not requested_ids:
            return []
        vectors: dict[int, np.ndarray] = {}
        errors: dict[int, str] = {}
        with SessionLocal() as db:
            rows = db.scalars(select(FaceRegion).where(FaceRegion.id.in_(requested_ids))).all()
            snapshots = [
                (int(row.id), row.aligned_crop, row.aligned_path, row.feature, str(row.feature_model or ""))
                for row in rows
            ]

        pending_ids = []
        pending_crops = []
        for region_id, crop_blob, aligned_path, stored_feature, stored_model in snapshots:
            # 512D dimensions alone are insufficient: vectors from distinct
            # AdaFace checkpoints must never enter the same global cluster run.
            cached = feature_from_blob(stored_feature) if stored_model == ADA_MODEL["feature_version"] else None
            if cached is not None:
                vectors[region_id] = cached
                continue
            try:
                crop = crop_blob
                if not crop:
                    if not aligned_path:
                        raise RuntimeError("Не найден кэш выровненного кропа лица 112×112.")
                    crop_path = (resolve_data_path(settings.data_dir) / Path(aligned_path)).resolve()
                    data_root = resolve_data_path(settings.data_dir).resolve()
                    crop_path.relative_to(data_root)
                    if not crop_path.is_file():
                        raise RuntimeError("Файл-кэш выровненного лица отсутствует.")
                    crop = crop_path.read_bytes()
                pending_ids.append(region_id)
                pending_crops.append(crop)
            except Exception as exc:
                errors[region_id] = str(exc)

        # Batch inference is preferred; a corrupt crop is isolated and does not
        # fail otherwise healthy regions in the same worker batch.
        total_pending = len(pending_crops)
        self._set_stage8_phase("vectorization", "PyTorch AdaFace: TTA и построение 512D-векторов", 0)
        if not total_pending:
            self._set_stage8_phase("vectorization", "512D-векторы уже актуальны", 100)
        for offset in range(0, total_pending, 32):
            crop_batch = pending_crops[offset:offset + 32]
            id_batch = pending_ids[offset:offset + 32]
            try:
                batch_vectors = extract_embeddings(crop_batch)
                for region_id, vector in zip(id_batch, batch_vectors):
                    vectors[region_id] = vector
            except Exception as batch_error:
                logger.warning("AdaFace batch decode/inference failed; isolating individual crops: %s", batch_error)
                for region_id, crop in zip(id_batch, crop_batch):
                    try:
                        vectors[region_id] = extract_embeddings([crop])[0]
                    except Exception as exc:
                        errors[region_id] = str(exc)
            self._set_stage8_phase(
                "vectorization",
                "PyTorch AdaFace: обработано кропов " + str(min(offset + len(crop_batch), total_pending)) + "/" + str(total_pending),
                int(100 * min(offset + len(crop_batch), total_pending) / max(1, total_pending)),
            )

        with SessionLocal() as db:
            rows = db.scalars(select(FaceRegion).where(FaceRegion.id.in_(requested_ids))).all()
            by_id = {int(row.id): row for row in rows}
            for region_id, vector in vectors.items():
                row = by_id.get(region_id)
                if row:
                    row.feature = feature_to_blob(vector)
                    row.feature_dim = 512
                    row.feature_model = ADA_MODEL["feature_version"]
                    row.error = ""
            for region_id, error in errors.items():
                row = by_id.get(region_id)
                if row:
                    row.status = "error"
                    row.error = error[:1000]
            db.commit()

        self._set_stage8_phase("clustering", "Глобальная кластеризация HDBSCAN", 0)

        with SessionLocal() as db:
            # Include every valid embedding from every completed/partial scan.
            # A vector from an older model revision is stale even when it is also 512D.
            all_rows = db.scalars(
                select(FaceRegion).where(
                    FaceRegion.status.in_(("detected", "clustered")),
                    FaceRegion.feature.is_not(None),
                ).order_by(FaceRegion.id)
            ).all()
            valid_rows = []
            valid_vectors = []
            for row in all_rows:
                if str(row.feature_model or "") != ADA_MODEL["feature_version"]:
                    row.feature = None
                    row.feature_dim = 0
                    row.feature_model = ""
                    has_aligned_crop = bool(row.aligned_crop or row.aligned_path)
                    if has_aligned_crop:
                        row.status = "detected"
                        row.error = ""
                    else:
                        # Old detections without a persisted aligned crop cannot
                        # be passed to AdaFace. Surface them as actionable errors
                        # instead of queueing a job that can never be vectorized.
                        row.status = "error"
                        row.error = "Нет выровненного кропа 112×112 для текущей AdaFace-модели. Повторите YuNet-детекцию."
                    continue
                vector = feature_from_blob(row.feature)
                if vector is None:
                    if row.status == "clustered":
                        row.status = "detected"
                    continue
                row.feature_dim = 512
                valid_rows.append(row)
                valid_vectors.append(vector)

            if not valid_rows:
                db.commit()
                return []

            profiles = db.scalars(select(FaceProfile).order_by(FaceProfile.id)).all()
            profiles_by_id = {int(profile.id): profile for profile in profiles}
            verified_profile_ids = {
                int(value) for value in db.scalars(
                    select(FaceRegion.profile_id).where(
                        FaceRegion.profile_id.is_not(None),
                        FaceRegion.is_verified.is_(True),
                    ).distinct()
                ).all()
            }
            anchor_profile_ids = {
                profile_id for profile_id, profile in profiles_by_id.items()
                if profile.manual_name or profile_id in verified_profile_ids
            }

            # Keep genuinely unusable crops out of the identity graph. They
            # remain visible in a dedicated review bucket and can be rescanned;
            # they never become fake "people" or contaminate centroids.
            poor_quality_count = 0
            for row in valid_rows:
                old_profile_id = int(row.profile_id or 0)
                if (
                    old_profile_id not in anchor_profile_ids
                    and not row.is_verified
                    and _is_poor_quality_face(row)
                ):
                    row.profile_id = None
                    row.status = "poor_quality"
                    row.is_single = False
                    row.is_single_passerby = False
                    row.error = "Недостаточно деталей для надёжного распознавания (размер/резкость/уверенность)."
                    poor_quality_count += 1
            valid_rows = [row for row in valid_rows if row.status != "poor_quality"]

            # User-confirmed regions and every region in a renamed profile are
            # immutable anchors. New observations may join them, but clustering
            # never moves or renames the anchor examples themselves.
            anchor_rows = [
                row for row in valid_rows
                if row.is_verified or int(row.profile_id or 0) in anchor_profile_ids
            ]
            movable_rows = [
                row for row in valid_rows
                if not row.is_verified and int(row.profile_id or 0) not in anchor_profile_ids
            ]
            all_vectors_by_id = {
                int(row.id): vector for row, vector in zip(valid_rows, valid_vectors)
            }

            anchor_centroids = {}
            for profile_id in sorted(anchor_profile_ids):
                profile = profiles_by_id.get(profile_id)
                if profile is None:
                    continue
                centroid = recompute_profile_centroid(db, profile)
                if centroid is not None:
                    anchor_centroids[profile_id] = (profile, centroid)

            prior_profile_by_region_id = {
                int(row.id): int(row.profile_id or 0) for row in valid_rows
            }
            core_candidates = [row for row in movable_rows if _is_core_face(row)]
            soft_candidates = [row for row in movable_rows if not _is_core_face(row)]

            # Core observations may first join an immutable user-confirmed person.
            # Weak observations are deliberately held back until every core centroid is frozen.
            core_unassigned = []
            changed_profile_ids = set(anchor_profile_ids)
            for row in core_candidates:
                vector = all_vectors_by_id[int(row.id)]
                scored = []
                for profile_id, (profile, centroid) in anchor_centroids.items():
                    similarity = float(np.dot(vector, centroid))
                    threshold = (
                        MANUAL_PROFILE_THRESHOLD
                        if (profile.manual_name or profile_id in verified_profile_ids)
                        else AUTOMATIC_PROFILE_THRESHOLD
                    )
                    scored.append((similarity, threshold, profile_id))
                scored.sort(key=lambda item: (-item[0], item[2]))
                if scored:
                    best_score, threshold, best_id = scored[0]
                    margin = best_score - (scored[1][0] if len(scored) > 1 else -1.0)
                    if best_score >= threshold and margin >= 0.035:
                        row.profile_id = best_id
                        row.status = "clustered"
                        row.error = ""
                        changed_profile_ids.add(best_id)
                        continue
                core_unassigned.append(row)

            self._set_stage8_phase(
                "clustering",
                "8.1 · Сборка чистых ядер людей (только score ≥ 0.75, лицо ≥ 48×48)",
                5,
            )
            core_clusters: list[list[FaceRegion]] = []
            if len(core_unassigned) == 1:
                core_clusters = [core_unassigned]
            elif len(core_unassigned) > 1:
                matrix = np.stack([
                    all_vectors_by_id[int(row.id)] for row in core_unassigned
                ]).astype(np.float32)
                labels = None
                try:
                    import hdbscan
                    # L2-normalized embeddings: Euclidean distance sqrt(2 - 2*cos)
                    # is the exact conversion of the requested cosine boundary.
                    clusterer = hdbscan.HDBSCAN(
                        min_cluster_size=2,
                        min_samples=1,
                        metric="euclidean",
                        cluster_selection_method="eom",
                        cluster_selection_epsilon=float(
                            np.sqrt(2.0 * (1.0 - CORE_CLUSTER_COSINE_THRESHOLD))
                        ),
                        approx_min_span_tree=True,
                        core_dist_n_jobs=1,
                    )
                    labels = clusterer.fit_predict(matrix)
                except ImportError:
                    try:
                        from sklearn.cluster import AgglomerativeClustering
                        labels = AgglomerativeClustering(
                            n_clusters=None,
                            metric="cosine",
                            linkage="average",
                            distance_threshold=1.0 - CORE_CLUSTER_COSINE_THRESHOLD,
                        ).fit_predict(matrix)
                    except ImportError:
                        # Conservative deterministic fallback: every member must
                        # match every existing group member at cosine >= 0.52.
                        core_clusters = _split_cluster_by_cosine(
                            core_unassigned, all_vectors_by_id
                        )
                if labels is not None:
                    grouped_labels: dict[int, list[FaceRegion]] = {}
                    noise_rows = []
                    for row, label in zip(core_unassigned, labels):
                        label = int(label)
                        if label < 0:
                            # HDBSCAN noise remains a singleton; never let noise
                            # observations seed a second weak-face clustering pass.
                            noise_rows.append(row)
                        else:
                            grouped_labels.setdefault(label, []).append(row)
                    for members in grouped_labels.values():
                        core_clusters.extend(
                            _split_cluster_by_cosine(members, all_vectors_by_id)
                        )
                    core_clusters.extend([[row] for row in noise_rows])

            # Keep stable automatic profile IDs by maximum overlap with the previous run.
            old_members: dict[int, set[int]] = {}
            for row in valid_rows:
                old_profile_id = prior_profile_by_region_id.get(int(row.id), 0)
                if old_profile_id and old_profile_id not in anchor_profile_ids:
                    old_members.setdefault(old_profile_id, set()).add(int(row.id))
            reusable_profiles = {
                profile_id: profile
                for profile_id, profile in profiles_by_id.items()
                if profile_id not in anchor_profile_ids and not profile.manual_name
            }
            used_profile_ids: set[int] = set()

            def assign_automatic_groups(groups, phase_label: str, progress_start: int, progress_span: int):
                groups = sorted(
                    groups,
                    key=lambda group: min(int(row.id) for row in group),
                )
                total_groups = max(1, len(groups))
                for group_index, members in enumerate(groups):
                    member_ids = {int(row.id) for row in members}
                    overlap_candidates = [
                        (len(member_ids & prior_ids), profile_id)
                        for profile_id, prior_ids in old_members.items()
                        if profile_id in reusable_profiles and profile_id not in used_profile_ids
                    ]
                    overlap_candidates.sort(key=lambda item: (-item[0], item[1]))
                    if overlap_candidates and overlap_candidates[0][0] > 0:
                        profile_id = overlap_candidates[0][1]
                        profile = reusable_profiles[profile_id]
                    else:
                        profile = create_face_profile(db)
                        profile_id = int(profile.id)
                        reusable_profiles[profile_id] = profile
                    used_profile_ids.add(profile_id)
                    changed_profile_ids.add(profile_id)
                    for row in members:
                        row.profile_id = profile_id
                        row.status = "clustered"
                        row.error = ""
                        row.is_single = len(members) == 1
                        row.is_single_passerby = len(members) == 1
                    self._set_stage8_phase(
                        "clustering",
                        f"{phase_label}: сохранение назначений",
                        progress_start + int(
                            progress_span * (group_index + 1) / total_groups
                        ),
                    )

            # Stage 8.1: HDBSCAN sees only strong, large, non-extreme-profile faces.
            assign_automatic_groups(
                core_clusters,
                "8.1 · Чистые ядра людей",
                20,
                35,
            )
            # Second pass: merge only unambiguous duplicate core identities.
            # Dates are deliberately not used as a gate: a person photographed
            # in 2016 and 2026 must remain comparable. Clothing/body context is
            # never allowed to override facial identity.
            core_hac_merges = _merge_duplicate_core_profiles(db, profiles_by_id)
            core_centroids = _profile_core_centroids(db)

            # Stage 8.2: one-way soft assignment against the frozen Stage-8.1 centroids.
            # Weak faces are never compared with each other and never update these centroids.
            self._set_stage8_phase(
                "clustering",
                "8.2 · Притягивание мелких лиц и сложных ракурсов (Soft Assignment)",
                60,
            )
            soft_singletons: list[list[FaceRegion]] = []
            soft_assigned = 0
            for index, row in enumerate(soft_candidates):
                vector = all_vectors_by_id[int(row.id)]
                degraded = _is_degraded_soft_face(row)
                match = _best_centroid_match(
                    vector,
                    core_centroids,
                    0.50 if degraded else SOFT_ASSIGNMENT_COSINE_THRESHOLD,
                    0.08 if degraded else SOFT_ASSIGNMENT_MIN_MARGIN,
                )
                if match is None:
                    # No match means a standalone passerby observation. Do not
                    # form weak-to-weak clusters, even if several look similar.
                    soft_singletons.append([row])
                else:
                    profile_id, _score = match
                    row.profile_id = profile_id
                    row.status = "clustered"
                    row.error = ""
                    changed_profile_ids.add(profile_id)
                    soft_assigned += 1
                if (index + 1) % 32 == 0 or index + 1 == len(soft_candidates):
                    self._set_stage8_phase(
                        "clustering",
                        "8.2 · Soft Assignment: сопоставление со стабильными центроидами",
                        60 + int(25 * (index + 1) / max(1, len(soft_candidates))),
                    )

            # Each unmatched weak observation gets its own passerby profile.
            assign_automatic_groups(
                soft_singletons,
                "8.2 · Одиночные сложные лица",
                86,
                9,
            )
            logger.info(
                "Stage 8 two-pass clustering: core_candidates=%s core_clusters=%s "
                "soft_candidates=%s soft_assigned=%s soft_singletons=%s "
                "poor_quality=%s core_hac_merges=%s",
                len(core_candidates),
                len(core_clusters),
                len(soft_candidates),
                soft_assigned,
                len(soft_singletons),
                poor_quality_count,
                core_hac_merges,
            )

            # Anchors remain assigned to their original profile. Recompute all
            # touched centroids and exact unique-frame passerby state in one commit.
            touched_ids = set(changed_profile_ids)
            for profile_id in sorted(touched_ids):
                profile = db.get(FaceProfile, profile_id)
                if profile is not None:
                    recompute_profile_centroid(db, profile)

            # Delete only empty automatic profiles. Renamed profiles are retained
            # even if temporarily empty (e.g. while legacy crops are being re-embedded).
            for profile_id, profile in list(profiles_by_id.items()):
                if profile.manual_name or profile_id in anchor_profile_ids:
                    continue
                remaining = db.scalar(
                    select(FaceRegion.id).where(
                        FaceRegion.profile_id == profile_id,
                        FaceRegion.status == "clustered",
                    ).limit(1)
                )
                if remaining is None:
                    db.delete(profile)

            db.commit()
            self._set_stage8_phase("clustering", "Глобальные кластеры собраны", 100)
            return sorted(touched_ids)

    def _set_stage8_phase(self, phase: str, label: str, progress: int) -> None:
        current = self.current or {}
        self.current = {
            **current,
            "phase": phase,
            "phase_label": label,
            "phase_progress": max(0, min(100, int(progress))),
        }

    async def _review_faces_with_vision(self, region_ids: list[int]) -> None:
        """Validate real-face crops and reconcile only borderline automatic profile pairs."""
        if self.ai is None or not settings.vision_model:
            return

        ids = sorted({int(value) for value in (region_ids or []) if str(value).isdigit()})
        if not ids:
            return

        with SessionLocal() as db:
            changed_profile_ids = {
                int(value) for value in db.scalars(
                    select(FaceRegion.profile_id).where(
                        FaceRegion.id.in_(ids),
                        FaceRegion.status == "clustered",
                        FaceRegion.profile_id.is_not(None),
                    ).distinct()
                ).all()
            }
            verified_profile_ids = {
                int(value) for value in db.scalars(
                    select(FaceRegion.profile_id).where(
                        FaceRegion.profile_id.is_not(None),
                        FaceRegion.is_verified.is_(True),
                    ).distinct()
                ).all()
            }
            manual_profile_ids = {
                int(value) for value in db.scalars(
                    select(FaceProfile.id).where(FaceProfile.manual_name.is_(True))
                ).all()
            }
            # A profile with any user-confirmed region or a manual name is a
            # hard anchor and is never even considered by automatic VLM merging.
            locked_profile_ids = verified_profile_ids | manual_profile_ids
            unlocked_profiles = FaceProfile.id.not_in(locked_profile_ids)
            changed_profiles = db.scalars(
                select(FaceProfile).where(
                    FaceProfile.id.in_(changed_profile_ids),
                    FaceProfile.manual_name.is_(False),
                    FaceProfile.centroid.is_not(None),
                    unlocked_profiles,
                )
            ).all()
            all_profiles = db.scalars(
                select(FaceProfile).where(
                    FaceProfile.manual_name.is_(False),
                    FaceProfile.centroid.is_not(None),
                    unlocked_profiles,
                ).order_by(FaceProfile.id)
            ).all()
            profiles_by_id = {int(profile.id): profile for profile in all_profiles}
            core_centroid_ids = set(_profile_core_centroids(db, list(profiles_by_id)))
            profiles_by_id = {
                profile_id: profile
                for profile_id, profile in profiles_by_id.items()
                if profile_id in core_centroid_ids
            }
            changed_profiles = [
                profile for profile in changed_profiles
                if int(profile.id) in profiles_by_id
            ]

            # Review only crops produced/vectorized in this worker batch. Do not
            # materialize every FaceRegion in a 100k-media archive just to choose samples.
            sample_rows = db.scalars(
                select(FaceRegion).where(
                    FaceRegion.id.in_(ids),
                    FaceRegion.profile_id.in_(list(profiles_by_id)),
                    FaceRegion.status == "clustered",
                    FaceRegion.aligned_path.is_not(None),
                    FaceRegion.is_verified.is_(False),
                ).order_by(FaceRegion.sharpness.desc(), FaceRegion.score.desc(), FaceRegion.id)
            ).all() if profiles_by_id else []
            samples_by_profile: dict[int, list[dict]] = {}
            for region in sample_rows:
                profile_id = int(region.profile_id)
                samples = samples_by_profile.setdefault(profile_id, [])
                if len(samples) >= 2:
                    continue
                samples.append({
                    "id": int(region.id),
                    "file_id": int(region.file_id),
                    "path": str(region.aligned_path or ""),
                    "thumbnail": str(region.thumbnail_path or ""),
                })

            # Quality review is intentionally independent from profile centroids.
            # Soft-only/singleton profiles have no core centroid but still need
            # to be checked for false detections.
            quality_rows = db.scalars(
                select(FaceRegion).where(
                    FaceRegion.id.in_(ids),
                    FaceRegion.status == "clustered",
                    FaceRegion.is_verified.is_(False),
                    or_(
                        and_(FaceRegion.aligned_path.is_not(None), FaceRegion.aligned_path != ""),
                        and_(FaceRegion.thumbnail_path.is_not(None), FaceRegion.thumbnail_path != ""),
                    ),
                ).order_by(FaceRegion.sharpness.desc(), FaceRegion.score.desc(), FaceRegion.id)
            ).all()


        data_root = resolve_data_path(settings.data_dir)

        def encode_sample(
            sample,
            *,
            context_first=False,
            max_side: int = VISION_FACE_MAX_IMAGE_SIDE,
        ):
            # For face-validity checks, use the unwarped context crop first.
            # The aligned 112x112 image can make clothing/shoulder fragments look
            # plausible after landmark warping. Downscale context crops before
            # sending them to VLM so two images stay inside its 4K context budget.
            keys = ("thumbnail", "path") if context_first else ("path", "thumbnail")
            for key in keys:
                value = sample.get(key)
                if not value:
                    continue
                try:
                    path = (data_root / Path(value)).resolve()
                    if not path.is_file():
                        continue
                    payload = path.read_bytes()
                    try:
                        import cv2
                        image = cv2.imdecode(
                            np.frombuffer(payload, dtype=np.uint8),
                            cv2.IMREAD_COLOR,
                        )
                        if image is not None:
                            height, width = image.shape[:2]
                            longest = max(height, width)
                            side_limit = max(128, min(768, int(max_side)))
                            if longest > side_limit:
                                scale = side_limit / float(longest)
                                resized = cv2.resize(
                                    image,
                                    (
                                        max(1, int(round(width * scale))),
                                        max(1, int(round(height * scale))),
                                    ),
                                    interpolation=cv2.INTER_AREA,
                                )
                                ok, encoded = cv2.imencode(
                                    ".jpg",
                                    resized,
                                    [cv2.IMWRITE_JPEG_QUALITY, 86],
                                )
                                if ok:
                                    payload = encoded.tobytes()
                    except Exception:
                        # Keep the original file if optional downscaling fails.
                        pass
                    return base64.b64encode(payload).decode("ascii")
                except (OSError, ValueError):
                    continue
            return ""

        # Validate every new unverified detection in bounded batches, including
        # weak/singleton profiles that have no identity-core centroid.
        quality_candidates = []
        for region in quality_rows:
            if not _is_face_quality_review_candidate(region, self._vision_reviewed_regions):
                continue
            sample = {
                "id": int(region.id),
                "file_id": int(region.file_id),
                "path": str(region.aligned_path or ""),
                "thumbnail": str(region.thumbnail_path or ""),
            }
            encoded = encode_sample(sample, context_first=True)
            if encoded:
                quality_candidates.append((sample, encoded))

        invalid_region_ids: set[int] = set()
        quality_prompt = FACE_QUALITY_PROMPT
        quality_reviewed = 0
        quality_batches = 0
        quality_batch_size = MAX_VISION_QUALITY_IMAGES_PER_REQUEST
        offset = 0
        while offset < len(quality_candidates):
            batch = quality_candidates[offset:offset + quality_batch_size]
            quality_batches += 1
            try:
                quality_raw = await self.ai.generate(
                    quality_prompt,
                    settings.vision_model,
                    images=[item[1] for item in batch],
                    thinking_role="vision",
                    thinking_override=False,
                    options={"temperature": 0.1, "num_ctx": 4096, "num_predict": 220},
                    response_format="json",
                    system_prompt_override=FACE_REVIEW_SYSTEM_PROMPT,
                    stream_context={
                        "media_id": "faces:quality-review",
                        "file_name": f"Проверка качества обнаруженных лиц · {offset + 1}-{offset + len(batch)}",
                        "is_final": True,
                    },
                )
                quality_result = self.ai.parse_json(quality_raw, strict=True)
            except Exception as exc:
                if _is_vision_context_overflow(exc) and len(batch) > 1:
                    quality_batch_size = max(1, len(batch) // 2)
                    logger.warning(
                        "Vision face-quality context overflow; retrying with %s image(s) per request.",
                        quality_batch_size,
                    )
                    continue
                logger.warning(
                    "Vision face-quality batch failed (offset=%s, size=%s); detections remain unmodified.",
                    offset, len(batch), exc_info=True,
                )
                offset += len(batch)
                continue

            items = quality_result.get("items") if isinstance(quality_result, dict) else None
            if not isinstance(items, list) or len(items) != len(batch):
                keys = sorted(str(key) for key in quality_result) if isinstance(quality_result, dict) else []
                logger.error(
                    "Vision face-quality schema mismatch (offset=%s): expected exactly %s ordered items; got %s keys=%s",
                    offset,
                    len(batch),
                    len(items) if isinstance(items, list) else type(items).__name__,
                    keys,
                )
                offset += len(batch)
                continue
            for batch_index, item in enumerate(items):
                if not isinstance(item, dict) or not isinstance(item.get("valid_human_face"), bool):
                    logger.error(
                        "Vision face-quality item schema mismatch (offset=%s item=%s): keys=%s",
                        offset,
                        batch_index,
                        sorted(str(key) for key in item) if isinstance(item, dict) else type(item).__name__,
                    )
                    continue
                try:
                    confidence = float(item.get("confidence"))
                except (TypeError, ValueError):
                    logger.error(
                        "Vision face-quality item missing numeric confidence (offset=%s item=%s).",
                        offset,
                        batch_index,
                    )
                    continue
                if not np.isfinite(confidence) or not 0.0 <= confidence <= 1.0:
                    continue
                sample_id = int(batch[batch_index][0]["id"])
                self._vision_reviewed_regions.add(sample_id)
                quality_reviewed += 1
                logger.info(
                    "Stage 8 VLM face validity: region=%s valid=%s confidence=%.3f threshold=0.850",
                    sample_id,
                    item["valid_human_face"],
                    confidence,
                )
                if confidence >= 0.85 and item["valid_human_face"] is True:
                    self._vision_valid_regions.add(sample_id)
                elif confidence >= 0.85 and item["valid_human_face"] is False:
                    self._vision_valid_regions.discard(sample_id)
                    invalid_region_ids.add(sample_id)
            offset += len(batch)

        if quality_reviewed or quality_candidates:
            logger.info(
                "Stage 8 VLM face-quality review: candidates=%s reviewed=%s rejected=%s batches=%s max_images_per_request=%s",
                len(quality_candidates),
                quality_reviewed,
                len(invalid_region_ids),
                quality_batches,
                MAX_VISION_QUALITY_IMAGES_PER_REQUEST,
            )

        if invalid_region_ids:
            with self._mutation_lock, SessionLocal() as db:
                invalid_rows = db.scalars(
                    select(FaceRegion).where(
                        FaceRegion.id.in_(sorted(invalid_region_ids)),
                        FaceRegion.status == "clustered",
                        FaceRegion.is_verified.is_(False),
                    )
                ).all()
                affected_profiles = set()
                for region in invalid_rows:
                    if region.profile_id:
                        affected_profiles.add(int(region.profile_id))
                    duplicate = db.scalar(select(IgnoredFace.id).where(
                        IgnoredFace.file_id == region.file_id,
                        IgnoredFace.frame_time == region.frame_time,
                        IgnoredFace.x == region.x,
                        IgnoredFace.y == region.y,
                        IgnoredFace.width == region.width,
                        IgnoredFace.height == region.height,
                    ).limit(1))
                    if duplicate is None:
                        db.add(IgnoredFace(
                            file_id=region.file_id,
                            frame_time=region.frame_time,
                            x=region.x,
                            y=region.y,
                            width=region.width,
                            height=region.height,
                        ))
                    region.profile_id = None
                    region.status = "ignored"
                    region.error = "Vision: исключено как не являющееся реальным лицом человека."
                for profile_id in affected_profiles:
                    profile = db.get(FaceProfile, profile_id)
                    if profile and not profile.manual_name:
                        recompute_profile_centroid(db, profile)
                        remaining = db.scalar(select(FaceRegion.id).where(
                            FaceRegion.profile_id == profile_id,
                            FaceRegion.status == "clustered",
                        ).limit(1))
                        if remaining is None:
                            db.delete(profile)
                db.commit()

        # Compare only the few closest automatic profile centroids near the AdaFace
        # decision boundary. Strong matches were already merged mathematically.
        with SessionLocal() as db:
            # The persisted centroids remain core-only. A temporary soft probe
            # pool allows small/low-score singletons to be compared, but only
            # after an explicit VLM pair confirmation can they be merged.
            current_centroids = {
                profile_id: vector
                for profile_id, vector in _profile_core_centroids(db).items()
                if profile_id not in locked_profile_ids
            }
            soft_probe_centroids = {
                profile_id: vector
                for profile_id, vector in _profile_soft_singleton_probes(db).items()
                if profile_id not in current_centroids
            }

        candidate_centroids = {**current_centroids, **soft_probe_centroids}
        soft_profile_ids = set(soft_probe_centroids)
        candidate_pairs = []
        lower_bound = max(0.18, AUTOMATIC_PROFILE_THRESHOLD - 0.16)
        for profile_id in changed_profile_ids:
            left = candidate_centroids.get(profile_id)
            if left is None:
                continue
            for other_id, right in candidate_centroids.items():
                if other_id == profile_id:
                    continue
                pair = tuple(sorted((profile_id, other_id)))
                if pair in self._vision_reviewed_pairs:
                    continue
                score = float(np.dot(left, right))
                uses_soft_probe = profile_id in soft_profile_ids or other_id in soft_profile_ids
                upper_bound = 1.01 if uses_soft_probe else AUTOMATIC_PROFILE_THRESHOLD + 0.08
                if lower_bound <= score < upper_bound:
                    candidate_pairs.append((score, pair, uses_soft_probe))
        candidate_pairs.sort(key=lambda item: item[0], reverse=True)

        # Pair arbitration may only see profiles that have at least one crop
        # explicitly confirmed as a real human face by the quality pass above.
        validated_region_ids = sorted(self._vision_valid_regions)
        if validated_region_ids:
            with SessionLocal() as db:
                validated_profile_ids = {
                    int(value)
                    for value in db.scalars(
                        select(FaceRegion.profile_id)
                        .where(
                            FaceRegion.id.in_(validated_region_ids),
                            FaceRegion.status == "clustered",
                            FaceRegion.profile_id.is_not(None),
                        )
                        .distinct()
                    ).all()
                    if value is not None
                }
        else:
            validated_profile_ids = set()
        candidate_pairs = _filter_face_pairs_to_validated_profiles(
            candidate_pairs,
            validated_profile_ids,
        )

        reviewed_now = 0
        review_total = min(MAX_VISION_PAIR_REVIEWS_PER_BATCH, len(candidate_pairs))
        if not review_total:
            self._set_stage8_phase("vlm_arbitration", "Пограничных пар для Ollama VLM нет", 100)
        for score, pair, uses_soft_probe in candidate_pairs:
            if pair in self._vision_reviewed_pairs:
                continue
            if reviewed_now >= MAX_VISION_PAIR_REVIEWS_PER_BATCH:
                break
            reviewed_now += 1
            left_id, right_id = pair
            with SessionLocal() as db:
                left_profile = db.get(FaceProfile, left_id)
                right_profile = db.get(FaceProfile, right_id)
                if (
                    not left_profile or not right_profile
                    or left_profile.manual_name or right_profile.manual_name
                ):
                    self._vision_reviewed_pairs.add(pair)
                    continue
                validated_region_ids = sorted(self._vision_valid_regions)
                if not validated_region_ids:
                    self._vision_reviewed_pairs.add(pair)
                    continue

                def best_pair_sample(profile_id: int):
                    return db.scalar(
                        select(FaceRegion).where(
                            FaceRegion.profile_id == profile_id,
                            FaceRegion.id.in_(validated_region_ids),
                            FaceRegion.status == "clustered",
                            FaceRegion.aligned_path.is_not(None),
                            FaceRegion.is_verified.is_(False),
                        ).order_by(
                            FaceRegion.sharpness.desc(),
                            FaceRegion.score.desc(),
                            FaceRegion.id,
                        ).limit(1)
                    )

                left_sample = best_pair_sample(left_id)
                right_sample = best_pair_sample(right_id)
                sample_objects = [row for row in (left_sample, right_sample) if row is not None]
                encoded_pair = []
                for region in sample_objects:
                    sample = {"path": region.aligned_path, "thumbnail": region.thumbnail_path}
                    # Compare the original context crop, not only the warped 112x112
                    # alignment. This helps the VLM reject neck/shoulder/clothing false positives.
                    encoded_pair.append((int(region.id), encode_sample(sample, context_first=True)))
            encoded_pair = [(region_id, encoded) for region_id, encoded in encoded_pair if encoded]
            if len(encoded_pair) < 2:
                self._vision_reviewed_pairs.add(pair)
                continue

            pair_prompt = (
                "Сравни два профиля, каждый из которых уже прошёл отдельную проверку качества "
                "и подтверждён как реальное человеческое лицо. Первое изображение — профиль A, "
                "второе — профиль B. Определи только одно: это один и тот же человек или разные люди? "
                "Учитывай, что один и тот же человек может выглядеть иначе из-за очков, освещения, "
                "поворота головы, расстояния и ракурса. Не считай одинаковые плакаты, рисунки или "
                "статуи одним человеком. Не делай предположений о личности или чувствительных признаках. "
                "Объединяй только при ясном совпадении устойчивых черт лица. "
                "Верни только JSON с двумя ключами: "
                '{"same_person":true,"confidence":0.93}. '
                "same_person должен быть boolean; confidence — уверенность 0..1 именно в том, "
                "что оба подтверждённых лица принадлежат одному человеку. "
                "Не добавляй других полей."
            )
            pair_context = {
                "media_id": f"faces:compare:{left_id}:{right_id}",
                "file_name": f"Vision-сравнение профилей {left_id} и {right_id}",
                "is_final": True,
            }
            pair_options = {
                "temperature": 0.1,
                "num_ctx": 4096,
                "num_predict": 180,
            }
            try:
                pair_raw = await self.ai.generate(
                    pair_prompt,
                    settings.vision_model,
                    images=[item[1] for item in encoded_pair],
                    thinking_role="vision",
                    thinking_override=False,
                    options=pair_options,
                    response_format="json",
                    system_prompt_override=FACE_REVIEW_SYSTEM_PROMPT,
                    stream_context=pair_context,
                )
            except Exception as exc:
                if not _is_vision_context_overflow(exc):
                    self._vision_reviewed_pairs.add(pair)
                    logger.warning(
                        "Vision face-pair request failed for %s; leaving profiles separate.",
                        pair,
                        exc_info=True,
                    )
                    continue

                # Rare large crops can still exceed 4K. Re-encode both context
                # samples more aggressively and retry once before giving up.
                smaller_pair = []
                with SessionLocal() as db:
                    for region_id in (int(item[0]) for item in encoded_pair):
                        region = db.get(FaceRegion, region_id)
                        if region is None:
                            continue
                        sample = {
                            "path": str(region.aligned_path or ""),
                            "thumbnail": str(region.thumbnail_path or ""),
                        }
                        encoded = encode_sample(
                            sample,
                            context_first=True,
                            max_side=256,
                        )
                        if encoded:
                            smaller_pair.append((region_id, encoded))
                if len(smaller_pair) < 2:
                    self._vision_reviewed_pairs.add(pair)
                    continue
                try:
                    pair_raw = await self.ai.generate(
                        pair_prompt,
                        settings.vision_model,
                        images=[item[1] for item in smaller_pair],
                        thinking_role="vision",
                        thinking_override=False,
                        options=pair_options,
                        response_format="json",
                        system_prompt_override=FACE_REVIEW_SYSTEM_PROMPT,
                        stream_context=pair_context,
                    )
                    encoded_pair = smaller_pair
                except Exception:
                    self._vision_reviewed_pairs.add(pair)
                    logger.warning(
                        "Vision face-pair retry failed for %s; leaving profiles separate.",
                        pair,
                        exc_info=True,
                    )
                    continue
            try:
                pair_result = self.ai.parse_json(pair_raw, strict=True)
            except Exception:
                self._vision_reviewed_pairs.add(pair)
                logger.warning("Vision face-pair response is not valid JSON for %s", pair, exc_info=True)
                continue
            if not isinstance(pair_result, dict):
                self._vision_reviewed_pairs.add(pair)
                logger.error("Vision face-pair schema mismatch for %s: expected JSON object.", pair)
                continue
            if not isinstance(pair_result.get("same_person"), bool):
                self._vision_reviewed_pairs.add(pair)
                logger.error(
                    "Vision face-pair schema mismatch for %s: expected same_person boolean; got keys=%s",
                    pair,
                    sorted(str(key) for key in pair_result),
                )
                continue
            try:
                confidence = float(pair_result.get("confidence") or 0.0)
            except (TypeError, ValueError):
                confidence = 0.0
            if not np.isfinite(confidence) or not 0.0 <= confidence <= 1.0:
                confidence = 0.0

            self._vision_reviewed_pairs.add(pair)
            self._set_stage8_phase(
                "vlm_arbitration",
                "Ollama VLM: проверено пар " + str(reviewed_now) + "/" + str(review_total),
                int(100 * reviewed_now / max(1, review_total)),
            )
            with self._mutation_lock, SessionLocal() as db:
                left_profile = db.get(FaceProfile, left_id)
                right_profile = db.get(FaceProfile, right_id)
                if (
                    not left_profile or not right_profile
                    or left_profile.manual_name or right_profile.manual_name
                ):
                    continue
                pair_confidence_threshold = 0.88 if uses_soft_probe else 0.78
                if (
                    pair_result.get("same_person") is True
                    and confidence >= pair_confidence_threshold
                ):
                    # Preserve the larger centroid as the target; both profiles must
                    # be automatic so a user's manually named identity is immutable.
                    left_count = db.scalar(select(func.count(FaceRegion.id)).where(
                        FaceRegion.profile_id == left_id,
                        FaceRegion.status == "clustered",
                    )) or 0
                    right_count = db.scalar(select(func.count(FaceRegion.id)).where(
                        FaceRegion.profile_id == right_id,
                        FaceRegion.status == "clustered",
                    )) or 0
                    target_id, source_id = (
                        (left_id, right_id) if left_count >= right_count else (right_id, left_id)
                    )
                    source = db.get(FaceProfile, source_id)
                    target = db.get(FaceProfile, target_id)
                    if source and target and not source.manual_name and not target.manual_name:
                        db.query(FaceRegion).filter(
                            FaceRegion.profile_id == source_id,
                            FaceRegion.status == "clustered",
                        ).update(
                            {"profile_id": target_id, "is_verified": False, "is_single": False},
                            synchronize_session=False,
                        )
                        recompute_profile_centroid(db, target)
                        db.delete(source)
                        logger.info(
                            "Vision merged automatic face profiles %s -> %s (similarity=%.3f confidence=%.2f)",
                            source_id, target_id, score, confidence,
                        )
                else:
                    for profile_id in pair:
                        profile = db.get(FaceProfile, profile_id)
                        if profile and not profile.manual_name:
                            recompute_profile_centroid(db, profile)
                db.commit()

    def recompute_and_reevaluate(self, profile_ids: list[int] | None = None) -> int:
        with self._mutation_lock:
            return self._recompute_and_reevaluate_locked(profile_ids)

    def _recompute_and_reevaluate_locked(self, profile_ids: list[int] | None = None) -> int:
        """Reconcile every singleton against every known core person, not only this batch."""
        moved = 0
        with SessionLocal() as db:
            # Re-evaluation is also the migration path for already-clustered
            # observations: quarantine unusable legacy crops before matching.
            quarantined = _quarantine_existing_poor_quality(db)
            if quarantined:
                logger.info("Stage 8 quality quarantine moved %s legacy face crops", quarantined)
            # profile_ids describes which profiles caused the reconciliation to run;
            # it must NOT restrict the candidate pool. A face from today's batch
            # can belong to a person whose last appearance was processed months ago.
            profiles = db.scalars(select(FaceProfile)).all()
            profiles_by_id = {int(profile.id): profile for profile in profiles}
            # Re-run the conservative core-only second pass during manual
            # recalculation too, so old singleton duplicates can converge even
            # when no new media has entered the archive.
            duplicate_core_merges = _merge_duplicate_core_profiles(db, profiles_by_id)
            if duplicate_core_merges:
                db.flush()
                profiles = db.scalars(select(FaceProfile)).all()
                profiles_by_id = {int(profile.id): profile for profile in profiles}
            core_centroids = _profile_core_centroids(db)
            centroids = _reevaluation_centroid_candidates(
                profiles_by_id,
                core_centroids,
            )
            if not centroids:
                db.commit()
                return 0

            singles = db.scalars(
                select(FaceRegion).where(
                    FaceRegion.status == "clustered",
                    FaceRegion.is_single.is_(True),
                    FaceRegion.feature.is_not(None),
                    FaceRegion.is_verified.is_(False),
                ).order_by(FaceRegion.id)
            ).all()
            touched_profile_ids = set()
            for region in singles:
                vector = feature_from_blob(region.feature)
                if vector is None:
                    continue
                candidate_centroids = {
                    profile_id: centroid
                    for profile_id, (_profile, centroid) in centroids.items()
                    if profile_id != int(region.profile_id or 0)
                }
                threshold = (
                    CORE_CLUSTER_COSINE_THRESHOLD
                    if _is_core_face(region)
                    else SOFT_ASSIGNMENT_COSINE_THRESHOLD
                )
                match = _best_centroid_match(
                    vector,
                    candidate_centroids,
                    threshold,
                    SOFT_ASSIGNMENT_MIN_MARGIN,
                )
                if match is None:
                    continue
                best_id, best_score = match
                old_id = int(region.profile_id or 0)
                region.profile_id = best_id
                region.is_single = False
                region.is_single_passerby = False
                touched_profile_ids.add(best_id)
                if old_id:
                    touched_profile_ids.add(old_id)
                moved += 1
                logger.info(
                    "Stage 8 global singleton reconciliation: region=%s profile=%s "
                    "cosine=%.4f candidate_profiles=%s",
                    region.id, best_id, best_score, len(candidate_centroids),
                )

            for profile_id in sorted(touched_profile_ids):
                profile = db.get(FaceProfile, profile_id)
                if profile:
                    recompute_profile_centroid(db, profile)
            db.commit()
        return moved

face_worker = FaceWorker()

[executed on device: ROSHKAM-PC (8158b889-95d4-46b5-9fb7-d67cca21929b)]