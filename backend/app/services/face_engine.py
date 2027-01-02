# SPDX-License-Identifier: GPL-3.0-only
"""YuNet-only early face detection and persistent aligned-crop cache.

Heavy identity embeddings are provided by the separate lazy PyTorch AdaFace runtime.
Importing this module never initializes the recognizer or downloads model weights.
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
from app.db.models import FaceProfile, FaceRegion, IgnoredFace, MediaFile
from app.services.face_recognition_settings import get_face_recognition_settings

logger = logging.getLogger(__name__)

MODEL_MANIFEST = {
    "yunet": {
        "filename": "face_detection_yunet_2023mar.onnx",
        "url": "https://huggingface.co/opencv/opencv_zoo/resolve/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
        "size": 232589,
        "sha256": "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
    },
}

# YuNet scores below 0.68 are too noisy for this personal-media archive.
# Landmark geometry is validated separately; confidence alone is not enough.
CONFIDENCE_THRESHOLD = 0.68
MIN_FACE_SIZE = 24
FACE_DETECTOR_VERSION = "yunet-2023mar-landmark-quality-v3"
COSINE_THRESHOLD = 0.52
MANUAL_PROFILE_THRESHOLD = 0.56
AUTOMATIC_PROFILE_THRESHOLD = 0.52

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
_runtime = {"detector": None, "detector_size": None}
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


def face_models_status(force_verify: bool = False) -> dict:
    paths = model_paths()
    models = {}
    detector_ready = True
    if force_verify:
        _verification_cache.clear()
    for key, manifest in MODEL_MANIFEST.items():
        path = paths[key]
        valid = False
        actual_size = path.stat().st_size if path.is_file() else 0
        if path.is_file() and actual_size == manifest["size"]:
            try:
                stat = path.stat()
                signature = (int(stat.st_size), int(stat.st_mtime_ns))
                cached = _verification_cache.get(key)
                if cached and cached[0] == signature and not force_verify:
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
            "purpose": "Ранние этапы · bbox, score и 5 landmarks",
            "installed": valid,
            "verified": valid,
            "size": manifest["size"],
            "actual_size": actual_size,
            "sha256": manifest["sha256"],
        }
        detector_ready = detector_ready and valid

    from app.services.face_adaface import model_status as adaface_model_status, runtime_status
    adaface = adaface_model_status(force_verify=force_verify)
    models["adaface"] = {
        "filename": adaface["filename"],
        "purpose": "Этап 8 · 512D-векторизация, глобальная кластеризация и база людей",
        "installed": bool(adaface["installed"]),
        "verified": bool(adaface["verified"]),
        "size": adaface.get("size"),
        "size_label": adaface.get("size_label"),
        "actual_size": int(adaface.get("actual_size") or 0),
        "sha256": adaface["sha256"],
        "architecture": adaface["architecture"],
        "embedding_dim": 512,
        "input_color_space": adaface.get("input_color_space"),
        "revision": adaface.get("revision"),
    }
    snapshot = dict(_model_progress)
    if adaface.get("status") == "downloading":
        snapshot = {
            **adaface,
            "current_model": "AdaFace IR-101 WebFace12M",
            "phase": "downloading_adaface",
        }
    elif detector_ready and snapshot["status"] != "downloading":
        snapshot.update({
            "status": "ready" if adaface["installed"] else adaface.get("status", "missing"),
            "progress": 100 if adaface["installed"] else 0,
            "phase": "ready" if adaface["installed"] else "adaface_missing",
            "error": adaface.get("error", ""),
        })
    elif snapshot["status"] == "ready" and not detector_ready:
        snapshot.update({"status": "missing", "progress": 0, "phase": "not_started"})
    active_backend = runtime_status()
    return {
        "ready": detector_ready and bool(adaface["installed"]),
        "detector_ready": detector_ready,
        "recognition_ready": bool(adaface["installed"]),
        "models": models,
        "download": snapshot,
        "recognition": adaface,
        "active_backend": active_backend,
    }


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


def ensure_yunet_model(
    on_progress: Callable[[dict], None] | None = None,
    allow_download: bool | None = None,
) -> Path:
    """Install only the small YuNet detector; called by early detection stages."""
    path = model_paths()["yunet"]
    if path.is_file() and path.stat().st_size == MODEL_MANIFEST["yunet"]["size"] and _file_sha256(path) == MODEL_MANIFEST["yunet"]["sha256"]:
        return path
    if allow_download is None:
        allow_download = os.environ.get("CI", "").lower() not in {"1", "true", "yes"}
    if not allow_download:
        raise RuntimeError("Модель YuNet не установлена; CI/offline-режим запрещает загрузку весов.")
    with _model_lock:
        _model_progress.update({"status": "downloading", "progress": 0, "phase": "preparing", "current_model": "yunet", "downloaded_bytes": 0, "error": ""})
        try:
            _download_one("yunet", on_progress)
            _model_progress.update({"status": "ready", "progress": 100, "phase": "ready", "current_model": "", "downloaded_bytes": MODEL_MANIFEST["yunet"]["size"], "error": ""})
            with _runtime_lock:
                _runtime.update({"detector": None, "detector_size": None})
            return path
        except Exception as exc:
            _model_progress.update({"status": "error", "phase": "error", "error": str(exc)})
            if on_progress:
                on_progress(dict(_model_progress))
            raise


def ensure_face_models(
    on_progress: Callable[[dict], None] | None = None,
    allow_download: bool | None = None,
) -> dict[str, Path]:
    """Install YuNet and the verified stage-8 AdaFace safetensors model."""
    paths = model_paths()
    ensure_yunet_model(on_progress, allow_download)
    from app.services.modules import module_registry
    from app.services.face_adaface import ensure_model, model_path
    # The managed module installs only the small safetensors reader; ensure_model
    # streams and SHA-verifies the pinned 261 MB model file.
    module_registry.install(
        "adaface_ir101",
        log=(lambda line: on_progress({"status":"installing","phase":line,"progress":0,"error":""})) if on_progress else None,
    )
    ensure_model(on_progress, allow_download)
    return {**paths, "adaface": model_path()}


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


def _write_jpeg(path: Path, image, quality: int = 90) -> bytes:
    import cv2

    path.parent.mkdir(parents=True, exist_ok=True)
    ok, encoded = cv2.imencode(".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    if not ok:
        raise RuntimeError("OpenCV не смог закодировать кроп лица.")
    payload = encoded.tobytes()
    path.write_bytes(payload)
    return payload


_ARCFACE_TEMPLATE_112 = np.asarray([
    [38.2946, 51.6963], [73.5318, 51.5014],
    [56.0252, 71.7366], [41.5493, 92.3655],
    [70.7299, 92.2041],
], dtype=np.float32)


def validate_face_geometry(
    landmarks,
    x: int,
    y: int,
    width: int,
    height: int,
    image_width: int,
    image_height: int,
) -> bool:
    """Fail closed on boxes without a plausible five-point human-face layout."""
    try:
        points = np.asarray(landmarks, dtype=np.float32).reshape(-1, 2)
    except (TypeError, ValueError):
        return False
    if points.shape != (5, 2) or not np.isfinite(points).all():
        return False
    if width < MIN_FACE_SIZE or height < MIN_FACE_SIZE:
        return False
    aspect = float(width) / max(1.0, float(height))
    if aspect < 0.55 or aspect > 1.35:
        return False
    if x < 0 or y < 0 or x + width > image_width or y + height > image_height:
        return False

    # YuNet returns right eye, left eye, nose, right mouth corner, left mouth corner.
    # Sort pairs horizontally so mirrored inputs do not change the checks.
    eyes = points[:2][np.argsort(points[:2, 0])]
    mouth = points[3:5][np.argsort(points[3:5, 0])]
    left_eye, right_eye = eyes
    nose = points[2]
    left_mouth, right_mouth = mouth
    left, top = float(x), float(y)
    right, bottom = float(x + width), float(y + height)
    pad_x, pad_y = width * 0.12, height * 0.12
    if np.any(points[:, 0] < left - pad_x) or np.any(points[:, 0] > right + pad_x):
        return False
    if np.any(points[:, 1] < top - pad_y) or np.any(points[:, 1] > bottom + pad_y):
        return False

    eye_distance = float(right_eye[0] - left_eye[0])
    if eye_distance < max(7.0, width * 0.18) or eye_distance > width * 0.78:
        return False
    eye_y = float((left_eye[1] + right_eye[1]) / 2.0)
    if abs(float(left_eye[1] - right_eye[1])) > height * 0.35:
        return False
    if not (top + height * 0.10 <= eye_y <= top + height * 0.62):
        return False
    if not (left_eye[0] - width * 0.20 <= nose[0] <= right_eye[0] + width * 0.20):
        return False
    if not (eye_y + height * 0.06 <= nose[1] <= top + height * 0.82):
        return False

    mouth_width = float(right_mouth[0] - left_mouth[0])
    mouth_y = float((left_mouth[1] + right_mouth[1]) / 2.0)
    if mouth_width < width * 0.16 or mouth_width > width * 0.88:
        return False
    if not (nose[1] + height * 0.04 <= mouth_y <= bottom - height * 0.04):
        return False
    if abs(float(left_mouth[1] - right_mouth[1])) > height * 0.40:
        return False
    return True


def align_face_112(image, landmarks):
    """Align YuNet's five absolute landmarks to the canonical ArcFace 112x112 frame."""
    import cv2

    points = np.asarray(landmarks, dtype=np.float32).reshape(-1, 2)
    if points.shape != (5, 2) or not np.isfinite(points).all():
        raise ValueError("YuNet должен предоставить ровно 5 корректных landmarks.")
    transform, _inliers = cv2.estimateAffinePartial2D(
        points, _ARCFACE_TEMPLATE_112, method=cv2.LMEDS
    )
    if transform is None or transform.shape != (2, 3) or not np.isfinite(transform).all():
        raise RuntimeError("Строгое 5-точечное affine-выравнивание лица не удалось.")
    aligned = cv2.warpAffine(
        image, transform, (112, 112), flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT, borderValue=(0, 0, 0),
    )
    if aligned is None or aligned.shape[:2] != (112, 112):
        raise RuntimeError("Не удалось выровнять лицо по пяти ключевым точкам.")
    return aligned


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

    detector_path = ensure_yunet_model()
    with _runtime_lock:
        if _runtime["detector"] is None:
            if not hasattr(cv2, "FaceDetectorYN"):
                raise RuntimeError("Установленная сборка OpenCV не содержит FaceDetectorYN.")
            _runtime["detector"] = cv2.FaceDetectorYN.create(
                str(detector_path), "", (int(width), int(height)),
                float(CONFIDENCE_THRESHOLD), 0.30, 5000,
            )
            _runtime["detector_size"] = (int(width), int(height))
        elif _runtime["detector_size"] != (int(width), int(height)):
            _runtime["detector"].setInputSize((int(width), int(height)))
            _runtime["detector_size"] = (int(width), int(height))
        return _runtime["detector"]


