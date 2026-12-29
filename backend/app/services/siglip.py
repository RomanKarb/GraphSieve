# SPDX-License-Identifier: GPL-3.0-only
"""Optional multilingual SigLIP image/text encoder. Loads only when explicitly enabled."""
from __future__ import annotations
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
        elif compute_mode=='gpu':
            device='cuda'
        elif requested=='auto':
            device='cuda' if torch.cuda.is_available() else 'cpu'
            if device=='cuda':
                try:
                    from app.services.resource_scheduler import scheduler
                    snap=scheduler.snapshot()
                    free_vram=(snap.gpu_total_mb-snap.gpu_used_mb) if snap.gpu_total_mb is not None and snap.gpu_used_mb is not None else 0
                    if free_vram < max(settings.resource_gpu_free_mb,1200):
                        device='cpu'
                except Exception:
                    pass
        else:
            device=requested
        if device=='cuda' and not torch.cuda.is_available(): device='cpu'
        self._processor=AutoProcessor.from_pretrained(settings.siglip_model)
        model=AutoModel.from_pretrained(settings.siglip_model)
        try:
            self._model=model.to(device).eval()
        except Exception:
            if device!='cuda': raise
            # A 6 GB card may be occupied by Ollama or another desktop workload.
            # Keep the optional visual index functional on CPU instead of failing the queue.
            try: torch.cuda.empty_cache()
            except Exception: pass
            self._model=model.to('cpu').eval(); device='cpu'
        self._device=device; self._loaded_name=settings.siglip_model

    def image_vector(self,path:str)->list[float]:
        from PIL import Image,ImageOps
        import torch
        with self._lock:
            self._load()
            with Image.open(path) as im: image=ImageOps.exif_transpose(im).convert('RGB')
            inputs=self._processor(images=image,return_tensors='pt').to(self._device)
            with torch.inference_mode():
                features=self._model.get_image_features(**inputs)
                features=torch.nn.functional.normalize(features,dim=-1)
            return features[0].detach().cpu().float().tolist()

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
