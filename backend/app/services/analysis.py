# SPDX-License-Identifier: GPL-3.0-only
"""Local OCR and face-analysis adapters. Heavy dependencies are loaded lazily."""
from __future__ import annotations
import gc
import logging
import os
import re
import threading
from pathlib import Path
from typing import Any
from app.core.config import settings
from app.services.modules import module_registry

logger = logging.getLogger(__name__)
_RAPID_OCR = None
_RAPID_OCR_LOCK = threading.RLock()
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


def _ocr_pixels(path: str):
    """Decode a bounded original/RAW raster without a lossy JPEG round-trip."""
    import numpy as np
    from PIL import ImageEnhance, ImageOps
    from app.services.media_preview import open_media_image

    with open_media_image(path, "ocr") as source:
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


def _ocr_preprocessing_variants(pixels):
    """Create bounded alternatives for faded/dot-matrix print; never mutate source pixels."""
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
    # A 2x2 close reconnects small separated printer dots without using a
    # broad dilation that can merge neighbouring glyphs.
    ink = cv2.bitwise_not(adaptive)
    closed_ink = cv2.morphologyEx(
        ink, cv2.MORPH_CLOSE, np.ones((2, 2), dtype=np.uint8), iterations=1
    )
    closed = cv2.bitwise_not(closed_ink)
    variants = [
        ("adaptive-clahe", cv2.cvtColor(adaptive, cv2.COLOR_GRAY2RGB)),
        ("dot-matrix-close", cv2.cvtColor(closed, cv2.COLOR_GRAY2RGB)),
    ]
    del gray, clahe, adaptive, ink, closed_ink, closed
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


def _rapid_result_to_blocks(result, width: int, height: int) -> tuple[str, list[dict]]:
    blocks, text_lines = [], []
    for item in result or []:
        if not item or len(item) < 3:
            continue
        try:
            polygon = item[0]
            recognized = normalize_ocr_text(item[1]).strip()
            confidence = float(item[2] or 0)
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



