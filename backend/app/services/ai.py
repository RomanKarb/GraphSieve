# SPDX-License-Identifier: GPL-3.0-only
import asyncio, base64, gc, json, logging, math, re, time, threading
from contextlib import asynccontextmanager
from collections import deque
from io import BytesIO
from pathlib import Path
import httpx
from app.core.config import settings
from app.services.modules import module_registry, normalize_ollama_base_url, ollama_uses_environment_proxy

logger = logging.getLogger(__name__)

_OLLAMA_INFERENCE_LOCK = threading.Lock()


@asynccontextmanager
async def _ollama_inference_slot():
    """Serialize Ollama requests across loops without blocking an event loop."""
    while not _OLLAMA_INFERENCE_LOCK.acquire(blocking=False):
        await asyncio.sleep(0.025)
    try:
        yield
    finally:
        _OLLAMA_INFERENCE_LOCK.release()


def ensure_str(value, default: str = "", max_length: int | None = None) -> str:
    """Convert arbitrary model output into a useful bounded string without repr(dict)."""
    if value is None:
        text = default
    elif isinstance(value, str):
        text = value
    elif isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, (int, float)):
        text = str(value)
    elif isinstance(value, dict):
        preferred = ("text", "content", "value", "description", "name", "label", "title", "reason", "transcript")
        selected = next((value.get(key) for key in preferred if value.get(key) is not None), None)
        if selected is not None:
            text = ensure_str(selected, default=default)
        else:
            ignored = {"bbox", "bbox_2d", "position", "coordinates", "x", "y", "width", "height"}
            parts = [ensure_str(item) for key, item in value.items() if str(key).casefold() not in ignored and item is not None]
            text = " ".join(part for part in parts if part)
    elif isinstance(value, (list, tuple, set)):
        text = " ".join(part for part in (ensure_str(item) for item in value) if part)
    else:
        try:
            text = str(value)
        except Exception:
            text = default
    text = " ".join(str(text or "").replace("\x00", " ").split())
    if max_length is not None:
        text = text[:max(0, int(max_length))]
    return text


def ensure_list_of_str(value, *, max_items: int = 24, item_limit: int = 120) -> list[str]:
    """Normalize scalar, CSV, nested list and object-shaped tag/object values."""
    if value is None:
        return []
    if isinstance(value, dict):
        for key in ("items", "values", "tags", "objects", "keywords", "names"):
            if isinstance(value.get(key), (list, tuple, set, str)):
                return ensure_list_of_str(value[key], max_items=max_items, item_limit=item_limit)
        preferred = ("name", "label", "text", "content", "value", "object", "tag", "title")
        selected = next((value.get(key) for key in preferred if value.get(key) is not None), None)
        raw_items = [selected] if selected is not None else [
            item for key, item in value.items()
            if str(key).casefold() not in {"bbox", "bbox_2d", "position", "coordinates", "x", "y", "width", "height"}
        ]
    elif isinstance(value, str):
        raw_items = re.split(r"[,;|\n\r]+", value)
    elif isinstance(value, (list, tuple, set)):
        raw_items = list(value)
    else:
        raw_items = [value]
    result: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        if isinstance(item, (list, tuple, set)):
            candidates = ensure_list_of_str(item, max_items=max_items, item_limit=item_limit)
        elif isinstance(item, dict):
            label = ensure_str(item, max_length=item_limit)
            candidates = [label] if label else []
        else:
            label = ensure_str(item, max_length=item_limit)
            candidates = [ensure_str(part, max_length=item_limit) for part in re.split(r"[,;|\n\r]+", label)] if label else []
        for candidate in candidates:
            candidate = ensure_str(candidate, max_length=item_limit)
            key = candidate.casefold()
            if candidate and key not in seen:
                seen.add(key)
                result.append(candidate)
            if len(result) >= max(1, int(max_items)):
                return result
    return result


def ensure_bool(value, default: bool = False) -> bool:
    """Parse booleans from JSON scalars, numeric values and common natural-language forms."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return bool(value)
    if isinstance(value, dict):
        for key in ("value", "enabled", "adult_content", "is_adult", "text"):
            if key in value:
                return ensure_bool(value[key], default)
        return default
    text = ensure_str(value).casefold()
    if text in {"1", "true", "yes", "y", "да", "истина", "enabled", "on"}:
        return True
    if text in {"0", "false", "no", "n", "нет", "ложь", "disabled", "off", ""}:
        return False if text else default
    return default


def ensure_float(value, default: float = 0.0, minimum: float | None = None, maximum: float | None = None) -> float:
    """Convert model numbers defensively; reject NaN/Inf and clamp known score ranges."""
    if isinstance(value, dict):
        for key in ("value", "score", "confidence", "number", "text"):
            if key in value:
                return ensure_float(value[key], default, minimum, maximum)
        return default
    if isinstance(value, (list, tuple)):
        value = value[0] if value else default
    try:
        number = float(str(value).strip().replace(",", ".")) if value is not None else float(default)
    except (TypeError, ValueError, OverflowError):
        number = float(default)
    if not math.isfinite(number):
        number = float(default)
    if minimum is not None:
        number = max(float(minimum), number)
    if maximum is not None:
        number = min(float(maximum), number)
    return number


def sanitize_llm_value(value, key: str = "", depth: int = 0):
    """Recursively sanitize every JSON field while preserving nested object/list shape."""
    field = ensure_str(key).casefold()
    if depth > 10:
        return ensure_str(value, max_length=4000)
    if field in {"tags", "objects", "keywords", "names", "categories", "labels", "items"}:
        return ensure_list_of_str(value, max_items=64, item_limit=500)
    if field in {"adult_content", "is_adult", "is_nsfw", "enabled", "is_enabled", "voice_present"} or field.endswith(("_content", "_enabled", "_present")):
        return ensure_bool(value)
    if field in {"confidence", "adult_confidence", "nsfw_confidence", "threshold"} or field.endswith(("_confidence", "_threshold")):
        return ensure_float(value, 0.0, 0.0, 1.0)
    if field in {"score", "nsfw_score", "adult_score"} or field.endswith("_score"):
        return ensure_float(value, 0.0, 0.0, 100.0)
    if field in {"bpm", "tempo"}:
        return ensure_float(value, 0.0, 0.0, 400.0)
    if field in {
        "description", "scene", "semantic_note", "media_type", "visible_text",
        "adult_reason", "genre", "mood", "audio_type", "name", "label",
        "title", "text", "content", "reason", "category", "summary",
    }:
        return ensure_str(value, max_length=12000)
    if isinstance(value, dict):
        clean = {}
        for child_key, child_value in value.items():
            safe_key = ensure_str(child_key, max_length=120)
            if safe_key:
                clean[safe_key] = sanitize_llm_value(child_value, safe_key, depth + 1)
        return clean
    if isinstance(value, (list, tuple)):
        return [sanitize_llm_value(item, "", depth + 1) for item in list(value)[:256]]
    if isinstance(value, str):
        return ensure_str(value, max_length=12000)
    if isinstance(value, float):
        return ensure_float(value, 0.0)
    if value is None or isinstance(value, (bool, int)):
        return value
    return ensure_str(value, max_length=12000)


def normalize_llm_payload(payload, *, fallback_description: str = "") -> dict:
    """Canonical schema used by every media path before touching SQL/embeddings/graph."""
    if not isinstance(payload, dict):
        payload = {"description": payload}
    result = {
        ensure_str(key, max_length=120): sanitize_llm_value(value, ensure_str(key, max_length=120))
        for key, value in payload.items()
        if ensure_str(key, max_length=120)
    }
    result["description"] = ensure_str(result.get("description"), default=fallback_description, max_length=12000)
    result["objects"] = ensure_list_of_str(result.get("objects"), max_items=24, item_limit=160)
    result["tags"] = ensure_list_of_str(result.get("tags"), max_items=32, item_limit=100)
    for key, limit in (
        ("scene", 255), ("semantic_note", 500), ("media_type", 80),
        ("visible_text", 12000), ("adult_reason", 1000), ("genre", 255),
        ("mood", 255), ("audio_type", 80), ("artist", 512), ("album", 512),
        ("title", 512), ("category", 120), ("reason", 1000),
    ):
        result[key] = ensure_str(result.get(key), max_length=limit)
    result["adult_content"] = ensure_bool(result.get("adult_content"), False)
    result["adult_confidence"] = ensure_float(result.get("adult_confidence"), 0.0, 0.0, 1.0)
    if "confidence" in result:
        result["confidence"] = ensure_float(result.get("confidence"), 0.0, 0.0, 1.0)
    if "bpm" in result:
        result["bpm"] = ensure_float(result.get("bpm"), 0.0, 0.0, 400.0)
    if "nsfw_score" in result or "score" in result:
        score_key = "nsfw_score" if "nsfw_score" in result else "score"
        result[score_key] = ensure_float(result.get(score_key), 0.0, 0.0, 100.0)
    if "nsfw_confidence" in result:
        result["nsfw_confidence"] = ensure_float(result.get("nsfw_confidence"), 0.0, 0.0, 1.0)
    result["_parse_quality"] = ensure_str(result.get("_parse_quality"), default="complete", max_length=24) or "complete"
    return result


def _strip_thinking_blocks(raw: str) -> str:
    """Remove complete and truncated Qwen/Ollama thinking blocks and markdown fences."""
    value = ensure_str(raw, max_length=200000)
    value = re.sub(r"(?is)<think>.*?</think>", "", value)
    value = re.sub(r"(?is)<think>.*$", "", value)
    fence = chr(96) * 3
    value = re.sub(r"(?im)^\s*" + re.escape(fence) + r"(?:json|javascript|js)?\s*$", "", value)
    value = re.sub(r"(?m)^\s*" + re.escape(fence) + r"\s*$", "", value)
    return value.strip()


def _extract_balanced_json(text: str) -> str:
    """Extract the first JSON object while respecting escaped quotes and nested arrays."""
    start = text.find("{")
    if start < 0:
        return ""
    in_string = False
    escaped = False
    depth = 0
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                lookahead = index + 1
                while lookahead < len(text) and text[lookahead].isspace():
                    lookahead += 1
                following = text[lookahead] if lookahead < len(text) else ""
                if following in {",", "}", "]", ":"} or not following:
                    in_string = False
        else:
            if char == '"':
                in_string = True
            elif char in "{[":
                depth += 1
            elif char in "}]":
                depth -= 1
                if depth <= 0:
                    return text[start:index + 1]
    fragment = text[start:]
    fragment = re.sub(r",\s*([}\]])", r"\1", fragment)
    stack = []
    in_string = False
    escaped = False
    for char in fragment:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == "{":
            stack.append("}")
        elif char == "[":
            stack.append("]")
        elif char in "}]":
            if stack and stack[-1] == char:
                stack.pop()
    if in_string:
        fragment += '"'
    fragment = re.sub(r",\s*([}\]])", r"\1", fragment)
    return fragment + "".join(reversed(stack))


def _regex_recover_payload(text: str) -> dict:
    """Last-resort field recovery when the original JSON cannot be decoded."""
    recovered = {}
    def string_field(name: str) -> str:
        match = re.search(rf'["\']{re.escape(name)}["\']\s*:\s*["\']', text, re.IGNORECASE)
        if not match:
            return ""
        start = match.end()
        value = []
        escaped = False
        for index in range(start, min(len(text), start + 12000)):
            char = text[index]
            if escaped:
                value.append(char)
                escaped = False
            elif char == "\\":
                value.append(char)
                escaped = True
            elif char == '"':
                lookahead = index + 1
                while lookahead < len(text) and text[lookahead].isspace():
                    lookahead += 1
                if lookahead >= len(text) or text[lookahead] in ",}]":
                    break
                value.append(char)
            else:
                value.append(char)
        return ensure_str("".join(value).replace("\\n", " "), max_length=12000)
    for field in ("description", "scene", "semantic_note", "media_type", "visible_text", "adult_reason", "genre", "mood", "audio_type"):
        value = string_field(field)
        if value:
            recovered[field] = value
    for field in ("tags", "objects"):
        match = re.search(rf'["\']{field}["\']\s*:\s*(\[[^]]*?\]|["\'][^"\']*["\'])', text, re.IGNORECASE | re.DOTALL)
        if match:
            raw_items = match.group(1).strip("[] \t\r\n\"'")
            # Malformed model arrays often contain unescaped or mismatched quotes.
            raw_items = re.sub(r"""(?<!\\)["']""", "", raw_items)
            recovered[field] = ensure_list_of_str(raw_items, max_items=24)
    bool_match = re.search(r'["\']adult_content["\']\s*:\s*(true|false|1|0|yes|no|да|нет)', text, re.IGNORECASE)
    if bool_match:
        recovered["adult_content"] = ensure_bool(bool_match.group(1))
    float_match = re.search(r'["\']adult_confidence["\']\s*:\s*([-+]?\d+(?:[.,]\d+)?)', text, re.IGNORECASE)
    if float_match:
        recovered["adult_confidence"] = ensure_float(float_match.group(1), 0.0, 0.0, 1.0)
    return recovered


