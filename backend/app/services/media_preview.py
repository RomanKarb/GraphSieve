# SPDX-License-Identifier: GPL-3.0-only
"""Bounded in-memory image decoding for thumbnails and every AI image consumer."""
from __future__ import annotations

from io import BytesIO
from pathlib import Path
import math

from PIL import Image, ImageOps

from app.core.config import settings, resolve_data_path

RAW_EXT = {
    ".cr2", ".cr3", ".nef", ".arw", ".dng", ".orf", ".rw2", ".raf", ".pef", ".srw",
}
AI_IMAGE_SIZES = (768, 1024, 1280)
# OCR is explicitly tiered. Every image first uses the small screening raster;
# only probable documents are decoded into the balanced/maximum profiles.
OCR_FAST_MAX_SIDE = 1280
OCR_FAST_MAX_PIXELS = 1_638_400
OCR_BALANCED_MAX_SIDE = 3072
OCR_BALANCED_NARROW_MAX_SIDE = 4096
OCR_BALANCED_MAX_PIXELS = 6_000_000
OCR_MAX_SIDE = 4096
OCR_NARROW_MAX_SIDE = 4608
OCR_MAX_PIXELS = 8_000_000
FACE_MAX_SIDE = 2048
FACE_NARROW_MAX_SIDE = 2560
FACE_MAX_PIXELS = 4_000_000


def _resampling():
    return getattr(Image, "Resampling", Image).LANCZOS


def _vision_max_side() -> int:
    try:
        selected = int(getattr(settings, "vision_image_size", 1024))
    except (TypeError, ValueError):
        selected = 1024
    return selected if selected in AI_IMAGE_SIZES else 1024


def image_profile_limits(profile: str = "vision") -> tuple[int, int, int]:
    """Return (long-edge pixels, total pixels, in-memory JPEG quality)."""
    if profile == "ocr_fast":
        return OCR_FAST_MAX_SIDE, OCR_FAST_MAX_PIXELS, 90
    if profile == "ocr_balanced":
        return OCR_BALANCED_MAX_SIDE, OCR_BALANCED_MAX_PIXELS, 94
    if profile in {"ocr", "ocr_max"}:
        return OCR_MAX_SIDE, OCR_MAX_PIXELS, 95
    if profile == "faces":
        return FACE_MAX_SIDE, FACE_MAX_PIXELS, 92
    if profile in {"vision", "siglip", "nudenet"}:
        side = _vision_max_side()
        return side, side * side, 90
    if profile == "lightbox":
        return FACE_MAX_SIDE, FACE_MAX_PIXELS, 92
    if profile in {"thumbnail", "gallery"}:
        return 640, 640 * 640, 82
    raise ValueError(f"Неизвестный профиль изображения: {profile}")



def should_collect_image_garbage(path: str | Path) -> bool:
    """Avoid full GC on ordinary images; use it for RAW, >15 MiB or 4K+ sources."""
    source = Path(path)
    if source.suffix.lower() in RAW_EXT:
        return True
    try:
        if source.stat().st_size > 15 * 1024 * 1024:
            return True
        # Reading the header only avoids decoding another full-resolution image.
        with Image.open(source) as image:
            width, height = image.size
        return max(width, height) >= 3840 or width * height >= 8_000_000
    except Exception:
        return False


def limit_image(image: Image.Image, profile: str = "vision") -> Image.Image:
    """Return a detached RGB image under both the profile's edge and pixel caps.

    Images are only reduced, never enlarged. OCR receives an 8 MP / 4608 px
    budget so long tickets retain their original glyph sampling; face and
    vision consumers keep their stricter independent limits.
    """
    max_side, max_pixels, _quality = image_profile_limits(profile)
    oriented = ImageOps.exif_transpose(image)
    width, height = oriented.size
    if width <= 0 or height <= 0:
        raise ValueError("Исходное изображение имеет нулевой размер.")
    edge_limit = max_side
    if profile == "ocr_balanced" and max(width, height) / max(1, min(width, height)) > 2.5:
        edge_limit = OCR_BALANCED_NARROW_MAX_SIDE
    elif profile in {"ocr", "ocr_max"} and max(width, height) / max(1, min(width, height)) > 2.5:
        edge_limit = OCR_NARROW_MAX_SIDE
    elif profile == "faces" and max(width, height) / max(1, min(width, height)) > 2.5:
        edge_limit = FACE_NARROW_MAX_SIDE
    scale = min(
        1.0,
        edge_limit / max(width, height),
        math.sqrt(max_pixels / float(width * height)),
    )
    if scale < 1.0:
        target = (max(1, int(width * scale)), max(1, int(height * scale)))
        oriented.thumbnail(target, _resampling())
    # convert() detaches the image from the original decoder/file handle.
    return oriented.convert("RGB")


