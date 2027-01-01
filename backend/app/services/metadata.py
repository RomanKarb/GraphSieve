# SPDX-License-Identifier: GPL-3.0-only
from datetime import datetime
from pathlib import Path
import json, subprocess

# Register HEIC/HEIF support when the optional Windows-friendly decoder is installed.
try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
except Exception:
    pass

RAW_EXT = {'.cr2','.cr3','.nef','.arw','.dng','.orf','.rw2','.raf','.pef','.srw'}
IMAGE_EXT = {'.jpg','.jpeg','.png','.webp','.bmp','.gif','.tif','.tiff','.heic'} | RAW_EXT
VIDEO_EXT = {'.mp4','.mov','.mkv','.avi','.webm','.m4v','.3gp','.mts','.m2ts'}
AUDIO_EXT = {'.mp3','.wav','.flac','.ogg','.opus','.m4a','.aac','.wma','.aiff'}

def media_type_for_extension(extension: str) -> str | None:
    """Return the canonical GraphSieve media type for an allow-listed extension."""
    suffix = str(extension or "").strip().lower()
    if not suffix.startswith("."):
        suffix = "." + suffix if suffix else ""
    if suffix in IMAGE_EXT:
        return "image"
    if suffix in VIDEO_EXT:
        return "video"
    if suffix in AUDIO_EXT:
        return "audio"
    return None


def _parse_date(value):
    if not value:
        return None
    value = str(value).replace('Z', '+00:00')
    for fmt in ('%Y:%m:%d %H:%M:%S', '%Y-%m-%d %H:%M:%S'):
        try: return datetime.strptime(value[:19], fmt)
        except Exception: pass
    try: return datetime.fromisoformat(value).replace(tzinfo=None)
    except Exception: return None


def _metadata_primitive(value, depth=0):
    """Convert Pillow/EXIF values to bounded JSON-safe primitives."""
    if depth >= 5:
        return str(value)[:500]
    if value is None or isinstance(value, (str, bool, int)):
        return value[:1200] if isinstance(value, str) else value
    if isinstance(value, float):
        return value if value == value and abs(value) != float("inf") else None
    if isinstance(value, (bytes, bytearray)):
        return bytes(value[:1200]).decode("utf-8", errors="replace")
    if isinstance(value, dict):
        return {
            str(key)[:120]: _metadata_primitive(item, depth + 1)
            for key, item in list(value.items())[:80]
        }
    if isinstance(value, (list, tuple)):
        return [_metadata_primitive(item, depth + 1) for item in list(value)[:80]]
    try:
        # Pillow IFDRational and related numeric wrappers expose numerator/denominator.
        numerator = getattr(value, "numerator", None)
        denominator = getattr(value, "denominator", None)
        if numerator is not None and denominator:
            result = float(numerator) / float(denominator)
            return result if result == result and abs(result) != float("inf") else None
    except Exception:
        pass
    return str(value)[:500]


def _exif_snapshot(exif):
    """Capture named IFD0, EXIF, GPS and interoperability tags from Pillow."""
    if not exif:
        return {}
    from PIL.ExifTags import TAGS, GPSTAGS

    result = {"ifd0": {}}
    try:
        for tag_id, value in list(exif.items())[:160]:
            name = TAGS.get(tag_id, str(tag_id))
            result["ifd0"][str(name)] = _metadata_primitive(value)
    except Exception:
        pass

    for ifd_id, label, name_map in (
        (34665, "exif_ifd", TAGS),
        (34853, "gps_ifd", GPSTAGS),
        (40965, "interoperability_ifd", TAGS),
    ):
        try:
            ifd = exif.get_ifd(ifd_id) if hasattr(exif, "get_ifd") else {}
            if isinstance(ifd, dict) and ifd:
                result[label] = {
                    str(name_map.get(tag_id, tag_id)): _metadata_primitive(value)
                    for tag_id, value in list(ifd.items())[:120]
                }
        except Exception:
            continue
    return result


