# SPDX-License-Identifier: GPL-3.0-only
"""Helpers for advertising the backend-hosted MCP HTTP endpoint."""

from __future__ import annotations


def build_backend_mcp_origin(scheme: str, host: str, api_port: int) -> str:
    """Use the API port even when the Settings page itself is served on another port."""
    clean_scheme = str(scheme or "http").strip().lower()
    if clean_scheme not in {"http", "https"}:
        clean_scheme = "http"
    clean_host = str(host or "127.0.0.1").strip()
    if clean_host.startswith("[") and clean_host.endswith("]"):
        clean_host = clean_host[1:-1]
    if ":" in clean_host:
        clean_host = f"[{clean_host}]"
    return f"{clean_scheme}://{clean_host}:{int(api_port)}"
