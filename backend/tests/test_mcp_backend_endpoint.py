# SPDX-License-Identifier: GPL-3.0-only
import unittest

from app.services.mcp_endpoint import build_backend_mcp_origin


class MCPBackendEndpointTests(unittest.TestCase):
    def test_backend_api_port_is_used_instead_of_frontend_port(self):
        origin = build_backend_mcp_origin("http", "127.0.0.1", 8000)
        self.assertEqual(origin, "http://127.0.0.1:8000")
        self.assertNotIn(":7261", origin)

    def test_ipv6_hosts_are_bracketed(self):
        self.assertEqual(
            build_backend_mcp_origin("http", "::1", 8000),
            "http://[::1]:8000",
        )

    def test_only_http_schemes_are_advertised(self):
        self.assertEqual(
            build_backend_mcp_origin("file", "localhost", 8000),
            "http://localhost:8000",
        )


if __name__ == "__main__":
    unittest.main()
