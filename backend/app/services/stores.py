# SPDX-License-Identifier: GPL-3.0-only
from pathlib import Path
import hashlib
import logging
import random
import threading
import time
from functools import wraps
from contextlib import contextmanager
from app.core.config import settings, resolve_data_path

logger = logging.getLogger(__name__)


class VectorStore:
    """Qdrant adapter with bounded, timer-flushed upsert batches."""

    def __init__(self):
        self.client = None
        self.mode = "unavailable"
        self._lock = threading.RLock()
        self._buffers: dict[str, dict[int, object]] = {}
        self._flush_timer = None
        self._prepared_collections: set[str] = set()
        self._quantized_collections: set[str] = set()

    @property
    def collection_name(self):
        suffix = hashlib.sha1(settings.embedding_model.encode("utf-8")).hexdigest()[:8]
        return f"{settings.qdrant_collection}_{suffix}"

    def connect(self):
        try:
            from qdrant_client import QdrantClient
            if settings.qdrant_local:
                local_path = resolve_data_path(settings.qdrant_local_path)
                local_path.mkdir(parents=True, exist_ok=True)
                self.client = QdrantClient(path=str(local_path))
                self.mode = "embedded-local"
            else:
                self.client = QdrantClient(url=settings.qdrant_url, timeout=5)
                self.mode = "remote-local-network"
            self.apply_collection_settings()
            return True
        except Exception as exc:
            self.client = None
            self.mode = f"unavailable: {exc}"
            return False

    @staticmethod
    def _payload_indexes():
        from qdrant_client.models import PayloadSchemaType
        return (
            ("media_type", PayloadSchemaType.KEYWORD),
            ("people[].name", PayloadSchemaType.KEYWORD),
            ("people[].id", PayloadSchemaType.KEYWORD),
            ("groups[].id", PayloadSchemaType.KEYWORD),
            ("people_names", PayloadSchemaType.KEYWORD),
            ("people_ids", PayloadSchemaType.KEYWORD),
            ("group_ids", PayloadSchemaType.KEYWORD),
            ("catalog", PayloadSchemaType.KEYWORD),
            ("country", PayloadSchemaType.KEYWORD),
            ("region", PayloadSchemaType.KEYWORD),
            ("location_region", PayloadSchemaType.KEYWORD),
            ("city", PayloadSchemaType.KEYWORD),
            ("location_label", PayloadSchemaType.KEYWORD),
            ("folder_name", PayloadSchemaType.KEYWORD),
            ("folder.name", PayloadSchemaType.KEYWORD),
            ("ai_groups", PayloadSchemaType.KEYWORD),
            ("is_nsfw", PayloadSchemaType.BOOL),
            ("year", PayloadSchemaType.INTEGER),
        )

    def _ensure_collection(self, name: str, vector_size: int | None = None):
        if not self.client:
            return False
        from qdrant_client.models import Distance, VectorParams
        exists = self.client.collection_exists(name)
        if not exists:
            if not vector_size:
                return False
            kwargs = {
                "collection_name": name,
                "vectors_config": VectorParams(size=int(vector_size), distance=Distance.COSINE),
            }
            if self._int8_enabled():
                kwargs["quantization_config"] = self._scalar_quantization()
            self.client.create_collection(**kwargs)
        if name not in self._prepared_collections:
            for field_name, field_schema in self._payload_indexes():
                try:
                    self.client.create_payload_index(
                        collection_name=name,
                        field_name=field_name,
                        field_schema=field_schema,
                        wait=True,
                    )
                except Exception as exc:
                    # Existing indexes are expected; unsupported nested schemas should not
                    # prevent vector writes or make the collection unavailable.
                    logger.debug("Qdrant payload index %s on %s was not changed: %s", field_name, name, exc)
            self._prepared_collections.add(name)
        if self.mode != "embedded-local":
            if self._int8_enabled() and name not in self._quantized_collections:
                try:
                    self.client.update_collection(
                        collection_name=name,
                        quantization_config=self._scalar_quantization(),
                    )
                    self._quantized_collections.add(name)
                except Exception as exc:
                    logger.warning("Qdrant INT8 quantization could not be enabled for %s: %s", name, exc)
            elif not self._int8_enabled():
                # Disabling the toggle also removes a previously persisted INT8
                # configuration, including when the server was restarted since it
                # was enabled. Do not send unsupported updates to embedded-local.
                try:
                    collection = self.client.get_collection(name)
                    current_quantization = getattr(
                        getattr(collection, "config", None),
                        "quantization_config",
                        None,
                    )
                    if current_quantization is not None:
                        from qdrant_client.models import Disabled
                        self.client.update_collection(
                            collection_name=name,
                            quantization_config=Disabled.DISABLED,
                        )
                    self._quantized_collections.discard(name)
                except Exception as exc:
                    logger.warning("Qdrant INT8 quantization could not be disabled for %s: %s", name, exc)
        return True

    @staticmethod
    def _int8_enabled() -> bool:
        try:
            from app.services.database_performance import load_database_settings
            return bool(load_database_settings().get("qdrant_int8", False))
        except Exception:
            return False

    @staticmethod
    def _scalar_quantization():
        from qdrant_client.models import ScalarQuantization, ScalarQuantizationConfig, ScalarType
        return ScalarQuantization(
            scalar=ScalarQuantizationConfig(
                type=ScalarType.INT8,
                quantile=0.99,
                always_ram=False,
            )
        )

    def _batch_size(self) -> int:
        try:
            from app.services.database_performance import load_database_settings
            return int(load_database_settings().get("batch_size", 32))
        except Exception:
            return 32

    def _schedule_flush_locked(self):
        if self._flush_timer is not None:
            return
        self._flush_timer = threading.Timer(2.0, self._flush_from_timer)
        self._flush_timer.daemon = True
        self._flush_timer.start()

    def _flush_from_timer(self):
        try:
            self.flush()
        except Exception:
            logger.exception("Timed Qdrant batch upsert failed; points remain buffered")
        finally:
            with self._lock:
                if any(self._buffers.values()):
                    self._schedule_flush_locked()

    def _buffer_upsert(self, name: str, file_id: int, vector: list[float], payload: dict):
        if not self.client or not vector:
            return
        from qdrant_client.models import PointStruct
        point = PointStruct(id=int(file_id), vector=vector, payload=payload or {})
        with self._lock:
            buffer = self._buffers.setdefault(name, {})
            buffer[int(file_id)] = point
            should_flush = len(buffer) >= self._batch_size()
            if not should_flush:
                self._schedule_flush_locked()
        if should_flush:
            self.flush(name)

    def flush(self, collection_name: str | None = None) -> int:
        """Flush buffered points in bounded batches; failed points remain queued for retry."""
        if not self.client:
            return 0
        written = 0
        with self._lock:
            if self._flush_timer is not None:
                self._flush_timer.cancel()
                self._flush_timer = None
            names = [collection_name] if collection_name else list(self._buffers)
            batch_size = max(1, min(128, self._batch_size()))
            for name in names:
                buffer = self._buffers.get(name)
                if not buffer:
                    continue
                points = list(buffer.values())
                self._ensure_collection(name, len(points[0].vector))
                for start in range(0, len(points), batch_size):
                    chunk = points[start:start + batch_size]
                    try:
                        self.client.upsert(collection_name=name, points=chunk, wait=True)
                    except Exception:
                        # Keep this chunk and every later point buffered for a later retry.
                        self._schedule_flush_locked()
                        raise
                    for point in chunk:
                        buffer.pop(int(point.id), None)
                    written += len(chunk)
                if not buffer:
                    self._buffers.pop(name, None)
            if any(self._buffers.values()):
                self._schedule_flush_locked()
        return written

    def apply_collection_settings(self):
        """Apply optional quantization and metadata indexes to existing active collections."""
        if not self.client:
            return
        with self._lock:
            for name in (self.collection_name, self.visual_collection_name):
                try:
                    if self.client.collection_exists(name):
                        self._ensure_collection(name)
                except Exception as exc:
                    logger.warning("Could not apply Qdrant collection settings to %s: %s", name, exc)

    def upsert(self, file_id: int, vector: list[float], payload: dict):
        self._buffer_upsert(self.collection_name, file_id, vector, payload)

    def update_payload(self, file_id: int, payload: dict):
        """Patch metadata for an already indexed point after flushing pending upserts."""
        if not self.client or not payload:
            return False
        from qdrant_client.models import PointIdsList
        name = self.collection_name
        # A first point may still be buffered and the collection may not exist yet.
        self.flush(name)
        with self._lock:
            if not self.client.collection_exists(name):
                return False
            self.client.set_payload(
                collection_name=name,
                payload=payload,
                points=PointIdsList(points=[int(file_id)]),
            )
        return True

    def clear_album_payload_batch(self, file_ids, *, batch_size=500):
        """Clear only dedicated AI-album payload keys in bounded Qdrant requests."""
        if not self.client:
            return 0
        from qdrant_client.models import PointIdsList
        ids = sorted({int(value) for value in (file_ids or []) if str(value).isdigit()})
        if not ids:
            return 0
        name = self.collection_name
        self.flush(name)
        size = max(250, min(500, int(batch_size or 500)))
        changed = 0
        with self._lock:
            if not self.client.collection_exists(name):
                return 0
            for offset in range(0, len(ids), size):
                batch = ids[offset:offset + size]
                self.client.delete_payload(
                    collection_name=name,
                    keys=["album_id", "album_name"],
                    points=PointIdsList(points=batch),
                    wait=True,
                )
                changed += len(batch)
        return changed

    def set_album_payload_batch(self, album_id, album_name, file_ids, *, batch_size=500):
        """Set the dedicated album identity without overwriting existing group metadata."""
        if not self.client:
            return 0
        from qdrant_client.models import PointIdsList
        ids = sorted({int(value) for value in (file_ids or []) if str(value).isdigit()})
        if not ids:
            return 0
        name = self.collection_name
        self.flush(name)
        size = max(250, min(500, int(batch_size or 500)))
        changed = 0
        with self._lock:
            if not self.client.collection_exists(name):
                return 0
            for offset in range(0, len(ids), size):
                batch = ids[offset:offset + size]
                self.client.set_payload(
                    collection_name=name,
                    payload={"album_id": str(album_id), "album_name": str(album_name or "")},
                    points=PointIdsList(points=batch),
                    wait=True,
                )
                changed += len(batch)
        return changed

    def retrieve_vectors(self, file_ids, batch_size: int = 256):
        """Fetch already-computed text embeddings from Qdrant without re-embedding media."""
        if not self.client:
            return []
        ids = sorted({int(value) for value in (file_ids or []) if str(value).isdigit()})
        if not ids:
            return []
        name = self.collection_name
        self.flush(name)
        points = []
        size = max(1, min(500, int(batch_size or 256)))
        with self._lock:
            if not self.client.collection_exists(name):
                return []
            for offset in range(0, len(ids), size):
                batch = ids[offset:offset + size]
                points.extend(self.client.retrieve(
                    collection_name=name,
                    ids=batch,
                    with_payload=True,
                    with_vectors=True,
                ))
        return points

    def retrieve_visual_vectors(self, file_ids, batch_size: int = 256):
        """Fetch stored SigLIP vectors for visual similarity and graph links."""
        if not self.client:
            return []
        ids = sorted({int(value) for value in (file_ids or []) if str(value).isdigit()})
        if not ids:
            return []
        name = self.visual_collection_name
        self.flush(name)
        points = []
        size = max(1, min(500, int(batch_size or 256)))
        with self._lock:
            if not self.client.collection_exists(name):
                return []
            for offset in range(0, len(ids), size):
                points.extend(self.client.retrieve(
                    collection_name=name,
                    ids=ids[offset:offset + size],
                    with_payload=True,
                    with_vectors=True,
                ))
        return points

    def search(self, vector: list[float], limit=40, query_filter=None, include_legacy=True):
        if not self.client or not vector:
            return []
        name = self.collection_name
        self.flush(name)
        with self._lock:
            if not self.client.collection_exists(name):
                return []
            filtered = self.client.query_points(
                collection_name=name,
                query=vector,
                limit=limit,
                query_filter=query_filter,
            ).points
            if query_filter is None or not include_legacy:
                return filtered
            # Existing archives can contain points written before the new
            # payload aliases were introduced. Union the original unfiltered
            # top-k with the filtered top-k so a missing legacy field cannot
            # silently hide a matching vector during the migration period.
            legacy = self.client.query_points(
                collection_name=name,
                query=vector,
                limit=limit,
            ).points
            by_id = {}
            for point in [*filtered, *legacy]:
                current = by_id.get(str(point.id))
                if current is None or float(getattr(point, "score", 0) or 0) > float(getattr(current, "score", 0) or 0):
                    by_id[str(point.id)] = point
            return sorted(
                by_id.values(),
                key=lambda point: float(getattr(point, "score", 0) or 0),
                reverse=True,
            )

    @property
    def visual_collection_name(self):
        suffix = hashlib.sha1((settings.siglip_model + ":visual").encode("utf-8")).hexdigest()[:8]
        return f"{settings.qdrant_collection}_visual_{suffix}"

    def upsert_visual(self, file_id: int, vector: list[float], payload: dict):
        self._buffer_upsert(self.visual_collection_name, file_id, vector, payload)

    def search_visual(self, vector: list[float], limit=40, query_filter=None):
        if not self.client or not vector:
            return []
        name = self.visual_collection_name
        self.flush(name)
        with self._lock:
            if not self.client.collection_exists(name):
                return []
            return self.client.query_points(
                collection_name=name, query=vector, limit=limit, query_filter=query_filter
            ).points

    def delete(self, file_id: int):
        if not self.client:
            return
        from qdrant_client.models import PointIdsList
        with self._lock:
            for buffer in self._buffers.values():
                buffer.pop(int(file_id), None)
            for collection in (self.collection_name, self.visual_collection_name):
                if self.client.collection_exists(collection):
                    self.client.delete(collection, points_selector=PointIdsList(points=[int(file_id)]))