def safe_json_loads(value, default=None):
    """Decode persisted JSON defensively; corrupt legacy rows never crash a worker."""
    if isinstance(value, (dict, list, int, float, bool)) or value is None:
        return value if value is not None else default
    text = ensure_str(value, max_length=2_000_000)
    if not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError, json.JSONDecodeError):
        logger.warning("Corrupt persisted JSON field sanitized as raw text (chars=%s)", len(text), exc_info=True)
        return text[:20000] if isinstance(default, list) else default


def fallback_media_payload(path: str | Path, context: str = "", raw: str = "", reason: str = "") -> dict:
    """Create durable minimal metadata if Vision is blank, malformed or unavailable."""
    clean_raw = _strip_thinking_blocks(raw)
    raw_description = clean_raw if clean_raw and "{" not in clean_raw[:80] else ""
    file_path = Path(str(path or ""))
    stem = ensure_str(file_path.stem, default="Медиафайл", max_length=180)
    folder = ensure_str(file_path.parent.name, default="", max_length=120)
    description = raw_description or f"Файл «{stem}»" + (f" из каталога «{folder}»." if folder else ".")
    tags = ensure_list_of_str([stem.replace("_", " ").replace("-", " "), folder], max_items=8, item_limit=80)
    if not tags:
        tags = ["медиафайл"]
    return normalize_llm_payload({
        "description": description, "objects": [], "tags": tags, "scene": folder,
        "semantic_note": ensure_str(context, max_length=500) or folder or stem,
        "media_type": "", "visible_text": "", "adult_content": False,
        "adult_confidence": 0.0, "adult_reason": ensure_str(reason, max_length=500),
        "_parse_quality": "partial",
    }, fallback_description=description)


def _complete_json_object(raw: str) -> bool:
    """Return true as soon as the first complete top-level JSON object exists."""
    value = _strip_thinking_blocks(raw).lstrip()
    start = value.find("{")
    if start < 0:
        return False
    try:
        parsed, _end = json.JSONDecoder().raw_decode(value, start)
        return isinstance(parsed, dict)
    except json.JSONDecodeError:
        return False


class VisionAnalysisError(RuntimeError):
    """Terminal per-file Vision failure; preserve the raw model output for self-healing."""
    def __init__(self, message: str, raw_response: str = ""):
        super().__init__(message)
        self.raw_response = ensure_str(raw_response, max_length=20000)


VISION_FILE_TIMEOUT_SECONDS = 45.0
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

def ollama_model_entry_name(item) -> str:
    """Read model identifiers across native Ollama and OpenAI-compatible payloads."""
    if isinstance(item, str):
        return item.strip()
    if not isinstance(item, dict):
        return ""
    for key in ("name", "model", "id", "model_name"):
        value = str(item.get(key) or "").strip()
        if value:
            return value
    return ""


