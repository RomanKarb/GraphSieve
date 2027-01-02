# SPDX-License-Identifier: GPL-3.0-only
"""Verified Hugging Face AdaFace IR-101/WebFace12M inference runtime.

Only the author's 261 MB backbone safetensors artifact is downloaded. The model
architecture is implemented locally from the pinned CVLFace iResNet definition;
no remote Python code, classifier head, optimizer state or training checkpoint
is loaded. YuNet detection imports this module lazily and never initializes torch.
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
    "filename": "adaface_ir101_webface12m.safetensors",
    "url": "https://huggingface.co/minchul/cvlface_adaface_ir101_webface12m/resolve/027f6149a89100a21e599d38a5010c24968120be/model.safetensors",
    "repo_id": "minchul/cvlface_adaface_ir101_webface12m",
    "revision": "027f6149a89100a21e599d38a5010c24968120be",
    "size": 260_980_552,
    "size_label": "261 MB",
    "sha256": "2ea535a43877bd3de8091903935c783ce335be66a9f8917fae9a7a18ae4bbf56",
    "architecture": "AdaFace IR-101",
    "training": "WebFace12M",
    "embedding_dim": 512,
    "input_color_space": "RGB",
    "feature_version": "adaface-ir101-webface12m-hf-027f6149",
}
_lock = threading.RLock()
_model = None
_device = None
_torch_runtime_checked = False
_verified_signature = None
_runtime_info = {
    "initialized": False, "backend": "not_initialized",
    "label": "PyTorch ещё не инициализирован", "device_name": "", "error": "",
}
_model_status = {
    "status": "missing", "progress": 0, "phase": "not_started",
    "downloaded_bytes": 0, "total_bytes": 0, "error": "",
}


def model_path() -> Path:
    return resolve_data_path(settings.data_dir) / "models" / "faces" / ADA_MODEL["filename"]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def runtime_status() -> dict:
    with _lock:
        return dict(_runtime_info)


def _cleanup_legacy_checkpoint() -> None:
    """Remove only the exact old GraphSieve-managed 1.53 GB AdaFace checkpoint."""
    legacy_path = model_path().with_name("adaface_ir101_webface12m.ckpt")
    for candidate in (legacy_path, legacy_path.with_suffix(legacy_path.suffix + ".part")):
        try:
            if candidate.is_file():
                candidate.unlink()
                logger.info("Removed obsolete AdaFace checkpoint artifact: %s", candidate.name)
        except OSError as exc:
            logger.warning("Could not remove obsolete AdaFace artifact %s: %s", candidate.name, exc)


def model_status(force_verify: bool = False) -> dict:
    global _verified_signature
    path = model_path()
    installed = False
    actual_size = path.stat().st_size if path.is_file() else 0
    if path.is_file() and actual_size > 0:
        try:
            stat = path.stat()
            signature = (int(stat.st_size), int(stat.st_mtime_ns))
            if not force_verify and _verified_signature == signature:
                installed = True
            else:
                installed = _sha256(path) == ADA_MODEL["sha256"]
                _verified_signature = signature if installed else None
        except OSError:
            installed = False
    result = dict(_model_status)
    result.update({
        "installed": installed, "verified": installed,
        "filename": ADA_MODEL["filename"],
        "size": ADA_MODEL["size"], "expected_size": ADA_MODEL["size"],
        "size_label": ADA_MODEL["size_label"],
        "actual_size": actual_size, "sha256": ADA_MODEL["sha256"],
        "architecture": ADA_MODEL["architecture"], "training": ADA_MODEL["training"],
        "embedding_dim": ADA_MODEL["embedding_dim"],
        "input_color_space": ADA_MODEL["input_color_space"],
        "revision": ADA_MODEL["revision"],
        "feature_version": ADA_MODEL["feature_version"],
        "runtime": runtime_status(),
    })
    if installed and result["status"] != "downloading":
        result.update({"status": "ready", "progress": 100, "phase": "ready", "error": ""})
    return result


def ensure_model(
    on_progress: Callable[[dict], None] | None = None,
    allow_download: bool | None = None,
) -> Path:
    """Stream the pinned safetensors file, then verify SHA-256 before use."""
    global _verified_signature
    path = model_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if model_status()["installed"]:
        _cleanup_legacy_checkpoint()
        return path
    if allow_download is None:
        allow_download = os.environ.get("CI", "").lower() not in {"1", "true", "yes"}
    if not allow_download:
        raise RuntimeError("AdaFace IR-101 safetensors не установлена; в CI/offline-режиме загрузка отключена.")

    with _lock:
        if model_status()["installed"]:
            return path
        temporary = path.with_suffix(path.suffix + ".part")
        temporary.unlink(missing_ok=True)
        digest = hashlib.sha256()
        downloaded = 0
        total_bytes = ADA_MODEL["size"]
        _model_status.update({
            "status": "downloading", "phase": "downloading",
            "progress": 0, "downloaded_bytes": 0, "total_bytes": 0, "error": "",
        })
        request = urllib.request.Request(
            ADA_MODEL["url"],
            headers={"User-Agent": "GraphSieve/AdaFace-installer", "Accept": "application/octet-stream"},
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as response, temporary.open("wb") as stream:
                # Hugging Face's Xet redirect may expose the payload length
                # as X-Linked-Size rather than Content-Length.
                raw_total = (
                    response.headers.get("Content-Length")
                    or response.headers.get("X-Linked-Size")
                    or response.headers.get("x-linked-size")
                    or 0
                )
                try:
                    advertised_size = int(raw_total)
                except (TypeError, ValueError):
                    advertised_size = 0
                if advertised_size and advertised_size != ADA_MODEL["size"]:
                    raise ValueError(
                        f"HF сообщил размер AdaFace {advertised_size} байт, "
                        f"ожидалось {ADA_MODEL['size']} байт."
                    )
                total_bytes = ADA_MODEL["size"]
                _model_status["total_bytes"] = total_bytes
                while True:
                    chunk = response.read(8 * 1024 * 1024)
                    if not chunk:
                        break
                    stream.write(chunk)
                    digest.update(chunk)
                    downloaded += len(chunk)
                    progress = min(99, int(downloaded * 100 / total_bytes)) if total_bytes else 0
                    _model_status.update({
                        "downloaded_bytes": downloaded, "total_bytes": total_bytes,
                        "progress": progress,
                    })
                    if on_progress:
                        on_progress(dict(_model_status))
            if downloaded != ADA_MODEL["size"]:
                raise ValueError(
                    f"Размер AdaFace safetensors {downloaded} байт, "
                    f"ожидалось {ADA_MODEL['size']} байт."
                )
            actual_hash = digest.hexdigest()
            if actual_hash != ADA_MODEL["sha256"]:
                raise ValueError(f"SHA-256 AdaFace не совпадает: {actual_hash}")
            temporary.replace(path)
            # The replacement has passed the pinned digest. Only now is it safe
            # to remove the exact legacy .ckpt artifact from older GraphSieve builds.
            _cleanup_legacy_checkpoint()
            stat = path.stat()
            _verified_signature = (int(stat.st_size), int(stat.st_mtime_ns))
            _model_status.update({
                "status": "ready", "progress": 100, "phase": "ready",
                "downloaded_bytes": downloaded, "total_bytes": ADA_MODEL["size"], "error": "",
            })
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
    """Use GraphSieve's managed PyTorch/safetensors installers before importing torch."""
    global _torch_runtime_checked
    with _lock:
        if not _torch_runtime_checked and os.environ.get("CI", "").lower() not in {"1", "true", "yes"}:
            from app.services.modules import module_registry
            # Another module may currently hold the shared installer lock. In that
            # case keep using an already working runtime rather than failing merely
            # because an unrelated optional package is being installed.
            for module_id, label in (
                ("pytorch_cuda", "PyTorch runtime manager"),
                ("adaface_ir101", "AdaFace module manager"),
            ):
                try:
                    module_registry.install(
                        module_id,
                        log=lambda line, prefix=label: logger.info("%s: %s", prefix, line),
                    )
                except Exception as exc:
                    logger.warning("%s did not complete; checking existing local runtime: %s", label, exc)
        try:
            import torch
        except ImportError as exc:
            _runtime_info.update({
                "initialized": False, "backend": "unavailable",
                "label": "PyTorch не установлен", "error": str(exc),
            })
            raise RuntimeError(
                "PyTorch не установлен. Проверь «Настройки → Модули → PyTorch · CPU / CUDA»."
            ) from exc
        try:
            import safetensors.torch  # noqa: F401
        except ImportError as exc:
            raise RuntimeError(
                "Не установлен safetensors. Открой Настройки → Модули и установи AdaFace IR-101 WebFace12M."
            ) from exc
        _torch_runtime_checked = True
        return torch


