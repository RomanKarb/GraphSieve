# SPDX-License-Identifier: GPL-3.0-only
"""Offline tests for RAW/audio extension registration and bounded sample decoding."""
import sys
import types
import unittest
from unittest import mock

from app.services.audio_analysis import AUDIO_EXT, _decode_sample, _vad_detect, whisper_vad_filter_for_path
from app.services.media_preview import RAW_EXT


class MediaProviderExtensionTests(unittest.TestCase):
    def test_raw_extensions_are_registered(self):
        self.assertTrue({
            ".cr2", ".cr3", ".nef", ".arw", ".dng",
            ".orf", ".rw2", ".raf", ".pef", ".srw",
        }.issubset(RAW_EXT))

    def test_music_files_bypass_vad_gate(self):
        for path in ("song.mp3", "song.flac", "voice.wav", "song.m4a"):
            with self.subTest(path=path):
                self.assertFalse(whisper_vad_filter_for_path(path))

    def test_video_files_keep_vad(self):
        self.assertTrue(whisper_vad_filter_for_path("concert.mp4"))

    def test_audio_extensions_are_registered(self):
        self.assertTrue({
            ".mp3", ".wav", ".flac", ".ogg", ".opus",
            ".m4a", ".aac", ".wma", ".aiff",
        }.issubset(AUDIO_EXT))

    def test_ffmpeg_output_is_hard_limited_to_thirty_seconds(self):
        oversized = b"\x00" * 1_000_000
        fake_modules = types.ModuleType("app.services.modules")
        fake_modules.module_registry = types.SimpleNamespace(binary_path=lambda *_: "ffmpeg")
        with mock.patch.dict(sys.modules, {"app.services.modules": fake_modules}), \
             mock.patch("app.services.audio_analysis.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = oversized
            run.return_value.stderr = b""
            result = _decode_sample("fixture.wav", duration=3600)
        self.assertEqual(len(result), 960_000)
        command = run.call_args.args[0]
        self.assertIn("-t", command)
        self.assertEqual(command[command.index("-t") + 1], "30")

    def test_vad_has_safe_optional_dependency_fallback(self):
        with mock.patch.dict(sys.modules, {"webrtcvad": None}):
            detected, ratio = _vad_detect(b"\x00" * 32000)
        self.assertFalse(detected)
        self.assertEqual(ratio, 0.0)


if __name__ == "__main__":
    unittest.main()
