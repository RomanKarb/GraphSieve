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


class _IncompleteOllamaStreamError(RuntimeError):
    """An endpoint closed before Ollama sent its terminal frame."""


_OLLAMA_INFERENCE_LOCK = threading.Lock()
_OLLAMA_USAGE_LOCK = threading.RLock()
_OLLAMA_USED_MODELS: set[str] = set()
_OLLAMA_ACTIVE_STAGE_LEASES: set[str] = set()


@asynccontextmanager
async def _ollama_inference_slot():
    """Serialize Ollama requests across loops without blocking an event loop."""
    while not _OLLAMA_INFERENCE_LOCK.acquire(blocking=False):
        await asyncio.sleep(0.025)
    try:
        yield
    finally:
        _OLLAMA_INFERENCE_LOCK.release()


def _strip_thinking_blocks(raw: str) -> str:
    """Remove complete and truncated Qwen/Ollama thinking blocks from user-facing text."""
    value = str(raw or "")
    value = re.sub(r"(?is)<think>.*?</think>", "", value)
    value = re.sub(r"(?is)<think>.*$", "", value)
    return value.strip()





def _generation_system_prompt(
    thinking_role: str,
    thinking: bool,
    override: str | None = None,
) -> str:
    """Resolve a workload-specific system prompt without overriding explicit task schemas."""
    if override is not None:
        return str(override)
    if thinking_role == "vision":
        return (
            "/no_think\\n"
            "Отвечай СТРОГО на русском языке. Английские слова запрещены, "
            "кроме исходного текста вывесок и экранов в поле visible_text. "
            "Поле description — только плоская строка из 3–4 естественных "
            "предложений на русском языке, не объект и не массив. Поля tags "
            "и objects — только плоские массивы русских строк. object_boxes — "
            "отдельный массив объектов с label, description и bbox_2d "
            "[x1,y1,x2,y2] в диапазоне 0..1000. visible_text сохраняй дословно "
            "на языке оригинала. Верни один валидный JSON-объект."
        )
    if thinking_role == "grouping":
        return (
            "/no_think\\n"
            "Пиши названия, описания и ключевые слова групп строго на русском языке. "
            "Верни только валидный JSON без пояснений."
        )
    if thinking_role == "summarization":
        return (
            "/no_think\\n"
            "Составляй итоговую сводку строго на русском языке. "
            "Не добавляй сведения, которых нет во входных материалах. "
            "Верни только формат ответа, который запрошен в задании."
        )
    if not thinking:
        return "/no_think"
    return ""


def _stream_fragment_text(value) -> str:
    """Preserve exact token whitespace; unlike ensure_str this must not normalize spaces."""
    if value is None:
        return ""
    try:
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="replace")
        elif not isinstance(value, str):
            value = str(value)
        return value.replace("\x00", "")
    except Exception:
        return ""


def ensure_str(value, default="", max_length=None) -> str:
    """Convert arbitrary LLM values to a bounded, readable string without raising."""
    try:
        if value is None:
            result = str(default or "")
        elif isinstance(value, str):
            result = value
        elif isinstance(value, (bytes, bytearray)):
            result = bytes(value).decode("utf-8", errors="replace")
        elif isinstance(value, dict):
            preferred = ("text", "value", "content", "description", "name", "label", "title", "reason")
            picked = next((value.get(key) for key in preferred if value.get(key) is not None), None)
            if picked is not None:
                result = ensure_str(picked, default=default)
            else:
                pieces = [ensure_str(item) for item in value.values()]
                result = "; ".join(piece for piece in pieces if piece)
        elif isinstance(value, (list, tuple, set)):
            pieces = [ensure_str(item) for item in value]
            result = "; ".join(piece for piece in pieces if piece)
        elif isinstance(value, bool):
            result = "true" if value else "false"
        else:
            result = str(value)
        result = " ".join(result.replace("\x00", " ").split())
        if not result:
            result = str(default or "")
        return result[:max_length] if max_length is not None else result
    except Exception:
        return str(default or "")


def ensure_list_of_str(value, *, max_items=24, max_length=160) -> list[str]:
    """Accept comma-separated strings, scalar values, and lists of dicts/scalars."""
    try:
        if value is None:
            values = []
        elif isinstance(value, dict):
            preferred = next((value.get(key) for key in ("items", "values", "tags", "objects", "names") if value.get(key) is not None), None)
            if isinstance(preferred, (list, tuple, set)):
                values = list(preferred)
            elif isinstance(preferred, str):
                values = re.split(r"[,;\n\r|]+", preferred) if preferred else []
            elif preferred is not None:
                values = [preferred]
            else:
                values = list(value.values())
        elif isinstance(value, (list, tuple, set)):
            values = list(value)
        elif isinstance(value, str):
            raw = value.strip()
            if raw.startswith(("[", "{")):
                try:
                    decoded = json.loads(raw)
                    values = decoded if isinstance(decoded, list) else (
                        list(decoded.values()) if isinstance(decoded, dict) else [decoded]
                    )
                except Exception:
                    stripped = raw.strip("[](){}")
                    stripped = re.sub(r"^\s*['\"]|['\"]\s*$", "", stripped)
                    values = re.split(r"[,;\n\r|]+", stripped) if stripped else []
            else:
                values = re.split(r"[,;\n\r|]+", raw) if raw else []
        else:
            values = [value]
        output, seen = [], set()
        for item in values:
            if isinstance(item, dict):
                candidate = next(
                    (item.get(key) for key in ("name", "label", "tag", "text", "value", "object", "title") if item.get(key) is not None),
                    None,
                )
                if candidate is None:
                    # Detector coordinates are not semantic objects/tags.
                    coordinate_keys = {"position", "bbox", "bbox_2d", "coordinates", "center", "x", "y"}
                    if coordinate_keys.intersection(item.keys()):
                        continue
                    candidate = next((part for part in item.values() if isinstance(part, str)), None)
                    if candidate is None:
                        continue
            else:
                candidate = item
            text = ensure_str(candidate, max_length=max_length)
            text = text.strip(" \t\r\n,;|")
            key = text.casefold()
            if text and key not in seen:
                seen.add(key)
                output.append(text)
            if len(output) >= max(1, int(max_items)):
                break
        return output
    except Exception:
        return []


