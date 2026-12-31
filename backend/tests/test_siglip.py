import unittest
from unittest.mock import patch

from app.core.config import settings
from app.services.siglip import SigLIPDependencyError, SigLIPEncoder


class SigLIPTokenizerDependencyTests(unittest.TestCase):
    def test_load_reports_missing_sentencepiece_before_model_import(self):
        encoder = SigLIPEncoder()
        with (
            patch.object(settings, "enable_siglip", True),
            patch("app.services.siglip._missing_tokenizer_dependencies", return_value=["sentencepiece"]),
        ):
            with self.assertRaisesRegex(SigLIPDependencyError, "sentencepiece"):
                encoder._load()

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
