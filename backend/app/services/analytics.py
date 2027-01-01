# SPDX-License-Identifier: GPL-3.0-only
"""Default-on local processing analytics. Stores aggregated timing buckets only."""
from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import shutil
import subprocess
from datetime import datetime
from typing import Any

from sqlalchemy import delete, select, func
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.db.database import SessionLocal
from app.db.models import AnalyticsSettings, ProcessingAnalyticsBucket, SystemUpdateAnalytics


def stage_sample_is_after_reset(
    started_at: datetime | None,
    finished_at: datetime | None,
    reset_at: datetime | None,
) -> bool:
    """Only learn from complete stage runs that began and ended after the last reset."""
    if started_at is None or finished_at is None:
        return False
    if reset_at is None:
        return True
    return started_at >= reset_at and finished_at >= reset_at


def file_size_bucket(size_bytes: int | float | None) -> str:
    """Map malformed SQLite numeric values to a bounded, deterministic bucket."""
    try:
        numeric_size = float(size_bytes or 0)
        if not math.isfinite(numeric_size):
            numeric_size = 0.0
        size = max(0, int(numeric_size))
    except (TypeError, ValueError, OverflowError):
        size = 0
    ranges = [
        (10 * 1024, "0–10 KB"),
        (50 * 1024, "10–50 KB"),
        (100 * 1024, "50–100 KB"),
        (200 * 1024, "100–200 KB"),
        (500 * 1024, "200–500 KB"),
        (1024 * 1024, "500 KB–1 MB"),
        (5 * 1024**2, "1–5 MB"),
        (20 * 1024**2, "5–20 MB"),
        (100 * 1024**2, "20–100 MB"),
    ]
    for upper, label in ranges:
        if size < upper:
            return label
    return "100 MB+"


def media_duration_bucket(duration_seconds: int | float | None) -> str:
    """Bucket duration defensively; SQLite may contain TEXT/NaN in FLOAT columns."""
    try:
        duration = float(duration_seconds or 0)
        if not math.isfinite(duration):
            duration = 0.0
        duration = max(0.0, min(24.0 * 60.0 * 60.0, duration))
    except (TypeError, ValueError, OverflowError):
        duration = 0.0
    if duration <= 30:
        return "0–30 с"
    if duration <= 120:
        return "30–120 с"
    if duration <= 300:
        return "2–5 мин"
    if duration <= 900:
        return "5–15 мин"
    if duration <= 3600:
        return "15–60 мин"
    return "1 ч+"


