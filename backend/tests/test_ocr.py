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
        self.assertEqual(captured["det_limit_side_len"], 4096)
        self.assertGreaterEqual(captured["det_unclip_ratio"], 1.8)

    def test_ocr_quality_penalizes_mixed_latin_cyrillic_garbage(self):
        from app.services.analysis import _ocr_quality

        clean = _ocr_quality("КОНТРОЛЬНЫЙ КУПОН ЭЛЕКТРОННЫЙ", [
            {"text": "КОНТРОЛЬНЫЙ КУПОН ЭЛЕКТРОННЫЙ", "confidence": 0.91}
        ])
        mixed = _ocr_quality("ЭNEKTPOHHEIИ IPEEдHи дUKUNEHT", [
            {"text": "ЭNEKTPOHHEIИ IPEEдHи дUKUNEHT", "confidence": 0.99}
        ])

        self.assertEqual(clean["mixed_script_ratio"], 0.0)
        self.assertGreater(mixed["mixed_script_ratio"], 0.0)
        self.assertGreater(clean["score"], mixed["score"])

        latin_substitution = _ocr_quality(
            "ОТПРАВЛЕНИЕ OTIPABIEHHE ПАСПОРТ",
            [{"text": "ОТПРАВЛЕНИЕ OTIPABIEHHE ПАСПОРТ", "confidence": 0.99}],
        )
        self.assertGreater(latin_substitution["latin_only_ratio"], 0.0)

    def test_split_detector_fragments_are_reread_as_full_words(self):
        import numpy as np
        from app.services.analysis import _rapid_recognize_merged_fragments

        calls = []

        class FakeEngine:
            def __call__(self, crop, *, use_det, use_cls, use_rec):
                calls.append((crop.shape, use_det, use_cls, use_rec))
                return [["КОНТРОЛЬНЫЙ", 0.97]], [0.01]

        pixels = np.full((120, 400, 3), 255, dtype=np.uint8)
        blocks = [
            {"text": "KOHTP", "x": 0.05, "y": 0.20, "width": 0.10, "height": 0.40, "confidence": 0.98},
            {"text": "РОЛЬНЫЙ", "x": 0.155, "y": 0.205, "width": 0.13, "height": 0.39, "confidence": 0.95},
            {"text": "КУПОН", "x": 0.45, "y": 0.20, "width": 0.12, "height": 0.40, "confidence": 0.96},
        ]

        text, merged = _rapid_recognize_merged_fragments(
            FakeEngine(), pixels, blocks, width=400, height=120
        )

        self.assertEqual(text, "КОНТРОЛЬНЫЙ\\nКУПОН")
        self.assertEqual([item["text"] for item in merged], ["КОНТРОЛЬНЫЙ", "КУПОН"])
        self.assertEqual(len(calls), 1)
        self.assertFalse(calls[0][1])
        self.assertFalse(calls[0][2])
        self.assertTrue(calls[0][3])

    def test_dot_matrix_preprocessing_variants_keep_bounded_source_dimensions(self):
        import numpy as np
        from app.services.analysis import _ocr_preprocessing_variants

        pixels = np.full((96, 320, 3), 255, dtype=np.uint8)
        pixels[20:24, 20:24] = 0
        original = pixels.copy()
        variants = _ocr_preprocessing_variants(pixels)

        self.assertEqual([name for name, _ in variants], ["adaptive-clahe", "dot-matrix-close"])
        for _name, variant in variants:
            self.assertEqual(variant.shape, pixels.shape)
            self.assertEqual(variant.dtype, np.uint8)
        self.assertTrue(np.array_equal(pixels, original))

    def test_managed_ocr_pair_uses_ppocrv5_model_and_dictionary(self):
        from app.services.modules import module_registry

        self.assertEqual(
            module_registry.model_path("rapidocr_cyrillic").name,
            "cyrillic_PP-OCRv5_rec_mobile.onnx",
        )
        self.assertEqual(
            module_registry.model_dictionary_path("rapidocr_cyrillic").name,
            "ppocrv5_cyrillic_dict.txt",
        )

    @unittest.skipUnless(os.environ.get("GRAPHSIEVE_OCR_INTEGRATION") == "1", "requires the verified local RapidOCR PP-OCRv5 model pair")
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

    def test_ocr_resolution_preserves_a_1544_by_4277_ticket(self):
        image = Image.new("RGB", (1544, 4277), "white")
        self.assertEqual(_ensure_ocr_resolution(image).size, (1544, 4277))

    def test_ocr_does_not_upscale_small_receipts(self):
        image = Image.new("RGB", (600, 900), "white")
        self.assertEqual(_ensure_ocr_resolution(image).size, (600, 900))

    def test_very_small_scans_are_not_artificially_upscaled(self):
        image = Image.new("RGB", (400, 500), "white")
        self.assertEqual(_ensure_ocr_resolution(image).size, (400, 500))

    def test_jpeg_ticket_is_not_halved_by_decoder_draft_before_ocr_resize(self):
        from app.services.media_preview import open_media_image

        with tempfile.TemporaryDirectory() as directory:
            source_path = Path(directory) / "ticket.jpg"
            source = Image.new("RGB", (1544, 4277), "white")
            source.save(source_path, format="JPEG", quality=96)
            source.close()

            prepared = open_media_image(source_path, "ocr")
            try:
                self.assertEqual(prepared.size, (1544, 4277))
                self.assertLessEqual(prepared.width * prepared.height, 8_000_000)
            finally:
                prepared.close()

    def test_ocr_caps_long_edge_and_total_pixels(self):
        image = Image.new("RGB", (6000, 4000), "white")
        prepared = _ensure_ocr_resolution(image)
        self.assertLessEqual(max(prepared.size), 4608)
        self.assertLessEqual(prepared.width * prepared.height, 8_000_000)

    def test_narrow_ticket_is_not_needlessly_reduced_to_2560px(self):
        image = Image.new("RGB", (900, 2800), "white")
        prepared = _ensure_ocr_resolution(image)
        self.assertEqual(prepared.size, (900, 2800))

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
