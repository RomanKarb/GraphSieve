# SPDX-License-Identifier: GPL-3.0-only
"""YuNet/SFace face pipeline primitives.

Model files are fetched lazily and verified before OpenCV is allowed to load them.
The module deliberately has no import-time network access so CI and offline installs
can import the backend without model weights.
"""
from __future__ import annotations

import gc
import hashlib
import json
import logging
import os
import threading
import urllib.request
from pathlib import Path
from typing import Callable

import numpy as np
from sqlalchemy import select

from app.core.config import resolve_data_path, settings
from app.db.models import FaceRegion, IgnoredFace, MediaFile

logger = logging.getLogger(__name__)

MODEL_MANIFEST = {
    "yunet": {
        "filename": "face_detection_yunet_2023mar.onnx",
        "url": "https://huggingface.co/opencv/opencv_zoo/resolve/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
        "size": 232589,
        "sha256": "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
    },
    "sface": {
        "filename": "face_recognition_sface_2021dec.onnx",
        "url": "https://huggingface.co/opencv/opencv_zoo/resolve/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx",
        "size": 38696353,
        "sha256": "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79",
    },
}

CONFIDENCE_THRESHOLD = 0.78
MIN_FACE_SIZE = 48
FACE_DETECTOR_VERSION = "yunet-2023mar"
COSINE_THRESHOLD = 0.43
MANUAL_PROFILE_THRESHOLD = 0.42
AUTOMATIC_PROFILE_THRESHOLD = 0.45

_model_lock = threading.RLock()
_runtime_lock = threading.RLock()
_model_progress = {
    "status": "missing",
    "progress": 0,
    "phase": "not_started",
    "current_model": "",
    "downloaded_bytes": 0,
    "total_bytes": sum(item["size"] for item in MODEL_MANIFEST.values()),
    "error": "",
}
_runtime = {"detector": None, "recognizer": None, "detector_size": None}
_persist_lock = threading.RLock()
_verification_cache: dict[str, tuple[tuple[int, int], bool]] = {}


def model_directory() -> Path:
    return resolve_data_path(settings.data_dir) / "models" / "faces"


def model_paths() -> dict[str, Path]:
    root = model_directory()
    return {key: root / item["filename"] for key, item in MODEL_MANIFEST.items()}


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def face_models_status() -> dict:
    paths = model_paths()
    models = {}
    ready = True
    for key, manifest in MODEL_MANIFEST.items():
        path = paths[key]
        valid = False
        actual_size = path.stat().st_size if path.is_file() else 0
        if path.is_file() and actual_size == manifest["size"]:
            try:
                stat = path.stat()
                signature = (int(stat.st_size), int(stat.st_mtime_ns))
                cached = _verification_cache.get(key)
                if cached and cached[0] == signature:
                    valid = cached[1]
                else:
                    valid = _file_sha256(path) == manifest["sha256"]
                    _verification_cache[key] = (signature, valid)
            except OSError:
                valid = False
        else:
            _verification_cache.pop(key, None)
        models[key] = {
            "filename": manifest["filename"],
            "installed": valid,
            "size": manifest["size"],
            "actual_size": actual_size,
        }
        ready = ready and valid
    snapshot = dict(_model_progress)
    if ready and snapshot["status"] != "downloading":
        snapshot.update({"status": "ready", "progress": 100, "phase": "ready", "error": ""})
    elif snapshot["status"] == "ready" and not ready:
        snapshot.update({"status": "missing", "progress": 0, "phase": "not_started"})
    return {"ready": ready, "models": models, "download": snapshot}


