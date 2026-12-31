# SPDX-License-Identifier: GPL-3.0-only
"""Small, dependency-free helpers shared by lexical and hybrid media search."""

from collections.abc import Mapping, Sequence


def fts_has_results(fts_rows_by_source: Mapping[str, Sequence[object]] | None) -> bool:
    """Return True when at least one source-specific FTS query produced candidates.

    The FTS stage is optional: tokens may be empty, FTS5 may be disabled, or the
    virtual table may be temporarily unavailable. The caller still has a valid
    empty per-source mapping and must not inspect an uninitialised local.
    """
    if not isinstance(fts_rows_by_source, Mapping):
        return False
    return any(bool(rows) for rows in fts_rows_by_source.values())
