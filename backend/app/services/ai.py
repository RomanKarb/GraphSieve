# SPDX-License-Identifier: GPL-3.0-only
import base64, json
from io import BytesIO
from pathlib import Path
import httpx
from app.core.config import settings

class OllamaService:
    def __init__(self):
        self.base=settings.ollama_url.rstrip('/')
        self.models_source = '/api/tags'
        self.models_warning = ''
        try:
            from app.services.modules import module_registry
            self.base=str(module_registry.state.get('ollama_url') or self.base).rstrip('/')
        except Exception: pass
    @property
    def keep_alive(self) -> str | int:
        # Keep models warm for a short interval between nearby stages, then let
        # Ollama release their VRAM automatically while the machine is idle.
        value = str(getattr(settings, "ollama_keep_alive", "30s") or "30s")
        return 0 if value == "0" else value

    async def models(self):
        """List installed models, independent of whether they are loaded in VRAM."""
        import asyncio
        last_error = None
        empty_tags_seen = False
        for attempt in range(3):
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=5.0)) as client:
                    response = await client.get(f'{self.base}/api/tags')
                    response.raise_for_status()
                    payload = response.json()
                    if not isinstance(payload, dict) or not isinstance(payload.get('models'), list):
                        raise RuntimeError(f'Некорректный ответ Ollama /api/tags: {str(payload)[:800]}')
                    models = payload['models']
                    if models:
                        self.models_source = '/api/tags'
                        self.models_warning = ''
                        return models
                    empty_tags_seen = True
                    if attempt < 2:
                        await asyncio.sleep(0.8 * (attempt + 1))
            except (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError, httpx.HTTPStatusError, ValueError, RuntimeError) as exc:
                last_error = exc
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500:
                    break
                if attempt < 2:
                    await asyncio.sleep(0.7 * (attempt + 1))

        # Some compatible Ollama gateways expose the installed-model list via
        # the OpenAI-compatible endpoint only. Use it as a fallback, not as the
        # primary endpoint, and preserve the names/details the UI needs.
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0)) as client:
                response = await client.get(f'{self.base}/v1/models')
                response.raise_for_status()
                payload = response.json()
                items = payload.get('data', []) if isinstance(payload, dict) else []
                normalized = [
                    {
                        'name': str(item.get('id') or item.get('name') or ''),
                        'model': str(item.get('id') or item.get('name') or ''),
                        'size': 0,
                        'details': {'family': 'Ollama model', 'parameter_size': 'Размер не передан совместимым API'},
                    }
                    for item in items if isinstance(item, dict) and (item.get('id') or item.get('name'))
                ]
                if normalized:
                    self.models_source = '/v1/models (fallback)'
                    self.models_warning = 'Список получен через совместимый API /v1/models.'
                    return normalized
        except Exception as exc:
            last_error = last_error or exc

        if empty_tags_seen:
            self.models_source = '/api/tags'
            self.models_warning = 'Ollama доступна, но оба списка моделей пусты. Выгрузка из VRAM не удаляет установленные модели с диска.'
            return []
        raise RuntimeError(f'Ollama не вернула список установленных моделей ({self.base}): {last_error}')

    async def running_models(self):
        """Return models currently resident in RAM/VRAM (Ollama /api/ps)."""
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0)) as client:
            response = await client.get(f'{self.base}/api/ps')
            response.raise_for_status()
            payload = response.json()
            models = payload.get('models', []) if isinstance(payload, dict) else []
            if not isinstance(models, list):
                raise RuntimeError('Некорректный ответ Ollama /api/ps')
            return models

    async def generate(self,prompt:str,model:str|None=None,images:list[str]|None=None,options:dict|None=None):
        payload={'model':model or settings.text_model,'prompt':prompt,'stream':False,'keep_alive':self.keep_alive,'options':options or {'temperature':0.15}}
        if images: payload['images']=images
        async with httpx.AsyncClient(timeout=600) as client:
            response=await client.post(f'{self.base}/api/generate',json=payload); response.raise_for_status()
            return response.json().get('response','')
    async def describe_image(self,path:str,context:str=''):
        # Resize/compress before sending to Ollama: original archives may contain 40-100 MP images.
        from PIL import Image, ImageOps
        try:
            from pillow_heif import register_heif_opener
            register_heif_opener()
        except Exception:
            pass
        buffer=BytesIO()
        with Image.open(path) as source:
            image=ImageOps.exif_transpose(source)
            image.thumbnail((1600,1600))
            if image.mode not in ('RGB','L'):
                image=image.convert('RGB')
            image.save(buffer,format='JPEG',quality=84,optimize=True)
        encoded=base64.b64encode(buffer.getvalue()).decode('ascii')
        prompt=("Проанализируй изображение для личного архива. Отвечай по-русски строго JSON-объектом. "
                "Поля: description (содержательное описание сцены), objects (массив объектов), "
                "tags (короткие теги), scene (тип сцены), visible_text (только уверенно читаемый текст), "
                "adult_content (true только при явной наготе/сексуальном контенте для взрослых; купальники, "
                "обычная одежда, медицинские/художественные изображения сами по себе не считаются 18+), "
                "adult_confidence (число 0..1), adult_reason (коротко по-русски). "
                "Учитывай имя файла и контекст каталога как подсказки для темы, но не считай их доказательством содержимого. "
                "Не называй людей по имени, не угадывай точное место и дату. Отделяй факт от предположения.\n"
                f"Контекст из имени и пути файла: {context or Path(path).name}")
        raw=await self.generate(prompt,settings.vision_model,[encoded])
        return self.parse_json(raw)
    @staticmethod
    def parse_json(raw:str):
        if not raw: return {'description':'','objects':[],'tags':[],'scene':'','visible_text':''}
        try:
            start=raw.find('{'); end=raw.rfind('}')+1
            data=json.loads(raw[start:end]) if start>=0 and end>start else None
            if isinstance(data,dict):
                for key,default in [('description',''),('objects',[]),('tags',[]),('scene',''),('visible_text',''),('adult_content',False),('adult_confidence',0.0),('adult_reason','')]: data.setdefault(key,default)
                return data
        except Exception: pass
        return {'description':raw.strip(),'objects':[],'tags':[],'scene':'','visible_text':'','adult_content':False,'adult_confidence':0.0,'adult_reason':''}
    async def embed(self,text:str,model:str|None=None):
        async with httpx.AsyncClient(timeout=180) as client:
            response=await client.post(f'{self.base}/api/embed',json={'model':model or settings.embedding_model,'input':text,'keep_alive':self.keep_alive})
            response.raise_for_status(); data=response.json()
            embeddings=data.get('embeddings') or []
            if not embeddings: raise RuntimeError('Ollama не вернул embedding. Проверь embedding-модель.')
            return embeddings[0]
    async def pull(self,name:str):
        async with httpx.AsyncClient(timeout=None) as client:
            response=await client.post(f'{self.base}/api/pull',json={'name':name,'stream':False},timeout=None)
            response.raise_for_status(); return response.json()
    async def unload(self,name:str):
        async with httpx.AsyncClient(timeout=30) as client:
            response=await client.post(f'{self.base}/api/generate',json={'model':name,'keep_alive':0,'prompt':'','stream':False})
            response.raise_for_status(); return response.json()
    async def chat(self,messages:list[dict],model:str|None=None):
        async with httpx.AsyncClient(timeout=300) as client:
            response=await client.post(f'{self.base}/api/chat',json={'model':model or settings.text_model,'messages':messages,'stream':False,'keep_alive':self.keep_alive,'options':{'temperature':0.2}})
            response.raise_for_status(); return response.json().get('message',{}).get('content','')
