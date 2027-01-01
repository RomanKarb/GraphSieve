# SPDX-License-Identifier: GPL-3.0-only
from unittest import TestCase
from unittest.mock import patch

from app.core.config import settings
from app.services import runtime_config_guard as guard


class RuntimeConfigGuardTests(TestCase):
    def setUp(self):
        self.pending_patch = patch.object(guard, "_PENDING", {})
        self.revision_patch = patch.object(guard, "_REVISION", 0)
        self.pending_patch.start()
        self.revision_patch.start()

    def tearDown(self):
        self.pending_patch.stop()
        self.revision_patch.stop()

    def test_analysis_settings_are_staged_until_safe_checkpoint(self):
        with patch.object(settings, "vision_model", "qwen2.5vl:3b"):
            with patch("app.services.policy.save_config"):
                pending = guard.stage_runtime_config_changes(
                    {"vision_model": "qwen2.5vl:7b"},
                    {"vision_model"},
                )

                self.assertEqual(settings.vision_model, "qwen2.5vl:3b")
                self.assertEqual(pending, {"vision_model": "qwen2.5vl:7b"})
                status = guard.runtime_guard_status("visual_analysis")
                self.assertTrue(status["pending"])
                self.assertIn("visual_analysis", status["affected_stages"])

                applied = guard.apply_pending_runtime_config()

                self.assertEqual(applied, {"vision_model": "qwen2.5vl:7b"})
                self.assertEqual(settings.vision_model, "qwen2.5vl:7b")
                self.assertEqual(guard.pending_config_snapshot(), {})

    def test_non_analysis_settings_apply_immediately(self):
        with patch.object(settings, "adult_shield_enabled", True):
            pending = guard.stage_runtime_config_changes(
                {"adult_shield_enabled": False},
                set(),
            )

            self.assertFalse(settings.adult_shield_enabled)
            self.assertEqual(pending, {})

    def test_staged_setting_can_be_reverted_before_publication(self):
        with patch.object(settings, "vision_model", "qwen2.5vl:3b"):
            guard.stage_runtime_config_changes(
                {"vision_model": "qwen2.5vl:7b"},
                {"vision_model"},
            )
            pending = guard.stage_runtime_config_changes(
                {"vision_model": "qwen2.5vl:3b"},
                {"vision_model"},
            )

            self.assertEqual(pending, {})
            self.assertEqual(settings.vision_model, "qwen2.5vl:3b")

    def test_guard_reports_all_affected_pipeline_stages(self):
        status = guard.runtime_guard_status("visual_analysis")
        self.assertEqual(status["apply_policy"], "next_safe_checkpoint")
        self.assertEqual(status["current_stage"], "visual_analysis")