def _build_ir101():
    """CVLFace author's IR-101 iResNet backbone (112px, 512D), without a head."""
    import torch
    from torch import nn
    from torch.nn import BatchNorm1d, BatchNorm2d, Conv2d, Dropout, Flatten, MaxPool2d, PReLU, Sequential

    class BasicBlockIR(nn.Module):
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
            self.input_layer = Sequential(
                Conv2d(3, 64, (3, 3), 1, 1, bias=False),
                BatchNorm2d(64), PReLU(64),
            )
            units = []
            stage_specs = ((64, 64, 3), (64, 128, 13), (128, 256, 30), (256, 512, 3))
            for in_channels, depth, count in stage_specs:
                for index in range(count):
                    units.append(BasicBlockIR(
                        in_channels if index == 0 else depth,
                        depth,
                        2 if index == 0 else 1,
                    ))
            self.body = Sequential(*units)
            self.output_layer = Sequential(
                BatchNorm2d(512), Dropout(0.4), Flatten(),
                nn.Linear(512 * 7 * 7, 512),
                BatchNorm1d(512, affine=False),
            )

        def forward(self, x):
            return self.output_layer(self.body(self.input_layer(x)))

    return Backbone()


def _normalize_checkpoint_keys(raw_state: dict, expected_keys: set[str]) -> dict:
    """Map CVLFace PreTrainedModel keys to the inner iResNet backbone."""
    mapped = {}
    ignored = []
    for raw_key, value in raw_state.items():
        key = str(raw_key)
        for prefix in ("module.", "model."):
            if key.startswith(prefix):
                key = key[len(prefix):]
        if key.startswith("net."):
            key = key[4:]
        if key in expected_keys:
            mapped[key] = value
        elif any(token in key.casefold() for token in ("head.", "classifier.", "optimizer", "scheduler")):
            ignored.append(key)
        else:
            raise RuntimeError(f"Неизвестный тензор в AdaFace safetensors: {raw_key}")
    if not mapped:
        raise RuntimeError("AdaFace safetensors не содержит тензоров backbone.")
    missing = expected_keys.difference(mapped)
    if missing:
        raise RuntimeError(
            "AdaFace checkpoint неполный: отсутствуют веса backbone: "
            + ", ".join(sorted(missing)[:10])
        )
    if ignored:
        logger.info("AdaFace safetensors: отброшены не-backbone тензоры: %s", len(ignored))
    return mapped


