# SPDX-License-Identifier: GPL-3.0-only
"""Local OCR and face-analysis adapters. Heavy dependencies are loaded lazily."""
from __future__ import annotations
import gc
import logging
import os
import re
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from app.core.config import settings
from app.services.modules import module_registry

logger = logging.getLogger(__name__)
_RAPID_OCR = None
_RAPID_OCR_DEVICE = None
_RAPID_OCR_LOCK = threading.RLock()
_OCR_DLL_HANDLES = None
RAPID_CYRILLIC_MODEL = "cyrillic_PP-OCRv5_rec_mobile.onnx"
OCR_DET_UNCLIP_RATIO = 2.0


def normalize_ocr_text(value: Any) -> str:
    """Convert serialized newline escapes (including double-escaped JSON text) to line breaks."""
    text = str(value or "")
    text = re.sub(r"\\+r\\+n", "\n", text)
    text = re.sub(r"\\+[nr]", "\n", text)
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _ensure_ocr_resolution(image):
    """Apply the OCR profile's hard bounds without upscaling small source images."""
    from app.services.media_preview import limit_image
    return limit_image(image, "ocr")


def _ocr_pixels(path: str, profile: str = "ocr"):
    """Decode a bounded original/RAW raster without a lossy JPEG round-trip."""
    import numpy as np
    from PIL import ImageEnhance, ImageOps
    from app.services.media_preview import open_media_image

    with open_media_image(path, profile) as source:
        rgb = source.convert("RGB")
        gray = rgb.convert("L")
        low, high = gray.getextrema()
        gray.close()
        # Preserve normal scans; stretch only genuinely flat/low-contrast images.
        if high - low < 200:
            enhanced = ImageOps.autocontrast(rgb, cutoff=0.5)
            rgb.close()
            rgb = enhanced
        sharpened = ImageEnhance.Sharpness(rgb).enhance(1.12)
        rgb.close()
        pixels = np.array(sharpened, copy=True)
        sharpened.close()
    return pixels, int(pixels.shape[1]), int(pixels.shape[0])


def _ocr_preprocessing_variants(pixels, *, include_morphology: bool = True):
    """Create bounded alternatives only for a low-confidence document, never for ordinary photos."""
    import cv2
    import numpy as np

    gray = cv2.cvtColor(pixels, cv2.COLOR_RGB2GRAY)
    block_size = min(31, min(gray.shape))
    if block_size % 2 == 0:
        block_size -= 1
    if block_size < 3:
        return []
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
    adaptive = cv2.adaptiveThreshold(
        clahe, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, block_size, 9
    )
    variants = [("adaptive-clahe", cv2.cvtColor(adaptive, cv2.COLOR_GRAY2RGB))]
    if include_morphology:
        # Maximum mode only: a 2x2 close reconnects separated printer dots.
        ink = cv2.bitwise_not(adaptive)
        closed_ink = cv2.morphologyEx(
            ink, cv2.MORPH_CLOSE, np.ones((2, 2), dtype=np.uint8), iterations=1
        )
        closed = cv2.bitwise_not(closed_ink)
        variants.append(("dot-matrix-close", cv2.cvtColor(closed, cv2.COLOR_GRAY2RGB)))
        del ink, closed_ink, closed
    del gray, clahe, adaptive
    return variants


def _ocr_quality(text: str, blocks: list[dict]) -> dict:
    """Score OCR output using confidence and mixed-script corruption signals."""
    tokens = re.findall(r"[A-Za-zА-Яа-яЁё]+", str(text or ""))
    mixed = sum(
        bool(re.search(r"[A-Za-z]", token)) and bool(re.search(r"[А-Яа-яЁё]", token))
        for token in tokens
    )
    mixed_ratio = mixed / max(1, len(tokens))
    cyrillic_only = sum(
        bool(re.search(r"[А-Яа-яЁё]", token)) and not bool(re.search(r"[A-Za-z]", token))
        for token in tokens
    )
    latin_only = sum(
        bool(re.search(r"[A-Za-z]", token)) and not bool(re.search(r"[А-Яа-яЁё]", token))
        for token in tokens
    )
    # In a document that already contains Russian words, all-Latin words are
    # also suspicious: OTIPABIEHHE is often a whole Russian word misread as Latin.
    latin_only_ratio = latin_only / max(1, len(tokens)) if cyrillic_only else 0.0
    confidence_values = []
    for block in blocks or []:
        try:
            confidence_values.append(max(0.0, min(1.0, float(block.get("confidence", 0.0)))))
        except (TypeError, ValueError):
            continue
    mean_confidence = sum(confidence_values) / max(1, len(confidence_values))
    score = mean_confidence - min(0.75, mixed_ratio * 0.70 + latin_only_ratio * 0.45)
    if len(re.sub(r"\s+", "", str(text or ""))) < 4:
        score -= 0.30
    return {
        "score": score,
        "confidence": mean_confidence,
        "mixed_script_ratio": mixed_ratio,
        "latin_only_ratio": latin_only_ratio,
    }


