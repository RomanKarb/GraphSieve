# SPDX-License-Identifier: GPL-3.0-only
import unittest

from app.services.ai import (
    OllamaService,
    _OLLAMA_ACTIVE_STAGE_LEASES,
    _OLLAMA_USAGE_LOCK,
    _OLLAMA_USED_MODELS,
)


class OllamaStageModelLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        with _OLLAMA_USAGE_LOCK:
            _OLLAMA_USED_MODELS.clear()
            _OLLAMA_ACTIVE_STAGE_LEASES.clear()

    def tearDown(self):
        with _OLLAMA_USAGE_LOCK:
            _OLLAMA_USED_MODELS.clear()
            _OLLAMA_ACTIVE_STAGE_LEASES.clear()

    async def test_unloads_every_model_after_last_stage_lease_ends(self):
        service = OllamaService()
        service.begin_stage("processor:3:4")
        service._remember_model("qwen2.5vl:3b")
        service._remember_model("qwen2.5:7b")
        calls = []

        async def fake_unload(name):
            calls.append(name)
            return {"done": True}

        service.unload = fake_unload
        unloaded = await service.end_stage("processor:3:4", reason="test_stage_complete")

        self.assertEqual(unloaded, ["qwen2.5:7b", "qwen2.5vl:3b"])
        self.assertEqual(calls, unloaded)
        self.assertEqual(_OLLAMA_USED_MODELS, set())
        self.assertEqual(_OLLAMA_ACTIVE_STAGE_LEASES, set())

    async def test_parallel_stage_lease_defers_model_unload(self):
        processor = OllamaService()
        nudenet = OllamaService()
        processor.begin_stage("processor:catalog:4")
        nudenet.begin_stage("nudenet-worker")
        processor._remember_model("qwen2.5vl:3b")
        calls = []

        async def fake_unload(name):
            calls.append(name)

        processor.unload = fake_unload
        nudenet.unload = fake_unload

        self.assertEqual(
            await processor.end_stage("processor:catalog:4", reason="processor_done"),
            [],
        )
        self.assertEqual(calls, [])
        self.assertEqual(_OLLAMA_ACTIVE_STAGE_LEASES, {"nudenet-worker"})

        unloaded = await nudenet.end_stage("nudenet-worker", reason="nudenet_done")
        self.assertEqual(unloaded, ["qwen2.5vl:3b"])
        self.assertEqual(calls, ["qwen2.5vl:3b"])
        self.assertEqual(_OLLAMA_USED_MODELS, set())

    async def test_failed_unload_is_retained_for_next_boundary(self):
        service = OllamaService()
        service.begin_stage("processor:catalog:6")
        service._remember_model("qwen2.5:7b")
        service._remember_model("qwen2.5vl:3b")

        async def fake_unload(name):
            if name == "qwen2.5vl:3b":
                raise RuntimeError("temporary Ollama failure")

        service.unload = fake_unload
        unloaded = await service.end_stage("processor:catalog:6", reason="test_retry")

        self.assertEqual(unloaded, ["qwen2.5:7b"])
        self.assertEqual(_OLLAMA_USED_MODELS, {"qwen2.5vl:3b"})


if __name__ == "__main__":
    unittest.main()

[executed on device: ROSHKAM-PC (8158b889-95d4-46b5-9fb7-d67cca21929b)]