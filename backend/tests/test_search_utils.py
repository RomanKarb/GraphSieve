import unittest

from app.services.search_utils import fts_has_results


class FTSResultStateTests(unittest.TestCase):
    def test_false_when_search_has_no_tokens_or_is_disabled(self):
        self.assertFalse(fts_has_results(None))
        self.assertFalse(fts_has_results({}))
        self.assertFalse(fts_has_results({
            "name_path": [],
            "ocr": [],
            "transcript": [],
            "vision": [],
        }))

    def test_true_when_any_search_source_returns_rows(self):
        self.assertTrue(fts_has_results({
            "name_path": [],
            "ocr": [17],
            "transcript": [],
            "vision": [],
        }))

    def test_accepts_multiple_populated_sources(self):
        self.assertTrue(fts_has_results({"ocr": [1], "vision": [2, 3]}))


if __name__ == "__main__":
    unittest.main()
