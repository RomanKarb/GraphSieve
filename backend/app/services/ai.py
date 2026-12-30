# SPDX-License-Identifier: GPL-3.0-only
import asyncio, base64, gc, json, logging, re, time
from collections import deque
from io import BytesIO
from pathlib import Path
import httpx
from app.core.config import settings

logger = logging.getLogger(__name__)

_OLLAMA_INFERENCE_SEMAPHORE = asyncio.Semaphore(1)
_THINKING_CAPABILITY_CACHE: dict[str, tuple[float, bool]] = {}
_THINKING_CAPABILITY_TTL = 1800.0
_THINKING_MODEL_PREFIXES = ("qwen3", "qwq", "deepseek-r1", "gpt-oss", "magistral", "command-a")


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
        value = str(getattr(settings, "ollama_keep_alive", "15m") or "15m")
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

    async def _model_supports_thinking(self, client, model: str) -> bool:
        """Read Ollama's advertised thinking capability, cached per model."""
        key = str(model or "").strip().casefold()
        now = time.monotonic()
        cached = _THINKING_CAPABILITY_CACHE.get(key)
        if cached and now - cached[0] < _THINKING_CAPABILITY_TTL:
            return cached[1]

        supports = key.startswith(_THINKING_MODEL_PREFIXES)
        try:
            response = await client.post(f"{self.base}/api/show", json={"model": model})
            response.raise_for_status()
            metadata = response.json().get("thinking")
            values = metadata.get("values") if isinstance(metadata, dict) else None
            if isinstance(values, list):
                # Ollama uses [false] for models that explicitly do not support thinking.
                supports = any(
                    value is True
                    or (isinstance(value, str) and value.strip().casefold() not in {"false", "off", "none", "0"})
                    for value in values
                )
        except Exception:
            # Keep custom/remote Ollama gateways usable when /api/show is unavailable.
            pass

        if len(_THINKING_CAPABILITY_CACHE) >= 128:
            stale = [
                name for name, (timestamp, _value) in _THINKING_CAPABILITY_CACHE.items()
                if now - timestamp >= _THINKING_CAPABILITY_TTL
            ]
            for name in stale:
                _THINKING_CAPABILITY_CACHE.pop(name, None)
            if len(_THINKING_CAPABILITY_CACHE) >= 128:
                _THINKING_CAPABILITY_CACHE.pop(next(iter(_THINKING_CAPABILITY_CACHE)))
        _THINKING_CAPABILITY_CACHE[key] = (now, supports)
        return supports

    async def generate(
        self,
        prompt: str,
        model: str | None = None,
        images: list[str] | None = None,
        options: dict | None = None,
        thinking_role: str = "assistant",
        stream_context: dict | None = None,
        thinking_override: bool | None = None,
    ):
        """Stream Ollama output while serializing all inference requests.

        Only the current request's rolling token tail is retained for live UI;
        complete output is assembled transiently because callers need to parse it.
        """
        selected_model = model or settings.text_model
        role_fields = {
            "vision": "vision_thinking",
            "assistant": "assistant_thinking",
            "grouping": "grouping_thinking",
        }
        requested_thinking = (
            bool(thinking_override) if thinking_override is not None
            else bool(getattr(settings, role_fields.get(thinking_role, "assistant_thinking"), False))
        )
        generation_options = dict(options or {})
        generation_options["temperature"] = 0.2
        if thinking_role == "vision":
            generation_options["num_ctx"] = 2048

        started_at = time.time()
        context = dict(stream_context or {})
        media_id = context.get("media_id")
        file_name = context.get("file_name") or context.get("filename") or ""
        is_final = bool(context.get("is_final", True))
        token_tail = deque(maxlen=12)
        response_parts: list[str] = []
        succeeded = False

        async def publish(kind: str, **fields):
            if not stream_context:
                return
            try:
                from app.services.realtime import hub
                await hub.publish({
                    "type": f"ollama.generation.{kind}",
                    "media_id": media_id,
                    "file_name": file_name,
                    "generation_started_at": started_at,
                    "started_at": started_at,
                    "is_final": is_final,
                    **fields,
                })
            except Exception:
                # A disconnected UI must never fail local media analysis.
                pass

        async def on_fragment(fragment: str, is_thinking: bool = False):
            if not fragment:
                return
            if is_thinking:
                token_tail.append(fragment)
            else:
                response_parts.append(fragment)
                token_tail.append(fragment)
            await publish(
                "token",
                token=fragment,
                thinking=is_thinking,
                tail="".join(token_tail),
            )

        async def consume_native(client, url: str, request_payload: dict, mode: str):
            async with client.stream("POST", url, json=request_payload) as response:
                if response.status_code >= 400:
                    await response.aread()
                    response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except (TypeError, ValueError):
                        continue
                    if item.get("error"):
                        raise RuntimeError(str(item["error"]))
                    if mode == "generate":
                        await on_fragment(str(item.get("thinking") or ""), True)
                        await on_fragment(str(item.get("response") or ""), False)
                    else:
                        message = item.get("message") or {}
                        await on_fragment(str(message.get("thinking") or ""), True)
                        await on_fragment(str(message.get("content") or ""), False)
                    if item.get("done"):
                        break
            return "".join(response_parts)

        async def consume_openai(client, url: str, request_payload: dict):
            async with client.stream("POST", url, json=request_payload) as response:
                if response.status_code >= 400:
                    await response.aread()
                    response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data or data == "[DONE]":
                        continue
                    try:
                        item = json.loads(data)
                        delta = (item.get("choices") or [{}])[0].get("delta") or {}
                    except (TypeError, ValueError, IndexError):
                        continue
                    await on_fragment(str(delta.get("reasoning_content") or delta.get("thinking") or ""), True)
                    await on_fragment(str(delta.get("content") or ""), False)
            return "".join(response_parts)

        await publish("started", model=selected_model)
        try:
            async with _OLLAMA_INFERENCE_SEMAPHORE:
                async with httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=15.0)) as client:
                    thinking_supported = await self._model_supports_thinking(client, selected_model)
                    thinking = requested_thinking and thinking_supported
                    generation_options["num_predict"] = max(64, min(1200, int(generation_options.get("num_predict") or (1200 if thinking else 400))))
                    system_prompt = "/no_think" if not thinking else ""
                    payload = {
                        "model": selected_model,
                        "prompt": prompt,
                        "think": thinking,
                        "stream": True,
                        "keep_alive": self.keep_alive,
                        "options": generation_options,
                    }
                    if system_prompt:
                        payload["system"] = system_prompt
                    if images:
                        payload["images"] = images
                    native_status = None
                    chat_status = None
                    try:
                        result = await consume_native(
                            client, f"{self.base}/api/generate", payload, "generate"
                        )
                        self.api_compatibility = "native-generate-stream"
                        succeeded = True
                        return result
                    except httpx.HTTPStatusError as exc:
                        body = (exc.response.text or "").strip()[:1200]
                        if self._is_model_not_found(exc):
                            raise RuntimeError(
                                f"Модель Ollama '{selected_model}' не найдена на сервере {self.base}. "
                                f"Ответ: {body or 'HTTP 404'}"
                            ) from exc
                        if not self._is_missing_endpoint(exc):
                            raise RuntimeError(
                                f"Ollama API {self.base}/api/generate вернул HTTP "
                                f"{exc.response.status_code}: {body or 'сервер не передал пояснение'}"
                            ) from exc
                        native_status = exc.response.status_code

                    chat_payload = {
                        "model": selected_model,
                        "messages": (
                            [{"role": "system", "content": system_prompt}] if system_prompt else []
                        ) + [{"role": "user", "content": prompt, "images": images or []}],
                        "think": thinking,
                        "stream": True,
                        "keep_alive": self.keep_alive,
                        "options": generation_options,
                    }
                    try:
                        result = await consume_native(
                            client, f"{self.base}/api/chat", chat_payload, "chat"
                        )
                        self.api_compatibility = "native-chat-stream-fallback"
                        succeeded = True
                        return result
                    except httpx.HTTPStatusError as exc:
                        body = (exc.response.text or "").strip()[:1200]
                        if self._is_model_not_found(exc):
                            raise RuntimeError(
                                f"Модель Ollama '{selected_model}' не найдена на сервере {self.base}. "
                                f"Ответ: {body or 'HTTP 404'}"
                            ) from exc
                        if not self._is_missing_endpoint(exc):
                            raise RuntimeError(
                                f"Ollama API {self.base}/api/chat вернул HTTP "
                                f"{exc.response.status_code}: {body or 'сервер не передал пояснение'}"
                            ) from exc
                        chat_status = exc.response.status_code

                    image_content = [{"type": "text", "text": prompt}]
                    for encoded in images or []:
                        image_content.append({
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{encoded}"},
                        })
                    openai_payload = {
                        "model": selected_model,
                        "messages": (
                            [{"role": "system", "content": system_prompt}] if system_prompt else []
                        ) + [{
                            "role": "user",
                            "content": image_content if images else prompt,
                        }],
                        "stream": True,
                        "temperature": generation_options["temperature"],
                        "max_tokens": generation_options["num_predict"],
                    }
                    try:
                        result = await consume_openai(
                            client, f"{self.base}/v1/chat/completions", openai_payload
                        )
                    except httpx.HTTPStatusError as exc:
                        body = (exc.response.text or "").strip()[:1200]
                        raise RuntimeError(
                            f'Ollama не предоставляет рабочий endpoint генерации для модели "{selected_model}". '
                            f"/api/generate вернул HTTP {native_status}; /api/chat вернул HTTP {chat_status}; "
                            f"/v1/chat/completions вернул HTTP {exc.response.status_code}. "
                            f"Последний ответ сервера: {body or 'без тела ответа'}."
                        ) from exc
                    self.api_compatibility = "openai-chat-stream-fallback"
                    succeeded = True
                    return result
        except Exception as exc:
            await publish("failed", error=str(exc)[:500], elapsed_seconds=max(0.0, time.time() - started_at))
            raise
        finally:
            elapsed = max(0.0, time.time() - started_at)
            if succeeded:
                await publish("completed", elapsed_seconds=elapsed, tail="".join(token_tail))
            token_tail.clear()
    async def describe_image(self,path:str,context:str='',media_id:int|None=None,file_name:str|None=None,is_final:bool=True):
        """Describe the original or developed RAW using a bounded in-memory JPEG."""
        from app.services.media_preview import prepare_media_image_bytes
        from app.services.media_preview import should_collect_image_garbage
        collect_large_image = should_collect_image_garbage(path)
        image_bytes = prepare_media_image_bytes(path, "vision")
        encoded = base64.b64encode(image_bytes).decode("ascii")
        del image_bytes
        base_prompt=(
            "Проанализируй изображение для личного архива. Отвечай по-русски строго одним JSON-объектом. "
            "Поля: description (1–3 содержательных предложения о видимой сцене), objects (массив конкретных объектов), "
            "tags (3–8 коротких тегов), scene (тип сцены), media_type (один тип: скриншот, документ, портрет, "
            "пейзаж, мем, игровой скриншот, фото, видео), visible_text (только уверенно читаемый текст), "
            "adult_content (true только при явной наготе/сексуальном контенте для взрослых; купальники, обычная одежда, "
            "медицинские/художественные изображения сами по себе не считаются 18+), adult_confidence (число 0..1), "
            "adult_reason (коротко по-русски). Если сцена простая, всё равно заполни description и scene. "
            "Не возвращай пустой объект и не используй Markdown. Учитывай имя файла и контекст каталога как подсказки, "
            "но не считай их доказательством содержимого. Не называй людей по имени, не угадывай точное место и дату. "
            "Отделяй факт от предположения.\n"
            f"Контекст из имени и пути файла: {context or Path(path).name}"
        )
        try:
            last_raw = ""
            for attempt in range(2):
                prompt = base_prompt if attempt == 0 else (
                    "Предыдущая попытка не вернула содержательный ответ. Повтори анализ изображения. "
                    "Верни ровно JSON с непустыми полями description и scene, даже если на фото обычный "
                    "или простой объект. Не объясняй ход рассуждений и не возвращай пустые массивы вместо описания.\n"
                    + base_prompt
                )
                if attempt == 0:
                    last_raw=await self.generate(
                        prompt, settings.vision_model, [encoded],
                        options={'temperature': 0.1, 'num_ctx': 2048, 'num_predict': 512},
                        thinking_role='vision',
                        thinking_override=False,
                        stream_context={
                            'media_id': media_id, 'file_name': file_name or Path(path).name,
                            'is_final': False,
                        },
                    )
                else:
                    # An HTTP 200 empty stream from /api/generate must not be
                    # treated as the only possible response. Retry via Ollama's
                    # image-capable /api/chat route with the same bounded pixels.
                    try:
                        last_raw=await self.chat(
                            [{'role':'user','content':prompt,'images':[encoded]}],
                            model=settings.vision_model, think=False,
                            options={'temperature':0.1,'num_ctx':2048,'num_predict':512},
                        )
                    except Exception:
                        # Some older multimodal models expose only /api/generate.
                        last_raw=await self.generate(
                            prompt, settings.vision_model, [encoded],
                            options={'temperature': 0.1, 'num_ctx': 2048, 'num_predict': 512},
                            thinking_role='vision',
                            thinking_override=False,
                            stream_context={
                                'media_id': media_id, 'file_name': file_name or Path(path).name,
                                'is_final': is_final,
                            },
                        )
                result = self.parse_json(last_raw)
                meaningful = any((
                    str(result.get("description") or "").strip(),
                    str(result.get("scene") or "").strip(),
                    any(str(value).strip() for value in (result.get("objects") or [])),
                    any(str(value).strip() for value in (result.get("tags") or [])),
                    str(result.get("visible_text") or "").strip(),
                ))
                if meaningful:
                    return result
                logger.warning(
                    "Ollama Vision вернула пустой/неполный ответ: model=%s attempt=%s/2 chars=%s api=%s file=%s",
                    settings.vision_model, attempt + 1, len(str(last_raw or "")),
                    getattr(self, "api_compatibility", "unknown"), file_name or Path(path).name,
                )
            raise RuntimeError(
                f"Ollama Vision ({settings.vision_model}) вернула пустой результат после 2 попыток "
                f"(ответ последней попытки: {len(str(last_raw or ''))} символов). "
                "Этап 4/7 оставлен незавершённым; следующий этап не запускается."
            )
        finally:
            del encoded
            if collect_large_image:
                gc.collect()

    async def classify_nsfw_image(self, path: str) -> dict:
        """Return a calibrated 0..100 visual risk score from a bounded source render."""
        from app.services.media_preview import prepare_media_image_bytes
        from app.services.media_preview import should_collect_image_garbage
        collect_large_image = should_collect_image_garbage(path)
        image_bytes = prepare_media_image_bytes(path, "nudenet")
        encoded = base64.b64encode(image_bytes).decode("ascii")
        del image_bytes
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
        try:
            raw = await self.generate(
                prompt, settings.vision_model, [encoded],
                options={'temperature': 0.2, 'num_ctx': 2048, 'num_predict': 384},
                thinking_role='vision',
            )
            data = self.parse_json(raw)
            score = data.get("nsfw_score", data.get("score"))
            if score is None:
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
        finally:
            del encoded
            if collect_large_image:
                gc.collect()

    @staticmethod
    def parse_json(raw:str):
        if not raw: return {'description':'','objects':[],'tags':[],'scene':'','visible_text':''}
        # Qwen3/Qwen3.5 may prepend private reasoning; never feed it to JSON parsing.
        raw = re.sub(r'(?is)<think>.*?</think>', '', str(raw)).strip()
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
    async def chat(
        self, messages:list[dict], model:str|None=None, *,
        think:bool|None=None, options:dict|None=None,
    ):
        selected_model=model or settings.text_model
        chat_options={'temperature':0.2, **dict(options or {})}
        payload={
            'model':selected_model,'messages':messages,'stream':False,
            'keep_alive':self.keep_alive,'options':chat_options,
        }
        if think is not None:
            payload['think']=bool(think)
        async with httpx.AsyncClient(timeout=300) as client:
            try:
                response=await client.post(f'{self.base}/api/chat',json=payload)
                response.raise_for_status()
                return response.json().get('message',{}).get('content','')
            except httpx.HTTPStatusError as native_error:
                if not self._is_missing_endpoint(native_error):
                    raise
            response=await client.post(f'{self.base}/v1/chat/completions',json={
                'model':selected_model,'messages':messages,'stream':False,
                'temperature':float(chat_options.get('temperature',0.2)),
            })
            response.raise_for_status()
            return response.json().get('choices',[{}])[0].get('message',{}).get('content','')
