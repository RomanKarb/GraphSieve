# SPDX-License-Identifier: GPL-3.0-only
"""Multilingual SigLIP 2 encoder with explicit diagnostics and bounded GPU usage."""
from __future__ import annotations

import gc
import importlib
import os
import threading
from pathlib import Path
from typing import Any


class SigLIPDependencyError(RuntimeError):
    """Raised when an optional SigLIP runtime dependency is unavailable."""


_REQUIRED_IMPORTS = {
    "torch": "torch",
    "transformers": "transformers",
    "sentencepiece": "sentencepiece",
    "protobuf": "google.protobuf",
}


def _dependency_state(
    import_modules: bool = False,
) -> tuple[list[str], dict[str, bool], dict[str, str]]:
    available: dict[str, bool] = {}
    errors: dict[str, str] = {}
    for package, module_name in _REQUIRED_IMPORTS.items():
        try:
            if import_modules:
                importlib.import_module(module_name)
                available[package] = True
            else:
                available[package] = importlib.util.find_spec(module_name) is not None
        except Exception as exc:
            available[package] = False
            errors[package] = f"{type(exc).__name__}: {exc}"
    return [name for name, installed in available.items() if not installed], available, errors


def _dependency_import_errors(packages: set[str] | None = None) -> dict[str, str]:
    errors = {}
    for package, module_name in _REQUIRED_IMPORTS.items():
        if packages is not None and package not in packages:
            continue
        try:
            importlib.import_module(module_name)
        except Exception as exc:
            errors[package] = f"{type(exc).__name__}: {exc}"
    return errors


def _missing_tokenizer_dependencies() -> list[str]:
    errors = _dependency_import_errors({"sentencepiece", "protobuf"})
    return list(errors)


def _model_cache_location(model_id: str) -> Path:
    cache = os.environ.get("HF_HUB_CACHE")
    if not cache:
        hf_home = Path(os.environ.get("HF_HOME") or (Path.home() / ".cache" / "huggingface"))
        cache = str(hf_home / "hub")
    return Path(cache).expanduser() / ("models--" + model_id.replace("/", "--"))


def _model_is_cached(model_id: str) -> tuple[bool, str]:
    root = _model_cache_location(model_id)
    snapshots = root / "snapshots"
    if not snapshots.is_dir():
        return False, str(root)
    for snapshot in snapshots.iterdir():
        if not snapshot.is_dir():
            continue
        has_config = (snapshot / "config.json").is_file()
        has_weights = any(snapshot.glob("model*.safetensors")) or any(snapshot.glob("pytorch_model*.bin"))
        has_processor = (snapshot / "preprocessor_config.json").is_file()
        if has_config and has_weights and has_processor:
            return True, str(snapshot)
    return False, str(root)


