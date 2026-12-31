# SPDX-License-Identifier: GPL-3.0-only
"""Lazy PyTorch AdaFace IR-101/WebFace12M inference for aligned 112x112 faces.

The checkpoint is pinned and verified before torch.load. Importing this module does
not import PyTorch, download weights, or initialize CUDA; YuNet detection therefore
remains lightweight and independent from stage-8 recognition.
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import urllib.request
from pathlib import Path
from typing import Callable, Sequence

import numpy as np

from app.core.config import resolve_data_path, settings

logger = logging.getLogger(__name__)

ADA_MODEL = {
    "filename": "adaface_ir101_webface12m.ckpt",
    "url": (
        "https://huggingface.co/VishalMishraTss/AdaFace/resolve/"
        "534fa44f9499437645bd18eee376e52fd60bd931/adaface_ir101_webface12m.ckpt"
    ),
    "size": 1_526_801_999,
    "sha256": "0e7a3238d2a50f3fe3860782534928ac7cb2598977cf897f6869fd5ac2493fd0",
    "architecture": "AdaFace IR-101",
    "training": "WebFace12M",
    "embedding_dim": 512,
    "revision": "534fa44f9499437645bd18eee376e52fd60bd931",
}
_lock = threading.RLock()
_model = None
_device = None
_torch_runtime_checked = False
_verified_signature = None
_model_status = {
    "status": "missing", "progress": 0, "phase": "not_started",
    "downloaded_bytes": 0, "total_bytes": ADA_MODEL["size"], "error": "",
}


def model_path() -> Path:
    return resolve_data_path(settings.data_dir) / "models" / "faces" / ADA_MODEL["filename"]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def model_status() -> dict:
    path = model_path()
    global _verified_signature
    installed = False
    actual_size = path.stat().st_size if path.is_file() else 0
    if path.is_file() and actual_size == ADA_MODEL["size"]:
        try:
            stat = path.stat()
            signature = (int(stat.st_size), int(stat.st_mtime_ns))
            if _verified_signature == signature:
                installed = True
            else:
                installed = _sha256(path) == ADA_MODEL["sha256"]
                _verified_signature = signature if installed else None
        except OSError:
            installed = False
    result = dict(_model_status)
    result.update({
        "installed": installed,
        "filename": ADA_MODEL["filename"],
        "size": ADA_MODEL["size"],
        "actual_size": actual_size,
        "sha256": ADA_MODEL["sha256"],
        "architecture": ADA_MODEL["architecture"],
        "training": ADA_MODEL["training"],
        "embedding_dim": ADA_MODEL["embedding_dim"],
    })
    if installed and result["status"] != "downloading":
        result.update({"status": "ready", "progress": 100, "phase": "ready", "error": ""})
    return result


def ensure_model(on_progress: Callable[[dict], None] | None = None, allow_download: bool | None = None) -> Path:
    path = model_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if model_status()["installed"]:
        return path
    if allow_download is None:
        allow_download = os.environ.get("CI", "").lower() not in {"1", "true", "yes"}
    if not allow_download:
        raise RuntimeError("AdaFace IR-101 не установлена; в CI/offline-режиме загрузка отключена.")
    with _lock:
        if model_status()["installed"]:
            return path
        temporary = path.with_suffix(path.suffix + ".part")
        temporary.unlink(missing_ok=True)
        digest = hashlib.sha256()
        downloaded = 0
        _model_status.update({"status": "downloading", "phase": "downloading", "progress": 0, "downloaded_bytes": 0, "error": ""})
        request = urllib.request.Request(
            ADA_MODEL["url"],
            headers={"User-Agent": "GraphSieve/AdaFace-installer", "Accept": "application/octet-stream"},
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as response, temporary.open("wb") as stream:
                while True:
                    chunk = response.read(8 * 1024 * 1024)
                    if not chunk:
                        break
                    stream.write(chunk)
                    digest.update(chunk)
                    downloaded += len(chunk)
                    _model_status.update({
                        "downloaded_bytes": downloaded,
                        "progress": min(99, int(downloaded * 100 / ADA_MODEL["size"])),
                    })
                    if on_progress:
                        on_progress(dict(_model_status))
            if downloaded != ADA_MODEL["size"]:
                raise ValueError(f"Размер AdaFace checkpoint {downloaded}, ожидалось {ADA_MODEL['size']} байт.")
            actual_hash = digest.hexdigest()
            if actual_hash != ADA_MODEL["sha256"]:
                raise ValueError(f"SHA-256 AdaFace не совпадает: {actual_hash}")
            temporary.replace(path)
            stat = path.stat()
            _verified_signature = (int(stat.st_size), int(stat.st_mtime_ns))
            _model_status.update({"status": "ready", "progress": 100, "phase": "ready", "downloaded_bytes": downloaded, "error": ""})
            if on_progress:
                on_progress(dict(_model_status))
            return path
        except Exception as exc:
            temporary.unlink(missing_ok=True)
            _model_status.update({"status": "error", "phase": "error", "error": str(exc)})
            if on_progress:
                on_progress(dict(_model_status))
            raise


def _ensure_torch_runtime():
    """Use GraphSieve's managed PyTorch installer before importing torch in this process.

    The manager selects a verified CUDA 12.6 build when a compatible NVIDIA device
    exists and otherwise installs/keeps its CPU build. It performs its probes in a
    subprocess, so the active backend has not imported torch before a wheel upgrade.
    """
    global _torch_runtime_checked
    with _lock:
        try:
            if not _torch_runtime_checked and os.environ.get("CI", "").lower() not in {"1", "true", "yes"}:
                from app.services.modules import module_registry
                try:
                    module_registry.install(
                        "pytorch_cuda",
                        log=lambda line: logger.info("PyTorch runtime manager: %s", line),
                    )
                except Exception as exc:
                    # An in-progress module installation or a package-manager outage
                    # must not suppress a working existing CPU/CUDA installation.
                    logger.warning("Managed PyTorch setup did not complete; checking existing runtime: %s", exc)
            try:
                import torch
            except ImportError as exc:
                raise RuntimeError(
                    "PyTorch не установлен. Менеджер GraphSieve не смог подготовить "
                    "CUDA/CPU backend; проверь раздел «Настройки → Модули → PyTorch GPU backend»."
                ) from exc
            _torch_runtime_checked = True
            return torch
        except Exception:
            raise


def _build_ir101():
    """AdaFace's IR-101 backbone, keeping the official checkpoint key layout."""
    import torch
    from torch import nn
    from torch.nn import BatchNorm1d, BatchNorm2d, Conv2d, Dropout, Flatten, MaxPool2d, PReLU, Sequential

    class Block(nn.Module):
        def __init__(self, in_channel: int, depth: int, stride: int):
            super().__init__()
            if in_channel == depth:
                self.shortcut_layer = MaxPool2d(1, stride)
            else:
                self.shortcut_layer = Sequential(
                    Conv2d(in_channel, depth, (1, 1), stride, bias=False),
                    BatchNorm2d(depth),
                )
            self.res_layer = Sequential(
                BatchNorm2d(in_channel),
                Conv2d(in_channel, depth, (3, 3), (1, 1), 1, bias=False),
                BatchNorm2d(depth),
                PReLU(depth),
                Conv2d(depth, depth, (3, 3), stride, 1, bias=False),
                BatchNorm2d(depth),
            )

        def forward(self, x):
            return self.res_layer(x) + self.shortcut_layer(x)

    class Backbone(nn.Module):
        def __init__(self):
            super().__init__()
            self.input_layer = Sequential(Conv2d(3, 64, (3, 3), 1, 1, bias=False), BatchNorm2d(64), PReLU(64))
            units = []
            stage_specs = [(64, 64, 3), (64, 128, 13), (128, 256, 30), (256, 512, 3)]
            for in_channels, depth, count in stage_specs:
                for index in range(count):
                    units.append(Block(in_channels if index == 0 else depth, depth, 2 if index == 0 else 1))
            self.body = Sequential(*units)
            self.output_layer = Sequential(
                BatchNorm2d(512), Dropout(0.4), Flatten(),
                nn.Linear(512 * 7 * 7, 512), BatchNorm1d(512, affine=False),
            )

        def forward(self, x):
            x = self.input_layer(x)
            x = self.body(x)
            x = self.output_layer(x)
            norm = torch.norm(x, 2, 1, True)
            return x / norm.clamp_min(1e-12), norm

    return Backbone()


