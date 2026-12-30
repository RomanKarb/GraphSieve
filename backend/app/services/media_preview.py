# SPDX-License-Identifier: GPL-3.0-only
"""Memory-bounded previews for camera RAW and ordinary raster images."""
from __future__ import annotations

from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

from app.core.config import settings, resolve_data_path

RAW_EXT = {
    ".cr2", ".cr3", ".nef", ".arw", ".dng", ".orf", ".rw2", ".raf", ".pef", ".srw",
}


def _resampling():
    return getattr(Image, "Resampling", Image).LANCZOS


def open_media_image(path: str | Path) -> Image.Image:
    """Return a detached, orientation-corrected PIL image.

    RAW files use LibRaw's embedded JPEG first (no full sensor development), then
    a half-size postprocess. Ordinary images continue through Pillow/HEIF.
    """
    source = Path(path)
    if source.suffix.lower() in RAW_EXT:
        try:
            import rawpy
            with rawpy.imread(str(source)) as raw:
                try:
                    thumb = raw.extract_thumb()
                    if thumb.format == rawpy.ThumbFormat.JPEG:
                        image = Image.open(BytesIO(thumb.data))
                    else:
                        image = Image.fromarray(thumb.data)
                    image.load()
                    return ImageOps.exif_transpose(image).convert("RGB")
                except Exception:
                    developed = raw.postprocess(
                        use_camera_wb=True, half_size=True, no_auto_bright=True,
                        output_bps=8,
                    )
                    return Image.fromarray(developed).convert("RGB")
        except ImportError as exc:
            # Some DNG/TIFF variants can still be opened by Pillow below.
            raw_error = exc
        except Exception as exc:
            raw_error = exc
        try:
            with Image.open(source) as image:
                image.load()
                return ImageOps.exif_transpose(image).convert("RGB")
        except Exception as image_error:
            raise RuntimeError(
                f"Не удалось декодировать RAW {source.name}. Установи модуль rawpy "
                f"(LibRaw). RAW-декодер: {raw_error}; Pillow: {image_error}"
            ) from image_error

    try:
        from pillow_heif import register_heif_opener
        register_heif_opener()
    except Exception:
        pass
    with Image.open(source) as image:
        image.load()
        return ImageOps.exif_transpose(image).convert("RGB")


def _save_compact(image: Image.Image, target_base: Path, max_side: int, quality: int) -> str:
    target_base.parent.mkdir(parents=True, exist_ok=True)
    image = image.copy()
    image.thumbnail((max_side, max_side), _resampling())
    if image.mode != "RGB":
        image = image.convert("RGB")
    # Keep the 360px gallery target while preferring a 35 KiB upper bound.
    # Highly textured/noisy photos are progressively compressed; simple images
    # can naturally be smaller than 15 KiB without introducing artificial data.
    webp_path = target_base.with_suffix(".webp")
    try:
        for selected_quality in (quality, 66, 60, 54, 48, 42):
            image.save(webp_path, "WEBP", quality=selected_quality, method=4)
            if webp_path.stat().st_size <= 35 * 1024:
                break
        return webp_path.name
    except Exception:
        # Pillow builds without WebP support retain the same strict pixel bound.
        jpeg_path = target_base.with_suffix(".jpg")
        for selected_quality in (quality, 66, 60, 54, 48, 42):
            image.save(jpeg_path, "JPEG", quality=selected_quality, optimize=True, progressive=True)
            if jpeg_path.stat().st_size <= 35 * 1024:
                break
        return jpeg_path.name


def create_media_thumbnail(path: str | Path, media_id: int, max_side: int = 360, quality: int = 72) -> str:
    """Create the gallery-sized compact WebP/JPEG thumbnail."""
    image = open_media_image(path)
    target = resolve_data_path(settings.data_dir) / "thumbnails" / str(media_id)
    return _save_compact(image, target, max_side=max_side, quality=quality)


def create_analysis_preview(path: str | Path, media_id: int, max_side: int = 768) -> str:
    """Create a small cached JPEG input for OCR, face detection and Vision."""
    image = open_media_image(path)
    target = resolve_data_path(settings.data_dir) / "analysis_previews" / f"{media_id}.jpg"
    target.parent.mkdir(parents=True, exist_ok=True)
    image.thumbnail((max_side, max_side), _resampling())
    image.save(target, "JPEG", quality=82, optimize=True, progressive=True)
    return str(target)


def save_cover_thumbnail(data: bytes, media_id: int, max_side: int = 360, quality: int = 72) -> str:
    """Decode bounded embedded album artwork and store it as a compact thumbnail."""
    with Image.open(BytesIO(data)) as image:
        image.load()
        target = resolve_data_path(settings.data_dir) / "thumbnails" / str(media_id)
        return _save_compact(image, target, max_side=max_side, quality=quality)