def _rapid_recognize_screening_regions(engine, pixels, detection):
    """Reuse Fast-Pass boxes; recognize their crops without paying for a second detector pass."""
    boxes = getattr(detection, "boxes", None)
    if boxes is None or len(boxes) == 0:
        return SimpleNamespace(boxes=boxes, txts=(), scores=())

    crops = engine.crop_text_regions(pixels, boxes)
    if not crops:
        return SimpleNamespace(boxes=boxes, txts=(), scores=())

    recognition = engine.recognize_txt(crops)
    return SimpleNamespace(
        boxes=boxes,
        txts=getattr(recognition, "txts", None) or (),
        scores=getattr(recognition, "scores", None) or (),
    )


def _rapid_result_to_blocks(result, width: int, height: int) -> tuple[str, list[dict]]:
    """Convert RapidOCR v3 output (and legacy list output in old test adapters) to normalized blocks."""
    blocks, text_lines = [], []
    if hasattr(result, "boxes"):
        boxes = getattr(result, "boxes", None)
        texts = getattr(result, "txts", None)
        scores = getattr(result, "scores", None)
        items = zip(
            boxes if boxes is not None else (),
            texts if texts is not None else (),
            scores if scores is not None else (),
        )
    else:
        items = (
            (item[0], item[1], item[2])
            for item in (result or [])
            if item and len(item) >= 3
        )

    for polygon, raw_text, raw_confidence in items:
        try:
            recognized = normalize_ocr_text(raw_text).strip()
            confidence = float(raw_confidence or 0)
            if not recognized:
                continue
            points = [(float(point[0]), float(point[1])) for point in polygon]
            if not points:
                continue
            left, top = min(p[0] for p in points), min(p[1] for p in points)
            right, bottom = max(p[0] for p in points), max(p[1] for p in points)
        except (TypeError, ValueError, IndexError):
            continue
        left = max(0.0, min(float(width), left))
        top = max(0.0, min(float(height), top))
        right = max(left, min(float(width), right))
        bottom = max(top, min(float(height), bottom))
        blocks.append({
            "text": recognized,
            "x": left / max(1, width),
            "y": top / max(1, height),
            "width": (right - left) / max(1, width),
            "height": (bottom - top) / max(1, height),
            "confidence": max(0.0, min(1.0, confidence)),
        })
        text_lines.append(recognized)
    return normalize_ocr_text("\n".join(text_lines)), blocks


def _rapid_detection_stats(result, width: int, height: int) -> tuple[int, float]:
    """Return detector-box count and bounded union approximation of text coverage."""
    boxes = getattr(result, "boxes", None)
    if boxes is None:
        return 0, 0.0
    try:
        import numpy as np
        boxes = np.asarray(boxes, dtype=np.float32)
    except Exception:
        return 0, 0.0
    if boxes.ndim != 3 or boxes.shape[1] < 4 or boxes.shape[2] < 2:
        return 0, 0.0

    image_area = max(1.0, float(width) * float(height))
    areas = []
    for polygon in boxes:
        try:
            xs = polygon[:, 0]
            ys = polygon[:, 1]
            box_width = max(0.0, float(xs.max() - xs.min()))
            box_height = max(0.0, float(ys.max() - ys.min()))
            area = min(image_area, box_width * box_height)
            if area > 0:
                areas.append(area)
        except (TypeError, ValueError):
            continue
    return len(areas), min(0.80, sum(areas) / image_area)


def _looks_like_document(box_count: int, text_area_ratio: float) -> bool:
    """Reject ordinary photographs; require several substantial text regions or a large text block."""
    return (
        (box_count >= 4 and text_area_ratio >= 0.002)
        or (box_count >= 3 and text_area_ratio >= 0.006)
        or (box_count >= 2 and text_area_ratio >= 0.020)
        or (box_count == 1 and text_area_ratio >= 0.080)
    )




