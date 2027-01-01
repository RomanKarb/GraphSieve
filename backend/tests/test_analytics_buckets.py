# SPDX-License-Identifier: GPL-3.0-only
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.database import Base
from app.db.models import AnalyticsSettings, ProcessingAnalyticsBucket, SystemUpdateAnalytics
from app.services import analytics as analytics_service

from app.services.analytics import (
    _enable_untouched_legacy_default,
    estimate_operation_seconds,
    estimate_image_ocr_stage_seconds,
    fallback_operation_seconds,
    file_size_bucket,
    media_duration_bucket,
    merge_estimation_buckets,
    reset_analytics_data,
    stage_sample_is_after_reset,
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


def test_face_stage_uses_independent_yunet_and_adatface_measurements():
    buckets = [
        {
            "operation": "face_detection",
            "media_type": "image",
            "size_bucket": "1–5 MB",
            "duration_bucket": "not_applicable",
            "sample_count": 4,
            "average_seconds": 2.5,
            "total_seconds": 10.0,
        },
        {
            "operation": "face_vectorization",
            "media_type": "image",
            "size_bucket": "1–5 MB",
            "duration_bucket": "not_applicable",
            "sample_count": 3,
            "average_seconds": 1.25,
            "total_seconds": 3.75,
        },
    ]
    detection = estimate_operation_seconds(buckets, "face_detection", "image", 3 * 1024**2)
    vectorization = estimate_operation_seconds(buckets, "face_vectorization", "image", 3 * 1024**2)
    assert detection["average_seconds"] == 2.5
    assert detection["sample_count"] == 4
    assert vectorization["average_seconds"] == 1.25
    assert vectorization["sample_count"] == 3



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


def _isolated_analytics_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, expire_on_commit=False)


def test_successful_update_analytics_is_versioned_and_idempotent():
    engine, session_factory = _isolated_analytics_session()
    try:
        with session_factory() as db:
            db.add(AnalyticsSettings(
                id=1, enabled=True, collect_performance=True, collect_hardware=False,
                hardware_profile="{}", hardware_key="local",
            ))
            db.commit()

        with patch.object(analytics_service, "SessionLocal", session_factory):
            assert analytics_service.record_update_installation("0.14.26", "attempt-1", 42.375)
            assert analytics_service.record_update_installation("0.14.26", "attempt-1", 42.375)

        with session_factory() as db:
            rows = db.scalars(select(SystemUpdateAnalytics)).all()
            assert len(rows) == 1
            assert rows[0].version == "0.14.26"
            assert rows[0].attempt_id == "attempt-1"
            assert rows[0].duration_seconds == 42.375
    finally:
        engine.dispose()


def test_successful_update_analytics_respects_performance_opt_out():
    engine, session_factory = _isolated_analytics_session()
    try:
        with session_factory() as db:
            db.add(AnalyticsSettings(
                id=1, enabled=True, collect_performance=False, collect_hardware=False,
                hardware_profile="{}", hardware_key="local",
            ))
            db.commit()

        with patch.object(analytics_service, "SessionLocal", session_factory):
            assert not analytics_service.record_update_installation("0.14.26", "attempt-disabled", 8.0)

        with session_factory() as db:
            assert db.scalars(select(SystemUpdateAnalytics)).all() == []
    finally:
        engine.dispose()

def test_analytics_reset_clears_timing_rows_but_preserves_preferences_and_hardware():
    engine, session_factory = _isolated_analytics_session()
    try:
        hardware = '{"cpu":"Test CPU","ram_gb":32}'
        with session_factory() as db:
            db.add(AnalyticsSettings(
                id=1,
                enabled=True,
                collect_performance=True,
                collect_hardware=True,
                upload_enabled=False,
                hardware_profile=hardware,
                hardware_key="test-hardware",
            ))
            db.add(ProcessingAnalyticsBucket(
                operation="stage_4",
                media_type="image",
                size_bucket="1–5 MB",
                duration_bucket="not_applicable",
                hardware_key="test-hardware",
                sample_count=4,
                total_seconds=40.0,
                min_seconds=5.0,
                max_seconds=15.0,
            ))
            db.add(SystemUpdateAnalytics(
                attempt_id="successful-update-1",
                version="0.14.31",
                duration_seconds=30.0,
            ))
            db.commit()

        with patch.object(analytics_service, "SessionLocal", session_factory):
            result = reset_analytics_data()

        assert result["reset"] is True
        assert result["processing_samples_cleared"] == 1
        assert result["update_records_cleared"] == 1
        assert result["performance_reset_at"]
        with session_factory() as db:
            settings_row = db.get(AnalyticsSettings, 1)
            assert settings_row.enabled is True
            assert settings_row.collect_performance is True
            assert settings_row.collect_hardware is True
            assert settings_row.upload_enabled is False
            assert settings_row.hardware_profile == hardware
            assert settings_row.hardware_key == "test-hardware"
            assert settings_row.performance_reset_at is not None
            assert db.scalars(select(ProcessingAnalyticsBucket)).all() == []
            assert db.scalars(select(SystemUpdateAnalytics)).all() == []
    finally:
        engine.dispose()


def test_stage_journal_eta_samples_must_start_and_finish_after_reset():
    reset_at = datetime(2026, 12, 31, 12, 0, 0)
    before_reset = reset_at - timedelta(seconds=10)
    after_reset = reset_at + timedelta(seconds=10)

    assert not stage_sample_is_after_reset(before_reset, after_reset, reset_at)
    assert not stage_sample_is_after_reset(after_reset, before_reset, reset_at)
    assert stage_sample_is_after_reset(after_reset, after_reset + timedelta(seconds=5), reset_at)
    assert stage_sample_is_after_reset(before_reset, after_reset, None)
    assert not stage_sample_is_after_reset(None, after_reset, reset_at)




def test_image_ocr_eta_uses_operation_timings_not_legacy_stage_wall_clock():
    buckets = [
        {
            "operation": "ocr", "media_type": "image",
            "size_bucket": "1–5 MB", "duration_bucket": "not_applicable",
            "sample_count": 3, "average_seconds": 0.8, "total_seconds": 2.4,
        },
        {
            "operation": "inline_face_detection", "media_type": "image",
            "size_bucket": "1–5 MB", "duration_bucket": "not_applicable",
            "sample_count": 2, "average_seconds": 0.4, "total_seconds": 0.8,
        },
        {
            # Old combined samples may include unrelated work and must not
            # inflate the still-image OCR estimate.
            "operation": "stage_3", "media_type": "image",
            "size_bucket": "1–5 MB", "duration_bucket": "not_applicable",
            "sample_count": 1, "average_seconds": 900.0, "total_seconds": 900.0,
        },
    ]
    estimate = estimate_image_ocr_stage_seconds(
        buckets, "image", 3 * 1024**2, face_detection_enabled=True
    )
    assert estimate["average_seconds"] == 1.2
    assert estimate["sample_count"] == 2
    assert estimate["precision"] == "measured_components"


def test_image_ocr_eta_excludes_face_detection_when_disabled():
    buckets = [{
        "operation": "ocr", "media_type": "image",
        "size_bucket": "1–5 MB", "duration_bucket": "not_applicable",
        "sample_count": 4, "average_seconds": 0.6, "total_seconds": 2.4,
    }]
    estimate = estimate_image_ocr_stage_seconds(
        buckets, "image", 3 * 1024**2, face_detection_enabled=False
    )
    assert estimate["average_seconds"] == 0.6
    assert estimate["sample_count"] == 4
