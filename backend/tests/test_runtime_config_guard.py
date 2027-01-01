# SPDX-License-Identifier: GPL-3.0-only
from app.core.config import settings
from app.services import runtime_config_guard as guard


def _reset_guard(monkeypatch):
    monkeypatch.setattr(guard, "_PENDING", {})
    monkeypatch.setattr(guard, "_REVISION", 0)


def test_analysis_settings_are_staged_until_safe_checkpoint(monkeypatch):
    _reset_guard(monkeypatch)
    monkeypatch.setattr(settings, "vision_model", "qwen2.5vl:3b")
    monkeypatch.setattr("app.services.policy.save_config", lambda: None)

    pending = guard.stage_runtime_config_changes(
        {"vision_model": "qwen2.5vl:7b"},
        {"vision_model"},
    )

    assert settings.vision_model == "qwen2.5vl:3b"
    assert pending == {"vision_model": "qwen2.5vl:7b"}
    status = guard.runtime_guard_status("visual_analysis")
    assert status["pending"] is True
    assert "visual_analysis" in status["affected_stages"]

    applied = guard.apply_pending_runtime_config()

    assert applied == {"vision_model": "qwen2.5vl:7b"}
    assert settings.vision_model == "qwen2.5vl:7b"
    assert guard.pending_config_snapshot() == {}


def test_non_analysis_settings_apply_immediately(monkeypatch):
    _reset_guard(monkeypatch)
    monkeypatch.setattr(settings, "adult_shield_enabled", True)

    pending = guard.stage_runtime_config_changes(
        {"adult_shield_enabled": False},
        set(),
    )

    assert settings.adult_shield_enabled is False
    assert pending == {}


def test_staged_setting_can_be_reverted_before_publication(monkeypatch):
    _reset_guard(monkeypatch)
    monkeypatch.setattr(settings, "vision_model", "qwen2.5vl:3b")

    guard.stage_runtime_config_changes(
        {"vision_model": "qwen2.5vl:7b"},
        {"vision_model"},
    )
    pending = guard.stage_runtime_config_changes(
        {"vision_model": "qwen2.5vl:3b"},
        {"vision_model"},
    )

    assert pending == {}
    assert settings.vision_model == "qwen2.5vl:3b"


def test_guard_reports_all_affected_pipeline_stages():
    status = guard.runtime_guard_status("visual_analysis")
    assert status["apply_policy"] == "next_safe_checkpoint"
    assert status["current_stage"] == "visual_analysis"
