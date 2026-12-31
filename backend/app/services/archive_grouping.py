# SPDX-License-Identifier: GPL-3.0-only
"""Pure helpers for revision-aware, batch archive grouping."""
from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable


_STOPWORDS = frozenset({
    "это", "этот", "эта", "эти", "того", "также", "который", "которая", "которые",
    "есть", "был", "была", "были", "быть", "будет", "будут", "может", "могут",
    "очень", "просто", "здесь", "там", "где", "когда", "если", "или", "для",
    "как", "что", "при", "над", "под", "между", "после", "перед", "через",
    "один", "одна", "одно", "несколько", "разные", "другие", "сам", "сама",
    "the", "and", "for", "with", "from", "this", "that", "there", "have",
    "are", "was", "were", "into", "about", "your", "their", "you", "all",
})


def archive_grouping_scope_key(catalog_id: int | None) -> str:
    """Stable database key for either one catalog or the whole archive."""
    return f"catalog:{int(catalog_id)}" if catalog_id not in (None, "", 0) else "all"


def archive_grouping_catalog_scopes(db, catalog_id: int | None) -> list[int | None]:
    """Return one scope for every enabled catalog inside the selected processing root."""
    import os
    from sqlalchemy import select
    from app.db.models import Catalog

    enabled = db.scalars(
        select(Catalog).where(Catalog.enabled.is_(True)).order_by(Catalog.id)
    ).all()
    if catalog_id is None:
        return [int(item.id) for item in enabled] or [None]

    selected = db.get(Catalog, int(catalog_id))
    if selected is None:
        return [int(catalog_id)]
    selected_root = os.path.normcase(os.path.abspath(str(selected.path or "")))
    scopes: list[int] = []
    for item in enabled:
        candidate_root = os.path.normcase(os.path.abspath(str(item.path or "")))
        if not candidate_root:
            continue
        try:
            if os.path.commonpath((candidate_root, selected_root)) == selected_root:
                scopes.append(int(item.id))
        except (OSError, ValueError):
            continue
    if int(catalog_id) not in scopes:
        scopes.insert(0, int(catalog_id))
    return scopes


def archive_grouping_growth_threshold(previous_count: int) -> int:
    """Regenerate when either the absolute or relative archive-growth threshold is reached."""
    previous = max(0, int(previous_count or 0))
    return max(1, min(10, math.ceil(previous * 0.15)))


def should_regenerate_archive_groups(
    current_signature: str,
    current_count: int,
    last_signature: str,
    last_count: int,
    *,
    force: bool = False,
    minimum_files: int = 8,
) -> tuple[bool, str]:
    """Decide whether one catalog revision is allowed to spend an Ollama call."""
    current_count = max(0, int(current_count or 0))
    last_count = max(0, int(last_count or 0))
    minimum_files = max(1, int(minimum_files or 8))

    if force:
        return True, "forced"
    if current_count < minimum_files:
        return False, "insufficient"
    if not str(last_signature or "").strip():
        return True, "first_revision"
    if str(current_signature or "") == str(last_signature or ""):
        return False, "signature_unchanged"
    if last_count < minimum_files:
        return True, "minimum_reached"
    growth = current_count - last_count
    required = archive_grouping_growth_threshold(last_count)
    if growth >= required:
        return True, "archive_growth"
    return False, "growth_below_threshold"


def compact_grouping_excerpt(value: object, limit: int = 200) -> str:
    """Collapse arbitrary OCR/transcript text and retain a bounded meaningful prefix."""
    try:
        text = " ".join(str(value or "").split())
    except Exception:
        text = ""
    return text[:max(0, int(limit or 0))]


def normalize_group_text(value: object) -> str:
    """Normalize punctuation and whitespace while preserving Cyrillic and years."""
    try:
        text = str(value or "").casefold()
    except Exception:
        text = ""
    text = re.sub(r"[^\w]+", " ", text, flags=re.UNICODE)
    return " ".join(text.split())


def extract_grouping_terms(*values: object) -> list[str]:
    """Extract useful Unicode tokens from notes, OCR and transcripts."""
    result: list[str] = []
    for value in values:
        normalized = normalize_group_text(value)
        for token in normalized.split():
            if len(token) < 3 or token in _STOPWORDS:
                continue
            if token not in result:
                result.append(token)
    return result


def grouping_term_counts(values: Iterable[object]) -> Counter:
    counts: Counter = Counter()
    for value in values:
        for token in extract_grouping_terms(value):
            counts[token] += 1
    return counts


def contains_grouping_phrase(normalized_text: str, phrase: str) -> bool:
    """Match a whole normalized phrase; 'поезд' must not match 'поездка'."""
    needle = normalize_group_text(phrase)
    if not needle:
        return False
    haystack = f" {normalize_group_text(normalized_text)} "
    return f" {needle} " in haystack


def score_group_evidence(
    relevant_keywords: list[str],
    searchable_text: str,
    semantic_note: str,
    tags_text: str,
) -> tuple[float, bool, int]:
    """Score only archive-supported keywords plus independent note/tag evidence."""
    terms = list(dict.fromkeys(
        normalize_group_text(item)
        for item in relevant_keywords
        if normalize_group_text(item)
    ))
    if not terms:
        return 0.0, False, 0

    hits = sum(1 for term in terms if contains_grouping_phrase(searchable_text, term))
    note_support = any(contains_grouping_phrase(semantic_note, term) for term in terms)
    tag_support = any(contains_grouping_phrase(tags_text, term) for term in terms)
    supported = hits >= 2 or (hits == 1 and note_support and tag_support)
    score = (hits + 0.75 * int(note_support) + 0.75 * int(tag_support)) / len(terms)
    return min(1.0, score), supported, hits


