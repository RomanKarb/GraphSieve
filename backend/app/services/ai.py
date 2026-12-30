# SPDX-License-Identifier: GPL-3.0-only
import base64, json
from io import BytesIO
from pathlib import Path
import httpx
from app.core.config import settings


def normalize_ollama_model_name(name: str | None) -> str:
    """Canonicalize model names so an omitted tag equals Ollama's :latest tag."""
    value = str(name or "").strip().casefold()
    if value.endswith(":latest"):
        value = value[:-7]
    return value


def ollama_model_matches(installed_name: str | None, requested_name: str | None) -> bool:
    """Compare model names case-insensitively, including bare-name/:latest aliases."""
    expected = normalize_ollama_model_name(requested_name)
    return bool(expected) and normalize_ollama_model_name(installed_name) == expected

def ollama_error_message(exc: Exception) -> str:
    """Convert low-level Ollama connection and registry failures into useful Russian messages."""
    raw = str(exc or "").strip()
    lowered = raw.casefold()
    if raw.startswith(("Не удалось подключиться к серверу", "Истекло время ожидания")):
        return raw
    dns_markers = (
        "no such host", "getaddrinfo failed", "name or service not known",
        "temporary failure in name resolution", "nodename nor servname",
        "lookup registry.", "dns resolution", "name resolution",
    )
    timeout_markers = ("timed out", "timeout", "i/o timeout", "deadline exceeded")
    network_markers = (
        "all connection attempts failed", "connection refused", "connection reset",
        "connecterror", "network is unreachable", "failed to establish a new connection",
    )
    if any(marker in lowered for marker in dns_markers):
        return "Не удалось подключиться к серверу загрузки моделей Ollama (проверьте интернет, DNS или VPN)."
    if isinstance(exc, httpx.TimeoutException) or any(marker in lowered for marker in timeout_markers):
        return "Истекло время ожидания ответа Ollama. Проверьте соединение и повторите попытку."
    if isinstance(exc, (httpx.ConnectError, httpx.NetworkError, httpx.RemoteProtocolError)) or any(marker in lowered for marker in network_markers):
        return "Не удалось подключиться к серверу Ollama. Проверьте, запущена ли Ollama, и адрес сервера."
    safe = " ".join(raw.split()) or "Неизвестная ошибка."
    return f"Ошибка Ollama: {safe[:500]}"

