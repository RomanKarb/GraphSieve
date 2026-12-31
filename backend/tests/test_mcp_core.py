# SPDX-License-Identifier: GPL-3.0-only
"""Offline tests for MCP settings, folder scopes and audit retention."""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.database import Base
from app.db.models import MediaFile
from app.services import mcp_core


class MCPSettingsTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(
            self.engine,
            tables=[
                MediaFile.__table__,
                mcp_core.MCPSettingsRecord.__table__,
                mcp_core.MCPAuditLog.__table__,
            ],
        )
        self.session_factory = sessionmaker(
            bind=self.engine,
            autoflush=False,
            autocommit=False,
            expire_on_commit=False,
        )
        self.session_patch = patch.object(mcp_core, "SessionLocal", self.session_factory)
        self.session_patch.start()

    def tearDown(self):
        self.session_patch.stop()
        self.engine.dispose()

    def test_default_permissions_match_tool_groups(self):
        config = mcp_core.normalize_mcp_config({})
        self.assertTrue(config["mcp_enabled"])
        self.assertTrue(config["hide_nsfw"])
        self.assertTrue(config["allow_image_preview"])
        self.assertEqual(config["allowed_folders"], [])
        self.assertTrue(all(config["tools_permissions"][name] for name in (
            "search_media",
            "find_similar_media",
            "search_by_person",
            "get_media_details",
            "get_library_stats",
            "read_media_preview",
            "explore_graph_connections",
            "get_timeline_events",
        )))
        self.assertFalse(any(config["tools_permissions"][name] for name in (
            "manage_groups",
            "update_media_metadata",
            "manage_person_cluster",
            "trigger_processing",
            "export_selected_media",
        )))

    def test_unknown_tools_are_not_added_to_permission_matrix(self):
        config = mcp_core.normalize_mcp_config({
            "tools_permissions": {
                "search_media": False,
                "arbitrary_shell": True,
            }
        })
        self.assertFalse(config["tools_permissions"]["search_media"])
        self.assertNotIn("arbitrary_shell", config["tools_permissions"])
        self.assertEqual(set(config["tools_permissions"]), set(mcp_core.KNOWN_TOOLS))

    def test_folder_scope_uses_canonical_path_containment(self):
        root = Path("mcp-root").resolve()
        child = root / "photos" / "2026"
        sibling = Path(str(root) + "-outside")
        config = {"allowed_folders": [str(root)]}
        self.assertTrue(mcp_core.is_path_allowed(child, config))
        self.assertTrue(mcp_core.is_path_allowed(root, config))
        self.assertFalse(mcp_core.is_path_allowed(sibling, config))
        self.assertTrue(mcp_core.is_path_allowed(sibling, {"allowed_folders": []}))

    def test_media_query_always_applies_privacy_and_folder_scope(self):
        config = {
            "hide_nsfw": True,
            "allowed_folders": [str(Path("mcp-root").resolve())],
        }
        statement = mcp_core.media_query(config)
        compiled = str(statement.compile(compile_kwargs={"literal_binds": True}))
        self.assertIn("media_files.is_missing IS false", compiled)
        self.assertIn("media_files.is_hidden IS false", compiled)
        self.assertIn("media_files.is_nsfw IS false", compiled)
        self.assertIn("media_files.is_adult IS false", compiled)
        self.assertIn(str(Path("mcp-root").resolve()), compiled)

    def test_config_persists_and_preserves_omitted_permissions(self):
        first = mcp_core.get_mcp_config()
        self.assertTrue(first["mcp_enabled"])
        saved = mcp_core.save_mcp_config({
            "hide_nsfw": False,
            "tools_permissions": {"manage_groups": True},
        })
        self.assertFalse(saved["hide_nsfw"])
        self.assertTrue(saved["tools_permissions"]["manage_groups"])
        self.assertTrue(saved["tools_permissions"]["search_media"])
        loaded = mcp_core.get_mcp_config()
        self.assertFalse(loaded["hide_nsfw"])
        self.assertTrue(loaded["tools_permissions"]["manage_groups"])

    def test_audit_rotation_keeps_only_latest_100_rows(self):
        for index in range(125):
            mcp_core.record_mcp_audit(
                tool_name="search_media",
                arguments={"query": f"test {index}"},
                status="allowed",
                execution_time_ms=index,
            )
        with self.session_factory() as db:
            rows = db.scalars(
                select(mcp_core.MCPAuditLog).order_by(mcp_core.MCPAuditLog.id.desc())
            ).all()
        self.assertEqual(len(rows), 100)
        self.assertEqual(rows[0].execution_time_ms, 124)
        self.assertEqual(rows[-1].execution_time_ms, 25)


if __name__ == "__main__":
    unittest.main()
