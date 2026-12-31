# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

from app.services.metadata import media_type_for_extension


SENDER_PATH = Path(__file__).resolve().parents[2] / "desktop" / "windows" / "send_folder.py"
_spec = importlib.util.spec_from_file_location("graphsieve_explorer_sender", SENDER_PATH)
_sender = importlib.util.module_from_spec(_spec)
assert _spec and _spec.loader
_spec.loader.exec_module(_sender)


def test_media_type_resolver_handles_audio_video_and_raw():
    assert media_type_for_extension(".mp3") == "audio"
    assert media_type_for_extension(".wav") == "audio"
    assert media_type_for_extension(".mp4") == "video"
    assert media_type_for_extension(".m2ts") == "video"
    assert media_type_for_extension(".cr3") == "image"
    assert media_type_for_extension(".nef") == "image"
    assert media_type_for_extension(".jpg") == "image"
    assert media_type_for_extension(".exe") is None


def test_explorer_sender_skips_service_directory_and_preserves_spaces_and_unicode():
    service_dir = r"C:\GraphSieve Data\.runtime\service"
    selected_file = r"E:\!!!DCIM\МЖД 2023\IMG 20230827_192041_1.cr3"
    args = ["--service-dir", service_dir, "--path", selected_file]
    assert _sender.parse_explorer_paths(args) == [selected_file]


def test_empty_directory_background_substitution_does_not_swallow_next_path():
    selected_file = r"E:\Медиатека\Видео 2023\clip 01.mp4"
    args = ["--folder", "", "--path", selected_file]
    assert _sender.parse_explorer_paths(args) == [selected_file]


def test_unexpanded_explorer_placeholders_are_ignored():
    assert _sender.parse_explorer_paths(["--path", "%1"]) == []
    assert _sender.parse_explorer_paths(["--folder", "%V"]) == []


def test_explorer_sender_accepts_json_multi_path_payload():
    values = [
        r"E:\Фото\Первое фото.jpg",
        r"E:\Видео\Клип.mp4",
        r"E:\Музыка\Композиция.mp3",
    ]
    encoded = json.dumps(values, ensure_ascii=False)
    assert _sender.parse_explorer_paths(["--paths-json=" + encoded]) == values


def test_notification_preferences_are_persisted(tmp_path, monkeypatch):
    from app.services import system_notifications as notifications

    monkeypatch.setattr(notifications, "_preferences_path", lambda: tmp_path / "system_notifications.json")
    assert notifications.get_notification_settings() == {"analysis_complete": False}
    assert notifications.save_notification_settings({"analysis_complete": True}) == {"analysis_complete": True}
    assert notifications.get_notification_settings() == {"analysis_complete": True}


def test_completion_notification_is_deduplicated(tmp_path, monkeypatch):
    from app.services import system_notifications as notifications

    shown = []

    class FakeNotification:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def show(self):
            shown.append(self.kwargs)

    monkeypatch.setattr(
        notifications,
        "os",
        SimpleNamespace(name="nt", replace=__import__("os").replace),
    )
    monkeypatch.setattr(notifications, "get_notification_settings", lambda: {"analysis_complete": True})
    monkeypatch.setattr(notifications, "_state_path", lambda: tmp_path / "notification_state.json")
    monkeypatch.setitem(sys.modules, "winotify", SimpleNamespace(Notification=FakeNotification))

    assert notifications.notify_analysis_completed(
        "catalog:1", "run-1", title="Анализ завершён", message="8/8"
    )
    assert not notifications.notify_analysis_completed(
        "catalog:1", "run-1", title="Анализ завершён", message="8/8"
    )
    assert notifications.notify_analysis_completed(
        "catalog:1", "run-2", title="Анализ завершён", message="8/8"
    )
    assert len(shown) == 2
