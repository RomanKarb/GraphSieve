# SPDX-License-Identifier: GPL-3.0-only
from app.services.analytics import file_size_bucket, media_duration_bucket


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