def unload_runtime() -> None:
    """Release cached AdaFace weights and return CUDA memory to the driver."""
    global _model, _device
    with _lock:
        model = _model
        _model = None
        _device = None
        _runtime_info.update({
            "initialized": False,
            "backend": "not_initialized",
            "label": "AdaFace не загружен",
            "device_name": "",
            "error": "",
        })
    del model
    import gc
    gc.collect()
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass


def _load_runtime():
    global _model, _device
    torch = _ensure_torch_runtime()
    with _lock:
        if _model is not None:
            return _model, _device
        checkpoint_path = ensure_model()
        try:
            from safetensors.torch import load_file
        except ImportError as exc:
            raise RuntimeError("Для AdaFace IR-101 требуется локальный пакет safetensors.") from exc

        device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        model = _build_ir101()
        state = load_file(str(checkpoint_path), device="cpu")
        mapped_state = _normalize_checkpoint_keys(state, set(model.state_dict().keys()))
        del state
        missing, unexpected = model.load_state_dict(mapped_state, strict=True)
        if missing or unexpected:
            raise RuntimeError(
                f"AdaFace backbone state_dict mismatch: missing={missing[:8]}, unexpected={unexpected[:8]}"
            )
        del mapped_state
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
        try:
            device_name = torch.cuda.get_device_name(device) if device.type == "cuda" else "CPU"
        except Exception:
            device_name = "NVIDIA CUDA"
        _runtime_info.update({
            "initialized": True,
            "backend": "cuda" if device.type == "cuda" else "cpu",
            "label": "PyTorch CUDA" if device.type == "cuda" else "PyTorch CPU",
            "device_name": str(device_name),
            "error": "",
        })
        logger.info("AdaFace IR-101 WebFace12M loaded on %s.", device)
        return _model, _device


