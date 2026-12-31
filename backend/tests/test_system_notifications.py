# SPDX-License-Identifier: GPL-3.0-only
"""Regression tests for the single global Windows-notification preference."""
import json
import sys
import tempfile
import types
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from app.services import system_notifications


class FakeNotification:
    shown = []

    def __init__(self, **kwargs):
        self.payload = kwargs

    def show(self):
        self.shown.append(self.payload)


class SystemNotificationPreferenceTests(TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.preferences = self.root / "system_notifications.json"
        self.analysis_state = self.root / "analysis_notification_state.json"
        self.update_state = self.root / "update_notification_state.json"
        FakeNotification.shown = []

    def tearDown(self):
        self.temp_dir.cleanup()

    def _notification_patches(self):
        return (
            patch.object(system_notifications, "_preferences_path", return_value=self.preferences),
            patch.object(system_notifications, "_state_path", return_value=self.analysis_state),
            patch.object(system_notifications, "_update_state_path", return_value=self.update_state),
            patch.object(system_notifications.os, "name", "nt"),
            patch.dict(sys.modules, {"winotify": types.SimpleNamespace(Notification=FakeNotification)}),
        )

    def test_legacy_analysis_preference_migrates_to_global_switch(self):
        self.preferences.write_text(
            json.dumps({"analysis_complete": True}),
            encoding="utf-8",
        )
        with patch.object(system_notifications, "_preferences_path", return_value=self.preferences):
            self.assertEqual(system_notifications.get_notification_settings(), {"enabled": True})
            self.assertEqual(
                system_notifications.save_notification_settings({"enabled": False}),
                {"enabled": False},
            )

        saved = json.loads(self.preferences.read_text(encoding="utf-8"))
        self.assertEqual(saved, {"enabled": False})
        self.assertNotIn("analysis_complete", saved)

    def test_one_global_switch_disables_both_analysis_and_update_toasts(self):
        self.preferences.write_text(json.dumps({"enabled": False}), encoding="utf-8")
        with self._notification_patches()[0], self._notification_patches()[1], self._notification_patches()[2], self._notification_patches()[3], self._notification_patches()[4]:
            analysis_shown = system_notifications.notify_analysis_completed(
                "catalog:1",
                "signature-1",
                title="Анализ завершён",
                message="9/9 этапов",
            )
            update_status = system_notifications.notify_update_completed("0.14.31", "attempt-1")

        self.assertFalse(analysis_shown)
        self.assertEqual(update_status, "disabled")
        self.assertEqual(FakeNotification.shown, [])

    def test_enabled_switch_sends_update_toast_once_per_attempt(self):
        self.preferences.write_text(json.dumps({"enabled": True}), encoding="utf-8")
        patches = self._notification_patches()
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            first = system_notifications.notify_update_completed("0.14.31", "attempt-1")
            duplicate = system_notifications.notify_update_completed("0.14.31", "attempt-1")

        self.assertEqual(first, "shown")
        self.assertEqual(duplicate, "duplicate")
        self.assertEqual(len(FakeNotification.shown), 1)
        self.assertEqual(FakeNotification.shown[0]["title"], "Обновление успешно установлено")
        self.assertIn("0.14.31", FakeNotification.shown[0]["msg"])

    def test_enabled_switch_also_allows_analysis_completion_toast(self):
        self.preferences.write_text(json.dumps({"enabled": True}), encoding="utf-8")
        patches = self._notification_patches()
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            shown = system_notifications.notify_analysis_completed(
                "catalog:1",
                "signature-1",
                title="Анализ завершён",
                message="9/9 этапов",
            )

        self.assertTrue(shown)
        self.assertEqual(len(FakeNotification.shown), 1)
        self.assertEqual(FakeNotification.shown[0]["msg"], "9/9 этапов")
