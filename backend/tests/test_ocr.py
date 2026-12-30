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
    def test_rapidocr_v3_uses_the_cyrillic_pair_and_bounded_cuda_configuration(self):
        from app.services import analysis
        captured = {}

        class FakeRapidOCR:
            def __init__(self, params=None, **kwargs):
                captured.update(params or {})

        class FakeModelType:
            MOBILE = "mobile"

        class FakeOCRVersion:
            PPOCRV5 = "PP-OCRv5"

        fake_typings = SimpleNamespace(ModelType=FakeModelType, OCRVersion=FakeOCRVersion)
        with (
            patch.object(analysis, "_RAPID_OCR", None),
            patch.object(analysis, "_RAPID_OCR_DEVICE", None),
            patch.object(analysis.module_registry, "model_path", return_value=Path("model.onnx")),
            patch.object(analysis.module_registry, "model_dictionary_path", return_value=Path("cyrillic_dict.txt")),
            patch.object(analysis.module_registry, "ocr_assets_valid", return_value=True),
            patch.dict(sys.modules, {
                "rapidocr": SimpleNamespace(RapidOCR=FakeRapidOCR),
                "rapidocr.utils": SimpleNamespace(),
                "rapidocr.utils.typings": fake_typings,
            }),
        ):
            analysis._rapid_ocr_engine(use_cuda=False)

        self.assertEqual(captured["Rec.model_path"], "model.onnx")
        self.assertEqual(captured["Rec.rec_keys_path"], "cyrillic_dict.txt")
        self.assertEqual(captured["Rec.lang_type"], "cyrillic")
        self.assertEqual(captured["Det.ocr_version"], "PP-OCRv5")
        self.assertEqual(captured["Det.model_type"], "mobile")
        self.assertEqual(captured["Det.lang_type"], "ch")
        self.assertEqual(captured["Det.limit_side_len"], 1280)
        self.assertEqual(captured["EngineConfig.onnxruntime.intra_op_num_threads"], 2)
        self.assertEqual(captured["EngineConfig.onnxruntime.inter_op_num_threads"], 1)
        self.assertFalse(captured["EngineConfig.onnxruntime.use_cuda"])
        self.assertEqual(captured["EngineConfig.onnxruntime.cuda_ep_cfg.device_id"], 0)

    def test_cuda_policy_prefers_gpu_in_balanced_and_is_strict_in_gpu_mode(self):
        from app.services import analysis

        previous_mode = settings.compute_device_mode
        previous_dll_handles = analysis._OCR_DLL_HANDLES
        fake_scheduler = SimpleNamespace(snapshot=lambda: SimpleNamespace(
            gpu_total_mb=6144, gpu_used_mb=2048
        ))
        try:
            settings.compute_device_mode = "balanced"
            with (
                patch.object(analysis, "_OCR_DLL_HANDLES", []),
                patch.dict(sys.modules, {
                    "onnxruntime": SimpleNamespace(
                        get_available_providers=lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"]
                    ),
                    "app.services.resource_scheduler": SimpleNamespace(scheduler=fake_scheduler),
                }),
            ):
                self.assertEqual(analysis._ocr_cuda_decision(), (True, True))

            settings.compute_device_mode = "gpu"
            with (
                patch.object(analysis, "_OCR_DLL_HANDLES", []),
                patch.dict(sys.modules, {"onnxruntime": SimpleNamespace(
                    get_available_providers=lambda: ["CPUExecutionProvider"]
                )}),
            ):
                with self.assertRaisesRegex(RuntimeError, "CUDAExecutionProvider"):
                    analysis._ocr_cuda_decision()
        finally:
            settings.compute_device_mode = previous_mode
            analysis._OCR_DLL_HANDLES = previous_dll_handles

    def test_balanced_compute_mode_requires_cuda_provider_instead_of_silent_cpu(self):
        from app.services import analysis

        original = settings.compute_device_mode
        try:
            settings.compute_device_mode = "balanced"
            with (
                patch.object(analysis, "_preload_ocr_cuda_libraries"),
                patch.dict(sys.modules, {
                    "onnxruntime": SimpleNamespace(
                        get_available_providers=lambda: ["CPUExecutionProvider"]
                    )
                }),
            ):
                with self.assertRaisesRegex(RuntimeError, "CUDAExecutionProvider"):
                    analysis._ocr_cuda_decision()
        finally:
            settings.compute_device_mode = original

    def test_auto_compute_mode_can_use_cpu_when_cuda_provider_is_missing(self):
        from app.services import analysis

        original = settings.compute_device_mode
        try:
            settings.compute_device_mode = "auto"
            with (
                patch.object(analysis, "_preload_ocr_cuda_libraries"),
                patch.dict(sys.modules, {
                    "onnxruntime": SimpleNamespace(
                        get_available_providers=lambda: ["CPUExecutionProvider"]
                    )
                }),
            ):
                self.assertEqual(analysis._ocr_cuda_decision(), (False, False))
        finally:
            settings.compute_device_mode = original

    def test_workload_presets_select_fast_balanced_and_maximum_ocr_profiles(self):
        from app.services.analysis import _ocr_workload_profile

        original_preset = settings.workload_preset
        original_profile = settings.ocr_profile
        try:
            settings.ocr_profile = "auto"
            settings.workload_preset = "quiet"
            self.assertEqual(_ocr_workload_profile(), "fast")
            settings.workload_preset = "balanced"
            self.assertEqual(_ocr_workload_profile(), "balanced")
            settings.workload_preset = "server_full"
            self.assertEqual(_ocr_workload_profile(), "maximum")
            settings.workload_preset = "media_server"
            self.assertEqual(_ocr_workload_profile(), "fast")
            settings.ocr_profile = "maximum"
            self.assertEqual(_ocr_workload_profile(), "maximum")
            settings.ocr_profile = "fast"
            self.assertEqual(_ocr_workload_profile(), "fast")
        finally:
            settings.workload_preset = original_preset
            settings.ocr_profile = original_profile

    def test_fast_screen_skips_photograph_without_loading_high_resolution_original(self):
        import numpy as np
        from app.services import analysis

        image = np.full((900, 1280, 3), 180, dtype=np.uint8)
        engine_calls = []
        image_calls = []

        class FakeEngine:
            def __call__(self, pixels, **kwargs):
                engine_calls.append(kwargs)
                return SimpleNamespace(boxes=np.empty((0, 4, 2), dtype=np.float32))

        previous_enabled = settings.enable_ocr
        previous_preset = settings.workload_preset
        previous_profile = settings.ocr_profile
        try:
            settings.enable_ocr = True
            settings.workload_preset = "balanced"
            settings.ocr_profile = "auto"
            with (
                patch.object(analysis, "_ocr_pixels", side_effect=lambda path, profile: (
                    image_calls.append(profile) or (image, 1280, 900)
                )),
                patch.object(analysis, "_ocr_cuda_decision", return_value=(False, False)),
                patch.object(analysis, "_rapid_ocr_engine", return_value=FakeEngine()),
                patch.object(analysis, "_set_rapid_ocr_det_limit"),
            ):
                text, status, message, blocks = analysis._extract_ocr_blocks_detailed_impl("photo.jpg")
        finally:
            settings.enable_ocr = previous_enabled
            settings.workload_preset = previous_preset
            settings.ocr_profile = previous_profile

        self.assertEqual((text, status, blocks), ("", "skipped", []))
        self.assertIn("быстрым скринингом", message)
        self.assertEqual(image_calls, ["ocr_fast"])
        self.assertEqual(engine_calls, [{"use_det": True, "use_cls": False, "use_rec": False}])

    def test_fast_profile_reuses_screening_boxes_without_a_second_detector_pass(self):
        import numpy as np
        from app.services import analysis

        image = np.full((900, 1280, 3), 255, dtype=np.uint8)
        boxes = np.asarray([
            [[50, 100], [250, 100], [250, 140], [50, 140]],
            [[50, 200], [220, 200], [220, 240], [50, 240]],
            [[50, 300], [280, 300], [280, 340], [50, 340]],
            [[50, 400], [240, 400], [240, 440], [50, 440]],
        ], dtype=np.float32)
        detector_calls = []
        crop_calls = []
        recognition_calls = []

        class FakeEngine:
            def __call__(self, pixels, **kwargs):
                detector_calls.append(kwargs)
                return SimpleNamespace(boxes=boxes)

            def crop_text_regions(self, pixels, detected_boxes):
                crop_calls.append(len(detected_boxes))
                return [pixels[95:145, 45:285] for _ in detected_boxes]

            def recognize_txt(self, crops):
                recognition_calls.append(len(crops))
                return SimpleNamespace(
                    txts=("КОНТРОЛЬНЫЙ", "КУПОН", "ЭЛЕКТРОННЫЙ", "ПРОЕЗДНОЙ"),
                    scores=(0.97, 0.98, 0.96, 0.97),
                )

        previous_enabled = settings.enable_ocr
        previous_preset = settings.workload_preset
        previous_profile = settings.ocr_profile
        try:
            settings.enable_ocr = True
            settings.workload_preset = "media_server"
            settings.ocr_profile = "fast"
            with (
                patch.object(analysis, "_ocr_pixels", return_value=(image, 1280, 900)) as open_image,
                patch.object(analysis, "_ocr_cuda_decision", return_value=(False, False)),
                patch.object(analysis, "_rapid_ocr_engine", return_value=FakeEngine()),
                patch.object(analysis, "_set_rapid_ocr_det_limit"),
            ):
                text, status, message, blocks = analysis._extract_ocr_blocks_detailed_impl("ticket.png")
        finally:
            settings.enable_ocr = previous_enabled
            settings.workload_preset = previous_preset
            settings.ocr_profile = previous_profile

        self.assertEqual(status, "completed", message)
        self.assertEqual(text, "КОНТРОЛЬНЫЙ\nКУПОН\nЭЛЕКТРОННЫЙ\nПРОЕЗДНОЙ")
        self.assertEqual(len(blocks), 4)
        self.assertEqual(open_image.call_args_list[0].args[1], "ocr_fast")
        self.assertEqual(len(open_image.call_args_list), 1)
        self.assertEqual(detector_calls, [{"use_det": True, "use_cls": False, "use_rec": False}])
        self.assertEqual(crop_calls, [4])
        self.assertEqual(recognition_calls, [4])

    def test_document_gate_requires_a_real_text_footprint(self):
        from app.services.analysis import _looks_like_document

        self.assertFalse(_looks_like_document(1, 0.001))
        self.assertFalse(_looks_like_document(3, 0.001))
        self.assertTrue(_looks_like_document(6, 0.012))
        self.assertTrue(_looks_like_document(2, 0.035))

    def test_rapidocr_v3_output_is_converted_to_normalized_blocks(self):
        import numpy as np
        from app.services.analysis import _rapid_result_to_blocks

        result = SimpleNamespace(
            boxes=np.asarray([[[10, 20], [110, 20], [110, 60], [10, 60]]], dtype=np.float32),
            txts=("КУПОН",),
            scores=(0.97,),
        )
        text, blocks = _rapid_result_to_blocks(result, width=200, height=100)

        self.assertEqual(text, "КУПОН")
        self.assertEqual(len(blocks), 1)
        self.assertAlmostEqual(blocks[0]["x"], 0.05)
        self.assertAlmostEqual(blocks[0]["width"], 0.50)
        self.assertAlmostEqual(blocks[0]["confidence"], 0.97)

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

        self.assertEqual(text, "КОНТРОЛЬНЫЙ\nКУПОН")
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

    def test_maximum_ocr_resolution_keeps_ticket_within_4096px_edge(self):
        image = Image.new("RGB", (1544, 4277), "white")
        prepared = _ensure_ocr_resolution(image)
        self.assertLessEqual(max(prepared.size), 4096)
        self.assertLessEqual(prepared.width * prepared.height, 8_000_000)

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
                self.assertLessEqual(max(prepared.size), 4096)
                self.assertLessEqual(prepared.width * prepared.height, 8_000_000)
            finally:
                prepared.close()

    def test_ocr_caps_long_edge_and_total_pixels(self):
        image = Image.new("RGB", (6000, 4000), "white")
        prepared = _ensure_ocr_resolution(image)
        self.assertLessEqual(max(prepared.size), 4096)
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
