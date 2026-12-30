# SPDX-License-Identifier: GPL-3.0-only
import unittest
from PIL import Image
from app.services.analysis import _ensure_ocr_resolution, normalize_ocr_text


class OCRTests(unittest.TestCase):
    def test_normalize_escaped_ocr_newlines(self):
        self.assertEqual(normalize_ocr_text(r"ЭЛЕКТРОННЫЙ\nДОКУМЕНТ"), "ЭЛЕКТРОННЫЙ\nДОКУМЕНТ")
        self.assertEqual(normalize_ocr_text(r"ЭЛЕКТРОННЫЙ\\nДОКУМЕНТ"), "ЭЛЕКТРОННЫЙ\nДОКУМЕНТ")
        self.assertEqual(normalize_ocr_text("первая\r\nвторая"), "первая\nвторая")

    def test_ocr_resolution_never_downscales_a_narrow_high_resolution_ticket(self):
        image = Image.new("RGB", (900, 2400), "white")
        self.assertEqual(_ensure_ocr_resolution(image).size, (900, 2400))

    def test_ocr_resolution_upscales_small_receipts_to_readable_input(self):
        image = Image.new("RGB", (600, 900), "white")
        prepared = _ensure_ocr_resolution(image)
        self.assertGreaterEqual(max(prepared.size), 1280)
        self.assertGreaterEqual(prepared.size[0], image.size[0])
        self.assertGreaterEqual(prepared.size[1], image.size[1])


if __name__ == "__main__":
    unittest.main()
