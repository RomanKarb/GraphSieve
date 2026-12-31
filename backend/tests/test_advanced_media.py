# SPDX-License-Identifier: GPL-3.0-only
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from app.services.advanced_media import scene_frames
from app.services.resource_scheduler import scheduler
from app.services.siglip import SigLIPEncoder

class AdvancedMediaTests(unittest.TestCase):
    def test_ffmpeg_fallback_is_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            def fake_run(command, **kwargs):
                target=Path(command[-1])
                target.write_bytes(b'frame')
                class Result: returncode=0; stdout=''; stderr=''
                return Result()
            with patch('subprocess.run',side_effect=fake_run):
                frames=scene_frames('fake.mp4',tmp,interval_seconds=3,max_frames=4,use_scenes=False)
            self.assertEqual(len(frames),4)
            self.assertEqual([int(t) for _,t in frames],[0,3,6,9])

    def test_perceptual_hash_applies_exif_orientation_and_stores_two_hashes(self):
        from PIL import Image, ImageDraw
        from app.services.advanced_media import perceptual_hash

        with tempfile.TemporaryDirectory() as tmp:
            original = Image.new("RGB", (96, 64), "white")
            draw = ImageDraw.Draw(original)
            draw.rectangle((8, 8, 36, 24), fill="black")
            draw.ellipse((48, 18, 82, 54), fill="gray")
            exif = Image.Exif()
            exif[274] = 6  # EXIF says rotate 90 degrees clockwise.
            with_exif = Path(tmp) / "orientation-tagged.png"
            physically_rotated = Path(tmp) / "physically-rotated.png"
            original.save(with_exif, exif=exif)
            original.transpose(Image.Transpose.ROTATE_270).save(physically_rotated)
            first = perceptual_hash(str(with_exif))
            second = perceptual_hash(str(physically_rotated))
            self.assertIsNotNone(first)
            self.assertEqual(len(first), 32)  # pHash + dHash, 64 bits each.
            self.assertEqual(first, second)
            original.close()

    def test_resource_snapshot_shape(self):
        snapshot=scheduler.snapshot()
        self.assertIn(snapshot.pressure,{'normal','moderate','high','critical'})
        self.assertGreaterEqual(snapshot.available_memory_mb,0)

    def test_siglip_is_opt_in(self):
        encoder=SigLIPEncoder()
        with patch("app.core.config.settings.enable_siglip", False):
            with self.assertRaisesRegex(RuntimeError,'отключён'):
                encoder._load()

if __name__=='__main__': unittest.main()
