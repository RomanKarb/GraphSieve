# SPDX-License-Identifier: GPL-3.0-only
import sys
import tempfile
import unittest
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.services.stores import GraphStore


class _EmptyResult:
    def has_next(self):
        return False


class _RowsResult:
    def __init__(self, rows):
        self.rows = iter(rows)

    def has_next(self):
        if not hasattr(self, "_next"):
            self._next = next(self.rows, None)
        return self._next is not None

    def get_next(self):
        value = self._next
        del self._next
        return value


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

        self.assertEqual(connection.statements[0][0], "BEGIN TRANSACTION")
        self.assertEqual(connection.statements[-1][0], "COMMIT")
        media_merge, parameters = connection.statements[1]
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
                if self.fail_once and "MERGE (g:GroupNode" in statement:
                    self.fail_once = False
                    raise RuntimeError("Write-write conflict of updating the same row")
                return _EmptyResult()

        graph = GraphStore()
        connection = ConflictOnceConnection(None)
        graph.conn = connection
        with patch("app.services.stores.time.sleep") as sleep:
            graph.add_group_link(41, 5, 'Группа "РЖД"')

        self.assertEqual(
            [statement for statement, _params in connection.statements],
            [
                "BEGIN TRANSACTION",
                "MERGE (g:GroupNode {id:$id}) SET g.name=$name",
                "ROLLBACK",
                "BEGIN TRANSACTION",
                "MERGE (g:GroupNode {id:$id}) SET g.name=$name",
                "MATCH (m:Media {id:$media_id}), (g:GroupNode {id:$group_id}) MERGE (m)-[:IN_GROUP]->(g)",
                "COMMIT",
            ],
        )
        sleep.assert_called_once()
        delay = sleep.call_args.args[0]
        self.assertGreaterEqual(delay, 0.05)
        self.assertLessEqual(delay, 0.15)
        self.assertEqual(connection.statements[1][1]["name"], 'Группа "РЖД"')
        self.assertEqual(connection.statements[4][1]["name"], 'Группа "РЖД"')

    def test_transcript_segment_uses_non_reserved_end_parameter(self):
        graph = GraphStore()
        connection = _FakeConnection(None)
        graph.conn = connection

        graph.add_multimodal_context(
            41,
            transcript_segments=[{
                "id": "41:0",
                "start_seconds": 1.25,
                "end_seconds": 2.75,
                "text": "РЖД прибывает на станцию",
                "speaker": "speaker_1",
            }],
        )

        segment_statement, parameters = next(
            (statement, values)
            for statement, values in connection.statements
            if "TranscriptSegmentNode" in statement
        )
        self.assertIn("$end_sec", segment_statement)
        self.assertNotIn("$end,", segment_statement)
        self.assertEqual(parameters["end_sec"], 2.75)
        self.assertNotIn("end", parameters)
        self.assertEqual(connection.statements[0][0], "BEGIN TRANSACTION")
        self.assertEqual(connection.statements[-1][0], "COMMIT")

    def test_processed_media_retries_the_entire_atomic_graph_update(self):
        class ConflictOnSecondWrite(_FakeConnection):
            def __init__(self, database):
                super().__init__(database)
                self.failed = False

            def execute(self, statement, parameters=None):
                self.statements.append((statement, parameters))
                if not self.failed and "MERGE (g:GroupNode" in statement:
                    self.failed = True
                    raise RuntimeError("Write-write conflict of updating the same row")
                return _EmptyResult()

        graph = GraphStore()
        connection = ConflictOnSecondWrite(None)
        graph.conn = connection
        with patch("app.services.stores.time.sleep"):
            graph.add_processed_media(
                41,
                media_fields={
                    "path": "/media/41.jpg",
                    "name": "41.jpg",
                    "description": "test",
                    "catalog_name": "Archive",
                    "catalog_path": "/media",
                    "tags": ["test"],
                },
                group_links=[(5, "Test group")],
                multimodal_fields={
                    "people": [],
                    "location": {},
                    "folder": None,
                    "groups": [],
                    "media_type": "image",
                    "transcript_segments": [],
                },
            )

        statements = [statement for statement, _parameters in connection.statements]
        media_merges = [
            index for index, statement in enumerate(statements)
            if statement.startswith("MERGE (m:Media {id:$id})")
        ]
        group_merges = [
            index for index, statement in enumerate(statements)
            if statement.startswith("MERGE (g:GroupNode {id:$id})")
        ]
        rollback_index = statements.index("ROLLBACK")
        commit_index = len(statements) - 1
        self.assertEqual(statements[0], "BEGIN TRANSACTION")
        self.assertEqual(len(media_merges), 2)
        self.assertEqual(len(group_merges), 2)
        self.assertLess(media_merges[0], group_merges[0])
        self.assertLess(group_merges[0], rollback_index)
        self.assertLess(rollback_index, media_merges[1])
        self.assertLess(media_merges[1], group_merges[1])
        self.assertLess(group_merges[1], commit_index)
        self.assertEqual(statements[commit_index], "COMMIT")

    def test_album_edges_are_written_in_at_most_500_record_transactions(self):
        graph = GraphStore()
        connection = _FakeConnection(None)
        graph.conn = connection

        written = graph.sync_album_links_batch(
            "album-1",
            "Пейзажи",
            list(range(1, 601)),
            batch_size=500,
        )

        statements = [statement for statement, _parameters in connection.statements]
        self.assertEqual(written, 600)
        # 250 media IDs × 2 relationship types = at most 500 edges per transaction.
        self.assertEqual(statements.count("BEGIN TRANSACTION"), 3)
        self.assertEqual(statements.count("COMMIT"), 3)
        self.assertEqual(sum("BELONGS_TO_ALBUM" in statement for statement in statements), 600)
        self.assertEqual(sum("IN_GROUP" in statement for statement in statements), 600)

    def test_stale_album_edge_deletions_are_bounded_to_500_pairs(self):
        class PaginatedConnection(_FakeConnection):
            def __init__(self, database):
                super().__init__(database)
                self.remaining = {"IN_GROUP": 600, "BELONGS_TO_ALBUM": 600}
                self.deleted_batch_lengths = []

            def execute(self, statement, parameters=None):
                self.statements.append((statement, parameters))
                if "RETURN m.id, n.id LIMIT" in statement:
                    relation = "BELONGS_TO_ALBUM" if "BELONGS_TO_ALBUM" in statement else "IN_GROUP"
                    count = min(500, self.remaining[relation])
                    start = 600 - self.remaining[relation]
                    self.remaining[relation] -= count
                    return _RowsResult([
                        (str(start + index), "album-1")
                        for index in range(count)
                    ])
                if statement.startswith("UNWIND $items AS item"):
                    self.deleted_batch_lengths.append(len((parameters or {}).get("items") or []))
                return _EmptyResult()

        graph = GraphStore()
        connection = PaginatedConnection(None)
        graph.conn = connection

        deleted_nodes = graph.delete_group_links_batch(["album-1"], batch_size=500)

        statements = [statement for statement, _parameters in connection.statements]
        self.assertEqual(deleted_nodes, 1)
        self.assertEqual(connection.deleted_batch_lengths, [500, 100, 500, 100])
        self.assertTrue(all(size <= 500 for size in connection.deleted_batch_lengths))
        self.assertEqual(statements.count("BEGIN TRANSACTION"), 5)
        self.assertEqual(statements.count("COMMIT"), 5)
        self.assertTrue(any("DELETE g" in statement for statement in statements))
        self.assertTrue(any("DELETE a" in statement for statement in statements))

    def test_write_conflict_stops_after_three_attempts(self):
        class AlwaysConflictingConnection(_FakeConnection):
            def __init__(self, database):
                super().__init__(database)
                self.conflicts = 0

            def execute(self, statement, parameters=None):
                self.statements.append((statement, parameters))
                if "MERGE (g:GroupNode" in statement:
                    self.conflicts += 1
                    raise RuntimeError("Write-write conflict of updating the same row")
                return _EmptyResult()

        graph = GraphStore()
        connection = AlwaysConflictingConnection(None)
        graph.conn = connection
        with patch("app.services.stores.time.sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "Write-write conflict"):
                graph.add_group_link(41, 5, "Retries exhausted")

        self.assertEqual(connection.conflicts, 3)
        self.assertEqual(
            [statement for statement, _params in connection.statements].count("BEGIN TRANSACTION"),
            3,
        )
        self.assertEqual(
            [statement for statement, _params in connection.statements].count("ROLLBACK"),
            3,
        )
        self.assertEqual(sleep.call_count, 2)
        for call in sleep.call_args_list:
            self.assertGreaterEqual(call.args[0], 0.05)
            self.assertLessEqual(call.args[0], 0.15)

    def test_stage_seven_calls_one_atomic_graph_batch(self):
        source = (
            Path(__file__).resolve().parents[1]
            / "app"
            / "workers"
            / "processing_pipeline.py"
        ).read_text(encoding="utf-8")
        process_start = source.index("    async def process(")
        graph_start = source.index("self.graph.add_processed_media(", process_start)
        graph_end = source.index("except Exception as exc:", graph_start)
        graph_block = source[graph_start:graph_end]
        self.assertIn("media_fields={", graph_block)
        self.assertIn("group_links=group_links", graph_block)
        self.assertIn("multimodal_fields={", graph_block)
        self.assertIn('"transcript_segments": transcript_segments', graph_block)
        self.assertNotIn("with self.graph.transaction():", graph_block)


    def test_writes_across_graph_store_instances_share_the_global_lock(self):
        import threading

        active = 0
        max_active = 0
        counters_lock = threading.Lock()

        class ConcurrentTrackingConnection(_FakeConnection):
            def execute(self, statement, parameters=None):
                nonlocal active, max_active
                if statement == "BEGIN TRANSACTION":
                    with counters_lock:
                        active += 1
                        max_active = max(max_active, active)
                time_to_hold = 0.01 if statement.startswith("MERGE") else 0
                if time_to_hold:
                    import time
                    time.sleep(time_to_hold)
                result = _EmptyResult()
                if statement == "COMMIT" or statement == "ROLLBACK":
                    with counters_lock:
                        active -= 1
                self.statements.append((statement, parameters))
                return result

        graphs = [GraphStore(), GraphStore()]
        connections = [ConcurrentTrackingConnection(None) for _ in graphs]
        for graph, connection in zip(graphs, connections):
            graph.conn = connection

        threads = [
            threading.Thread(target=graph.add_group_link, args=(41 + index, 5, "Shared"))
            for index, graph in enumerate(graphs)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())

        self.assertEqual(max_active, 1)
        self.assertEqual(active, 0)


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