def _download_one(key: str, on_progress: Callable[[dict], None] | None = None) -> None:
    manifest = MODEL_MANIFEST[key]
    target = model_paths()[key]
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file() and target.stat().st_size == manifest["size"] and _file_sha256(target) == manifest["sha256"]:
        return

    target.unlink(missing_ok=True)
    temporary = target.with_suffix(target.suffix + ".part")
    temporary.unlink(missing_ok=True)
    request = urllib.request.Request(
        manifest["url"],
        headers={"User-Agent": "GraphSieve/face-model-installer", "Accept": "application/octet-stream"},
    )
    downloaded = 0
    digest = hashlib.sha256()
    try:
        with urllib.request.urlopen(request, timeout=30) as response, temporary.open("wb") as stream:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                stream.write(chunk)
                digest.update(chunk)
                downloaded += len(chunk)
                with _model_lock:
                    _model_progress["current_model"] = key
                    _model_progress["downloaded_bytes"] = sum(
                        min(model_paths()[name].stat().st_size, item["size"])
                        if model_paths()[name].is_file() and name != key else 0
                        for name, item in MODEL_MANIFEST.items()
                    ) + downloaded
                    _model_progress["progress"] = min(
                        99,
                        int(100 * _model_progress["downloaded_bytes"] / _model_progress["total_bytes"]),
                    )
                    _model_progress["phase"] = "downloading"
                    snapshot = dict(_model_progress)
                if on_progress:
                    on_progress(snapshot)
        if downloaded != manifest["size"]:
            raise ValueError(f"{manifest['filename']}: размер {downloaded}, ожидалось {manifest['size']} байт")
        actual_hash = digest.hexdigest()
        if actual_hash != manifest["sha256"]:
            raise ValueError(f"{manifest['filename']}: SHA-256 не совпадает ({actual_hash})")
        temporary.replace(target)
    except Exception:
        temporary.unlink(missing_ok=True)
        target.unlink(missing_ok=True)
        raise


def ensure_face_models(
    on_progress: Callable[[dict], None] | None = None,
    allow_download: bool | None = None,
) -> dict[str, Path]:
    """Ensure verified weights exist. CI is intentionally offline by default."""
    paths = model_paths()
    status = face_models_status()
    if status["ready"]:
        return paths
    if allow_download is None:
        allow_download = os.environ.get("CI", "").lower() not in {"1", "true", "yes"}
    if not allow_download:
        raise RuntimeError("Модели YuNet/SFace не установлены; CI/offline-режим не скачивает веса автоматически.")

    with _model_lock:
        status = face_models_status()
        if status["ready"]:
            return paths
        _model_progress.update({
            "status": "downloading",
            "progress": 0,
            "phase": "preparing",
            "current_model": "",
            "downloaded_bytes": 0,
            "error": "",
        })
        try:
            for key in MODEL_MANIFEST:
                _download_one(key, on_progress)
            _model_progress.update({
                "status": "ready",
                "progress": 100,
                "phase": "ready",
                "current_model": "",
                "downloaded_bytes": _model_progress["total_bytes"],
                "error": "",
            })
            if on_progress:
                on_progress(dict(_model_progress))
            with _runtime_lock:
                _runtime.update({"detector": None, "recognizer": None, "detector_size": None})
            return paths
        except Exception as exc:
            _model_progress.update({"status": "error", "phase": "error", "error": str(exc)})
            if on_progress:
                on_progress(dict(_model_progress))
            raise