def _decode_source(path: Path, profile: str = "vision") -> Image.Image:
    """Decode a source without ever trusting a RAW file's tiny embedded JPEG."""
    if path.suffix.lower() in RAW_EXT:
        try:
            import rawpy
            with rawpy.imread(str(path)) as raw:
                # Develop sensor data rather than using the camera's embedded
                # low-resolution JPEG preview; half_size bounds LibRaw's RAM use.
                developed = raw.postprocess(
                    use_camera_wb=True, half_size=True, no_auto_bright=True,
                    output_bps=8,
                )
            return Image.fromarray(developed).convert("RGB")
        except Exception as exc:
            raise RuntimeError(
                f"Не удалось проявить RAW {path.name}. Установи/проверь rawpy (LibRaw): {exc}"
            ) from exc


    try:
        from pillow_heif import register_heif_opener
        register_heif_opener()
    except Exception:
        pass
    with Image.open(path) as source:
        # JPEG draft asks the decoder to reduce its working raster before load().
        # Other Pillow formats ignore draft and are bounded immediately afterwards.
        try:
            max_side, _max_pixels, _quality = image_profile_limits(profile)
            if profile == "ocr_balanced" and max(source.size) / max(1, min(source.size)) > 2.5:
                max_side = OCR_BALANCED_NARROW_MAX_SIDE
            elif profile in {"ocr", "ocr_max"} and max(source.size) / max(1, min(source.size)) > 2.5:
                max_side = OCR_NARROW_MAX_SIDE
            elif profile == "faces" and max(source.size) / max(1, min(source.size)) > 2.5:
                max_side = FACE_NARROW_MAX_SIDE
            # JPEG draft only supports coarse 1/2, 1/4 and 1/8 decoder scales.
            # For normal document scans it can throw away 25-50% of the useful
            # glyph pixels before the precise bounded LANCZOS resize below.
            # Decode OCR sources up to 16 MP at native resolution; this is still
            # a bounded ~48 MiB RGB raster at the threshold. Keep draft for huge
            # camera images to avoid an unbounded full-resolution allocation.
            source_pixels = int(source.width) * int(source.height)
            if not profile.startswith("ocr") or source_pixels > 16_000_000:
                source.draft("RGB", (max_side, max_side))
        except Exception:
            pass
        source.load()
        return ImageOps.exif_transpose(source).convert("RGB")


def open_media_image(path: str | Path, profile: str = "vision") -> Image.Image:
    """Decode an original/RAW and return its bounded, detached in-memory raster."""
    source = Path(path)
    image = _decode_source(source, profile)
    return limit_image(image, profile)


def prepare_media_image_bytes(path: str | Path, profile: str = "vision") -> bytes:
    """Encode a bounded original/RAW render as an in-memory JPEG; no temp files."""
    image = open_media_image(path, profile)
    _max_side, _max_pixels, quality = image_profile_limits(profile)
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=quality, optimize=True, progressive=False)
    payload = buffer.getvalue()
    buffer.close()
    del image
    return payload


def _save_compact(image: Image.Image, target_base: Path, max_side: int = 640, quality: int = 82) -> str:
    target_base.parent.mkdir(parents=True, exist_ok=True)
    image = limit_image(image, "thumbnail")
    if max_side > 0:
        image.thumbnail((max_side, max_side), _resampling())
    webp_path = target_base.with_suffix(".webp")
    try:
        image.save(webp_path, "WEBP", quality=quality, method=5)
        return webp_path.name
    except Exception:
        jpeg_path = target_base.with_suffix(".jpg")
        image.save(jpeg_path, "JPEG", quality=quality, optimize=True, progressive=False)
        return jpeg_path.name


def create_media_thumbnail(path: str | Path, media_id: int, max_side: int = 640, quality: int = 82) -> str:
    """Create a compact 640px WebP gallery thumbnail from the original/RAW."""
    image = open_media_image(path, "thumbnail")
    if max_side > 0:
        image.thumbnail((max_side, max_side), _resampling())
    target = resolve_data_path(settings.data_dir) / "thumbnails" / str(media_id)
    try:
        return _save_compact(image, target, max_side=max_side, quality=quality)
    finally:
        del image



def create_media_thumbnail_from_bytes(data: bytes, media_id: int) -> str:
    """Create a 640px WebP thumbnail from an in-memory image payload."""
    with Image.open(BytesIO(data)) as source:
        image = limit_image(source, "thumbnail")
    target = resolve_data_path(settings.data_dir) / "thumbnails" / str(media_id)
    try:
        return _save_compact(image, target, max_side=640, quality=82)
    finally:
        del image


def create_video_thumbnail(path: str | Path, media_id: int, frame_time: float = 0.2) -> str:
    """Extract one 640px video poster to an FFmpeg pipe; do not create a temp JPEG."""
    import subprocess
    from app.services.modules import module_registry

    ffmpeg = module_registry.binary_path("ffmpeg", "ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg не установлен: невозможно создать постер видео.")
    command = [
        str(ffmpeg), "-hide_banner", "-loglevel", "error", "-ss", str(max(0.0, frame_time)),
        "-i", str(path), "-frames:v", "1", "-an",
        "-vf", "scale=640:640:force_original_aspect_ratio=decrease",
        "-q:v", "3", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
    ]
    completed = subprocess.run(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=90, check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if completed.returncode != 0 or not completed.stdout:
        detail = completed.stderr.decode("utf-8", errors="replace")[-1200:]
        raise RuntimeError(f"FFmpeg не смог извлечь кадр видео: {detail or 'пустой JPEG-поток'}")
    return create_media_thumbnail_from_bytes(completed.stdout, media_id)


def save_cover_thumbnail(data: bytes, media_id: int, max_side: int = 640, quality: int = 82) -> str:
    """Decode bounded embedded album artwork and store it as a compact thumbnail."""
    with Image.open(BytesIO(data)) as source:
        image = limit_image(source, "thumbnail")
    target = resolve_data_path(settings.data_dir) / "thumbnails" / str(media_id)
    try:
        return _save_compact(image, target, max_side=max_side, quality=quality)
    finally:
        del image