class OllamaService:
    def __init__(self):
        self.base=settings.ollama_url.rstrip('/')
        if self.base.casefold().endswith('/api'):
            self.base=self.base[:-4]
        self.models_source = '/api/tags'
        self.models_warning = ''
        try:
            from app.services.modules import module_registry
            self.base=str(module_registry.state.get('ollama_url') or self.base).rstrip('/')
            if self.base.casefold().endswith('/api'):
                self.base=self.base[:-4]
        except Exception: pass
    def refresh_base(self) -> str:
        """Pick up URL changes made in settings/modules after service initialization."""
        value = settings.ollama_url
        try:
            from app.services.modules import module_registry
            registry_path = getattr(module_registry, "path", None)
            # If no persisted module settings exist, use settings loaded from model_config.json.
            # Otherwise the module settings file is the user's explicit override.
            if registry_path and Path(registry_path).is_file():
                value = module_registry.state.get("ollama_url") or value
        except Exception:
            pass
        normalized = str(value or "http://127.0.0.1:11434").strip().rstrip("/")
        if normalized.casefold().endswith("/api"):
            normalized = normalized[:-4]
        self.base = normalized
        return self.base

    @staticmethod
    def _is_model_not_found(exc: httpx.HTTPStatusError) -> bool:
        if exc.response.status_code != 404:
            return False
        body = (exc.response.text or "").casefold()
        return "model" in body and any(
            phrase in body for phrase in ("not found", "does not exist", "pull it", "pull the model")
        )

    @staticmethod
    def _is_missing_endpoint(exc: httpx.HTTPStatusError) -> bool:
        """Distinguish a missing API route from Ollama's 'model not found' 404."""
        if exc.response.status_code != 404:
            return False
        body = (exc.response.text or "").casefold()
        if "not found" in body and ("model" in body or "pull" in body):
            return False
        return True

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

    async def preflight(self, model: str | None = None):
        """Verify the configured Ollama API and selected model before resuming AI work."""
        self.refresh_base()
        try:
            installed = await self.models()
        except Exception as exc:
            raise RuntimeError(
                f"Не удалось получить список моделей Ollama с {self.base}/api/tags. "
                f"Проверь, что Ollama запущена и URL содержит только схему, хост и порт. Причина: {exc}"
            ) from exc
        names = [
            str(item.get("name") or item.get("model") or "").strip()
            for item in installed if isinstance(item, dict)
        ]
        names = [name for name in names if name]
        if not names:
            raise RuntimeError(f"Ollama доступна по адресу {self.base}, но не установлено ни одной модели. Установи Vision-модель в разделе «AI-модели».")
        selected = str(model or settings.vision_model or "").strip()
        if selected and not any(ollama_model_matches(name, selected) for name in names):
            raise RuntimeError(
                f"Модель Ollama '{selected}' не установлена. Доступные модели: "
                + ", ".join(sorted(names)[:20])
                + ". Установи модель или выбери существующую в настройках GraphSieve."
            )
        return {"ok": True, "base_url": self.base, "model": selected, "models": sorted(names)}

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
        selected_model=model or settings.text_model
        options=options or {'temperature':0.15}
        payload={'model':selected_model,'prompt':prompt,'stream':False,'keep_alive':self.keep_alive,'options':options}
        if images: payload['images']=images
        async with httpx.AsyncClient(timeout=600) as client:
            native_status = None
            try:
                response=await client.post(f'{self.base}/api/generate',json=payload)
                response.raise_for_status()
                self.api_compatibility='native-generate'
                return response.json().get('response','')
            except httpx.HTTPStatusError as exc:
                body=(exc.response.text or "").strip()[:1200]
                if self._is_model_not_found(exc):
                    try:
                        available = await self.models()
                        available_names = sorted({
                            str(item.get("name") or item.get("model") or "")
                            for item in available if isinstance(item, dict)
                        })
                    except Exception:
                        available_names = []
                    raise RuntimeError(
                        f"Модель Ollama '{selected_model}' не найдена на сервере {self.base}. "
                        f"Ответ: {body or 'HTTP 404'}. "
                        f"Установленные модели: {', '.join(available_names[:20]) or 'не удалось получить список'}. "
                        "Установи эту модель или выбери установленную в «AI-модели»."
                    ) from exc
                if not self._is_missing_endpoint(exc):
                    raise RuntimeError(
                        f"Ollama API {self.base}/api/generate вернул HTTP {exc.response.status_code}: "
                        f"{body or 'сервер не передал пояснение'}"
                    ) from exc
                native_status = exc.response.status_code

            # Native /api/chat supports both text and base64 images and is the
            # preferred fallback when a local proxy omits /api/generate.
            chat_payload={
                'model':selected_model,
                'messages':[{'role':'user','content':prompt,'images':images or []}],
                'stream':False,
                'keep_alive':self.keep_alive,
                'options':options,
            }
            chat_status = None
            try:
                response=await client.post(f'{self.base}/api/chat',json=chat_payload)
                response.raise_for_status()
                self.api_compatibility='native-chat-fallback'
                return response.json().get('message',{}).get('content','')
            except httpx.HTTPStatusError as exc:
                body=(exc.response.text or "").strip()[:1200]
                if self._is_model_not_found(exc):
                    raise RuntimeError(
                        f"Модель Ollama '{selected_model}' не найдена на сервере {self.base}. Ответ: {body}"
                    ) from exc
                if not self._is_missing_endpoint(exc):
                    raise RuntimeError(
                        f"Ollama API {self.base}/api/chat вернул HTTP {exc.response.status_code}: "
                        f"{body or 'сервер не передал пояснение'}"
                    ) from exc
                chat_status = exc.response.status_code

            # Last resort for OpenAI-compatible Ollama gateways. The standard
            # API route above remains first because it carries Ollama keep_alive
            # and native image payloads without translation.
            content=[{'type':'text','text':prompt}]
            for encoded in images or []:
                content.append({'type':'image_url','image_url':{'url':f'data:image/jpeg;base64,{encoded}'}})
            openai_payload={
                'model':selected_model,
                'messages':[{'role':'user','content':content if images else prompt}],
                'stream':False,
                'temperature':float(options.get('temperature',0.15)),
            }
            try:
                response=await client.post(f'{self.base}/v1/chat/completions',json=openai_payload)
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                body=(exc.response.text or "").strip()[:1200]
                raise RuntimeError(
                    f'Ollama не предоставляет рабочий endpoint генерации для модели "{selected_model}". '
                    f'/api/generate вернул HTTP {native_status}; '
                    f'/api/chat вернул HTTP {chat_status}; '
                    f'/v1/chat/completions вернул HTTP {exc.response.status_code}. '
                    f'Последний ответ сервера: {body or "без тела ответа"}. '
                    f'Проверь, что {self.base} — адрес именно Ollama, а не другого сервиса.'
                ) from exc
            self.api_compatibility='openai-chat-fallback'
            return response.json().get('choices',[{}])[0].get('message',{}).get('content','')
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
                "tags (короткие теги), scene (тип сцены), media_type (один тип: скриншот, документ, портрет, пейзаж, мем, игровой скриншот, фото, видео), "
                "visible_text (только уверенно читаемый текст), "
                "adult_content (true только при явной наготе/сексуальном контенте для взрослых; купальники, "
                "обычная одежда, медицинские/художественные изображения сами по себе не считаются 18+), "
                "adult_confidence (число 0..1), adult_reason (коротко по-русски). "
                "Учитывай имя файла и контекст каталога как подсказки для темы, но не считай их доказательством содержимого. "
                "Не называй людей по имени, не угадывай точное место и дату. Отделяй факт от предположения.\n"
                f"Контекст из имени и пути файла: {context or Path(path).name}")
        raw=await self.generate(prompt,settings.vision_model,[encoded])
        result = self.parse_json(raw)
        meaningful = any((
            str(result.get("description") or "").strip(),
            str(result.get("scene") or "").strip(),
            result.get("objects"),
            result.get("tags"),
            str(result.get("visible_text") or "").strip(),
        ))
        if not meaningful:
            raise RuntimeError(
                f"Ollama Vision ({settings.vision_model}) вернула пустой результат. "
                "Этап 4/7 нельзя считать завершённым."
            )
        return result
    async def classify_nsfw_image(self, path: str) -> dict:
        """Return a calibrated 0..100 visual risk score and confidence for one frame."""
        from PIL import Image, ImageOps
        buffer = BytesIO()
        with Image.open(path) as source:
            image = ImageOps.exif_transpose(source)
            image.thumbnail((1280, 1280))
            if image.mode not in ("RGB", "L"):
                image = image.convert("RGB")
            image.save(buffer, format="JPEG", quality=82, optimize=True)
        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
        prompt = (
            "Оцени только видимое содержание этого изображения для приватного архива. "
            "Верни строго JSON: nsfw_score (0..100), confidence (0..1), category, reason. "
            "category должна быть одной из safe, beach_sport, art, meme, erotic, explicit. "
            "0 означает полностью безопасное содержание; 100 означает явную сексуальную наготу. "
            "Не считай обычный пляж, купальники, спорт, медицинские изображения, картины, "
            "скриншоты, мемы или обнажённые плечи явным контентом 18+. "
            "Для эротики без явной наготы используй умеренный балл. "
            "Высокий балл ставь только при однозначно видимом явном контенте. "
            "confidence — уверенность именно в оценке."
        )
        raw = await self.generate(prompt, settings.vision_model, [encoded])
        data = self.parse_json(raw)
        score = data.get("nsfw_score", data.get("score"))
        if score is None:
            # Backward compatibility is allowed only when the legacy key is explicit in the raw JSON.
            if '"adult_content"' not in raw and "'adult_content'" not in raw:
                raise RuntimeError("Ollama Vision не вернула nsfw_score.")
            score = 90 if bool(data.get("adult_content")) else 0
        confidence = data.get("confidence", data.get("nsfw_confidence", data.get("adult_confidence", 0)))
        try:
            confidence = float(confidence or 0)
            if confidence > 1:
                confidence /= 100.0
        except (TypeError, ValueError):
            confidence = 0.0
        if not 0.0 < confidence <= 1.0:
            raise RuntimeError("Ollama Vision не вернула корректную уверенность.")
        return {
            "score": max(0.0, min(100.0, float(score))),
            "confidence": confidence,
            "category": str(data.get("category") or "unknown").strip().casefold(),
            "reason": str(data.get("reason") or data.get("adult_reason") or "")[:500],
        }

    @staticmethod
    def parse_json(raw:str):
        if not raw: return {'description':'','objects':[],'tags':[],'scene':'','visible_text':''}
        try:
            start=raw.find('{'); end=raw.rfind('}')+1
            data=json.loads(raw[start:end]) if start>=0 and end>start else None
            if isinstance(data,dict):
                for key,default in [('description',''),('objects',[]),('tags',[]),('scene',''),('media_type',''),('visible_text',''),('adult_content',False),('adult_confidence',0.0),('adult_reason','')]: data.setdefault(key,default)
                return data
        except Exception: pass
        return {'description':raw.strip(),'objects':[],'tags':[],'scene':'','media_type':'','visible_text':'','adult_content':False,'adult_confidence':0.0,'adult_reason':''}
    async def embed(self,text:str,model:str|None=None):
        selected_model=model or settings.embedding_model
        async with httpx.AsyncClient(timeout=180) as client:
            try:
                response=await client.post(f'{self.base}/api/embed',json={'model':selected_model,'input':text,'keep_alive':self.keep_alive})
                response.raise_for_status()
                data=response.json()
                embeddings=data.get('embeddings') or []
                if not embeddings: raise RuntimeError('Ollama не вернула embedding. Проверь embedding-модель.')
                self.api_compatibility=getattr(self,'api_compatibility','native-api')
                return embeddings[0]
            except httpx.HTTPStatusError as native_error:
                if not self._is_missing_endpoint(native_error):
                    raise
            response=await client.post(f'{self.base}/v1/embeddings',json={'model':selected_model,'input':text})
            response.raise_for_status()
            data=response.json()
            items=data.get('data') or []
            vector=items[0].get('embedding') if items and isinstance(items[0],dict) else None
            if not vector:
                raise RuntimeError('Ollama OpenAI-compatible API не вернул embedding. Проверь embedding-модель.')
            self.api_compatibility='openai-embeddings-fallback'
            return vector
    async def pull(self,name:str):
        async with httpx.AsyncClient(timeout=None) as client:
            response=await client.post(f'{self.base}/api/pull',json={'name':name,'stream':False},timeout=None)
            response.raise_for_status(); return response.json()
    async def unload(self,name:str):
        async with httpx.AsyncClient(timeout=30) as client:
            response=await client.post(f'{self.base}/api/generate',json={'model':name,'keep_alive':0,'prompt':'','stream':False})
            if response.status_code == 404:
                response=await client.post(f'{self.base}/api/chat',json={
                    'model':name,'messages':[{'role':'user','content':''}],
                    'keep_alive':0,'stream':False
                })
            response.raise_for_status()
            return response.json()
    async def chat(self,messages:list[dict],model:str|None=None):
        selected_model=model or settings.text_model
        async with httpx.AsyncClient(timeout=300) as client:
            try:
                response=await client.post(f'{self.base}/api/chat',json={'model':selected_model,'messages':messages,'stream':False,'keep_alive':self.keep_alive,'options':{'temperature':0.2}})
                response.raise_for_status()
                return response.json().get('message',{}).get('content','')
            except httpx.HTTPStatusError as native_error:
                if not self._is_missing_endpoint(native_error):
                    raise
            response=await client.post(f'{self.base}/v1/chat/completions',json={
                'model':selected_model,'messages':messages,'stream':False,'temperature':0.2
            })
            response.raise_for_status()
            return response.json().get('choices',[{}])[0].get('message',{}).get('content','')