def unload_runtime() -> None:
    """Release the cached OpenCV YuNet session after the complete face queue drains."""
    detector = None
    with _runtime_lock:
        detector = _runtime.get("detector")
        _runtime["detector"] = None
        _runtime["detector_size"] = None
    del detector
    import gc
    gc.collect()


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
        detector = _get_runtime(width, height)
        recognition = get_face_recognition_settings()
        with _runtime_lock:
            if hasattr(detector, "setScoreThreshold"):
                detector.setScoreThreshold(float(recognition["det_score"]))
            _detector, raw_faces = detector.detect(image)
            rows = [] if raw_faces is None else raw_faces
            accepted = []
            for index, row in enumerate(rows):
                x, y, w, h = [int(round(float(value))) for value in row[:4]]
                score = float(row[14])
                if not np.isfinite(score) or score < float(recognition["det_score"]) or w < int(recognition["min_face_size_px"]) or h < int(recognition["min_face_size_px"]):
                    continue
                x = max(0, min(width - 1, x))
                y = max(0, min(height - 1, y))
                w = max(0, min(width - x, w))
                h = max(0, min(height - y, h))
                if w < MIN_FACE_SIZE or h < MIN_FACE_SIZE:
                    continue
                aspect = float(w) / max(1.0, float(h))
                if aspect < 0.55 or aspect > 1.35:
                    continue
                landmarks_values = [float(value) for value in row[4:14]]
                if not validate_face_geometry(landmarks_values, x, y, w, h, width, height):
                    continue
                try:
                    aligned = align_face_112(image, landmarks_values)
                except (ValueError, RuntimeError, cv2.error):
                    logger.debug("YuNet candidate rejected: landmark alignment failed", exc_info=True)
                    continue
                context_crop = _square_context_crop(image, x, y, w, h)
                # Measure detail on the face box itself, not on surrounding clothes/background.
                face_roi = image[y:y + h, x:x + w]
                if face_roi.size == 0:
                    continue
                gray_crop = cv2.cvtColor(face_roi, cv2.COLOR_BGR2GRAY)
                sharpness = float(cv2.Laplacian(gray_crop, cv2.CV_64F).var())
                identity = str(media_id or hashlib.sha1(str(path).encode("utf-8", "ignore")).hexdigest()[:10])
                frame_key = "image" if frame_time is None else str(int(round(float(frame_time) * 1000)))
                base = f"face_{identity}_{frame_key}_{len(accepted)}"
                data_root = resolve_data_path(settings.data_dir)
                thumbnail_rel = Path("thumbnails") / "faces" / f"{base}.jpg"
                aligned_rel = Path("faces") / "aligned" / f"{base}.jpg"
                _write_jpeg(data_root / thumbnail_rel, context_crop, 90)
                aligned_payload = _write_jpeg(data_root / aligned_rel, aligned, 95)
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
                    "landmarks": json.dumps(landmarks_values, separators=(",", ":")),
                    "thumbnail_path": thumbnail_rel.as_posix(),
                    "aligned_path": aligned_rel.as_posix(),
                    "aligned_crop": aligned_payload,
                    "aligned_width": 112,
                    "aligned_height": 112,
                    "detector_version": FACE_DETECTOR_VERSION,
                })
        return accepted, "completed", f"YuNet: обнаружено лиц после фильтрации — {len(accepted)}."
    except Exception as exc:
        return [], "error", f"Ошибка YuNet: {exc}"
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
    manual_profile_ids = set(db.scalars(
        select(FaceProfile.id).where(FaceProfile.manual_name.is_(True))
    ).all())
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
            new_aligned_crop = detection.get("aligned_crop")
            crop_changed = bool(new_aligned_crop and new_aligned_crop != region.aligned_crop)
            detector_changed = str(region.detector_version or "") != str(detection["detector_version"])
            region.aligned_crop = new_aligned_crop
            region.detector_version = detection["detector_version"]
            region.keyface_id = None
            if crop_changed or detector_changed:
                # Geometry/alignment changed: rebuild the current checkpoint's
                # 512D vector, but keep profile ownership and is_verified anchors.
                region.feature = None
                region.feature_dim = 0
                region.feature_model = ""
                region.status = "detected"
            elif not region.profile_id:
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
                aligned_crop=detection.get("aligned_crop"),
                feature_dim=0,
                detector_version=detection["detector_version"],
                x=detection["x"],
                y=detection["y"],
                width=detection["width"],
                height=detection["height"],
            )
            db.add(region)
            accepted_count += 1

    orphaned_crop_paths = []
    for old in existing:
        if old.id in used_ids:
            continue
        stale_detector_record = str(old.detector_version or "") != FACE_DETECTOR_VERSION
        protected = bool(old.is_verified) or int(old.profile_id or 0) in manual_profile_ids
        if stale_detector_record and protected:
            # Preserve a user-confirmed/manual observation, but acknowledge the
            # new detector generation so it does not trigger a rescan forever.
            old.detector_version = FACE_DETECTOR_VERSION
            old.keyface_id = None
            continue
        if stale_detector_record or (not old.is_verified and not old.profile_id):
            if old.thumbnail_path:
                orphaned_crop_paths.append(old.thumbnail_path)
            if old.aligned_path:
                orphaned_crop_paths.append(old.aligned_path)
            db.delete(old)

    db.flush()
    data_root = resolve_data_path(settings.data_dir).resolve()
    for relative in orphaned_crop_paths:
        try:
            candidate = (data_root / Path(relative)).resolve()
            candidate.relative_to(data_root)
            referenced = db.scalar(select(FaceRegion.id).where(
                (FaceRegion.thumbnail_path == str(relative)) |
                (FaceRegion.aligned_path == str(relative))
            ).limit(1))
            if referenced is None:
                candidate.unlink(missing_ok=True)
        except (OSError, ValueError):
            logger.debug("Could not prune stale face crop %s", relative, exc_info=True)

    media = db.get(MediaFile, file_id)
    if media:
        media.face_count = db.query(FaceRegion).filter(
            FaceRegion.file_id == file_id,
            FaceRegion.status != "video_duplicate",
        ).count()
    return accepted_count


