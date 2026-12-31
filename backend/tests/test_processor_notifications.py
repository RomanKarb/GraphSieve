# SPDX-License-Identifier: GPL-3.0-only
"""Completion toast must describe the full nine-stage catalog pipeline."""
import asyncio
from unittest import TestCase
from unittest.mock import patch

from app.workers.processor import processor


class ProcessorCompletionNotificationTests(TestCase):
    def test_analysis_completion_toast_reports_nine_of_nine_stages(self):
        snapshot = {
            "signature": "stable-signature",
            "scope_key": "catalog:7",
            "catalog_name": "Медиатека",
            "total_jobs": 46,
            "errors": 0,
        }
        with (
            patch.object(processor, "_analysis_completion_snapshot", return_value=snapshot),
            patch(
                "app.services.system_notifications.notify_analysis_completed",
                return_value=True,
            ) as notify,
        ):
            asyncio.run(processor._notify_analysis_completion(7))

        notify.assert_called_once()
        args, kwargs = notify.call_args
        self.assertEqual(args[:2], ("catalog:7", "stable-signature"))
        self.assertEqual(kwargs["title"], "Анализ завершён")
        self.assertIn("9/9 этапов", kwargs["message"])
        self.assertIn("задач: 46", kwargs["message"])