def macro_cluster_vectors(
    vectors,
    *,
    max_clusters: int = 45,
    tail_similarity: float = 0.72,
    seed: int = 42,
):
    """Build large cosine macro-clusters with O(N*K), not an N-by-N distance matrix.

    Input vectors are L2-normalized and clustered with spherical k-means. Buckets
    below the archive-relative minimum are treated as noise; their members are
    attached to the nearest surviving centroid only when cosine similarity is
    strong enough. Returned indices refer to rows in the input matrix.
    """
    import numpy as np

    matrix = np.asarray(vectors, dtype=np.float32)
    if matrix.ndim != 2 or matrix.shape[0] == 0:
        return {"clusters": [], "centroids": [], "noise": np.empty(0, dtype=np.int64),
                "min_cluster_size": 15, "algorithm": "spherical-kmeans"}

    norms = np.linalg.norm(matrix, axis=1)
    valid = np.isfinite(norms) & (norms > 1e-12)
    valid_indices = np.flatnonzero(valid)
    if not np.all(valid):
        matrix = matrix[valid]
    if matrix.shape[0] == 0:
        return {
            "clusters": [],
            "centroids": [],
            "noise": np.arange(len(valid), dtype=np.int64),
            "min_cluster_size": 15,
            "algorithm": "spherical-kmeans",
        }
    if not matrix.flags.writeable:
        matrix = matrix.copy()
    # Normalize in place; the stage-9 Qdrant loader already supplies float32
    # normalized vectors, so this avoids a second full N×D allocation at 100k files.
    row_norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    np.divide(matrix, np.maximum(row_norms, 1e-12), out=matrix)
    total = int(matrix.shape[0])
    minimum = max(15, int(total * 0.005))
    cluster_count = max(1, min(int(max_clusters), total // minimum))
    rng = np.random.default_rng(seed)
    centers = matrix[rng.choice(total, size=cluster_count, replace=False)].copy()
    labels = np.zeros(total, dtype=np.int32)

    # Work in bounded matrix blocks. At 100k x 45 this is only O(4.5M)
    # similarities per pass; no pairwise file-to-file matrix is ever created.
    for _ in range(5):
        for start in range(0, total, 2048):
            end = min(total, start + 2048)
            labels[start:end] = np.argmax(matrix[start:end] @ centers.T, axis=1)
        sums = np.zeros_like(centers)
        counts = np.bincount(labels, minlength=cluster_count).astype(np.float32)
        np.add.at(sums, labels, matrix)
        nonempty = counts > 0
        centers[nonempty] = sums[nonempty] / counts[nonempty, None]
        center_norms = np.linalg.norm(centers, axis=1)
        usable = center_norms > 1e-12
        centers[usable] /= center_norms[usable, None]
        if not np.all(usable):
            centers[~usable] = matrix[rng.choice(total, size=int((~usable).sum()), replace=False)]

    buckets = [np.flatnonzero(labels == index) for index in range(cluster_count)]
    core_buckets = [bucket for bucket in buckets if len(bucket) >= minimum]
    tail_indices = np.concatenate([bucket for bucket in buckets if len(bucket) < minimum]) if any(
        len(bucket) < minimum for bucket in buckets
    ) else np.empty(0, dtype=np.int64)

    if not core_buckets:
        return {
            "clusters": [],
            "centroids": [],
            "noise": valid_indices,
            "min_cluster_size": minimum,
            "algorithm": "spherical-kmeans",
        }

    core_centroids = []
    usable_core_buckets = []
    for bucket in core_buckets:
        center = matrix[bucket].mean(axis=0)
        norm = float(np.linalg.norm(center))
        if norm <= 1e-12:
            continue
        usable_core_buckets.append(bucket)
        core_centroids.append(center / norm)
    if not usable_core_buckets:
        return {
            "clusters": [],
            "centroids": [],
            "noise": valid_indices,
            "min_cluster_size": minimum,
            "algorithm": "spherical-kmeans",
        }
    centroids = np.stack(core_centroids).astype(np.float32, copy=False)
    members = [bucket.astype(np.int64, copy=False).tolist() for bucket in usable_core_buckets]

    unattached = []
    for start in range(0, len(tail_indices), 2048):
        chunk = tail_indices[start:start + 2048]
        if not len(chunk):
            continue
        scores = matrix[chunk] @ centroids.T
        best_cluster = np.argmax(scores, axis=1)
        best_score = scores[np.arange(len(chunk)), best_cluster]
        for local_index, source_index in enumerate(chunk):
            if float(best_score[local_index]) >= float(tail_similarity):
                members[int(best_cluster[local_index])].append(int(source_index))
            else:
                unattached.append(int(source_index))

    ordered = sorted(
        zip(members, centroids),
        key=lambda item: (-len(item[0]), min(item[0]) if item[0] else total),
    )
    result_clusters = []
    result_centroids = []
    for group_members, _old_center in ordered:
        indices = np.asarray(sorted(group_members), dtype=np.int64)
        center = matrix[indices].mean(axis=0)
        center_norm = float(np.linalg.norm(center))
        if center_norm <= 1e-12:
            continue
        result_clusters.append(valid_indices[indices])
        result_centroids.append((center / center_norm).astype(np.float32, copy=False))

    noise = valid_indices[np.asarray(sorted(unattached), dtype=np.int64)] if unattached else np.empty(0, dtype=np.int64)
    invalid_noise = np.flatnonzero(~valid)
    if len(invalid_noise):
        noise = np.concatenate((noise, invalid_noise.astype(np.int64)))
    return {
        "clusters": result_clusters,
        "centroids": result_centroids,
        "noise": noise,
        "min_cluster_size": minimum,
        "algorithm": "spherical-kmeans",
    }

