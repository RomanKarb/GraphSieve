# SPDX-License-Identifier: GPL-3.0-only
"""Metadata adapters for image, RAW, video and audio files."""
from datetime import datetime
from pathlib import Path
import json
import subprocess

try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
except Exception:
    pass

RAW_EXT = {'.cr2', '.cr3', '.nef', '.arw', '.dng', '.orf', '.rw2', '.raf', '.pef', '.srw'}
IMAGE_EXT = {'.jpg', '.jpeg', '.png', '.webp', '.bmp', '.gif', '.tif', '.tiff', '.heic'} | RAW_EXT
VIDEO_EXT = {'.mp4', '.mov', '.mkv', '.avi', '.webm', '.m4v', '.3gp', '.mts', '.m2ts'}
AUDIO_EXT = {'.mp3', '.wav', '.flac', '.ogg', '.opus', '.m4a', '.aac', '.wma', '.aiff', '.aif'}

def media_type_for_extension(extension: str) -> str:
    ext = str(extension or '').lower()
    if ext in VIDEO_EXT:
        return 'video'
    if ext in AUDIO_EXT:
        return 'audio'
    if ext in IMAGE_EXT:
        return 'image'
    return 'unknown'

def _parse_date(value):
    if not value:
        return None
    value = str(value).replace('Z', '+00:00')
    for fmt in ('%Y:%m:%d %H:%M:%S', '%Y-%m-%d %H:%M:%S'):
        try:
            return datetime.strptime(value[:19], fmt)
        except Exception:
            pass
    try:
        return datetime.fromisoformat(value).replace(tzinfo=None)
    except Exception:
        return None

def extract_image_metadata(path: str):
    result = {'taken_at': None, 'date_source': 'unknown', 'width': 0, 'height': 0,
              'gps_lat': None, 'gps_lon': None, 'is_raw': Path(path).suffix.lower() in RAW_EXT}
    try:
        from PIL import Image, ImageOps
        if result['is_raw']:
            from app.services.advanced_media import open_media_image
            image = open_media_image(path)
        else:
            image = Image.open(path)
        with image as im:
            im = ImageOps.exif_transpose(im)
            result['width'], result['height'] = im.size
            exif = im.getexif()
            raw = exif.get(36867) or exif.get(306)
            if raw:
                result['taken_at'] = _parse_date(raw)
                result['date_source'] = 'exif' if exif.get(36867) else 'exif_datetime'
            gps = exif.get_ifd(34853) if hasattr(exif, 'get_ifd') else {}
            if gps:
                def deg(v):
                    return float(v[0]) + float(v[1]) / 60 + float(v[2]) / 3600
                lat, lon = gps.get(2), gps.get(4)
                if lat and lon:
                    result['gps_lat'] = deg(lat) * (-1 if gps.get(1) == 'S' else 1)
                    result['gps_lon'] = deg(lon) * (-1 if gps.get(3) == 'W' else 1)
    except Exception:
        pass
    return result

def extract_video_metadata(path: str):
    result = {'taken_at': None, 'date_source': 'unknown', 'duration': 0.0, 'width': 0, 'height': 0}
    try:
        from app.services.modules import module_registry
        p = subprocess.run([module_registry.binary_path('ffprobe', 'ffprobe'), '-v', 'error',
            '-show_entries', 'format=duration:format_tags=creation_time:stream=width,height:stream_tags=creation_time',
            '-of', 'json', path], capture_output=True, text=True, timeout=30)
        if p.returncode == 0:
            data = json.loads(p.stdout or '{}')
            fmt = data.get('format', {})
            result['duration'] = float(fmt.get('duration') or 0)
            streams = data.get('streams') or []
            for stream in streams:
                if stream.get('width') and stream.get('height'):
                    result['width'], result['height'] = int(stream['width']), int(stream['height'])
                    break
            tags = fmt.get('tags') or {}
            if not tags:
                for stream in streams:
                    tags = stream.get('tags') or {}
                    if tags.get('creation_time'):
                        break
            taken = _parse_date(tags.get('creation_time'))
            if taken:
                result['taken_at'] = taken
                result['date_source'] = 'video_creation_time'
    except Exception:
        pass
    return result

def extract_metadata(path: str):
    ext = Path(path).suffix.lower()
    if ext in IMAGE_EXT:
        return extract_image_metadata(path)
    if ext in VIDEO_EXT:
        return extract_video_metadata(path)
    if ext in AUDIO_EXT:
        from app.services.audio_analysis import extract_audio_metadata
        audio = extract_audio_metadata(path)
        return {'taken_at': None, 'date_source': 'unknown', 'duration': audio.get('duration', 0.0),
                'width': 0, 'height': 0, 'is_raw': False, 'audio': audio}
    return {'taken_at': None, 'date_source': 'unknown', 'duration': 0.0,
            'width': 0, 'height': 0, 'is_raw': False}
