from app.services.search_utils import fts_has_results


def test_fts_flag_is_false_when_search_has_no_tokens_or_is_disabled():
    assert fts_has_results(None) is False
    assert fts_has_results({}) is False
    assert fts_has_results({
        "name_path": [],
        "ocr": [],
        "transcript": [],
        "vision": [],
    }) is False


def test_fts_flag_is_true_when_any_search_source_returns_rows():
    assert fts_has_results({
        "name_path": [],
        "ocr": [17],
        "transcript": [],
        "vision": [],
    }) is True


def test_fts_flag_accepts_multiple_populated_sources():
    assert fts_has_results({"ocr": [1], "vision": [2, 3]}) is True
