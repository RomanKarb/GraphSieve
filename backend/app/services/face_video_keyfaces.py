# SPDX-License-Identifier: GPL-3.0-only
"""Conservative, deterministic keyface selection within a single video."""

from __future__ import annotations

from typing import Iterable, Mapping

import numpy as np


def _unit(vector) -> np.ndarray | None:
    values = np.asarray(vector, dtype=np.float32).reshape(-1)
    if values.size != 512 or not np.isfinite(values).all():
        return None
    norm = float(np.linalg.norm(values))
    if not np.isfinite(norm) or norm <= 1e-12:
        return None
    return values / norm


def select_video_keyfaces(
    regions: Iterable[object],
    vectors_by_id: Mapping[int, np.ndarray],
    quality_by_id: Mapping[int, float],
    *,
    similarity_threshold: float = 0.58,
    min_margin: float = 0.04,
    max_keyfaces: int = 3,
    min_time_gap: float = 0.75,
) -> list[dict]:
    """Group one video's observations and retain up to three diverse, best crops.

    The function never sees observations from another file. Ambiguous matches
    start a new identity group rather than being force-merged.
    """
    candidates = []
    for region in regions:
        region_id = int(getattr(region, "id"))
        vector = _unit(vectors_by_id.get(region_id))
        if vector is None:
            continue
        candidates.append((
            float(quality_by_id.get(region_id, 0.0)),
            float(getattr(region, "frame_time", 0.0) or 0.0),
            region_id,
            vector,
        ))
    candidates.sort(key=lambda item: (-item[0], item[1], item[2]))

    groups: list[dict] = []
    for quality, frame_time, region_id, vector in candidates:
        ranked = []
        for index, group in enumerate(groups):
            centroid = _unit(np.mean(np.stack(group["vectors"]), axis=0))
            if centroid is None:
                continue
            ranked.append((float(np.dot(vector, centroid)), index))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        if ranked:
            best_score, best_index = ranked[0]
            second_score = ranked[1][0] if len(ranked) > 1 else -1.0
            # With only one candidate identity there is no competing centroid
            # to establish a safe margin, so require a stronger same-person score.
            required_score = max(similarity_threshold, 0.60) if len(ranked) == 1 else similarity_threshold
            if best_score >= required_score and best_score - second_score >= min_margin:
                groups[best_index]["members"].append((quality, frame_time, region_id, vector))
                groups[best_index]["vectors"].append(vector)
                continue
        groups.append({
            "members": [(quality, frame_time, region_id, vector)],
            "vectors": [vector],
        })

    result = []
    for group in groups:
        members = sorted(group["members"], key=lambda item: (-item[0], item[1], item[2]))
        keyfaces = []
        for member in members:
            if len(keyfaces) >= max(1, int(max_keyfaces)):
                break
            _quality, timestamp, _region_id, _vector = member
            if all(abs(timestamp - selected[1]) >= max(0.0, float(min_time_gap)) for selected in keyfaces):
                keyfaces.append(member)
        if not keyfaces and members:
            keyfaces = [members[0]]

        duplicate_to_keyface = {}
        selected_ids = {item[2] for item in keyfaces}
        for member in members:
            _quality, timestamp, region_id, vector = member
            if region_id in selected_ids:
                continue
            # Cosine is the primary identity criterion. When several keyframes
            # are equally similar (e.g. stable frontal video), attach the
            # occurrence to the temporally closest exemplar.
            nearest = max(
                keyfaces,
                key=lambda item: (
                    float(np.dot(vector, item[3])),
                    -abs(timestamp - item[1]),
                    -int(item[2]),
                ),
            )
            duplicate_to_keyface[region_id] = int(nearest[2])
        result.append({
            "keyface_ids": [int(item[2]) for item in keyfaces],
            "duplicate_to_keyface": duplicate_to_keyface,
        })
    return result
