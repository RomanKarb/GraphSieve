# SPDX-License-Identifier: GPL-3.0-only
import unittest
from PIL import Image
from app.services.analysis import _ensure_ocr_resolution, normalize_ocr_text
from app.core.config import settings
from app.services.media_preview import limit_image


class OCRTests(unittest.TestCase):
    def test_normalize_escaped_ocr_newlines(self):
        self.assertEqual(normalize_ocr_text(r"ЭЛЕКТРОННЫЙ\nДОКУМЕНТ"), "ЭЛЕКТРОННЫЙ\nДОКУМЕНТ")
        self.assertEqual(normalize_ocr_text(r"ЭЛЕКТРОННЫЙ\\nДОКУМЕНТ"), "ЭЛЕКТРОННЫЙ\nДОКУМЕНТ")
        self.assertEqual(normalize_ocr_text("первая\r\nвторая"), "первая\nвторая")

    def test_ocr_resolution_never_downscales_a_narrow_high_resolution_ticket(self):
        image = Image.new("RGB", (900, 2400), "white")
        self.assertEqual(_ensure_ocr_resolution(image).size, (900, 2400))

    def test_ocr_does_not_upscale_small_receipts(self):
        image = Image.new("RGB", (600, 900), "white")
        self.assertEqual(_ensure_ocr_resolution(image).size, (600, 900))

    def test_very_small_scans_are_not_artificially_upscaled(self):
        image = Image.new("RGB", (400, 500), "white")
        self.assertEqual(_ensure_ocr_resolution(image).size, (400, 500))

    def test_ocr_caps_long_edge_and_total_pixels(self):
        image = Image.new("RGB", (4000, 3000), "white")
        prepared = _ensure_ocr_resolution(image)
        self.assertLessEqual(max(prepared.size), 2048)
        self.assertLessEqual(prepared.width * prepared.height, 4_000_000)

    def test_narrow_ticket_keeps_short_edge_readable_under_2560px_cap(self):
        image = Image.new("RGB", (900, 2800), "white")
        prepared = _ensure_ocr_resolution(image)
        self.assertLessEqual(max(prepared.size), 2560)
        self.assertGreaterEqual(min(prepared.size), 800)

    def test_vision_profile_obeys_selected_6gb_friendly_size(self):
        original = settings.vision_image_size
        try:
            settings.vision_image_size = 1280
            prepared = limit_image(Image.new("RGB", (4000, 3000), "white"), "vision")
            self.assertLessEqual(max(prepared.size), 1280)
            self.assertLessEqual(prepared.width * prepared.height, 1280 * 1280)
        finally:
            settings.vision_image_size = original


if __name__ == "__main__":
    unittest.main()
