# SPDX-License-Identifier: GPL-3.0-only
"""Bounded helpers for uploaded-file search and duplicate grouping."""
from __future__ import annotations

import hashlib
import itertools
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable


def sha256_file(path: str | Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalized_vector(value: Any):
    """Return a finite unit numpy vector from raw Qdrant/numpy-compatible data."""
    import numpy as np

    if isinstance(value, dict):
        if value and all(isinstance(item, (int, float)) for item in value.values()):
            value = list(value.values())
        elif value:
            value = next(iter(value.values()))
    try:
        vector = np.asarray(value, dtype=np.float32).reshape(-1)
    except Exception:
        return None
    if vector.size == 0 or not np.isfinite(vector).all():
        return None
    norm = float(np.linalg.norm(vector))
    return (vector / norm).astype(np.float32) if norm > 1e-12 else None


def vector_cosine(left: Any, right: Any) -> float | None:
    a = normalized_vector(left)
    b = normalized_vector(right)
    if a is None or b is None or a.size != b.size:
        return None
    import numpy as np
    return max(-1.0, min(1.0, float(np.dot(a, b))))


def visual_vector_from_point(point: Any):
    vector = getattr(point, "vector", None)
    if isinstance(vector, dict):
        vector = next(iter(vector.values()), None)
    return normalized_vector(vector)


def hamming_threshold_from_sensitivity(sensitivity: int) -> int:
    value = max(0, min(100, int(sensitivity)))
    return 4 + round(value * 0.12)


def visual_threshold_from_sensitivity(sensitivity: int) -> float:
    value = max(0, min(100, int(sensitivity)))
    return round(0.94 - value * 0.0015, 3)


def _hash_blocks(value: int, partitions: int = 17) -> Iterable[tuple[int, int, int]]:
    """Partition 64 bits into 17 disjoint blocks for a Hamming<=16 guarantee.

    If two 64-bit hashes differ in at most 16 bit positions, at least one of
    these 17 disjoint blocks is identical (pigeonhole principle).
    """
    partitions = max(1, min(64, int(partitions)))
    base, remainder = divmod(64, partitions)
    offset = 0
    for index in range(partitions):
        width = base + (1 if index < remainder else 0)
        mask = (1 << width) - 1
        yield index, width, (value >> offset) & mask
        offset += width


def perceptual_duplicate_groups(
    media_rows: Iterable[Any],
    threshold: int,
    *,
    max_candidates: int = 250_000,
) -> tuple[list[dict[str, Any]], int, bool]:
    """Build near-duplicate components using pHash/dHash LSH, then exact Hamming checks.

    Each candidate is generated from shared 17-way disjoint partitions in either
    pHash or dHash. If either 64-bit hash has Hamming distance <=16, the pair
    must share at least one unchanged partition. Candidate work is hard-bounded.
    """
    from app.services.similarity import parse_perceptual_hash, perceptual_hash_distances

    rows = []
    for media in media_rows:
        phash, dhash = parse_perceptual_hash(getattr(media, "perceptual_hash", None))
        if phash is not None:
            rows.append((media, phash, dhash))
    if len(rows) < 2:
        return [], 0, False

    buckets: dict[tuple[str, int, int, int], list[int]] = defaultdict(list)
    for index, (_media, phash, dhash) in enumerate(rows):
        for label, value in (("p", phash), ("d", dhash)):
            if value is None:
                continue
            for block_index, block_width, block_value in _hash_blocks(value):
                buckets[(label, block_index, block_width, block_value)].append(index)

    candidate_pairs: set[tuple[int, int]] = set()
    truncated = False
    for members in buckets.values():
        if len(members) < 2:
            continue
        for left, right in itertools.combinations(members, 2):
            pair = (left, right) if left < right else (right, left)
            if pair in candidate_pairs:
                continue
            if len(candidate_pairs) >= max_candidates:
                truncated = True
                break
            candidate_pairs.add(pair)
        if truncated:
            break

    parent = list(range(len(rows)))
    size = [1] * len(rows)

    def find(value: int) -> int:
        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value

    def union(left: int, right: int) -> None:
        a, b = find(left), find(right)
        if a == b:
            return
        if size[a] < size[b]:
            a, b = b, a
        parent[b] = a
        size[a] += size[b]

    scores: dict[tuple[int, int], float] = {}
    cutoff = max(0, min(16, int(threshold)))
    for left, right in candidate_pairs:
        left_media, _left_p, _left_d = rows[left]
        right_media, _right_p, _right_d = rows[right]
        if getattr(left_media, "media_type", "image") != getattr(right_media, "media_type", "image"):
            continue
        _p_distance, _d_distance, combined = perceptual_hash_distances(
            getattr(left_media, "perceptual_hash", None),
            getattr(right_media, "perceptual_hash", None),
        )
        if combined is not None and combined <= cutoff:
            union(left, right)
            scores[(left, right)] = 1.0 - combined / 64.0

    components: dict[int, list[int]] = defaultdict(list)
    for index in range(len(rows)):
        root = find(index)
        if size[root] > 1:
            components[root].append(index)

    scores_by_root: dict[int, list[float]] = defaultdict(list)
    for (left, right), score in scores.items():
        scores_by_root[find(left)].append(score)

    groups = []
    for root, members in components.items():
        pair_scores = scores_by_root.get(root, [])
        if not pair_scores:
            continue
        media_items = [rows[index][0] for index in members]
        average = sum(pair_scores) / len(pair_scores)
        first_hash = str(getattr(media_items[0], "perceptual_hash", "") or "")
        groups.append({
            "kind": "phash",
            "key": "phash:" + ",".join(str(item.id) for item in media_items),
            "label": "Похожие фото по pHash/dHash",
            "score": round(average, 4),
            "similarity_percent": round(average * 100),
            "count": len(media_items),
            "_media": media_items,
        })
    groups.sort(key=lambda item: (-item["similarity_percent"], -item["count"]))
    return groups, len(candidate_pairs), truncated


def series_candidate_pairs(
    media_rows: Iterable[Any],
    *,
    window_seconds: float = 180.0,
    max_files: int = 10_000,
) -> tuple[list[tuple[int, int, float]], bool]:
    """Return same-folder capture-time pairs inside a bounded three-minute window."""
    from app.services.similarity import capture_datetime

    rows = list(media_rows)
    truncated = len(rows) > max_files
    rows = rows[:max_files]
    folders: dict[str, list[tuple[datetime, int]]] = defaultdict(list)
    for media in rows:
        path = str(getattr(media, "path", "") or "")
        timestamp = capture_datetime(media)
        if not path or timestamp is None:
            continue
        folders[str(Path(path).parent)].append((timestamp, int(media.id)))

    pairs: list[tuple[int, int, float]] = []
    for values in folders.values():
        values.sort(key=lambda item: (item[0], item[1]))
        for index, (left_time, left_id) in enumerate(values):
            for next_index in range(index + 1, len(values)):
                right_time, right_id = values[next_index]
                delta = (right_time - left_time).total_seconds()
                if delta > window_seconds:
                    break
                if delta >= 0:
                    pairs.append((left_id, right_id, delta))
                    if len(pairs) >= 100_000:
                        return pairs, True
    return pairs, truncated
