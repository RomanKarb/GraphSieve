# SPDX-License-Identifier: GPL-3.0-only
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.services.ai import OllamaService, normalize_ollama_model_name, ollama_model_matches
from app.api import routes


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


class _TagsResponse:
    status_code = 200

    def raise_for_status(self):
        return None

    def json(self):
        return {"models": [{"name": "nomic-embed-text:latest", "size": 1}]}


class _AlreadyInstalledClient:
    def __init__(self, *args, **kwargs):
        self.get_calls = []
        self.pull_called = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, url):
        self.get_calls.append(url)
        return _TagsResponse()

    def stream(self, *args, **kwargs):
        self.pull_called = True
        raise AssertionError("Ollama /api/pull must not run for an installed model")


class OllamaPullPreflightTests(unittest.IsolatedAsyncioTestCase):
    async def test_installed_latest_alias_skips_pull_and_returns_already_installed(self):
        client = _AlreadyInstalledClient()
        service = SimpleNamespace(base="http://127.0.0.1:11434")
        with (
            patch.object(routes, "OllamaService", return_value=service),
            patch.object(routes.httpx, "AsyncClient", return_value=client),
            patch("app.services.realtime.hub.publish", new_callable=AsyncMock) as publish,
        ):
            result = await routes.pull_model({"name": "nomic-embed-text"})

        self.assertEqual(client.get_calls, ["http://127.0.0.1:11434/api/tags"])
        self.assertFalse(client.pull_called)
        self.assertEqual(result["status"], "already_installed")
        self.assertEqual(result["installed_name"], "nomic-embed-text:latest")
        publish.assert_awaited_once()
        self.assertEqual(publish.await_args.args[0]["status"], "already_installed")

    def test_dns_errors_are_translated_to_actionable_russian_message(self):
        message = routes._friendly_ollama_pull_error(
            RuntimeError("lookup registry.ollama.ai: no such host")
        )
        self.assertIn("DNS", message)
        self.assertIn("VPN", message)


if __name__ == "__main__":
    unittest.main()
