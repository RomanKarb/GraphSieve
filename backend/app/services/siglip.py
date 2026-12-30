# SPDX-License-Identifier: GPL-3.0-only
"""Optional multilingual SigLIP image/text encoder. Loads only when explicitly enabled."""
from __future__ import annotations
import gc
import threading
from pathlib import Path

class SigLIPEncoder:
    def __init__(self):
        self._lock=threading.RLock(); self._model=None; self._processor=None; self._device=None; self._loaded_name=''

    def status(self):
        return {'enabled': bool(__import__('app.core.config',fromlist=['settings']).settings.enable_siglip),
                'loaded': self._model is not None, 'model': self._loaded_name, 'device': self._device,
                'requires_optional_dependencies': ['torch','transformers']}

    def _load(self):
        from app.core.config import settings
        if not settings.enable_siglip:
            raise RuntimeError('SigLIP выключен в настройках модели.')
        from app.services.modules import module_registry
        if not module_registry.is_enabled('siglip'):
            raise RuntimeError('Модуль SigLIP не установлен или отключён.')
        if self._model is not None and self._loaded_name==settings.siglip_model: return
        import torch
        from transformers import AutoProcessor, AutoModel
        requested=settings.siglip_device
        compute_mode=getattr(settings,'compute_device_mode','auto')
        if compute_mode=='cpu':
            device='cpu'
        else:
            cuda_ready=bool(torch.cuda.is_available())
            if compute_mode=='gpu' and not cuda_ready:
                raise RuntimeError('GPU-режим включён, но CUDA PyTorch не готов. Установи модуль «PyTorch CUDA» в Настройки → Модули и проверь драйвер NVIDIA.')
            device='cuda' if cuda_ready else 'cpu'
            if device=='cuda':
                try:
                    from app.services.resource_scheduler import scheduler
                    snap=scheduler.snapshot()
                    free_vram=(snap.gpu_total_mb-snap.gpu_used_mb) if snap.gpu_total_mb is not None and snap.gpu_used_mb is not None else 0
                    required=max(settings.resource_gpu_free_mb,1200)
                    if free_vram < required:
                        if compute_mode=='gpu':
                            raise RuntimeError(f'Недостаточно свободной VRAM для GPU-режима SigLIP: {free_vram} МБ, требуется минимум {required} МБ.')
                        device='cpu'
                except RuntimeError:
                    raise
                except Exception:
                    if compute_mode=='gpu': raise RuntimeError('Не удалось проверить свободную VRAM для обязательного GPU-режима.')
                    device='cpu'
        self._processor=AutoProcessor.from_pretrained(settings.siglip_model)
        model=AutoModel.from_pretrained(settings.siglip_model)
        try:
            self._model=model.to(device).eval()
        except Exception as exc:
            if device!='cuda' or compute_mode=='gpu':
                raise RuntimeError(f'Не удалось запустить SigLIP на {device}: {exc}') from exc
            try: torch.cuda.empty_cache()
            except Exception: pass
            self._model=model.to('cpu').eval(); device='cpu'
        self._device=device; self._loaded_name=settings.siglip_model

    def image_vector(self,path:str)->list[float]:
        import torch
        from app.services.media_preview import open_media_image, should_collect_image_garbage
        collect_large_image = should_collect_image_garbage(path)
        with self._lock:
            self._load()
            image = inputs = features = None
            try:
                # Decode the original/RAW into a bounded 768/1024/1280px in-memory raster.
                image = open_media_image(path, "siglip")
                inputs=self._processor(images=image,return_tensors='pt').to(self._device)
                with torch.inference_mode():
                    features=self._model.get_image_features(**inputs)
                    features=torch.nn.functional.normalize(features,dim=-1)
                return features[0].detach().cpu().float().tolist()
            finally:
                del features, inputs, image
                if collect_large_image:
                    gc.collect()

    def text_vector(self,text:str)->list[float]:
        import torch
        with self._lock:
            self._load()
            inputs=self._processor(text=[text],padding='max_length',truncation=True,return_tensors='pt').to(self._device)
            with torch.inference_mode():
                features=self._model.get_text_features(**inputs)
                features=torch.nn.functional.normalize(features,dim=-1)
            return features[0].detach().cpu().float().tolist()

siglip_encoder=SigLIPEncoder()
