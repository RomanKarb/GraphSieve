# SPDX-License-Identifier: GPL-3.0-only
"""Shared job-state semantics for the catalog pipeline and Face Worker."""

# retry_wait is a legacy/deferred queue state, not a terminal state. It must
# remain inside the stage barrier until its retry_after timestamp is reached.
PROCESSING_ACTIVE_JOB_STATUSES = ("queued", "processing", "retry_wait")
PROCESSING_FAILED_JOB_STATUSES = ("error", "failed")


def normalize_processing_job_status(status: object) -> str:
    """Normalize legacy retry rows without discarding their retry_after delay."""
    value = str(status or "").strip().lower()
    return "queued" if value == "retry_wait" else value
