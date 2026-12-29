# SPDX-License-Identifier: GPL-3.0-only
"""Small in-process WebSocket event hub shared by API and background workers."""
from __future__ import annotations
import asyncio
from typing import Any

class RealtimeHub:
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
        if lock is None: return
        async with lock:
            await websocket.send_json(event)

    async def publish(self, event: dict):
        if event.get('retain_key'):
            self.retained_events[str(event['retain_key'])] = {k: v for k, v in event.items() if k != 'retain_key'}
        dead = []
        for client in tuple(self.clients):
            try:
                await self.send(client, event)
            except Exception:
                dead.append(client)
        for client in dead:
            self.remove(client)

    def publish_threadsafe(self, event: dict):
        loop = self.loop
        if loop and loop.is_running():
            loop.call_soon_threadsafe(lambda: asyncio.create_task(self.publish(event)))

hub = RealtimeHub()