def ollama_model_items(payload) -> list[dict] | None:
    """Normalize model rows without filtering by Vision/LLM tag naming conventions."""
    if isinstance(payload, list):
        raw_items = payload
    elif isinstance(payload, dict):
        raw_items = None
        for key in ("models", "data", "tags", "model_list"):
            candidate = payload.get(key)
            if isinstance(candidate, list):
                raw_items = candidate
                break
    else:
        raw_items = None
    if raw_items is None:
        return None

    normalized = []
    for item in raw_items:
        name = ollama_model_entry_name(item)
        if not name:
            continue
        row = dict(item) if isinstance(item, dict) else {}
        row["name"] = str(row.get("name") or name).strip()
        row["model"] = str(row.get("model") or name).strip()
        normalized.append(row)
    return normalized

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
        self.models_source = "/api/tags"
        self.models_warning = ""
        self.base = self.refresh_base()

    def trace(self, message: str, *, media_id=None, file_name: str | None = None, **fields):
        """Write an immediate console + backend.log trace for pipeline boundaries."""
        label = str(file_name or (f"media_id={media_id}" if media_id is not None else "без файла"))
        extras = " ".join(f"{key}={value}" for key, value in fields.items() if value is not None)
        line = f"[{time.strftime('%H:%M:%S')}] {message} | файл={label}"
        if media_id is not None:
            line += f" | media_id={media_id}"
        if extras:
            line += f" | {extras}"
        print(line, flush=True)
        logger.info("%s", line)

    def refresh_base(self) -> str:
        """Pick up and normalize the current URL from system/module settings."""
        value = settings.ollama_url
        try:
            registry_path = getattr(module_registry, "path", None)
            # The module registry is the explicit URL override when persisted;
            # otherwise model_config.json/settings remain authoritative.
            if registry_path and Path(registry_path).is_file():
                value = module_registry.state.get("ollama_url") or value
        except Exception:
            logger.debug("Could not read Ollama module URL override", exc_info=True)
        self.base = normalize_ollama_base_url(value)
        return self.base


    def _http_client(self, timeout):
        """Keep loopback Ollama traffic off system proxies; retain proxies for remote hosts."""
        return httpx.AsyncClient(
            timeout=timeout,
            trust_env=ollama_uses_environment_proxy(self.base),
        )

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
        # Keep active Ollama models resident between files; unload() explicitly sends 0.
        return -1

    async def models(self):
        """List installed models from Ollama without relying on process environment proxies."""
        self.base = self.refresh_base()
        last_error = None
        empty_tags_seen = False
        timeout = httpx.Timeout(30.0, connect=8.0)
        for attempt in range(3):
            try:
                async with self._http_client(timeout) as client:
                    response = await client.get(f"{self.base}/api/tags")
                    response.raise_for_status()
                    payload = response.json()
                    models = ollama_model_items(payload)
                    if models is None:
                        raise RuntimeError(
                            f"Некорректный ответ Ollama /api/tags: {str(payload)[:800]}"
                        )
                    if models:
                        self.models_source = "/api/tags"
                        self.models_warning = ""
                        logger.debug("Ollama returned %d installed models from /api/tags", len(models))
                        return models
                    empty_tags_seen = True
                    if attempt < 2:
                        await asyncio.sleep(0.8 * (attempt + 1))
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError,
                    httpx.HTTPStatusError, ValueError, RuntimeError) as exc:
                last_error = exc
                logger.warning(
                    "Ollama model-list request failed: endpoint=%s/api/tags attempt=%s/3 error=%s",
                    self.base, attempt + 1, exc,
                )
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500:
                    break
                if attempt < 2:
                    await asyncio.sleep(0.7 * (attempt + 1))

        # Keep the OpenAI-compatible route as a fallback for gateways that omit
        # the native tags API. No model-name/vision-tag heuristics are applied.
        try:
            self.base = self.refresh_base()
            async with self._http_client(httpx.Timeout(20.0, connect=8.0)) as client:
                response = await client.get(f"{self.base}/v1/models")
                response.raise_for_status()
                payload = response.json()
                normalized = ollama_model_items(payload)
                if normalized:
                    for item in normalized:
                        item.setdefault("size", 0)
                        item.setdefault(
                            "details",
                            {
                                "family": "Ollama model",
                                "parameter_size": "Размер не передан совместимым API",
                            },
                        )
                    self.models_source = "/v1/models (fallback)"
                    self.models_warning = "Список получен через совместимый API /v1/models."
                    return normalized
        except Exception as exc:
            last_error = last_error or exc

        if empty_tags_seen:
            self.models_source = "/api/tags"
            self.models_warning = (
                "Ollama ответила HTTP 200, но список моделей оказался пустым. "
                "Это не блокирует запросы к выбранной в настройках модели."
            )
            return []
        error = RuntimeError(
            f"Ollama не вернула список установленных моделей ({self.base}): {last_error}"
        )
        logger.error("Ollama model discovery failed at %s: %s", self.base, last_error, exc_info=last_error)
        raise error

    async def preflight(self, model: str | None = None):
        """Check API reachability only; the configured model is sent directly at inference time."""
        self.base = self.refresh_base()
        selected = str(model or settings.vision_model or "").strip()
        timeout = httpx.Timeout(12.0, connect=4.0)
        errors = []
        # Ollama normally exposes /api/version. Tags and OpenAI models are
        # compatibility fallbacks; an empty catalogue is not an API outage.
        for endpoint in ("/api/version", "/api/tags", "/v1/models"):
            try:
                async with self._http_client(timeout) as client:
                    response = await client.get(f"{self.base}{endpoint}")
                    response.raise_for_status()
                    return {
                        "ok": True,
                        "base_url": self.base,
                        "model": selected,
                        "models": [],
                        "health_endpoint": endpoint,
                    }
            except httpx.HTTPStatusError as exc:
                errors.append(f"{endpoint}: HTTP {exc.response.status_code}")
                continue
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                errors.append(f"{endpoint}: {type(exc).__name__}: {exc}")
                break
            except Exception as exc:
                errors.append(f"{endpoint}: {type(exc).__name__}: {exc}")
                break
        detail = "; ".join(errors) or "нет успешного HTTP endpoint"
        raise RuntimeError(
            f"Ollama API не отвечает по адресу {self.base}. "
            f"Проверены /api/version, /api/tags и /v1/models: {detail}"
        )

    async def running_models(self):
        """Return models currently resident in RAM/VRAM (Ollama /api/ps)."""
        self.base = self.refresh_base()
        async with self._http_client(httpx.Timeout(20.0, connect=8.0)) as client:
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
            # /api/show is optional for compatible gateways, but never hide why it failed.
            logger.warning(
                "Ollama /api/show capability probe failed for model=%s; using name-based fallback",
                model,
                exc_info=True,
            )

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
        response_format: str | dict | None = None,
    ):
        """Stream Ollama output while serializing all inference requests.

        Only the current request's rolling token tail is retained for live UI;
        complete output is assembled transiently because callers need to parse it.
        """
        self.base = self.refresh_base()
        selected_model = model or settings.text_model
        role_fields = {
            "vision": "vision_thinking",
            "assistant": "assistant_thinking",
            "grouping": "grouping_thinking",
        }
        requested_thinking = (
            bool(getattr(settings, role_fields.get(thinking_role, "assistant_thinking"), False))
            if thinking_override is None else bool(thinking_override)
        )
        generation_options = dict(options or {})
        generation_options["temperature"] = 0.2
        if thinking_role == "vision":
            generation_options["num_ctx"] = 8192
            generation_options["repeat_penalty"] = 1.25
            generation_options["repeat_last_n"] = 128
        else:
            generation_options.setdefault("num_ctx", 2048)
        # Apply the Vision budget only after /api/show confirms whether the selected
        # model actually supports thinking. Other workloads retain the 512-token cap.
        stop_sequences = generation_options.get("stop") or []
        if isinstance(stop_sequences, str):
            stop_sequences = [stop_sequences]
        generation_options["stop"] = list(dict.fromkeys([
            *[str(item) for item in stop_sequences if str(item)],
            "\n\n\n",
            "```",
        ]))

        started_at = time.time()
        context = dict(stream_context or {})
        media_id = context.get("media_id")
        file_name = context.get("file_name") or context.get("filename") or ""
        is_final = bool(context.get("is_final", True))
        token_tail = deque(maxlen=12)
        response_parts: list[str] = []
        succeeded = False
        request_started_at = time.monotonic()
        first_token_at: float | None = None
        stream_state = {
            "done": False,
            "done_reason": None,
            "eval_count": 0,
            "output_chunks": 0,
            "json_closed_early": False,
            "suppressed_thinking_chunks": 0,
        }

        def remember_stream_state():
            if stream_context is not None:
                stream_context["done_reason"] = (
                    stream_state["done_reason"]
                    or ("json_complete" if stream_state["json_closed_early"] else None)
                )
                stream_context["eval_count"] = stream_state["eval_count"]
                stream_context["elapsed_seconds"] = round(time.monotonic() - request_started_at, 3)

        thinking = False

        async def publish(kind: str, **fields):
            if not stream_context:
                return
            try:
                from app.services.realtime import hub
                await asyncio.wait_for(
                    hub.publish({
                        "type": f"ollama.generation.{kind}",
                        "media_id": media_id,
                        "file_name": file_name,
                        "generation_started_at": started_at,
                        "started_at": started_at,
                        "is_final": is_final,
                        **fields,
                    }),
                    timeout=2.5,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                # Realtime delivery is observational only; it must never hold inference.
                logger.exception(
                    "Ollama realtime event delivery failed: kind=%s media_id=%s file=%s",
                    kind, media_id, file_name,
                )

        async def on_fragment(fragment: str, is_thinking: bool = False):
            nonlocal first_token_at
            if not fragment:
                return
            if first_token_at is None:
                first_token_at = time.monotonic()
                self.trace(
                    "-> Получен первый токен",
                    media_id=media_id,
                    file_name=file_name,
                    ttft_seconds=round(first_token_at - request_started_at, 3),
                    thinking=is_thinking,
                )
            stream_state["output_chunks"] += 1
            if is_thinking and not thinking:
                # A few Ollama/model combinations still emit a separate thinking
                # channel when think=false. Never expose it as [THINKING] in the UI.
                stream_state["suppressed_thinking_chunks"] += 1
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

        async def consume_native(client, url: str, request_payload: dict, mode: str, *, stop_on_json: bool = False):
            # Each endpoint attempt owns its own terminal state. A done frame from
            # an empty generate response must not make a later chat stream look complete.
            stream_state["done"] = False
            stream_state["done_reason"] = None
            stream_state["json_closed_early"] = False
            stream_state["eval_count"] = 0
            stream_state["output_chunks"] = 0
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
                        logger.warning("Ollama stream returned malformed NDJSON: %r", line[:500])
                        continue
                    if not isinstance(item, dict):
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

                    if item.get("done") is True:
                        stream_state["done"] = True
                        stream_state["done_reason"] = item.get("done_reason")
                        stream_state["eval_count"] = int(item.get("eval_count") or stream_state["output_chunks"])
                        self.trace(
                            "-> Получен done=True",
                            media_id=media_id,
                            file_name=file_name,
                            tokens=stream_state["eval_count"],
                            elapsed_seconds=round(time.monotonic() - request_started_at, 3),
                            done_reason=stream_state["done_reason"],
                        )
                        break

                    # A structured Vision response is complete as soon as the root
                    # object closes. Do not spend the remaining token budget on spaces.
                    if stop_on_json and _complete_json_object("".join(response_parts)):
                        stream_state["json_closed_early"] = True
                        stream_state["done_reason"] = "json_complete"
                        self.trace(
                            "-> Получен полный JSON-объект; закрываю stream без ожидания хвостовых пробелов",
                            media_id=media_id,
                            file_name=file_name,
                            output_chunks=stream_state["output_chunks"],
                        )
                        break
            if not stream_state["done"] and not stream_state["json_closed_early"]:
                raise RuntimeError(f"Ollama {url} закрыла stream без done=true.")
            return _strip_thinking_blocks("".join(response_parts))

        async def consume_openai(client, url: str, request_payload: dict, *, stop_on_json: bool = False):
            stream_state["done"] = False
            stream_state["done_reason"] = None
            stream_state["json_closed_early"] = False
            stream_state["eval_count"] = 0
            stream_state["output_chunks"] = 0
            async with client.stream("POST", url, json=request_payload) as response:
                if response.status_code >= 400:
                    await response.aread()
                    response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data:
                        continue
                    if data == "[DONE]":
                        stream_state["done"] = True
                        self.trace(
                            "-> Получен done=True ([DONE])",
                            media_id=media_id,
                            file_name=file_name,
                            tokens=stream_state["output_chunks"],
                            elapsed_seconds=round(time.monotonic() - request_started_at, 3),
                        )
                        break
                    try:
                        item = json.loads(data)
                        choice = (item.get("choices") or [{}])[0]
                        delta = choice.get("delta") or {}
                    except (TypeError, ValueError, IndexError):
                        logger.warning("Ollama OpenAI stream returned malformed SSE data: %r", data[:500])
                        continue
                    await on_fragment(str(delta.get("reasoning_content") or delta.get("thinking") or ""), True)
                    await on_fragment(str(delta.get("content") or ""), False)
                    if choice.get("finish_reason") is not None:
                        stream_state["done"] = True
                        stream_state["done_reason"] = choice.get("finish_reason")
                        self.trace(
                            "-> Получен terminal finish_reason",
                            media_id=media_id,
                            file_name=file_name,
                            finish_reason=choice.get("finish_reason"),
                            elapsed_seconds=round(time.monotonic() - request_started_at, 3),
                        )
                        break
                    if stop_on_json and _complete_json_object("".join(response_parts)):
                        stream_state["json_closed_early"] = True
                        stream_state["done_reason"] = "json_complete"
                        self.trace(
                            "-> Получен полный JSON-объект в OpenAI stream; закрываю соединение",
                            media_id=media_id,
                            file_name=file_name,
                            output_chunks=stream_state["output_chunks"],
                        )
                        break
            if not stream_state["done"] and not stream_state["json_closed_early"]:
                raise RuntimeError(f"Ollama {url} закрыла OpenAI stream без [DONE], finish_reason или полного JSON.")
            return _strip_thinking_blocks("".join(response_parts))

        await publish("started", model=selected_model)
        try:
            async with _ollama_inference_slot():
                async with self._http_client(httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=15.0)) as client:
                    if thinking_role == "vision":
                        # Vision must follow the live /model-config value exactly.
                        # Do not let a cached /api/show capability guess silently
                        # override the operator's Think Mode switch.
                        thinking = requested_thinking
                    else:
                        thinking_supported = await self._model_supports_thinking(client, selected_model)
                        thinking = requested_thinking and thinking_supported
                    if thinking_role == "vision":
                        default_tokens = 2200 if thinking else 1200
                        max_tokens = 2200 if thinking else 1200
                    else:
                        default_tokens = 512
                        max_tokens = 4096
                    requested_tokens = int(generation_options.get("num_predict") or default_tokens)
                    generation_options["num_predict"] = max(32, min(max_tokens, requested_tokens))
                    request_started_at = time.monotonic()
                    self.trace(
                        "-> Старт запроса в Ollama для файла",
                        media_id=media_id,
                        file_name=file_name,
                        model=selected_model,
                        response_format=response_format or "text",
                        think_mode=thinking,
                        num_predict=generation_options["num_predict"],
                    )
                    if thinking_role == "vision" and thinking:
                        system_prompt = (
                            "Внутри блока <think> думай максимально сжато "
                            "(не более 2–3 коротких предложений), не повторяйся "
                            "и сразу выводи финальный JSON."
                        )
                    elif not thinking:
                        system_prompt = "/no_think"
                    else:
                        system_prompt = ""
                    inference_prompt = str(prompt)
                    payload = {
                        "model": selected_model,
                        "prompt": inference_prompt,
                        "think": thinking,
                        "stream": True,
                        "keep_alive": -1,
                        "options": generation_options,
                    }
                    if response_format is not None:
                        payload["format"] = response_format
                    if system_prompt:
                        payload["system"] = system_prompt
                    if images:
                        payload["images"] = images
                    native_status = None
                    chat_status = None
                    empty_responses: list[str] = []
                    try:
                        result = await consume_native(
                            client, f"{self.base}/api/generate", payload, "generate",
                            stop_on_json=response_format is not None,
                        )
                        if result.strip():
                            self.api_compatibility = "native-generate-stream"
                            succeeded = True
                            remember_stream_state()
                            return result
                        empty_responses.append(f"{self.base}/api/generate: HTTP 200 без текстового ответа")
                        logger.warning(
                            "Ollama /api/generate завершила поток без текста: model=%s, images=%s",
                            selected_model, bool(images),
                        )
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
                        ) + [{"role": "user", "content": inference_prompt, "images": images or []}],
                        "think": thinking,
                        "stream": True,
                        "keep_alive": -1,
                        "options": generation_options,
                    }
                    if response_format is not None:
                        chat_payload["format"] = response_format
                    try:
                        result = await consume_native(
                            client, f"{self.base}/api/chat", chat_payload, "chat",
                            stop_on_json=response_format is not None,
                        )
                        if result.strip():
                            self.api_compatibility = "native-chat-stream-fallback"
                            succeeded = True
                            remember_stream_state()
                            return result
                        empty_responses.append(f"{self.base}/api/chat: HTTP 200 без message.content")
                        logger.warning(
                            "Ollama /api/chat завершила поток без message.content: model=%s, images=%s",
                            selected_model, bool(images),
                        )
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

                    image_content = [{"type": "text", "text": inference_prompt}]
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
                            "content": image_content if images else inference_prompt,
                        }],
                        "stream": True,
                        "temperature": generation_options["temperature"],
                        "max_tokens": generation_options["num_predict"],
                        "stop": generation_options["stop"],
                    }
                    if response_format == "json":
                        openai_payload["response_format"] = {"type": "json_object"}
                    elif isinstance(response_format, dict):
                        openai_payload["response_format"] = {
                            "type": "json_schema",
                            "json_schema": {"name": "graphsieve_response", "schema": response_format},
                        }
                    try:
                        result = await consume_openai(
                            client,
                            f"{self.base}/v1/chat/completions",
                            openai_payload,
                            stop_on_json=response_format is not None,
                        )
                    except httpx.HTTPStatusError as exc:
                        body = (exc.response.text or "").strip()[:1200]
                        raise RuntimeError(
                            f'Ollama не предоставляет рабочий endpoint генерации для модели "{selected_model}". '
                            f"/api/generate вернул HTTP {native_status}; /api/chat вернул HTTP {chat_status}. "
                            f"/v1/chat/completions вернул HTTP {exc.response.status_code}. "
                            f"Пустые ответы: {'; '.join(empty_responses) or 'нет'}. "
                            f"Последний ответ сервера: {body or 'без тела ответа'}."
                        ) from exc
                    if not result.strip():
                        empty_responses.append(f"{self.base}/v1/chat/completions: HTTP 200 без choices.message.content")
                        raise RuntimeError(
                            f"Ollama вернула пустой ответ от всех доступных endpoint'ов модели {selected_model}: "
                            f"{'; '.join(empty_responses)}."
                        )
                    self.api_compatibility = "openai-chat-stream-fallback"
                    succeeded = True
                    remember_stream_state()
                    return result
        except Exception as exc:
            logger.exception(
                "Ollama inference failed: model=%s media_id=%s file=%s",
                selected_model, media_id, file_name,
            )
            await publish("failed", error=str(exc)[:500], elapsed_seconds=max(0.0, time.time() - started_at))
            raise
        finally:
            elapsed = max(0.0, time.time() - started_at)
            if succeeded:
                await publish("completed", elapsed_seconds=elapsed, tail="".join(token_tail))
                self.trace(
                    "-> Ollama stream завершён; передаю ответ парсеру",
                    media_id=media_id,
                    file_name=file_name,
                    elapsed_seconds=round(elapsed, 3),
                    tokens=stream_state["eval_count"] or stream_state["output_chunks"],
                    done=stream_state["done"],
                    json_closed_early=stream_state["json_closed_early"],
                )
            token_tail.clear()
    async def describe_image(
        self,
        path: str,
        context: str = "",
        media_id: int | None = None,
        file_name: str | None = None,
        is_final: bool = True,
    ):
        """Run Vision once, then at most one compact no-thinking retry per file."""
        from app.services.media_preview import prepare_media_image_bytes, should_collect_image_garbage

        file_label = file_name or Path(path).name
        started_at = time.monotonic()
        deadline = started_at + VISION_FILE_TIMEOUT_SECONDS
        encoded = None
        collect_large_image = False
        last_raw = ""
        last_error = ""
        last_done_reason = None

        def remaining_seconds() -> float:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError(
                    f"Vision analysis exceeded {VISION_FILE_TIMEOUT_SECONDS:.0f}s for {file_label}"
                )
            return remaining

        async def bounded(awaitable):
            return await asyncio.wait_for(awaitable, timeout=remaining_seconds())

        try:
            self.trace(
                "-> Подготовка изображения для Vision",
                media_id=media_id,
                file_name=file_label,
                timeout_seconds=VISION_FILE_TIMEOUT_SECONDS,
            )
            collect_large_image = should_collect_image_garbage(path)
            image_bytes = await bounded(asyncio.to_thread(prepare_media_image_bytes, path, "vision"))
            encoded = base64.b64encode(image_bytes).decode("ascii")
            del image_bytes

            vision_thinking = bool(getattr(settings, "vision_thinking", False))
            first_attempt_tokens = 2200 if vision_thinking else 1200
            self.trace(
                "-> Прочитан Think Mode из актуальных runtime settings",
                media_id=media_id,
                file_name=file_label,
                vision_thinking=vision_thinking,
                source="model_config.json -> settings.vision_thinking",
                num_predict=first_attempt_tokens,
            )

            base_prompt = (
                "Проанализируй изображение для личного архива. Отвечай по-русски строго одним JSON-объектом. "
                "Поля: description (живое содержательное описание в 3–5 предложениях: действие, передний и задний план, "
                "обстановка, освещение/время суток/погода только если различимы, настроение, заметные детали одежды, техники "
                "или интерьера и контекст происходящего), objects (массив из 3–8 коротких названий объектов без координат, "
                "bbox_2d, position и числовых массивов), tags (6–12 точных поисковых тегов), scene (краткая тема сцены), "
                "semantic_note (одна короткая фраза о месте, событии или теме для смысловой группировки архива), "
                "media_type (один тип: скриншот, документ, портрет, пейзаж, мем, игровой скриншот, фото, видео), "
                "visible_text (только уверенно читаемый текст), adult_content (true только при явной наготе/сексуальном "
                "контенте для взрослых; купальники, обычная одежда, медицинские/художественные изображения сами по себе "
                "не считаются 18+), adult_confidence (число 0..1), adult_reason (коротко по-русски). "
                "Не начинай описание с канцелярских фраз «На изображении представлено/видно». Не повторяй один объект "
                "несколько раз и не описывай его расположение координатами. Не возвращай пустой объект и не используй Markdown. "
                "Учитывай имя файла и папку как подсказку, но не как доказательство. Не называй людей по имени, не угадывай "
                "точное место и дату. Отделяй факт от предположения, не выдумывай невидимые детали.\\n"
                f"Контекст из имени и пути файла: {context or Path(path).name}"
            )
            compact_retry_instruction = (
                "Предыдущая генерация оборвалась или вернула невалидный JSON. Сожми ответ без потери главного: "
                "ровно 2 коротких предложения в description, не более 4 объектов (только названия, никаких координат "
                "или position/bbox), 3–5 тегов и одна короткая semantic_note. Видимый текст оставь только если он "
                "действительно читается. Не дублируй объекты. Верни только полный валидный JSON с закрывающей скобкой.\\n\\n"
            )

            for attempt in range(2):
                is_retry = attempt == 1
                prompt = (compact_retry_instruction + base_prompt) if is_retry else base_prompt
                num_predict = (1200 if is_retry else first_attempt_tokens) if (not vision_thinking or is_retry) else first_attempt_tokens
                attempt_context = {
                    "media_id": media_id,
                    "file_name": file_label,
                    "is_final": is_final,
                    "vision_attempt": attempt + 1,
                    "done_reason": None,
                }
                generation_started = time.monotonic()
                self.trace(
                    "-> Отправка запроса Vision в Ollama",
                    media_id=media_id,
                    file_name=file_label,
                    attempt=f"{attempt + 1}/2",
                    think_mode=False if is_retry else vision_thinking,
                    num_predict=num_predict,
                    remaining_seconds=round(remaining_seconds(), 2),
                )
                try:
                    last_raw = await bounded(self.generate(
                        prompt,
                        settings.vision_model,
                        [encoded],
                        options={
                            "temperature": 0.2,
                            "num_ctx": 8192,
                            "num_predict": num_predict,
                            "repeat_penalty": 1.25,
                            "repeat_last_n": 128,
                        },
                        thinking_role="vision",
                        stream_context=attempt_context,
                        thinking_override=False if is_retry else None,
                        response_format="json",
                    ))
                    last_done_reason = attempt_context.get("done_reason")
                    self.trace(
                        "-> Конец генерации Vision",
                        media_id=media_id,
                        file_name=file_label,
                        attempt=f"{attempt + 1}/2",
                        elapsed_seconds=round(time.monotonic() - generation_started, 3),
                        response_chars=len(str(last_raw or "")),
                        done_reason=last_done_reason,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as generation_error:
                    last_error = str(generation_error)[:1200]
                    last_raw = ""
                    self.trace(
                        "-> Ошибка генерации Vision",
                        media_id=media_id,
                        file_name=file_label,
                        attempt=f"{attempt + 1}/2",
                        elapsed_seconds=round(time.monotonic() - generation_started, 3),
                        error=last_error,
                    )
                    logger.warning(
                        "Ollama Vision generation failed: model=%s media=%s attempt=%s/2: %s",
                        settings.vision_model,
                        media_id or file_label,
                        attempt + 1,
                        generation_error,
                        exc_info=(type(generation_error), generation_error, generation_error.__traceback__),
                    )
                    if is_retry or time.monotonic() >= deadline:
                        break
                    continue

                parse_started = time.monotonic()
                self.trace(
                    "-> Начинаю парсинг JSON Vision",
                    media_id=media_id,
                    file_name=file_label,
                    attempt=f"{attempt + 1}/2",
                    response_chars=len(str(last_raw or "")),
                    done_reason=last_done_reason,
                )
                try:
                    # parse_json removes complete or truncated <think> blocks
                    # with _strip_thinking_blocks before decoding the object.
                    result = self.parse_json(last_raw, strict=True)
                except Exception as parse_error:
                    last_error = str(parse_error)[:1200]
                    self.trace(
                        "-> Ошибка парсинга JSON Vision",
                        media_id=media_id,
                        file_name=file_label,
                        attempt=f"{attempt + 1}/2",
                        parse_seconds=round(time.monotonic() - parse_started, 4),
                        error=last_error,
                    )
                    logger.warning(
                        "Ollama Vision JSON parse failed: media_id=%s file=%s attempt=%s/2",
                        media_id,
                        file_label,
                        attempt + 1,
                        exc_info=(type(parse_error), parse_error, parse_error.__traceback__),
                    )
                    if is_retry or time.monotonic() >= deadline:
                        break
                    continue

                result = normalize_llm_payload(result)
                objects = result.get("objects") or []
                tags = result.get("tags") or []
                meaningful = any((
                    ensure_str(result.get("description")),
                    ensure_str(result.get("scene")),
                    bool(objects),
                    bool(tags),
                    ensure_str(result.get("visible_text")),
                ))
                parse_seconds = round(time.monotonic() - parse_started, 4)
                self.trace(
                    "-> Парсинг JSON Vision завершён",
                    media_id=media_id,
                    file_name=file_label,
                    attempt=f"{attempt + 1}/2",
                    parse_seconds=parse_seconds,
                    meaningful=meaningful,
                    done_reason=last_done_reason,
                )

                # Ollama may return a parseable prefix while still reporting that
                # generation hit its token limit. Retry once to avoid accepting
                # a response that was truncated after a misleading valid prefix.
                parse_quality = ensure_str(result.get("_parse_quality"), default="complete")
                if meaningful and (
                    (parse_quality not in {"partial", "regex", "empty"} and last_done_reason != "length")
                    or is_retry
                ):
                    result["_raw_response"] = ensure_str(last_raw, max_length=20000)
                    result["_analysis_error"] = (
                        "Vision вернула только частичный/восстановленный ответ."
                        if parse_quality in {"partial", "regex", "empty"} else ""
                    )
                    return result

                if not meaningful:
                    last_error = "JSON валиден, но не содержит описания, сцены, объектов, тегов или видимого текста."
                elif last_done_reason == "length":
                    last_error = "Ollama завершила генерацию по лимиту токенов (done_reason=length)."

                self.trace(
                    "-> Требуется компактный повтор Vision" if not is_retry else "-> Компактный повтор Vision не помог",
                    media_id=media_id,
                    file_name=file_label,
                    attempt=f"{attempt + 1}/2",
                    done_reason=last_done_reason,
                    error=last_error,
                )
                if is_retry or time.monotonic() >= deadline:
                    break

            message = (
                f"Ollama Vision ({settings.vision_model}) не вернула содержательный валидный JSON "
                f"за {VISION_FILE_TIMEOUT_SECONDS:.0f} секунд или после одной повторной попытки "
                f"(последний ответ: {len(str(last_raw or ''))} символов, "
                f"done_reason={last_done_reason or 'не указан'}). "
                f"Причина: {last_error or 'пустой или неполный JSON'}"
            )
            self.trace(
                "-> Vision исчерпала одну повторную попытку; фиксирую ошибку только текущего файла",
                media_id=media_id,
                file_name=file_label,
                elapsed_seconds=round(time.monotonic() - started_at, 3),
                error=last_error or "invalid_or_empty_json",
            )
            fallback = fallback_media_payload(path, context, last_raw, message)
            fallback["_raw_response"] = ensure_str(last_raw, max_length=20000)
            fallback["_analysis_error"] = ensure_str(message, max_length=2000)
            self.trace(
                "-> Vision завершила попытки; отдаю частичный результат и продолжаю индексацию",
                media_id=media_id, file_name=file_label, quality="partial", error=last_error,
            )
            return fallback

        except asyncio.CancelledError:
            raise
        except VisionAnalysisError as exc:
            logger.exception("VisionAnalysisError isolated for %s", file_label)
            fallback = fallback_media_payload(path, context, getattr(exc, "raw_response", last_raw), str(exc))
            fallback["_raw_response"] = ensure_str(getattr(exc, "raw_response", last_raw), max_length=20000)
            fallback["_analysis_error"] = ensure_str(exc, max_length=2000)
            return fallback
        except asyncio.TimeoutError as timeout_error:
            message = (
                f"Ollama Vision превысила общий лимит {VISION_FILE_TIMEOUT_SECONDS:.0f} секунд "
                f"для файла {file_label}. Последняя причина: {last_error or str(timeout_error)}"
            )
            self.trace(
                "-> Истёк общий таймаут Vision; файл будет отмечен ошибкой",
                media_id=media_id,
                file_name=file_label,
                elapsed_seconds=round(time.monotonic() - started_at, 3),
                timeout_seconds=VISION_FILE_TIMEOUT_SECONDS,
                error=last_error or str(timeout_error),
            )
            fallback = fallback_media_payload(path, context, last_raw, message)
            fallback["_raw_response"] = ensure_str(last_raw, max_length=20000)
            fallback["_analysis_error"] = ensure_str(message, max_length=2000)
            return fallback
        except Exception as exc:
            logger.exception("Unexpected Vision failure isolated for media file %s", file_label)
            fallback = fallback_media_payload(path, context, last_raw, str(exc))
            fallback["_raw_response"] = ensure_str(last_raw, max_length=20000)
            fallback["_analysis_error"] = ensure_str(exc, max_length=2000)
            return fallback
        finally:
            if encoded is not None:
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
                options={'temperature': 0.2, 'num_ctx': 8192, 'num_predict': 1200, 'repeat_penalty': 1.25, 'repeat_last_n': 128},
                thinking_role='vision',
                response_format="json",
            )
            data = self.parse_json(raw, strict=True)
            score_value = data.get("nsfw_score", data.get("score"))
            if score_value is None:
                if "adult_content" not in data:
                    raise RuntimeError("Ollama Vision не вернула nsfw_score.")
                score_value = 90 if ensure_bool(data.get("adult_content"), False) else 0
            score = ensure_float(score_value, -1.0)
            if score < 0 or score > 100:
                raise RuntimeError("Ollama Vision вернула некорректный nsfw_score.")
            confidence_value = data.get("confidence", data.get("nsfw_confidence", data.get("adult_confidence", 0)))
            confidence = ensure_float(confidence_value, 0.0, 0.0, 100.0)
            if confidence > 1:
                confidence /= 100.0
            if not 0.0 < confidence <= 1.0:
                raise RuntimeError("Ollama Vision не вернула корректную уверенность.")
            return {
                "score": score,
                "confidence": confidence,
                "category": ensure_str(data.get("category"), default="unknown", max_length=80).casefold(),
                "reason": ensure_str(data.get("reason") or data.get("adult_reason"), max_length=500),
            }
        finally:
            del encoded
            if collect_large_image:
                gc.collect()

    @staticmethod
    def parse_json(raw: str, *, strict: bool = False):
        """Four-layer tolerant parser. Never throws for malformed model output."""
        original = ensure_str(raw, max_length=200000)
        text = _strip_thinking_blocks(original)
        if not text:
            return normalize_llm_payload({"_parse_quality": "empty"})

        candidates = [text.strip()]
        fence = re.search(r"(?is)" + re.escape(chr(96) * 3) + r"(?:json)?\s*(.*?)\s*" + re.escape(chr(96) * 3), text)
        if fence:
            candidates.insert(0, fence.group(1).strip())

        # Level 1: standard JSON after stripping thinking and markdown fences.
        for candidate in candidates:
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    parsed["_parse_quality"] = "complete"
                    return normalize_llm_payload(parsed)
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
            start = candidate.find("{")
            if start >= 0:
                try:
                    parsed, _end = json.JSONDecoder().raw_decode(candidate, start)
                    if isinstance(parsed, dict):
                        parsed["_parse_quality"] = "complete"
                        return normalize_llm_payload(parsed)
                except (TypeError, ValueError, json.JSONDecodeError):
                    pass

        # Level 2: extract and repair the object. json_repair is optional; the
        # in-process balancer is always available and does not add a dependency.
        fragment = _extract_balanced_json(text)
        if fragment:
            try:
                parsed = json.loads(fragment)
                if isinstance(parsed, dict):
                    parsed["_parse_quality"] = "repaired"
                    return normalize_llm_payload(parsed)
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
            try:
                from json_repair import repair_json
                parsed = repair_json(fragment, return_objects=True)
                if isinstance(parsed, dict):
                    parsed["_parse_quality"] = "repaired"
                    return normalize_llm_payload(parsed)
            except Exception:
                pass
            repaired = re.sub(r",\s*([}\]])", r"\1", fragment)
            repaired = re.sub(r"([{,]\s*)([A-Za-z_][A-Za-z0-9_]*)\s*:", r'\1"\2":', repaired)
            try:
                parsed = json.loads(repaired)
                if isinstance(parsed, dict):
                    parsed["_parse_quality"] = "repaired"
                    return normalize_llm_payload(parsed)
            except (TypeError, ValueError, json.JSONDecodeError):
                pass

        # Level 3: recover surviving individual fields with regular expressions.
        recovered = _regex_recover_payload(text)
        if recovered:
            recovered["_parse_quality"] = "regex"
            return normalize_llm_payload(recovered)

        # Level 4: keep any coherent raw text. An empty response is represented
        # as an empty partial payload so the caller can attach filename metadata.
        readable = text
        if fragment:
            readable = re.sub(r"(?is)^.*?\{", "", text, count=1)
            readable = re.sub(r"(?s)\}\s*.*$", "", readable)
        readable = re.sub(r"(?im)^\s*(?:json|ответ|результат)\s*:?\s*", "", readable)
        readable = ensure_str(readable, max_length=12000) or ensure_str(text, max_length=12000)
        return normalize_llm_payload({
            "description": readable,
            "objects": [],
            "tags": [],
            "scene": "",
            "semantic_note": "",
            "_parse_quality": "partial" if readable else "empty",
        }, fallback_description=readable)

    async def repair_media_with_chat(
        self,
        *,
        metadata: dict,
        raw_response: str = "",
        error: str = "",
        fallback_description: str = "",
    ) -> dict:
        """Repair one failed file with the configured Chat model; Think Mode is always off."""
        safe_metadata = metadata if isinstance(metadata, dict) else {}
        model = ensure_str(getattr(settings, "chat_model", "") or settings.text_model)
        compact = {
            "file_id": ensure_float(safe_metadata.get("file_id"), 0.0, 0.0, 1e15),
            "file_name": ensure_str(safe_metadata.get("file_name") or safe_metadata.get("name"), max_length=512),
            "path": ensure_str(safe_metadata.get("path"), max_length=2048),
            "folder": ensure_str(safe_metadata.get("folder"), max_length=255),
            "taken_at": ensure_str(safe_metadata.get("taken_at"), max_length=80),
            "duration_seconds": ensure_float(safe_metadata.get("duration"), 0.0, 0.0, 10_000_000.0),
            "dimensions": {
                "width": ensure_float(safe_metadata.get("width"), 0.0, 0.0, 1_000_000.0),
                "height": ensure_float(safe_metadata.get("height"), 0.0, 0.0, 1_000_000.0),
            },
            "gps": {
                "lat": ensure_float(safe_metadata.get("gps_lat"), 0.0, -90.0, 90.0),
                "lon": ensure_float(safe_metadata.get("gps_lon"), 0.0, -180.0, 180.0),
            },
            "ocr_text": ensure_str(safe_metadata.get("ocr_text"), max_length=6000),
            "transcript": ensure_str(safe_metadata.get("transcript"), max_length=6000),
            "existing_description": ensure_str(safe_metadata.get("description"), max_length=4000),
            "tags": ensure_list_of_str(safe_metadata.get("tags"), max_items=20),
            "objects": ensure_list_of_str(safe_metadata.get("objects"), max_items=16),
            "scene": ensure_str(safe_metadata.get("scene"), max_length=255),
            "error": ensure_str(error, max_length=3000),
            "raw_vision_response": ensure_str(raw_response, max_length=10000),
        }
        prompt = (
            "Ты восстанавливаешь результат индексации одного файла GraphSieve. "
            "Верни ОДИН валидный JSON-объект на русском языке со строгими полями: "
            "description (2–4 фактических предложения), tags (6–12 коротких поисковых тегов), "
            "objects (0–8 только названий), scene, semantic_note (одна фраза), media_type, "
            "visible_text, adult_content (boolean), adult_confidence (число 0..1), adult_reason. "
            "Не выдумывай визуальные детали, события, людей или точные места, которых нет в данных. "
            "Используй OCR/Whisper/EXIF и исходный ответ только как доказательства. "
            "Если исходного изображения и достаточных данных нет, опиши только файл и контекст каталога. "
            "Не используй Markdown, координаты, bbox или position. Верни только JSON.\n"
            + json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
        )
        stream_context = {
            "media_id": compact["file_id"],
            "file_name": compact["file_name"],
            "is_final": True,
            "purpose": "self_healing",
        }
        raw = await self.generate(
            prompt,
            model=model,
            thinking_role="assistant",
            thinking_override=False,
            options={
                "temperature": 0.1,
                "num_ctx": 8192,
                "num_predict": 1400,
                "repeat_penalty": 1.2,
                "repeat_last_n": 128,
            },
            response_format="json",
            stream_context=stream_context,
        )
        result = self.parse_json(raw, strict=False)
        parse_quality = ensure_str(result.get("_parse_quality"), default="empty")
        if parse_quality not in {"complete", "repaired", "regex"}:
            raise ValueError(f"Chat-модель не вернула восстанавливаемый JSON (quality={parse_quality}).")
        description = ensure_str(result.get("description"), fallback_description, max_length=12000)
        if not description:
            raise ValueError("Chat-модель не восстановила description.")
        result["description"] = description
        result["_parse_quality"] = parse_quality
        result["_recovered_by_chat"] = True
        return normalize_llm_payload(result, fallback_description=fallback_description)
    async def embed(self, text: str, model: str | None = None):
        self.base = self.refresh_base()
        selected_model = model or settings.embedding_model
        async with _ollama_inference_slot():
            timeout = httpx.Timeout(connect=15.0, read=60.0, write=30.0, pool=15.0)
            async with self._http_client(timeout) as client:
                try:
                    response = await client.post(
                        f"{self.base}/api/embed",
                        json={
                            "model": selected_model,
                            "input": text,
                            "keep_alive": -1,
                            "options": {"num_ctx": 2048},
                        },
                    )
                    response.raise_for_status()
                    data = response.json()
                    embeddings = data.get("embeddings") or []
                    if not embeddings:
                        raise RuntimeError("Ollama не вернула embedding. Проверь embedding-модель.")
                    self.api_compatibility = getattr(self, "api_compatibility", "native-api")
                    return embeddings[0]
                except httpx.HTTPStatusError as native_error:
                    if not self._is_missing_endpoint(native_error):
                        raise

                response = await client.post(
                    f"{self.base}/v1/embeddings",
                    json={"model": selected_model, "input": text},
                )
                response.raise_for_status()
                data = response.json()
                items = data.get("data") or []
                vector = items[0].get("embedding") if items and isinstance(items[0], dict) else None
                if not vector:
                    raise RuntimeError("Ollama OpenAI-compatible API не вернул embedding. Проверь embedding-модель.")
                self.api_compatibility = "openai-embeddings-fallback"
                return vector

    async def chat(
        self,
        messages: list[dict],
        model: str | None = None,
        *,
        think: bool | None = None,
        options: dict | None = None,
        response_format: str | dict | None = None,
    ):
        self.base = self.refresh_base()
        selected_model = model or settings.text_model
        chat_options = {"temperature": 0.2, "num_ctx": 2048, "num_predict": 512, **dict(options or {})}
        chat_options["num_ctx"] = 2048
        default_tokens = 1200 if think is True else 400 if think is False else 512
        max_tokens = 1500 if think is True else 400 if think is False else 512
        chat_options["num_predict"] = max(
            32,
            min(max_tokens, int(chat_options.get("num_predict") or default_tokens)),
        )
        chat_messages = [dict(message) for message in messages]
        if think is not None:
            system_message = next(
                (message for message in chat_messages if message.get("role") == "system"),
                None,
            )
            instruction = (
                "Внутри блока <think> думай максимально сжато "
                "(не более 2–3 коротких предложений), не повторяйся "
                "и сразу выводи финальный JSON."
                if think else "/no_think"
            )
            if system_message is None:
                chat_messages.insert(0, {"role": "system", "content": instruction})
            else:
                system_message["content"] = (
                    str(system_message.get("content") or "").rstrip() + "\n" + instruction
                )
        stop_sequences = chat_options.get("stop") or []
        if isinstance(stop_sequences, str):
            stop_sequences = [stop_sequences]
        chat_options["stop"] = list(dict.fromkeys([
            *[str(item) for item in stop_sequences if str(item)],
            "\n\n\n",
            chr(96) * 3,
        ]))
        payload = {
            "model": selected_model,
            "messages": chat_messages,
            "stream": False,
            "keep_alive": -1,
            "options": chat_options,
        }
        if think is not None:
            payload["think"] = bool(think)
        if response_format is not None:
            payload["format"] = response_format

        async with _ollama_inference_slot():
            timeout = httpx.Timeout(connect=15.0, read=60.0, write=30.0, pool=15.0)
            async with self._http_client(timeout) as client:
                native_empty = ""
                try:
                    response = await client.post(f"{self.base}/api/chat", json=payload)
                    response.raise_for_status()
                    native_body = response.json()
                    native_message = native_body.get("message") or {}
                    native_content = str(native_message.get("content") or "")
                    if native_content.strip():
                        return native_content
                    native_empty = (
                        "HTTP 200, но поле message.content пустое "
                        f"(done_reason={native_body.get('done_reason') or 'не указан'}, "
                        f"eval_count={native_body.get('eval_count') or 0})"
                    )
                    logger.warning(
                        "Ollama /api/chat вернула пустое message.content: model=%s; %s",
                        selected_model, native_empty,
                    )
                except httpx.HTTPStatusError as native_error:
                    if not self._is_missing_endpoint(native_error):
                        raise
                    native_empty = f"HTTP {native_error.response.status_code} (endpoint отсутствует)"

                openai_messages = []
                for message in chat_messages:
                    message_content = message.get("content") or ""
                    message_images = message.get("images") or []
                    if message_images or isinstance(message_content, list):
                        content_parts = []
                        if isinstance(message_content, list):
                            content_parts.extend(message_content)
                        elif str(message_content).strip():
                            content_parts.append({"type": "text", "text": str(message_content)})
                        for encoded_image in message_images:
                            image_value = str(encoded_image or "").strip()
                            if not image_value:
                                continue
                            image_url = (
                                image_value if image_value.startswith(("data:", "http://", "https://"))
                                else f"data:image/jpeg;base64,{image_value}"
                            )
                            content_parts.append({"type": "image_url", "image_url": {"url": image_url}})
                        message_content = content_parts
                    openai_messages.append({
                        "role": message.get("role") or "user",
                        "content": message_content,
                    })

                openai_payload = {
                    "model": selected_model,
                    "messages": openai_messages,
                    "stream": False,
                    "temperature": float(chat_options.get("temperature", 0.2)),
                    "max_tokens": chat_options["num_predict"],
                    "stop": chat_options["stop"],
                }
                if response_format == "json":
                    openai_payload["response_format"] = {"type": "json_object"}
                elif isinstance(response_format, dict):
                    openai_payload["response_format"] = {
                        "type": "json_schema",
                        "json_schema": {"name": "graphsieve_response", "schema": response_format},
                    }

                response = await client.post(
                    f"{self.base}/v1/chat/completions",
                    json=openai_payload,
                )
                response.raise_for_status()
                openai_body = response.json()
                openai_message = (openai_body.get("choices") or [{}])[0].get("message") or {}
                openai_content = str(openai_message.get("content") or "")
                if openai_content.strip():
                    return openai_content
                raise RuntimeError(
                    f"Ollama chat вернула пустой ответ для модели {selected_model}: "
                    f"/api/chat — {native_empty or 'пустое message.content'}; "
                    "/v1/chat/completions — пустое choices[0].message.content."
                )

    async def pull(self, name: str, on_progress=None):
        """Pull a model via Ollama's NDJSON stream and verify it appears in /api/tags."""
        self.base = self.refresh_base()
        selected = str(name or "").strip()
        if not selected or len(selected) > 120 or not re.fullmatch(r"[A-Za-z0-9._:/-]+", selected):
            raise ValueError("Некорректное имя модели Ollama.")

        installed = await self.models()
        existing = next((
            item for item in installed
            if ollama_model_matches(item.get("name") or item.get("model"), selected)
        ), None)
        if existing:
            installed_name = str(existing.get("name") or existing.get("model") or selected)
            return {
                "ok": True, "name": selected, "installed_name": installed_name,
                "status": "already_installed", "already_installed": True,
            }

        timeout = httpx.Timeout(connect=15.0, read=180.0, write=30.0, pool=15.0)
        pull_succeeded = False
        last_error = None

        async def publish_progress(event: dict):
            if on_progress is None:
                return
            try:
                result = on_progress(event)
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                logger.warning("Ollama pull progress callback failed for %s", selected, exc_info=True)

        for attempt in range(2):
            try:
                logger.info(
                    "Starting Ollama model pull: model=%s base_url=%s attempt=%s/2",
                    selected, self.base, attempt + 1,
                )
                async with self._http_client(timeout) as client:
                    async with client.stream(
                        "POST",
                        f"{self.base}/api/pull",
                        json={"name": selected, "stream": True},
                    ) as response:
                        if response.status_code >= 400:
                            body = (await response.aread()).decode("utf-8", "replace")
                            detail = " ".join(body.split())[:1500] or response.reason_phrase
                            error = RuntimeError(
                                f"Ollama /api/pull вернула HTTP {response.status_code}: {detail}"
                            )
                            if response.status_code >= 500 and attempt == 0:
                                last_error = error
                                logger.warning("%s; повторяю загрузку один раз", error)
                                continue
                            raise error

                        async for line in response.aiter_lines():
                            if not line.strip():
                                continue
                            try:
                                event = json.loads(line)
                            except json.JSONDecodeError:
                                logger.warning(
                                    "Ollama /api/pull returned malformed NDJSON: model=%s line=%r",
                                    selected, line[:300],
                                )
                                continue
                            if not isinstance(event, dict):
                                continue
                            if event.get("error"):
                                raise RuntimeError(str(event["error"]))
                            if event.get("status") == "success":
                                pull_succeeded = True
                            await publish_progress({
                                key: event[key]
                                for key in ("status", "completed", "total", "digest")
                                if key in event
                            })
                break
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                last_error = exc
                logger.warning(
                    "Ollama /api/pull transport failure: model=%s attempt=%s/2 error=%s",
                    selected, attempt + 1, exc, exc_info=True,
                )
                if attempt == 0:
                    await asyncio.sleep(1.0)
                    continue
                raise RuntimeError(ollama_error_message(exc)) from exc

        # A dropped final event does not necessarily mean the blob write failed.
        # The daemon's installed-model manifest is authoritative.
        verified_models = []
        for verify_attempt in range(3):
            verified_models = await self.models()
            existing = next((
                item for item in verified_models
                if ollama_model_matches(item.get("name") or item.get("model"), selected)
            ), None)
            if existing:
                installed_name = str(existing.get("name") or existing.get("model") or selected)
                logger.info(
                    "Ollama model pull verified: model=%s installed_name=%s terminal_success=%s",
                    selected, installed_name, pull_succeeded,
                )
                return {
                    "ok": True, "name": selected, "installed_name": installed_name,
                    "status": "success", "already_installed": False,
                }
            if verify_attempt < 2:
                await asyncio.sleep(0.7 * (verify_attempt + 1))

        if last_error:
            raise RuntimeError(
                f"Не удалось скачать модель {selected}: {ollama_error_message(last_error)}"
            ) from last_error
        if not pull_succeeded:
            raise RuntimeError(
                f"Ollama закрыла поток /api/pull без статуса success, "
                f"а модель {selected} не появилась в /api/tags."
            )
        raise RuntimeError(
            f"Ollama сообщила success, но модель {selected} не появилась в /api/tags. "
            "Проверь каталог OLLAMA_MODELS и журнал Ollama."
        )

    async def unload(self,name:str):
        self.base = self.refresh_base()
        async with self._http_client(httpx.Timeout(40.0, connect=10.0)) as client:
            response=await client.post(f'{self.base}/api/generate',json={'model':name,'keep_alive':0,'prompt':'','stream':False})
            if response.status_code == 404:
                response=await client.post(f'{self.base}/api/chat',json={
                    'model':name,'messages':[{'role':'user','content':''}],
                    'keep_alive':0,'stream':False
                })
            response.raise_for_status()
            return response.json()
