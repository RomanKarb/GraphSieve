import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.core.config import settings
from app.services.siglip import SigLIPDependencyError, SigLIPEncoder, _model_is_cached
from app.services.modules import MODULES


class SigLIPTokenizerDependencyTests(unittest.TestCase):
    def test_load_reports_missing_sentencepiece_before_model_import(self):
        encoder = SigLIPEncoder()
        with (
            patch.object(settings, "enable_siglip", True),
            patch("app.services.siglip._missing_tokenizer_dependencies", return_value=["sentencepiece"]),
        ):
            with self.assertRaisesRegex(SigLIPDependencyError, "sentencepiece"):
                encoder._load()


    def test_model_cache_requires_processor_config_and_weights(self):
        with tempfile.TemporaryDirectory() as temporary:
            cache_root = Path(temporary)
            snapshot = cache_root / "snapshots" / "snapshot-1"
            snapshot.mkdir(parents=True)
            (snapshot / "config.json").write_text("{}", encoding="utf-8")
            (snapshot / "preprocessor_config.json").write_text("{}", encoding="utf-8")
            with patch("app.services.siglip._model_cache_location", return_value=cache_root):
                cached, _path = _model_is_cached("google/siglip2-base-patch16-256")
                self.assertFalse(cached)
                (snapshot / "model.safetensors").write_bytes(b"weights")
                cached, resolved = _model_is_cached("google/siglip2-base-patch16-256")
            self.assertTrue(cached)
            self.assertEqual(resolved, str(snapshot))

    def test_siglip_module_declares_siglip2_compatible_transformers(self):
        self.assertIn("transformers>=4.50.0", MODULES["siglip"]["packages"])
        self.assertIn("sentencepiece>=0.2.0,<1", MODULES["siglip"]["packages"])
        self.assertIn("protobuf>=4.25.3,<7", MODULES["siglip"]["packages"])

    def test_status_exposes_tokenizer_dependency_requirements(self):
        encoder = SigLIPEncoder()
        with (
            patch.object(settings, "enable_siglip", True),
            patch("app.services.siglip._missing_tokenizer_dependencies", return_value=["protobuf"]),
        ):
            status = encoder.status()
        self.assertIn("sentencepiece", status["requires_optional_dependencies"])
        self.assertIn("protobuf", status["requires_optional_dependencies"])
        self.assertEqual(status["tokenizer_dependencies_missing"], ["protobuf"])


if __name__ == "__main__":
    unittest.main()