def ensure_bool(value, default=False) -> bool:
    """Normalize native booleans, numeric flags, and common localized model strings."""
    try:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, dict):
            for key in ("value", "enabled", "adult_content", "is_adult", "text"):
                if key in value:
                    return ensure_bool(value[key], default)
            return bool(default)
        text = ensure_str(value).casefold()
        if text in {"1", "true", "yes", "y", "on", "да", "истина", "adult", "nsfw"}:
            return True
        if text in {"0", "false", "no", "n", "off", "нет", "ложь", "null", "none", ""}:
            return False
        return bool(default)
    except Exception:
        return bool(default)


def ensure_float(value, default=0.0, *, minimum=None, maximum=None) -> float:
    """Normalize scalar/dict numeric values and clamp them to an optional safe range."""
    try:
        if isinstance(value, dict):
            value = next((value.get(key) for key in ("value", "score", "confidence", "probability", "text") if value.get(key) is not None), default)
        if isinstance(value, str):
            match = re.search(r"[-+]?(?:\d+(?:[.,]\d*)?|[.,]\d+)(?:[eE][-+]?\d+)?", value.replace("%", ""))
            value = match.group(0).replace(",", ".") if match else default
        result = float(value if value is not None else default)
        if result != result or result in (float("inf"), float("-inf")):
            result = float(default)
        if result > 1.0 and maximum == 1.0:
            result /= 100.0
        if minimum is not None:
            result = max(float(minimum), result)
        if maximum is not None:
            result = min(float(maximum), result)
        return result
    except Exception:
        return float(default)


def fallback_media_description(file_name="", folder_name="", date_text="") -> str:
    """Build a truthful non-empty placeholder from file metadata, never invented scene facts."""
    filename = ensure_str(Path(ensure_str(file_name, "медиафайл")).stem, "медиафайл", 200)
    folder = ensure_str(folder_name, "", 160)
    date = ensure_str(date_text, "", 80)
    parts = [f"Медиафайл «{filename}»."]
    if folder:
        parts.append(f"Он находится в каталоге «{folder}».")
    if date:
        parts.append(f"Дата в метаданных: {date}.")
    parts.append("Автоматическое визуальное описание не удалось получить; содержимое требует повторного анализа.")
    return " ".join(parts)


def fallback_media_tags(file_name="", folder_name="") -> list[str]:
    """Derive a few searchable folder/name tokens when no model text survived."""
    candidates = []
    for value in (ensure_str(folder_name), ensure_str(Path(ensure_str(file_name)).stem)):
        candidates.extend(re.split(r"[_\-\s.,;()]+", value))
    return ensure_list_of_str([item for item in candidates if len(ensure_str(item)) >= 3], max_items=8, max_length=60)


def normalize_vision_object_boxes(value, *, max_items=32) -> list[dict]:
    """Normalize Qwen-style bbox_2d rows to fractional x/y/width/height coordinates."""
    if isinstance(value, dict):
        nested = next((value.get(key) for key in ("object_boxes", "boxes", "items", "objects") if isinstance(value.get(key), (list, tuple))), None)
        rows = list(nested) if nested is not None else ([value] if any(key in value for key in ("bbox_2d", "bbox", "box", "coordinates")) else [])
    elif isinstance(value, (list, tuple)):
        rows = list(value)
    else:
        rows = []

    normalized = []
    seen = set()
    for item in rows[:max(1, int(max_items))]:
        if not isinstance(item, dict):
            continue
        raw_box = next(
            (item.get(key) for key in ("bbox_2d", "bbox", "box", "coordinates") if item.get(key) is not None),
            None,
        )
        # The processing pipeline normalizes the Vision payload a second time.
        # Accept our own normalized coordinates on that pass.
        if raw_box is None and all(item.get(key) is not None for key in ("x", "y", "width", "height")):
            try:
                raw_box = [
                    float(item.get("x")),
                    float(item.get("y")),
                    float(item.get("x")) + float(item.get("width")),
                    float(item.get("y")) + float(item.get("height")),
                ]
            except (TypeError, ValueError, OverflowError):
                raw_box = None
        if isinstance(raw_box, dict):
            raw_box = [
                raw_box.get("x1", raw_box.get("left")),
                raw_box.get("y1", raw_box.get("top")),
                raw_box.get("x2", raw_box.get("right")),
                raw_box.get("y2", raw_box.get("bottom")),
            ]
        if not isinstance(raw_box, (list, tuple)) or len(raw_box) != 4:
            continue
        try:
            coords = [float(part) for part in raw_box]
        except (TypeError, ValueError, OverflowError):
            continue
        if not all(math.isfinite(part) for part in coords):
            continue

        # Vision models typically emit bbox_2d on a 0..1000 grid. Also accept
        # normalized 0..1 coordinates; reject pixel-space boxes rather than
        # silently drawing them at incorrect positions.
        max_coord = max(abs(part) for part in coords)
        if max_coord <= 1.000001:
            scale = 1.0
        elif max_coord <= 1000.000001:
            scale = 1000.0
        else:
            continue
        x1, y1, x2, y2 = (max(0.0, min(1.0, part / scale)) for part in coords)
        left, right = sorted((x1, x2))
        top, bottom = sorted((y1, y2))
        box_width = right - left
        box_height = bottom - top
        if box_width < 0.002 or box_height < 0.002:
            continue

        label = ensure_str(
            next((item.get(key) for key in ("label", "name", "object", "title", "class", "text", "value") if item.get(key) is not None), ""),
            max_length=255,
        )
        description = ensure_str(
            next((item.get(key) for key in ("description", "details", "caption", "what", "context") if item.get(key) is not None), ""),
            max_length=1000,
        )
        if not label and description:
            label = description[:255]
        if not label:
            continue
        confidence = ensure_float(item.get("confidence", item.get("score")), 0.0, minimum=0.0, maximum=1.0)
        dedupe_key = (label.casefold(), round(left, 3), round(top, 3), round(box_width, 3), round(box_height, 3))
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        normalized.append({
            "label": label,
            "description": description,
            "x": round(left, 6),
            "y": round(top, 6),
            "width": round(box_width, 6),
            "height": round(box_height, 6),
            "confidence": confidence,
        })
    return normalized