_GRAPH_WRITE_LOCK = threading.RLock()
_GRAPH_TRANSACTION_STATE = threading.local()


def _serialized_graph_write(method=None, *, transactional=True):
    """Run graph writes under one process-wide lock with fresh-transaction retries.

    Nested writes reuse the active transaction. The outermost decorated write
    owns rollback/retry so a failed multi-statement update is replayed completely.
    """
    def decorate(target):
        @wraps(target)
        def wrapped(self, *args, **kwargs):
            with _GRAPH_WRITE_LOCK, self._lock:
                for attempt in range(3):
                    try:
                        if self._transaction_depth() > 0:
                            return target(self, *args, **kwargs)
                        if transactional:
                            with self.transaction():
                                result = target(self, *args, **kwargs)
                        else:
                            result = target(self, *args, **kwargs)
                        self.error = ""
                        return result
                    except Exception as exc:
                        self.error = str(exc)
                        message = str(exc).casefold()
                        transient = any(marker in message for marker in (
                            "write-write conflict",
                            "write write conflict",
                            "transaction conflict",
                            "concurrent transaction",
                            "transaction is aborted",
                            "write conflict",
                        ))
                        if not transient or attempt >= 2:
                            raise
                        delay = random.uniform(0.05, 0.15)
                        logger.warning(
                            "Retrying Kùzu write %s after transient conflict "
                            "(attempt %s/3, %.3fs): %s",
                            target.__name__,
                            attempt + 2,
                            delay,
                            exc,
                        )
                        # Keep the global lock while rolling back and retrying.
                        time.sleep(delay)
            return None
        return wrapped

    return decorate(method) if method is not None else lambda target: decorate(target)


