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

def _parse_date(value):
    if not value:
        return None
    value = str(value).replace('Z', '+00:00')
    for fmt in ('%Y:%m:%d %H:%M:%S', '%Y-%m-%d %H:%M:%S'):
        try: return datetime.strptime(value[:19], fmt)
        except Exception: pass
    try: return datetime.fromisoformat(value).replace(tzinfo=None)
    except Exception: return None

def extract_image_metadata(path: str):
    result = {'taken_at': None, 'date_source': 'unknown', 'width': 0, 'height': 0, 'gps_lat': None, 'gps_lon': None}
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

def extract_video_metadata(path: str):
    result = {'taken_at': None, 'date_source': 'unknown', 'duration': 0.0, 'width': 0, 'height': 0}
    try:
        from app.services.modules import module_registry
        p = subprocess.run([module_registry.binary_path('ffprobe','ffprobe'),'-v','error','-show_entries','format=duration:format_tags=creation_time:stream=width,height:stream_tags=creation_time','-of','json',path],capture_output=True,text=True,timeout=30)
        if p.returncode == 0:
            data = json.loads(p.stdout or '{}')
            fmt = data.get('format', {})
            result['duration'] = float(fmt.get('duration') or 0)
            streams = data.get('streams') or []
            for s in streams:
                if s.get('width') and s.get('height'):
                    result['width'], result['height'] = int(s['width']), int(s['height'])
                    break
            tags = fmt.get('tags') or {}
            if not tags:
                for s in streams:
                    tags = s.get('tags') or {}
                    if tags.get('creation_time'): break
            dt = _parse_date(tags.get('creation_time'))
            if dt:
                result['taken_at'] = dt
                result['date_source'] = 'video_creation_time'
    except Exception: pass
    return result

def extract_metadata(path: str, media_id: int | None = None):
    ext = Path(path).suffix.lower()
    if ext in IMAGE_EXT: return extract_image_metadata(path)
    if ext in VIDEO_EXT: return extract_video_metadata(path)
    if ext in AUDIO_EXT:
        from app.services.audio_analysis import extract_audio_metadata
        return extract_audio_metadata(path, media_id=media_id)
    return {'taken_at': None, 'date_source': 'unknown', 'duration': 0.0, 'width': 0, 'height': 0}
