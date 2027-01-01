# SPDX-License-Identifier: GPL-3.0-only
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.services.metadata import extract_video_metadata
from app.services.advanced_media import scene_frames
from app.services.media_preview import create_video_thumbnail


class RotatedVideoMetadataTests(unittest.TestCase):
    def _probe(self, stream):
        return self._probe_streams([stream])

    def _probe_streams(self, streams):
        payload = {
            "format": {"duration": "12.5", "tags": {"creation_time": "2024-01-02T03:04:05Z"}},
            "streams": streams,
        }
        with patch("app.services.modules.module_registry.binary_path", return_value="ffprobe"), patch(
            "app.services.metadata.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=json.dumps(payload)),
        ) as run:
            result = extract_video_metadata("portrait.mp4")
        command = run.call_args.args[0]
        self.assertTrue(any("stream_side_data=side_data_type,rotation" in str(arg) for arg in command))
        return result

    def test_display_matrix_negative_90_swaps_coded_dimensions(self):
        result = self._probe({
            "codec_type": "video",
            "codec_name": "h264",
            "width": 1920,
            "height": 1080,
            "side_data_list": [{"side_data_type": "Display Matrix", "rotation": -90}],
        })
        self.assertEqual((result["coded_width"], result["coded_height"]), (1920, 1080))
        self.assertEqual((result["display_width"], result["display_height"]), (1080, 1920))
        self.assertEqual((result["width"], result["height"]), (1080, 1920))
        self.assertEqual(result["rotation"], 270)
        self.assertEqual(result["rotation_degrees"], -90)
        self.assertEqual(result["rotation_source"], "Display Matrix")

    def test_legacy_rotate_tag_positive_90_swaps_dimensions(self):
        result = self._probe({
            "codec_type": "video",
            "codec_name": "h264",
            "width": 1920,
            "height": 1080,
            "tags": {"rotate": "90"},
        })
        self.assertEqual((result["width"], result["height"]), (1080, 1920))
        self.assertEqual(result["rotation"], 90)
        self.assertEqual(result["rotation_source"], "stream_tag")

    def test_attached_cover_art_is_not_mistaken_for_the_video_stream(self):
        result = self._probe_streams([
            {
                "codec_type": "video",
                "codec_name": "mjpeg",
                "width": 1920,
                "height": 1080,
                "disposition": {"attached_pic": 1},
            },
            {
                "codec_type": "video",
                "codec_name": "h264",
                "width": 1920,
                "height": 1080,
                "side_data_list": [{"side_data_type": "Display Matrix", "rotation": -90}],
            },
        ])
        self.assertEqual((result["width"], result["height"]), (1080, 1920))
        self.assertEqual(result["rotation_degrees"], -90)

    def test_no_rotation_preserves_coded_dimensions(self):
        result = self._probe({
            "codec_type": "video",
            "codec_name": "h264",
            "width": 1920,
            "height": 1080,
        })
        self.assertEqual((result["width"], result["height"]), (1920, 1080))
        self.assertEqual(result["rotation"], 0)

    def test_video_thumbnail_explicitly_enables_ffmpeg_autorotate(self):
        jpeg = b"fake-jpeg"
        with patch("app.services.modules.module_registry.binary_path", return_value="ffmpeg"), patch(
            "subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=jpeg, stderr=b""),
        ) as run, patch("app.services.media_preview.create_media_thumbnail_from_bytes", return_value="1.webp"):
            self.assertEqual(create_video_thumbnail("portrait.mp4", 1), "1.webp")
        command = run.call_args.args[0]
        self.assertIn("-autorotate", command)
        self.assertLess(command.index("-autorotate"), command.index("-i"))

    def test_fallback_scene_frames_explicitly_enable_ffmpeg_autorotate(self):
        with tempfile.TemporaryDirectory() as tmp:
            commands = []

            def fake_run(command, **kwargs):
                commands.append(command)
                Path(command[-1]).write_bytes(b"frame")
                return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

            with patch("app.services.modules.module_registry.binary_path", return_value="ffmpeg"), patch(
                "subprocess.run", side_effect=fake_run
            ):
                frames = scene_frames("portrait.mp4", tmp, interval_seconds=3, max_frames=2, use_scenes=False)

            self.assertEqual(len(frames), 2)
            self.assertTrue(all("-autorotate" in command for command in commands))
            self.assertTrue(all(command.index("-autorotate") < command.index("-i") for command in commands))


if __name__ == "__main__":
    unittest.main()
