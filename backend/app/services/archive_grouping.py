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
