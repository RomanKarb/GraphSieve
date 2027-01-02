# SPDX-License-Identifier: GPL-3.0-only
"""Timestamp extraction for mixed GraphSieve, service and worker log formats."""

from __future__ import annotations

import re

_TIMESTAMP_PREFIX = re.compile(
    r"^\s*\[?(?P<timestamp>"
    r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}"
    r"(?:[.,]\d{1,6})?(?:Z|[+-]\d{2}:?\d{2})?"
    r")\]?\s+(?P<message>.*)$"
)


def split_system_log_line(line: object) -> tuple[str | None, str]:
    """Return a leading timestamp separately, preserving unrecognised lines."""
    value = str(line or "").rstrip("\r\n")
    match = _TIMESTAMP_PREFIX.match(value)
    if not match:
        return None, value
    return match.group("timestamp"), match.group("message")