def _rapid_recognize_merged_fragments(
    engine, pixels, blocks: list[dict], width: int, height: int
) -> tuple[str, list[dict]]:
    """Re-read neighboring detector fragments as complete word crops, without redetecting.

    PP-OCR's DB detector can split a low-resolution or dot-matrix word into two
    adjacent polygons. The recognizer then sees isolated fragments and may choose
    Latin homoglyphs (for example KOHTP + РОЛЬНЫЙ). Joining only boxes on the same
    baseline and with a sub-character gap lets the Cyrillic recognizer use the
    complete word context. This pass is invoked only after a suspicious first pass.
    """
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
            row_center = sum(
                value["y"] + value["height"] / 2.0 for value in row
            ) / len(row)
            row_height = sum(value["height"] for value in row) / len(row)
            if abs(center_y - row_center) <= max(item["height"], row_height) * 0.42:
                target = row
                break
        if target is None:
            rows.append([item])
        else:
            target.append(item)

    output_blocks = []
    # Keep work proportional to the document, even on densely printed pages.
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
            if len(cluster) == 1 or crops_attempted >= 128:
                output_blocks.append(dict(cluster[0]))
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
                # RapidOCR 1.4.x exposes use_det/use_cls per call. Detection is
                # deliberately disabled because this crop is already a word.
                recognized_rows, _elapsed = engine(
                    crop, use_det=False, use_cls=False, use_rec=True
                )
            except Exception as exc:
                logger.debug("RapidOCR merged-fragment recognition failed: %s", exc)
                output_blocks.extend(dict(item) for item in cluster)
                continue

            merged = []
            for result in recognized_rows or []:
                if not result or len(result) < 2:
                    continue
                recognized = normalize_ocr_text(result[0]).strip()
                if not recognized:
                    continue
                try:
                    confidence = max(0.0, min(1.0, float(result[1] or 0)))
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

            # Replace fragments only when the recognizer produced a candidate.
            # Otherwise retain the detector's original words, not an empty hole.
            output_blocks.extend(merged or [dict(item) for item in cluster])

    output_blocks.sort(key=lambda item: (item["y"], item["x"]))
    text = normalize_ocr_text("\\n".join(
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


def _rapid_ocr_engine():
    """Load RapidOCR with the project-managed PP-OCRv5 Cyrillic recognizer; detector stays default."""
    global _RAPID_OCR
    with _RAPID_OCR_LOCK:
        if _RAPID_OCR is not None:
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
        from rapidocr_onnxruntime import RapidOCR
        # Expand DB text polygons before RapidOCR rectifies/crops them. This protects
        # leading/trailing glyphs; the detector clips expanded polygons to image edges.
        _RAPID_OCR = RapidOCR(
            rec_model_path=str(model_path),
            rec_keys_path=str(dictionary_path),
            det_limit_side_len=4096,
            det_unclip_ratio=OCR_DET_UNCLIP_RATIO,
        )
        return _RAPID_OCR


def _extract_ocr_blocks_detailed_impl(path: str) -> tuple[str, str, str, list[dict]]:
    """Run Cyrillic PP-OCRv5, retry suspicious text with safe image variants and Tesseract."""
    if not settings.enable_ocr:
        return "", "skipped", "OCR отключён в настройках.", []
    try:
        pixels, width, height = _ocr_pixels(path)
    except Exception as exc:
        return "", "error", f"Не удалось открыть изображение для OCR: {exc}", []

    candidates = []
    rapid_error = ""
    engine = None
    try:
        engine = _rapid_ocr_engine()
        result, _elapsed = engine(pixels)
        text, blocks = _rapid_result_to_blocks(result, width, height)
        if text:
            candidates.append(("RapidOCR PP-OCRv5 · original", text, blocks, _ocr_quality(text, blocks)))
    except Exception as exc:
        rapid_error = str(exc)
        logger.warning("RapidOCR PP-OCRv5 failed; trying fallback OCR: %s", exc)

    best = max(candidates, key=lambda item: item[3]["score"], default=None)
    needs_retry = (
        best is None
        or best[3]["confidence"] < 0.90
        or best[3]["mixed_script_ratio"] >= 0.02
        or best[3]["latin_only_ratio"] >= 0.08
    )

    # Do not pay for extra inference on clean output. If the result looks like
    # Latin/Cyrillic glyph confusion, retry with contrast-adaptive and dot-close
    # views while keeping the exact same bounded dimensions.
    if engine is not None and needs_retry:
        try:
            for variant_name, variant_pixels in _ocr_preprocessing_variants(pixels):
                try:
                    result, _elapsed = engine(variant_pixels)
                    text, blocks = _rapid_result_to_blocks(result, width, height)
                    if text:
                        candidates.append((
                            f"RapidOCR PP-OCRv5 · {variant_name}",
                            text, blocks, _ocr_quality(text, blocks)
                        ))
                except Exception as exc:
                    logger.debug("OCR preprocessing variant %s failed: %s", variant_name, exc)
        except Exception as exc:
            logger.debug("Could not build dot-matrix OCR variants: %s", exc)

    best = max(candidates, key=lambda item: item[3]["score"], default=None)
    needs_retry = (
        best is None
        or best[3]["confidence"] < 0.90
        or best[3]["mixed_script_ratio"] >= 0.02
        or best[3]["latin_only_ratio"] >= 0.08
    )
    if engine is not None and needs_retry:
        try:
            merged_text, merged_blocks = _rapid_recognize_merged_fragments(
                engine, pixels, (best[2] if best else []), width, height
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
    needs_tesseract = (
        best is None
        or best[3]["confidence"] < 0.90
        or best[3]["mixed_script_ratio"] >= 0.02
        or best[3]["latin_only_ratio"] >= 0.08
    )
    tesseract_error = ""
    if needs_tesseract:
        try:
            import pytesseract
            if module_registry.is_enabled("tesseract"):
                configured = module_registry.state.get("paths", {}).get("tesseract")
                if configured and Path(configured).is_file():
                    pytesseract.pytesseract.tesseract_cmd = configured
                elif settings.tesseract_cmd and Path(settings.tesseract_cmd).is_file():
                    pytesseract.pytesseract.tesseract_cmd = settings.tesseract_cmd
                else:
                    binary = module_registry.binary_path("tesseract", "tesseract")
                    if not binary or not Path(binary).is_file():
                        raise RuntimeError("Не найден исполняемый файл Tesseract.")
                    pytesseract.pytesseract.tesseract_cmd = binary

                for psm in (6, 11):
                    try:
                        text, blocks = _tesseract_result(
                            pixels, width, height, f"--oem 1 --psm {psm}"
                        )
                        if text:
                            candidates.append((
                                f"Tesseract rus+eng · PSM {psm}",
                                text, blocks, _ocr_quality(text, blocks)
                            ))
                    except Exception as exc:
                        tesseract_error = str(exc)
            else:
                tesseract_error = "Модуль Tesseract отключён."
        except Exception as exc:
            tesseract_error = str(exc)

    best = max(candidates, key=lambda item: item[3]["score"], default=None)
    if best is None:
        details = "; ".join(part for part in (rapid_error, tesseract_error) if part)
        return "", "unavailable", (
            "Не удалось получить текст ни одним доступным OCR-движком. " + details
        )[:1200], []

    label, text, blocks, quality = best
    warning = ""
    if (quality["confidence"] < 0.90 or quality["mixed_script_ratio"] >= 0.02
            or quality["latin_only_ratio"] >= 0.08):
        warning = (
            f" Предупреждение: результат сомнительный "
            f"(уверенность {quality['confidence']:.2f}, "
            f"смешанных алфавитов {quality['mixed_script_ratio']:.0%}, "
            f"латиницы внутри кириллического текста {quality['latin_only_ratio']:.0%}); "
            "проверьте исходник или установите Tesseract."
        )
    return (
        normalize_ocr_text(text),
        "completed",
        f"{label}; quality={quality['score']:.3f}.{warning}",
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