def _hardware_snapshot() -> dict[str, Any]:
    """Collect coarse local PC facts only; never reads hostname, username or device IDs."""
    cpu_name = (platform.processor() or platform.machine() or "unknown").strip()[:120]
    logical = os.cpu_count() or 0
    physical = None
    ram_gb = None
    try:
        import psutil
        physical = psutil.cpu_count(logical=False)
        ram_gb = round(psutil.virtual_memory().total / (1024**3), 1)
    except Exception:
        pass

    gpu_name = ""
    gpu_vram_mb = 0
    nvidia_smi = shutil.which("nvidia-smi")
    if nvidia_smi:
        try:
            result = subprocess.run(
                [nvidia_smi, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=2, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode == 0 and result.stdout.strip():
                first = result.stdout.splitlines()[0].split(",", 1)
                gpu_name = first[0].strip()[:120]
                if len(first) > 1:
                    gpu_vram_mb = max(0, int(float(first[1].strip())))
        except Exception:
            pass

    return {
        "cpu": cpu_name or "unknown",
        "logical_threads": int(logical),
        "physical_cores": int(physical) if physical else None,
        "ram_gb": ram_gb,
        "gpu": gpu_name or "не обнаружена",
        "gpu_vram_mb": gpu_vram_mb,
        "os_family": platform.system(),
        "os_release": platform.release()[:40],
    }


def _hardware_key(profile: dict[str, Any]) -> str:
    canonical = json.dumps(profile, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


def _move_local_buckets_to_hardware(db, hardware_key: str) -> None:
    """Preserve samples collected before the hardware profile was first captured."""
    target_key = str(hardware_key or "local")
    if target_key == "local":
        return
    local_rows = db.scalars(
        select(ProcessingAnalyticsBucket).where(
            ProcessingAnalyticsBucket.hardware_key == "local"
        )
    ).all()
    for row in local_rows:
        existing = db.scalar(
            select(ProcessingAnalyticsBucket).where(
                ProcessingAnalyticsBucket.operation == row.operation,
                ProcessingAnalyticsBucket.media_type == row.media_type,
                ProcessingAnalyticsBucket.size_bucket == row.size_bucket,
                ProcessingAnalyticsBucket.duration_bucket == row.duration_bucket,
                ProcessingAnalyticsBucket.hardware_key == target_key,
                ProcessingAnalyticsBucket.id != row.id,
            ).limit(1)
        )
        if existing is None:
            row.hardware_key = target_key
            continue
        existing.sample_count = int(existing.sample_count or 0) + int(row.sample_count or 0)
        existing.total_seconds = float(existing.total_seconds or 0) + float(row.total_seconds or 0)
        existing.min_seconds = min(
            value for value in (float(existing.min_seconds or 0), float(row.min_seconds or 0)) if value > 0
        ) if (existing.min_seconds or row.min_seconds) else 0.0
        existing.max_seconds = max(float(existing.max_seconds or 0), float(row.max_seconds or 0))
        existing.updated_at = datetime.utcnow()
        db.delete(row)


def _refresh_hardware_profile(db, row: AnalyticsSettings) -> None:
    profile = _hardware_snapshot()
    hardware_key = _hardware_key(profile)
    if str(row.hardware_key or "local") == "local" and hardware_key != "local":
        _move_local_buckets_to_hardware(db, hardware_key)
    row.hardware_profile = json.dumps(profile, ensure_ascii=False)
    row.hardware_key = hardware_key
    row.hardware_updated_at = datetime.utcnow()


def _get_or_create_settings(db) -> AnalyticsSettings:
    row = db.get(AnalyticsSettings, 1)
    if row is None:
        row = AnalyticsSettings(id=1, enabled=True, collect_performance=True,
                                collect_hardware=True, upload_enabled=False,
                                hardware_profile="{}", hardware_key="local")
        db.add(row)
        db.flush()
    return row


def _enable_untouched_legacy_default(row: AnalyticsSettings) -> None:
    """Upgrade the old auto-created OFF default without overriding a saved opt-out."""
    if bool(row.enabled):
        return
    created = getattr(row, "created_at", None)
    updated = getattr(row, "updated_at", None)
    if created is None or updated is None:
        return
    try:
        # Old releases created a disabled row as soon as the settings page was
        # opened. A user changing the toggle always updates updated_at. Only
        # flip rows whose timestamps still match their original auto-creation.
        age = abs((updated - created).total_seconds())
        if age <= 5.0:
            row.enabled = True
            row.updated_at = datetime.utcnow()
    except Exception:
        return


def estimate_operation_seconds(
    buckets: list[dict[str, Any]],
    operation: str,
    media_type: str,
    size_bytes: int | float | None,
    media_duration_seconds: int | float | None = None,
) -> dict[str, Any]:
    """Estimate one operation from the closest available local hardware/media bucket.

    Matching priority is exact (type + size + duration), type + size, media type,
    then operation-wide. Weighted aggregation uses the sample totals, not an
    unweighted average of bucket averages.
    """
    operation_key = str(operation or "").strip()[:48]
    media_kind = str(media_type or "unknown").lower()[:20]
    size_key = file_size_bucket(size_bytes)
    duration_key = (
        media_duration_bucket(media_duration_seconds)
        if media_kind in {"audio", "video"} else "not_applicable"
    )
    candidates = [
        (
            "exact",
            [
                row for row in (buckets or [])
                if row.get("operation") == operation_key
                and str(row.get("media_type") or "").lower() == media_kind
                and row.get("size_bucket") == size_key
                and row.get("duration_bucket") == duration_key
            ],
        ),
        (
            "type_size",
            [
                row for row in (buckets or [])
                if row.get("operation") == operation_key
                and str(row.get("media_type") or "").lower() == media_kind
                and row.get("size_bucket") == size_key
            ],
        ),
        (
            "media_type",
            [
                row for row in (buckets or [])
                if row.get("operation") == operation_key
                and str(row.get("media_type") or "").lower() == media_kind
            ],
        ),
    ]
    precision = "none"
    selected: list[dict[str, Any]] = []
    fallback_candidate: tuple[str, list[dict[str, Any]]] | None = None
    exact_rows = candidates[0][1]
    exact_samples = sum(max(0, int(row.get("sample_count") or 0)) for row in exact_rows)
    # A single exact-bucket observation is too fragile to override a stable
    # broader history bucket. Prefer specificity only after at least 3 samples.
    for candidate_precision, candidate_rows in candidates:
        if not candidate_rows:
            continue
        if fallback_candidate is None:
            fallback_candidate = (candidate_precision, candidate_rows)
        usable_rows = candidate_rows
        if candidate_precision != "exact" and exact_samples < 3:
            # Do not let a sparse exact-bucket outlier contaminate the broader
            # fallback average that is meant to replace it.
            usable_rows = [
                row for row in candidate_rows
                if not (
                    str(row.get("size_bucket") or "") == size_key
                    and str(row.get("duration_bucket") or "") == duration_key
                )
            ] or candidate_rows
        candidate_samples = sum(
            max(0, int(row.get("sample_count") or 0))
            for row in usable_rows
        )
        if candidate_samples >= 3:
            precision, selected = candidate_precision, usable_rows
            break
    if not selected and fallback_candidate is not None:
        precision, selected = fallback_candidate
    if not selected:
        return {
            "average_seconds": None,
            "sample_count": 0,
            "precision": "none",
        }
    sample_count = 0
    total_seconds = 0.0
    for row in selected:
        try:
            row_count = max(0, int(row.get("sample_count") or 0))
            row_average = max(0.0, float(row.get("average_seconds") or 0.0))
            row_total = max(0.0, float(row.get("total_seconds") or (row_average * row_count)))
        except (TypeError, ValueError, OverflowError):
            continue
        sample_count += row_count
        total_seconds += row_total
    if sample_count <= 0 or total_seconds <= 0:
        return {
            "average_seconds": None,
            "sample_count": 0,
            "precision": "none",
        }
    return {
        "average_seconds": round(total_seconds / sample_count, 3),
        "sample_count": sample_count,
        "precision": precision,
    }


def merge_estimation_buckets(
    saved_buckets: list[dict[str, Any]] | None,
    observed_buckets: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Combine saved aggregate telemetry with durations derived from stage journals."""
    combined: dict[tuple[str, str, str, str], dict[str, Any]] = {}

    def add(row: dict[str, Any]) -> None:
        if not isinstance(row, dict):
            return
        operation = str(row.get("operation") or "").strip()[:48]
        media_type = str(row.get("media_type") or "unknown").lower()[:20]
        size_bucket = str(row.get("size_bucket") or "unknown")[:32]
        duration_bucket = str(row.get("duration_bucket") or "not_applicable")[:32]
        try:
            count = max(0, int(row.get("sample_count") or 0))
            average = max(0.0, float(row.get("average_seconds") or 0.0))
            total = max(0.0, float(row.get("total_seconds") or (average * count)))
        except (TypeError, ValueError, OverflowError):
            return
        if not operation or count <= 0 or total <= 0:
            return
        key = (operation, media_type, size_bucket, duration_bucket)
        item = combined.setdefault(key, {
            "operation": operation,
            "media_type": media_type,
            "size_bucket": size_bucket,
            "duration_bucket": duration_bucket,
            "sample_count": 0,
            "total_seconds": 0.0,
        })
        item["sample_count"] += count
        item["total_seconds"] += total

    for item in saved_buckets or []:
        add(item)
    for item in observed_buckets or []:
        add(item)

    output = []
    for item in combined.values():
        count = int(item["sample_count"])
        total = float(item["total_seconds"])
        item["average_seconds"] = round(total / count, 3)
        item["total_seconds"] = round(total, 3)
        output.append(item)
    return sorted(
        output,
        key=lambda item: (
            item["operation"], item["media_type"],
            item["size_bucket"], item["duration_bucket"],
        ),
    )


def estimate_image_ocr_stage_seconds(
    buckets: list[dict[str, Any]],
    media_type: str,
    size_bytes: int | float | None,
    media_duration_seconds: int | float | None = None,
    *,
    face_detection_enabled: bool = True,
) -> dict[str, Any]:
    """Estimate image stage 3 from its real OCR and inline face-detection operations.

    Historical stage_3 wall-clock samples are intentionally ignored for still images:
    they combine OCR, face detection, persistence and pauses, and older samples can
    dramatically overstate the OCR operation itself.
    """
    ocr = estimate_operation_seconds(
        buckets, "ocr", media_type, size_bytes, media_duration_seconds
    )
    if ocr.get("average_seconds") is None:
        ocr = fallback_operation_seconds(
            "stage_3", media_type, size_bytes, media_duration_seconds
        )

    face = {"average_seconds": 0.0, "sample_count": 0, "precision": "disabled"}
    if face_detection_enabled:
        face = estimate_operation_seconds(
            buckets, "inline_face_detection", media_type, size_bytes, media_duration_seconds
        )
        if face.get("average_seconds") is None:
            face = fallback_operation_seconds(
                "stage_8", media_type, size_bytes, media_duration_seconds
            )

    # Count the estimate as historically measured only if every enabled
    # component has a real sample. A mixed measured/heuristic sum is not 100% data.
    components_measured = int(ocr.get("sample_count") or 0) > 0 and (
        not face_detection_enabled or int(face.get("sample_count") or 0) > 0
    )
    return {
        "average_seconds": round(
            max(0.0, float(ocr.get("average_seconds") or 0.0))
            + max(0.0, float(face.get("average_seconds") or 0.0)),
            3,
        ),
        "sample_count": min(
            int(ocr.get("sample_count") or 0),
            int(face.get("sample_count") or 0),
        ) if face_detection_enabled and components_measured else (
            int(ocr.get("sample_count") or 0) if components_measured else 0
        ),
        "component_sample_count": int(ocr.get("sample_count") or 0) + int(face.get("sample_count") or 0),
        "precision": "measured_components" if components_measured else "mixed_or_heuristic",
    }


def fallback_operation_seconds(
    operation: str,
    media_type: str,
    size_bytes: int | float | None,
    media_duration_seconds: int | float | None = None,
) -> dict[str, Any]:
    """Conservative mathematical ETA when no matching local timing sample exists.

    The estimate scales with file size and, for audio/video, media duration. It is
    explicitly a heuristic; saved telemetry or durable stage-journal samples take
    precedence whenever they exist.
    """
    operation_key = str(operation or "").strip().lower()
    try:
        stage = int(operation_key.removeprefix("stage_"))
    except (TypeError, ValueError):
        stage = 0

    try:
        parsed_size = float(size_bytes or 0)
        size_mb = (
            max(0.0, min(2048.0, parsed_size / (1024.0 ** 2)))
            if math.isfinite(parsed_size) else 0.0
        )
    except (TypeError, ValueError, OverflowError):
        size_mb = 0.0
    try:
        parsed_duration = float(media_duration_seconds or 0.0)
        duration = (
            max(0.0, min(24.0 * 60.0 * 60.0, parsed_duration))
            if math.isfinite(parsed_duration) else 0.0
        )
    except (TypeError, ValueError, OverflowError):
        duration = 0.0

    kind = str(media_type or "unknown").strip().lower()
    if kind not in {"image", "video", "audio"}:
        kind = "unknown"

    # Stage-specific CPU/GPU/I/O work baselines. These are deliberately modest
    # priors, then adjusted by byte size and media duration.
    if stage == 1:  # metadata and dates
        seconds = 0.18 + size_mb * 0.002
    elif stage == 2:  # thumbnails / acoustic preparation
        seconds = (
            0.35 + size_mb * 0.015 if kind == "image" else
            0.9 + duration * 0.025 + size_mb * 0.008 if kind == "video" else
            0.25 + duration * 0.003 + size_mb * 0.004 if kind == "audio" else
            0.5 + size_mb * 0.01
        )
    elif stage == 3:  # Whisper, frame extraction and OCR
        seconds = (
            0.45 + size_mb * 0.012 if kind == "image" else
            1.2 + duration * 0.08 + size_mb * 0.006 if kind == "video" else
            0.7 + duration * 0.12 + size_mb * 0.004 if kind == "audio" else
            0.8 + size_mb * 0.01
        )
    elif stage == 4:  # Ollama Vision and final summary
        seconds = (
            2.8 + size_mb * 0.01 if kind == "image" else
            2.2 + duration * 0.04 + size_mb * 0.008 if kind == "video" else
            0.25 + duration * 0.002 if kind == "audio" else
            1.8 + size_mb * 0.01
        )
    elif stage == 5:  # grouping and events
        seconds = 0.3 + size_mb * 0.001
    elif stage == 6:  # embeddings and vector index
        seconds = (
            0.55 + size_mb * 0.004 if kind == "image" else
            0.8 + duration * 0.005 + size_mb * 0.003 if kind in {"video", "audio"} else
            0.7 + size_mb * 0.004
        )
    elif stage == 7:  # knowledge graph
        seconds = 0.25 + size_mb * 0.001
    elif stage == 8:  # SFace and face clustering
        seconds = (
            1.0 + size_mb * 0.004 if kind == "image" else
            1.5 + duration * 0.02 + size_mb * 0.003 if kind == "video" else
            0.0
        )
    else:
        seconds = 0.5 + size_mb * 0.01 + duration * 0.005

    return {
        "average_seconds": round(max(0.1, min(24.0 * 60.0 * 60.0, seconds)), 3),
        "sample_count": 0,
        "precision": "heuristic",
    }


def get_analytics_settings(refresh_hardware: bool = False) -> dict[str, Any]:
    with SessionLocal() as db:
        row = _get_or_create_settings(db)
        _enable_untouched_legacy_default(row)
        if refresh_hardware and row.enabled and row.collect_hardware:
            _refresh_hardware_profile(db, row)
        # Upload is intentionally not wired to any network endpoint yet.
        row.upload_enabled = False
        db.commit()
        return {
            "enabled": bool(row.enabled),
            "collect_performance": bool(row.collect_performance),
            "collect_hardware": bool(row.collect_hardware),
            "upload_enabled": False,
            "upload_available": False,
            "hardware": (
                json.loads(row.hardware_profile or "{}")
                if row.enabled and row.collect_hardware else {}
            ),
            "hardware_updated_at": row.hardware_updated_at.isoformat() if row.hardware_updated_at and row.enabled and row.collect_hardware else None,
            "performance_reset_at": row.performance_reset_at.isoformat() if row.performance_reset_at else None,
        }


def reset_analytics_data() -> dict[str, Any]:
    """Clear collected timing samples while preserving policies and file-stage history.

    The reset timestamp is also used to ignore older completed stage-journal
    durations when building future ETA predictions.
    """
    reset_at = datetime.utcnow()
    with SessionLocal() as db:
        settings_row = _get_or_create_settings(db)
        bucket_result = db.execute(delete(ProcessingAnalyticsBucket))
        update_result = db.execute(delete(SystemUpdateAnalytics))
        settings_row.performance_reset_at = reset_at
        settings_row.updated_at = reset_at
        db.commit()
        return {
            "reset": True,
            "processing_samples_cleared": max(0, int(bucket_result.rowcount or 0)),
            "update_records_cleared": max(0, int(update_result.rowcount or 0)),
            "performance_reset_at": reset_at.isoformat(),
        }


def save_analytics_settings(payload: dict[str, Any]) -> dict[str, Any]:
    with SessionLocal() as db:
        row = _get_or_create_settings(db)
        row.enabled = bool(payload.get("enabled", row.enabled))
        row.collect_performance = bool(payload.get("collect_performance", row.collect_performance))
        row.collect_hardware = bool(payload.get("collect_hardware", row.collect_hardware))
        # Deliberate stub: never enable a network upload before a reviewed protocol exists.
        row.upload_enabled = False
        if row.enabled and row.collect_hardware:
            _refresh_hardware_profile(db, row)
        elif not row.collect_hardware:
            row.hardware_profile = "{}"
            row.hardware_key = "local"
            row.hardware_updated_at = None
        row.updated_at = datetime.utcnow()
        db.commit()
    return get_analytics_settings()


def record_operation_in_session(
    db,
    operation: str,
    media_type: str,
    size_bytes: int | float,
    duration_seconds: int | float,
    media_duration_seconds: int | float | None = None,
) -> None:
    """Increment one aggregate bucket inside a savepoint; telemetry cannot break processing."""
    elapsed = float(duration_seconds or 0)
    if not operation or elapsed <= 0 or elapsed > 24 * 60 * 60:
        return
    try:
        # A savepoint isolates a failed analytics write from the caller's file/stage
        # transaction. In particular, telemetry errors must never fail an AI worker.
        with db.begin_nested():
            settings_row = db.get(AnalyticsSettings, 1)
            if settings_row is None:
                # The worker may start before any user opens the settings page.
                # Create the default-on local analytics policy inside this savepoint.
                settings_row = _get_or_create_settings(db)
            _enable_untouched_legacy_default(settings_row)
            if not settings_row.enabled or not settings_row.collect_performance:
                return

            media_kind = str(media_type or "unknown").lower()[:20]
            duration_bucket = (
                media_duration_bucket(media_duration_seconds)
                if media_kind in {"audio", "video"} else "not_applicable"
            )
            values = {
                "operation": str(operation)[:48],
                "media_type": media_kind,
                "size_bucket": file_size_bucket(size_bytes),
                "duration_bucket": duration_bucket,
                "hardware_key": (settings_row.hardware_key or "local") if settings_row.collect_hardware else "local",
                "sample_count": 1,
                "total_seconds": elapsed,
                "min_seconds": elapsed,
                "max_seconds": elapsed,
                "updated_at": datetime.utcnow(),
            }
            stmt = sqlite_insert(ProcessingAnalyticsBucket).values(**values)
            stmt = stmt.on_conflict_do_update(
                index_elements=[
                    ProcessingAnalyticsBucket.operation,
                    ProcessingAnalyticsBucket.media_type,
                    ProcessingAnalyticsBucket.size_bucket,
                    ProcessingAnalyticsBucket.duration_bucket,
                    ProcessingAnalyticsBucket.hardware_key,
                ],
                set_={
                    "sample_count": ProcessingAnalyticsBucket.sample_count + 1,
                    "total_seconds": ProcessingAnalyticsBucket.total_seconds + elapsed,
                    "min_seconds": func.min(stmt.excluded.min_seconds, ProcessingAnalyticsBucket.min_seconds),
                    "max_seconds": func.max(stmt.excluded.max_seconds, ProcessingAnalyticsBucket.max_seconds),
                    "updated_at": datetime.utcnow(),
                },
            )
            db.execute(stmt)
    except Exception:
        # A broken optional telemetry write is deliberately isolated from processing.
        return

def record_operation(
    operation: str,
    media_type: str,
    size_bytes: int | float,
    duration_seconds: int | float,
    media_duration_seconds: int | float | None = None,
) -> None:
    """Increment an aggregate bucket; no individual file event is persisted."""
    try:
        with SessionLocal() as db:
            record_operation_in_session(
                db, operation, media_type, size_bytes, duration_seconds, media_duration_seconds
            )
            db.commit()
    except Exception:
        # Analytics must never interrupt the file-processing pipeline.
        return


def record_update_installation(
    version: str,
    attempt_id: str,
    duration_seconds: int | float,
) -> bool:
    """Store one successful update duration only when local performance analytics is enabled."""
    try:
        version_key = str(version or "").strip()[:64]
        attempt_key = str(attempt_id or "").strip()[:128]
        elapsed = float(duration_seconds)
        if (not version_key or not attempt_key or not math.isfinite(elapsed)
                or elapsed <= 0 or elapsed > 7 * 24 * 60 * 60):
            return False

        with SessionLocal() as db:
            settings_row = _get_or_create_settings(db)
            _enable_untouched_legacy_default(settings_row)
            if not settings_row.enabled or not settings_row.collect_performance:
                db.commit()
                return False

            existing = db.scalar(
                select(SystemUpdateAnalytics.id).where(
                    SystemUpdateAnalytics.attempt_id == attempt_key
                )
            )
            if existing is None:
                db.add(SystemUpdateAnalytics(
                    attempt_id=attempt_key,
                    version=version_key,
                    duration_seconds=round(elapsed, 3),
                    completed_at=datetime.utcnow(),
                ))
            db.commit()
        return True
    except Exception:
        # Optional analytics must never turn a healthy update into a failed update.
        return False


def analytics_summary() -> dict[str, Any]:
    with SessionLocal() as db:
        settings_row = _get_or_create_settings(db)
        _enable_untouched_legacy_default(settings_row)
        if settings_row.enabled and settings_row.collect_hardware and not settings_row.hardware_updated_at:
            _refresh_hardware_profile(db, settings_row)
        bucket_query = select(ProcessingAnalyticsBucket)
        if settings_row.collect_hardware:
            bucket_query = bucket_query.where(
                ProcessingAnalyticsBucket.hardware_key == (settings_row.hardware_key or "local")
            )
        rows = db.scalars(bucket_query.order_by(
            ProcessingAnalyticsBucket.operation,
            ProcessingAnalyticsBucket.media_type,
            ProcessingAnalyticsBucket.size_bucket,
            ProcessingAnalyticsBucket.duration_bucket,
        )).all()
        update_installs = []
        update_install_count = 0
        if settings_row.enabled and settings_row.collect_performance:
            update_install_count = int(db.scalar(
                select(func.count(SystemUpdateAnalytics.id))
            ) or 0)
            update_rows = db.scalars(
                select(SystemUpdateAnalytics)
                .order_by(SystemUpdateAnalytics.completed_at.desc())
                .limit(25)
            ).all()
            update_installs = [{
                "version": row.version,
                "duration_seconds": round(float(row.duration_seconds or 0), 3),
                "completed_at": row.completed_at.isoformat() if row.completed_at else None,
            } for row in update_rows]

        buckets = [{
            "operation": row.operation,
            "media_type": row.media_type,
            "size_bucket": row.size_bucket,
            "duration_bucket": row.duration_bucket,
            "sample_count": int(row.sample_count or 0),
            "average_seconds": round(float(row.total_seconds or 0) / max(1, int(row.sample_count or 0)), 3),
            "min_seconds": round(float(row.min_seconds or 0), 3),
            "max_seconds": round(float(row.max_seconds or 0), 3),
            "total_seconds": round(float(row.total_seconds or 0), 3),
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        } for row in rows]
        return {
            "enabled": bool(settings_row.enabled),
            "collect_performance": bool(settings_row.collect_performance),
            "collect_hardware": bool(settings_row.collect_hardware),
            "sample_count": sum(item["sample_count"] for item in buckets),
            "bucket_count": len(buckets),
            "buckets": buckets,
            "update_install_count": update_install_count,
            "update_installs": update_installs,
            "performance_reset_at": settings_row.performance_reset_at.isoformat() if settings_row.performance_reset_at else None,
            "hardware": json.loads(settings_row.hardware_profile or "{}") if settings_row.enabled and settings_row.collect_hardware else {},
        }