class SigLIPEncoder:
    def __init__(self):
        self._lock = threading.RLock()
        self._model = None
        self._processor = None
        self._device: str | None = None
        self._dtype: str | None = None
        self._loaded_name = ""
        self._last_error = ""

    def status(self) -> dict[str, Any]:
        from app.core.config import settings

        missing, dependencies, dependency_errors = _dependency_state()
        tokenizer_missing = _missing_tokenizer_dependencies()
        dependency_errors.update(_dependency_import_errors({"sentencepiece", "protobuf"}))
        cached, cache_path = _model_is_cached(settings.siglip_model)
        device_name = None
        cuda_available = False
        cuda_version = None
        runtime_error = ""
        # Status polling must not import PyTorch just to ask whether CUDA exists.
        # The model is loaded lazily by the worker only when a queued job appears.
        torch = __import__("sys").modules.get("torch")
        runtime_initialized = torch is not None
        if torch is None:
            cuda_available = None
        else:
            try:
                cuda_available = bool(torch.cuda.is_available())
                cuda_version = torch.version.cuda
                if cuda_available:
                    device_name = torch.cuda.get_device_name(0)
            except Exception as exc:
                runtime_error = f"{type(exc).__name__}: {exc}"
        dependency_detail = "; ".join(
            f"{name}: {detail}" for name, detail in dependency_errors.items()
        )
        diagnostic_error = self._last_error or runtime_error or dependency_detail
        return {
            "enabled": bool(settings.enable_siglip),
            "loaded": self._model is not None,
            "ready": bool(settings.enable_siglip) and self._model is not None and not self._last_error,
            "model": self._loaded_name or settings.siglip_model,
            "model_cached": cached,
            "cache_path": cache_path,
            "device": self._device,
            "dtype": self._dtype,
            "cuda_available": cuda_available,
            "cuda_runtime_loaded": runtime_initialized,
            "cuda_version": cuda_version,
            "gpu_name": device_name,
            "dependencies": dependencies,
            "missing_dependencies": missing,
            "tokenizer_dependencies_missing": tokenizer_missing,
            "dependency_errors": dependency_errors,
            "requires_optional_dependencies": list(_REQUIRED_IMPORTS),
            "error": diagnostic_error,
        }

    @staticmethod
    def _tokenizer_install_hint(missing: list[str] | None = None) -> str:
        names = missing or ["transformers", "sentencepiece", "protobuf", "torch"]
        rendered = ", ".join(names)
        return (
            f"Для SigLIP 2 не хватает зависимостей: {rendered}. "
            "Открой Настройки → Модули → Визуальный поиск (SigLIP) и запусти установку."
        )

    def _select_device(self, torch):
        from app.core.config import settings

        mode = str(getattr(settings, "compute_device_mode", "auto") or "auto").lower()
        preferred = str(getattr(settings, "siglip_device", "auto") or "auto").lower()
        if mode == "cpu" or preferred == "cpu":
            return "cpu"
        gpu_required = mode == "gpu" or preferred in {"cuda", "gpu"}
        cuda_ready = bool(torch.cuda.is_available())
        if not cuda_ready:
            if gpu_required:
                raise RuntimeError(
                    "Для SigLIP выбран обязательный GPU backend, но CUDA PyTorch не готов. "
                    "Проверь модуль «PyTorch · CPU / CUDA» и драйвер NVIDIA."
                )
            return "cpu"
        try:
            free_bytes, _total_bytes = torch.cuda.mem_get_info()
            free_mb = int(free_bytes / (1024 * 1024))
        except Exception as exc:
            if gpu_required:
                raise RuntimeError(f"Не удалось проверить свободную VRAM для SigLIP 2: {exc}") from exc
            return "cpu"
        required_mb = max(1200, int(getattr(settings, "resource_gpu_free_mb", 700) or 700))
        if free_mb < required_mb:
            if gpu_required:
                raise RuntimeError(
                    f"Недостаточно свободной VRAM для SigLIP 2: {free_mb} МБ свободно, "
                    f"требуется минимум {required_mb} МБ."
                )
            return "cpu"
        return "cuda"

    def _load(self) -> None:
        from app.core.config import settings

        with self._lock:
            if not settings.enable_siglip:
                raise RuntimeError("SigLIP отключён в Настройки → Модули.")
            if self._model is not None and self._loaded_name == settings.siglip_model:
                return
            if self._model is not None:
                old_model = self._model
                self._model = None
                self._processor = None
                self._device = None
                self._dtype = None
                self._loaded_name = ""
                del old_model
                gc.collect()
                try:
                    import torch

                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()
                except Exception:
                    pass

            tokenizer_missing = _missing_tokenizer_dependencies()
            if tokenizer_missing:
                details = _dependency_import_errors(set(tokenizer_missing))
                error = self._tokenizer_install_hint(tokenizer_missing)
                if details:
                    error += " Подробности импорта: " + "; ".join(
                        f"{name}: {detail}" for name, detail in details.items()
                    )
                self._last_error = error
                raise SigLIPDependencyError(error)
            missing, _available, dependency_errors = _dependency_state(import_modules=True)
            if missing:
                error = self._tokenizer_install_hint(missing)
                if dependency_errors:
                    error += " Подробности импорта: " + "; ".join(
                        f"{name}: {detail}" for name, detail in dependency_errors.items()
                    )
                self._last_error = error
                raise SigLIPDependencyError(error)

            from app.services.modules import module_registry

            if not module_registry.is_enabled("siglip"):
                error = "Модуль SigLIP 2 не установлен или отключён. Установи его в Настройки → Модули."
                self._last_error = error
                raise RuntimeError(error)

            try:
                import torch
                from transformers import AutoModel, AutoProcessor

                device = self._select_device(torch)
                dtype = torch.float16 if device == "cuda" else torch.float32
                processor = AutoProcessor.from_pretrained(settings.siglip_model)
                model = AutoModel.from_pretrained(
                    settings.siglip_model,
                    torch_dtype=dtype,
                )
                model = model.to(device).eval()
                self._processor = processor
                self._model = model
                self._device = device
                self._dtype = "float16" if device == "cuda" else "float32"
                self._loaded_name = settings.siglip_model
                self._last_error = ""
            except Exception as exc:
                self._model = None
                self._processor = None
                self._device = None
                self._dtype = None
                self._loaded_name = ""
                self._last_error = f"{type(exc).__name__}: {exc}"
                try:
                    import torch

                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()
                except Exception:
                    pass
                raise RuntimeError(self._last_error) from exc

    def _move_inputs(self, inputs, torch):
        moved = {}
        for key, value in inputs.items():
            if torch.is_tensor(value):
                if value.is_floating_point():
                    moved[key] = value.to(device=self._device, dtype=self._model.dtype)
                else:
                    moved[key] = value.to(device=self._device)
            else:
                moved[key] = value
        return moved

    def _image_vector_from_image(self, image) -> list[float]:
        import torch

        inputs = self._processor(images=image, return_tensors="pt")
        inputs = self._move_inputs(inputs, torch)
        with torch.inference_mode():
            features = self._model.get_image_features(**inputs)
            features = torch.nn.functional.normalize(features.float(), dim=-1)
        return features[0].detach().cpu().tolist()

    def image_vector(self, path: str) -> list[float]:
        from app.services.media_preview import open_media_image, should_collect_image_garbage

        collect_large_image = should_collect_image_garbage(path)
        with self._lock:
            self._load()
            image = None
            try:
                image = open_media_image(path, "siglip")
                vector = self._image_vector_from_image(image)
                self._last_error = ""
                return vector
            except Exception as exc:
                self._last_error = f"{type(exc).__name__}: {exc}"
                raise
            finally:
                image = None
                if collect_large_image:
                    gc.collect()

    def text_vector(self, text: str) -> list[float]:
        import torch

        clean = str(text or "").strip()
        if not clean:
            raise ValueError("Текстовый запрос SigLIP не может быть пустым.")
        with self._lock:
            self._load()
            try:
                inputs = self._processor(
                    text=[clean[:512]],
                    padding="max_length",
                    truncation=True,
                    return_tensors="pt",
                )
                inputs = self._move_inputs(inputs, torch)
                with torch.inference_mode():
                    features = self._model.get_text_features(**inputs)
                    features = torch.nn.functional.normalize(features.float(), dim=-1)
                vector = features[0].detach().cpu().tolist()
                self._last_error = ""
                return vector
            except Exception as exc:
                self._last_error = f"{type(exc).__name__}: {exc}"
                raise

    def unload(self) -> None:
        """Release model memory immediately when the module is disabled."""
        with self._lock:
            model = self._model
            if model is None and self._processor is None and not self._loaded_name:
                return
            self._model = None
            self._processor = None
            self._device = None
            self._dtype = None
            self._loaded_name = ""
            self._last_error = ""
            del model
            gc.collect()
            try:
                import torch

                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            except Exception:
                pass

    def diagnose(self) -> dict[str, Any]:
        """Run a real Russian text + image inference and return actionable diagnostics."""
        try:
            self._load()
            from PIL import Image

            text_vector = self.text_vector("проверка визуального поиска: красный поезд на вокзале")
            image = Image.new("RGB", (256, 256), (96, 128, 160))
            with self._lock:
                image_vector = self._image_vector_from_image(image)
            if not text_vector or not image_vector or len(text_vector) != len(image_vector):
                raise RuntimeError("Проверка SigLIP 2 вернула пустые или несовместимые эмбеддинги.")
            self._last_error = ""
            result = self.status()
            result.update({
                "ok": True,
                "diagnostic": "Русский текстовый и графический энкодеры успешно запущены.",
                "embedding_dimensions": len(text_vector),
            })
            return result
        except Exception as exc:
            self._last_error = f"{type(exc).__name__}: {exc}"
            result = self.status()
            result.update({"ok": False, "error": self._last_error, "diagnostic": self._last_error})
            return result


siglip_encoder = SigLIPEncoder()

[executed on device: ROSHKAM-PC (8158b889-95d4-46b5-9fb7-d67cca21929b)]