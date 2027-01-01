# SPDX-License-Identifier: GPL-3.0-only
"""Standalone authenticated WebSocket bridge for update progress.

This process is started by the service supervisor before Uvicorn is stopped.
It remains alive while the application stack is replaced and streams the
durable update-progress.json state to authenticated browser clients.
"""
from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import os
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import websockets

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from update_progress import (
    ACTIVE_STATUSES,
    TERMINAL_STATUSES,
    public_update_progress,
    read_update_progress,
    write_update_progress,
)

logger = logging.getLogger("graphsieve.update-status")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--service-dir", required=True)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--token", required=True)
    return parser.parse_args()


def _same_secret(candidate: str, expected: str) -> bool:
    return bool(candidate and expected) and hmac.compare_digest(candidate, expected)


async def _handle_connection(websocket, service_dir: Path, expected_token: str) -> None:
    try:
        request = getattr(websocket, "request", None)
        request_path = (
            request.path if request is not None
            else getattr(websocket, "path", "")
        )
        if not request_path:
            raise ValueError("WebSocket request path is unavailable")
    except Exception:
        logger.warning("Rejected updater WebSocket connection without a request path")
        await websocket.close(code=1008, reason="Invalid WebSocket request")
        return

    query = parse_qs(urlsplit(request_path).query)
    supplied_token = str((query.get("token") or [""])[0])
    if not _same_secret(supplied_token, expected_token):
        await websocket.close(code=4401, reason="Unauthorized update progress client")
        return

    logger.info("Updater WebSocket client authenticated")
    last_payload = None
    terminal_seen_at = None
    try:
        while True:
            state = read_update_progress(service_dir)
            if state:
                payload = public_update_progress(state)
                serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
                if serialized != last_payload:
                    await websocket.send(serialized)
                    last_payload = serialized

                status = str(state.get("status") or "")
                if status in TERMINAL_STATUSES:
                    if terminal_seen_at is None:
                        terminal_seen_at = time.monotonic()
                    elif time.monotonic() - terminal_seen_at >= 90:
                        return
                elif status in ACTIVE_STATUSES:
                    terminal_seen_at = None
            await asyncio.sleep(0.45)
    except websockets.ConnectionClosed:
        logger.info("Updater WebSocket client disconnected")
        return
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Update progress WebSocket client failed")


async def _serve(args: argparse.Namespace) -> None:
    service_dir = Path(args.service_dir).resolve()
    service_dir.mkdir(parents=True, exist_ok=True)
    progress = read_update_progress(service_dir) or {}
    active_attempt = str(progress.get("attempt_id") or "")
    if progress.get("status_ws_token") and not _same_secret(args.token, str(progress["status_ws_token"])):
        raise RuntimeError("The update progress token does not match the durable attempt state.")

    stop_at = time.monotonic() + 24 * 60 * 60
    logger.info("Update status WebSocket listening on %s:%s for attempt=%s", args.host, args.port, active_attempt)
    async with websockets.serve(
        lambda ws: _handle_connection(ws, service_dir, args.token),
        args.host,
        args.port,
        ping_interval=20,
        ping_timeout=20,
        close_timeout=3,
        max_size=32 * 1024,
        compression=None,
    ):
        while time.monotonic() < stop_at:
            progress = read_update_progress(service_dir) or {}
            status = str(progress.get("status") or "")
            if status in TERMINAL_STATUSES:
                completed_at = str(progress.get("completed_at") or progress.get("updated_at") or "")
                if completed_at:
                    try:
                        from datetime import datetime
                        stamp = datetime.fromisoformat(completed_at.replace("Z", "+00:00")).timestamp()
                        if time.time() - stamp >= 90:
                            break
                    except (ValueError, OverflowError):
                        pass
            await asyncio.sleep(1.0)


def main() -> int:
    args = _parse_args()
    if not (1 <= args.port <= 65535):
        raise SystemExit("Port must be between 1 and 65535.")
    if not args.token or len(args.token) < 24:
        raise SystemExit("A strong update status token is required.")

    service_dir = Path(args.service_dir).resolve()
    log_path = service_dir / "update-status-ws.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.FileHandler(log_path, encoding="utf-8")],
    )
    try:
        asyncio.run(_serve(args))
        return 0
    except OSError as exc:
        logger.exception("Could not start update progress WebSocket on port %s", args.port)
        try:
            progress = read_update_progress(service_dir) or {}
            attempt_id = str(progress.get("attempt_id") or "")
            if attempt_id and str(progress.get("status") or "") in ACTIVE_STATUSES:
                write_update_progress(service_dir, {
                    "attempt_id": attempt_id,
                    "phase": "status_channel",
                    "phase_label": "Резервный опрос состояния",
                    "message": f"WebSocket обновлений недоступен: {exc}. Страница продолжит опрашивать состояние через API.",
                    "progress_percent": progress.get("progress_percent"),
                })
        except Exception:
            logger.exception("Could not annotate update progress WebSocket startup failure")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
