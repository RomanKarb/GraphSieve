# SPDX-License-Identifier: GPL-3.0-only
"""Optional, local-only media intelligence adapters. All heavyweight dependencies are lazy."""
from __future__ import annotations
from pathlib import Path
from typing import Any
import threading
from app.services.modules import module_registry

_NUDE_LOCK=threading.RLock()
_NUDE_DETECTOR=None

def open_media_image(path: str):
    """Open a normal or RAW photo without forcing a full-resolution RAW decode when a JPEG preview exists."""
    from io import BytesIO
    from PIL import Image
    from app.services.metadata import RAW_EXT
    source = Path(path)
    if source.suffix.lower() not in RAW_EXT:
        return Image.open(source)
    try:
        import rawpy
    except Exception as exc:
        raise RuntimeError("Для RAW-файла нужен необязательный модуль rawpy (LibRaw). Установи его в Настройки → Модули.") from exc
    with rawpy.imread(str(source)) as raw:
        try:
            thumb = raw.extract_thumb()
            if thumb.format == rawpy.ThumbFormat.JPEG:
                with Image.open(BytesIO(thumb.data)) as image:
                    return image.copy()
            if thumb.format == rawpy.ThumbFormat.BITMAP:
                return Image.fromarray(thumb.data)
        except (rawpy.LibRawNoThumbnailError, AttributeError, ValueError):
            pass
        # Half-size demosaic is only used when the camera did not embed a JPEG preview.
        import numpy as np
        return Image.fromarray(raw.postprocess(half_size=True, use_camera_wb=True, output_bps=8).astype(np.uint8))


def save_compact_preview(path: str, output_path: str | Path, *, max_side: int = 768, quality: int = 76) -> str:
    """Create a bounded WebP preview for all downstream image models and OCR."""
    from PIL import ImageOps
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open_media_image(path) as source:
        image = ImageOps.exif_transpose(source)
        image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        if image.mode not in ("RGB", "L"):
            image = image.convert("RGB")
        image.save(target, "WEBP", quality=quality, method=4)
    return str(target)



def perceptual_hash(path: str) -> str | None:
    try:
        import imagehash
        from PIL import Image, ImageOps
        with Image.open(path) as im:
            return str(imagehash.phash(ImageOps.exif_transpose(im).convert('RGB')))
    except Exception:
        return None


def detect_nudity(path: str, threshold: float = .72) -> dict[str, Any]:
    """NudeNet body-region detector. It returns evidence, not an automatic legal/adult verdict."""
    global _NUDE_DETECTOR
    try:
        if not module_registry.is_enabled('nudenet'):
            return {'available': False, 'detections': [], 'confidence': 0.0, 'flagged': False, 'error': 'NudeNet отключён или не установлен.'}
        from nudenet import NudeDetector
        with _NUDE_LOCK:
            if _NUDE_DETECTOR is None:
                _NUDE_DETECTOR = NudeDetector()
            detections = _NUDE_DETECTOR.detect(path)
        relevant = []
        for item in detections or []:
            score = float(item.get('score') or 0)
            label = str(item.get('class') or item.get('label') or '')
            if score >= threshold:
                relevant.append({'label': label, 'score': round(score, 4), 'box': item.get('box')})
        confidence = max((x['score'] for x in relevant), default=0.0)
        return {'available': True, 'detections': relevant, 'confidence': confidence,
                'flagged': bool(relevant), 'reason': 'Локальный детектор обнаружил признаки; требуется контекстная проверка.' if relevant else ''}
    except Exception as exc:
        return {'available': False, 'detections': [], 'confidence': 0.0, 'flagged': False, 'error': str(exc)}


def scene_frames(video_path: str, output_dir: str, *, interval_seconds: int = 12,
                 max_frames: int = 24, min_scene_seconds: float = 1.0, threshold: float = 27.0, use_scenes: bool = True, duration_seconds: float = 0.0) -> list[tuple[str, float]]:
    """Prefer PySceneDetect scene boundaries; fall back to bounded FFmpeg sampling."""
    out = Path(output_dir); out.mkdir(parents=True, exist_ok=True)
    results: list[tuple[str, float]] = []
    try:
        if not use_scenes: raise RuntimeError("scene detection disabled")
        from scenedetect import open_video, SceneManager
        from scenedetect.detectors import ContentDetector
        video = open_video(video_path)
        manager = SceneManager(); manager.add_detector(ContentDetector(threshold=threshold, min_scene_len=15))
        manager.detect_scenes(video, show_progress=False)
        scenes = manager.get_scene_list()
        candidates = []
        for start, end in scenes:
            seconds = start.get_seconds()
            if not candidates or seconds-candidates[-1] >= min_scene_seconds:
                candidates.append(seconds)
        if not candidates:
            candidates = [0.0]
        if len(candidates) > max_frames:
            step = (len(candidates)-1)/max(1,max_frames-1)
            candidates = [candidates[round(i*step)] for i in range(max_frames)]
        import subprocess
        for index, seconds in enumerate(candidates):
            target = out / f'scene_{index:04d}.jpg'
            cmd = [module_registry.binary_path('ffmpeg','ffmpeg'),'-hide_banner','-loglevel','error','-ss',str(max(0,seconds)),'-i',video_path,'-frames:v','1','-vf','scale=min(1024\\,iw):-2','-q:v','3','-y',str(target)]
            subprocess.run(cmd, capture_output=True, timeout=90, check=False)
            if target.is_file() and target.stat().st_size:
                results.append((str(target), float(seconds)))
        if results: return results
    except Exception:
        pass
    # Robust fallback: sample across the entire duration, bounded by max_frames.
    import subprocess
    interval = max(1, int(interval_seconds))
    if duration_seconds and duration_seconds > interval * max(1, max_frames-1):
        interval=max(interval,int(duration_seconds/max(1,max_frames-1)))
    for index in range(max_frames):
        seconds = index * interval
        target = out / f'frame_{index:04d}.jpg'
        cmd = [module_registry.binary_path('ffmpeg','ffmpeg'),'-hide_banner','-loglevel','error','-ss',str(seconds),'-i',video_path,'-frames:v','1','-vf','scale=min(1024\\,iw):-2','-q:v','3','-y',str(target)]
        run = subprocess.run(cmd, capture_output=True, timeout=90, check=False)
        if run.returncode != 0:
            break
        if target.is_file() and target.stat().st_size:
            results.append((str(target), float(seconds)))
    return results
