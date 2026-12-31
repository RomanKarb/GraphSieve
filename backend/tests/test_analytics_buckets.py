# SPDX-License-Identifier: GPL-3.0-only
from datetime import datetime, timedelta
from types import SimpleNamespace

from app.services.analytics import (
    _enable_untouched_legacy_default,
    estimate_operation_seconds,
    fallback_operation_seconds,
    file_size_bucket,
    media_duration_bucket,
    merge_estimation_buckets,
)


def test_file_size_buckets_cover_requested_small_jpeg_ranges():
    assert file_size_bucket(5 * 1024) == "0–10 KB"
    assert file_size_bucket(25 * 1024) == "10–50 KB"
    assert file_size_bucket(75 * 1024) == "50–100 KB"
    assert file_size_bucket(150 * 1024) == "100–200 KB"
    assert file_size_bucket(350 * 1024) == "200–500 KB"
    assert file_size_bucket(750 * 1024) == "500 KB–1 MB"
    assert file_size_bucket(3 * 1024**2) == "1–5 MB"
    assert file_size_bucket(10 * 1024**2) == "5–20 MB"
    assert file_size_bucket(50 * 1024**2) == "20–100 MB"
    assert file_size_bucket(150 * 1024**2) == "100 MB+"


def test_audio_video_duration_buckets():
    assert media_duration_bucket(12) == "0–30 с"
    assert media_duration_bucket(90) == "30–120 с"
    assert media_duration_bucket(240) == "2–5 мин"
    assert media_duration_bucket(600) == "5–15 мин"
    assert media_duration_bucket(1800) == "15–60 мин"
    assert media_duration_bucket(7200) == "1 ч+"


def test_bucket_functions_handle_missing_or_negative_metadata():
    assert file_size_bucket(None) == "0–10 KB"
    assert file_size_bucket(-100) == "0–10 KB"
    assert media_duration_bucket(None) == "0–30 с"
    assert media_duration_bucket(-10) == "0–30 с"



def test_eta_prefers_exact_local_media_bucket():
    buckets = [
        {
            "operation": "stage_4",
            "media_type": "image",
            "size_bucket": "1–5 MB",
            "duration_bucket": "not_applicable",
            "sample_count": 4,
            "average_seconds": 12.0,
            "total_seconds": 48.0,
        },
        {
            "operation": "stage_4",
            "media_type": "image",
            "size_bucket": "20–100 MB",
            "duration_bucket": "not_applicable",
            "sample_count": 2,
            "average_seconds": 80.0,
            "total_seconds": 160.0,
        },
    ]
    estimate = estimate_operation_seconds(buckets, "stage_4", "image", 3 * 1024**2)
    assert estimate == {
        "average_seconds": 12.0,
        "sample_count": 4,
        "precision": "exact",
    }


def test_eta_falls_back_to_media_type_then_operation_average():
    buckets = [
        {
            "operation": "stage_3",
            "media_type": "video",
            "size_bucket": "1–5 MB",
            "duration_bucket": "0–30 с",
            "sample_count": 2,
            "average_seconds": 20.0,
            "total_seconds": 40.0,
        },
        {
            "operation": "stage_3",
            "media_type": "video",
            "size_bucket": "20–100 MB",
            "duration_bucket": "5–15 мин",
            "sample_count": 1,
            "average_seconds": 100.0,
            "total_seconds": 100.0,
        },
        {
            "operation": "stage_3",
            "media_type": "image",
            "size_bucket": "1–5 MB",
            "duration_bucket": "not_applicable",
            "sample_count": 1,
            "average_seconds": 10.0,
            "total_seconds": 10.0,
        },
    ]
    media_type_fallback = estimate_operation_seconds(buckets, "stage_3", "video", 9 * 1024**2, 400)
    assert media_type_fallback["precision"] == "media_type"
    assert media_type_fallback["sample_count"] == 3
    assert media_type_fallback["average_seconds"] == 46.667

    # Never borrow a video/image timing sample for an audio file. A missing
    # matching-media sample remains unknown instead of returning a misleading ETA.
    operation_fallback = estimate_operation_seconds(buckets, "stage_3", "audio", 3 * 1024**2, 15)
    assert operation_fallback == {
        "average_seconds": None,
        "sample_count": 0,
        "precision": "none",
    }


def test_eta_without_any_samples_is_unknown_not_zero():
    assert estimate_operation_seconds([], "stage_8", "image", 1024**2) == {
        "average_seconds": None,
        "sample_count": 0,
        "precision": "none",
    }



def test_legacy_auto_created_off_default_is_upgraded_to_enabled():
    created = datetime(2026, 1, 1, 12, 0, 0)
    untouched = SimpleNamespace(
        enabled=False,
        created_at=created,
        updated_at=created + timedelta(milliseconds=10),
    )
    _enable_untouched_legacy_default(untouched)
    assert untouched.enabled is True


def test_explicit_legacy_analytics_opt_out_is_preserved():
    created = datetime(2026, 1, 1, 12, 0, 0)
    opted_out = SimpleNamespace(
        enabled=False,
        created_at=created,
        updated_at=created + timedelta(minutes=3),
    )
    _enable_untouched_legacy_default(opted_out)
    assert opted_out.enabled is False


def test_saved_analytics_and_stage_journal_samples_are_combined_by_weight():
    merged = merge_estimation_buckets(
        [{
            "operation": "stage_4",
            "media_type": "image",
            "size_bucket": "1–5 MB",
            "duration_bucket": "not_applicable",
            "sample_count": 2,
            "average_seconds": 10.0,
            "total_seconds": 20.0,
        }],
        [{
            "operation": "stage_4",
            "media_type": "image",
            "size_bucket": "1–5 MB",
            "duration_bucket": "not_applicable",
            "sample_count": 1,
            "total_seconds": 5.0,
        }],
    )
    estimate = estimate_operation_seconds(merged, "stage_4", "image", 3 * 1024**2)
    assert estimate["sample_count"] == 3
    assert estimate["average_seconds"] == 8.333
    assert estimate["precision"] == "exact"


def test_math_eta_fallback_is_available_without_any_analytics_rows():
    image = fallback_operation_seconds("stage_4", "image", 2 * 1024**2)
    large_image = fallback_operation_seconds("stage_4", "image", 20 * 1024**2)
    video = fallback_operation_seconds("stage_3", "video", 50 * 1024**2, 600)

    assert image["precision"] == "heuristic"
    assert image["sample_count"] == 0
    assert image["average_seconds"] > 0
    assert large_image["average_seconds"] > image["average_seconds"]
    assert video["average_seconds"] > 0


def test_math_eta_fallback_returns_a_safe_value_for_malformed_media_metadata():
    prediction = fallback_operation_seconds("stage_8", "image", "not-a-size", "unknown")
    assert prediction["average_seconds"] > 0
    assert prediction["precision"] == "heuristic"
