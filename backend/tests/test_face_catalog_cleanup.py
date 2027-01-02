# SPDX-License-Identifier: GPL-3.0-only
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.database import Base
from app.db.models import FaceProfile, FaceRegion, FaceScanJob, IgnoredFace, MediaFile
from app.services.face_cleanup import clear_face_data_for_media, prune_orphaned_face_crops


class FaceCatalogCleanupTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.db = self.Session()

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(self.engine)
        self.engine.dispose()

    def media(self, name):
        item = MediaFile(
            path=f"C:/library/{name}.jpg",
            name=f"{name}.jpg",
            extension=".jpg",
            media_type="image",
            size=1024,
            mtime=1.0,
        )
        self.db.add(item)
        self.db.flush()
        return item

    def region(self, media, profile, *, thumbnail="", aligned=""):
        item = FaceRegion(
            file_id=media.id,
            profile_id=profile.id,
            status="clustered",
            width=64,
            height=64,
            score=0.9,
            sharpness=20.0,
            thumbnail_path=thumbnail,
            aligned_path=aligned,
        )
        self.db.add(item)
        self.db.flush()
        return item

    def test_hide_removes_catalog_faces_but_keeps_profiles_used_elsewhere(self):
        hidden = self.media("hidden")
        visible = self.media("visible")
        shared_profile = FaceProfile(name="Shared person")
        hidden_only_profile = FaceProfile(name="Hidden person")
        self.db.add_all([shared_profile, hidden_only_profile])
        self.db.flush()
        self.region(hidden, shared_profile)
        self.region(visible, shared_profile)
        self.region(hidden, hidden_only_profile)
        self.db.add(FaceScanJob(file_id=hidden.id, status="completed", attempts=3))
        self.db.add(IgnoredFace(file_id=hidden.id, x=1, y=1, width=10, height=10))
        hidden.face_count = 2
        visible.face_count = 1
        self.db.commit()

        result = clear_face_data_for_media(
            self.db, [hidden.id], rescan_on_restore=True
        )
        self.db.commit()

        self.assertEqual(result["regions"], 2)
        self.assertEqual(result["profiles"], 1)
        self.assertEqual(result["queued_scans"], 1)
        self.assertEqual(
            self.db.scalar(select(func.count(FaceRegion.id)).where(FaceRegion.file_id == hidden.id)),
            0,
        )
        self.assertEqual(
            self.db.scalar(select(func.count(FaceRegion.id)).where(FaceRegion.file_id == visible.id)),
            1,
        )
        self.assertIsNotNone(self.db.get(FaceProfile, shared_profile.id))
        self.assertIsNone(self.db.get(FaceProfile, hidden_only_profile.id))
        self.assertEqual(self.db.get(MediaFile, hidden.id).face_count, 0)
        self.assertEqual(self.db.get(MediaFile, hidden.id).stage, "face_detection")
        scan = self.db.scalar(select(FaceScanJob).where(FaceScanJob.file_id == hidden.id))
        self.assertEqual(scan.status, "pending")
        self.assertEqual(scan.attempts, 0)
        self.assertEqual(
            self.db.scalar(select(func.count(IgnoredFace.id)).where(IgnoredFace.file_id == hidden.id)),
            0,
        )

    def test_delete_removes_scan_queue_and_all_empty_profiles(self):
        media = self.media("deleted")
        profile = FaceProfile(name="No longer searchable")
        orphan = FaceProfile(name="Legacy empty profile")
        manual_placeholder = FaceProfile(name="Manual placeholder", manual_name=True)
        self.db.add_all([profile, orphan, manual_placeholder])
        self.db.flush()
        self.region(media, profile)
        self.db.add(FaceScanJob(file_id=media.id, status="completed"))
        self.db.commit()

        result = clear_face_data_for_media(
            self.db, [media.id], rescan_on_restore=False
        )
        self.db.commit()

        self.assertEqual(result["regions"], 1)
        self.assertGreaterEqual(result["profiles"], 2)
        self.assertIsNone(self.db.get(FaceProfile, profile.id))
        self.assertIsNone(self.db.get(FaceProfile, orphan.id))
        self.assertIsNotNone(self.db.get(FaceProfile, manual_placeholder.id))
        self.assertIsNone(
            self.db.scalar(select(FaceScanJob).where(FaceScanJob.file_id == media.id))
        )

    def test_prune_removes_only_unreferenced_face_crops(self):
        media = self.media("assets")
        profile = FaceProfile(name="Referenced")
        self.db.add(profile)
        self.db.flush()
        self.region(
            media,
            profile,
            thumbnail="thumbnails/faces/face_1_image_0.jpg",
            aligned="faces/aligned/face_1_image_0.jpg",
        )
        self.db.commit()

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            thumb_dir = root / "thumbnails" / "faces"
            aligned_dir = root / "faces" / "aligned"
            thumb_dir.mkdir(parents=True)
            aligned_dir.mkdir(parents=True)
            referenced_thumb = thumb_dir / "face_1_image_0.jpg"
            orphan_thumb = thumb_dir / "face_99_image_0.jpg"
            referenced_aligned = aligned_dir / "face_1_image_0.jpg"
            orphan_aligned = aligned_dir / "face_99_image_0.jpg"
            unrelated = aligned_dir / "model.bin"
            for path in (referenced_thumb, orphan_thumb, referenced_aligned, orphan_aligned, unrelated):
                path.write_bytes(b"test")

            result = prune_orphaned_face_crops(self.db, data_root=root)

            self.assertEqual(result["files"], 2)
            self.assertTrue(referenced_thumb.exists())
            self.assertTrue(referenced_aligned.exists())
            self.assertFalse(orphan_thumb.exists())
            self.assertFalse(orphan_aligned.exists())
            self.assertTrue(unrelated.exists())


if __name__ == "__main__":
    unittest.main()
