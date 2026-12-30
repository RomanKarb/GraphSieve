# SPDX-License-Identifier: GPL-3.0-only
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from app.core.config import settings
from app.services.media_preview import (
    AI_IMAGE_SIZES,
    image_profile_limits,
    open_media_image,
    prepare_media_image_bytes,
)
from app.services.metadata import extract_image_metadata


class MediaImageProfileTests(unittest.TestCase):
    def test_profile_limits_are_explicit_and_bounded(self):
        self.assertEqual(image_profile_limits("ocr"), (2048, 4_000_000, 92))
        self.assertEqual(image_profile_limits("faces"), (2048, 4_000_000, 92))
        self.assertEqual(image_profile_limits("thumbnail"), (640, 640 * 640, 82))
        self.assertEqual(image_profile_limits("lightbox"), (2048, 4_000_000, 92))
        original = settings.vision_image_size
        try:
            for size in AI_IMAGE_SIZES:
                settings.vision_image_size = size
                self.assertEqual(image_profile_limits("vision"), (size, size * size, 90))
        finally:
            settings.vision_image_size = original

    def test_exif_orientation_is_applied_before_dimensions_are_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "portrait-ticket.jpg"
            exif = Image.Exif()
            exif[274] = 6
            Image.new("RGB", (4277, 1564), "white").save(source, "JPEG", exif=exif)

            metadata = extract_image_metadata(str(source))
            self.assertEqual((metadata["width"], metadata["height"]), (1564, 4277))

            thumbnail = open_media_image(source, "thumbnail")
            self.assertGreater(thumbnail.height, thumbnail.width)
            self.assertLessEqual(max(thumbnail.size), 640)

    def test_prepare_bytes_uses_in_memory_jpeg_without_sidecar_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "photo.jpg"
            Image.new("RGB", (4096, 3072), "white").save(source, "JPEG")
            original = settings.vision_image_size
            settings.vision_image_size = 1024
            try:
                payload = prepare_media_image_bytes(source, "vision")
                self.assertTrue(payload.startswith(bytes((0xFF, 0xD8))))
                self.assertEqual(list(Path(tmp).iterdir()), [source])
            finally:
                settings.vision_image_size = original

    def test_open_media_image_applies_profile_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "photo.jpg"
            Image.new("RGB", (4096, 3072), "white").save(source, "JPEG")
            original = settings.vision_image_size
            settings.vision_image_size = 768
            try:
                image = open_media_image(source, "vision")
                self.assertLessEqual(max(image.size), 768)
                self.assertLessEqual(image.width * image.height, 768 * 768)
            finally:
                settings.vision_image_size = original


if __name__ == "__main__":
    unittest.main()
