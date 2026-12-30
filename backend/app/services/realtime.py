# SPDX-License-Identifier: GPL-3.0-only
"""Small in-process WebSocket event hub shared by API and background workers."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)


class RealtimeHub:
    SEND_TIMEOUT_SECONDS = 1.5

    def __init__(self):
        self.loop: asyncio.AbstractEventLoop | None = None
        self.clients: set[Any] = set()
        self.send_locks: dict[Any, asyncio.Lock] = {}
        # Keep the latest startup state so browsers connecting after boot still see it.
        self.retained_events: dict[str, dict] = {}

    def bind(self, loop: asyncio.AbstractEventLoop):
        self.loop = loop

    async def add(self, websocket):
        self.clients.add(websocket)
        self.send_locks[websocket] = asyncio.Lock()
        for event in tuple(self.retained_events.values()):
            await self.send(websocket, event)

    def remove(self, websocket):
        self.clients.discard(websocket)
        self.send_locks.pop(websocket, None)

    async def send(self, websocket, event: dict):
        lock = self.send_locks.get(websocket)
        if lock is None:
            return

        async def _send_locked():
            async with lock:
                await websocket.send_json(event)

        try:
            # Include waiting for the per-socket lock in the timeout. A blocked or
            # disconnected browser must never stall Ollama's token consumer.
            await asyncio.wait_for(_send_locked(), timeout=self.SEND_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            logger.warning(
                "Realtime websocket send timed out after %.1fs; dropping client",
                self.SEND_TIMEOUT_SECONDS,
            )
            raise

    async def publish(self, event: dict):
        if event.get("retain_key"):
            self.retained_events[str(event["retain_key"])] = {
                key: value for key, value in event.items() if key != "retain_key"
            }

        clients = tuple(self.clients)
        if not clients:
            return

        # Send concurrently so one slow browser does not serialize all other clients.
        results = await asyncio.gather(
            *(self.send(client, event) for client in clients),
            return_exceptions=True,
        )
        for client, result in zip(clients, results):
            if isinstance(result, BaseException):
                if isinstance(result, asyncio.CancelledError):
                    raise result
                logger.error(
                    "Realtime websocket client failed; removing it",
                    exc_info=(type(result), result, result.__traceback__),
                )
                self.remove(client)

    def publish_threadsafe(self, event: dict):
        loop = self.loop
        if loop and loop.is_running():
            loop.call_soon_threadsafe(lambda: asyncio.create_task(self.publish(event)))


hub = RealtimeHub()
