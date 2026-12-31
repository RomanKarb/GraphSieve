# SPDX-License-Identifier: GPL-3.0-only
import unittest
from app.core.config import settings
from unittest.mock import AsyncMock, Mock, patch
import asyncio
import json
import threading

from app.services.ai import (
    OllamaService,
    normalize_ollama_model_name,
    ollama_error_message,
    ollama_model_matches,
    _complete_json_object,
    VisionAnalysisError,
    _ollama_inference_slot,
    _OLLAMA_INFERENCE_LOCK,
    ensure_str, ensure_list_of_str, ensure_bool, ensure_float,
    normalize_llm_payload,
    safe_json_loads,
)
from app.services.modules import normalize_ollama_base_url, check_ollama_connection



class OllamaBaseUrlTests(unittest.TestCase):
    def test_api_suffix_is_removed_without_breaking_reverse_proxy_prefix(self):
        self.assertEqual(
            normalize_ollama_base_url(" http://127.0.0.1:11434/api/ "),
            "http://127.0.0.1:11434",
        )
        self.assertEqual(
            normalize_ollama_base_url("https://ai.example.test/ollama/api"),
            "https://ai.example.test/ollama",
        )
        self.assertEqual(
            normalize_ollama_base_url("http://127.0.0.1:11434/v1"),
            "http://127.0.0.1:11434",
        )

    def test_invalid_urls_are_rejected(self):
        with self.assertRaises(ValueError):
            normalize_ollama_base_url("127.0.0.1:11434")

    def test_connection_check_uses_normalized_url_and_non_fragile_timeout(self):
        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        opener = Mock()
        opener.open.return_value = FakeResponse()
        with patch("app.services.modules.urllib.request.build_opener", return_value=opener) as build_opener:
            connected, error = check_ollama_connection(
                "http://127.0.0.1:11434/api", timeout=6.0
            )

        self.assertTrue(connected, error)
        proxy_handler = build_opener.call_args.args[0]
        self.assertEqual(proxy_handler.proxies, {})
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:11434/api/version")
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 6.0)

    def test_connection_check_falls_back_when_version_endpoint_is_missing(self):
        import urllib.error

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        missing = urllib.error.HTTPError(
            "http://127.0.0.1:11434/api/version", 404, "Not Found", None, None
        )
        opener = Mock()
        opener.open.side_effect = [missing, FakeResponse()]
        with patch("app.services.modules.urllib.request.build_opener", return_value=opener) as build_opener:
            connected, error = check_ollama_connection("http://127.0.0.1:11434", timeout=6.0)

        self.assertTrue(connected, error)
        self.assertEqual(build_opener.call_count, 1)
        self.assertEqual(build_opener.call_args.args[0].proxies, {})
        self.assertEqual(
            [call.args[0].full_url for call in opener.open.call_args_list],
            [
                "http://127.0.0.1:11434/api/version",
                "http://127.0.0.1:11434/api/tags",
            ],
        )
        self.assertTrue(all(call.kwargs["timeout"] == 6.0 for call in opener.open.call_args_list))


class OllamaDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_models_refreshes_base_url_and_reads_tags(self):
        service = object.__new__(OllamaService)
        service.base = "http://stale-host:11434"
        service.refresh_base = Mock(return_value="http://127.0.0.1:11434")

        response = Mock()
        response.raise_for_status = Mock()
        response.json = Mock(return_value={
            "models": [{"name": "qwen2.5vl:7b", "size": 123, "details": {}}]
        })
        client = Mock()
        client.get = AsyncMock(return_value=response)
        context = AsyncMock()
        context.__aenter__.return_value = client
        context.__aexit__.return_value = False

        with patch("app.services.ai.httpx.AsyncClient", return_value=context) as client_factory:
            models = await service.models()

        self.assertFalse(client_factory.call_args.kwargs["trust_env"])
        service.refresh_base.assert_called_once()
        client.get.assert_awaited_once_with("http://127.0.0.1:11434/api/tags")
        self.assertEqual(models[0]["name"], "qwen2.5vl:7b")
        self.assertEqual(service.models_source, "/api/tags")

    async def test_models_fallback_to_openai_models_when_tags_are_empty(self):
        service = object.__new__(OllamaService)
        service.base = "http://127.0.0.1:11434"
        service.refresh_base = Mock(return_value=service.base)

        empty = Mock()
        empty.raise_for_status = Mock()
        empty.json = Mock(return_value={"models": []})
        fallback = Mock()
        fallback.raise_for_status = Mock()
        fallback.json = Mock(return_value={"data": [{"id": "qwen2.5vl:7b"}]})
        client = Mock()
        client.get = AsyncMock(side_effect=[empty, empty, empty, fallback])
        context = AsyncMock()
        context.__aenter__.return_value = client
        context.__aexit__.return_value = False

        with patch("app.services.ai.httpx.AsyncClient", return_value=context) as client_factory:
            models = await service.models()

        self.assertTrue(all(not call.kwargs["trust_env"] for call in client_factory.call_args_list))
        self.assertEqual(models[0]["name"], "qwen2.5vl:7b")
        self.assertEqual(service.models_source, "/v1/models (fallback)")

    async def test_native_tags_accept_model_id_and_model_name_fields(self):
        service = object.__new__(OllamaService)
        service.base = "http://127.0.0.1:11434"
        service.refresh_base = Mock(return_value=service.base)
        response = Mock()
        response.raise_for_status = Mock()
        response.json = Mock(return_value={
            "models": [
                {"model": "qwen3-vl:8b"},
                {"id": "llava:7b"},
                {"model_name": "minicpm-v:8b"},
            ]
        })
        client = Mock()
        client.get = AsyncMock(return_value=response)
        context = AsyncMock()
        context.__aenter__.return_value = client
        context.__aexit__.return_value = False

        with patch("app.services.ai.httpx.AsyncClient", return_value=context):
            models = await service.models()

        self.assertEqual([item["name"] for item in models], [
            "qwen3-vl:8b", "llava:7b", "minicpm-v:8b"
        ])


class OllamaPullTests(unittest.IsolatedAsyncioTestCase):
    async def test_pull_streams_progress_and_verifies_model_in_tags(self):
        service = object.__new__(OllamaService)
        service.base = "http://127.0.0.1:11434"
        service.refresh_base = Mock(return_value=service.base)
        service.models = AsyncMock(side_effect=[
            [],
            [{"name": "qwen2.5vl:7b"}],
        ])
        progress = []

        class FakeResponse:
            status_code = 200
            reason_phrase = "OK"

            async def aread(self):
                return b""

            async def aiter_lines(self):
                yield '{"status":"pulling manifest","completed":0,"total":100}'
                yield '{"status":"success"}'

        class StreamContext:
            async def __aenter__(self):
                return FakeResponse()

            async def __aexit__(self, *_args):
                return False

        class FakeClient:
            def stream(self, method, url, *, json):
                self.request = (method, url, json)
                return StreamContext()

        fake_client = FakeClient()

        class ClientContext:
            async def __aenter__(self):
                return fake_client

            async def __aexit__(self, *_args):
                return False

        async def on_progress(event):
            progress.append(event)

        with patch("app.services.ai.httpx.AsyncClient", return_value=ClientContext()) as client_factory:
            result = await service.pull("qwen2.5vl:7b", on_progress=on_progress)

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["installed_name"], "qwen2.5vl:7b")
        self.assertEqual(fake_client.request[0], "POST")
        self.assertEqual(
            fake_client.request[1],
            "http://127.0.0.1:11434/api/pull",
        )
        self.assertTrue(fake_client.request[2]["stream"])
        self.assertEqual([item["status"] for item in progress], ["pulling manifest", "success"])
        self.assertGreater(client_factory.call_args.kwargs["timeout"].read, 0)


class OllamaModelNameTests(unittest.TestCase):
    def test_latest_tag_matches_untagged_name_in_both_directions(self):
        self.assertEqual(normalize_ollama_model_name("nomic-embed-text:latest"), "nomic-embed-text")
        self.assertTrue(ollama_model_matches("nomic-embed-text:latest", "nomic-embed-text"))
        self.assertTrue(ollama_model_matches("nomic-embed-text", "nomic-embed-text:latest"))

    def test_explicit_non_latest_tags_remain_distinct(self):
        self.assertTrue(ollama_model_matches("llama3:8b", "llama3:8b"))
        self.assertFalse(ollama_model_matches("llama3:8b", "llama3:70b"))

    def test_name_matching_is_case_insensitive_and_trimmed(self):
        self.assertTrue(ollama_model_matches("  Nomic-Embed-Text:latest ", "nomic-embed-text"))


