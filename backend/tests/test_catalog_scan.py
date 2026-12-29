# SPDX-License-Identifier: GPL-3.0-only
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import sessionmaker

from app.db.database import Base
from app.db.models import Catalog, MediaFile
from app.api import routes
from app.core.config import settings


class CatalogScanTests(unittest.TestCase):
    def test_repeated_scan_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "media"
            root.mkdir()
            (root / "sample.jpg").write_bytes(b"synthetic-image-content")
            engine = create_engine(
                f"sqlite:///{Path(tmp) / 'scan-test.db'}",
                connect_args={"check_same_thread": False},
            )
            Base.metadata.create_all(engine)
            test_session = sessionmaker(bind=engine, expire_on_commit=False)
            old_session = routes.SessionLocal
            old_enqueue = routes.hash_worker.enqueue
            old_groups = (settings.auto_create_groups, settings.auto_fill_groups)
            old_extensions = settings.scan_extensions
            routes.SessionLocal = test_session
            routes.hash_worker.enqueue = lambda *args, **kwargs: None
            settings.auto_create_groups = False
            settings.auto_fill_groups = False
            settings.scan_extensions = ".jpg,.jpeg,.png,.mp4,.mov"
            try:
                with test_session() as db:
                    catalog = Catalog(path=str(root.resolve()), name="synthetic")
                    db.add(catalog)
                    db.commit()
                    catalog_id = catalog.id

                first = routes._scan_catalog_sync(catalog_id)
                second = routes._scan_catalog_sync(catalog_id)
                with test_session() as db:
                    rows = db.scalar(select(func.count(MediaFile.id)))

                self.assertEqual(first["discovered"], 1)
                self.assertEqual(second["discovered"], 0)
                self.assertEqual(second["skipped"], 1)
                self.assertEqual(rows, 1)
            finally:
                routes.SessionLocal = old_session
                routes.hash_worker.enqueue = old_enqueue
                settings.auto_create_groups, settings.auto_fill_groups = old_groups
                settings.scan_extensions = old_extensions
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