def _rapid_recognize_merged_fragments(
    engine, pixels, blocks: list[dict], width: int, height: int,
    *, max_crops: int = 32,
) -> tuple[str, list[dict]]:
    """Re-read neighboring detector fragments as complete word crops, without redetecting."""
    import numpy as np

    if not blocks or len(blocks) < 2:
        return "", []

    normalized = []
    for block in blocks:
        try:
            x = max(0.0, min(1.0, float(block["x"])))
            y = max(0.0, min(1.0, float(block["y"])))
            w = max(0.0, min(1.0 - x, float(block["width"])))
            h = max(0.0, min(1.0 - y, float(block["height"])))
            text = normalize_ocr_text(block.get("text") or "").strip()
            confidence = max(0.0, min(1.0, float(block.get("confidence", 0.0))))
        except (KeyError, TypeError, ValueError):
            continue
        if w > 0 and h > 0 and text:
            normalized.append({
                "x": x, "y": y, "width": w, "height": h,
                "text": text, "confidence": confidence,
            })

    normalized.sort(key=lambda item: (item["y"] + item["height"] / 2.0, item["x"]))
    rows: list[list[dict]] = []
    for item in normalized:
        center_y = item["y"] + item["height"] / 2.0
        target = None
        for row in rows:
            row_center = sum(value["y"] + value["height"] / 2.0 for value in row) / len(row)
            row_height = sum(value["height"] for value in row) / len(row)
            if abs(center_y - row_center) <= max(item["height"], row_height) * 0.42:
                target = row
                break
        if target is None:
            rows.append([item])
        else:
            target.append(item)

    output_blocks = []
    crops_attempted = 0
    for row in rows:
        row.sort(key=lambda item: item["x"])
        if len(row) == 1:
            output_blocks.append(dict(row[0]))
            continue

        heights = sorted(item["height"] for item in row)
        median_height = heights[len(heights) // 2]
        max_gap_px = median_height * height * 0.72
        current = [row[0]]
        clusters = []
        for item in row[1:]:
            previous = current[-1]
            gap_px = (item["x"] - (previous["x"] + previous["width"])) * width
            if gap_px <= max_gap_px:
                current.append(item)
            else:
                clusters.append(current)
                current = [item]
        clusters.append(current)

        for cluster in clusters:
            if len(cluster) == 1 or crops_attempted >= max_crops:
                output_blocks.extend(dict(item) for item in cluster)
                continue

            left = min(item["x"] for item in cluster) * width
            top = min(item["y"] for item in cluster) * height
            right = max(item["x"] + item["width"] for item in cluster) * width
            bottom = max(item["y"] + item["height"] for item in cluster) * height
            pad_x = max(3, int((bottom - top) * 0.22))
            pad_y = max(3, int((bottom - top) * 0.20))
            x1 = max(0, int(left) - pad_x)
            y1 = max(0, int(top) - pad_y)
            x2 = min(width, int(np.ceil(right)) + pad_x)
            y2 = min(height, int(np.ceil(bottom)) + pad_y)
            crop = pixels[y1:y2, x1:x2]
            if crop.size == 0 or crop.shape[0] < 8 or crop.shape[1] < 12:
                output_blocks.extend(dict(item) for item in cluster)
                continue

            crops_attempted += 1
            try:
                recognized_output = engine(crop, use_det=False, use_cls=False, use_rec=True)
            except Exception as exc:
                logger.debug("RapidOCR merged-fragment recognition failed: %s", exc)
                output_blocks.extend(dict(item) for item in cluster)
                continue

            if hasattr(recognized_output, "txts"):
                recognized_items = zip(
                    getattr(recognized_output, "txts", None) or (),
                    getattr(recognized_output, "scores", None) or (),
                )
            else:
                legacy_rows = recognized_output[0] if (
                    isinstance(recognized_output, tuple)
                    and len(recognized_output) == 2
                    and isinstance(recognized_output[0], (list, tuple))
                ) else recognized_output
                recognized_items = (
                    (item[0], item[1]) for item in (legacy_rows or [])
                    if item and len(item) >= 2
                )

            merged = []
            for recognized_value, confidence_value in recognized_items:
                recognized = normalize_ocr_text(recognized_value).strip()
                if not recognized:
                    continue
                try:
                    confidence = max(0.0, min(1.0, float(confidence_value or 0)))
                except (TypeError, ValueError):
                    confidence = 0.0
                merged.append({
                    "text": recognized,
                    "x": x1 / max(1, width),
                    "y": y1 / max(1, height),
                    "width": (x2 - x1) / max(1, width),
                    "height": (y2 - y1) / max(1, height),
                    "confidence": confidence,
                })
            output_blocks.extend(merged or [dict(item) for item in cluster])

    output_blocks.sort(key=lambda item: (item["y"], item["x"]))
    text = normalize_ocr_text("\n".join(
        item["text"] for item in output_blocks if item.get("text")
    ))
    return text, output_blocks


def _tesseract_result(pixels, width: int, height: int, config: str) -> tuple[str, list[dict]]:
    """Run one Tesseract layout pass and convert word boxes into line blocks."""
    import pytesseract
    from pytesseract import Output

    data = pytesseract.image_to_data(
        pixels, lang="rus+eng", config=config, output_type=Output.DICT
    )
    lines = {}
    for index, value in enumerate(data.get("text", [])):
        recognized = normalize_ocr_text(value).strip()
        if not recognized:
            continue
        try:
            confidence = max(0.0, min(1.0, float(data["conf"][index]) / 100.0))
        except (TypeError, ValueError, KeyError):
            confidence = 0.0
        key = (
            int(data["block_num"][index]),
            int(data["par_num"][index]),
            int(data["line_num"][index]),
        )
        line = lines.setdefault(key, {
            "words": [], "left": [], "top": [], "right": [], "bottom": [], "confidence": []
        })
        line["words"].append(recognized)
        left, top = int(data["left"][index]), int(data["top"][index])
        line["left"].append(left)
        line["top"].append(top)
        line["right"].append(left + int(data["width"][index]))
        line["bottom"].append(top + int(data["height"][index]))
        line["confidence"].append(confidence)

    blocks = []
    for line in lines.values():
        left, top = min(line["left"]), min(line["top"])
        right, bottom = max(line["right"]), max(line["bottom"])
        blocks.append({
            "text": " ".join(line["words"]),
            "x": max(0.0, min(1.0, left / max(1, width))),
            "y": max(0.0, min(1.0, top / max(1, height))),
            "width": max(0.0, min(1.0, (right - left) / max(1, width))),
            "height": max(0.0, min(1.0, (bottom - top) / max(1, height))),
            "confidence": sum(line["confidence"]) / max(1, len(line["confidence"])),
        })
    text = normalize_ocr_text("\n".join(block["text"] for block in blocks))
    return text, blocks


def _preload_ocr_cuda_libraries() -> None:
    """Expose CUDA/cuDNN DLLs shipped with the project's CUDA PyTorch wheel to ONNX Runtime."""
    global _OCR_DLL_HANDLES
    if _OCR_DLL_HANDLES is None:
        _OCR_DLL_HANDLES = []
        if os.name == "nt":
            try:
                import torch
                torch_lib = Path(torch.__file__).resolve().parent / "lib"
                if torch_lib.is_dir() and hasattr(os, "add_dll_directory"):
                    _OCR_DLL_HANDLES.append(os.add_dll_directory(str(torch_lib)))
                os.environ["PATH"] = str(torch_lib) + os.pathsep + os.environ.get("PATH", "")
            except Exception as exc:
                logger.debug("Could not preload PyTorch CUDA DLL directory for OCR: %s", exc)
    try:
        import onnxruntime as ort
        preload = getattr(ort, "preload_dlls", None)
        if callable(preload):
            preload()
    except Exception as exc:
        logger.debug("ONNX Runtime CUDA DLL preload was not available: %s", exc)


def _ocr_cuda_decision() -> tuple[bool, bool]:
    """Return (use_cuda, strict_gpu). GPU/Balanced require CUDA; Auto may fall back to CPU."""
    mode = str(getattr(settings, "compute_device_mode", "auto") or "auto").strip().lower()
    if mode == "cpu":
        return False, False
    # GPU and Balanced modes must not silently run the OCR network on CPU.
    # Auto may fall back; CPU is an explicit user choice.
    try:
        _preload_ocr_cuda_libraries()
        import onnxruntime as ort
        providers = list(ort.get_available_providers())
    except Exception as exc:
        providers = []
        provider_error = str(exc)
    else:
        provider_error = ""

    if "CUDAExecutionProvider" not in providers:
        message = (
            "ONNX Runtime не обнаружил CUDAExecutionProvider. Нужен onnxruntime-gpu "
            "с совместимыми CUDA 12.x и cuDNN 9; проверь установку CUDA PyTorch и драйвер NVIDIA."
        )
        if provider_error:
            message += f" Причина: {provider_error[:240]}"
        if mode in {"gpu", "balanced"}:
            raise RuntimeError(message)
        logger.info("%s Для текущего запуска OCR используется CPU.", message)
        return False, False

    try:
        from app.services.resource_scheduler import scheduler
        snapshot = scheduler.snapshot()
        free_mb = (
            int(snapshot.gpu_total_mb) - int(snapshot.gpu_used_mb)
            if snapshot.gpu_total_mb is not None and snapshot.gpu_used_mb is not None
            else None
        )
        reserve_mb = max(256, int(getattr(settings, "resource_gpu_free_mb", 700) or 700))
        if free_mb is not None and free_mb < reserve_mb:
            message = (
                f"Свободно VRAM {free_mb} МБ, резерв OCR составляет {reserve_mb} МБ."
            )
            if mode in {"gpu", "balanced"}:
                raise RuntimeError(message + " GPU/Balanced OCR не переключается на CPU автоматически.")
            logger.info("%s Для текущего запуска OCR используется CPU.", message)
            return False, False
    except RuntimeError:
        raise
    except Exception as exc:
        logger.debug("Could not read NVIDIA VRAM telemetry before OCR: %s", exc)

    return True, mode in {"gpu", "balanced"}


def _rapid_ocr_engine(use_cuda: bool | None = None):
    """Create the unified RapidOCR v3 engine with bounded ORT threads and explicit CUDA EP priority."""
    global _RAPID_OCR, _RAPID_OCR_DEVICE
    if use_cuda is None:
        use_cuda, _strict = _ocr_cuda_decision()
    device_key = "cuda" if use_cuda else "cpu"
    with _RAPID_OCR_LOCK:
        if _RAPID_OCR is not None and _RAPID_OCR_DEVICE == device_key:
            return _RAPID_OCR

        model_path = module_registry.model_path("rapidocr_cyrillic")
        dictionary_path = module_registry.model_dictionary_path("rapidocr_cyrillic")
        if not module_registry.ocr_assets_valid():
            if "rapidocr_cyrillic" in module_registry.state.get("disabled", []):
                raise RuntimeError("Кириллическая модель RapidOCR или её словарь отключены в менеджере модулей.")
            if os.environ.get("CI", "").strip().lower() in {"1", "true", "yes", "on"}:
                raise RuntimeError("CI: автозагрузка OCR-модели/словаря пропущена; установи проверенную пару через менеджер модулей.")
            module_registry.install("rapidocr_cyrillic", log=logger.info)
        if not module_registry.ocr_assets_valid():
            raise RuntimeError("Не найдена или повреждена проверенная пара RapidOCR PP-OCRv5: модель cyrillic_PP-OCRv5_rec_mobile.onnx + ppocrv5_cyrillic_dict.txt.")

        if use_cuda:
            _preload_ocr_cuda_libraries()
        from rapidocr import RapidOCR
        from rapidocr.utils.typings import ModelType, OCRVersion

        # Pin the lightweight PP-OCRv5 mobile detector to the same model family
        # as the managed Cyrillic recognizer instead of RapidOCR's newer default.
        # Detector and recognizer each use 2 intra-op threads and one inter-op thread.
        try:
            import cv2
            cv2.setNumThreads(2)
        except Exception:
            pass
        params = {
            "Global.max_side_len": 4096,
            "Global.min_side_len": 30,
            "Global.use_det": True,
            "Global.use_cls": False,
            "Global.use_rec": True,
            "Global.use_vertical_padding": False,
            "Det.ocr_version": OCRVersion.PPOCRV5,
            "Det.model_type": ModelType.MOBILE,
            "Det.lang_type": "ch",
            "Det.limit_side_len": 1280,
            "Det.limit_type": "max",
            "Det.unclip_ratio": OCR_DET_UNCLIP_RATIO,
            "Rec.lang_type": "cyrillic",
            "Rec.model_path": str(model_path),
            "Rec.rec_keys_path": str(dictionary_path),
            "EngineConfig.onnxruntime.intra_op_num_threads": 2,
            "EngineConfig.onnxruntime.inter_op_num_threads": 1,
            "EngineConfig.onnxruntime.enable_cpu_mem_arena": False,
            "EngineConfig.onnxruntime.use_cuda": bool(use_cuda),
            "EngineConfig.onnxruntime.cuda_ep_cfg.device_id": 0,
        }
        _RAPID_OCR = RapidOCR(params=params)
        _RAPID_OCR_DEVICE = device_key
        return _RAPID_OCR


def release_ocr_engine() -> None:
    """Drop the cached RapidOCR/ONNX sessions after the catalog OCR stage drains."""
    global _RAPID_OCR, _RAPID_OCR_DEVICE
    with _RAPID_OCR_LOCK:
        engine = _RAPID_OCR
        _RAPID_OCR = None
        _RAPID_OCR_DEVICE = None
    del engine
    import gc
    gc.collect()
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass
    logger.info("Released cached RapidOCR/ONNX sessions at the catalog stage boundary.")


def _rapid_ocr_session_providers(engine, *, require_rec: bool = False) -> dict[str, list[str]]:
    """Inspect actual providers selected by ORT sessions after they have been created."""
    sessions = {}
    for key, model in (
        ("det", getattr(engine, "text_det", None)),
        ("rec", getattr(engine, "text_rec", None) if require_rec else None),
    ):
        if model is None:
            continue
        wrapper = getattr(model, "session", None)
        session = getattr(wrapper, "session", wrapper)
        getter = getattr(session, "get_providers", None)
        if callable(getter):
            try:
                sessions[key] = list(getter())
            except Exception:
                sessions[key] = []
    return sessions


def _rapid_ocr_cuda_active(engine, *, require_rec: bool = False) -> bool:
    sessions = _rapid_ocr_session_providers(engine, require_rec=require_rec)
    if not sessions:
        return False
    return all(
        providers and providers[0] == "CUDAExecutionProvider"
        for providers in sessions.values()
    )


def _set_rapid_ocr_det_limit(engine, side_len: int) -> None:
    """Change the detector's long-edge cap without rebuilding ONNX sessions."""
    try:
        engine.cfg.Det.limit_side_len = int(side_len)
        engine.cfg.Det.limit_type = "max"
    except Exception:
        pass
    detector = getattr(engine, "text_det", None)
    if detector is not None:
        detector.limit_side_len = int(side_len)
        detector.limit_type = "max"


def _ocr_workload_profile() -> str:
    """Honor an explicit OCR tier; auto reuses the established workload preset."""
    selected = str(getattr(settings, "ocr_profile", "auto") or "auto").strip().lower()
    if selected in {"fast", "balanced", "maximum"}:
        return selected
    preset = str(getattr(settings, "workload_preset", "media_server") or "media_server").strip().lower()
    if preset == "server_full":
        return "maximum"
    if preset == "balanced":
        return "balanced"
    return "fast"


def _ocr_quality_is_low(quality: dict) -> bool:
    return (
        quality["confidence"] < 0.58
        or quality["mixed_script_ratio"] >= 0.05
        or quality["latin_only_ratio"] >= 0.18
    )


def _ocr_try_tesseract(pixels, width: int, height: int, candidates: list, errors: list[str]) -> None:
    """Run Tesseract only in Maximum mode after RapidOCR has already returned suspicious output."""
    try:
        import pytesseract
        if not module_registry.is_enabled("tesseract"):
            errors.append("Модуль Tesseract отключён.")
            return
        configured = module_registry.state.get("paths", {}).get("tesseract")
        if configured and Path(configured).is_file():
            pytesseract.pytesseract.tesseract_cmd = configured
        elif settings.tesseract_cmd and Path(settings.tesseract_cmd).is_file():
            pytesseract.pytesseract.tesseract_cmd = settings.tesseract_cmd
        else:
            binary = module_registry.binary_path("tesseract", "tesseract")
            if not binary or not Path(binary).is_file():
                errors.append("Не найден исполняемый файл Tesseract.")
                return
            pytesseract.pytesseract.tesseract_cmd = binary

        text, blocks = _tesseract_result(pixels, width, height, "--oem 1 --psm 6")
        if text:
            candidates.append((
                "Tesseract rus+eng · PSM 6",
                text, blocks, _ocr_quality(text, blocks)
            ))
    except Exception as exc:
        errors.append(str(exc)[:300])


def _extract_ocr_blocks_detailed_impl(path: str) -> tuple[str, str, str, list[dict]]:
    """Fast document screening first; run bounded high-resolution recognition only for likely documents."""
    if not settings.enable_ocr:
        return "", "skipped", "OCR отключён в настройках.", []

    profile = _ocr_workload_profile()
    fast_pixels = None
    engine = None
    rapid_error = ""
    strict_gpu = str(getattr(settings, "compute_device_mode", "auto") or "auto").lower() == "gpu"
    use_cuda = False
    try:
        # Stage 1 is always capped at 1280 px / 1.6 MP, including for large camera photos.
        fast_pixels, fast_width, fast_height = _ocr_pixels(path, "ocr_fast")
        use_cuda, strict_gpu = _ocr_cuda_decision()
        engine = _rapid_ocr_engine(use_cuda=use_cuda)
        _set_rapid_ocr_det_limit(engine, 1280)
        detection = engine(fast_pixels, use_det=True, use_cls=False, use_rec=False)

        # A provider may be listed by ORT but fail to initialize due to missing
        # CUDA/cuDNN DLLs. Verify the provider on the live detector session.
        if use_cuda and not _rapid_ocr_cuda_active(engine):
            providers = _rapid_ocr_session_providers(engine)
            message = f"RapidOCR detector фактически использует {providers or 'неизвестный provider'}, а не CUDAExecutionProvider."
            if strict_gpu:
                raise RuntimeError(message)
            logger.warning("%s Перехожу на CPU для Balanced/Auto.", message)
            with _RAPID_OCR_LOCK:
                _RAPID_OCR = None
                _RAPID_OCR_DEVICE = None
            engine = _rapid_ocr_engine(use_cuda=False)
            _set_rapid_ocr_det_limit(engine, 1280)
            detection = engine(fast_pixels, use_det=True, use_cls=False, use_rec=False)
            use_cuda = False
    except Exception as exc:
        rapid_error = str(exc)
        if use_cuda and not strict_gpu:
            logger.warning("CUDA OCR initialization/inference failed; retrying the fast screen on CPU: %s", exc)
            try:
                with _RAPID_OCR_LOCK:
                    _RAPID_OCR = None
                    _RAPID_OCR_DEVICE = None
                engine = _rapid_ocr_engine(use_cuda=False)
                _set_rapid_ocr_det_limit(engine, 1280)
                detection = engine(fast_pixels, use_det=True, use_cls=False, use_rec=False)
                use_cuda = False
                rapid_error = ""
            except Exception as cpu_exc:
                rapid_error = f"{rapid_error}; CPU fallback: {cpu_exc}"
                return "", "unavailable", f"RapidOCR недоступен: {rapid_error}"[:1200], []
        elif strict_gpu:
            return "", "unavailable", f"GPU-режим OCR остановлен: {rapid_error}"[:1200], []
        else:
            return "", "unavailable", f"RapidOCR недоступен: {rapid_error}"[:1200], []

    box_count, text_area_ratio = _rapid_detection_stats(
        detection, fast_width, fast_height
    )
    if not _looks_like_document(box_count, text_area_ratio):
        return (
            "", "skipped",
            f"OCR пропущен быстрым скринингом: текстовых областей мало "
            f"(боксов: {box_count}, площадь: {text_area_ratio:.2%}).",
            [],
        )

    if profile == "maximum":
        heavy_profile, detector_limit = "ocr_max", 4096
    elif profile == "balanced":
        heavy_profile, detector_limit = "ocr_balanced", 3072
    else:
        # Fast mode recognizes only the already-downscaled 1280 px raster.
        heavy_profile, detector_limit = "ocr_fast", 1280

    try:
        if heavy_profile == "ocr_fast":
            pixels = fast_pixels
            width, height = fast_width, fast_height
        else:
            pixels, width, height = _ocr_pixels(path, heavy_profile)
        _set_rapid_ocr_det_limit(engine, detector_limit)
        if heavy_profile == "ocr_fast":
            # The screening detector has already produced these boxes on this
            # same raster. Reuse its crops; do not run the detector a second time.
            result = _rapid_recognize_screening_regions(engine, pixels, detection)
        else:
            result = engine(pixels, use_det=True, use_cls=False, use_rec=True)
        if use_cuda and not _rapid_ocr_cuda_active(engine, require_rec=True):
            providers = _rapid_ocr_session_providers(engine, require_rec=True)
            message = f"RapidOCR recognition sessions are not using CUDAExecutionProvider: {providers}."
            if strict_gpu:
                raise RuntimeError(message)
            logger.warning("%s Перезапускаю OCR на CPU.", message)
            with _RAPID_OCR_LOCK:
                _RAPID_OCR = None
                _RAPID_OCR_DEVICE = None
            engine = _rapid_ocr_engine(use_cuda=False)
            _set_rapid_ocr_det_limit(engine, detector_limit)
            result = engine(pixels, use_det=True, use_cls=False, use_rec=True)
            use_cuda = False
        text, blocks = _rapid_result_to_blocks(result, width, height)
    except Exception as exc:
        if use_cuda and not strict_gpu:
            logger.warning("CUDA OCR recognition failed; retrying the document once on CPU: %s", exc)
            try:
                with _RAPID_OCR_LOCK:
                    _RAPID_OCR = None
                    _RAPID_OCR_DEVICE = None
                engine = _rapid_ocr_engine(use_cuda=False)
                _set_rapid_ocr_det_limit(engine, detector_limit)
                result = engine(pixels, use_det=True, use_cls=False, use_rec=True)
                text, blocks = _rapid_result_to_blocks(result, width, height)
                use_cuda = False
            except Exception as cpu_exc:
                return "", "error", f"Ошибка RapidOCR CUDA ({exc}); CPU fallback ({cpu_exc})"[:1200], []
        else:
            return "", "error", f"Ошибка RapidOCR ({'CUDA' if use_cuda else 'CPU'}): {exc}"[:1200], []

    candidates = []
    if text:
        candidates.append((
            f"RapidOCR PP-OCRv5 · {profile}",
            text, blocks, _ocr_quality(text, blocks)
        ))

    best = max(candidates, key=lambda item: item[3]["score"], default=None)
    low_quality = best is None or _ocr_quality_is_low(best[3])

    # Balanced stays one-pass for normal documents. Only a visibly poor result
    # on a document/receipt earns one adaptive pass and a bounded merged-word pass.
    # Maximum is the only profile that runs both variants and Tesseract.
    if low_quality and profile in {"balanced", "maximum"}:
        try:
            variants = _ocr_preprocessing_variants(pixels, include_morphology=(profile == "maximum"))
            selected_variants = variants
            for variant_name, variant_pixels in selected_variants:
                try:
                    variant_result = engine(
                        variant_pixels, use_det=True, use_cls=False, use_rec=True
                    )
                    variant_text, variant_blocks = _rapid_result_to_blocks(
                        variant_result, width, height
                    )
                    if variant_text:
                        candidates.append((
                            f"RapidOCR PP-OCRv5 · {variant_name}",
                            variant_text,
                            variant_blocks,
                            _ocr_quality(variant_text, variant_blocks),
                        ))
                except Exception as exc:
                    logger.debug("OCR preprocessing variant %s failed: %s", variant_name, exc)
        except Exception as exc:
            logger.debug("Could not build document-only OCR recovery variants: %s", exc)

    best = max(candidates, key=lambda item: item[3]["score"], default=None)
    low_quality = best is None or _ocr_quality_is_low(best[3])
    if low_quality and profile in {"balanced", "maximum"} and engine is not None:
        try:
            merged_text, merged_blocks = _rapid_recognize_merged_fragments(
                engine, pixels, (best[2] if best else []), width, height,
                max_crops=24 if profile == "balanced" else 96,
            )
            if merged_text and merged_blocks:
                candidates.append((
                    "RapidOCR PP-OCRv5 · merged word fragments",
                    merged_text,
                    merged_blocks,
                    _ocr_quality(merged_text, merged_blocks),
                ))
        except Exception as exc:
            logger.debug("RapidOCR merged-word recovery failed: %s", exc)

    best = max(candidates, key=lambda item: item[3]["score"], default=None)
    low_quality = best is None or _ocr_quality_is_low(best[3])
    tesseract_errors = []
    if low_quality and profile == "maximum":
        _ocr_try_tesseract(pixels, width, height, candidates, tesseract_errors)

    best = max(candidates, key=lambda item: item[3]["score"], default=None)
    if best is None:
        details = "; ".join(part for part in (rapid_error, *tesseract_errors) if part)
        return "", "completed", (
            "Текстовые области найдены, но распознать текст не удалось. " + details
        )[:1200], []

    label, text, blocks, quality = best
    warning = ""
    if _ocr_quality_is_low(quality):
        warning = (
            f" Предупреждение: результат сомнительный "
            f"(уверенность {quality['confidence']:.2f}, "
            f"смешанных алфавитов {quality['mixed_script_ratio']:.0%}, "
            f"латиницы внутри кириллического текста {quality['latin_only_ratio']:.0%}); "
            "проверьте исходник."
        )
    device_label = "CUDAExecutionProvider" if use_cuda else "CPUExecutionProvider"
    return (
        normalize_ocr_text(text),
        "completed",
        f"{label}; provider={device_label}; profile={profile}; quality={quality['score']:.3f}.{warning}",
        blocks,
    )


def extract_ocr_blocks_detailed(path: str) -> tuple[str, str, str, list[dict]]:
    """Run bounded, Cyrillic-aware OCR and release per-image buffers immediately."""
    try:
        return _extract_ocr_blocks_detailed_impl(path)
    finally:
        from app.services.media_preview import should_collect_image_garbage
        if should_collect_image_garbage(path):
            gc.collect()


def extract_ocr_detailed(path: str) -> tuple[str, str, str]:
    """Compatibility entry point; use the same Cyrillic-capable OCR pipeline."""
    text, status, message, _blocks = extract_ocr_blocks_detailed(path)
    return normalize_ocr_text(text), status, message


def extract_ocr(path: str) -> str:
    """Compatibility wrapper for callers that only need the recognized text."""
    text, _status, _message = extract_ocr_detailed(path)
    return normalize_ocr_text(text)


def detect_faces_detailed(path: str, media_id: int | None = None, frame_time: float | None = None):
    """Run YuNet detection, alignment and local face-crop persistence."""
    if not settings.enable_face_detection:
        return [], "skipped", "Обнаружение лиц отключено в настройках."
    from app.services.face_engine import detect_faces_detailed as detect_yunet
    return detect_yunet(path, media_id=media_id, frame_time=frame_time)


def detect_faces(path: str):
    """Compatibility wrapper for callers that only need face rectangles."""
    faces, _status, _message = detect_faces_detailed(path)
    return faces

[executed on device: ROSHKAM-PC (8158b889-95d4-46b5-9fb7-d67cca21929b)]