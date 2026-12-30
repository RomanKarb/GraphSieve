# SPDX-License-Identifier: GPL-3.0-only
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.api import routes
from app.db.database import Base
from app.db.models import Group, GroupFile, MediaFile


class BulkGroupDeletionTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.engine = create_engine(
            f"sqlite:///{Path(self.temp_dir.name) / 'groups-test.db'}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(self.engine)
        self.session_factory = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.db = self.session_factory()
        self.admin = SimpleNamespace(role="admin", id=1)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        self.temp_dir.cleanup()

    def _media(self, name):
        return MediaFile(
            path=str(Path(self.temp_dir.name) / name),
            name=name,
            extension=".jpg",
            media_type="image",
        )

    def test_bulk_delete_removes_groups_but_preserves_original_media_and_adult_marking(self):
        protected_group = Group(
            name="Protected",
            description="Private",
            kind="semantic",
            is_adult=True,
        )
        normal_group = Group(
            name="Ordinary",
            description="Normal collection",
            kind="semantic",
            is_adult=False,
        )
        protected_media = self._media("protected.jpg")
        ordinary_media = self._media("ordinary.jpg")
        self.db.add_all([protected_group, normal_group, protected_media, ordinary_media])
        self.db.flush()
        self.db.add_all([
            GroupFile(group_id=protected_group.id, file_id=protected_media.id, source="manual"),
            GroupFile(group_id=normal_group.id, file_id=protected_media.id, source="manual"),
            GroupFile(group_id=normal_group.id, file_id=ordinary_media.id, source="manual"),
        ])
        self.db.commit()

        with patch.object(routes.processor.graph, "delete_group_links") as delete_graph_links:
            result = routes.delete_all_groups(actor=self.admin, db=self.db)

        self.assertEqual(result["deleted"], 2)
        self.assertEqual(result["protected_media"], 1)
        self.assertEqual(result["graph_cleanup_errors"], 0)
        self.assertEqual(self.db.scalar(select(func.count(Group.id))), 0)
        self.assertEqual(self.db.scalar(select(func.count(GroupFile.id))), 0)
        self.assertEqual(self.db.scalar(select(func.count(MediaFile.id))), 2)

        protected_after = self.db.get(MediaFile, protected_media.id)
        ordinary_after = self.db.get(MediaFile, ordinary_media.id)
        self.assertTrue(protected_after.is_adult)
        self.assertEqual(protected_after.adult_classification, "confirmed")
        self.assertEqual(protected_after.adult_source, "group")
        self.assertTrue(ordinary_after.is_adult is False)
        self.assertEqual(delete_graph_links.call_count, 2)

    def test_bulk_delete_with_no_groups_is_idempotent(self):
        with patch.object(routes.processor.graph, "delete_group_links") as delete_graph_links:
            result = routes.delete_all_groups(actor=self.admin, db=self.db)

        self.assertEqual(result, {
            "ok": True,
            "deleted": 0,
            "protected_media": 0,
            "graph_cleanup_errors": 0,
        })
        delete_graph_links.assert_not_called()


if __name__ == "__main__":
    unittest.main()
