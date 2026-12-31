# SPDX-License-Identifier: GPL-3.0-only
"""Runtime smoke tests for the official FastMCP server and its transports."""

from __future__ import annotations

import unittest

from mcp.server.fastmcp import FastMCP

from app import mcp_server
from app.services.mcp_core import KNOWN_TOOLS


class MCPServerRuntimeTests(unittest.TestCase):
    def test_fastmcp_server_registers_the_complete_tool_surface(self):
        self.assertIsInstance(mcp_server.mcp, FastMCP)
        self.assertEqual(len(KNOWN_TOOLS), 13)
        for tool_name in KNOWN_TOOLS:
            with self.subTest(tool=tool_name):
                self.assertTrue(callable(getattr(mcp_server, tool_name)))

    def test_http_transport_factories_return_asgi_applications(self):
        self.assertTrue(callable(mcp_server.sse_app()))
        self.assertTrue(callable(mcp_server.streamable_http_app()))


if __name__ == "__main__":
    unittest.main()