def normalize_llm_payload(payload, *, file_name="", folder_name="", date_text="", default_media_type="") -> dict:
    """Canonicalize all fields consumed by media, video, audio, grouping, and graph stages."""
    source = payload if isinstance(payload, dict) else {"description": payload}
    result = dict(source)
    raw_description = source.get("description", source.get("text", source.get("content", "")))
    description = ensure_str(raw_description, max_length=8000)
    quality = ensure_str(source.get("_quality", "complete"), "complete", 24)
    if not description:
        description = fallback_media_description(file_name, folder_name, date_text)
        if quality in {"complete", "repaired", "recovered"}:
            quality = "partial"

    result.update({
        "description": description,
        "objects": ensure_list_of_str(source.get("objects"), max_items=12, max_length=120),
        "object_boxes": normalize_vision_object_boxes(
            source.get("object_boxes") or source.get("objects")
        ),
        "tags": ensure_list_of_str(source.get("tags"), max_items=24, max_length=100),
        "scene": ensure_str(source.get("scene"), max_length=255),
        "semantic_note": ensure_str(source.get("semantic_note"), max_length=500),
        "media_type": ensure_str(source.get("media_type", source.get("audio_type", default_media_type)), default_media_type, 80),
        "visible_text": ensure_str(source.get("visible_text", source.get("ocr_text", "")), max_length=12000),
        "adult_content": ensure_bool(source.get("adult_content", source.get("is_adult")), False),
        "adult_confidence": ensure_float(source.get("adult_confidence", source.get("confidence")), 0.0, minimum=0.0, maximum=1.0),
        "adult_reason": ensure_str(source.get("adult_reason", source.get("reason", "")), max_length=1000),
        "genre": ensure_str(source.get("genre"), max_length=255),
        "mood": ensure_str(source.get("mood"), max_length=255),
        "audio_type": ensure_str(source.get("audio_type", source.get("media_type")), default_media_type, 80),
        "_quality": quality,
        "_parse_level": ensure_str(source.get("_parse_level", "normalized"), "normalized", 32),
        "_raw_response": ensure_str(source.get("_raw_response"), max_length=24000),
    })
    audit_keys = ("vision_face_present", "vision_face_count", "vision_face_confidence")
    if any(key in source for key in audit_keys):
        raw_count = ensure_float(
            source.get("vision_face_count"),
            0.0,
            minimum=0.0,
            maximum=50.0,
        )
        result["vision_face_audit"] = {
            "available": True,
            "face_present": ensure_bool(source.get("vision_face_present"), raw_count > 0),
            "face_count": int(round(raw_count)),
            "confidence": min(
                1.0,
                ensure_float(
                    source.get("vision_face_confidence"),
                    0.0,
                    minimum=0.0,
                ),
            ),
        }
    else:
        # Missing fields are not equivalent to a verified zero-face result.
        result["vision_face_audit"] = None
    return result


def _repair_json_candidate(candidate: str) -> str:
    """Conservatively close truncated JSON and escape quotes embedded in string values."""
    text = ensure_str(candidate).strip()
    if not text:
        return ""
    start = text.find("{")
    if start >= 0:
        text = text[start:]
    output = []
    stack = []
    in_string = False
    escaped = False
    quote_char = '"'
    for index, char in enumerate(text):
        if in_string:
            if escaped:
                output.append(char)
                escaped = False
                continue
            if char == "\\":
                output.append(char)
                escaped = True
                continue
            if char == quote_char:
                look = index + 1
                while look < len(text) and text[look].isspace():
                    look += 1
                next_char = text[look] if look < len(text) else ""
                if next_char in {",", ":", "}", "]", ""}:
                    output.append('"')
                    in_string = False
                    quote_char = '"'
                else:
                    output.append('\\"')
                continue
            output.append(char)
            continue
        if char in {'"', "'"}:
            in_string = True
            quote_char = char
            output.append('"')
        elif char in "{[":
            stack.append("}" if char == "{" else "]")
            output.append(char)
        elif char in "}]":
            if stack and stack[-1] == char:
                stack.pop()
                output.append(char)
            else:
                # A stray closer is usually trailing model noise.
                continue
        else:
            output.append(char)
    if in_string:
        output.append('"')
    repaired = "".join(output)
    repaired = re.sub(r",\s*([}\]])", r"\1", repaired)
    while stack:
        repaired += stack.pop()
    return repaired


