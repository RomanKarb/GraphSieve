# SPDX-License-Identifier: GPL-3.0-only
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from PIL import Image
from app.services.analysis import _ensure_ocr_resolution, normalize_ocr_text
from app.core.config import settings
from app.services.media_preview import limit_image


class OCRTests(unittest.TestCase):
    def test_rapidocr_uses_the_matching_dictionary_and_expanded_detection_boxes(self):
        from app.services import analysis
        captured = {}

        class FakeRapidOCR:
            def __init__(self, **kwargs):
                captured.update(kwargs)

        with (
            patch.object(analysis, "_RAPID_OCR", None),
            patch.object(analysis.module_registry, "model_path", return_value=Path("model.onnx")),
            patch.object(analysis.module_registry, "model_dictionary_path", return_value=Path("cyrillic_dict.txt")),
            patch.object(analysis.module_registry, "ocr_assets_valid", return_value=True),
            patch.dict(sys.modules, {"rapidocr_onnxruntime": SimpleNamespace(RapidOCR=FakeRapidOCR)}),
        ):
            analysis._rapid_ocr_engine()

        self.assertEqual(captured["rec_model_path"], "model.onnx")
        self.assertEqual(captured["rec_keys_path"], "cyrillic_dict.txt")
        self.assertEqual(captured["det_limit_side_len"], 2560)
        self.assertGreaterEqual(captured["det_unclip_ratio"], 1.8)

    @unittest.skipUnless(os.environ.get("GRAPHSIEVE_OCR_INTEGRATION") == "1", "requires the verified local RapidOCR model pair")
    def test_real_rapidocr_recognizes_generated_cyrillic_ticket_without_latin_or_lost_letters(self):
        from PIL import ImageDraw, ImageFont
        from app.services.analysis import extract_ocr_blocks_detailed
        from app.services.modules import module_registry

        if not module_registry.ocr_assets_valid():
            self.skipTest("verified Cyrillic RapidOCR model/dictionary pair is not installed")
        font_candidates = [
            Path("C:/Windows/Fonts/arialbd.ttf"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
            Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
        ]
        font_path = next((candidate for candidate in font_candidates if candidate.is_file()), None)
        if font_path is None:
            self.skipTest("no Cyrillic-capable test font is installed")

        words = ["КОНТРОЛЬНЫЙ", "КУПОН", "ЭЛЕКТРОННЫЙ", "ПРОЕЗДНОЙ", "ДОКУМЕНТ"]
        font = ImageFont.truetype(str(font_path), 76)
        probe = Image.new("RGB", (8, 8), "white")
        probe_draw = ImageDraw.Draw(probe)
        bounds = [probe_draw.textbbox((0, 0), word, font=font) for word in words]
        line_height = max(box[3] - box[1] for box in bounds) + 42
        image = Image.new("RGB", (max(box[2] - box[0] for box in bounds) + 180, line_height * len(words) + 80), "white")
        draw = ImageDraw.Draw(image)
        for index, (word, box) in enumerate(zip(words, bounds)):
            draw.text((80 - box[0], 24 + index * line_height - box[1]), word, font=font, fill=(12, 12, 12))

        previous_enabled = settings.enable_ocr
        settings.enable_ocr = True
        try:
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as handle:
                image_path = Path(handle.name)
            image.save(image_path, format="PNG")
            try:
                recognized, status, message, _blocks = extract_ocr_blocks_detailed(str(image_path))
            finally:
                image_path.unlink(missing_ok=True)
        finally:
            settings.enable_ocr = previous_enabled
            image.close()
            probe.close()

        self.assertEqual(status, "completed", message)
        self.assertEqual(re.findall(r"[А-ЯЁ]+", recognized.upper()), words, recognized)
        self.assertIsNone(re.search(r"[A-Za-z]", recognized), recognized)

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
