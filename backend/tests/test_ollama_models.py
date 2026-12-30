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
        service.keep_alive = "5m"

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

        with patch("app.services.ai.httpx.AsyncClient", return_value=client_context):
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
