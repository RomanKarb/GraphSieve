from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock
import sys

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

def _db_without_groups():
    db = MagicMock()
    db.scalars.return_value.all.return_value = []
    db.scalar.return_value = None
    return db


def _media(**overrides):
    values = {
        "id": 7, "name": "private-name.jpg", "is_adult": True,
        "adult_classification": "confirmed", "adult_source": "ai",
        "path": "C:/library/private-name.jpg", "is_hidden": False,
        "extension": ".jpg", "media_type": "image", "size": 1024,
        "taken_at": datetime(2024, 5, 6, 12, 30), "date_source": "exif",
        "mtime": 0, "created_at": datetime(2024, 5, 7, 8, 0), "thumbnail": "secret.webp",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class AdultContentAccessTests(TestCase):
    def setUp(self):
        try:
            from app.core.config import settings
            from app.services.content_access import media_adult_state, safe_media_payload
        except ModuleNotFoundError as error:
            self.skipTest(f"backend test dependencies are not installed yet: {error}")
        self.settings = settings
        self.media_adult_state = media_adult_state
        self.safe_media_payload = safe_media_payload
        self.original = {
            "adult_visibility_mode": self.settings.adult_visibility_mode,
            "adult_unlock_mode": self.settings.adult_unlock_mode,
            "adult_shield_enabled": self.settings.adult_shield_enabled,
            "adult_password_required": self.settings.adult_password_required,
            "adult_classification_threshold": self.settings.adult_classification_threshold,
        }
        self.settings.adult_visibility_mode = "show"
        self.settings.adult_classification_threshold = 0.86
        self.settings.adult_unlock_mode = "session"
        self.settings.adult_shield_enabled = False
        self.settings.adult_password_required = False

    def tearDown(self):
        for key, value in self.original.items():
            setattr(self.settings, key, value)

    def test_hide_everywhere_removes_adult_media_server_side(self):
        self.settings.adult_visibility_mode = "hide_everywhere"
        state = self.media_adult_state(_db_without_groups(), _media(), SimpleNamespace(role="owner"), "session-1")
        self.assertEqual(state, "forbidden")

    def test_hidden_only_exposes_adult_media_only_from_hidden_collection(self):
        self.settings.adult_visibility_mode = "hidden_only"
        owner = SimpleNamespace(role="owner")
        self.assertEqual(self.media_adult_state(_db_without_groups(), _media(is_hidden=False), owner, "session-1"), "forbidden")
        self.assertEqual(self.media_adult_state(_db_without_groups(), _media(is_hidden=True), owner, "session-1", surface="hidden"), "safe")

    def test_hidden_media_is_excluded_from_all_ordinary_surfaces(self):
        owner = SimpleNamespace(role="owner")
        self.assertEqual(self.media_adult_state(_db_without_groups(), _media(is_hidden=True), owner, "session-1"), "forbidden")

    def test_show_mode_keeps_adult_media_visible_when_shield_is_disabled(self):
        state = self.media_adult_state(_db_without_groups(), _media(), SimpleNamespace(role="owner"), "session-1")
        self.assertEqual(state, "safe")

    def test_low_confidence_ai_suspect_does_not_lock_ordinary_media(self):
        self.settings.adult_shield_enabled = True
        media = _media(
            is_adult=True, adult_classification="suspected",
            adult_source="ai_suspected", adult_confidence=0.22,
        )
        state = self.media_adult_state(_db_without_groups(), media, SimpleNamespace(role="owner"), "session-1")
        self.assertEqual(state, "safe")
        self.assertFalse(media._adult_guard)

    def test_high_confidence_ai_suspect_remains_protected(self):
        self.settings.adult_shield_enabled = True
        media = _media(
            is_adult=True, adult_classification="suspected",
            adult_source="ai_suspected", adult_confidence=0.94,
        )
        state = self.media_adult_state(_db_without_groups(), media, SimpleNamespace(role="owner", id=1), "session-1")
        self.assertEqual(state, "locked")

    def test_stale_folder_flag_from_old_substring_match_does_not_lock_media(self):
        self.settings.adult_shield_enabled = True
        media = _media(
            is_adult=True, adult_classification="confirmed",
            adult_source="folder", adult_confidence=1.0,
            path="C:/library/xxxtra-holiday/photo.jpg",
        )
        state = self.media_adult_state(_db_without_groups(), media, SimpleNamespace(role="owner", id=1), "session-1")
        self.assertEqual(state, "safe")
        self.assertFalse(media._adult_guard)

    def test_stale_group_flag_without_a_protected_group_does_not_lock_media(self):
        self.settings.adult_shield_enabled = True
        media = _media(is_adult=True, adult_classification="confirmed", adult_source="group", adult_confidence=1.0)
        state = self.media_adult_state(_db_without_groups(), media, SimpleNamespace(role="owner"), "session-1")
        self.assertEqual(state, "safe")
        self.assertFalse(media._adult_guard)

    def test_xxx_inside_an_unrelated_filename_is_not_an_adult_marker(self):
        media = _media(
            is_adult=False, adult_classification="unknown",
            adult_source="none", adult_confidence=0.0,
            path="C:/library/xxxtra-holiday/photo.jpg",
        )
        state = self.media_adult_state(_db_without_groups(), media, SimpleNamespace(role="owner"), "session-1")
        self.assertEqual(state, "safe")

    def test_locked_placeholder_keeps_chronological_date_without_leaking_identity(self):
        payload = self.safe_media_payload(_media(), "locked")
        self.assertEqual(payload["name"], "Контент 18+")
        self.assertEqual(payload["path"], "")
        self.assertEqual(payload["thumbnail"], "")
        self.assertEqual(payload["taken_at"], "2024-05-06T12:30:00")
        self.assertEqual(payload["timeline_at"], "2024-05-06T12:30:00")
        self.assertEqual(payload["timeline_date_source"], "exif")
