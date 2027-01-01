from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.core.config import settings
from app.services.content_access import media_adult_state, safe_media_payload


def _db_without_groups():
    db = MagicMock()
    db.scalars.return_value.all.return_value = []
    return db


def _media(**overrides):
    values = {
        "id": 7,
        "is_adult": True,
        "adult_classification": "confirmed",
        "adult_source": "ai",
        "path": "C:/library/photo.jpg",
        "is_hidden": False,
        "extension": ".jpg",
        "media_type": "image",
        "taken_at": datetime(2024, 5, 6, 12, 30),
        "date_source": "exif",
        "mtime": 0,
        "created_at": datetime(2024, 5, 7, 8, 0),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def adult_settings(monkeypatch):
    original = {
        "adult_visibility_mode": settings.adult_visibility_mode,
        "adult_unlock_mode": settings.adult_unlock_mode,
        "adult_shield_enabled": settings.adult_shield_enabled,
        "adult_password_required": settings.adult_password_required,
    }
    settings.adult_visibility_mode = "show"
    settings.adult_unlock_mode = "session"
    settings.adult_shield_enabled = False
    settings.adult_password_required = False
    yield
    for key, value in original.items():
        setattr(settings, key, value)


def test_hide_everywhere_removes_adult_media_server_side(adult_settings):
    settings.adult_visibility_mode = "hide_everywhere"
    state = media_adult_state(_db_without_groups(), _media(), SimpleNamespace(role="owner"), "session-1")
    assert state == "forbidden"


def test_hidden_only_exposes_adult_media_only_from_hidden_collection(adult_settings):
    settings.adult_visibility_mode = "hidden_only"
    owner = SimpleNamespace(role="owner")
    assert media_adult_state(_db_without_groups(), _media(is_hidden=False), owner, "session-1") == "forbidden"
    assert media_adult_state(_db_without_groups(), _media(is_hidden=True), owner, "session-1") == "safe"


def test_show_mode_keeps_adult_media_visible_when_shield_is_disabled(adult_settings):
    state = media_adult_state(_db_without_groups(), _media(), SimpleNamespace(role="owner"), "session-1")
    assert state == "safe"


def test_locked_placeholder_keeps_chronological_date_without_leaking_identity():
    media = _media(name="private-name.jpg", path="C:/secret/private-name.jpg", thumbnail="secret.webp")
    payload = safe_media_payload(media, "locked")
    assert payload["name"] == "Контент 18+"
    assert payload["path"] == ""
    assert payload["thumbnail"] == ""
    assert payload["taken_at"] == "2024-05-06T12:30:00"
    assert payload["timeline_at"] == "2024-05-06T12:30:00"
    assert payload["timeline_date_source"] == "exif"
