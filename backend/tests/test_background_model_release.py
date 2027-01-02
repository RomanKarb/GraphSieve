# SPDX-License-Identifier: GPL-3.0-only
import builtins
import sys
import unittest

import app.services.advanced_media as advanced_media
from app.services.siglip import SigLIPEncoder


class BackgroundModelReleaseTests(unittest.TestCase):
    def test_release_nudenet_detector_clears_global_session(self):
        previous = advanced_media._NUDE_DETECTOR
        advanced_media._NUDE_DETECTOR = object()
        try:
            self.assertTrue(advanced_media.release_nudenet_detector())
            self.assertIsNone(advanced_media._NUDE_DETECTOR)
            self.assertFalse(advanced_media.release_nudenet_detector())
        finally:
            advanced_media._NUDE_DETECTOR = previous

    def test_idle_siglip_status_does_not_import_torch(self):
        previous_torch = sys.modules.pop("torch", None)
        original_import = builtins.__import__
        attempted = []

        def guarded_import(name, *args, **kwargs):
            if name == "torch" or name.startswith("torch."):
                attempted.append(name)
                raise AssertionError("Idle status must not import PyTorch.")
            return original_import(name, *args, **kwargs)

        try:
            encoder = SigLIPEncoder()
            import unittest.mock
            with unittest.mock.patch("builtins.__import__", side_effect=guarded_import):
                status = encoder.status()
            self.assertEqual(attempted, [])
            self.assertFalse(status["cuda_runtime_loaded"])
            self.assertIsNone(status["cuda_available"])
        finally:
            if previous_torch is not None:
                sys.modules["torch"] = previous_torch


if __name__ == "__main__":
    unittest.main()

[executed on device: ROSHKAM-PC (8158b889-95d4-46b5-9fb7-d67cca21929b)]