def cosine_similarity(left: np.ndarray, right: np.ndarray) -> float:
    """Cosine similarity for normalized AdaFace 512D embeddings."""
    a = np.asarray(left, dtype=np.float32).reshape(-1)
    b = np.asarray(right, dtype=np.float32).reshape(-1)
    if a.size != 512 or b.size != 512 or a.size != b.size:
        return -1.0
    return float(np.dot(a, b))


def normalized_feature(feature: np.ndarray) -> np.ndarray:
    vector = np.asarray(feature, dtype=np.float32).reshape(-1)
    if vector.size != 512:
        raise ValueError(f"Ожидался эмбеддинг AdaFace 512D, получено {vector.size}D.")
    norm = float(np.linalg.norm(vector))
    if not np.isfinite(norm) or norm <= 1e-12:
        raise ValueError("AdaFace вернула пустой или некорректный эмбеддинг.")
    return vector / norm


def extract_embedding(aligned_crop: bytes | bytearray | memoryview | np.ndarray | str | Path) -> np.ndarray:
    """Compatibility wrapper around the separate lazy PyTorch AdaFace runtime."""
    from app.services.face_adaface import extract_embedding as adaface_extract_embedding
    if isinstance(aligned_crop, (str, Path)):
        import cv2
        encoded = np.frombuffer(Path(aligned_crop).read_bytes(), dtype=np.uint8)
        image = cv2.imdecode(encoded, cv2.IMREAD_COLOR)
        if image is None:
            raise RuntimeError(f"Не удалось прочитать выровненный кроп: {aligned_crop}")
        aligned_crop = image
    return normalized_feature(adaface_extract_embedding(aligned_crop))


def feature_to_blob(feature: np.ndarray) -> bytes:
    return normalized_feature(feature).astype(np.float32).tobytes()


def feature_from_blob(blob: bytes | None) -> np.ndarray | None:
    if not blob:
        return None
    vector = np.frombuffer(blob, dtype=np.float32).copy()
    if vector.size != 512 or not np.isfinite(vector).all():
        return None
    return normalized_feature(vector)
