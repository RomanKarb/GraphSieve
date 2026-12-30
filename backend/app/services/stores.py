# SPDX-License-Identifier: GPL-3.0-only
from pathlib import Path
import hashlib
import logging
import threading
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

    def search(self, vector: list[float], limit=40, query_filter=None):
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
            if query_filter is None:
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

    def search_visual(self, vector: list[float], limit=40):
        if not self.client or not vector:
            return []
        name = self.visual_collection_name
        self.flush(name)
        with self._lock:
            if not self.client.collection_exists(name):
                return []
            return self.client.query_points(name, query=vector, limit=limit).points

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


class GraphStore:
    def __init__(self):
        self.db = None
        self.conn = None
        self.error = ''
        self.warning = ''
        self.database_path = ''
        self._lock = threading.RLock()

    @contextmanager
    def transaction(self):
        """Group graph node/edge updates into one atomic Kùzu transaction."""
        if not self.conn:
            raise RuntimeError("Kùzu is not connected")
        with self._lock:
            self.conn.execute("BEGIN TRANSACTION")
            try:
                yield
                self.conn.execute("COMMIT")
            except Exception:
                try:
                    self.conn.execute("ROLLBACK")
                except Exception:
                    logger.exception("Kùzu transaction rollback failed")
                raise

    @staticmethod
    def _prepare_database_path(graph_path: Path) -> tuple[Path, str]:
        """
        Kuzu <=0.10 used a directory database; Kuzu >=0.11 uses one file.
        Safely remove only an empty stale directory. Preserve any non-empty
        legacy directory and open a sibling .kuzu file instead.
        """
        graph_path = Path(graph_path)
        if not graph_path.exists() or not graph_path.is_dir():
            return graph_path, ''

        try:
            # Path.rmdir() succeeds only if the directory is empty. Never
            # recursively delete it: it may contain a real pre-0.11 database.
            graph_path.rmdir()
            return graph_path, ''
        except OSError:
            try:
                has_legacy_entries = next(graph_path.iterdir(), None) is not None
            except OSError:
                has_legacy_entries = True

            candidate = graph_path.with_name(graph_path.name + '.kuzu')
            version = 1
            while candidate.exists() and candidate.is_dir():
                candidate = graph_path.with_name(f'{graph_path.name}.v{version}.kuzu')
                version += 1

            if has_legacy_entries:
                reason = 'Найдена непустая папка старой базы Kuzu'
            else:
                reason = 'Не удалось безопасно заменить папку по старому пути Kuzu'
            warning = (
                f'{reason}: {graph_path}. Она сохранена без изменений. '
                f'Для текущей версии используется файл {candidate}. '
                'Данные старой папки не удалены и не импортированы автоматически. '
                'При необходимости перестройте граф знаний из каталога SQLite.'
            )
            return candidate, warning

    def connect(self):
        try:
            if self.conn is not None:
                return True
            self.error = ''
            self.warning = ''
            self.database_path = ''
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
            ]
            for statement in statements: self.conn.execute(statement)
            self.error = ''; return True
        except Exception as exc:
            self.db = None
            self.conn = None
            self.error = str(exc)
            return False
    @staticmethod
    def _esc(value):
        text = str(value or '').replace("\r", " ").replace("\n", " ").replace("\t", " ")
        return text.replace("'", "''").replace('\\', '\\\\')
    def add_media(self, media_id, path, name, description, catalog_name, catalog_path, tags, event_id=None, event_name='', event_date='', objects=None, taken_at='', gps_lat=None, gps_lon=None):
        if not self.conn: return
        mid, p, n, d = map(self._esc, (media_id, path, name, description))
        cn, cp = map(self._esc, (catalog_name, catalog_path))
        self.conn.execute(f"MERGE (m:Media {{id:'{mid}'}}) SET m.path='{p}', m.name='{n}', m.description='{d}'")
        # Re-analysis replaces stale derived links while preserving the node itself.
        for relation in ('ABOUT','IN_CATALOG','IN_EVENT','IN_GROUP','TAKEN_ON','AT_PLACE','DEPICTS',
                         'APPEARS_IN','AT_LOCATION','IN_FOLDER','IN_AI_GROUP','OF_TYPE',
                         'BY_ARTIST','HAS_GENRE','HAS_MOOD','HAS_TRANSCRIPT'):
            try: self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}})-[r:{relation}]->() DELETE r")
            except Exception: pass
        self.conn.execute(f"MERGE (c:CatalogNode {{path:'{cp}'}}) SET c.name='{cn}'")
        self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}}), (c:CatalogNode {{path:'{cp}'}}) MERGE (m)-[:IN_CATALOG]->(c)")
        for tag in (tags or [])[:30]:
            t = self._esc(tag)
            self.conn.execute(f"MERGE (t:Topic {{name:'{t}'}})")
            self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}}), (t:Topic {{name:'{t}'}}) MERGE (m)-[:ABOUT]->(t)")
        for item in (objects or [])[:30]:
            obj = self._esc(item)
            if not obj: continue
            self.conn.execute(f"MERGE (o:ObjectNode {{name:'{obj}'}})")
            self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}}), (o:ObjectNode {{name:'{obj}'}}) MERGE (m)-[:DEPICTS]->(o)")
        if taken_at:
            day = self._esc(str(taken_at)[:10])
            self.conn.execute(f"MERGE (dt:DateNode {{day:'{day}'}})")
            self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}}), (dt:DateNode {{day:'{day}'}}) MERGE (m)-[:TAKEN_ON]->(dt)")
        if gps_lat is not None and gps_lon is not None:
            try:
                lat=float(gps_lat); lon=float(gps_lon); place_id=f'{lat:.3f},{lon:.3f}'
                self.conn.execute(f"MERGE (pl:PlaceNode {{id:'{place_id}'}}) SET pl.lat={lat}, pl.lon={lon}")
                self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}}), (pl:PlaceNode {{id:'{place_id}'}}) MERGE (m)-[:AT_PLACE]->(pl)")
            except (TypeError, ValueError):
                pass
        if event_id is not None:
            eid = self._esc(event_id); en = self._esc(event_name); ed = self._esc(event_date)
            self.conn.execute(f"MERGE (e:EventNode {{id:'{eid}'}}) SET e.name='{en}', e.date='{ed}'")
            self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}}), (e:EventNode {{id:'{eid}'}}) MERGE (m)-[:IN_EVENT]->(e)")
    def add_group_link(self, media_id, group_id, group_name):
        if not self.conn: return
        mid=self._esc(media_id); gid=self._esc(group_id); name=self._esc(group_name)
        self.conn.execute(f"MERGE (g:GroupNode {{id:'{gid}'}}) SET g.name='{name}'")
        self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}}), (g:GroupNode {{id:'{gid}'}}) MERGE (m)-[:IN_GROUP]->(g)")
    def add_audio_context(self, media_id, *, artist="", genre="", mood=""):
        """Create searchable artist, genre and mood nodes for audio media."""
        if not self.conn:
            raise RuntimeError("Kuzu is not connected")
        mid = self._esc(media_id)
        for relation in ("BY_ARTIST", "HAS_GENRE", "HAS_MOOD"):
            self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}})-[r:{relation}]->() DELETE r")
        for value, node, relation in (
            (artist, "ArtistNode", "BY_ARTIST"),
            (genre, "GenreNode", "HAS_GENRE"),
            (mood, "MoodNode", "HAS_MOOD"),
        ):
            label = str(value or "").strip()[:255]
            if not label:
                continue
            safe = self._esc(label)
            self.conn.execute(f"MERGE (n:{node} {{name:'{safe}'}})")
            self.conn.execute(
                f"MATCH (m:Media {{id:'{mid}'}}), (n:{node} {{name:'{safe}'}}) "
                f"MERGE (m)-[:{relation}]->(n)"
            )

    def add_multimodal_context(self, media_id, *, people=None, location=None, folder=None,
                               groups=None, media_type="", transcript_segments=None):
        """Upsert entities and only refresh the relationship families supplied by the caller."""
        if not self.conn:
            raise RuntimeError("Kuzu is not connected")
        mid = self._esc(media_id)
        if people is not None:
            self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}})-[r:APPEARS_IN]->() DELETE r")
        if location is not None:
            self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}})-[r:AT_LOCATION]->() DELETE r")
        if folder is not None:
            self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}})-[r:IN_FOLDER]->() DELETE r")
        if groups is not None:
            self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}})-[r:IN_AI_GROUP]->() DELETE r")
        if media_type:
            self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}})-[r:OF_TYPE]->() DELETE r")
        if transcript_segments is not None:
            self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}})-[r:HAS_TRANSCRIPT]->() DELETE r")

        for person in people or []:
            pid, name = self._esc(person.get("id")), self._esc(person.get("name"))
            if not pid or not name:
                continue
            self.conn.execute(f"MERGE (p:PersonNode {{id:'{pid}'}}) SET p.name='{name}'")
            self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}}), (p:PersonNode {{id:'{pid}'}}) MERGE (m)-[:APPEARS_IN]->(p)")

        location = location or {}
        lat, lon = location.get("lat"), location.get("lon")
        location_key = self._esc(
            location.get("label") or location.get("city") or location.get("region") or
            location.get("country") or
            (f"{float(lat):.3f},{float(lon):.3f}" if lat is not None and lon is not None else "")
        )
        if location is not None and location_key:
            country = self._esc(location.get("country"))
            region = self._esc(location.get("region"))
            city = self._esc(location.get("city"))
            label = self._esc(location.get("label") or location_key)
            coords = ""
            try:
                if lat is not None and lon is not None:
                    coords = f", l.lat={float(lat)}, l.lon={float(lon)}"
            except (TypeError, ValueError):
                coords = ""
            self.conn.execute(
                f"MERGE (l:LocationNode {{id:'{location_key}'}}) "
                f"SET l.country='{country}', l.region='{region}', l.city='{city}', l.label='{label}'{coords}"
            )
            self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}}), (l:LocationNode {{id:'{location_key}'}}) MERGE (m)-[:AT_LOCATION]->(l)")

        if folder is not None and folder.get("path"):
            folder_path = self._esc(folder["path"])
            folder_name = self._esc(folder.get("name") or Path(str(folder["path"])).name)
            self.conn.execute(f"MERGE (f:FolderNode {{path:'{folder_path}'}}) SET f.name='{folder_name}'")
            self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}}), (f:FolderNode {{path:'{folder_path}'}}) MERGE (m)-[:IN_FOLDER]->(f)")

        for group in groups or []:
            if group.get("kind") and group.get("kind") != "semantic":
                continue
            gid, name = self._esc(group.get("id")), self._esc(group.get("name"))
            if not gid or not name:
                continue
            self.conn.execute(f"MERGE (g:AIGroupNode {{id:'{gid}'}}) SET g.name='{name}'")
            self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}}), (g:AIGroupNode {{id:'{gid}'}}) MERGE (m)-[:IN_AI_GROUP]->(g)")

        if media_type:
            kind = self._esc(media_type)
            self.conn.execute(f"MERGE (t:MediaTypeNode {{name:'{kind}'}})")
            self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}}), (t:MediaTypeNode {{name:'{kind}'}}) MERGE (m)-[:OF_TYPE]->(t)")

        for segment in transcript_segments or []:
            sid = self._esc(segment.get("id"))
            if not sid:
                continue
            start = float(segment.get("start_seconds") or 0)
            end = max(start, float(segment.get("end_seconds") or start))
            content = self._esc(segment.get("text"))
            speaker = self._esc(segment.get("speaker"))
            self.conn.execute(
                f"MERGE (s:TranscriptSegmentNode {{id:'{sid}'}}) "
                f"SET s.start_seconds={start}, s.end_seconds={end}, s.text='{content}', s.speaker='{speaker}'"
            )
            self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}}), (s:TranscriptSegmentNode {{id:'{sid}'}}) MERGE (m)-[:HAS_TRANSCRIPT]->(s)")

    def search_media_by_entities(self, *, person_ids=None, group_ids=None,
                                 location_names=None, folder_names=None, limit=500):
        """Return media matching every supplied entity family in the Kùzu graph."""
        if not self.conn:
            return []
        clauses = ["MATCH (m:Media)"]
        filters = []
        if person_ids:
            clauses.append("MATCH (m)-[:APPEARS_IN]->(p:PersonNode)")
            values = ",".join("'" + self._esc(value) + "'" for value in person_ids)
            filters.append(f"p.id IN [{values}]")
        if group_ids:
            clauses.append("MATCH (m)-[:IN_AI_GROUP]->(g:AIGroupNode)")
            values = ",".join("'" + self._esc(value) + "'" for value in group_ids)
            filters.append(f"g.id IN [{values}]")
        if location_names:
            clauses.append("MATCH (m)-[:AT_LOCATION]->(l:LocationNode)")
            values = ",".join("'" + self._esc(value) + "'" for value in location_names)
            filters.append(
                f"(l.country IN [{values}] OR l.region IN [{values}] OR "
                f"l.city IN [{values}] OR l.label IN [{values}])"
            )
        if folder_names:
            clauses.append("MATCH (m)-[:IN_FOLDER]->(f:FolderNode)")
            values = ",".join("'" + self._esc(value) + "'" for value in folder_names)
            filters.append(f"f.name IN [{values}]")
        if len(clauses) == 1:
            return []
        query = " ".join(clauses)
        if filters:
            query += " WHERE " + " AND ".join(filters)
        query += f" RETURN DISTINCT m.id LIMIT {max(1,min(2000,int(limit)))}"
        try:
            result = self.conn.execute(query)
            ids = []
            while result.has_next():
                row = result.get_next()
                if row and str(row[0]).isdigit():
                    ids.append(int(row[0]))
            return ids
        except Exception as exc:
            self.error = str(exc)
            return []

    def rename_person(self, profile_id, name, media_ids=None):
        """Update a stable Person node and ensure every linked media item has an edge."""
        if not self.conn:
            return
        pid, safe_name = self._esc(profile_id), self._esc(name)
        self.conn.execute(f"MERGE (p:PersonNode {{id:'{pid}'}}) SET p.name='{safe_name}'")
        for media_id in sorted({str(value) for value in (media_ids or [])}):
            mid = self._esc(media_id)
            self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}}), (p:PersonNode {{id:'{pid}'}}) MERGE (m)-[:APPEARS_IN]->(p)")

    def related_media(self, media_ids, limit=120):
        """Expand seed media through shared topics, catalogs, events and groups."""
        if not self.conn or not media_ids:
            return []
        related=set()
        relations=[
            "(m:Media)-[:ABOUT]->(x:Topic)<-[:ABOUT]-(other:Media)",
            "(m:Media)-[:IN_CATALOG]->(x:CatalogNode)<-[:IN_CATALOG]-(other:Media)",
            "(m:Media)-[:IN_EVENT]->(x:EventNode)<-[:IN_EVENT]-(other:Media)",
            "(m:Media)-[:IN_GROUP]->(x:GroupNode)<-[:IN_GROUP]-(other:Media)",
            "(m:Media)-[:TAKEN_ON]->(x:DateNode)<-[:TAKEN_ON]-(other:Media)",
            "(m:Media)-[:AT_PLACE]->(x:PlaceNode)<-[:AT_PLACE]-(other:Media)",
            "(m:Media)-[:DEPICTS]->(x:ObjectNode)<-[:DEPICTS]-(other:Media)",
        ]
        for media_id in list(media_ids)[:20]:
            mid=self._esc(media_id)
            for pattern in relations:
                try:
                    result=self.conn.execute(f"MATCH {pattern} WHERE m.id='{mid}' AND other.id <> '{mid}' RETURN DISTINCT other.id LIMIT 40")
                    while result.has_next():
                        row=result.get_next()
                        if row and row[0].isdigit(): related.add(int(row[0]))
                        if len(related)>=limit: return list(related)[:limit]
                except Exception:
                    continue
        return list(related)[:limit]

    def delete_media(self, media_id):
        """Remove one media node and all catalog/event/group/topic relations."""
        if not self.conn:
            return
        mid=self._esc(media_id)
        for relation in ('ABOUT','IN_CATALOG','IN_EVENT','IN_GROUP','TAKEN_ON','AT_PLACE','DEPICTS',
                         'APPEARS_IN','AT_LOCATION','IN_FOLDER','IN_AI_GROUP','OF_TYPE',
                         'BY_ARTIST','HAS_GENRE','HAS_MOOD','HAS_TRANSCRIPT'):
            try:
                self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}})-[r:{relation}]->() DELETE r")
            except Exception:
                pass
        try:
            self.conn.execute(
                f"MATCH ()-[r:CONTAINS_MEDIA]->(m:Media {{id:'{mid}'}}) DELETE r"
            )
        except Exception:
            pass
        try:
            self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}}) DELETE m")
        except Exception as exc:
            self.error=str(exc)

    def delete_media_batch(self, media_ids, batch_size=400):
        """Remove media nodes and all inbound/outbound graph edges in bounded batches."""
        if not self.conn: raise RuntimeError("Kuzu is not connected")
        ids=sorted({self._esc(value) for value in (media_ids or []) if str(value or "").strip()})
        deleted=0
        for start_index in range(0,len(ids),max(1,min(1000,int(batch_size)))):
            batch=ids[start_index:start_index+max(1,min(1000,int(batch_size)))]
            id_list="["+",".join("'" + value + "'" for value in batch)+"]"
            with self.transaction():
                for relation in ('ABOUT','IN_CATALOG','IN_EVENT','IN_GROUP','TAKEN_ON','AT_PLACE','DEPICTS',
                             'APPEARS_IN','AT_LOCATION','IN_FOLDER','IN_AI_GROUP','OF_TYPE',
                             'BY_ARTIST','HAS_GENRE','HAS_MOOD','HAS_TRANSCRIPT'):
                    self.conn.execute(
                        f"MATCH (m:Media)-[r:{relation}]->() WHERE m.id IN {id_list} DELETE r"
                    )
                self.conn.execute(
                    f"MATCH ()-[r:CONTAINS_MEDIA]->(m:Media) WHERE m.id IN {id_list} DELETE r"
                )
                self.conn.execute(f"MATCH (m:Media) WHERE m.id IN {id_list} DELETE m")
            deleted+=len(batch)
        return deleted

    def remove_group_link(self, media_id, group_id):
        if not self.conn: return
        mid=self._esc(media_id); gid=self._esc(group_id)
        try:
            self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}})-[r:IN_GROUP]->(g:GroupNode {{id:'{gid}'}}) DELETE r")
        except Exception as exc:
            self.error=str(exc)
    def rename_group(self, group_id, group_name):
        if not self.conn: return
        gid=self._esc(group_id); name=self._esc(group_name)
        try:
            self.conn.execute(f"MATCH (g:GroupNode {{id:'{gid}'}}) SET g.name='{name}'")
            self.conn.execute(f"MATCH (g:AIGroupNode {{id:'{gid}'}}) SET g.name='{name}'")
        except Exception as exc:
            self.error=str(exc)
    def delete_group_links(self, group_id):
        if not self.conn: return
        gid=self._esc(group_id)
        try:
            self.conn.execute(f"MATCH (m:Media)-[r:IN_GROUP]->(g:GroupNode {{id:'{gid}'}}) DELETE r")
            self.conn.execute(f"MATCH (g:GroupNode {{id:'{gid}'}}) DELETE g")
        except Exception as exc:
            self.error=str(exc)

    def clear_ai_clusters(self):
        if not self.conn: raise RuntimeError("Kuzu is not connected")
        self.conn.execute(
            "MATCH (a:AICluster)-[r:CONTAINS_CLUSTER]->(b:AICluster) DELETE r"
        )
        self.conn.execute(
            "MATCH (a:AICluster)-[r:CONTAINS_MEDIA]->(m:Media) DELETE r"
        )
        self.conn.execute("MATCH (n:AICluster) DELETE n")

    def clear_ai_clusters_for_roots(self, root_ids):
        """Remove selected catalog trees while preserving all other catalog branches."""
        if not self.conn: raise RuntimeError("Kuzu is not connected")
        roots={self._esc(value) for value in (root_ids or []) if str(value or "").strip()}
        if not roots:
            return 0
        result=self.conn.execute("MATCH (g:AICluster) RETURN g.id, g.parent_id")
        parent_by_id={}
        while result.has_next():
            row=result.get_next()
            if row and row[0] is not None:
                parent_by_id[str(row[0])]=str(row[1] or "")
        selected=set(roots)
        changed=True
        while changed:
            changed=False
            for cluster_id,parent_id in parent_by_id.items():
                if cluster_id not in selected and parent_id in selected:
                    selected.add(cluster_id)
                    changed=True
        ids=sorted(selected)
        for start_index in range(0,len(ids),400):
            batch=ids[start_index:start_index+400]
            id_list="["+",".join("'" + self._esc(value) + "'" for value in batch)+"]"
            self.conn.execute(
                f"MATCH (g:AICluster)-[r:CONTAINS_CLUSTER]->(child:AICluster) "
                f"WHERE g.id IN {id_list} OR child.id IN {id_list} DELETE r"
            )
            self.conn.execute(
                f"MATCH (g:AICluster)-[r:CONTAINS_MEDIA]->(m:Media) "
                f"WHERE g.id IN {id_list} DELETE r"
            )
            self.conn.execute(
                f"MATCH (g:AICluster) WHERE g.id IN {id_list} DELETE g"
            )
        return len(ids)

    def clear_ai_clusters_for_catalog_paths(self, catalog_paths):
        if not self.conn: raise RuntimeError("Kuzu is not connected")
        paths=sorted({self._esc(path) for path in (catalog_paths or []) if str(path or "").strip()})
        if not paths:
            return 0
        path_list="["+",".join("'" + path + "'" for path in paths)+"]"
        result=self.conn.execute(
            f"MATCH (g:AICluster) WHERE g.level=0 AND g.catalog_path IN {path_list} RETURN g.id"
        )
        roots=[]
        while result.has_next():
            row=result.get_next()
            if row and row[0] is not None: roots.append(str(row[0]))
        return self.clear_ai_clusters_for_roots(roots)

    def upsert_ai_cluster(self, cluster_id, name, summary="", level=1, parent_id="", catalog_path=""):
        if not self.conn: raise RuntimeError("Kuzu is not connected")
        cid=self._esc(cluster_id); title=self._esc(name); about=self._esc(summary)
        parent=self._esc(parent_id); path=self._esc(catalog_path)
        self.conn.execute(
            f"MERGE (g:AICluster {{id:'{cid}'}}) "
            f"SET g.name='{title}', g.summary='{about}', g.level={int(level)}, "
            f"g.parent_id='{parent}', g.catalog_path='{path}'"
        )
        if parent:
            self.conn.execute(
                f"MATCH (p:AICluster {{id:'{parent}'}}), (g:AICluster {{id:'{cid}'}}) "
                "MERGE (p)-[:CONTAINS_CLUSTER]->(g)"
            )

    def link_ai_media(self, cluster_id, media_id, path="", name="", description="", catalog_path=""):
        if not self.conn: raise RuntimeError("Kuzu is not connected")
        cid=self._esc(cluster_id); mid=self._esc(media_id)
        p=self._esc(path); n=self._esc(name); d=self._esc(description)
        catalog=self._esc(catalog_path)
        self.conn.execute(
            f"MERGE (m:Media {{id:'{mid}'}}) "
            f"SET m.path='{p}', m.name='{n}', m.description='{d}'"
        )
        # A media file has one canonical leaf per catalog. Overlapping catalog
        # roots can still keep independent classifications for that same file.
        # This also makes replay safe if Kuzu committed before the progress row.
        self.conn.execute(
            f"MATCH (old:AICluster)-[r:CONTAINS_MEDIA]->(m:Media {{id:'{mid}'}}) "
            f"WHERE old.catalog_path='{catalog}' DELETE r"
        )
        self.conn.execute(
            f"MATCH (g:AICluster {{id:'{cid}'}}), (m:Media {{id:'{mid}'}}) "
            "MERGE (g)-[:CONTAINS_MEDIA]->(m)"
        )

    def link_ai_media_batch(self, items, catalog_path=""):
        """Upsert one AI batch using three Cypher queries instead of per-file queries."""
        if not self.conn: raise RuntimeError("Kuzu is not connected")
        clean=[]
        def safe_text(value, limit):
            return str(value or "").replace("\r"," ").replace("\n"," ").replace("\t"," ")[:limit]
        for item in items or []:
            media_id=self._esc(item.get("media_id"))
            cluster_id=self._esc(item.get("cluster_id"))
            if not media_id or not cluster_id:
                continue
            clean.append({
                "media_id":media_id,
                "cluster_id":cluster_id,
                "path":self._esc(safe_text(item.get("path"), 4096)),
                "name":self._esc(safe_text(item.get("name"), 512)),
                "description":self._esc(safe_text(item.get("description"), 500)),
            })
        if not clean:
            return 0
        def lit(value):
            return "'" + str(value) + "'"
        media_values="["+",".join(
            "{id:"+lit(x["media_id"])+", path:"+lit(x["path"])+
            ", name:"+lit(x["name"])+", description:"+lit(x["description"])+"}"
            for x in clean
        )+"]"
        edge_values="["+",".join(
            "{media_id:"+lit(x["media_id"])+", cluster_id:"+lit(x["cluster_id"])+"}"
            for x in clean
        )+"]"
        ids="["+",".join(lit(x["media_id"]) for x in clean)+"]"
        catalog=self._esc(catalog_path)
        self.conn.execute(
            f"UNWIND {media_values} AS item "
            "MERGE (m:Media {id:item.id}) "
            "SET m.path=item.path, m.name=item.name, m.description=item.description"
        )
        self.conn.execute(
            f"MATCH (old:AICluster)-[r:CONTAINS_MEDIA]->(m:Media) "
            f"WHERE old.catalog_path='{catalog}' AND m.id IN {ids} DELETE r"
        )
        self.conn.execute(
            f"UNWIND {edge_values} AS item "
            "MATCH (g:AICluster {id:item.cluster_id}), (m:Media {id:item.media_id}) "
            "MERGE (g)-[:CONTAINS_MEDIA]->(m)"
        )
        return len(clean)

    def ai_cluster(self, cluster_id):
        if not self.conn: raise RuntimeError("Kuzu is not connected")
        cid=self._esc(cluster_id)
        result=self.conn.execute(
            f"MATCH (g:AICluster {{id:'{cid}'}}) "
            "RETURN g.id, g.name, g.summary, g.level, g.parent_id, g.catalog_path"
        )
        return result.get_next() if result.has_next() else None

    def ai_cluster_children(self, parent_id="", limit=100, offset=0, catalog_paths=None):
        if not self.conn: raise RuntimeError("Kuzu is not connected")
        parent=self._esc(parent_id)
        where=f"g.parent_id='{parent}'"
        if catalog_paths is not None:
            paths=sorted({self._esc(path) for path in catalog_paths if str(path or "").strip()})
            if not paths:
                return []
            path_list="["+",".join("'" + path + "'" for path in paths)+"]"
            where += f" AND g.catalog_path IN {path_list}"
        result=self.conn.execute(
            f"MATCH (g:AICluster) WHERE {where} "
            "OPTIONAL MATCH (g)-[:CONTAINS_CLUSTER]->(child:AICluster) "
            "WHERE child.catalog_path=g.catalog_path "
            "WITH g, count(DISTINCT child) AS child_groups "
            "OPTIONAL MATCH (g)-[:CONTAINS_MEDIA]->(m:Media) "
            "RETURN g.id, g.name, g.summary, g.level, g.parent_id, g.catalog_path, "
            "child_groups, count(DISTINCT m) "
            f"ORDER BY g.name SKIP {max(0,int(offset))} LIMIT {max(1,min(200,int(limit)))}"
        )
        rows=[]
        while result.has_next():
            row=result.get_next()
            rows.append({"id":row[0],"name":row[1],"summary":row[2],"level":int(row[3] or 0),
                         "parent_id":row[4],"catalog_path":row[5],
                         "child_groups":int(row[6] or 0),"file_count":int(row[7] or 0)})
        return rows

    def ai_cluster_child_count(self, parent_id="", catalog_paths=None):
        if not self.conn: raise RuntimeError("Kuzu is not connected")
        parent=self._esc(parent_id)
        where=f"g.parent_id='{parent}'"
        if catalog_paths is not None:
            paths=sorted({self._esc(path) for path in catalog_paths if str(path or "").strip()})
            if not paths:
                return 0
            path_list="["+",".join("'" + path + "'" for path in paths)+"]"
            where += f" AND g.catalog_path IN {path_list}"
        result=self.conn.execute(
            f"MATCH (g:AICluster) WHERE {where} RETURN count(g)"
        )
        return int(result.get_next()[0]) if result.has_next() else 0

    def ai_cluster_media(self, cluster_id, limit=48, offset=0):
        if not self.conn: raise RuntimeError("Kuzu is not connected")
        cid=self._esc(cluster_id)
        result=self.conn.execute(
            f"MATCH (g:AICluster {{id:'{cid}'}})-[:CONTAINS_MEDIA]->(m:Media) "
            "RETURN m.id, m.name, m.path, m.description "
            f"ORDER BY m.name SKIP {max(0,int(offset))} LIMIT {max(1,min(200,int(limit)))}"
        )
        rows=[]
        while result.has_next():
            row=result.get_next()
            rows.append({"id":row[0],"name":row[1],"path":row[2],"description":row[3]})
        return rows

    def ai_linked_media_ids(self, catalog_path=None):
        if not self.conn: raise RuntimeError("Kuzu is not connected")
        if catalog_path is None:
            query="MATCH (:AICluster)-[:CONTAINS_MEDIA]->(m:Media) RETURN DISTINCT m.id"
        else:
            catalog=self._esc(catalog_path)
            query=(
                "MATCH (g:AICluster)-[:CONTAINS_MEDIA]->(m:Media) "
                f"WHERE g.catalog_path='{catalog}' RETURN DISTINCT m.id"
            )
        result=self.conn.execute(query)
        values=set()
        while result.has_next():
            row=result.get_next()
            if row and row[0] is not None:
                try: values.add(int(row[0]))
                except (TypeError,ValueError): pass
        return values

    def ai_cluster_media_count(self, cluster_id):
        if not self.conn: raise RuntimeError("Kuzu is not connected")
        cid=self._esc(cluster_id)
        result=self.conn.execute(
            f"MATCH (g:AICluster {{id:'{cid}'}})-[:CONTAINS_MEDIA]->(m:Media) RETURN count(m)"
        )
        return int(result.get_next()[0]) if result.has_next() else 0

    def ai_cluster_count(self, catalog_paths=None):
        if not self.conn: raise RuntimeError("Kuzu is not connected")
        if catalog_paths is None:
            query="MATCH (g:AICluster) RETURN count(g)"
        else:
            paths=sorted({self._esc(path) for path in catalog_paths if str(path or "").strip()})
            if not paths: return 0
            path_list="["+",".join("'" + path + "'" for path in paths)+"]"
            query=f"MATCH (g:AICluster) WHERE g.catalog_path IN {path_list} RETURN count(g)"
        result=self.conn.execute(query)
        return int(result.get_next()[0]) if result.has_next() else 0

    def ai_media_count(self, catalog_paths=None):
        if not self.conn: raise RuntimeError("Kuzu is not connected")
        if catalog_paths is None:
            query="MATCH (:AICluster)-[:CONTAINS_MEDIA]->(m:Media) RETURN count(DISTINCT m)"
        else:
            paths=sorted({self._esc(path) for path in catalog_paths if str(path or "").strip()})
            if not paths: return 0
            path_list="["+",".join("'" + path + "'" for path in paths)+"]"
            query=(
                "MATCH (g:AICluster)-[:CONTAINS_MEDIA]->(m:Media) "
                f"WHERE g.catalog_path IN {path_list} RETURN count(DISTINCT m)"
            )
        result=self.conn.execute(query)
        return int(result.get_next()[0]) if result.has_next() else 0

    def clear_legacy_flat_graph(self, batch_size=400):
        """Remove the old flat graph projection while preserving AICluster hierarchy."""
        if not self.conn: raise RuntimeError("Kuzu is not connected")

        # Legacy projection relationships; all endpoints are fixed by the graph schema.
        legacy_relations = (
            ("ABOUT", "Topic"),
            ("IN_CATALOG", "CatalogNode"),
            ("IN_EVENT", "EventNode"),
            ("IN_GROUP", "GroupNode"),
            ("TAKEN_ON", "DateNode"),
            ("AT_PLACE", "PlaceNode"),
            ("DEPICTS", "ObjectNode"),
        )
        for relation, target_label in legacy_relations:
            self.conn.execute(
                f"MATCH (m:Media)-[r:{relation}]->(n:{target_label}) DELETE r"
            )

        # Remove every legacy semantic/catalog/group node. New AICluster nodes
        # and CONTAINS_CLUSTER edges are a separate graph and remain untouched.
        legacy_nodes = (
            "Topic", "CatalogNode", "EventNode", "GroupNode",
            "DateNode", "PlaceNode", "ObjectNode",
        )
        removed_nodes = {}
        for label in legacy_nodes:
            before = self.conn.execute(f"MATCH (n:{label}) RETURN count(n)")
            count = int(before.get_next()[0]) if before.has_next() else 0
            self.conn.execute(f"MATCH (n:{label}) DELETE n")
            removed_nodes[label] = count

        # Preserve Media nodes already referenced by the new AI hierarchy.
        # All other Media nodes belonged only to the old flat graph.
        protected_result = self.conn.execute(
            "MATCH (:AICluster)-[:CONTAINS_MEDIA]->(m:Media) RETURN DISTINCT m.id"
        )
        protected = set()
        while protected_result.has_next():
            row = protected_result.get_next()
            if row and row[0] is not None:
                protected.add(str(row[0]))

        media_result = self.conn.execute("MATCH (m:Media) RETURN m.id")
        old_media = []
        while media_result.has_next():
            row = media_result.get_next()
            if row and row[0] is not None and str(row[0]) not in protected:
                old_media.append(str(row[0]))

        size = max(1, min(1000, int(batch_size)))
        for start_index in range(0, len(old_media), size):
            batch = old_media[start_index:start_index + size]
            ids = "[" + ",".join("'" + self._esc(value) + "'" for value in batch) + "]"
            self.conn.execute(
                f"MATCH (m:Media) WHERE m.id IN {ids} DELETE m"
            )

        after = self.overview()
        return {
            "removed_legacy_nodes": sum(removed_nodes.values()) + len(old_media),
            "removed_media_nodes": len(old_media),
            "preserved_ai_media_nodes": len(protected),
            "removed_by_label": removed_nodes,
            "remaining_ai_clusters": int(after.get("ai_cluster_nodes", 0)),
        }

    def prune_orphaned(self, valid_media_ids, valid_catalog_paths=()):
        """Remove graph data for deleted media/catalogs using bounded batch queries."""
        if not self.conn: raise RuntimeError("Kuzu is not connected")
        valid={str(value) for value in valid_media_ids}
        result=self.conn.execute("MATCH (m:Media) RETURN m.id")
        stale=[]
        while result.has_next():
            row=result.get_next()
            if str(row[0]) not in valid: stale.append(str(row[0]))

        # Deleting 16k stale media one by one would issue over 100k queries.
        # Delete each relationship type in bounded ID batches instead.
        batch_size=400
        for start_index in range(0,len(stale),batch_size):
            batch=stale[start_index:start_index+batch_size]
            ids="["+",".join("'"+self._esc(value)+"'" for value in batch)+"]"
            with self.transaction():
                for relation in ('ABOUT','IN_CATALOG','IN_EVENT','IN_GROUP','TAKEN_ON','AT_PLACE','DEPICTS',
                             'APPEARS_IN','AT_LOCATION','IN_FOLDER','IN_AI_GROUP','OF_TYPE',
                             'BY_ARTIST','HAS_GENRE','HAS_MOOD','HAS_TRANSCRIPT'):
                    self.conn.execute(
                        f"MATCH (m:Media)-[r:{relation}]->() WHERE m.id IN {ids} DELETE r"
                    )
                self.conn.execute(
                    f"MATCH ()-[r:CONTAINS_MEDIA]->(m:Media) WHERE m.id IN {ids} DELETE r"
                )
                self.conn.execute(f"MATCH (m:Media) WHERE m.id IN {ids} DELETE m")

        valid_paths={str(value).casefold() for value in valid_catalog_paths}
        result=self.conn.execute("MATCH (c:CatalogNode) RETURN c.path")
        catalogs=[]
        while result.has_next():
            row=result.get_next()
            if row and row[0] is not None: catalogs.append(str(row[0]))
        stale_catalogs=[path for path in catalogs if path.casefold() not in valid_paths]
        removed_catalogs=0
        for start_index in range(0,len(stale_catalogs),batch_size):
            batch=stale_catalogs[start_index:start_index+batch_size]
            paths="["+",".join("'"+self._esc(value)+"'" for value in batch)+"]"
            self.conn.execute(
                f"MATCH (m:Media)-[r:IN_CATALOG]->(c:CatalogNode) "
                f"WHERE c.path IN {paths} DELETE r"
            )
            self.conn.execute(
                f"MATCH (c:CatalogNode) WHERE c.path IN {paths} DELETE c"
            )
            removed_catalogs+=len(batch)

        # Remove AI hierarchy records whose source catalog was removed.
        result=self.conn.execute("MATCH (g:AICluster) RETURN g.id, g.catalog_path")
        stale_clusters=[]
        while result.has_next():
            row=result.get_next()
            if row and str(row[1] or "").casefold() not in valid_paths:
                stale_clusters.append(str(row[0]))
        for start_index in range(0,len(stale_clusters),batch_size):
            batch=stale_clusters[start_index:start_index+batch_size]
            ids="["+",".join("'"+self._esc(value)+"'" for value in batch)+"]"
            self.conn.execute(
                f"MATCH (g:AICluster)-[r:CONTAINS_MEDIA]->() WHERE g.id IN {ids} DELETE r"
            )
            self.conn.execute(
                f"MATCH (g:AICluster)-[r:CONTAINS_CLUSTER]->() WHERE g.id IN {ids} DELETE r"
            )
            self.conn.execute(
                f"MATCH ()-[r:CONTAINS_CLUSTER]->(g:AICluster) WHERE g.id IN {ids} DELETE r"
            )
            self.conn.execute(f"MATCH (g:AICluster) WHERE g.id IN {ids} DELETE g")

        # Sweep isolated semantic nodes in one query per node type, not one query per node.
        orphan_specs=(
            ("Topic","ABOUT"),("EventNode","IN_EVENT"),
            ("GroupNode","IN_GROUP"),("DateNode","TAKEN_ON"),
            ("PlaceNode","AT_PLACE"),("ObjectNode","DEPICTS"),
            ("PersonNode","APPEARS_IN"),("LocationNode","AT_LOCATION"),
            ("FolderNode","IN_FOLDER"),("AIGroupNode","IN_AI_GROUP"),
            ("MediaTypeNode","OF_TYPE"),("ArtistNode","BY_ARTIST"),
            ("GenreNode","HAS_GENRE"),("MoodNode","HAS_MOOD"),
            ("TranscriptSegmentNode","HAS_TRANSCRIPT"),
        )
        removed_other=0
        for label,relation in orphan_specs:
            before=self.conn.execute(f"MATCH (n:{label}) RETURN count(n)")
            count_before=int(before.get_next()[0]) if before.has_next() else 0
            self.conn.execute(
                f"MATCH (n:{label}) "
                f"OPTIONAL MATCH (m:Media)-[:{relation}]->(n) "
                "WITH n, count(m) AS linked WHERE linked=0 DELETE n"
            )
            after=self.conn.execute(f"MATCH (n:{label}) RETURN count(n)")
            count_after=int(after.get_next()[0]) if after.has_next() else 0
            removed_other+=max(0,count_before-count_after)

        return {"removed_media":len(stale),"removed_catalogs":removed_catalogs,
                "removed_ai_clusters":len(stale_clusters),
                "removed_orphan_nodes":removed_other}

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
            def scalar(query):
                result = self.conn.execute(query)
                return int(result.get_next()[0]) if result.has_next() else 0
            media = scalar("MATCH (m:Media) RETURN count(m)")
            topics = scalar("MATCH (t:Topic) RETURN count(t)")
            catalogs = scalar("MATCH (c:CatalogNode) RETURN count(c)")
            groups = scalar("MATCH (g:GroupNode) RETURN count(g)")
            dates = scalar("MATCH (d:DateNode) RETURN count(d)")
            places = scalar("MATCH (p:PlaceNode) RETURN count(p)")
            objects = scalar("MATCH (o:ObjectNode) RETURN count(o)")
            ai_clusters = scalar("MATCH (g:AICluster) RETURN count(g)")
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
            return {"available": False, "error": str(exc), **base}