def extract_image_metadata(path: str):
    result = {
        'taken_at': None, 'date_source': 'unknown', 'width': 0, 'height': 0,
        'gps_lat': None, 'gps_lon': None, 'source_metadata': {},
    }
    if Path(path).suffix.lower() in RAW_EXT:
        try:
            import rawpy
            with rawpy.imread(path) as raw:
                result['width'] = int(raw.sizes.width)
                result['height'] = int(raw.sizes.height)
                raw_orientation = 1
                try:
                    from io import BytesIO
                    from PIL import Image, ImageOps
                    thumb = raw.extract_thumb()
                    if thumb.format == rawpy.ThumbFormat.JPEG:
                        with Image.open(BytesIO(thumb.data)) as preview:
                            exif = preview.getexif()
                            result["source_metadata"] = {"raw_embedded_exif": _exif_snapshot(exif)}
                            raw_orientation = int(exif.get(274) or 1)
                            raw_date = exif.get(36867) or exif.get(306)
                            if raw_date:
                                result['taken_at'] = _parse_date(raw_date)
                                result['date_source'] = 'raw_embedded_exif'
                            oriented_preview = ImageOps.exif_transpose(preview)
                            try:
                                if raw_orientation in (5, 6, 7, 8):
                                    result['width'], result['height'] = result['height'], result['width']
                            finally:
                                if oriented_preview is not preview:
                                    oriented_preview.close()
                except Exception:
                    pass
                if raw_orientation not in (5, 6, 7, 8) and int(getattr(raw.sizes, 'flip', 0) or 0) in (5, 6, 7, 8):
                    result['width'], result['height'] = result['height'], result['width']
            return result
        except Exception:
            pass
    try:
        from PIL import Image, ImageOps
        with Image.open(path) as im:
            exif = im.getexif()
            result["source_metadata"] = {"exif": _exif_snapshot(exif)}
            oriented = ImageOps.exif_transpose(im)
            try:
                result['width'], result['height'] = oriented.size
            finally:
                if oriented is not im:
                    oriented.close()
            raw = exif.get(36867) or exif.get(306)
            if raw:
                result['taken_at'] = _parse_date(raw)
                result['date_source'] = 'exif' if exif.get(36867) else 'exif_datetime'
            gps = exif.get_ifd(34853) if hasattr(exif, 'get_ifd') else {}
            if gps:
                def deg(v): return float(v[0]) + float(v[1])/60 + float(v[2])/3600
                lat, lon = gps.get(2), gps.get(4)
                if lat and lon:
                    result['gps_lat'] = deg(lat) * (-1 if gps.get(1) == 'S' else 1)
                    result['gps_lon'] = deg(lon) * (-1 if gps.get(3) == 'W' else 1)
    except Exception: pass
    return result

def _rotation_degrees(stream: dict) -> tuple[float, str]:
    """Read the display-matrix rotation, falling back to the legacy rotate tag."""
    side_data = stream.get("side_data_list") or []
    for item in side_data:
        if not isinstance(item, dict) or item.get("rotation") is None:
            continue
        try:
            return float(item["rotation"]), str(item.get("side_data_type") or "display_matrix")
        except (TypeError, ValueError, OverflowError):
            continue

    tags = stream.get("tags") or {}
    for key, value in tags.items():
        if str(key).casefold() == "rotate" and value is not None:
            try:
                return float(value), "stream_tag"
            except (TypeError, ValueError, OverflowError):
                break
    return 0.0, "none"


def _normalize_video_rotation(rotation: float) -> int:
    """Snap FFprobe's signed angle to a canonical clockwise quarter-turn."""
    return (int(round(float(rotation) / 90.0)) * 90) % 360


