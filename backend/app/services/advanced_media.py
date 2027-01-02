# SPDX-License-Identifier: GPL-3.0-only
"""Optional, local-only media intelligence adapters. All heavyweight dependencies are lazy."""
from __future__ import annotations
from pathlib import Path
from typing import Any
import threading
from app.services.modules import module_registry

_NUDE_LOCK=threading.RLock()
_NUDE_DETECTOR=None


def perceptual_hash(path: str) -> str | None:
    """Return a rotation-aware 128-bit pHash+dHash signature.

    The shared media decoder applies EXIF orientation and supports RAW camera
    formats as well as ordinary raster images. The database column stores two
    concatenated 64-bit hashes (32 hex characters); readers still accept legacy
    16-character pHash-only values.
    """
    image = None
    try:
        import imagehash
        from app.services.media_preview import open_media_image

        image = open_media_image(path, "siglip")
        return f"{imagehash.phash(image)}{imagehash.dhash(image)}"
    except Exception:
        return None
    finally:
        if image is not None:
            try:
                image.close()
            except Exception:
                pass


def detect_nudity(path: str, threshold: float = .72) -> dict[str, Any]:
    """Run NudeNet on a bounded in-memory source render, never on a grid thumbnail."""
    global _NUDE_DETECTOR
    encoded = image = None
    collect_large_image = False
    try:
        from app.services.media_preview import prepare_media_image_bytes, should_collect_image_garbage
        collect_large_image = should_collect_image_garbage(path)
        if not module_registry.is_enabled('nudenet'):
            return {'available': False, 'detections': [], 'confidence': 0.0, 'flagged': False, 'error': 'NudeNet отключён или не установлен.'}
        import cv2
        import numpy as np
        encoded = prepare_media_image_bytes(path, "nudenet")
        image = cv2.imdecode(np.frombuffer(encoded, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise RuntimeError(f"Не удалось декодировать ограниченный кадр для NudeNet: {Path(path).name}")
        from nudenet import NudeDetector
        with _NUDE_LOCK:
            if _NUDE_DETECTOR is None:
                _NUDE_DETECTOR = NudeDetector()
            detections = _NUDE_DETECTOR.detect(image)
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
    finally:
        del encoded, image
        if collect_large_image:
            import gc
            gc.collect()


def release_nudenet_detector() -> bool:
    """Drop the cached NudeNet detector after its background queue has drained."""
    global _NUDE_DETECTOR
    with _NUDE_LOCK:
        detector = _NUDE_DETECTOR
        _NUDE_DETECTOR = None
    if detector is None:
        return False
    del detector
    import gc
    gc.collect()
    return True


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
            cmd = [module_registry.binary_path('ffmpeg','ffmpeg'),'-hide_banner','-loglevel','error','-ss',str(max(0,seconds)),'-autorotate','-i',video_path,'-frames:v','1','-vf','scale=min(1024\\,iw):-2','-q:v','3','-y',str(target)]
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
        cmd = [module_registry.binary_path('ffmpeg','ffmpeg'),'-hide_banner','-loglevel','error','-ss',str(seconds),'-autorotate','-i',video_path,'-frames:v','1','-vf','scale=min(1024\\,iw):-2','-q:v','3','-y',str(target)]
        run = subprocess.run(cmd, capture_output=True, timeout=90, check=False)
        if run.returncode != 0:
            break
        if target.is_file() and target.stat().st_size:
            results.append((str(target), float(seconds)))
    return results

[executed on device: ROSHKAM-PC (8158b889-95d4-46b5-9fb7-d67cca21929b)]