def decode_image(path: str | Path):
    """Unicode-safe JPEG-92 decode from the bounded original/RAW in memory."""
    import cv2
    from app.services.media_preview import prepare_media_image_bytes, should_collect_image_garbage

    collect_large_image = should_collect_image_garbage(path)
    encoded = prepare_media_image_bytes(path, "faces")
    try:
        image = cv2.imdecode(np.frombuffer(encoded, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise RuntimeError(f"OpenCV не смог декодировать подготовленное изображение: {Path(path).name}")
        return image
    finally:
        del encoded
        if collect_large_image:
            gc.collect()


def _write_jpeg(path: Path, image, quality: int = 90) -> None:
    import cv2

    path.parent.mkdir(parents=True, exist_ok=True)
    ok, encoded = cv2.imencode(".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    if not ok:
        raise RuntimeError("OpenCV не смог закодировать кроп лица.")
    path.write_bytes(encoded.tobytes())


def _square_context_crop(image, x: int, y: int, width: int, height: int):
    import cv2

    image_height, image_width = image.shape[:2]
    side = max(width, height)
    side = max(1, int(round(side * 1.5)))  # face + approximately 25% margin on every side
    center_x = x + width / 2
    center_y = y + height / 2
    left = int(round(center_x - side / 2))
    top = int(round(center_y - side / 2))
    right = left + side
    bottom = top + side
    src_left, src_top = max(0, left), max(0, top)
    src_right, src_bottom = min(image_width, right), min(image_height, bottom)
    crop = image[src_top:src_bottom, src_left:src_right]
    pad_left, pad_top = src_left - left, src_top - top
    pad_right, pad_bottom = right - src_right, bottom - src_bottom
    return cv2.copyMakeBorder(
        crop, pad_top, pad_bottom, pad_left, pad_right,
        cv2.BORDER_CONSTANT, value=(18, 18, 18),
    )


def _get_runtime(width: int, height: int):
    import cv2

    paths = ensure_face_models()
    with _runtime_lock:
        if _runtime["recognizer"] is None:
            if not hasattr(cv2, "FaceDetectorYN") or not hasattr(cv2, "FaceRecognizerSF"):
                raise RuntimeError("Установленная сборка OpenCV не содержит FaceDetectorYN/FaceRecognizerSF.")
            _runtime["recognizer"] = cv2.FaceRecognizerSF.create(str(paths["sface"]), "")
        if _runtime["detector"] is None:
            _runtime["detector"] = cv2.FaceDetectorYN.create(
                str(paths["yunet"]), "", (int(width), int(height)),
                float(CONFIDENCE_THRESHOLD), 0.30, 5000,
            )
            _runtime["detector_size"] = (int(width), int(height))
        elif _runtime["detector_size"] != (int(width), int(height)):
            _runtime["detector"].setInputSize((int(width), int(height)))
            _runtime["detector_size"] = (int(width), int(height))
        return _runtime["detector"], _runtime["recognizer"]


def detect_faces_detailed(
    path: str | Path,
    media_id: int | None = None,
    frame_time: float | None = None,
) -> tuple[list[dict], str, str]:
    """Detect, align and persist face crops for one still image/video frame."""
    if not settings.enable_face_detection:
        return [], "skipped", "Обнаружение лиц отключено в настройках."
    try:
        import cv2

        image = decode_image(path)
        height, width = image.shape[:2]
        detector, recognizer = _get_runtime(width, height)
        with _runtime_lock:
            _detector, raw_faces = detector.detect(image)
            rows = [] if raw_faces is None else raw_faces
            accepted = []
            for index, row in enumerate(rows):
                x, y, w, h = [int(round(float(value))) for value in row[:4]]
                score = float(row[14])
                if score < CONFIDENCE_THRESHOLD or w < MIN_FACE_SIZE or h < MIN_FACE_SIZE:
                    continue
                x = max(0, min(width - 1, x))
                y = max(0, min(height - 1, y))
                w = max(0, min(width - x, w))
                h = max(0, min(height - y, h))
                if w < MIN_FACE_SIZE or h < MIN_FACE_SIZE:
                    continue
                aligned = recognizer.alignCrop(image, row)
                if aligned is None or aligned.size == 0:
                    continue
                context_crop = _square_context_crop(image, x, y, w, h)
                gray_crop = cv2.cvtColor(context_crop, cv2.COLOR_BGR2GRAY)
                sharpness = float(cv2.Laplacian(gray_crop, cv2.CV_64F).var())
                identity = str(media_id or hashlib.sha1(str(path).encode("utf-8", "ignore")).hexdigest()[:10])
                frame_key = "image" if frame_time is None else str(int(round(float(frame_time) * 1000)))
                base = f"face_{identity}_{frame_key}_{len(accepted)}"
                data_root = resolve_data_path(settings.data_dir)
                thumbnail_rel = Path("thumbnails") / "faces" / f"{base}.jpg"
                aligned_rel = Path("faces") / "aligned" / f"{base}.jpg"
                _write_jpeg(data_root / thumbnail_rel, context_crop, 90)
                _write_jpeg(data_root / aligned_rel, aligned, 95)
                landmarks = [float(value) for value in row[4:14]]
                accepted.append({
                    "x": x,
                    "y": y,
                    "width": w,
                    "height": h,
                    "score": score,
                    "frame_width": int(width),
                    "frame_height": int(height),
                    "sharpness": sharpness,
                    "frame_time": float(frame_time) if frame_time is not None else None,
                    "landmarks": json.dumps(landmarks, separators=(",", ":")),
                    "thumbnail_path": thumbnail_rel.as_posix(),
                    "aligned_path": aligned_rel.as_posix(),
                    "detector_version": FACE_DETECTOR_VERSION,
                })
        return accepted, "completed", f"YuNet: обнаружено лиц после фильтрации — {len(accepted)}."
    except Exception as exc:
        return [], "error", f"Ошибка YuNet/SFace: {exc}"
    finally:
        from app.services.media_preview import should_collect_image_garbage
        if should_collect_image_garbage(path):
            gc.collect()


def _iou(a, b) -> float:
    ax1, ay1 = int(a.x), int(a.y)
    ax2, ay2 = ax1 + int(a.width), ay1 + int(a.height)
    bx1, by1 = int(b["x"]), int(b["y"])
    bx2, by2 = bx1 + int(b["width"]), by1 + int(b["height"])
    intersection = max(0, min(ax2, bx2) - max(ax1, bx1)) * max(0, min(ay2, by2) - max(ay1, by1))
    union = int(a.width) * int(a.height) + int(b["width"]) * int(b["height"]) - intersection
    return float(intersection / union) if union > 0 else 0.0


def _same_frame(existing: FaceRegion, detection: dict) -> bool:
    old_time = existing.frame_time
    new_time = detection.get("frame_time")
    if old_time is None or new_time is None:
        return old_time is None and new_time is None
    return abs(float(old_time) - float(new_time)) <= 0.25


def persist_face_detections(db, file_id: int, detections: list[dict]) -> int:
    """Serialize per-file detection upserts so stage 3 and backfill cannot race."""
    with _persist_lock:
        return _persist_face_detections_locked(db, file_id, detections)


def _persist_face_detections_locked(db, file_id: int, detections: list[dict]) -> int:
    """Upsert detections without overwriting user-confirmed assignments."""
    existing = db.scalars(select(FaceRegion).where(FaceRegion.file_id == file_id)).all()
    ignored = db.scalars(select(IgnoredFace).where(IgnoredFace.file_id == file_id)).all()
    used_ids: set[int] = set()
    accepted_count = 0

    for detection in detections:
        detection = dict(detection)
        media = db.get(MediaFile, file_id)
        if media is not None and detection.get("frame_time") is not None:
            frame_width = max(1, int(detection.get("frame_width") or media.width or 1))
            frame_height = max(1, int(detection.get("frame_height") or media.height or 1))
            scale_x = float(media.width or frame_width) / frame_width
            scale_y = float(media.height or frame_height) / frame_height
            detection["x"] = int(round(detection["x"] * scale_x))
            detection["y"] = int(round(detection["y"] * scale_y))
            detection["width"] = int(round(detection["width"] * scale_x))
            detection["height"] = int(round(detection["height"] * scale_y))
        ignored_match = False
        for rejected in ignored:
            if (rejected.frame_time is None and detection.get("frame_time") is None) or (
                rejected.frame_time is not None
                and detection.get("frame_time") is not None
                and abs(float(rejected.frame_time) - float(detection["frame_time"])) <= 0.25
            ):
                if _iou(rejected, detection) > 0.5:
                    ignored_match = True
                    break
        if ignored_match:
            continue

        best = None
        best_iou = 0.0
        for old in existing:
            if old.id in used_ids or not _same_frame(old, detection):
                continue
            overlap = _iou(old, detection)
            if overlap > best_iou:
                best_iou, best = overlap, old
        if best is not None and best_iou > 0.5:
            region = best
            used_ids.add(region.id)
            # Profile ownership and verification are user decisions. Detection only
            # refreshes geometry, confidence and regenerable preview paths.
            region.x = detection["x"]
            region.y = detection["y"]
            region.width = detection["width"]
            region.height = detection["height"]
            region.score = detection["score"]
            region.sharpness = detection.get("sharpness", 0.0)
            region.frame_time = detection.get("frame_time")
            region.landmarks = detection["landmarks"]
            region.thumbnail_path = detection["thumbnail_path"]
            region.aligned_path = detection["aligned_path"]
            region.detector_version = detection["detector_version"]
            if not region.profile_id:
                region.status = "detected"
            accepted_count += 1
        else:
            region = FaceRegion(
                file_id=file_id,
                face_index=accepted_count,
                status="detected",
                score=detection["score"],
                sharpness=detection.get("sharpness", 0.0),
                frame_time=detection.get("frame_time"),
                landmarks=detection["landmarks"],
                thumbnail_path=detection["thumbnail_path"],
                aligned_path=detection["aligned_path"],
                detector_version=detection["detector_version"],
                x=detection["x"],
                y=detection["y"],
                width=detection["width"],
                height=detection["height"],
            )
            db.add(region)
            accepted_count += 1

    for old in existing:
        if old.id in used_ids:
            continue
        if old.is_verified or old.profile_id:
            continue
        db.delete(old)

    db.flush()
    media = db.get(MediaFile, file_id)
    if media:
        media.face_count = db.query(FaceRegion).filter(FaceRegion.file_id == file_id).count()
    return accepted_count


def cosine_similarity(left: np.ndarray, right: np.ndarray) -> float:
    """Use OpenCV's SFace cosine matcher for the configured similarity metric."""
    import cv2

    a = np.asarray(left, dtype=np.float32).reshape(1, -1)
    b = np.asarray(right, dtype=np.float32).reshape(1, -1)
    if a.shape[1] != b.shape[1]:
        return -1.0
    distance_type = getattr(cv2, "FaceRecognizerSF_FR_COSINE", 0)
    with _runtime_lock:
        _, recognizer = _get_runtime(320, 320)
        return float(recognizer.match(a, b, distance_type))


def normalized_feature(feature: np.ndarray) -> np.ndarray:
    vector = np.asarray(feature, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(vector))
    if not np.isfinite(norm) or norm <= 1e-12:
        raise ValueError("SFace вернул пустой или некорректный эмбеддинг.")
    return vector / norm


def extract_embedding(aligned_path: str | Path) -> np.ndarray:
    import cv2

    paths = ensure_face_models()
    if not paths["sface"].is_file():
        raise RuntimeError("Модель SFace не найдена.")
    with _runtime_lock:
        if _runtime["recognizer"] is None:
            _runtime["recognizer"] = cv2.FaceRecognizerSF.create(str(paths["sface"]), "")
        recognizer = _runtime["recognizer"]
        aligned = decode_image(aligned_path)
        feature = recognizer.feature(aligned)
    return normalized_feature(feature)


def feature_to_blob(feature: np.ndarray) -> bytes:
    return normalized_feature(feature).astype(np.float32).tobytes()


def feature_from_blob(blob: bytes | None) -> np.ndarray | None:
    if not blob:
        return None
    vector = np.frombuffer(blob, dtype=np.float32).copy()
    if vector.size != 128 or not np.isfinite(vector).all():
        return None
    return normalized_feature(vector)
