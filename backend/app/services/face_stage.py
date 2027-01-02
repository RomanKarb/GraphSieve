# SPDX-License-Identifier: GPL-3.0-only
"""Shared, deterministic rules for the separate facial-analysis stage."""

FACE_MEDIA_TYPES = frozenset({"image", "video"})


def face_stage_media_types(video_enabled: bool) -> tuple[str, ...]:
    """Return media types that may enter the YuNet/AdaFace queue for current settings."""
    return ("image", "video") if bool(video_enabled) else ("image",)


def face_stage_executor_required(progress: object) -> bool:
    """Run the Face Worker only while YuNet/AdaFace has real outstanding work."""
    if not isinstance(progress, dict):
        return False
    for key in ("pending", "processing"):
        try:
            if max(0, int(progress.get(key) or 0)) > 0:
                return True
        except (TypeError, ValueError, OverflowError):
            continue
    return False


def face_stage_finalize_ids(completed_file_ids, stage_status_by_file) -> list[int]:
    """Return successful face files whose durable stage-8 row still needs final commit."""
    statuses = stage_status_by_file if isinstance(stage_status_by_file, dict) else {}
    result = {
        int(value) for value in (completed_file_ids or [])
        if str(value).isdigit()
        and str(statuses.get(int(value), "") or "").strip().lower() not in {"completed", "failed"}
    }
    return sorted(result)


def face_stage_executor_required(progress: object) -> bool:
    """Run the Face Worker only while YuNet/AdaFace has real outstanding work."""
    if not isinstance(progress, dict):
        return False
    for key in ("pending", "processing"):
        try:
            if max(0, int(progress.get(key) or 0)) > 0:
                return True
        except (TypeError, ValueError, OverflowError):
            continue
    return False


def face_stage_skip_reason(media_type: object, *, video_enabled: bool = True) -> str:
    """Explain why a media row is intentionally excluded from face recognition."""
    value = str(media_type or "").strip().lower()
    if value not in FACE_MEDIA_TYPES:
        return "Не требуется · распознавание лиц поддерживает только фото и видео."
    if value == "video" and not video_enabled:
        return "Пропущено · поиск лиц в видео выключен в настройках."
    return ""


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
    # A video skipped while video recognition was disabled must become runnable
    # when the user enables it again; its old YuNet result may be absent.
    if stage_state == "skipped":
        return True
    return scan_state == "cancelled"


def face_observation_key(file_id: int, frame_time: float | None) -> tuple[int, int | None]:
    """Stable identity for a unique still image or sampled video frame."""
    return (
        int(file_id),
        None if frame_time is None else int(round(float(frame_time) * 1000)),
    )