class GraphStore:
    """Kùzu adapter. All media-derived values are bound parameters, never Cypher literals."""

    def __init__(self):
        self.db = None
        self.conn = None
        self.error = ""
        self.warning = ""
        self.database_path = ""
        self._lock = threading.RLock()

    def _execute(self, query, parameters=None):
        """Serialize every Kùzu read/write on the shared connection."""
        with _GRAPH_WRITE_LOCK, self._lock:
            if not self.conn:
                raise RuntimeError("Kùzu is not connected")
            if parameters is None:
                return self.conn.execute(query)
            return self.conn.execute(query, parameters=parameters)

    def _scalar(self, query, parameters=None, default=0):
        result = self._execute(query, parameters)
        return result.get_next()[0] if result.has_next() else default

    def _transaction_depth(self):
        states = getattr(_GRAPH_TRANSACTION_STATE, "states", None)
        if not states:
            return 0
        state = states.get(id(self))
        return int(state["depth"]) if state else 0

    @contextmanager
    def transaction(self):
        """Nest safely; only the outermost scope begins, commits or rolls back."""
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        with _GRAPH_WRITE_LOCK, self._lock:
            states = getattr(_GRAPH_TRANSACTION_STATE, "states", None)
            if states is None:
                states = {}
                _GRAPH_TRANSACTION_STATE.states = states

            key = id(self)
            state = states.get(key)
            is_outermost = state is None
            if is_outermost:
                self._execute("BEGIN TRANSACTION")
                state = {"depth": 0, "rollback_only": False}
                states[key] = state

            state["depth"] += 1
            try:
                yield
            except BaseException:
                state["rollback_only"] = True
                if is_outermost:
                    try:
                        self._execute("ROLLBACK")
                    except Exception:
                        logger.exception("Kùzu transaction rollback failed")
                raise
            else:
                if is_outermost:
                    if state["rollback_only"]:
                        try:
                            self._execute("ROLLBACK")
                        except Exception:
                            logger.exception("Kùzu rollback-only transaction cleanup failed")
                        raise RuntimeError("Kùzu transaction was marked rollback-only by a nested write")
                    try:
                        self._execute("COMMIT")
                    except BaseException:
                        try:
                            self._execute("ROLLBACK")
                        except Exception:
                            logger.exception("Kùzu rollback after failed commit failed")
                        raise
            finally:
                state["depth"] -= 1
                if is_outermost:
                    states.pop(key, None)

    @staticmethod
    def _prepare_database_path(graph_path: Path) -> tuple[Path, str]:
        """Preserve pre-0.11 directory databases and choose a sibling file for newer Kùzu."""
        graph_path = Path(graph_path)
        if not graph_path.exists() or not graph_path.is_dir():
            return graph_path, ""
        try:
            graph_path.rmdir()
            return graph_path, ""
        except OSError:
            try:
                has_legacy_entries = next(graph_path.iterdir(), None) is not None
            except OSError:
                has_legacy_entries = True
            candidate = graph_path.with_name(graph_path.name + ".kuzu")
            version = 1
            while candidate.exists() and candidate.is_dir():
                candidate = graph_path.with_name(f"{graph_path.name}.v{version}.kuzu")
                version += 1
            reason = "Найдена непустая папка старой базы Kuzu" if has_legacy_entries else "Не удалось безопасно заменить папку по старому пути Kuzu"
            warning = (
                f"{reason}: {graph_path}. Она сохранена без изменений. Для текущей версии используется файл {candidate}. "
                "Данные старой папки не удалены и не импортированы автоматически. "
                "При необходимости перестройте граф знаний из каталога SQLite."
            )
            return candidate, warning

    def connect(self):
        with _GRAPH_WRITE_LOCK, self._lock:
            try:
                if self.conn is not None:
                    return True
                self.error = ""
                self.warning = ""
                self.database_path = ""
                import kuzu
                configured_path = resolve_data_path(settings.kuzu_path)
                configured_path.parent.mkdir(parents=True, exist_ok=True)
                graph_path, migration_warning = self._prepare_database_path(configured_path)
                self.database_path = str(graph_path)
                self.warning = migration_warning
                self.db = kuzu.Database(str(graph_path))
                self.conn = kuzu.Connection(self.db)
                statements = [
                    "CREATE NODE TABLE IF NOT EXISTS Media(id STRING, path STRING, name STRING, description STRING, PRIMARY KEY(id))",
                    "CREATE NODE TABLE IF NOT EXISTS Topic(name STRING, PRIMARY KEY(name))",
                    "CREATE NODE TABLE IF NOT EXISTS CatalogNode(name STRING, path STRING, PRIMARY KEY(path))",
                    "CREATE NODE TABLE IF NOT EXISTS EventNode(id STRING, name STRING, date STRING, PRIMARY KEY(id))",
                    "CREATE NODE TABLE IF NOT EXISTS GroupNode(id STRING, name STRING, PRIMARY KEY(id))",
                    "CREATE NODE TABLE IF NOT EXISTS AlbumNode(id STRING, name STRING, PRIMARY KEY(id))",
                    "CREATE NODE TABLE IF NOT EXISTS DateNode(day STRING, PRIMARY KEY(day))",
                    "CREATE NODE TABLE IF NOT EXISTS PlaceNode(id STRING, lat DOUBLE, lon DOUBLE, PRIMARY KEY(id))",
                    "CREATE NODE TABLE IF NOT EXISTS ObjectNode(name STRING, PRIMARY KEY(name))",
                    "CREATE NODE TABLE IF NOT EXISTS PersonNode(id STRING, name STRING, PRIMARY KEY(id))",
                    "CREATE NODE TABLE IF NOT EXISTS LocationNode(id STRING, country STRING, region STRING, city STRING, label STRING, lat DOUBLE, lon DOUBLE, PRIMARY KEY(id))",
                    "CREATE NODE TABLE IF NOT EXISTS FolderNode(path STRING, name STRING, PRIMARY KEY(path))",
                    "CREATE NODE TABLE IF NOT EXISTS AIGroupNode(id STRING, name STRING, PRIMARY KEY(id))",
                    "CREATE NODE TABLE IF NOT EXISTS MediaTypeNode(name STRING, PRIMARY KEY(name))",
                    "CREATE NODE TABLE IF NOT EXISTS ArtistNode(name STRING, PRIMARY KEY(name))",
                    "CREATE NODE TABLE IF NOT EXISTS GenreNode(name STRING, PRIMARY KEY(name))",
                    "CREATE NODE TABLE IF NOT EXISTS MoodNode(name STRING, PRIMARY KEY(name))",
                    "CREATE NODE TABLE IF NOT EXISTS TranscriptSegmentNode(id STRING, start_seconds DOUBLE, end_seconds DOUBLE, text STRING, speaker STRING, PRIMARY KEY(id))",
                    "CREATE REL TABLE IF NOT EXISTS ABOUT(FROM Media TO Topic)",
                    "CREATE REL TABLE IF NOT EXISTS IN_CATALOG(FROM Media TO CatalogNode)",
                    "CREATE REL TABLE IF NOT EXISTS IN_EVENT(FROM Media TO EventNode)",
                    "CREATE REL TABLE IF NOT EXISTS IN_GROUP(FROM Media TO GroupNode)",
                    "CREATE REL TABLE IF NOT EXISTS BELONGS_TO_ALBUM(FROM Media TO AlbumNode)",
                    "CREATE REL TABLE IF NOT EXISTS TAKEN_ON(FROM Media TO DateNode)",
                    "CREATE REL TABLE IF NOT EXISTS AT_PLACE(FROM Media TO PlaceNode)",
                    "CREATE REL TABLE IF NOT EXISTS DEPICTS(FROM Media TO ObjectNode)",
                    "CREATE REL TABLE IF NOT EXISTS APPEARS_IN(FROM Media TO PersonNode)",
                    "CREATE REL TABLE IF NOT EXISTS AT_LOCATION(FROM Media TO LocationNode)",
                    "CREATE REL TABLE IF NOT EXISTS IN_FOLDER(FROM Media TO FolderNode)",
                    "CREATE REL TABLE IF NOT EXISTS IN_AI_GROUP(FROM Media TO AIGroupNode)",
                    "CREATE REL TABLE IF NOT EXISTS OF_TYPE(FROM Media TO MediaTypeNode)",
                    "CREATE REL TABLE IF NOT EXISTS BY_ARTIST(FROM Media TO ArtistNode)",
                    "CREATE REL TABLE IF NOT EXISTS HAS_GENRE(FROM Media TO GenreNode)",
                    "CREATE REL TABLE IF NOT EXISTS HAS_MOOD(FROM Media TO MoodNode)",
                    "CREATE REL TABLE IF NOT EXISTS HAS_TRANSCRIPT(FROM Media TO TranscriptSegmentNode)",
                    "CREATE NODE TABLE IF NOT EXISTS AICluster(id STRING, name STRING, summary STRING, level INT64, parent_id STRING, catalog_path STRING, PRIMARY KEY(id))",
                    "CREATE REL TABLE IF NOT EXISTS CONTAINS_CLUSTER(FROM AICluster TO AICluster)",
                    "CREATE REL TABLE IF NOT EXISTS CONTAINS_MEDIA(FROM AICluster TO Media)",
                    "CREATE REL TABLE IF NOT EXISTS SIMILAR_TO(FROM Media TO Media, score DOUBLE)",
                ]
                for statement in statements:
                    self._execute(statement)
                self.error = ""
                return True
            except Exception as exc:
                self.db = None
                self.conn = None
                self.error = str(exc)
                logger.exception("Kùzu initialization failed")
                return False

    @_serialized_graph_write
    def add_media(self, media_id, path, name, description, catalog_name, catalog_path, tags,
                  event_id=None, event_name="", event_date="", objects=None, taken_at="",
                  gps_lat=None, gps_lon=None):
        if not self.conn:
            return
        mid = str(media_id)
        self._execute(
            "MERGE (m:Media {id:$id}) SET m.path=$path, m.name=$name, m.description=$description",
            {"id": mid, "path": str(path or ""), "name": str(name or ""), "description": str(description or "")},
        )
        for relation in (
            "ABOUT", "IN_CATALOG", "IN_EVENT", "IN_GROUP", "TAKEN_ON", "AT_PLACE", "DEPICTS",
            "APPEARS_IN", "AT_LOCATION", "IN_FOLDER", "IN_AI_GROUP", "OF_TYPE",
            "BY_ARTIST", "HAS_GENRE", "HAS_MOOD", "HAS_TRANSCRIPT",
        ):
            self._execute(
                f"MATCH (m:Media {{id:$id}})-[r:{relation}]->() DELETE r",
                {"id": mid},
            )
        catalog_id = str(catalog_path or "")
        self._execute(
            "MERGE (c:CatalogNode {path:$path}) SET c.name=$name",
            {"path": catalog_id, "name": str(catalog_name or "")},
        )
        self._execute(
            "MATCH (m:Media {id:$id}), (c:CatalogNode {path:$path}) MERGE (m)-[:IN_CATALOG]->(c)",
            {"id": mid, "path": catalog_id},
        )
        for tag in (tags or [])[:30]:
            value = str(tag or "").strip()[:255]
            if not value:
                continue
            self._execute("MERGE (t:Topic {name:$name})", {"name": value})
            self._execute(
                "MATCH (m:Media {id:$id}), (t:Topic {name:$name}) MERGE (m)-[:ABOUT]->(t)",
                {"id": mid, "name": value},
            )
        for item in (objects or [])[:30]:
            value = str(item or "").strip()[:255]
            if not value:
                continue
            self._execute("MERGE (o:ObjectNode {name:$name})", {"name": value})
            self._execute(
                "MATCH (m:Media {id:$id}), (o:ObjectNode {name:$name}) MERGE (m)-[:DEPICTS]->(o)",
                {"id": mid, "name": value},
            )
        if taken_at:
            day = str(taken_at)[:10]
            self._execute("MERGE (dt:DateNode {day:$day})", {"day": day})
            self._execute(
                "MATCH (m:Media {id:$id}), (dt:DateNode {day:$day}) MERGE (m)-[:TAKEN_ON]->(dt)",
                {"id": mid, "day": day},
            )
        if gps_lat is not None and gps_lon is not None:
            try:
                lat, lon = float(gps_lat), float(gps_lon)
                place_id = f"{lat:.3f},{lon:.3f}"
                self._execute(
                    "MERGE (pl:PlaceNode {id:$id}) SET pl.lat=$lat, pl.lon=$lon",
                    {"id": place_id, "lat": lat, "lon": lon},
                )
                self._execute(
                    "MATCH (m:Media {id:$media_id}), (pl:PlaceNode {id:$place_id}) MERGE (m)-[:AT_PLACE]->(pl)",
                    {"media_id": mid, "place_id": place_id},
                )
            except (TypeError, ValueError):
                logger.debug("Ignoring invalid GPS coordinate for media %s", mid)
        if event_id is not None:
            eid = str(event_id)
            self._execute(
                "MERGE (e:EventNode {id:$id}) SET e.name=$name, e.date=$date",
                {"id": eid, "name": str(event_name or ""), "date": str(event_date or "")},
            )
            self._execute(
                "MATCH (m:Media {id:$media_id}), (e:EventNode {id:$event_id}) MERGE (m)-[:IN_EVENT]->(e)",
                {"media_id": mid, "event_id": eid},
            )

    @_serialized_graph_write
    def add_processed_media(
        self,
        media_id,
        *,
        media_fields,
        group_links=(),
        multimodal_fields=None,
        audio_fields=None,
    ):
        """Atomically update every graph relation for one processed media item.

        This is the stage-7 transaction boundary. Invoke the undecorated inner
        implementations while this outer transaction owns the global mutex;
        any conflict propagates here so the decorator rolls back and retries
        the complete media update rather than retrying one nested statement.
        """
        mid = str(media_id)
        with self.transaction():
            GraphStore.add_media.__wrapped__(self, mid, **dict(media_fields or {}))
            for group_id, group_name in group_links or ():
                GraphStore.add_group_link.__wrapped__(
                    self, mid, str(group_id), group_name
                )
            GraphStore.add_multimodal_context.__wrapped__(
                self,
                mid,
                **dict(multimodal_fields or {}),
            )
            if audio_fields:
                GraphStore.add_audio_context.__wrapped__(
                    self,
                    mid,
                    **dict(audio_fields),
                )


    @_serialized_graph_write
    def replace_similar_links(self, media_id, neighbors):
        """Replace one media node's directed top-k cosine edges atomically."""
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        source = str(media_id)
        clean = []
        seen = set()
        for item in neighbors or []:
            try:
                target = str(item[0])
                score = float(item[1])
            except (TypeError, ValueError, IndexError):
                continue
            if not target or target == source or target in seen or not (0.0 <= score <= 1.0):
                continue
            seen.add(target)
            clean.append((target, score))
        with self.transaction():
            self._execute(
                "MATCH (m:Media {id:$id})-[r:SIMILAR_TO]->() DELETE r",
                {"id": source},
            )
            for target, score in clean[:3]:
                self._execute("MERGE (m:Media {id:$id})", {"id": source})
                self._execute("MERGE (n:Media {id:$id})", {"id": target})
                self._execute(
                    "MATCH (m:Media {id:$source}), (n:Media {id:$target}) "
                    "MERGE (m)-[r:SIMILAR_TO]->(n) SET r.score=$score",
                    {"source": source, "target": target, "score": score},
                )
        return len(clean[:3])

    def similar_media_links(self, media_ids, limit=1800):
        """Read persisted Kùzu similarity edges for the currently visible media set."""
        ids = sorted({str(value) for value in (media_ids or []) if str(value or "").strip()})
        if not self.conn or len(ids) < 2:
            return []
        rows = []
        with _GRAPH_WRITE_LOCK, self._lock:
            result = self._execute(
                "MATCH (a:Media)-[r:SIMILAR_TO]->(b:Media) "
                "WHERE a.id IN $ids AND b.id IN $ids AND r.score >= $threshold "
                "RETURN a.id, b.id, r.score ORDER BY r.score DESC LIMIT $limit",
                {"ids": ids, "threshold": 0.72, "limit": max(1, min(5000, int(limit)))},
            )
            while result.has_next():
                row = result.get_next()
                if row and len(row) >= 3:
                    rows.append((str(row[0]), str(row[1]), float(row[2] or 0.0)))
        return rows

    def album_context_for_media(self, media_ids, *, batch_size=500):
        """Read existing Kùzu evidence for album dossiers in bounded ID batches."""
        if not self.conn:
            raise RuntimeError("Kùzu is not connected for final album evidence.")
        ids = sorted({str(value) for value in (media_ids or []) if str(value or "").strip()})
        context = {
            media_id: {"people": [], "events": [], "topics": [], "locations": [], "places": []}
            for media_id in ids
        }
        size = max(1, min(500, int(batch_size or 500)))
        queries = (
            (
                "MATCH (m:Media)-[:APPEARS_IN]->(p:PersonNode) "
                "WHERE m.id IN $ids RETURN m.id, p.name",
                "people",
            ),
            (
                "MATCH (m:Media)-[:IN_EVENT]->(e:EventNode) "
                "WHERE m.id IN $ids RETURN m.id, e.name",
                "events",
            ),
            (
                "MATCH (m:Media)-[:ABOUT]->(t:Topic) "
                "WHERE m.id IN $ids RETURN m.id, t.name",
                "topics",
            ),
            (
                "MATCH (m:Media)-[:AT_LOCATION]->(l:LocationNode) "
                "WHERE m.id IN $ids RETURN m.id, l.country, l.region, l.city, l.label, l.lat, l.lon",
                "locations",
            ),
            (
                "MATCH (m:Media)-[:AT_PLACE]->(p:PlaceNode) "
                "WHERE m.id IN $ids RETURN m.id, p.lat, p.lon",
                "places",
            ),
        )
        for offset in range(0, len(ids), size):
            batch = ids[offset:offset + size]
            for query, key in queries:
                with _GRAPH_WRITE_LOCK, self._lock:
                    result = self._execute(query, {"ids": batch})
                    while result.has_next():
                        row = result.get_next()
                        if not row or row[0] is None:
                            continue
                        media_id = str(row[0])
                        target = context.get(media_id)
                        if target is None:
                            continue
                        if key == "locations":
                            item = {
                                "country": str(row[1] or ""),
                                "region": str(row[2] or ""),
                                "city": str(row[3] or ""),
                                "label": str(row[4] or ""),
                                "lat": row[5],
                                "lon": row[6],
                            }
                            if item not in target[key]:
                                target[key].append(item)
                        elif key == "places":
                            item = {"lat": row[1], "lon": row[2]}
                            if item not in target[key]:
                                target[key].append(item)
                        else:
                            value = str(row[1] or "").strip()
                            if value and value not in target[key]:
                                target[key].append(value)
        return context

    @_serialized_graph_write
    def add_group_link(self, media_id, group_id, group_name):
        if not self.conn:
            return
        gid = str(group_id)
        mid = str(media_id)
        self._execute(
            "MERGE (g:GroupNode {id:$id}) SET g.name=$name",
            {"id": gid, "name": str(group_name or "")},
        )
        self._execute(
            "MATCH (m:Media {id:$media_id}), (g:GroupNode {id:$group_id}) MERGE (m)-[:IN_GROUP]->(g)",
            {"media_id": mid, "group_id": gid},
        )

    @_serialized_graph_write
    def add_audio_context(self, media_id, *, artist="", genre="", mood=""):
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        mid = str(media_id)
        for relation in ("BY_ARTIST", "HAS_GENRE", "HAS_MOOD"):
            self._execute(f"MATCH (m:Media {{id:$id}})-[r:{relation}]->() DELETE r", {"id": mid})
        for value, node, relation in (
            (artist, "ArtistNode", "BY_ARTIST"),
            (genre, "GenreNode", "HAS_GENRE"),
            (mood, "MoodNode", "HAS_MOOD"),
        ):
            label = str(value or "").strip()[:255]
            if not label:
                continue
            self._execute(f"MERGE (n:{node} {{name:$name}})", {"name": label})
            self._execute(
                f"MATCH (m:Media {{id:$id}}), (n:{node} {{name:$name}}) MERGE (m)-[:{relation}]->(n)",
                {"id": mid, "name": label},
            )

    @_serialized_graph_write
    def add_multimodal_context(self, media_id, *, people=None, location=None, folder=None,
                               groups=None, media_type="", transcript_segments=None):
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        mid = str(media_id)
        for supplied, relation in (
            (people is not None, "APPEARS_IN"),
            (location is not None, "AT_LOCATION"),
            (folder is not None, "IN_FOLDER"),
            (groups is not None, "IN_AI_GROUP"),
            (bool(media_type), "OF_TYPE"),
            (transcript_segments is not None, "HAS_TRANSCRIPT"),
        ):
            if supplied:
                self._execute(f"MATCH (m:Media {{id:$id}})-[r:{relation}]->() DELETE r", {"id": mid})

        for person in people or []:
            pid = str(person.get("id") or "").strip()
            name = str(person.get("name") or "").strip()
            if not pid or not name:
                continue
            self._execute(
                "MERGE (p:PersonNode {id:$id}) SET p.name=$name",
                {"id": pid, "name": name[:255]},
            )
            self._execute(
                "MATCH (m:Media {id:$media_id}), (p:PersonNode {id:$person_id}) MERGE (m)-[:APPEARS_IN]->(p)",
                {"media_id": mid, "person_id": pid},
            )

        location_data = location or {}
        lat = location_data.get("lat")
        lon = location_data.get("lon")
        try:
            lat_value = float(lat) if lat is not None else None
            lon_value = float(lon) if lon is not None else None
        except (TypeError, ValueError):
            lat_value = lon_value = None
        location_key = str(
            location_data.get("label") or location_data.get("city") or location_data.get("region")
            or location_data.get("country")
            or (f"{lat_value:.3f},{lon_value:.3f}" if lat_value is not None and lon_value is not None else "")
        ).strip()
        if location is not None and location_key:
            self._execute(
                "MERGE (l:LocationNode {id:$id}) "
                "SET l.country=$country, l.region=$region, l.city=$city, l.label=$label, l.lat=$lat, l.lon=$lon",
                {
                    "id": location_key,
                    "country": str(location_data.get("country") or ""),
                    "region": str(location_data.get("region") or ""),
                    "city": str(location_data.get("city") or ""),
                    "label": str(location_data.get("label") or location_key),
                    "lat": lat_value,
                    "lon": lon_value,
                },
            )
            self._execute(
                "MATCH (m:Media {id:$media_id}), (l:LocationNode {id:$location_id}) MERGE (m)-[:AT_LOCATION]->(l)",
                {"media_id": mid, "location_id": location_key},
            )

        if folder is not None and folder.get("path"):
            folder_path = str(folder["path"])
            folder_name = str(folder.get("name") or Path(folder_path).name)
            self._execute(
                "MERGE (f:FolderNode {path:$path}) SET f.name=$name",
                {"path": folder_path, "name": folder_name},
            )
            self._execute(
                "MATCH (m:Media {id:$media_id}), (f:FolderNode {path:$path}) MERGE (m)-[:IN_FOLDER]->(f)",
                {"media_id": mid, "path": folder_path},
            )

        for group in groups or []:
            if group.get("kind") and group.get("kind") != "semantic":
                continue
            gid = str(group.get("id") or "").strip()
            name = str(group.get("name") or "").strip()
            if not gid or not name:
                continue
            self._execute(
                "MERGE (g:AIGroupNode {id:$id}) SET g.name=$name",
                {"id": gid, "name": name},
            )
            self._execute(
                "MATCH (m:Media {id:$media_id}), (g:AIGroupNode {id:$group_id}) MERGE (m)-[:IN_AI_GROUP]->(g)",
                {"media_id": mid, "group_id": gid},
            )

        if media_type:
            kind = str(media_type).strip()[:80]
            self._execute("MERGE (t:MediaTypeNode {name:$name})", {"name": kind})
            self._execute(
                "MATCH (m:Media {id:$media_id}), (t:MediaTypeNode {name:$name}) MERGE (m)-[:OF_TYPE]->(t)",
                {"media_id": mid, "name": kind},
            )

        for segment in transcript_segments or []:
            sid = str(segment.get("id") or "").strip()
            if not sid:
                continue
            start_seconds = float(segment.get("start_seconds") or 0)
            end_seconds = max(start_seconds, float(segment.get("end_seconds") or start_seconds))
            self._execute(
                "MERGE (s:TranscriptSegmentNode {id:$id}) "
                "SET s.start_seconds=$start_sec, s.end_seconds=$end_sec, s.text=$text, s.speaker=$speaker",
                {
                    "id": sid,
                    "start_sec": start_seconds,
                    "end_sec": end_seconds,
                    "text": str(segment.get("text") or ""),
                    "speaker": str(segment.get("speaker") or ""),
                },
            )
            self._execute(
                "MATCH (m:Media {id:$media_id}), (s:TranscriptSegmentNode {id:$segment_id}) MERGE (m)-[:HAS_TRANSCRIPT]->(s)",
                {"media_id": mid, "segment_id": sid},
            )

    def search_media_by_entities(self, *, person_ids=None, group_ids=None,
                                 location_names=None, folder_names=None, limit=500):
        """Return media matching every supplied entity family."""
        if not self.conn:
            return []
        clauses = ["MATCH (m:Media)"]
        filters = []
        parameters = {}
        if person_ids:
            clauses.append("MATCH (m)-[:APPEARS_IN]->(p:PersonNode)")
            filters.append("p.id IN $person_ids")
            parameters["person_ids"] = [str(value) for value in person_ids]
        if group_ids:
            clauses.append("MATCH (m)-[:IN_AI_GROUP]->(g:AIGroupNode)")
            filters.append("g.id IN $group_ids")
            parameters["group_ids"] = [str(value) for value in group_ids]
        if location_names:
            clauses.append("MATCH (m)-[:AT_LOCATION]->(l:LocationNode)")
            filters.append("(l.country IN $location_names OR l.region IN $location_names OR l.city IN $location_names OR l.label IN $location_names)")
            parameters["location_names"] = [str(value) for value in location_names]
        if folder_names:
            clauses.append("MATCH (m)-[:IN_FOLDER]->(f:FolderNode)")
            filters.append("f.name IN $folder_names")
            parameters["folder_names"] = [str(value) for value in folder_names]
        if len(clauses) == 1:
            return []
        query = " ".join(clauses)
        if filters:
            query += " WHERE " + " AND ".join(filters)
        query += " RETURN DISTINCT m.id LIMIT $limit"
        parameters["limit"] = max(1, min(2000, int(limit)))
        try:
            result = self._execute(query, parameters)
            ids = []
            while result.has_next():
                row = result.get_next()
                if row and str(row[0]).isdigit():
                    ids.append(int(row[0]))
            return ids
        except Exception as exc:
            self.error = str(exc)
            logger.exception("Kùzu entity search failed")
            return []

    @_serialized_graph_write
    def rename_person(self, profile_id, name, media_ids=None):
        if not self.conn:
            return
        pid = str(profile_id)
        self._execute("MERGE (p:PersonNode {id:$id}) SET p.name=$name", {"id": pid, "name": str(name or "")})
        for media_id in sorted({str(value) for value in (media_ids or [])}):
            self._execute(
                "MATCH (m:Media {id:$media_id}), (p:PersonNode {id:$person_id}) MERGE (m)-[:APPEARS_IN]->(p)",
                {"media_id": media_id, "person_id": pid},
            )

    def related_media(self, media_ids, limit=120):
        """Expand seed media through shared topics/catalogs/events/groups using bound IDs."""
        if not self.conn or not media_ids:
            return []
        related = set()
        patterns = (
            "(m:Media)-[:ABOUT]->(x:Topic)<-[:ABOUT]-(other:Media)",
            "(m:Media)-[:IN_CATALOG]->(x:CatalogNode)<-[:IN_CATALOG]-(other:Media)",
            "(m:Media)-[:IN_EVENT]->(x:EventNode)<-[:IN_EVENT]-(other:Media)",
            "(m:Media)-[:IN_GROUP]->(x:GroupNode)<-[:IN_GROUP]-(other:Media)",
            "(m:Media)-[:TAKEN_ON]->(x:DateNode)<-[:TAKEN_ON]-(other:Media)",
            "(m:Media)-[:AT_PLACE]->(x:PlaceNode)<-[:AT_PLACE]-(other:Media)",
            "(m:Media)-[:DEPICTS]->(x:ObjectNode)<-[:DEPICTS]-(other:Media)",
        )
        for media_id in list(media_ids)[:20]:
            mid = str(media_id)
            for pattern in patterns:
                result = self._execute(
                    f"MATCH {pattern} WHERE m.id=$id AND other.id <> $id RETURN DISTINCT other.id LIMIT 40",
                    {"id": mid},
                )
                while result.has_next():
                    row = result.get_next()
                    if row and str(row[0]).isdigit():
                        related.add(int(row[0]))
                    if len(related) >= max(1, int(limit)):
                        return list(related)[:limit]
        return list(related)[:max(1, int(limit))]

    @_serialized_graph_write
    def delete_media(self, media_id):
        if not self.conn:
            return
        mid = str(media_id)
        with self.transaction():
            for relation in (
                "ABOUT", "IN_CATALOG", "IN_EVENT", "IN_GROUP", "TAKEN_ON", "AT_PLACE", "DEPICTS",
                "APPEARS_IN", "AT_LOCATION", "IN_FOLDER", "IN_AI_GROUP", "OF_TYPE",
                "BY_ARTIST", "HAS_GENRE", "HAS_MOOD", "HAS_TRANSCRIPT",
            ):
                self._execute(f"MATCH (m:Media {{id:$id}})-[r:{relation}]->() DELETE r", {"id": mid})
            self._execute("MATCH ()-[r:CONTAINS_MEDIA]->(m:Media {id:$id}) DELETE r", {"id": mid})
            self._execute("MATCH (m:Media {id:$id}) DELETE m", {"id": mid})

    @_serialized_graph_write(transactional=False)
    def delete_media_batch(self, media_ids, batch_size=400):
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        ids = sorted({str(value) for value in (media_ids or []) if str(value or "").strip()})
        deleted = 0
        size = max(1, min(1000, int(batch_size)))
        for start_index in range(0, len(ids), size):
            batch = ids[start_index:start_index + size]
            with self.transaction():
                for relation in (
                    "ABOUT", "IN_CATALOG", "IN_EVENT", "IN_GROUP", "TAKEN_ON", "AT_PLACE", "DEPICTS",
                    "APPEARS_IN", "AT_LOCATION", "IN_FOLDER", "IN_AI_GROUP", "OF_TYPE",
                    "BY_ARTIST", "HAS_GENRE", "HAS_MOOD", "HAS_TRANSCRIPT",
                ):
                    self._execute(
                        f"MATCH (m:Media)-[r:{relation}]->() WHERE m.id IN $ids DELETE r",
                        {"ids": batch},
                    )
                self._execute("MATCH ()-[r:CONTAINS_MEDIA]->(m:Media) WHERE m.id IN $ids DELETE r", {"ids": batch})
                self._execute("MATCH (m:Media) WHERE m.id IN $ids DELETE m", {"ids": batch})
            deleted += len(batch)
        return deleted

    @_serialized_graph_write
    def remove_group_link(self, media_id, group_id):
        if not self.conn:
            return
        self._execute(
            "MATCH (m:Media {id:$media_id})-[r:IN_GROUP]->(g:GroupNode {id:$group_id}) DELETE r",
            {"media_id": str(media_id), "group_id": str(group_id)},
        )

    @_serialized_graph_write
    def rename_group(self, group_id, group_name):
        if not self.conn:
            return
        parameters = {"id": str(group_id), "name": str(group_name or "")}
        self._execute("MATCH (g:GroupNode {id:$id}) SET g.name=$name", parameters)
        self._execute("MATCH (g:AIGroupNode {id:$id}) SET g.name=$name", parameters)
        self._execute("MATCH (g:AlbumNode {id:$id}) SET g.name=$name", parameters)

    def _delete_media_node_edges_batched(
        self,
        relation,
        node_label,
        node_ids,
        *,
        media_ids=None,
        batch_size=500,
    ):
        """Delete selected media-to-node edges using at most 500 pairs per transaction."""
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        clean_node_ids = sorted({
            str(value) for value in (node_ids or []) if str(value or "").strip()
        })
        if not clean_node_ids:
            return 0
        clean_media_ids = None if media_ids is None else sorted({
            str(value) for value in (media_ids or []) if str(value or "").strip()
        })
        if clean_media_ids is not None and not clean_media_ids:
            return 0

        size = max(1, min(500, int(batch_size or 500)))
        node_batches = (
            clean_node_ids[offset:offset + size]
            for offset in range(0, len(clean_node_ids), size)
        )
        deleted = 0
        for node_batch in node_batches:
            media_batches = (
                [None] if clean_media_ids is None else
                (
                    clean_media_ids[offset:offset + size]
                    for offset in range(0, len(clean_media_ids), size)
                )
            )
            for media_batch in media_batches:
                filters = ["n.id IN $node_ids"]
                parameters = {"node_ids": node_batch}
                if media_batch is not None:
                    filters.append("m.id IN $media_ids")
                    parameters["media_ids"] = media_batch
                where_clause = " AND ".join(filters)
                while True:
                    query = (
                        f"MATCH (m:Media)-[:{relation}]->(n:{node_label}) "
                        f"WHERE {where_clause} RETURN m.id, n.id LIMIT {size}"
                    )
                    with _GRAPH_WRITE_LOCK, self._lock:
                        result = self._execute(query, parameters)
                        edge_pairs = []
                        while result.has_next():
                            row = result.get_next()
                            if row and row[0] is not None and row[1] is not None:
                                edge_pairs.append({
                                    "media_id": str(row[0]),
                                    "node_id": str(row[1]),
                                })
                    if not edge_pairs:
                        break
                    with self.transaction():
                        self._execute(
                            f"UNWIND $items AS item "
                            f"MATCH (m:Media {{id:item.media_id}})-[r:{relation}]->"
                            f"(n:{node_label} {{id:item.node_id}}) DELETE r",
                            {"items": edge_pairs},
                        )
                    deleted += len(edge_pairs)
        return deleted

    def sync_album_links_batch(self, album_id, album_name, media_ids, *, batch_size=500):
        """Idempotently upsert at most 500 album membership edges per Kùzu transaction."""
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        album_id = str(album_id)
        clean_ids = sorted({str(value) for value in (media_ids or []) if str(value or "").strip()})
        # Two relationship writes are emitted per media item (explicit album
        # edge + compatibility group edge), so 250 media IDs cap each txn at
        # 500 relationship records.
        size = max(1, min(250, int(batch_size or 250)))
        written = 0
        for offset in range(0, len(clean_ids), size):
            batch = clean_ids[offset:offset + size]
            with self.transaction():
                self._execute(
                    "MERGE (a:AlbumNode {id:$id}) SET a.name=$name",
                    {"id": album_id, "name": str(album_name or "")},
                )
                self._execute(
                    "MERGE (g:GroupNode {id:$id}) SET g.name=$name",
                    {"id": album_id, "name": str(album_name or "")},
                )
                for media_id in batch:
                    self._execute(
                        "MATCH (m:Media {id:$media_id}), (a:AlbumNode {id:$album_id}) "
                        "MERGE (m)-[:BELONGS_TO_ALBUM]->(a)",
                        {"media_id": media_id, "album_id": album_id},
                    )
                    self._execute(
                        "MATCH (m:Media {id:$media_id}), (g:GroupNode {id:$group_id}) "
                        "MERGE (m)-[:IN_GROUP]->(g)",
                        {"media_id": media_id, "group_id": album_id},
                    )
            written += len(batch)
        return written

    @_serialized_graph_write(transactional=False)
    def remove_album_links_batch(self, media_ids, album_ids, *, batch_size=500):
        """Remove selected AI-album edges in batches of no more than 500 relationships."""
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        clean_ids = sorted({str(value) for value in (media_ids or []) if str(value or "").strip()})
        clean_albums = sorted({str(value) for value in (album_ids or []) if str(value or "").strip()})
        if not clean_ids or not clean_albums:
            return 0
        deleted = self._delete_media_node_edges_batched(
            "BELONGS_TO_ALBUM",
            "AlbumNode",
            clean_albums,
            media_ids=clean_ids,
            batch_size=batch_size,
        )
        deleted += self._delete_media_node_edges_batched(
            "IN_GROUP",
            "GroupNode",
            clean_albums,
            media_ids=clean_ids,
            batch_size=batch_size,
        )
        return deleted

    @_serialized_graph_write
    def delete_album_nodes(self, album_ids):
        if not self.conn:
            return
        ids = sorted({str(value) for value in (album_ids or []) if str(value or "").strip()})
        if not ids:
            return
        with self.transaction():
            self._execute("MATCH (a:AlbumNode) WHERE a.id IN $ids DELETE a", {"ids": ids})

    @_serialized_graph_write(transactional=False)
    def delete_group_links_batch(self, group_ids, *, batch_size=500):
        """Remove obsolete album edges in bounded pair batches, then delete album nodes."""
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        ids = sorted({str(value) for value in (group_ids or []) if str(value or "").strip()})
        if not ids:
            return 0
        size = max(1, min(500, int(batch_size or 500)))
        self._delete_media_node_edges_batched(
            "IN_GROUP",
            "GroupNode",
            ids,
            batch_size=size,
        )
        self._delete_media_node_edges_batched(
            "BELONGS_TO_ALBUM",
            "AlbumNode",
            ids,
            batch_size=size,
        )
        for offset in range(0, len(ids), size):
            batch = ids[offset:offset + size]
            with self.transaction():
                self._execute("MATCH (g:GroupNode) WHERE g.id IN $ids DELETE g", {"ids": batch})
                self._execute("MATCH (a:AlbumNode) WHERE a.id IN $ids DELETE a", {"ids": batch})
        return len(ids)

    @_serialized_graph_write
    def delete_group_links(self, group_id):
        if not self.conn:
            return
        gid = str(group_id)
        with self.transaction():
            self._execute("MATCH (m:Media)-[r:IN_GROUP]->(g:GroupNode {id:$id}) DELETE r", {"id": gid})
            self._execute("MATCH (g:GroupNode {id:$id}) DELETE g", {"id": gid})
            self._execute("MATCH (m:Media)-[r:BELONGS_TO_ALBUM]->(a:AlbumNode {id:$id}) DELETE r", {"id": gid})
            self._execute("MATCH (a:AlbumNode {id:$id}) DELETE a", {"id": gid})

    @_serialized_graph_write
    def clear_ai_clusters(self):
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        with self.transaction():
            self._execute("MATCH (a:AICluster)-[r:CONTAINS_CLUSTER]->(b:AICluster) DELETE r")
            self._execute("MATCH (a:AICluster)-[r:CONTAINS_MEDIA]->(m:Media) DELETE r")
            self._execute("MATCH (n:AICluster) DELETE n")

    @_serialized_graph_write
    def clear_ai_clusters_for_roots(self, root_ids):
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        roots = {str(value) for value in (root_ids or []) if str(value or "").strip()}
        if not roots:
            return 0
        result = self._execute("MATCH (g:AICluster) RETURN g.id, g.parent_id")
        parent_by_id = {}
        while result.has_next():
            row = result.get_next()
            if row and row[0] is not None:
                parent_by_id[str(row[0])] = str(row[1] or "")
        selected = set(roots)
        changed = True
        while changed:
            changed = False
            for cluster_id, parent_id in parent_by_id.items():
                if cluster_id not in selected and parent_id in selected:
                    selected.add(cluster_id)
                    changed = True
        ids = sorted(selected)
        with self.transaction():
            for start_index in range(0, len(ids), 400):
                batch = ids[start_index:start_index + 400]
                self._execute(
                    "MATCH (g:AICluster)-[r:CONTAINS_CLUSTER]->(child:AICluster) "
                    "WHERE g.id IN $ids OR child.id IN $ids DELETE r",
                    {"ids": batch},
                )
                self._execute(
                    "MATCH (g:AICluster)-[r:CONTAINS_MEDIA]->(m:Media) WHERE g.id IN $ids DELETE r",
                    {"ids": batch},
                )
                self._execute("MATCH (g:AICluster) WHERE g.id IN $ids DELETE g", {"ids": batch})
        return len(ids)

    @_serialized_graph_write
    def clear_ai_clusters_for_catalog_paths(self, catalog_paths):
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        paths = sorted({str(value) for value in (catalog_paths or []) if str(value or "").strip()})
        if not paths:
            return 0
        result = self._execute(
            "MATCH (g:AICluster) WHERE g.level=0 AND g.catalog_path IN $paths RETURN g.id",
            {"paths": paths},
        )
        roots = []
        while result.has_next():
            row = result.get_next()
            if row and row[0] is not None:
                roots.append(str(row[0]))
        return self.clear_ai_clusters_for_roots(roots)

    @_serialized_graph_write
    def upsert_ai_cluster(self, cluster_id, name, summary="", level=1, parent_id="", catalog_path=""):
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        cid, parent = str(cluster_id), str(parent_id or "")
        self._execute(
            "MERGE (g:AICluster {id:$id}) "
            "SET g.name=$name, g.summary=$summary, g.level=$level, g.parent_id=$parent_id, g.catalog_path=$catalog_path",
            {
                "id": cid,
                "name": str(name or ""),
                "summary": str(summary or ""),
                "level": int(level),
                "parent_id": parent,
                "catalog_path": str(catalog_path or ""),
            },
        )
        if parent:
            self._execute(
                "MATCH (p:AICluster {id:$parent_id}), (g:AICluster {id:$id}) MERGE (p)-[:CONTAINS_CLUSTER]->(g)",
                {"parent_id": parent, "id": cid},
            )

    @_serialized_graph_write
    def link_ai_media(self, cluster_id, media_id, path="", name="", description="", catalog_path=""):
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        cid, mid = str(cluster_id), str(media_id)
        catalog = str(catalog_path or "")
        with self.transaction():
            self._execute(
                "MERGE (m:Media {id:$id}) SET m.path=$path, m.name=$name, m.description=$description",
                {"id": mid, "path": str(path or ""), "name": str(name or ""), "description": str(description or "")},
            )
            self._execute(
                "MATCH (old:AICluster)-[r:CONTAINS_MEDIA]->(m:Media {id:$id}) "
                "WHERE old.catalog_path=$catalog_path DELETE r",
                {"id": mid, "catalog_path": catalog},
            )
            self._execute(
                "MATCH (g:AICluster {id:$cluster_id}), (m:Media {id:$media_id}) MERGE (g)-[:CONTAINS_MEDIA]->(m)",
                {"cluster_id": cid, "media_id": mid},
            )

    @_serialized_graph_write
    def link_ai_media_batch(self, items, catalog_path=""):
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        clean = []
        for item in items or []:
            media_id = str(item.get("media_id") or "")
            cluster_id = str(item.get("cluster_id") or "")
            if not media_id or not cluster_id:
                continue
            def safe_text(value, limit):
                return str(value or "").replace("\r", " ").replace("\n", " ").replace("\t", " ")[:limit]
            clean.append({
                "id": media_id,
                "cluster_id": cluster_id,
                "path": safe_text(item.get("path"), 4096),
                "name": safe_text(item.get("name"), 512),
                "description": safe_text(item.get("description"), 500),
            })
        if not clean:
            return 0
        ids = [item["id"] for item in clean]
        media_items = [
            {"id": item["id"], "path": item["path"], "name": item["name"], "description": item["description"]}
            for item in clean
        ]
        edge_items = [{"media_id": item["id"], "cluster_id": item["cluster_id"]} for item in clean]
        with self.transaction():
            self._execute(
                "UNWIND $items AS item MERGE (m:Media {id:item.id}) "
                "SET m.path=item.path, m.name=item.name, m.description=item.description",
                {"items": media_items},
            )
            self._execute(
                "MATCH (old:AICluster)-[r:CONTAINS_MEDIA]->(m:Media) "
                "WHERE old.catalog_path=$catalog_path AND m.id IN $ids DELETE r",
                {"catalog_path": str(catalog_path or ""), "ids": ids},
            )
            self._execute(
                "UNWIND $items AS item MATCH (g:AICluster {id:item.cluster_id}), (m:Media {id:item.media_id}) "
                "MERGE (g)-[:CONTAINS_MEDIA]->(m)",
                {"items": edge_items},
            )
        return len(clean)

    def ai_cluster(self, cluster_id):
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        result = self._execute(
            "MATCH (g:AICluster {id:$id}) RETURN g.id, g.name, g.summary, g.level, g.parent_id, g.catalog_path",
            {"id": str(cluster_id)},
        )
        return result.get_next() if result.has_next() else None

    def ai_cluster_children(self, parent_id="", limit=100, offset=0, catalog_paths=None):
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        filters = ["g.parent_id=$parent_id"]
        parameters = {
            "parent_id": str(parent_id or ""),
            "offset": max(0, int(offset)),
            "limit": max(1, min(200, int(limit))),
        }
        if catalog_paths is not None:
            paths = sorted({str(value) for value in catalog_paths if str(value or "").strip()})
            if not paths:
                return []
            filters.append("g.catalog_path IN $catalog_paths")
            parameters["catalog_paths"] = paths
        result = self._execute(
            "MATCH (g:AICluster) WHERE " + " AND ".join(filters) + " "
            "OPTIONAL MATCH (g)-[:CONTAINS_CLUSTER]->(child:AICluster) "
            "WHERE child.catalog_path=g.catalog_path "
            "WITH g, count(DISTINCT child) AS child_groups "
            "OPTIONAL MATCH (g)-[:CONTAINS_MEDIA]->(m:Media) "
            "RETURN g.id, g.name, g.summary, g.level, g.parent_id, g.catalog_path, "
            "child_groups, count(DISTINCT m) "
            "ORDER BY g.name SKIP $offset LIMIT $limit",
            parameters,
        )
        rows = []
        while result.has_next():
            row = result.get_next()
            rows.append({
                "id": row[0], "name": row[1], "summary": row[2],
                "level": int(row[3] or 0), "parent_id": row[4],
                "catalog_path": row[5], "child_groups": int(row[6] or 0),
                "file_count": int(row[7] or 0),
            })
        return rows

    def ai_cluster_child_count(self, parent_id="", catalog_paths=None):
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        filters = ["g.parent_id=$parent_id"]
        parameters = {"parent_id": str(parent_id or "")}
        if catalog_paths is not None:
            paths = sorted({str(value) for value in catalog_paths if str(value or "").strip()})
            if not paths:
                return 0
            filters.append("g.catalog_path IN $catalog_paths")
            parameters["catalog_paths"] = paths
        result = self._execute(
            "MATCH (g:AICluster) WHERE " + " AND ".join(filters) + " RETURN count(g)",
            parameters,
        )
        return int(result.get_next()[0]) if result.has_next() else 0

    def ai_cluster_media(self, cluster_id, limit=48, offset=0):
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        result = self._execute(
            "MATCH (g:AICluster {id:$id})-[:CONTAINS_MEDIA]->(m:Media) "
            "RETURN m.id, m.name, m.path, m.description ORDER BY m.name SKIP $offset LIMIT $limit",
            {"id": str(cluster_id), "offset": max(0, int(offset)), "limit": max(1, min(200, int(limit)))},
        )
        rows = []
        while result.has_next():
            row = result.get_next()
            rows.append({"id": row[0], "name": row[1], "path": row[2], "description": row[3]})
        return rows

    def ai_linked_media_ids(self, catalog_path=None):
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        if catalog_path is None:
            result = self._execute("MATCH (:AICluster)-[:CONTAINS_MEDIA]->(m:Media) RETURN DISTINCT m.id")
        else:
            result = self._execute(
                "MATCH (g:AICluster)-[:CONTAINS_MEDIA]->(m:Media) "
                "WHERE g.catalog_path=$catalog_path RETURN DISTINCT m.id",
                {"catalog_path": str(catalog_path)},
            )
        values = set()
        while result.has_next():
            row = result.get_next()
            if row and row[0] is not None:
                try:
                    values.add(int(row[0]))
                except (TypeError, ValueError):
                    pass
        return values

    def ai_cluster_media_count(self, cluster_id):
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        result = self._execute(
            "MATCH (g:AICluster {id:$id})-[:CONTAINS_MEDIA]->(m:Media) RETURN count(m)",
            {"id": str(cluster_id)},
        )
        return int(result.get_next()[0]) if result.has_next() else 0

    def ai_cluster_count(self, catalog_paths=None):
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        if catalog_paths is None:
            result = self._execute("MATCH (g:AICluster) RETURN count(g)")
        else:
            paths = sorted({str(value) for value in catalog_paths if str(value or "").strip()})
            if not paths:
                return 0
            result = self._execute(
                "MATCH (g:AICluster) WHERE g.catalog_path IN $paths RETURN count(g)",
                {"paths": paths},
            )
        return int(result.get_next()[0]) if result.has_next() else 0

    def ai_media_count(self, catalog_paths=None):
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        if catalog_paths is None:
            result = self._execute("MATCH (:AICluster)-[:CONTAINS_MEDIA]->(m:Media) RETURN count(DISTINCT m)")
        else:
            paths = sorted({str(value) for value in catalog_paths if str(value or "").strip()})
            if not paths:
                return 0
            result = self._execute(
                "MATCH (g:AICluster)-[:CONTAINS_MEDIA]->(m:Media) "
                "WHERE g.catalog_path IN $paths RETURN count(DISTINCT m)",
                {"paths": paths},
            )
        return int(result.get_next()[0]) if result.has_next() else 0

    @_serialized_graph_write
    def clear_legacy_flat_graph(self, batch_size=400):
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        legacy_relations = (
            ("ABOUT", "Topic"), ("IN_CATALOG", "CatalogNode"), ("IN_EVENT", "EventNode"),
            ("IN_GROUP", "GroupNode"), ("TAKEN_ON", "DateNode"), ("AT_PLACE", "PlaceNode"),
            ("DEPICTS", "ObjectNode"),
        )
        legacy_nodes = ("Topic", "CatalogNode", "EventNode", "GroupNode", "DateNode", "PlaceNode", "ObjectNode")
        with self.transaction():
            for relation, target_label in legacy_relations:
                self._execute(f"MATCH (m:Media)-[r:{relation}]->(n:{target_label}) DELETE r")
            removed_nodes = {}
            for label in legacy_nodes:
                before = int(self._scalar(f"MATCH (n:{label}) RETURN count(n)") or 0)
                self._execute(f"MATCH (n:{label}) DELETE n")
                removed_nodes[label] = before
            protected_result = self._execute(
                "MATCH (:AICluster)-[:CONTAINS_MEDIA]->(m:Media) RETURN DISTINCT m.id"
            )
            protected = set()
            while protected_result.has_next():
                row = protected_result.get_next()
                if row and row[0] is not None:
                    protected.add(str(row[0]))
            media_result = self._execute("MATCH (m:Media) RETURN m.id")
            old_media = []
            while media_result.has_next():
                row = media_result.get_next()
                if row and row[0] is not None and str(row[0]) not in protected:
                    old_media.append(str(row[0]))
            size = max(1, min(1000, int(batch_size)))
            for start_index in range(0, len(old_media), size):
                batch = old_media[start_index:start_index + size]
                self._execute("MATCH (m:Media) WHERE m.id IN $ids DELETE m", {"ids": batch})
        after = self.overview()
        return {
            "removed_legacy_nodes": sum(removed_nodes.values()) + len(old_media),
            "removed_media_nodes": len(old_media),
            "preserved_ai_media_nodes": len(protected),
            "removed_by_label": removed_nodes,
            "remaining_ai_clusters": int(after.get("ai_cluster_nodes", 0)),
        }

    @_serialized_graph_write(transactional=False)
    def prune_orphaned(self, valid_media_ids, valid_catalog_paths=()):
        """Remove graph data for deleted media and catalog paths using bound lists."""
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        valid = {str(value) for value in valid_media_ids}
        result = self._execute("MATCH (m:Media) RETURN m.id")
        stale = []
        while result.has_next():
            row = result.get_next()
            if row and str(row[0]) not in valid:
                stale.append(str(row[0]))
        batch_size = 400
        for start_index in range(0, len(stale), batch_size):
            batch = stale[start_index:start_index + batch_size]
            with self.transaction():
                for relation in (
                    "ABOUT", "IN_CATALOG", "IN_EVENT", "IN_GROUP", "TAKEN_ON", "AT_PLACE", "DEPICTS",
                    "APPEARS_IN", "AT_LOCATION", "IN_FOLDER", "IN_AI_GROUP", "OF_TYPE",
                    "BY_ARTIST", "HAS_GENRE", "HAS_MOOD", "HAS_TRANSCRIPT",
                ):
                    self._execute(
                        f"MATCH (m:Media)-[r:{relation}]->() WHERE m.id IN $ids DELETE r",
                        {"ids": batch},
                    )
                self._execute("MATCH ()-[r:CONTAINS_MEDIA]->(m:Media) WHERE m.id IN $ids DELETE r", {"ids": batch})
                self._execute("MATCH (m:Media) WHERE m.id IN $ids DELETE m", {"ids": batch})

        valid_paths = {str(value).casefold() for value in valid_catalog_paths}
        result = self._execute("MATCH (c:CatalogNode) RETURN c.path")
        catalogs = []
        while result.has_next():
            row = result.get_next()
            if row and row[0] is not None:
                catalogs.append(str(row[0]))
        stale_catalogs = [path for path in catalogs if path.casefold() not in valid_paths]
        removed_catalogs = 0
        for start_index in range(0, len(stale_catalogs), batch_size):
            batch = stale_catalogs[start_index:start_index + batch_size]
            self._execute(
                "MATCH (m:Media)-[r:IN_CATALOG]->(c:CatalogNode) WHERE c.path IN $paths DELETE r",
                {"paths": batch},
            )
            self._execute("MATCH (c:CatalogNode) WHERE c.path IN $paths DELETE c", {"paths": batch})
            removed_catalogs += len(batch)

        result = self._execute("MATCH (g:AICluster) RETURN g.id, g.catalog_path")
        stale_clusters = []
        while result.has_next():
            row = result.get_next()
            if row:
                cluster_path = str(row[1] or "").casefold()
                if cluster_path not in valid_paths:
                    stale_clusters.append(str(row[0]))
        for start_index in range(0, len(stale_clusters), batch_size):
            batch = stale_clusters[start_index:start_index + batch_size]
            with self.transaction():
                self._execute(
                    "MATCH (g:AICluster)-[r:CONTAINS_MEDIA]->() WHERE g.id IN $ids DELETE r",
                    {"ids": batch},
                )
                self._execute(
                    "MATCH (g:AICluster)-[r:CONTAINS_CLUSTER]->() WHERE g.id IN $ids DELETE r",
                    {"ids": batch},
                )
                self._execute(
                    "MATCH ()-[r:CONTAINS_CLUSTER]->(g:AICluster) WHERE g.id IN $ids DELETE r",
                    {"ids": batch},
                )
                self._execute("MATCH (g:AICluster) WHERE g.id IN $ids DELETE g", {"ids": batch})

        orphan_specs = (
            ("Topic", "ABOUT"), ("EventNode", "IN_EVENT"), ("GroupNode", "IN_GROUP"),
            ("DateNode", "TAKEN_ON"), ("PlaceNode", "AT_PLACE"), ("ObjectNode", "DEPICTS"),
            ("PersonNode", "APPEARS_IN"), ("LocationNode", "AT_LOCATION"),
            ("FolderNode", "IN_FOLDER"), ("AIGroupNode", "IN_AI_GROUP"),
            ("MediaTypeNode", "OF_TYPE"), ("ArtistNode", "BY_ARTIST"),
            ("GenreNode", "HAS_GENRE"), ("MoodNode", "HAS_MOOD"),
            ("TranscriptSegmentNode", "HAS_TRANSCRIPT"),
        )
        removed_other = 0
        with self.transaction():
            for label, relation in orphan_specs:
                count_before = int(self._scalar(f"MATCH (n:{label}) RETURN count(n)") or 0)
                self._execute(
                    f"MATCH (n:{label}) OPTIONAL MATCH (m:Media)-[:{relation}]->(n) "
                    "WITH n, count(m) AS linked WHERE linked=0 DELETE n"
                )
                count_after = int(self._scalar(f"MATCH (n:{label}) RETURN count(n)") or 0)
                removed_other += max(0, count_before - count_after)
        return {
            "removed_media": len(stale),
            "removed_catalogs": removed_catalogs,
            "removed_ai_clusters": len(stale_clusters),
            "removed_orphan_nodes": removed_other,
        }

    def overview(self):
        base = {
            "database_path": self.database_path,
            "warning": self.warning,
            "nodes": [],
            "edges": [],
        }
        if not self.conn:
            return {"available": False, "error": self.error, **base}
        try:
            media = int(self._scalar("MATCH (m:Media) RETURN count(m)") or 0)
            topics = int(self._scalar("MATCH (t:Topic) RETURN count(t)") or 0)
            catalogs = int(self._scalar("MATCH (c:CatalogNode) RETURN count(c)") or 0)
            groups = int(self._scalar("MATCH (g:GroupNode) RETURN count(g)") or 0)
            dates = int(self._scalar("MATCH (d:DateNode) RETURN count(d)") or 0)
            places = int(self._scalar("MATCH (p:PlaceNode) RETURN count(p)") or 0)
            objects = int(self._scalar("MATCH (o:ObjectNode) RETURN count(o)") or 0)
            ai_clusters = int(self._scalar("MATCH (g:AICluster) RETURN count(g)") or 0)
            return {
                "available": True,
                "media_nodes": media,
                "topic_nodes": topics,
                "catalog_nodes": catalogs,
                "group_nodes": groups,
                "date_nodes": dates,
                "place_nodes": places,
                "object_nodes": objects,
                "ai_cluster_nodes": ai_clusters,
                **base,
            }
        except Exception as exc:
            self.error = str(exc)
            logger.exception("Kùzu overview failed")
            return {"available": False, "error": str(exc), **base}

