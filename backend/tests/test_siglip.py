from unittest.mock import patch

import pytest

from app.core.config import settings
from app.services.siglip import SigLIPDependencyError, SigLIPEncoder


def test_siglip_load_reports_missing_sentencepiece_before_model_import():
    encoder = SigLIPEncoder()
    with (
        patch.object(settings, 'enable_siglip', True),
        patch('app.services.modules.module_registry.is_enabled', return_value=True),
        patch('app.services.siglip._missing_tokenizer_dependencies', return_value=['sentencepiece']),
    ):
        with pytest.raises(SigLIPDependencyError, match='sentencepiece'):
            encoder._load()


def test_siglip_status_exposes_tokenizer_dependency_requirements():
    encoder = SigLIPEncoder()
    with (
        patch.object(settings, 'enable_siglip', True),
        patch('app.services.siglip._missing_tokenizer_dependencies', return_value=['protobuf']),
    ):
        status = encoder.status()
    assert 'sentencepiece' in status['requires_optional_dependencies']
    assert 'protobuf' in status['requires_optional_dependencies']
    assert status['tokenizer_dependencies_missing'] == ['protobuf']
