# SPDX-License-Identifier: GPL-3.0-only
import asyncio
import unittest

from app.services.realtime import RealtimeHub


class RealtimeHubBackpressureTests(unittest.IsolatedAsyncioTestCase):
    async def test_stalled_websocket_is_dropped_without_blocking_event_publish(self):
        hub = RealtimeHub()
        hub.SEND_TIMEOUT_SECONDS = 0.03

        class SlowWebSocket:
            async def send_json(self, _event):
                await asyncio.sleep(1.0)

        slow_client = SlowWebSocket()
        hub.clients.add(slow_client)
        hub.send_locks[slow_client] = asyncio.Lock()

        await asyncio.wait_for(hub.publish({"type": "ollama.generation.completed"}), timeout=0.2)

        self.assertNotIn(slow_client, hub.clients)
        self.assertNotIn(slow_client, hub.send_locks)

    async def test_one_slow_client_does_not_serialize_other_clients(self):
        hub = RealtimeHub()
        hub.SEND_TIMEOUT_SECONDS = 0.03
        fast_events = []

        class SlowWebSocket:
            async def send_json(self, _event):
                await asyncio.sleep(1.0)

        class FastWebSocket:
            async def send_json(self, event):
                fast_events.append(event)

        slow_client = SlowWebSocket()
        fast_client = FastWebSocket()
        for client in (slow_client, fast_client):
            hub.clients.add(client)
            hub.send_locks[client] = asyncio.Lock()

        await asyncio.wait_for(
            hub.publish({"type": "ollama.generation.token", "token": "{"}),
            timeout=0.2,
        )

        self.assertEqual(len(fast_events), 1)
        self.assertNotIn(slow_client, hub.clients)
        self.assertIn(fast_client, hub.clients)


if __name__ == "__main__":
    unittest.main()
