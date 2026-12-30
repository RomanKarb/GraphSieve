# SPDX-License-Identifier: GPL-3.0-only
from pathlib import Path
import hashlib
from app.core.config import settings, resolve_data_path

class VectorStore:
    def __init__(self):
        self.client = None; self.mode = 'unavailable'
        import threading
        self._lock=threading.RLock()
    @property
    def collection_name(self):
        suffix=hashlib.sha1(settings.embedding_model.encode('utf-8')).hexdigest()[:8]
        return f'{settings.qdrant_collection}_{suffix}'
    def connect(self):
        try:
            from qdrant_client import QdrantClient
            if settings.qdrant_local:
                local_path = resolve_data_path(settings.qdrant_local_path)
                local_path.mkdir(parents=True, exist_ok=True)
                self.client = QdrantClient(path=str(local_path))
                self.mode = 'embedded-local'
            else:
                self.client = QdrantClient(url=settings.qdrant_url, timeout=5)
                self.mode = 'remote-local-network'
            return True
        except Exception as exc:
            self.client = None; self.mode = f'unavailable: {exc}'
            return False
    def upsert(self, file_id: int, vector: list[float], payload: dict):
        if not self.client or not vector: return
        from qdrant_client.models import PointStruct, VectorParams, Distance
        name = self.collection_name
        with self._lock:
            if not self.client.collection_exists(name):
                self.client.create_collection(name, vectors_config=VectorParams(size=len(vector), distance=Distance.COSINE))
            self.client.upsert(name, [PointStruct(id=file_id, vector=vector, payload=payload)])
    def search(self, vector: list[float], limit=40):
        if not self.client or not vector: return []
        name=self.collection_name
        with self._lock:
            if not self.client.collection_exists(name): return []
            return self.client.query_points(name, query=vector, limit=limit).points

    @property
    def visual_collection_name(self):
        suffix=hashlib.sha1((settings.siglip_model + ':visual').encode('utf-8')).hexdigest()[:8]
        return f'{settings.qdrant_collection}_visual_{suffix}'

    def upsert_visual(self, file_id: int, vector: list[float], payload: dict):
        if not self.client or not vector: return
        from qdrant_client.models import PointStruct, VectorParams, Distance
        name=self.visual_collection_name
        with self._lock:
            if not self.client.collection_exists(name):
                self.client.create_collection(name, vectors_config=VectorParams(size=len(vector), distance=Distance.COSINE))
            self.client.upsert(name,[PointStruct(id=file_id,vector=vector,payload=payload)])

    def search_visual(self, vector: list[float], limit=40):
        if not self.client or not vector: return []
        name=self.visual_collection_name
        with self._lock:
            if not self.client.collection_exists(name): return []
            return self.client.query_points(name,query=vector,limit=limit).points

    def delete(self, file_id: int):
        name=self.collection_name
        if self.client:
            from qdrant_client.models import PointIdsList
            for collection in (name, self.visual_collection_name):
                if self.client.collection_exists(collection):
                    with self._lock: self.client.delete(collection, points_selector=PointIdsList(points=[file_id]))

class GraphStore:
    def __init__(self): self.db = None; self.conn = None; self.error = ''
    def connect(self):
        try:
            import kuzu
            graph_path = resolve_data_path(settings.kuzu_path)
            graph_path.parent.mkdir(parents=True, exist_ok=True)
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
                "CREATE REL TABLE IF NOT EXISTS ABOUT(FROM Media TO Topic)",
                "CREATE REL TABLE IF NOT EXISTS IN_CATALOG(FROM Media TO CatalogNode)",
                "CREATE REL TABLE IF NOT EXISTS IN_EVENT(FROM Media TO EventNode)",
                "CREATE REL TABLE IF NOT EXISTS IN_GROUP(FROM Media TO GroupNode)",
                "CREATE REL TABLE IF NOT EXISTS TAKEN_ON(FROM Media TO DateNode)",
                "CREATE REL TABLE IF NOT EXISTS AT_PLACE(FROM Media TO PlaceNode)",
                "CREATE REL TABLE IF NOT EXISTS DEPICTS(FROM Media TO ObjectNode)",
            ]
            for statement in statements: self.conn.execute(statement)
            self.error = ''; return True
        except Exception as exc:
            self.db = None; self.conn = None; self.error = str(exc); return False
    @staticmethod
    def _esc(value): return str(value or '').replace("'", "''").replace('\\', '\\\\')
    def add_media(self, media_id, path, name, description, catalog_name, catalog_path, tags, event_id=None, event_name='', event_date='', objects=None, taken_at='', gps_lat=None, gps_lon=None):
        if not self.conn: return
        mid, p, n, d = map(self._esc, (media_id, path, name, description))
        cn, cp = map(self._esc, (catalog_name, catalog_path))
        self.conn.execute(f"MERGE (m:Media {{id:'{mid}'}}) SET m.path='{p}', m.name='{n}', m.description='{d}'")
        # Re-analysis replaces stale derived links while preserving the node itself.
        for relation in ('ABOUT','IN_CATALOG','IN_EVENT','IN_GROUP','TAKEN_ON','AT_PLACE','DEPICTS'):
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
        for relation in ('ABOUT','IN_CATALOG','IN_EVENT','IN_GROUP','TAKEN_ON','AT_PLACE','DEPICTS'):
            try:
                self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}})-[r:{relation}]->() DELETE r")
            except Exception:
                pass
        try:
            self.conn.execute(f"MATCH (m:Media {{id:'{mid}'}}) DELETE m")
        except Exception as exc:
            self.error=str(exc)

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

    def overview(self):
        if not self.conn: return {"available": False, "error": self.error, "nodes": [], "edges": []}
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
            return {"available": True, "media_nodes": media, "topic_nodes": topics, "catalog_nodes": catalogs, "group_nodes": groups, "date_nodes": dates, "place_nodes": places, "object_nodes": objects, "nodes": [], "edges": []}
        except Exception as exc: return {"available": True, "error": str(exc), "nodes": [], "edges": []}
