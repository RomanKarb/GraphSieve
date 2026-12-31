# SPDX-License-Identifier: GPL-3.0-only
"""Shared, deterministic rules for the separate facial-analysis stage."""

FACE_MEDIA_TYPES = frozenset({"image", "video"})


def is_face_media_type(media_type: object) -> bool:
    """Stage 8 only accepts still images and video; audio never enters its queue."""
    return str(media_type or "").strip().lower() in FACE_MEDIA_TYPES


def resolve_face_stage_status(
    scan_status: object,
    *,
    has_detected_faces: bool = False,
    has_region_error: bool = False,
    active_batch: bool = False,
) -> str:
    """Resolve the user-visible file state, prioritizing errors and the live batch."""
    state = str(scan_status or "").strip().lower()
    if state == "error" or has_region_error:
        return "failed"
    if state == "processing" or active_batch:
        return "processing"
    if has_detected_faces:
        # YuNet finished, but AdaFace has not vectorized this file yet.
        return "pending"
    if state == "completed":
        return "completed"
    return "pending"


def should_requeue_face_scan(scan_status: object, stage_status: object = None) -> bool:
    """Only explicit cancellation is automatically resumable; failed rows stay terminal."""
    scan_state = str(scan_status or "").strip().lower()
    stage_state = str(stage_status or "").strip().lower()
    if scan_state == "error" or stage_state == "failed":
        return False
    return scan_state == "cancelled"


def face_observation_key(file_id: int, frame_time: float | None) -> tuple[int, int | None]:
    """Stable identity for a unique still image or sampled video frame."""
    return (
        int(file_id),
        None if frame_time is None else int(round(float(frame_time) * 1000)),
    )
