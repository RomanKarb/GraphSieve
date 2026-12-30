# SPDX-License-Identifier: GPL-3.0-only
import unittest
from app.core.config import settings
from unittest.mock import AsyncMock, Mock, patch

from app.services.ai import (
    OllamaService,
    normalize_ollama_model_name,
    ollama_error_message,
    ollama_model_matches,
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

        with patch("app.services.modules.urllib.request.urlopen", return_value=FakeResponse()) as urlopen:
            connected, error = check_ollama_connection(
                "http://127.0.0.1:11434/api", timeout=6.0
            )

        self.assertTrue(connected, error)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:11434/api/version")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 6.0)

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
        with patch(
            "app.services.modules.urllib.request.urlopen",
            side_effect=[missing, FakeResponse()],
        ) as urlopen:
            connected, error = check_ollama_connection("http://127.0.0.1:11434", timeout=6.0)

        self.assertTrue(connected, error)
        self.assertEqual(
            [call.args[0].full_url for call in urlopen.call_args_list],
            [
                "http://127.0.0.1:11434/api/version",
                "http://127.0.0.1:11434/api/tags",
            ],
        )
        self.assertTrue(all(call.kwargs["timeout"] == 6.0 for call in urlopen.call_args_list))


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

        with patch("app.services.ai.httpx.AsyncClient", return_value=context):
            models = await service.models()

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

        with patch("app.services.ai.httpx.AsyncClient", return_value=context):
            models = await service.models()

        self.assertEqual(models[0]["name"], "qwen2.5vl:7b")
        self.assertEqual(service.models_source, "/v1/models (fallback)")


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
    async def test_preflight_accepts_installed_latest_alias(self):
        service = object.__new__(OllamaService)
        service.base = "http://127.0.0.1:11434"
        service.refresh_base = Mock(return_value=service.base)
        service.models = AsyncMock(return_value=[{"name": "nomic-embed-text:latest"}])

        result = await service.preflight("nomic-embed-text")

        self.assertTrue(result["ok"])
        self.assertEqual(result["models"], ["nomic-embed-text:latest"])
        service.refresh_base.assert_called_once()

    async def test_preflight_accepts_bare_installed_name_for_latest_config(self):
        service = object.__new__(OllamaService)
        service.base = "http://127.0.0.1:11434"
        service.refresh_base = Mock(return_value=service.base)
        service.models = AsyncMock(return_value=[{"name": "nomic-embed-text"}])

        result = await service.preflight("nomic-embed-text:latest")

        self.assertTrue(result["ok"])


class OllamaThinkingOutputTests(unittest.TestCase):
    def test_parse_json_discards_think_blocks(self):
        raw = '<think>Reasoning must not reach the JSON parser.</think>\\n{"description":"Семейный снимок","tags":["семья"]}'
        parsed = OllamaService.parse_json(raw)
        self.assertEqual(parsed["description"], "Семейный снимок")
        self.assertEqual(parsed["tags"], ["семья"])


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
    async def test_empty_vision_response_is_retried_once(self):
        service = object.__new__(OllamaService)
        service.generate = AsyncMock(return_value="")
        service.chat = AsyncMock(return_value='{"description":"Человек стоит у дома.","scene":"улица","tags":["дом"]}')
        with patch("app.services.media_preview.prepare_media_image_bytes", return_value=b"bounded-jpeg"):
            result = await service.describe_image("sample.jpg")
        self.assertEqual(result["description"], "Человек стоит у дома.")
        service.generate.assert_awaited_once()
        service.chat.assert_awaited_once()
        chat_messages = service.chat.await_args.args[0]
        self.assertEqual(chat_messages[0]['role'], 'user')
        self.assertEqual(chat_messages[0]['images'], ['Ym91bmRlZC1qcGVn'])
        self.assertEqual(service.chat.await_args.kwargs['model'], settings.vision_model)
        self.assertFalse(service.chat.await_args.kwargs['think'])
        self.assertEqual(service.chat.await_args.kwargs['options']['num_predict'], 512)

    async def test_empty_chat_response_uses_forced_no_think_generate_fallback(self):
        service = object.__new__(OllamaService)
        service.generate = AsyncMock(side_effect=[
            "",
            '{"description":"Обычная городская улица.","scene":"улица","tags":["город"]}',
        ])
        service.chat = AsyncMock(return_value="")
        with patch("app.services.media_preview.prepare_media_image_bytes", return_value=b"bounded-jpeg"):
            result = await service.describe_image("sample.jpg")
        self.assertEqual(result["description"], "Обычная городская улица.")
        service.chat.assert_awaited_once()
        self.assertEqual(service.generate.await_count, 2)
        self.assertFalse(service.generate.await_args.kwargs["thinking_override"])

    async def test_two_empty_vision_responses_keep_stage_failed(self):
        service = object.__new__(OllamaService)
        service.generate = AsyncMock(side_effect=["   ", "   "])
        service.chat = AsyncMock(return_value="")
        with patch("app.services.media_preview.prepare_media_image_bytes", return_value=b"bounded-jpeg"):
            with self.assertRaisesRegex(RuntimeError, "после 2 попыток"):
                await service.describe_image("sample.jpg")
        self.assertEqual(service.generate.await_count, 2)
        service.chat.assert_awaited_once()
        self.assertFalse(service.generate.await_args.kwargs["thinking_override"])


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
        image_part = openai_payload["messages"][0]["content"][1]
        self.assertEqual(image_part["type"], "image_url")
        self.assertEqual(
            image_part["image_url"]["url"],
            "data:image/jpeg;base64,Ym91bmRlZC1qcGVn",
        )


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