def _normalize_embedding(values: np.ndarray) -> np.ndarray:
    vector = np.asarray(values, dtype=np.float32).reshape(-1)
    if vector.size != 512 or not np.isfinite(vector).all():
        raise ValueError("AdaFace вернула некорректный эмбеддинг (ожидается 512D).")
    norm = float(np.linalg.norm(vector))
    if not np.isfinite(norm) or norm <= 1e-12:
        raise ValueError("AdaFace вернула нулевой эмбеддинг.")
    return (vector / norm).astype(np.float32)


def extract_embeddings(
    crops: Sequence[bytes | bytearray | memoryview | np.ndarray],
    batch_size: int | None = None,
) -> list[np.ndarray]:
    """Embed aligned BGR crops using the author's RGB input contract and flip TTA."""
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
            raise ValueError(f"AdaFace ожидает выровненный кроп 112×112×3, получено {image.shape}.")
        image_rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
        images.append(np.ascontiguousarray(image_rgb, dtype=np.uint8))

    def run_batches(active_model, active_device, active_batch_size):
        values: list[np.ndarray] = []
        for offset in range(0, len(images), active_batch_size):
            batch = np.stack(images[offset:offset + active_batch_size], axis=0)
            tensor = torch.from_numpy(batch).to(device=active_device, dtype=torch.float32)
            tensor = tensor.permute(0, 3, 1, 2).contiguous()
            tensor = ((tensor / 255.0) - 0.5) / 0.5
            if active_device.type == "cuda":
                tensor = tensor.half()
            tta = torch.cat((tensor, torch.flip(tensor, dims=[3])), dim=0)
            with torch.inference_mode():
                features = active_model(tta)
                if isinstance(features, (tuple, list)):
                    features = features[0]
                original, flipped = features.chunk(2, dim=0)
                averaged = torch.nn.functional.normalize(original.float() + flipped.float(), p=2, dim=1)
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
                _runtime_info.update({
                    "initialized": True, "backend": "cpu",
                    "label": "PyTorch CPU", "device_name": "CPU",
                    "error": str(last_cuda_error)[:500],
                })
            output = run_batches(model, torch.device("cpu"), max(8, min(16, batch_size)))
    else:
        output = run_batches(model, device, batch_size)
    return output


def extract_embedding(crop: bytes | bytearray | memoryview | np.ndarray) -> np.ndarray:
    return extract_embeddings([crop])[0]

[executed on device: ROSHKAM-PC (8158b889-95d4-46b5-9fb7-d67cca21929b)]