def _load_runtime():
    global _model, _device
    torch = _ensure_torch_runtime()

    with _lock:
        if _model is not None:
            return _model, _device
        checkpoint_path = ensure_model()
        device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        model = _build_ir101()
        try:
            # The pinned file is the published state-dict checkpoint. weights_only
            # prevents arbitrary pickle globals from being instantiated.
            checkpoint = torch.load(checkpoint_path, map_location="cpu", weights_only=True)
        except TypeError:
            # Compatibility for older torch versions; only use the pinned, SHA-checked file.
            checkpoint = torch.load(checkpoint_path, map_location="cpu")
        state = checkpoint.get("state_dict", checkpoint) if isinstance(checkpoint, dict) else checkpoint
        if not isinstance(state, dict):
            raise RuntimeError("AdaFace checkpoint не содержит state_dict.")
        model_state = {}
        for key, value in state.items():
            key = str(key)
            if key.startswith("model."):
                model_state[key[6:]] = value
            elif key.startswith(("input_layer.", "body.", "output_layer.")):
                model_state[key] = value
        if not model_state:
            raise RuntimeError("Не удалось найти веса backbone в AdaFace checkpoint.")
        missing, unexpected = model.load_state_dict(model_state, strict=False)
        critical_missing = [key for key in missing if key.startswith(("input_layer.", "body.", "output_layer."))]
        if critical_missing:
            raise RuntimeError("Неполный AdaFace checkpoint; отсутствуют веса: " + ", ".join(critical_missing[:8]))
        if unexpected:
            logger.debug("AdaFace ignored non-backbone checkpoint keys: %s", unexpected[:8])
        model.eval()
        try:
            model.to(device)
            if device.type == "cuda":
                model.half()
        except RuntimeError as exc:
            if device.type != "cuda":
                raise
            logger.warning("AdaFace CUDA initialization failed; falling back to CPU: %s", exc)
            torch.cuda.empty_cache()
            device = torch.device("cpu")
            model = model.float().to(device)
        _model, _device = model, device
        logger.info("AdaFace IR-101 loaded on %s.", device)
        return _model, _device