def _regex_extract_llm_fields(raw_text: str) -> dict:
    """Last-resort extraction for useful fields from JSON-like but unparseable text."""
    text = ensure_str(raw_text, max_length=24000)
    result = {}
    desc_match = re.search(
        r"""["']?description["']?\s*:\s*["'](.*?)(?=\s*,\s*["'](?:tags|objects|scene|semantic_note|media_type|visible_text)["']\s*:|\s*}\s*$)""",
        text, re.IGNORECASE | re.DOTALL,
    )
    if desc_match:
        description = desc_match.group(1).replace(r'\\"', '"').replace(r'\\n', ' ')
        result["description"] = description.strip().strip('"\' ')
    scene_match = re.search(r"""["']?scene["']?\s*:\s*["']([^"'\r\n}]*)""", text, re.IGNORECASE)
    if scene_match:
        result["scene"] = scene_match.group(1).strip()
    tags_match = re.search(
        r"""["']?tags["']?\s*:\s*(\[[\s\S]*?\]|"[^"]*"|'[^']*'|[^,\r\n}]+)""",
        text, re.IGNORECASE,
    )
    if tags_match:
        tag_text = tags_match.group(1).strip()
        try:
            result["tags"] = json.loads(tag_text)
        except Exception:
            result["tags"] = tag_text.strip("[]\"' ")
    return result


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
    """Terminal per-file Vision failure carrying the original model output."""

    def __init__(self, message, *, raw_response="", error_kind="vision"):
        super().__init__(ensure_str(message, "Vision analysis failed", 4000))
        self.raw_response = ensure_str(raw_response, max_length=24000)
        self.error_kind = ensure_str(error_kind, "vision", 40)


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

    def _remember_model(self, name: str | None) -> None:
        value = str(name or "").strip()
        if not value:
            return
        with _OLLAMA_USAGE_LOCK:
            _OLLAMA_USED_MODELS.add(value)

    def begin_stage(self, owner: str) -> None:
        """Hold shared Ollama models while any catalog/background stage still uses them."""
        key = str(owner or "").strip()
        if not key:
            raise ValueError("Ollama stage owner must be non-empty.")
        with _OLLAMA_USAGE_LOCK:
            _OLLAMA_ACTIVE_STAGE_LEASES.add(key)

    async def end_stage(self, owner: str, *, reason: str = "stage_complete") -> list[str]:
        """Release one stage lease and unload models only after every consumer has drained."""
        key = str(owner or "").strip()
        with _OLLAMA_USAGE_LOCK:
            if key:
                _OLLAMA_ACTIVE_STAGE_LEASES.discard(key)
            active_lease_count = len(_OLLAMA_ACTIVE_STAGE_LEASES)
        if active_lease_count:
            logger.info(
                "Deferring Ollama unload at %s: %s stage lease(s) still active.",
                reason,
                active_lease_count,
            )
            return []
        return await self.unload_used_models(reason=reason)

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
        # The configured TTL is a fallback; the pipeline explicitly unloads at stage barriers.
        return str(getattr(settings, "ollama_keep_alive", "15m") or "15m")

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
        keep_alive: str | int | None = None,
        system_prompt_override: str | None = None,
    ):
        """Stream Ollama output while serializing all inference requests.

        Only the current request's rolling token tail is retained for live UI;
        complete output is assembled transiently because callers need to parse it.
        """
        self.base = self.refresh_base()
        selected_model = ensure_str(model or (getattr(settings, "chat_model", "") if thinking_role == "assistant" else "") or settings.text_model, "qwen2.5:7b", 160)
        self._remember_model(selected_model)
        if keep_alive is None:
            keep_alive = self.keep_alive
        role_fields = {
            "vision": "vision_thinking",
            "assistant": "assistant_thinking",
            "grouping": "grouping_thinking",
        }
        requested_thinking = (
            False
            if thinking_role in {"vision", "grouping", "summarization"}
            else (
                bool(getattr(settings, role_fields.get(thinking_role, "assistant_thinking"), False))
                if thinking_override is None else bool(thinking_override)
            )
        )
        generation_options = dict(options) if isinstance(options, dict) else {}
        generation_options["temperature"] = 0.2
        # Keep the KV cache within 4K context on every standard inference workload.
        generation_options["num_ctx"] = 4096
        if thinking_role == "vision":
            generation_options["repeat_penalty"] = 1.25
            generation_options["repeat_last_n"] = 128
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
                    ensure_str(stream_state["done_reason"])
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
            # Do not route stream tokens through ensure_str: a single space is meaningful.
            fragment = _stream_fragment_text(fragment)
            if fragment == "":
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
                        raise RuntimeError(ensure_str(item["error"], "Ollama stream returned an error", 2000))
                    if mode == "generate":
                        await on_fragment(item.get("thinking"), True)
                        await on_fragment(item.get("response"), False)
                    else:
                        message = item.get("message") or {}
                        if not isinstance(message, dict):
                            message = {"content": message}
                        await on_fragment(message.get("thinking"), True)
                        await on_fragment(message.get("content"), False)

                    if ensure_bool(item.get("done"), False):
                        stream_state["done"] = True
                        stream_state["done_reason"] = ensure_str(item.get("done_reason"))
                        stream_state["eval_count"] = int(ensure_float(item.get("eval_count"), stream_state["output_chunks"], minimum=0, maximum=100000000))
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
                raise _IncompleteOllamaStreamError(f"Ollama {url} закрыла stream без done=true.")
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
                        if not isinstance(item, dict):
                            raise ValueError("SSE payload root must be an object")
                        choices = item.get("choices")
                        choice = choices[0] if isinstance(choices, list) and choices else {}
                        if not isinstance(choice, dict):
                            choice = {}
                        delta = choice.get("delta") or {}
                        if not isinstance(delta, dict):
                            delta = {"content": delta}
                    except (TypeError, ValueError, IndexError):
                        logger.warning("Ollama OpenAI stream returned malformed SSE data: %r", data[:500])
                        continue
                    await on_fragment(delta.get("reasoning_content") or delta.get("thinking"), True)
                    await on_fragment(delta.get("content"), False)
                    if choice.get("finish_reason") is not None:
                        stream_state["done"] = True
                        stream_state["done_reason"] = ensure_str(choice.get("finish_reason"))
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
                raise _IncompleteOllamaStreamError(f"Ollama {url} закрыла OpenAI stream без [DONE], finish_reason или полного JSON.")
            return _strip_thinking_blocks("".join(response_parts))

        await publish("started", model=selected_model)
        try:
            async with _ollama_inference_slot():
                self._remember_model(selected_model)
                async with self._http_client(httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=15.0)) as client:
                    if thinking_role == "vision":
                        # Vision must follow the live /model-config value exactly.
                        # Do not let a cached /api/show capability guess silently
                        # override the operator's Think Mode switch.
                        thinking = requested_thinking
                    elif not requested_thinking:
                        # Explicit no-thinking workloads do not need an /api/show probe.
                        thinking = False
                    else:
                        thinking_supported = await self._model_supports_thinking(client, selected_model)
                        thinking = requested_thinking and thinking_supported
                    if thinking_role == "vision":
                        default_tokens = 780
                        max_tokens = 800
                    elif thinking_role == "grouping":
                        default_tokens = 760
                        max_tokens = 800
                    elif thinking_role == "summarization":
                        default_tokens = 700
                        max_tokens = 800
                    else:
                        default_tokens = 512
                        max_tokens = 4096
                    requested_tokens = int(ensure_float(
                        generation_options.get("num_predict"), default_tokens, minimum=32, maximum=max_tokens
                    ))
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
                    system_prompt = _generation_system_prompt(
                        thinking_role,
                        thinking,
                        system_prompt_override,
                    )
                    inference_prompt = str(prompt)
                    payload = {
                        "model": selected_model,
                        "prompt": inference_prompt,
                        "think": thinking,
                        "stream": True,
                        "keep_alive": keep_alive,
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
                    endpoint_errors: list[str] = []
                    # Each endpoint is an independent transport attempt. A model can
                    # close one streaming route early for a particular image while
                    # another Ollama route still completes the same inference.
                    response_parts.clear()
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
                        if not self._is_missing_endpoint(exc) and exc.response.status_code < 500:
                            raise RuntimeError(
                                f"Ollama API {self.base}/api/generate вернул HTTP "
                                f"{exc.response.status_code}: {body or 'сервер не передал пояснение'}"
                            ) from exc
                        native_status = exc.response.status_code
                        endpoint_errors.append(f"/api/generate HTTP {exc.response.status_code}: {body}")
                    except (_IncompleteOllamaStreamError, httpx.TransportError) as exc:
                        endpoint_errors.append(f"/api/generate: {type(exc).__name__}: {str(exc)[:500]}")
                        logger.warning(
                            "Ollama /api/generate stream failed; trying /api/chat: model=%s media=%s error=%s",
                            selected_model, media_id or file_name, exc, exc_info=True,
                        )
                    finally:
                        # Never mix a truncated prefix from one endpoint with the
                        # response produced by the next endpoint.
                        response_parts.clear()

                    chat_payload = {
                        "model": selected_model,
                        "messages": (
                            [{"role": "system", "content": system_prompt}] if system_prompt else []
                        ) + [{"role": "user", "content": inference_prompt, "images": images or []}],
                        "think": thinking,
                        "stream": True,
                        "keep_alive": keep_alive,
                        "options": generation_options,
                    }
                    if response_format is not None:
                        chat_payload["format"] = response_format
                    response_parts.clear()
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
                        if not self._is_missing_endpoint(exc) and exc.response.status_code < 500:
                            raise RuntimeError(
                                f"Ollama API {self.base}/api/chat вернул HTTP "
                                f"{exc.response.status_code}: {body or 'сервер не передал пояснение'}"
                            ) from exc
                        chat_status = exc.response.status_code
                        endpoint_errors.append(f"/api/chat HTTP {exc.response.status_code}: {body}")
                    except (_IncompleteOllamaStreamError, httpx.TransportError) as exc:
                        endpoint_errors.append(f"/api/chat: {type(exc).__name__}: {str(exc)[:500]}")
                        logger.warning(
                            "Ollama /api/chat stream failed; trying OpenAI-compatible endpoint: model=%s media=%s error=%s",
                            selected_model, media_id or file_name, exc, exc_info=True,
                        )
                    finally:
                        response_parts.clear()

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
                    response_parts.clear()
                    try:
                        result = await consume_openai(
                            client,
                            f"{self.base}/v1/chat/completions",
                            openai_payload,
                            stop_on_json=response_format is not None,
                        )
                    except (httpx.HTTPStatusError, httpx.TransportError, _IncompleteOllamaStreamError) as exc:
                        body = (exc.response.text or "").strip()[:1200] if isinstance(exc, httpx.HTTPStatusError) else str(exc)[:1200]
                        raise RuntimeError(
                            f'Ollama не смогла завершить генерацию модели "{selected_model}" ни через один endpoint. '
                            f"/api/generate HTTP {native_status}; /api/chat HTTP {chat_status}. "
                            f"Пустые ответы: {'; '.join(empty_responses) or 'нет'}. "
                            f"Ошибки потоков: {'; '.join(endpoint_errors) or 'нет'}. "
                            f"/v1/chat/completions: {type(exc).__name__}: {body or 'без тела ответа'}."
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
        last_generation_error = ""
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

            # Vision is deliberately non-thinking on bounded VRAM systems.
            vision_thinking = False
            first_attempt_tokens = 780
            self.trace(
                "-> Прочитан Think Mode из актуальных runtime settings",
                media_id=media_id,
                file_name=file_label,
                vision_thinking=vision_thinking,
                source="model_config.json -> settings.vision_thinking",
                num_predict=first_attempt_tokens,
            )

            base_prompt = (
                "Проанализируй изображение для личного архива. Отвечай СТРОГО на русском языке одним JSON-объектом. "
                "Использование английских слов запрещено, кроме дословного оригинального текста вывесок и экранов в visible_text. "
                "description — строго плоская строка из 3–4 живых предложений на русском языке, НЕ объект и НЕ массив. "
                "objects — плоский массив русских строк (3–12 коротких названий объектов без координат). "
                "object_boxes — отдельный массив до 12 конкретных видимых объектов: для каждого верни label "
                "(короткое название на русском), description (что именно находится внутри рамки) и bbox_2d "
                "в формате [x_min,y_min,x_max,y_max] на шкале 0..1000 относительно всего изображения; "
                "координаты должны охватывать сам объект, а не приблизительную область сцены. Не выдумывай рамки "
                "для невидимых или неоднозначных объектов. Если объект нельзя уверенно обвести, не добавляй его. "
                "tags — плоский массив русских строк (6–12 точных поисковых тегов). Не вкладывай словари "
                "в description, tags или objects. scene — краткая тема сцены, "
                "mood — короткое описание настроения, атмосферы и визуального вайба (например, спокойный, праздничный, "
                "напряжённый, ностальгический); указывай его только если настроение подтверждается визуальными признаками. "
                "semantic_note (одна короткая фраза о месте, событии или теме для смысловой группировки архива), "
                "media_type (один тип: скриншот, документ, портрет, пейзаж, мем, игровой скриншот, фото, видео), "
                "visible_text (только уверенно читаемый текст в оригинальной письменности, без перевода), adult_content (true только при явной наготе/сексуальном "
                "контенте для взрослых; купальники, обычная одежда, медицинские/художественные изображения сами по себе "
                "не считаются 18+), adult_confidence (число 0..1), adult_reason (коротко по-русски). "
                "vision_face_present (true, если на исходном изображении отчётливо видно хотя бы одно человеческое лицо, иначе false), "
                "vision_face_count (целое число от 0 до 50 — оценка количества отдельных видимых человеческих лиц; считай только "
                "лица с различимыми чертами, не угадывай невидимые/находящиеся за кадром лица), "
                "vision_face_confidence (число 0..1 — уверенность именно в оценке количества). "
                "Не определяй личность людей и не пытайся назвать их. Это независимая приблизительная проверка, "
                "она не заменяет локальный детектор и не должна подгоняться под его результат. "
                "Не начинай описание с канцелярских фраз «На изображении представлено/видно». Не повторяй один объект "
                "несколько раз и не описывай его расположение координатами. Не возвращай пустой объект и не используй Markdown. "
                "Учитывай имя файла и папку как подсказку, но не как доказательство. Не называй людей по имени, не угадывай "
                "точное место и дату. Отделяй факт от предположения, не выдумывай невидимые детали.\\n"
                f"Контекст из имени и пути файла: {context or Path(path).name}"
            )
            compact_retry_instruction = (
                "Предыдущая генерация оборвалась или вернула невалидный JSON. Сожми ответ без потери главного: "
                "ровно 2 коротких предложения в description, не более 4 объектов и 4 object_boxes. "
                "Для object_boxes сохрани label, краткое описание и bbox_2d [x_min,y_min,x_max,y_max] в шкале 0..1000; "
                "objects/tags оставь плоскими массивами русских строк. Видимый текст оставь только если он "
                "действительно читается. Сохрани поля vision_face_present, vision_face_count и vision_face_confidence. "
                "Не дублируй объекты. Верни только полный валидный JSON с закрывающей скобкой.\\n\\n"
            )

            for attempt in range(2):
                is_retry = attempt == 1
                prompt = (compact_retry_instruction + base_prompt) if is_retry else base_prompt
                num_predict = 700 if is_retry else first_attempt_tokens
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
                    think_mode=False,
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
                            "num_ctx": 4096,
                            "num_predict": num_predict,
                            "repeat_penalty": 1.25,
                            "repeat_last_n": 128,
                        },
                        thinking_role="vision",
                        stream_context=attempt_context,
                        thinking_override=False,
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
                    last_generation_error = last_error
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

                raw_object_boxes = result.get("object_boxes") or result.get("objects")
                result = normalize_llm_payload(
                    result,
                    file_name=file_label,
                    folder_name=Path(path).parent.name,
                )
                result["object_boxes"] = normalize_vision_object_boxes(raw_object_boxes)
                if result["object_boxes"] and not result.get("objects"):
                    result["objects"] = ensure_list_of_str(
                        [row["label"] for row in result["object_boxes"]],
                        max_items=12,
                        max_length=120,
                    )
                result["_raw_response"] = ensure_str(last_raw, max_length=24000)
                objects = ensure_list_of_str(result.get("objects"))
                tags = ensure_list_of_str(result.get("tags"))
                meaningful = any((
                    ensure_str(result.get("description")),
                    ensure_str(result.get("scene")),
                    bool(objects),
                    bool(result.get("object_boxes")),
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
                is_partial = ensure_str(result.get("_quality"), "complete") == "partial"
                if meaningful and (last_done_reason != "length" or is_retry) and (not is_partial or is_retry):
                    result["_quality"] = ensure_str(result.get("_quality"), "complete")
                    return result

                if is_partial:
                    last_error = "Ответ содержит только частично восстановленные поля; выполняется компактный повтор."
                elif not meaningful:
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
                f"Ollama Vision ({settings.vision_model}) не вернула полный ответ "
                f"за {VISION_FILE_TIMEOUT_SECONDS:.0f} секунд или после одной повторной попытки "
                f"(последний ответ: {len(ensure_str(last_raw))} символов, "
                f"done_reason={last_done_reason or 'не указан'}). "
                f"Причина: {last_error or 'пустой или неполный JSON'}"
            )
            self.trace(
                "-> Vision завершила попытки; применяю безопасное частичное восстановление",
                media_id=media_id,
                file_name=file_label,
                elapsed_seconds=round(time.monotonic() - started_at, 3),
                error=last_error or "invalid_or_empty_json",
            )

            # Transport/model failures are retained for the stage-level Chat healer.
            # Bad-but-present model text is saved as a partial result and never kills
            # the file's remaining indexing stages.
            if not ensure_str(last_raw):
                raise VisionAnalysisError(
                    message,
                    raw_response=last_raw,
                    error_kind="generation" if last_generation_error else "empty_response",
                )

            salvage = self.parse_json(last_raw, strict=False) if ensure_str(last_raw) else {}
            salvage = normalize_llm_payload(
                salvage,
                file_name=file_label,
                folder_name=Path(path).parent.name,
            )
            if not ensure_str(salvage.get("description")):
                salvage["description"] = fallback_media_description(
                    file_label,
                    Path(path).parent.name,
                )
            if not ensure_list_of_str(salvage.get("tags")):
                salvage["tags"] = fallback_media_tags(file_label, Path(path).parent.name)
            salvage["_quality"] = "partial"
            salvage["_parse_level"] = ensure_str(salvage.get("_parse_level"), "vision_fallback")
            salvage["_raw_response"] = ensure_str(last_raw, max_length=24000)
            salvage["_warning"] = ensure_str(message, max_length=1200)
            salvage["_analysis_error"] = ensure_str(message, max_length=2000)
            return salvage

        except asyncio.CancelledError:
            raise
        except VisionAnalysisError:
            raise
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
            raise VisionAnalysisError(message) from timeout_error
        except Exception as exc:
            self.trace(
                "-> Ошибка подготовки или анализа изображения; фиксирую ошибку файла",
                media_id=media_id,
                file_name=file_label,
                elapsed_seconds=round(time.monotonic() - started_at, 3),
                error=str(exc)[:1000],
            )
            raise VisionAnalysisError(f"Ollama Vision: {str(exc)[:1000]}") from exc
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
                options={'temperature': 0.2, 'num_ctx': 4096, 'num_predict': 700, 'repeat_penalty': 1.25, 'repeat_last_n': 128},
                thinking_role='vision',
                thinking_override=False,
                keep_alive=self.keep_alive,
                response_format="json",
            )
            data = self.parse_json(raw, strict=True)
            score = data.get("nsfw_score", data.get("score"))
            if score is None:
                if '"adult_content"' not in raw and "'adult_content'" not in raw:
                    raise RuntimeError("Ollama Vision не вернула nsfw_score.")
                score = 90 if ensure_bool(data.get("adult_content"), False) else 0
            score = ensure_float(score, 0.0, minimum=0.0, maximum=100.0)
            confidence = ensure_float(
                data.get("confidence", data.get("nsfw_confidence", data.get("adult_confidence", 0))),
                0.0,
                minimum=0.0,
                maximum=1.0,
            )
            if not 0.0 < confidence <= 1.0:
                raise RuntimeError("Ollama Vision не вернула корректную уверенность.")
            return {
                "score": score,
                "confidence": confidence,
                "category": ensure_str(data.get("category"), "unknown", 80).casefold(),
                "reason": ensure_str(data.get("reason") or data.get("adult_reason"), max_length=500),
            }
        finally:
            del encoded
            if collect_large_image:
                gc.collect()

    @staticmethod
    def parse_json(raw, *, strict: bool = False):
        """Four-level, non-throwing LLM JSON recovery with a strict empty-output guard."""
        raw_text = ensure_str(raw, max_length=24000)
        cleaned = _strip_thinking_blocks(raw_text)
        cleaned = re.sub(r"(?is)```\s*(?:json|javascript|js)?\s*", "", cleaned)
        cleaned = cleaned.replace("```", "").strip()
        if not cleaned:
            if strict:
                raise ValueError("Ollama вернула пустой ответ вместо JSON.")
            return normalize_llm_payload({}, default_media_type="")

        parsed = None
        parse_level = ""
        errors = []

        # Level 1: native JSON, including JSON in a Markdown fence or surrounded by prose.
        candidates = [cleaned]
        first = cleaned.find("{")
        last = cleaned.rfind("}")
        if first >= 0:
            candidates.append(cleaned[first:last + 1] if last >= first else cleaned[first:])
        for candidate in candidates:
            try:
                parsed = json.loads(candidate)
                parse_level = "json"
                break
            except Exception as exc:
                errors.append(str(exc))

        # Level 2: repair trailing commas, escaped embedded quotes and truncated endings.
        if parsed is None and first >= 0:
            candidate = cleaned[first:last + 1] if last >= first else cleaned[first:]
            try:
                parsed = json.loads(_repair_json_candidate(candidate))
                parse_level = "repaired"
            except Exception as exc:
                errors.append(str(exc))
                try:
                    # Optional dependency is used when installed, but the parser remains
                    # fully functional without it (e.g. minimal CI/offline installs).
                    from json_repair import repair_json
                    parsed = repair_json(candidate, return_objects=True)
                    parse_level = "json_repair"
                except Exception as repair_error:
                    errors.append(str(repair_error))

        # A top-level array is not a schema-conforming response, but its values can
        # still be converted into a useful partial description.
        if isinstance(parsed, list):
            parsed = {"description": parsed, "_quality": "partial"}
            parse_level = "array_fallback"
        if isinstance(parsed, dict):
            parsed["_quality"] = "complete" if parse_level == "json" else "repaired"
            parsed["_parse_level"] = parse_level
            parsed["_raw_response"] = raw_text
            return normalize_llm_payload(parsed)

        # Level 3: recover the fields most useful for indexing from broken JSON.
        extracted = _regex_extract_llm_fields(cleaned)
        if extracted:
            extracted["_quality"] = "partial"
            extracted["_parse_level"] = "regex"
            extracted["_raw_response"] = raw_text
            return normalize_llm_payload(extracted)

        # Level 4: graceful degradation. A non-JSON answer is still searchable text.
        # Empty output remains an error in strict mode so the queue can distinguish
        # a disconnected model from a bad-but-useful natural-language answer.
        fallback_text = cleaned[:8000]
        if fallback_text:
            fallback = {
                "description": fallback_text,
                "tags": [],
                "objects": [],
                "_quality": "partial",
                "_parse_level": "plain_text",
                "_raw_response": raw_text,
            }
            return normalize_llm_payload(fallback)
        if strict:
            raise ValueError("Ответ Ollama не содержит ни JSON, ни восстанавливаемого текста.")
        logger.warning("Ollama returned no parseable content; returning empty partial payload")
        return normalize_llm_payload({"_quality": "partial", "_parse_level": "empty"})

    async def embed(self, text: str, model: str | None = None):
        self.base = self.refresh_base()
        selected_model = ensure_str(model or settings.embedding_model)
        self._remember_model(selected_model)
        input_text = ensure_str(text, max_length=32000)
        if not input_text:
            raise RuntimeError("Пустой текст нельзя отправить в embedding-модель.")

        def normalize_vector(value, source: str) -> list[float]:
            if isinstance(value, dict):
                value = value.get("embedding") or value.get("vector")
            if not isinstance(value, (list, tuple)) or not value:
                raise RuntimeError(f"{source}: embedding отсутствует или имеет неверный тип.")
            vector = []
            for item in value:
                try:
                    number = float(item)
                except (TypeError, ValueError, OverflowError) as exc:
                    raise RuntimeError(f"{source}: embedding содержит нечисловое значение.") from exc
                if number != number or number in (float("inf"), float("-inf")):
                    raise RuntimeError(f"{source}: embedding содержит NaN/Infinity.")
                vector.append(number)
            return vector

        async with _ollama_inference_slot():
            self._remember_model(selected_model)
            timeout = httpx.Timeout(connect=15.0, read=60.0, write=30.0, pool=15.0)
            async with self._http_client(timeout) as client:
                try:
                    response = await client.post(
                        f"{self.base}/api/embed",
                        json={
                            "model": selected_model,
                            "input": input_text,
                            "keep_alive": self.keep_alive,
                            "options": {"num_ctx": 2048},
                        },
                    )
                    response.raise_for_status()
                    data = response.json()
                    if not isinstance(data, dict):
                        raise RuntimeError("Ollama /api/embed вернула не JSON-объект.")
                    embeddings = data.get("embeddings")
                    if not isinstance(embeddings, list) or not embeddings:
                        raise RuntimeError("Ollama не вернула embedding. Проверь embedding-модель.")
                    self.api_compatibility = getattr(self, "api_compatibility", "native-api")
                    return normalize_vector(embeddings[0], "Ollama /api/embed")
                except httpx.HTTPStatusError as native_error:
                    if not self._is_missing_endpoint(native_error):
                        raise

                response = await client.post(
                    f"{self.base}/v1/embeddings",
                    json={"model": selected_model, "input": input_text},
                )
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, dict):
                    raise RuntimeError("Ollama /v1/embeddings вернула не JSON-объект.")
                items = data.get("data")
                first_item = items[0] if isinstance(items, list) and items else None
                if not isinstance(first_item, dict):
                    raise RuntimeError("Ollama OpenAI-compatible API не вернул embedding. Проверь embedding-модель.")
                vector = normalize_vector(first_item.get("embedding"), "Ollama /v1/embeddings")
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
        selected_model = ensure_str(model or getattr(settings, "chat_model", "") or settings.text_model)
        self._remember_model(selected_model)
        supplied_options = options if isinstance(options, dict) else {}
        chat_options = {"temperature": 0.2, "num_ctx": 4096, "num_predict": 512, **supplied_options}
        chat_options["num_ctx"] = 4096
        default_tokens = 1200 if think is True else 400 if think is False else 512
        max_tokens = 1500 if think is True else 400 if think is False else 512
        chat_options["num_predict"] = max(
            32,
            min(max_tokens, int(ensure_float(chat_options.get("num_predict"), default_tokens))),
        )
        source_messages = messages if isinstance(messages, (list, tuple)) else [messages]
        chat_messages = []
        for message in source_messages:
            if isinstance(message, dict):
                chat_messages.append(dict(message))
            else:
                chat_messages.append({"role": "user", "content": ensure_str(message)})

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
            "keep_alive": self.keep_alive,
            "options": chat_options,
        }
        if think is not None:
            payload["think"] = bool(think)
        if response_format is not None:
            payload["format"] = response_format

        async with _ollama_inference_slot():
            self._remember_model(selected_model)
            timeout = httpx.Timeout(connect=15.0, read=60.0, write=30.0, pool=15.0)
            async with self._http_client(timeout) as client:
                native_empty = ""
                try:
                    response = await client.post(f"{self.base}/api/chat", json=payload)
                    response.raise_for_status()
                    native_body = response.json()
                    if not isinstance(native_body, dict):
                        native_body = {}
                    native_message = native_body.get("message") or {}
                    if not isinstance(native_message, dict):
                        native_message = {"content": native_message}
                    native_content = ensure_str(native_message.get("content"))
                    if native_content:
                        return native_content
                    native_empty = (
                        "HTTP 200, но поле message.content пустое "
                        f"(done_reason={ensure_str(native_body.get('done_reason'), 'не указан')}, "
                        f"eval_count={ensure_str(native_body.get('eval_count'), '0')})"
                    )
                    logger.warning(
                        "Ollama /api/chat вернула пустое message.content: model=%s; %s",
                        selected_model, native_empty,
                    )
                except httpx.HTTPStatusError as native_error:
                    if not self._is_missing_endpoint(native_error):
                        raise
                    native_empty = f"HTTP {native_error.response.status_code} (endpoint отсутствует)"
                except (ValueError, TypeError, AttributeError) as native_parse_error:
                    native_empty = (
                        "HTTP 200, но тело /api/chat имеет невалидную JSON-структуру: "
                        + ensure_str(native_parse_error, max_length=400)
                    )
                    logger.warning(
                        "Ollama /api/chat returned malformed JSON; trying OpenAI-compatible fallback: model=%s error=%s",
                        selected_model, native_parse_error, exc_info=True,
                    )

                openai_messages = []
                for message in chat_messages:
                    message_content = message.get("content")
                    raw_images = message.get("images") or []
                    if isinstance(raw_images, (str, bytes)):
                        message_images = [ensure_str(raw_images)]
                    elif isinstance(raw_images, (list, tuple)):
                        message_images = [ensure_str(item) for item in raw_images if ensure_str(item)]
                    else:
                        message_images = []
                    if message_images or isinstance(message_content, (list, dict)):
                        content_parts = []
                        if isinstance(message_content, list):
                            for part in message_content:
                                if isinstance(part, dict):
                                    content_parts.append(part)
                                else:
                                    text_part = ensure_str(part)
                                    if text_part:
                                        content_parts.append({"type": "text", "text": text_part})
                        elif isinstance(message_content, dict):
                            text_part = ensure_str(message_content)
                            if text_part:
                                content_parts.append({"type": "text", "text": text_part})
                        else:
                            text_part = ensure_str(message_content)
                            if text_part:
                                content_parts.append({"type": "text", "text": text_part})
                        for encoded_image in message_images:
                            image_value = ensure_str(encoded_image)
                            if not image_value:
                                continue
                            image_url = (
                                image_value if image_value.startswith(("data:", "http://", "https://"))
                                else f"data:image/jpeg;base64,{image_value}"
                            )
                            content_parts.append({"type": "image_url", "image_url": {"url": image_url}})
                        message_content = content_parts
                    else:
                        message_content = ensure_str(message_content)
                    openai_messages.append({
                        "role": ensure_str(message.get("role"), "user"),
                        "content": message_content,
                    })

                openai_payload = {
                    "model": selected_model,
                    "messages": openai_messages,
                    "stream": False,
                    "temperature": ensure_float(chat_options.get("temperature"), 0.2, minimum=0.0, maximum=2.0),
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
                try:
                    openai_body = response.json()
                except (ValueError, TypeError) as openai_parse_error:
                    raise RuntimeError(
                        "Ollama OpenAI-compatible Chat endpoint вернул невалидный JSON: "
                        + ensure_str(openai_parse_error, max_length=400)
                    ) from openai_parse_error
                if not isinstance(openai_body, dict):
                    openai_body = {}
                choices = openai_body.get("choices") or []
                first_choice = choices[0] if isinstance(choices, list) and choices else {}
                if not isinstance(first_choice, dict):
                    first_choice = {}
                openai_message = first_choice.get("message") or {}
                if not isinstance(openai_message, dict):
                    openai_message = {"content": openai_message}
                openai_content = ensure_str(openai_message.get("content"))
                if openai_content:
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

    async def unload_used_models(
        self,
        *,
        reason: str = "stage_complete",
        force: bool = False,
    ) -> list[str]:
        """Unload tracked Ollama models only after every consumer has released its stage lease."""
        with _OLLAMA_USAGE_LOCK:
            active_count = len(_OLLAMA_ACTIVE_STAGE_LEASES)
        if active_count and not force:
            logger.info(
                "Deferring Ollama unload at %s: %s stage lease(s) still active.",
                reason,
                active_count,
            )
            return []

        unloaded: list[str] = []
        failed: list[str] = []
        async with _ollama_inference_slot():
            # Re-check after acquiring the inference slot. A new stage may have
            # started while this unload was waiting behind a request.
            with _OLLAMA_USAGE_LOCK:
                active_count = len(_OLLAMA_ACTIVE_STAGE_LEASES)
                if active_count and not force:
                    logger.info(
                        "Deferring Ollama unload at %s: %s stage lease(s) became active.",
                        reason,
                        active_count,
                    )
                    return []
                models = sorted(_OLLAMA_USED_MODELS)
            for model_name in models:
                try:
                    await self.unload(model_name)
                    unloaded.append(model_name)
                except Exception:
                    failed.append(model_name)
                    logger.warning(
                        "Could not unload Ollama model %s at %s.", model_name, reason, exc_info=True
                    )
        with _OLLAMA_USAGE_LOCK:
            _OLLAMA_USED_MODELS.difference_update(unloaded)
            _OLLAMA_USED_MODELS.update(failed)
        if unloaded:
            logger.info("Released %s Ollama model(s) at %s: %s", len(unloaded), reason, ", ".join(unloaded))
        return unloaded