class OllamaPreflightTests(unittest.IsolatedAsyncioTestCase):
    async def test_preflight_accepts_live_server_even_when_model_list_is_empty(self):
        service = object.__new__(OllamaService)
        service.base = "http://127.0.0.1:11434"
        service.refresh_base = Mock(return_value=service.base)
        service.models = AsyncMock(return_value=[])

        response = Mock()
        response.raise_for_status = Mock()
        client = Mock()
        client.get = AsyncMock(return_value=response)
        context = AsyncMock()
        context.__aenter__.return_value = client
        context.__aexit__.return_value = False

        with patch("app.services.ai.httpx.AsyncClient", return_value=context) as client_factory:
            result = await service.preflight("custom-vision-model:latest")

        self.assertTrue(result["ok"])
        self.assertEqual(result["model"], "custom-vision-model:latest")
        self.assertEqual(result["health_endpoint"], "/api/version")
        self.assertFalse(client_factory.call_args.kwargs["trust_env"])
        service.models.assert_not_awaited()
        client.get.assert_awaited_once_with("http://127.0.0.1:11434/api/version")

    async def test_preflight_falls_back_to_tags_and_does_not_require_a_nonempty_list(self):
        import httpx

        service = object.__new__(OllamaService)
        service.base = "http://127.0.0.1:11434"
        service.refresh_base = Mock(return_value=service.base)
        service.models = AsyncMock(return_value=[])

        version_missing = httpx.Response(
            404, request=httpx.Request("GET", "http://127.0.0.1:11434/api/version")
        )
        tags_ok = httpx.Response(
            200, json={"models": []},
            request=httpx.Request("GET", "http://127.0.0.1:11434/api/tags")
        )
        client = Mock()
        client.get = AsyncMock(side_effect=[version_missing, tags_ok])
        context = AsyncMock()
        context.__aenter__.return_value = client
        context.__aexit__.return_value = False

        with patch("app.services.ai.httpx.AsyncClient", return_value=context):
            result = await service.preflight("vision-selected-in-settings:latest")

        self.assertTrue(result["ok"])
        self.assertEqual(result["health_endpoint"], "/api/tags")
        service.models.assert_not_awaited()


class OllamaThinkingOutputTests(unittest.TestCase):
    def test_parse_json_discards_think_blocks(self):
        raw = '<think>Reasoning must not reach the JSON parser.</think>\\n{"description":"Семейный снимок","tags":["семья"]}'
        parsed = OllamaService.parse_json(raw)
        self.assertEqual(parsed["description"], "Семейный снимок")
        self.assertEqual(parsed["tags"], ["семья"])

    def test_parse_json_removes_detector_coordinates_and_deduplicates_names(self):
        parsed = OllamaService.parse_json(
            '{"objects":["поезд",{"name":"вокзал","bbox_2d":[1,2,3,4]},'
            '{"position":[5,6]},"поезд"],"tags":["РЖД","РЖД","станция"],'
            '"semantic_note":" Поездка   МЖД 2023 "}'
        )
        self.assertEqual(parsed["objects"], ["поезд", "вокзал"])
        self.assertEqual(parsed["tags"], ["РЖД", "станция"])
        self.assertEqual(parsed["semantic_note"], "Поездка МЖД 2023")


class OllamaThinkingCapabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_thinking_capability_is_read_from_show_metadata(self):
        service = object.__new__(OllamaService)
        service.base = "http://127.0.0.1:11434"
        response = Mock()
        response.raise_for_status = Mock()
        response.json = Mock(return_value={"thinking": {"values": [False, True]}})
        client = Mock()
        client.post = AsyncMock(return_value=response)

        supported = await service._model_supports_thinking(client, "custom-qwen")

        self.assertTrue(supported)
        client.post.assert_awaited_once_with(
            "http://127.0.0.1:11434/api/show", json={"model": "custom-qwen"}
        )

    async def test_explicit_no_thinking_capability_overrides_model_name(self):
        service = object.__new__(OllamaService)
        service.base = "http://127.0.0.1:11434"
        response = Mock()
        response.raise_for_status = Mock()
        response.json = Mock(return_value={"thinking": {"values": [False]}})
        client = Mock()
        client.post = AsyncMock(return_value=response)

        supported = await service._model_supports_thinking(client, "qwen3:8b")

        self.assertFalse(supported)



class OllamaVisionRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_done_reason_length_triggers_one_compact_no_think_retry(self):
        service = object.__new__(OllamaService)
        calls = []

        async def fake_generate(prompt, *args, stream_context=None, **kwargs):
            calls.append((prompt, stream_context, kwargs))
            if len(calls) == 1:
                stream_context["done_reason"] = "length"
                return '{"description":"Текст оборвался'
            stream_context["done_reason"] = "stop"
            return (
                '<think>короткие скрытые рассуждения</think>'
                '{"description":"Человек стоит на городской улице.","scene":"улица",'
                '"objects":["человек","дома"],"tags":["город","улица"]}'
            )

        service.generate = AsyncMock(side_effect=fake_generate)
        service.chat = AsyncMock()
        with patch.object(settings, "vision_thinking", False), patch(
            "app.services.media_preview.prepare_media_image_bytes", return_value=b"bounded-jpeg"
        ):
            result = await service.describe_image("sample.jpg")

        self.assertEqual(result["description"], "Человек стоит на городской улице.")
        self.assertEqual(service.generate.await_count, 2)
        service.chat.assert_not_awaited()
        self.assertEqual(calls[0][2]["options"]["num_ctx"], 8192)
        self.assertEqual(calls[0][2]["options"]["num_predict"], 1200)
        self.assertIn("Предыдущая генерация оборвалась", calls[1][0])
        self.assertEqual(calls[1][2]["thinking_override"], False)
        self.assertEqual(calls[1][2]["options"]["num_predict"], 1200)

    async def test_invalid_json_triggers_exactly_one_compact_retry(self):
        service = object.__new__(OllamaService)
        service.generate = AsyncMock(side_effect=[
            "not a JSON response",
            '{"description":"Обычная городская улица.","scene":"улица","tags":["город"]}',
        ])
        service.chat = AsyncMock()
        with patch.object(settings, "vision_thinking", False), patch(
            "app.services.media_preview.prepare_media_image_bytes", return_value=b"bounded-jpeg"
        ):
            result = await service.describe_image("sample.jpg")

        self.assertEqual(result["description"], "Обычная городская улица.")
        self.assertEqual(service.generate.await_count, 2)
        service.chat.assert_not_awaited()
        self.assertIn("Предыдущая генерация оборвалась", service.generate.await_args_list[1].args[0])
        self.assertFalse(service.generate.await_args_list[1].kwargs["thinking_override"])

    async def test_two_invalid_vision_responses_return_partial_result_without_raising(self):
        service = object.__new__(OllamaService)
        service.generate = AsyncMock(side_effect=["   ", "   "])
        service.chat = AsyncMock()
        with patch.object(settings, "vision_thinking", False), patch(
            "app.services.media_preview.prepare_media_image_bytes", return_value=b"bounded-jpeg"
        ):
            result = await service.describe_image("sample.jpg")

        self.assertEqual(service.generate.await_count, 2)
        service.chat.assert_not_awaited()
        self.assertFalse(service.generate.await_args.kwargs["thinking_override"])
        self.assertEqual(service.generate.await_args.kwargs["options"]["num_predict"], 1200)
        self.assertEqual(result["_parse_quality"], "partial")
        self.assertIn("sample", result["description"])
        self.assertTrue(result["_analysis_error"])



class OllamaChatFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_native_chat_falls_back_with_openai_image_url_parts(self):
        service = object.__new__(OllamaService)
        service.base = "http://127.0.0.1:11434"

        native_response = Mock()
        native_response.raise_for_status = Mock()
        native_response.json = Mock(return_value={"message": {"content": ""}})
        compatible_response = Mock()
        compatible_response.raise_for_status = Mock()
        compatible_response.json = Mock(return_value={
            "choices": [{"message": {"content": '{"description":"Тестовый снимок"}'}}]
        })

        client = Mock()
        client.post = AsyncMock(side_effect=[native_response, compatible_response])
        client_context = AsyncMock()
        client_context.__aenter__.return_value = client
        client_context.__aexit__.return_value = False

        with patch.object(settings, "ollama_keep_alive", "5m"), patch("app.services.ai.httpx.AsyncClient", return_value=client_context):
            result = await service.chat(
                [{"role": "user", "content": "Опиши изображение", "images": ["Ym91bmRlZC1qcGVn"]}],
                model="qwen3-vl:2b",
                think=False,
            )

        self.assertIn("Тестовый снимок", result)
        openai_payload = client.post.await_args_list[1].kwargs["json"]
        user_message = next(message for message in openai_payload["messages"] if message["role"] == "user")
        image_part = user_message["content"][1]
        self.assertEqual(image_part["type"], "image_url")
        self.assertEqual(
            image_part["image_url"]["url"],
            "data:image/jpeg;base64,Ym91bmRlZC1qcGVn",
        )


class OllamaStreamRegressionTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _fake_stream_client(lines):
        class FakeResponse:
            status_code = 200

            def __init__(self):
                self.consumed = []
                self.closed = False

            async def aread(self):
                return b""

            async def aiter_lines(self):
                for line in lines:
                    self.consumed.append(line)
                    yield line

        response = FakeResponse()

        class StreamContext:
            async def __aenter__(self):
                return response

            async def __aexit__(self, *_args):
                response.closed = True
                return False

        class FakeClient:
            def __init__(self):
                self.request = None

            def stream(self, method, url, *, json):
                self.request = (method, url, json)
                return StreamContext()

        fake_client = FakeClient()

        class ClientContext:
            async def __aenter__(self):
                return fake_client

            async def __aexit__(self, *_args):
                return False

        return ClientContext(), fake_client, response

    async def test_json_stream_closes_immediately_after_root_object_before_whitespace_tail(self):
        lines = [
            json.dumps({"response": '{"description":'}),
            json.dumps({"response": '"Test room","scene":"home"}'}),
            json.dumps({"response": " "}),
            json.dumps({"response": "\n\n\n"}),
            json.dumps({"done": True, "eval_count": 90}),
        ]
        client_context, fake_client, response = self._fake_stream_client(lines)
        service = object.__new__(OllamaService)
        service.base = "http://127.0.0.1:11434"
        service.refresh_base = Mock(return_value=service.base)
        service._model_supports_thinking = AsyncMock(return_value=False)

        with patch("app.services.ai.httpx.AsyncClient", return_value=client_context) as client_factory:
            result = await service.generate(
                "Return a JSON object",
                model="qwen3-vl:8b",
                options={"num_ctx": 9999, "num_predict": 8192},
                thinking_role="vision",
                thinking_override=False,
                response_format="json",
                stream_context={"media_id": 41, "file_name": "sample.jpg"},
            )

        self.assertIn('"description":"Test room"', result)
        self.assertTrue(response.closed)
        self.assertEqual(len(response.consumed), 2)
        method, url, payload = fake_client.request
        self.assertEqual(method, "POST")
        self.assertEqual(url, "http://127.0.0.1:11434/api/generate")
        self.assertEqual(payload["format"], "json")
        self.assertEqual(payload["keep_alive"], -1)
        self.assertEqual(payload["options"]["num_ctx"], 8192)
        self.assertEqual(payload["options"]["num_predict"], 1200)
        self.assertEqual(payload["options"]["repeat_penalty"], 1.25)
        self.assertEqual(payload["options"]["repeat_last_n"], 128)
        self.assertFalse(payload["think"])
        self.assertEqual(payload["system"], "/no_think")
        self.assertFalse(payload["prompt"].endswith("/no_think"))
        self.assertIn("\n\n\n", payload["options"]["stop"])
        self.assertIn(chr(96) * 3, payload["options"]["stop"])
        self.assertEqual(client_factory.call_args.kwargs["timeout"].read, 120.0)

    async def test_vision_think_mode_true_is_sent_to_ollama_and_system_prompt(self):
        lines = [
            json.dumps({"response": '{"description":"room","scene":"home"}'}),
        ]
        client_context, fake_client, response = self._fake_stream_client(lines)
        service = object.__new__(OllamaService)
        service.base = "http://127.0.0.1:11434"
        service.refresh_base = Mock(return_value=service.base)
        service._model_supports_thinking = AsyncMock(return_value=False)
        request_context = {"media_id": 42, "file_name": "thinking.jpg"}

        with patch.object(settings, "vision_thinking", True), patch(
            "app.services.ai.httpx.AsyncClient", return_value=client_context
        ):
            result = await service.generate(
                "Return a JSON object",
                model="qwen3-vl:8b",
                options={"num_predict": 1500},
                thinking_role="vision",
                response_format="json",
                stream_context=request_context,
            )

        self.assertIn('"description":"room"', result)
        payload = fake_client.request[2]
        self.assertIs(payload["think"], True)
        self.assertEqual(payload["options"]["num_predict"], 1500)
        self.assertIn("не более 2–3 коротких предложений", payload["system"])
        self.assertNotIn("/no_think", payload["system"])
        service._model_supports_thinking.assert_not_awaited()

    async def test_native_done_true_breaks_without_waiting_for_server_connection_close(self):
        lines = [
            json.dumps({"response": '{"description":"done"}', "done": True, "eval_count": 12}),
            json.dumps({"response": "unreachable tail"}),
        ]
        client_context, fake_client, response = self._fake_stream_client(lines)
        service = object.__new__(OllamaService)
        service.base = "http://127.0.0.1:11434"
        service.refresh_base = Mock(return_value=service.base)
        service._model_supports_thinking = AsyncMock(return_value=False)

        with patch("app.services.ai.httpx.AsyncClient", return_value=client_context):
            result = await service.generate(
                "Return JSON", model="qwen3-vl:8b", response_format="json",
                thinking_override=False,
                options={"num_predict": 128},
            )

        self.assertIn('"description":"done"', result)
        self.assertEqual(len(response.consumed), 1)
        self.assertTrue(response.closed)

    async def test_openai_stream_closes_at_complete_json_without_waiting_for_done_chunk(self):
        import httpx

        first_content = json.dumps({
            "choices": [{"delta": {"content": '{"description":'}, "finish_reason": None}]
        })
        second_content = json.dumps({
            "choices": [{"delta": {"content": '"fallback"}'}, "finish_reason": None}]
        })
        tail = json.dumps({
            "choices": [{"delta": {"content": " "}, "finish_reason": None}]
        })

        class ErrorContext:
            async def __aenter__(self):
                response = httpx.Response(
                    404,
                    text="Not Found",
                    request=httpx.Request("POST", "http://127.0.0.1:11434/missing"),
                )
                response.raise_for_status()

            async def __aexit__(self, *_args):
                return False

        class FakeResponse:
            status_code = 200

            def __init__(self):
                self.consumed = []
                self.closed = False

            async def aread(self):
                return b""

            async def aiter_lines(self):
                for line in [
                    f"data: {first_content}",
                    f"data: {second_content}",
                    f"data: {tail}",
                    "data: [DONE]",
                ]:
                    self.consumed.append(line)
                    yield line

        response = FakeResponse()

        class StreamContext:
            async def __aenter__(self):
                return response

            async def __aexit__(self, *_args):
                response.closed = True
                return False

        class FakeClient:
            def __init__(self):
                self.requests = []

            def stream(self, method, url, *, json):
                self.requests.append((method, url, json))
                if url.endswith("/api/generate") or url.endswith("/api/chat"):
                    return ErrorContext()
                return StreamContext()

        fake_client = FakeClient()

        class ClientContext:
            async def __aenter__(self):
                return fake_client

            async def __aexit__(self, *_args):
                return False

        service = object.__new__(OllamaService)
        service.base = "http://127.0.0.1:11434"
        service.refresh_base = Mock(return_value=service.base)
        service._model_supports_thinking = AsyncMock(return_value=False)

        with patch("app.services.ai.httpx.AsyncClient", return_value=ClientContext()):
            answer = await service.generate(
                "Return JSON", model="qwen3-vl:8b", response_format="json",
                thinking_override=False, options={"num_predict": 128},
            )

        self.assertIn('"description":"fallback"', answer)
        self.assertTrue(response.closed)
        self.assertEqual(len(response.consumed), 2)
        self.assertTrue(fake_client.requests[-1][1].endswith("/v1/chat/completions"))
        self.assertEqual(fake_client.requests[-1][2]["response_format"], {"type": "json_object"})

    async def test_chat_pins_model_and_caps_json_generation(self):
        service = object.__new__(OllamaService)
        service.base = "http://127.0.0.1:11434"
        service.refresh_base = Mock(return_value=service.base)
        response = Mock()
        response.raise_for_status = Mock()
        response.json = Mock(return_value={"message": {"content": '{"ok":true}'}})
        client = Mock()
        client.post = AsyncMock(return_value=response)

        class ClientContext:
            async def __aenter__(self):
                return client

            async def __aexit__(self, *_args):
                return False

        with patch("app.services.ai.httpx.AsyncClient", return_value=ClientContext()):
            answer = await service.chat(
                [{"role": "user", "content": "json please"}],
                model="qwen3:8b",
                options={"num_ctx": 8192, "num_predict": 5000},
                response_format="json",
            )

        self.assertEqual(answer, '{"ok":true}')
        payload = client.post.await_args.kwargs["json"]
        self.assertEqual(payload["keep_alive"], -1)
        self.assertEqual(payload["format"], "json")
        self.assertEqual(payload["options"]["num_ctx"], 2048)
        self.assertEqual(payload["options"]["num_predict"], 512)
        self.assertIn("\n\n\n", payload["options"]["stop"])

    async def test_async_inference_slot_does_not_block_event_loop_while_waiting(self):
        locked = threading.Event()
        release = threading.Event()

        def hold_lock():
            _OLLAMA_INFERENCE_LOCK.acquire()
            locked.set()
            release.wait(timeout=2.0)
            _OLLAMA_INFERENCE_LOCK.release()

        holder = threading.Thread(target=hold_lock, daemon=True)
        holder.start()
        self.assertTrue(await asyncio.to_thread(locked.wait, 1.0))
        pulse = asyncio.Event()

        async def waiting_task():
            async with _ollama_inference_slot():
                return "acquired"

        task = asyncio.create_task(waiting_task())
        asyncio.get_running_loop().call_soon(pulse.set)
        await asyncio.wait_for(pulse.wait(), timeout=0.1)
        self.assertFalse(task.done(), "inference gate should still be waiting for the holder")
        release.set()
        self.assertEqual(await asyncio.wait_for(task, timeout=1.0), "acquired")
        await asyncio.to_thread(holder.join, 1.0)

    def test_complete_json_detector_accepts_finished_root_and_rejects_partial(self):
        self.assertTrue(_complete_json_object('{"description":"room"}'))
        self.assertTrue(_complete_json_object('{"description":"room"}   \n\n'))
        self.assertTrue(_complete_json_object('<think>analysis</think>{"description":"room"}'))
        self.assertFalse(_complete_json_object('<think>unfinished analysis'))
        self.assertFalse(_complete_json_object('{"description":"room"'))
        self.assertFalse(_complete_json_object('ordinary text'))




class LLMNormalizationAndRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def test_description_dict_and_list_are_unwrapped_not_repr(self):
        self.assertEqual(ensure_str({"text": "  Окно ", "bbox": [1, 2]}), "Окно")
        self.assertEqual(ensure_str(["Красная машина", {"content": "во дворе"}]), "Красная машина во дворе")

    def test_tags_and_objects_accept_csv_and_nested_object_arrays(self):
        self.assertEqual(
            ensure_list_of_str("кошка, собака; дерево"),
            ["кошка", "собака", "дерево"],
        )
        self.assertEqual(
            ensure_list_of_str([{"name": "кошка", "bbox": [0, 1]}, {"label": {"text": "машина"}}, None]),
            ["кошка", "машина"],
        )

    def test_normalize_payload_handles_null_wrong_types_and_numeric_strings(self):
        normalized = normalize_llm_payload({
            "description": {"text": "Семья в парке"},
            "tags": "люди, парк, деревья",
            "objects": "люди, скамейка",
            "adult_content": {"value": "false"},
            "adult_confidence": {"score": "0,87"},
            "semantic_note": ["летняя прогулка", "городской парк"],
        })
        self.assertEqual(normalized["description"], "Семья в парке")
        self.assertEqual(normalized["tags"], ["люди", "парк", "деревья"])
        self.assertEqual(normalized["objects"], ["люди", "скамейка"])
        self.assertFalse(normalized["adult_content"])
        self.assertAlmostEqual(normalized["adult_confidence"], 0.87)
        self.assertEqual(normalized["semantic_note"], "летняя прогулка городской парк")

    def test_unknown_nested_llm_fields_are_recursively_sanitized(self):
        normalized = normalize_llm_payload({
            "extra": {
                "label": {"text": " вложенный текст "},
                "is_enabled": "нет",
                "confidence": "1.4",
                "bad_numeric": float("nan"),
            },
            "groups": [{
                "name": {"text": "Городские прогулки"},
                "description": {"content": "Фотографии улиц и парков"},
                "keywords": "улица, парк, вечер",
                "threshold": "0.42",
            }],
        })
        self.assertEqual(normalized["extra"]["label"], "вложенный текст")
        self.assertFalse(normalized["extra"]["is_enabled"])
        self.assertEqual(normalized["extra"]["confidence"], 1.0)
        self.assertEqual(normalized["extra"]["bad_numeric"], 0.0)
        self.assertEqual(normalized["groups"][0]["name"], "Городские прогулки")
        self.assertEqual(normalized["groups"][0]["keywords"], ["улица", "парк", "вечер"])
        self.assertEqual(normalized["groups"][0]["threshold"], 0.42)

    def test_invalid_boolean_and_float_values_fall_back_safely(self):
        self.assertFalse(ensure_bool({"unexpected": "maybe"}))
        self.assertEqual(ensure_float({"unexpected": object()}, 0.25), 0.25)
        self.assertEqual(ensure_float("nan", 0.0, 0.0, 1.0), 0.0)
        self.assertEqual(ensure_float("2.7", 0.0, 0.0, 1.0), 1.0)

    def test_corrupt_persisted_tag_json_is_preserved_for_list_sanitization(self):
        raw = safe_json_loads("улица, вечер; автомобили", [])
        self.assertEqual(ensure_list_of_str(raw), ["улица", "вечер", "автомобили"])
        self.assertEqual(safe_json_loads("{broken audio json", {}), {})

    def test_parser_extracts_markdown_wrapped_json_with_extra_text(self):
        parsed = OllamaService.parse_json(
            "ответ модели:\n```json\n{\"description\": {\"text\": \"Дом\"}, \"tags\": \"дом, улица\"}\n```"
        )
        self.assertEqual(parsed["description"], "Дом")
        self.assertEqual(parsed["tags"], ["дом", "улица"])
        self.assertEqual(parsed["_parse_quality"], "complete")

    def test_parser_repairs_truncated_json_tail_and_unescaped_quotes(self):
        parsed = OllamaService.parse_json(
            '{\"description\":\"Он сказал \"Привет\" и ушёл\",\"tags\":[\"диалог\",\"люди\"],'
        )
        self.assertIn("Привет", parsed["description"])
        self.assertEqual(parsed["tags"], ["диалог", "люди"])
        self.assertIn(parsed["_parse_quality"], {"repaired", "regex", "partial"})

    async def test_chat_recovery_uses_selected_chat_model_without_thinking(self):
        service = object.__new__(OllamaService)
        service.generate = AsyncMock(return_value=(
            '{"description":"Вечерняя улица с автомобилями.",'
            '"tags":["улица","вечер","автомобили"],"objects":["автомобиль"],'
            '"adult_content":false,"adult_confidence":0}'
        ))
        with patch.object(settings, "chat_model", "qwen2.5:7b-repair"):
            result = await service.repair_media_with_chat(
                metadata={
                    "file_id": 7,
                    "file_name": "street.jpg",
                    "path": "/archive/Trips/street.jpg",
                    "folder": "Trips",
                    "ocr_text": "STOP",
                    "transcript": "",
                },
                raw_response='{"description":',
                error="broken JSON",
                fallback_description="Файл street.jpg из Trips.",
            )
        kwargs = service.generate.await_args.kwargs
        self.assertEqual(kwargs["model"], "qwen2.5:7b-repair")
        self.assertFalse(kwargs["thinking_override"])
        self.assertEqual(kwargs["options"]["num_ctx"], 8192)
        self.assertTrue(result["_recovered_by_chat"])
        self.assertEqual(result["description"], "Вечерняя улица с автомобилями.")

    def test_parser_degrades_plain_text_without_raising(self):
        parsed = OllamaService.parse_json("Уличная фотография с автомобилем и людьми.")
        self.assertIn("автомобилем", parsed["description"])
        self.assertEqual(parsed["_parse_quality"], "partial")


class OllamaNetworkMessageTests(unittest.TestCase):
    def test_dns_errors_are_translated_to_actionable_russian_message(self):
        message = ollama_error_message(
            RuntimeError("lookup registry.ollama.ai: no such host")
        )
        self.assertIn("DNS", message)
        self.assertIn("VPN", message)

    def test_connection_errors_do_not_expose_transport_traceback(self):
        message = ollama_error_message(RuntimeError("Не удалось подключиться к серверу Ollama."))
        self.assertEqual(message, "Не удалось подключиться к серверу Ollama.")


if __name__ == "__main__":
    unittest.main()
