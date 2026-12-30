# SPDX-License-Identifier: GPL-3.0-only
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.services.stores import GraphStore


class _EmptyResult:
    def has_next(self):
        return False


class _FakeConnection:
    def __init__(self, database):
        self.database = database
        self.statements = []

    def execute(self, statement, parameters=None):
        self.statements.append((statement, parameters))
        return _EmptyResult()


class _FakeDatabase:
    opened_paths = []

    def __init__(self, path):
        database_path = Path(path)
        if database_path.is_dir():
            raise RuntimeError(f"Database path cannot be a directory: {path}")
        database_path.parent.mkdir(parents=True, exist_ok=True)
        database_path.touch(exist_ok=True)
        self.path = database_path
        self.__class__.opened_paths.append(str(database_path))


class GraphStoreKuzuPathTests(unittest.TestCase):
    def setUp(self):
        _FakeDatabase.opened_paths = []
        self.fake_kuzu = SimpleNamespace(
            Database=_FakeDatabase,
            Connection=_FakeConnection,
        )

    def test_empty_stale_directory_is_removed_and_reused_as_database_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            graph_path = Path(temp_dir) / "graph"
            graph_path.mkdir()

            with (
                patch("app.services.stores.resolve_data_path", return_value=graph_path),
                patch.dict(sys.modules, {"kuzu": self.fake_kuzu}),
            ):
                graph = GraphStore()
                self.assertTrue(graph.connect())

            self.assertTrue(graph_path.is_file())
            self.assertEqual(graph.database_path, str(graph_path))
            self.assertEqual(graph.warning, "")
            self.assertTrue(graph.overview()["available"])
            self.assertEqual(_FakeDatabase.opened_paths, [str(graph_path)])

    def test_non_empty_legacy_directory_is_preserved_and_new_file_is_used(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            graph_path = Path(temp_dir) / "graph"
            graph_path.mkdir()
            legacy_data = graph_path / "legacy-data.bin"
            legacy_data.write_bytes(b"keep this database data")

            with (
                patch("app.services.stores.resolve_data_path", return_value=graph_path),
                patch.dict(sys.modules, {"kuzu": self.fake_kuzu}),
            ):
                graph = GraphStore()
                self.assertTrue(graph.connect())

            new_database = Path(str(graph_path) + ".kuzu")
            self.assertTrue(graph_path.is_dir())
            self.assertEqual(legacy_data.read_bytes(), b"keep this database data")
            self.assertTrue(new_database.is_file())
            self.assertEqual(graph.database_path, str(new_database))
            self.assertIn("сохранена без изменений", graph.warning)
            summary = graph.overview()
            self.assertTrue(summary["available"])
            self.assertIn("перестройте граф", summary["warning"].lower())

    def test_media_strings_are_passed_as_bound_parameters(self):
        graph = GraphStore()
        connection = _FakeConnection(None)
        graph.conn = connection
        graph.add_media(
            41,
            r"C:\\Архив\\МЖД 2023\\РЖД 'BALKONER'.jpg",
            'Поезд "Ласточка"',
            "Текст с 'кавычками' и \\ обратным слэшем",
            "МЖД 2023",
            r"C:\\Архив\\МЖД 2023",
            ["РЖД", "вокзал"],
        )

        media_merge, parameters = connection.statements[0]
        self.assertIn("$id", media_merge)
        self.assertIn("$path", media_merge)
        self.assertNotIn("BALKONER", media_merge)
        self.assertEqual(parameters["path"], r"C:\\Архив\\МЖД 2023\\РЖД 'BALKONER'.jpg")
        self.assertEqual(parameters["name"], 'Поезд "Ласточка"')
        self.assertEqual(parameters["description"], "Текст с 'кавычками' и \\ обратным слэшем")
        self.assertTrue(all(isinstance(statement, str) for statement, _params in connection.statements))
        self.assertTrue(all(params is None or isinstance(params, dict) for _statement, params in connection.statements))

    def test_transient_write_conflict_is_retried_with_short_jitter(self):
        class ConflictOnceConnection(_FakeConnection):
            def __init__(self, database):
                super().__init__(database)
                self.fail_once = True

            def execute(self, statement, parameters=None):
                self.statements.append((statement, parameters))
                if self.fail_once:
                    self.fail_once = False
                    raise RuntimeError("Write-write conflict of updating the same row")
                return _EmptyResult()

        graph = GraphStore()
        connection = ConflictOnceConnection(None)
        graph.conn = connection
        with patch("app.services.stores.time.sleep") as sleep:
            graph.add_group_link(41, 5, 'Группа "РЖД"')

        self.assertEqual(len(connection.statements), 3)
        sleep.assert_called_once()
        delay = sleep.call_args.args[0]
        self.assertGreaterEqual(delay, 0.05)
        self.assertLessEqual(delay, 0.15)
        self.assertEqual(connection.statements[0][1]["name"], 'Группа "РЖД"')

    def test_existing_fallback_directory_is_not_deleted_or_overwritten(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            graph_path = Path(temp_dir) / "graph"
            graph_path.mkdir()
            (graph_path / "legacy.bin").write_bytes(b"legacy")

            first_fallback = Path(str(graph_path) + ".kuzu")
            first_fallback.mkdir()
            (first_fallback / "unrelated.bin").write_bytes(b"keep")

            actual_path, warning = GraphStore._prepare_database_path(graph_path)

            self.assertEqual(actual_path, graph_path.with_name("graph.v1.kuzu"))
            self.assertEqual((graph_path / "legacy.bin").read_bytes(), b"legacy")
            self.assertEqual((first_fallback / "unrelated.bin").read_bytes(), b"keep")
            self.assertIn("сохранена без изменений", warning)


if __name__ == "__main__":
    unittest.main()