def extract_video_metadata(path: str):
    result = {
        'taken_at': None, 'date_source': 'unknown', 'duration': 0.0,
        'width': 0, 'height': 0, 'display_width': 0, 'display_height': 0,
        'coded_width': 0, 'coded_height': 0, 'rotation': 0,
        'rotation_degrees': 0.0, 'rotation_source': 'none',
        'source_metadata': {},
    }
    try:
        from app.services.modules import module_registry
        p = subprocess.run(
            [
                module_registry.binary_path('ffprobe', 'ffprobe'),
                '-v', 'error',
                '-show_entries',
                'format=duration,bit_rate:format_tags=creation_time:'
                'stream=codec_type,codec_name,width,height,duration:'
                'stream_tags=rotate:stream_side_data=side_data_type,rotation:'
                'stream_disposition=attached_pic',
                '-of', 'json', path,
            ],
            capture_output=True, text=True, timeout=30,
        )
        if p.returncode == 0:
            data = json.loads(p.stdout or '{}')
            fmt = data.get('format') or {}
            streams = data.get('streams') or []
            source_metadata = {
                "format": {
                    "duration": fmt.get("duration"),
                    "bit_rate": fmt.get("bit_rate"),
                    "tags": _metadata_primitive(fmt.get("tags") or {}),
                },
                "streams": [
                    {
                        "codec_type": stream.get("codec_type"),
                        "codec_name": stream.get("codec_name"),
                        "width": stream.get("width"),
                        "height": stream.get("height"),
                        "duration": stream.get("duration"),
                        "tags": _metadata_primitive(stream.get("tags") or {}),
                        "side_data_list": _metadata_primitive(stream.get("side_data_list") or []),
                        "disposition": _metadata_primitive(stream.get("disposition") or {}),
                    }
                    for stream in streams[:16] if isinstance(stream, dict)
                ],
            }
            result["source_metadata"] = source_metadata
            try:
                result['duration'] = float(fmt.get('duration') or 0)
            except (TypeError, ValueError, OverflowError):
                result['duration'] = 0.0

            for stream in streams:
                if not isinstance(stream, dict) or stream.get('codec_type') != 'video':
                    continue
                if bool((stream.get("disposition") or {}).get("attached_pic")):
                    continue
                try:
                    coded_width = int(stream.get('width') or 0)
                    coded_height = int(stream.get('height') or 0)
                    if coded_width <= 0 or coded_height <= 0:
                        continue

                    raw_rotation, rotation_source = _rotation_degrees(stream)
                    normalized_rotation = _normalize_video_rotation(raw_rotation)
                    display_width, display_height = coded_width, coded_height
                    if normalized_rotation in (90, 270):
                        display_width, display_height = coded_height, coded_width

                    result.update({
                        # width/height remain the backwards-compatible, displayed geometry.
                        'width': display_width,
                        'height': display_height,
                        'display_width': display_width,
                        'display_height': display_height,
                        'coded_width': coded_width,
                        'coded_height': coded_height,
                        'rotation': normalized_rotation,
                        'rotation_degrees': raw_rotation,
                        'rotation_source': rotation_source,
                    })
                    break
                except (TypeError, ValueError, OverflowError):
                    continue

            tags = fmt.get('tags') or {}
            if not tags:
                for stream in streams:
                    tags = stream.get('tags') or {}
                    if tags.get('creation_time'):
                        break
            dt = _parse_date(tags.get('creation_time'))
            if dt:
                result['taken_at'] = dt
                result['date_source'] = 'video_creation_time'
    except Exception:
        pass
    return result

def extract_metadata(path: str, media_id: int | None = None):
    ext = Path(path).suffix.lower()
    if ext in IMAGE_EXT: return extract_image_metadata(path)
    if ext in VIDEO_EXT: return extract_video_metadata(path)
    if ext in AUDIO_EXT:
        from app.services.audio_analysis import extract_audio_metadata
        return extract_audio_metadata(path, media_id=media_id)
    return {'taken_at': None, 'date_source': 'unknown', 'duration': 0.0, 'width': 0, 'height': 0}