def _normalize_embedding(values: np.ndarray) -> np.ndarray:
    vector = np.asarray(values, dtype=np.float32).reshape(-1)
    if vector.size != 512 or not np.isfinite(vector).all():
        raise ValueError("AdaFace вернула некорректный эмбеддинг (ожидается 512D).")
    norm = float(np.linalg.norm(vector))
    if not np.isfinite(norm) or norm <= 1e-12:
        raise ValueError("AdaFace вернула нулевой эмбеддинг.")
    return (vector / norm).astype(np.float32)


def extract_embeddings(crops: Sequence[bytes | bytearray | memoryview | np.ndarray], batch_size: int | None = None) -> list[np.ndarray]:
    """Embed aligned BGR 112x112 crops with flip TTA and L2-normalized 512D output."""
    import cv2

    if not crops:
        return []
    torch = _ensure_torch_runtime()
    model, device = _load_runtime()
    if batch_size is None:
        batch_size = 32 if device.type == "cuda" else 8
    batch_size = max(1, int(batch_size))
    images = []
    for crop in crops:
        if isinstance(crop, (bytes, bytearray, memoryview)):
            decoded = cv2.imdecode(np.frombuffer(crop, dtype=np.uint8), cv2.IMREAD_COLOR)
            if decoded is None:
                raise ValueError("Не удалось декодировать кэшированный 112×112 кроп лица.")
            image = decoded
        else:
            image = np.asarray(crop)
        if image.shape[:2] != (112, 112) or image.ndim != 3 or image.shape[2] != 3:
            raise ValueError(f"AdaFace ожидает BGR-кроп 112×112×3, получено {image.shape}.")
        images.append(np.ascontiguousarray(image, dtype=np.uint8))

    def run_batches(active_model, active_device, active_batch_size):
        values: list[np.ndarray] = []
        for offset in range(0, len(images), active_batch_size):
            batch = np.stack(images[offset:offset + active_batch_size], axis=0)
            tensor = torch.from_numpy(batch).to(device=active_device, dtype=torch.float32)
            tensor = tensor.permute(0, 3, 1, 2).contiguous()
            tensor = (tensor / 127.5) - 1.0  # official AdaFace preprocessing: BGR, mean/std=0.5
            if active_device.type == "cuda":
                tensor = tensor.half()
            tta = torch.cat((tensor, torch.flip(tensor, dims=(3,))), dim=0)
            with torch.no_grad():
                features, _norms = active_model(tta)
                original, flipped = features.chunk(2, dim=0)
                averaged = torch.nn.functional.normalize((original.float() + flipped.float()) * 0.5, p=2, dim=1)
            values.extend(_normalize_embedding(row.detach().cpu().numpy()) for row in averaged)
            del tensor, tta, features, original, flipped, averaged
        return values

    if device.type == "cuda":
        active_batch_size = batch_size
        last_cuda_error = None
        while active_batch_size >= 1:
            try:
                output = run_batches(model, device, active_batch_size)
                last_cuda_error = None
                break
            except RuntimeError as exc:
                last_cuda_error = exc
                # AdaFace IR-101 with doubled TTA can exceed a smaller GPU's VRAM.
                # Retry from the start with a smaller batch before abandoning CUDA.
                torch.cuda.empty_cache()
                next_batch_size = max(1, active_batch_size // 2)
                if next_batch_size == active_batch_size:
                    break
                logger.warning(
                    "AdaFace CUDA batch %s did not fit; retrying with batch %s: %s",
                    active_batch_size, next_batch_size, exc,
                )
                active_batch_size = next_batch_size
        if last_cuda_error is not None:
            logger.warning("AdaFace CUDA inference failed after batch-size retries; falling back to CPU: %s", last_cuda_error)
            torch.cuda.empty_cache()
            with _lock:
                model = model.float().to("cpu")
                _model, _device = model, torch.device("cpu")
            output = run_batches(model, torch.device("cpu"), max(8, min(16, batch_size)))
    else:
        output = run_batches(model, device, batch_size)
    return output


def extract_embedding(crop: bytes | bytearray | memoryview | np.ndarray) -> np.ndarray:
    return extract_embeddings([crop])[0]
