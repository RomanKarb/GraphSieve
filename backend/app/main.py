# SPDX-License-Identifier: GPL-3.0-only
from pathlib import Path
import os
import sys
import logging
import asyncio
import time
import json
import contextlib
import urllib.request
from datetime import datetime, timezone
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, HTTPException
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import inspect, text, select
from app.db.database import Base, engine, SessionLocal
from app.db import models
from app.db.models import User, AuthSession, FaceScanJob
from app.db.processing_stage_migrations import ensure_processing_stage_file_ids
from app.api.routes import router, _service_dir, _write_update_result, _UPDATE_APPLY_LOCK, _broadcast_update_installing, _reserve_update_status_channel, write_update_progress
from app.api.knowledge_graph import router as knowledge_graph_router
from app.api.mcp_routes import router as mcp_router
from app.mcp_server import mcp as mcp_instance, sse_app as mcp_sse_app, streamable_http_app as mcp_streamable_http_app
from app.security.auth import auth_router, token_from_request, _resolve_token_user, decode_access_token
from app.workers.processor import processor
from app.core.config import settings, resolve_data_path
from app.services.watcher import watcher
from app.services.backups import backup_service
from app.workers.hash_worker import hash_worker
from app.workers.visual_worker import visual_worker
from app.workers.nude_worker import nude_worker
from app.workers.face_worker import face_worker
from app.services.realtime import hub
from app.services.modules import module_registry
from app.services.metadata import media_type_for_extension, IMAGE_EXT, VIDEO_EXT, AUDIO_EXT, RAW_EXT

# Application logs must reach the same file exposed by /system/logs even when
# Uvicorn is launched outside service.py (where stderr redirection is absent).
# Do not rely on propagation to Uvicorn/root handlers for worker exceptions.
_app_logger = logging.getLogger("app")
_app_logger.setLevel(logging.INFO)
_app_logger.propagate = False
_backend_log_path = _service_dir() / "backend.log"
_backend_log_path.parent.mkdir(parents=True, exist_ok=True)
for _handler in list(_app_logger.handlers):
    if getattr(_handler, "_graphsieve_backend_handler", False):
        _app_logger.removeHandler(_handler)
        _handler.close()
_backend_handler = logging.FileHandler(_backend_log_path, mode="a", encoding="utf-8", delay=True)
_backend_handler._graphsieve_backend_handler = True
_backend_handler.setFormatter(logging.Formatter(
    "%(asctime)s %(levelname)s %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
))
_app_logger.addHandler(_backend_handler)

# Capture warnings/errors from non-GraphSieve libraries (Uvicorn, asyncio,
# SQLAlchemy and Python warnings) in the same backend log. App loggers are
# intentionally non-propagating, so their records are not duplicated here.
_root_logger = logging.getLogger()
_root_logger.setLevel(min(_root_logger.level or logging.WARNING, logging.WARNING))
for _handler in list(_root_logger.handlers):
    if getattr(_handler, "_graphsieve_root_log_handler", False):
        _root_logger.removeHandler(_handler)
        _handler.close()
_root_backend_handler = logging.FileHandler(_backend_log_path, mode="a", encoding="utf-8", delay=True)
_root_backend_handler._graphsieve_root_log_handler = True
_root_backend_handler.setLevel(logging.WARNING)
_root_backend_handler.setFormatter(logging.Formatter(
    "%(asctime)s %(levelname)s %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
))
_root_logger.addHandler(_root_backend_handler)
logging.captureWarnings(True)

DATA_DIR = resolve_data_path(settings.data_dir)
DATA_DIR.mkdir(parents=True, exist_ok=True)
(DATA_DIR / 'thumbnails').mkdir(parents=True, exist_ok=True)
(DATA_DIR / 'frames').mkdir(parents=True, exist_ok=True)
(DATA_DIR / 'thumbnails' / 'faces').mkdir(parents=True, exist_ok=True)
(DATA_DIR / 'faces' / 'aligned').mkdir(parents=True, exist_ok=True)
(DATA_DIR / 'models' / 'faces').mkdir(parents=True, exist_ok=True)
Base.metadata.create_all(bind=engine)


def migrate_existing_database():
    """Small additive SQLite migrations for databases created by earlier RoSH builds."""
    if not str(engine.url).startswith('sqlite'):
        return
    inspector = inspect(engine)
    additions = {
        'catalogs': {'watch': "BOOLEAN DEFAULT 0", 'scan_status': "VARCHAR(30) DEFAULT 'idle'", 'scan_seen': 'INTEGER DEFAULT 0', 'scan_added': 'INTEGER DEFAULT 0', 'scan_errors': 'INTEGER DEFAULT 0', 'scan_error': "TEXT DEFAULT ''", 'auto_discovered': 'BOOLEAN DEFAULT 0', 'parent_catalog_id': 'INTEGER', 'last_scanned_at': 'DATETIME'},
        'media_files': {'perceptual_hash': 'VARCHAR(32)', 'visual_embedding_status': "VARCHAR(20) DEFAULT 'disabled'", 'adult_detector_confidence': 'FLOAT DEFAULT 0', 'fast_hash': 'VARCHAR(64)', 'hash_status': "VARCHAR(20) DEFAULT 'pending'", 'content_fingerprint': "VARCHAR(160) DEFAULT ''", 'analysis_fingerprint': "VARCHAR(160) DEFAULT ''", 'date_source': "VARCHAR(40) DEFAULT 'unknown'", 'duration': 'FLOAT DEFAULT 0',
            'is_raw': 'BOOLEAN DEFAULT 0', 'audio_title': "VARCHAR(512) DEFAULT ''",
            'audio_artist': "VARCHAR(512) DEFAULT ''", 'audio_album': "VARCHAR(512) DEFAULT ''",
            'audio_genre': "VARCHAR(255) DEFAULT ''", 'audio_year': "VARCHAR(32) DEFAULT ''",
            'audio_type': "VARCHAR(80) DEFAULT ''", 'audio_metadata': "TEXT DEFAULT '{}'",
            'audio_features': "TEXT DEFAULT '{}'", 'audio_bpm': 'FLOAT', 'audio_key': "VARCHAR(16) DEFAULT ''",
            'audio_scale': "VARCHAR(16) DEFAULT ''", 'audio_mood': "VARCHAR(255) DEFAULT ''",
            'audio_energy': 'FLOAT DEFAULT 0', 'audio_rms': 'FLOAT DEFAULT 0',
            'audio_spectral_centroid': 'FLOAT DEFAULT 0', 'audio_sample_rate': 'INTEGER DEFAULT 0',
            'audio_bitrate': 'INTEGER DEFAULT 0', 'audio_has_vocals': 'BOOLEAN DEFAULT 0',
            'duplicate_of': 'INTEGER', 'width': 'INTEGER DEFAULT 0', 'height': 'INTEGER DEFAULT 0', 'gps_lat': 'FLOAT', 'gps_lon': 'FLOAT', 'ocr_text': "TEXT DEFAULT ''", 'semantic_note': "TEXT DEFAULT ''", 'analysis_quality': "VARCHAR(24) DEFAULT 'complete'", 'analysis_error': "TEXT DEFAULT ''", 'ai_raw_response': "TEXT DEFAULT ''", 'source_metadata': "TEXT DEFAULT '{}'", 'face_count': 'INTEGER DEFAULT 0', 'is_adult': 'BOOLEAN DEFAULT 0',
            'nsfw_nudenet_score': 'FLOAT DEFAULT 0', 'nsfw_llm_score': 'FLOAT DEFAULT 0',
            'nsfw_final_score': 'FLOAT DEFAULT 0', 'is_nsfw': 'BOOLEAN DEFAULT 0',
            'nsfw_category': "VARCHAR(40) DEFAULT 'unknown'", 'ai_media_type': "VARCHAR(80) DEFAULT ''",
            'location_country': "VARCHAR(120) DEFAULT ''", 'location_region': "VARCHAR(160) DEFAULT ''",
            'location_city': "VARCHAR(160) DEFAULT ''", 'location_label': "VARCHAR(255) DEFAULT ''", 'adult_classification': "VARCHAR(30) DEFAULT 'unknown'", 'adult_confidence': 'FLOAT DEFAULT 0', 'adult_reason': "TEXT DEFAULT ''", 'adult_source': "VARCHAR(30) DEFAULT 'none'", 'is_missing': 'BOOLEAN DEFAULT 0', 'is_hidden': 'BOOLEAN DEFAULT 0', 'is_favorite': 'BOOLEAN DEFAULT 0'},
        'groups': {'auto_enabled': 'BOOLEAN DEFAULT 0', 'threshold': 'FLOAT DEFAULT 0.65', 'is_adult': 'BOOLEAN DEFAULT 0', 'adult_access_mode': "VARCHAR(30) DEFAULT 'owner_admin'", 'password_hash': 'VARCHAR(512)', 'is_auto_generated': 'BOOLEAN DEFAULT 0', 'is_user_modified': 'BOOLEAN DEFAULT 0', 'is_pinned': 'BOOLEAN DEFAULT 0', 'auto_created_from': "VARCHAR(4096) DEFAULT ''"},
        'archive_grouping_states': {
            'progress': 'INTEGER DEFAULT 0', 'total_vectors': 'INTEGER DEFAULT 0',
            'processed_vectors': 'INTEGER DEFAULT 0', 'group_count': 'INTEGER DEFAULT 0',
            'cluster_count': 'INTEGER DEFAULT 0',
        },
        'users': {'can_view_adult': 'BOOLEAN DEFAULT 0'},
        'face_regions': {'profile_id': 'INTEGER', 'status': "VARCHAR(20) DEFAULT 'detected'", 'score': 'FLOAT DEFAULT 0', 'frame_time': 'FLOAT', 'landmarks': "TEXT DEFAULT '[]'", 'thumbnail_path': "VARCHAR(1024) DEFAULT ''", 'aligned_path': "VARCHAR(1024) DEFAULT ''", 'aligned_crop': 'BLOB', 'detector_version': "VARCHAR(40) DEFAULT 'legacy'", 'feature': 'BLOB', 'feature_dim': 'INTEGER DEFAULT 0', 'feature_model': "VARCHAR(100) DEFAULT ''", 'keyface_id': 'INTEGER', 'is_verified': 'BOOLEAN DEFAULT 0', 'is_single': 'BOOLEAN DEFAULT 0', 'is_single_passerby': 'BOOLEAN DEFAULT 0', 'error': "TEXT DEFAULT ''", 'sharpness': 'FLOAT DEFAULT 0'},
        'face_profiles': {'is_single_passerby': 'BOOLEAN DEFAULT 0'},
        'jobs': {'attempts': 'INTEGER DEFAULT 0', 'heartbeat_at': 'DATETIME', 'lease_until': 'DATETIME', 'retry_after': 'DATETIME', 'worker_id': "VARCHAR(80) DEFAULT ''"},
        'processing_stage_records': {
            # file_id was added after the original stage journal table existed.
            # Keep it additive for upgrades from those early journal schemas.
            'file_id': 'INTEGER',
            'stage_key': "VARCHAR(50) DEFAULT ''", 'status': "VARCHAR(24) DEFAULT 'pending'",
            'message': "TEXT DEFAULT ''", 'attempts': 'INTEGER DEFAULT 0',
            'recovery_status': "VARCHAR(24) DEFAULT 'pending'", 'recovery_message': "TEXT DEFAULT ''",
            'started_at': 'DATETIME', 'completed_at': 'DATETIME',
            'updated_at': 'DATETIME',
        },
        'analytics_settings': {
            'enabled': 'BOOLEAN DEFAULT 1', 'collect_performance': 'BOOLEAN DEFAULT 1',
            'collect_hardware': 'BOOLEAN DEFAULT 1', 'upload_enabled': 'BOOLEAN DEFAULT 0',
            'hardware_profile': "TEXT DEFAULT '{}'", 'hardware_key': "VARCHAR(64) DEFAULT 'local'",
            'hardware_updated_at': 'DATETIME',
            # A reset cutoff hides old stage-journal durations from future ETA
            # while retaining durable per-file stage status/history.
            'performance_reset_at': 'DATETIME',
            'created_at': 'DATETIME',
            'updated_at': 'DATETIME DEFAULT CURRENT_TIMESTAMP',
        },
        'processing_analytics_buckets': {
            'operation': "VARCHAR(48) DEFAULT ''", 'media_type': "VARCHAR(20) DEFAULT 'unknown'",
            'size_bucket': "VARCHAR(32) DEFAULT 'unknown'",
            'duration_bucket': "VARCHAR(32) DEFAULT 'not_applicable'",
            'hardware_key': "VARCHAR(64) DEFAULT 'local'",
            'sample_count': 'INTEGER DEFAULT 0', 'total_seconds': 'FLOAT DEFAULT 0',
            'min_seconds': 'FLOAT DEFAULT 0', 'max_seconds': 'FLOAT DEFAULT 0',
            'updated_at': 'DATETIME DEFAULT CURRENT_TIMESTAMP',
        },
        'face_scan_jobs': {
            'status': "VARCHAR(20) DEFAULT 'pending'", 'attempts': 'INTEGER DEFAULT 0',
            'error': "TEXT DEFAULT ''", 'created_at': 'DATETIME DEFAULT CURRENT_TIMESTAMP',
            'updated_at': 'DATETIME DEFAULT CURRENT_TIMESTAMP',
        },
        'hash_jobs': {'queue_ai': 'BOOLEAN DEFAULT 0', 'perceptual_only': 'BOOLEAN DEFAULT 0', 'heartbeat_at': 'DATETIME', 'lease_until': 'DATETIME', 'retry_after': 'DATETIME', 'worker_id': "VARCHAR(80) DEFAULT ''"},
    }
    with engine.begin() as conn:
        for table, columns in additions.items():
            if table not in inspector.get_table_names():
                continue
            existing = {column['name'] for column in inspect(conn).get_columns(table)}
            for name, declaration in columns.items():
                if name not in existing:
                    conn.execute(text(f'ALTER TABLE {table} ADD COLUMN {name} {declaration}'))
        # SQLite does not allow non-constant defaults such as CURRENT_TIMESTAMP
        # in ALTER TABLE ADD COLUMN. Backfill additive timestamp columns explicitly.
        timestamp_backfills = {
            'processing_stage_records': ('updated_at',),
            'analytics_settings': ('created_at', 'updated_at'),
            'processing_analytics_buckets': ('updated_at',),
            'face_scan_jobs': ('created_at', 'updated_at'),
        }
        for table, columns in timestamp_backfills.items():
            if table not in inspect(conn).get_table_names():
                continue
            available = {column['name'] for column in inspect(conn).get_columns(table)}
            for column in columns:
                if column in available:
                    conn.execute(text(
                        f'UPDATE {table} SET {column}=CURRENT_TIMESTAMP WHERE {column} IS NULL'
                    ))
        # Backfill file IDs on early stage journals without discarding history.
        ensure_processing_stage_file_ids(conn)
        # Legacy archive AI groups predate explicit edit/pin flags. Preserve them
        # rather than silently rename or replace collections whose history cannot
        # reliably reveal whether a user customized them.
        if "groups" in inspect(conn).get_table_names():
            group_columns = {column["name"] for column in inspect(conn).get_columns("groups")}
            if {"is_user_modified", "auto_created_from", "is_auto_generated"}.issubset(group_columns):
                conn.execute(text(
                    "UPDATE groups SET is_user_modified=1 "
                    "WHERE is_auto_generated=1 AND "
                    "(auto_created_from LIKE 'ai-archive:%' OR auto_created_from='ai')"
                ))
        # The feature_version is part of the vector identity: never mix vectors
        # produced by different AdaFace checkpoints in a global clustering run.
        ada_feature_version = "adaface-ir101-webface12m-hf-027f6149"
        conn.execute(text(
            "UPDATE face_profiles SET centroid=NULL WHERE id IN ("
            "SELECT DISTINCT profile_id FROM face_regions WHERE profile_id IS NOT NULL "
            "AND (COALESCE(feature_model,'') != :feature_version OR feature IS NULL OR length(feature) != 2048))"
        ), {"feature_version": ada_feature_version})
        conn.execute(text(
            "UPDATE face_regions SET "
            "status=CASE WHEN (aligned_crop IS NOT NULL OR COALESCE(aligned_path,'') != '') "
            "THEN 'detected' ELSE 'error' END, "
            "feature=NULL, feature_dim=0, feature_model='', "
            "error=CASE WHEN (aligned_crop IS NOT NULL OR COALESCE(aligned_path,'') != '') "
            "THEN '' ELSE 'Нет выровненного кропа 112×112 для текущей AdaFace-модели. Повторите YuNet-детекцию.' END "
            "WHERE status IN ('detected','clustered') "
            "AND (COALESCE(feature_model,'') != :feature_version OR feature IS NULL OR length(feature) != 2048)"
        ), {"feature_version": ada_feature_version})
        # Keep user labels and confirmations. The worker re-embeds the same regions
        # before recalculating their profile centroids; no profile is deleted.
        conn.execute(text(
            "UPDATE face_regions SET feature_dim=512 "
            "WHERE feature IS NOT NULL AND length(feature)=2048 AND COALESCE(feature_model,'')=:feature_version"
        ), {"feature_version": ada_feature_version})
        conn.execute(text(
            "UPDATE face_regions SET is_single_passerby=is_single "
            "WHERE is_single_passerby=0 AND is_single=1"
        ))
        conn.execute(text(
            "UPDATE face_profiles SET is_single_passerby=is_single "
            "WHERE is_single_passerby=0 AND is_single=1"
        ))

        # FTS5 is optional at the SQLite build level. When available, keep it in sync
        # through triggers; a new index is populated once from the existing archive.
        try:
            existing_fts = conn.execute(text(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='media_search_fts'"
            )).first()
            if not existing_fts:
                conn.execute(text(
                    "CREATE VIRTUAL TABLE media_search_fts USING fts5("
                    "name, path, description, ocr_text, transcript, tokenize='unicode61')"
                ))
                conn.execute(text(
                    "INSERT INTO media_search_fts(rowid,name,path,description,ocr_text,transcript) "
                    "SELECT id,name,path,description,ocr_text,transcript FROM media_files"
                ))
            for trigger_sql in (
                "CREATE TRIGGER IF NOT EXISTS media_search_fts_ai AFTER INSERT ON media_files BEGIN "
                "INSERT INTO media_search_fts(rowid,name,path,description,ocr_text,transcript) "
                "VALUES(new.id,new.name,new.path,new.description,new.ocr_text,new.transcript); END",
                "CREATE TRIGGER IF NOT EXISTS media_search_fts_ad AFTER DELETE ON media_files BEGIN "
                "DELETE FROM media_search_fts WHERE rowid=old.id; END",
                "CREATE TRIGGER IF NOT EXISTS media_search_fts_au AFTER UPDATE OF name,path,description,ocr_text,transcript "
                "ON media_files BEGIN DELETE FROM media_search_fts WHERE rowid=old.id; "
                "INSERT INTO media_search_fts(rowid,name,path,description,ocr_text,transcript) "
                "VALUES(new.id,new.name,new.path,new.description,new.ocr_text,new.transcript); END",
            ):
                conn.execute(text(trigger_sql))
        except Exception as exc:
            logging.getLogger("app.db").warning("SQLite FTS5 unavailable; LIKE search remains active: %s", exc)

        for index_sql in (
            "CREATE INDEX IF NOT EXISTS ix_media_ocr_blocks_media_id ON media_ocr_blocks(media_id)",
            "CREATE INDEX IF NOT EXISTS ix_transcript_segments_media_id ON transcript_segments(media_id)",
            "CREATE INDEX IF NOT EXISTS ix_media_files_nsfw_final_score ON media_files(nsfw_final_score)",
            "CREATE INDEX IF NOT EXISTS ix_media_files_is_raw ON media_files(is_raw)",
            "CREATE INDEX IF NOT EXISTS ix_media_created_type_status ON media_files(created_at, media_type, status)",
            "CREATE INDEX IF NOT EXISTS ix_media_type_nsfw_created ON media_files(media_type, is_nsfw, created_at)",
            "CREATE INDEX IF NOT EXISTS ix_media_status_created ON media_files(status, created_at)",
            "CREATE INDEX IF NOT EXISTS ix_media_nsfw_created ON media_files(is_nsfw, created_at)",
            "CREATE INDEX IF NOT EXISTS ix_media_path_status ON media_files(path, status)",
            "CREATE INDEX IF NOT EXISTS ix_processing_stage_records_file_id ON processing_stage_records(file_id)",
            "CREATE INDEX IF NOT EXISTS ix_group_files_group_file ON group_files(group_id, file_id)",
            "CREATE INDEX IF NOT EXISTS ix_media_events_file_event ON media_events(file_id, event_id)",
            "CREATE INDEX IF NOT EXISTS ix_transcript_media_start ON transcript_segments(media_id, start_seconds)",
        ):
            try:
                conn.execute(text(index_sql))
            except Exception:
                pass

        if 'face_regions' in inspect(conn).get_table_names():
            # create_all does not add indexes when upgrading an existing table.
            for index_sql in (
                "CREATE INDEX IF NOT EXISTS ix_face_regions_profile_id ON face_regions(profile_id)",
                "CREATE INDEX IF NOT EXISTS ix_face_regions_status ON face_regions(status)",
                "CREATE INDEX IF NOT EXISTS ix_face_regions_frame_time ON face_regions(frame_time)",
                "CREATE INDEX IF NOT EXISTS ix_face_regions_is_verified ON face_regions(is_verified)",
                "CREATE INDEX IF NOT EXISTS ix_face_regions_is_single ON face_regions(is_single)",
                "CREATE INDEX IF NOT EXISTS ix_face_regions_keyface_id ON face_regions(keyface_id)",
            ):
                conn.execute(text(index_sql))
            # Legacy Haar detections are never fed into AdaFace or shown in the new UI.
            conn.execute(text("UPDATE face_regions SET status='legacy' WHERE COALESCE(detector_version,'legacy')='legacy' AND status='detected'"))

        # Queue a one-time re-detection for automatically generated observations
        # made by the previous permissive YuNet generation. This replaces legacy
        # false positives using the new confidence/landmark gates while protecting
        # manually named and explicitly verified faces.
        from app.services.face_engine import FACE_DETECTOR_VERSION
        conn.execute(text(
            "INSERT INTO face_scan_jobs (file_id,status,attempts,error,created_at,updated_at) "
            "SELECT DISTINCT media.id,'pending',0,'',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP "
            "FROM media_files AS media "
            "JOIN face_regions AS face ON face.file_id=media.id "
            "WHERE media.media_type IN ('image','video') "
            "AND COALESCE(media.is_missing,0)=0 AND COALESCE(media.is_hidden,0)=0 "
            "AND COALESCE(face.detector_version,'legacy') != :detector_version "
            "AND COALESCE(face.is_verified,0)=0 "
            "AND NOT EXISTS (SELECT 1 FROM face_profiles AS profile "
            "WHERE profile.id=face.profile_id AND profile.manual_name=1) "
            "ON CONFLICT(file_id) DO UPDATE SET "
            "status=CASE WHEN face_scan_jobs.status='processing' THEN 'processing' ELSE 'pending' END, "
            "attempts=CASE WHEN face_scan_jobs.status='processing' THEN face_scan_jobs.attempts ELSE 0 END, "
            "error='',updated_at=CURRENT_TIMESTAMP"
        ), {"detector_version": FACE_DETECTOR_VERSION})

migrate_existing_database()
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _installed_release_version() -> str:
    try:
        manifest = json.loads((PROJECT_ROOT / "version.json").read_text(encoding="utf-8"))
        return str(manifest.get("version") or "unknown") if isinstance(manifest, dict) else "unknown"
    except (OSError, ValueError, TypeError):
        return "unknown"


app = FastAPI(title='GraphSieve API', version=_installed_release_version(), docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(
    CORSMiddleware,
    allow_origins=['http://localhost:5173', 'http://127.0.0.1:5173'],
    allow_credentials=True,
    allow_methods=['GET', 'POST', 'PATCH', 'DELETE', 'OPTIONS'],
    allow_headers=['Authorization', 'Content-Type'],
)
app.include_router(auth_router)
app.include_router(router)
app.include_router(knowledge_graph_router)
app.include_router(mcp_router)

# FastMCP owns both transport protocols and their session lifecycle. HTTP transports
# are localhost-only; remote agents should use the explicitly configured stdio mode.
app.mount('/mcp/streamable', mcp_streamable_http_app())
app.mount('/mcp', mcp_sse_app())

# FastMCP's Streamable HTTP transport keeps a session manager that must be
# entered for the lifetime of the parent FastAPI application. Preserve the
# existing startup/shutdown event handlers and compose their lifespan with it.
_graphsieve_base_lifespan = app.router.lifespan_context


@contextlib.asynccontextmanager
async def _graphsieve_with_mcp_lifespan(application):
    async with contextlib.AsyncExitStack() as stack:
        await stack.enter_async_context(_graphsieve_base_lifespan(application))
        await stack.enter_async_context(mcp_instance.session_manager.run())
        yield


app.router.lifespan_context = _graphsieve_with_mcp_lifespan


@app.middleware('http')
async def security_headers_and_write_roles(request: Request, call_next):
    path = request.url.path
    method = request.method.upper()
    rejection = None
    public_auth_mutations = {'/api/auth/bootstrap', '/api/auth/login', '/api/auth/refresh', '/api/auth/logout'}
    is_context_import = path == '/api/system/context-import'
    is_public_auth = path == '/api/auth/status' or path in public_auth_mutations
    if path.startswith('/api/') and not is_public_auth and not is_context_import and method not in {'GET', 'HEAD', 'OPTIONS'}:
        # Password change and revoking a session are self-service operations for every role.
        # The endpoint itself verifies current password / session ownership. All other writes
        # additionally require owner/admin privileges. Cookies alone never authorize writes.
        segments = path.split('/')
        self_service_mutation = (
            path == '/api/auth/change-password'
            or (method == 'DELETE' and len(segments) == 5 and segments[:4] == ['', 'api', 'auth', 'sessions'])
        )
        token = token_from_request(request, allow_cookie=False)
        if not token:
            rejection = JSONResponse({'detail': 'Для изменения данных нужен авторизованный запрос.'}, status_code=401)
        else:
            try:
                with SessionLocal() as db:
                    resolved = _resolve_token_user(token, db)
                    if not resolved:
                        rejection = JSONResponse({'detail': 'Сессия истекла или отозвана.'}, status_code=401)
                    else:
                        user, _session = resolved
                        if not self_service_mutation and user.role not in {'owner', 'admin'}:
                            rejection = JSONResponse({'detail': 'Это действие доступно только администратору.'}, status_code=403)
            except Exception:
                rejection = JSONResponse({'detail': 'Ошибка проверки прав доступа.'}, status_code=401)
    response = rejection if rejection is not None else await call_next(request)
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'DENY')
    response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    response.headers.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
    response.headers.setdefault('Cross-Origin-Resource-Policy', 'same-origin')
    if path.startswith('/api/') and not path.startswith('/api/map/tiles/'):
        response.headers['Cache-Control'] = 'private, no-store, max-age=0'
    return response


@app.get('/healthz')
def healthz():
    return {'ok': True, 'service': 'GraphSieve'}



PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from update_recovery import (
    detect_server_rollback,
    project_version as read_project_version,
    read_json as read_update_json,
    version_tuple as update_version_tuple,
    write_json_atomic as write_update_json_atomic,
)

UPDATE_CHECK_URL = "https://api.github.com/repos/RomanKarb/GraphSieve/contents/version.json?ref=main"
UPDATE_CHECK_INTERVAL_SECONDS = 30 * 60
update_monitor_task = None


def _read_update_preferences() -> dict:
    path = DATA_DIR / "update_settings.json"
    defaults = {"enabled": True, "mode": "ask"}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            defaults.update(raw)
    except Exception:
        pass
    if defaults.get("mode") not in {"ask", "auto"}:
        defaults["mode"] = "ask"
    defaults["enabled"] = bool(defaults.get("enabled", True))
    return defaults


def _update_state_path() -> Path:
    service_dir = Path(os.environ.get("ROSH_SERVICE_DIR", PROJECT_ROOT / ".runtime" / "service"))
    service_dir.mkdir(parents=True, exist_ok=True)
    return service_dir / "update-state.json"


def _read_update_version_state() -> dict:
    value = read_update_json(_update_state_path(), {})
    return value if isinstance(value, dict) else {}


def _write_update_version_state(patch: dict) -> dict:
    path = _update_state_path()
    current = _read_update_version_state()
    current.update(patch)
    write_update_json_atomic(path, current)
    return current


def _fetch_release_manifest() -> dict:
    request_url = f"{UPDATE_CHECK_URL}&cachebust={time.time_ns()}"
    request = urllib.request.Request(request_url, headers={
        "Accept": "application/vnd.github+json",
        "Cache-Control": "no-cache",
        "User-Agent": "GraphSieve-Updater",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if isinstance(payload, dict) and payload.get("encoding") == "base64" and isinstance(payload.get("content"), str):
        import base64
        payload = json.loads(base64.b64decode(payload["content"]).decode("utf-8"))
    if not isinstance(payload, dict) or not payload.get("version"):
        raise ValueError("Некорректный version.json на GitHub.")
    update_version_tuple(str(payload["version"]))
    return payload


async def _queue_automatic_update(manifest: dict, installed_version: str) -> bool:
    preferences = _read_update_preferences()
    if not preferences["enabled"] or preferences["mode"] != "auto":
        return False

    service_dir = Path(os.environ.get("ROSH_SERVICE_DIR", PROJECT_ROOT / ".runtime" / "service"))
    service_dir.mkdir(parents=True, exist_ok=True)
    request_marker = service_dir / "update.request"
    async with _UPDATE_APPLY_LOCK:
        if request_marker.exists() or (service_dir / "rollback.request").exists():
            return False
        attempt_id = f"{manifest['version']}-{time.time_ns()}"
        latest = str(manifest["version"])
        status_ws = _reserve_update_status_channel()
        prepared = {
            **manifest,
            "attempt_id": attempt_id,
            "previous_version": installed_version,
            "installed_version": installed_version,
            "attempted_version": latest,
            "server_version": latest,
        }
        manifest_path = service_dir / "update.json"
        temporary_manifest = service_dir / f"update.json.{time.time_ns()}.tmp"
        temporary_manifest.write_text(json.dumps(prepared, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary_manifest.replace(manifest_path)
        _write_update_version_state({
            "installed_version": installed_version,
            "previous_version": installed_version,
            "attempted_version": latest,
            "server_version": latest,
            "last_checked_server_version": latest,
            "last_attempt_id": attempt_id,
            "last_update_status": "installing",
            "rollback_pending": False,
            "rollback_offer": None,
        })
        write_update_progress(service_dir, {
            "attempt_id": attempt_id,
            "status": "installing",
            "version": latest,
            "installed_version": installed_version,
            "previous_version": installed_version,
            "server_version": latest,
            "phase": "queued",
            "phase_label": "Подготовка автоматического обновления",
            "message": "Обновление запланировано. Подключаю общий канал прогресса для всех устройств…",
            "progress_percent": 1,
            "started_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "status_ws_port": status_ws["port"],
            "status_ws_token": status_ws["token"],
        })
        _write_update_result({
            "status": "installing",
            "version": latest,
            "installed_version": installed_version,
            "previous_version": installed_version,
            "attempted_version": latest,
            "server_version": latest,
            "attempt_id": attempt_id,
            "started_at": time.time(),
            "message": f"Автоматическое обновление {installed_version} → {latest} принято к установке.",
        })
        await _broadcast_update_installing(
            latest, prepared, attempt_id, "automatic", update_status_ws=status_ws
        )
        try:
            with request_marker.open("x", encoding="ascii") as marker:
                marker.write("requested\\n")
        except FileExistsError:
            _write_update_result({
                "status": "failed",
                "version": latest,
                "installed_version": installed_version,
                "previous_version": installed_version,
                "attempted_version": latest,
                "server_version": latest,
                "attempt_id": attempt_id,
                "message": "Обновление уже было запрошено другим процессом.",
                "completed_at": time.time(),
            })
            write_update_progress(service_dir, {
                "attempt_id": attempt_id,
                "status": "failed",
                "phase": "request_rejected",
                "phase_label": "Обновление не запущено",
                "message": "Другой процесс уже запросил обновление.",
            })
            return False
        try:
            processor.stop()
        except Exception:
            logger.warning("Could not stop active processor before automatic update; supervisor will stop the stack.", exc_info=True)
        return True


async def _update_monitor():
    """Check GitHub immediately after startup, then every 30 minutes."""
    notified_version = ""
    scheduled_version = ""
    while True:
        try:
            preferences = _read_update_preferences()
            if preferences["enabled"]:
                manifest = await asyncio.to_thread(_fetch_release_manifest)
                installed = read_project_version(PROJECT_ROOT)
                latest = str(manifest["version"])
                now = datetime.now(timezone.utc).isoformat()
                prior_state = _read_update_version_state()
                rollback_offer = detect_server_rollback(
                    PROJECT_ROOT,
                    installed_version=installed,
                    server_version=latest,
                    dismissed_server_version=str(prior_state.get("dismissed_server_rollback_version") or ""),
                )
                _write_update_version_state({
                    "installed_version": installed,
                    "server_version": latest,
                    "last_checked_server_version": latest,
                    "last_checked_at": now,
                    "rollback_offer": rollback_offer,
                })

                previous_offer = prior_state.get("rollback_offer") if isinstance(prior_state.get("rollback_offer"), dict) else None
                if rollback_offer:
                    offer_key = (rollback_offer.get("server_version"), rollback_offer.get("installed_version"), rollback_offer.get("restore_version"))
                    previous_key = (previous_offer or {}).get("server_version"), (previous_offer or {}).get("installed_version"), (previous_offer or {}).get("restore_version")
                    if offer_key != previous_key:
                        await hub.publish({
                            "type": "update.server_rollback_detected",
                            "offer": rollback_offer,
                            "retain_key": "system.update.rollback",
                        })

                if update_version_tuple(latest) > update_version_tuple(installed):
                    cached_path = DATA_DIR / "update_available.json"
                    cached_path.parent.mkdir(parents=True, exist_ok=True)
                    cached_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
                    if preferences["mode"] == "auto" and latest != scheduled_version:
                        await hub.publish({
                            "type": "update.auto_scheduled",
                            "version": latest,
                            "release_notes": manifest.get("release_notes", ""),
                            "restart_in_seconds": 300,
                        })
                        await asyncio.sleep(300)

                        current_preferences = _read_update_preferences()
                        if current_preferences["enabled"] and current_preferences["mode"] == "auto":
                            # Re-read GitHub immediately before installing; never install
                            # a release that was superseded or rolled back during the delay.
                            fresh_manifest = await asyncio.to_thread(_fetch_release_manifest)
                            fresh_latest = str(fresh_manifest["version"])
                            current_installed = read_project_version(PROJECT_ROOT)
                            if update_version_tuple(fresh_latest) > update_version_tuple(current_installed):
                                if await _queue_automatic_update(fresh_manifest, current_installed):
                                    scheduled_version = fresh_latest
                    elif preferences["mode"] == "ask" and latest != notified_version:
                        notified_version = latest
                        await hub.publish({
                            "type": "update.available",
                            "version": latest,
                            "release_notes": manifest.get("release_notes", ""),
                            "retain_key": "system.update.available",
                        })
                else:
                    notified_version = ""
                    scheduled_version = ""
                    (DATA_DIR / "update_available.json").unlink(missing_ok=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _app_logger.warning("[SYSTEM_EVENT] GitHub update check failed; keeping the installed version: %s", exc, exc_info=True)
        await asyncio.sleep(UPDATE_CHECK_INTERVAL_SECONDS)

async def _publish_initialization(phase: str, title: str, detail: str, progress: int, state: str = "running"):
    await hub.publish({
        "type": "system.initialization",
        "retain_key": "system.initialization",
        "state": state,
        "phase": phase,
        "title": title,
        "detail": detail,
        "progress": max(0, min(100, int(progress))),
        "updated_at": time.time(),
    })


@app.on_event('startup')
async def startup():
    global update_monitor_task
    _app_logger.info("[SYSTEM_EVENT] GraphSieve backend startup; data_dir=%s; service_dir=%s", DATA_DIR, _service_dir())
    hub.bind(asyncio.get_running_loop())
    await _publish_initialization("starting", "Запуск GraphSieve", "Подготавливаю локальный медиа-сервер…", 3)
    processor.bind_loop(asyncio.get_running_loop())
    await _publish_initialization("configuration", "Загрузка конфигурации", "Читаю настройки моделей, путей и локальных компонентов.", 12)
    config_path = DATA_DIR / 'model_config.json'
    if config_path.exists():
        try:
            stored_config = json.loads(config_path.read_text(encoding='utf-8'))
            # Migrate only the old built-in SigLIP identifiers. User-supplied custom
            # model IDs remain untouched.
            legacy_siglip_ids = {
                "google/siglip-base-patch16-256",
                "google/siglip-base-patch16-256-multilingual",
            }
            if stored_config.get("siglip_model") in legacy_siglip_ids:
                stored_config["siglip_model"] = "google/siglip2-base-patch16-256"
                config_path.write_text(
                    json.dumps(stored_config, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            for key, value in stored_config.items():
                if hasattr(settings, key):
                    setattr(settings, key, value)
        except Exception as exc:
            print(f'[GraphSieve] Не удалось прочитать model_config.json: {exc}')
            await _publish_initialization("configuration_warning", "Настройки загружены с предупреждением", str(exc)[:240], 18)
    await _publish_initialization("recovery", "Восстановление очередей", "Возвращаю незавершённые задачи в очередь после предыдущего запуска.", 28)
    with SessionLocal() as db:
        db.execute(text("UPDATE jobs SET status='queued', stage=CASE WHEN stage IS NULL OR stage='' OR stage='starting' THEN 'queued' ELSE stage END, worker_id='', lease_until=NULL WHERE status='processing'"))
        db.execute(text("UPDATE hash_jobs SET status='pending', worker_id='', lease_until=NULL WHERE status='processing'"))
        db.execute(text("UPDATE visual_embedding_jobs SET status='pending' WHERE status='processing'"))
        db.execute(text("UPDATE nude_detection_jobs SET status='pending' WHERE status='processing'"))
        if 'face_scan_jobs' in inspect(db.connection()).get_table_names():
            db.execute(text("UPDATE face_scan_jobs SET status='pending', error='' WHERE status='processing'"))
        # YuNet/AdaFace may have been interrupted after claiming stage 8. Reset only
        # active journal records; terminal completed/failed records remain durable.
        if 'processing_stage_records' in inspect(db.connection()).get_table_names():
            db.execute(text(
                "UPDATE processing_stage_records "
                "SET status='pending', completed_at=NULL, "
                "message='Этап 8 восстановлен после перезапуска; ожидает продолжения.' "
                "WHERE stage_index=8 AND status='processing'"
            ))
        # Recover every incomplete primary hash, not only a missing SHA-256.
        # This covers older databases where XXH3, the content fingerprint or the
        # hash_status flag was never committed after an interrupted worker run.
        missing_core_sql = "(sha256 IS NULL OR sha256 = '' OR fast_hash IS NULL OR fast_hash = '' OR content_fingerprint IS NULL OR content_fingerprint = '' OR hash_status != 'done')"
        db.execute(text(f"UPDATE media_files SET hash_status='pending' WHERE is_missing=0 AND {missing_core_sql}"))
        db.execute(text(f"UPDATE hash_jobs SET status='pending', attempts=0, error='', retry_after=NULL, lease_until=NULL, worker_id='', perceptual_only=0 WHERE status!='processing' AND file_id IN (SELECT id FROM media_files WHERE is_missing=0 AND {missing_core_sql})"))
        db.execute(text(f"INSERT OR IGNORE INTO hash_jobs (file_id, status, attempts, queue_ai, perceptual_only, error, worker_id, created_at, updated_at) SELECT id, 'pending', 0, 0, 0, '', '', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP FROM media_files WHERE is_missing=0 AND {missing_core_sql}"))
        # Retry only AI jobs failed by the old undefined pHash call, and only
        # when the underlying file already has complete primary hashes. Files
        # with missing hashes are retried by HashWorker after its backfill.
        phash_nameerror_file_sql = """SELECT j.file_id FROM jobs j
            JOIN media_files m ON m.id=j.file_id
            WHERE j.status='error'
              AND lower(j.error) LIKE '%perceptual_hash%not defined%'
              AND m.is_missing=0 AND m.hash_status='done'
              AND m.sha256 IS NOT NULL AND m.sha256!=''
              AND m.fast_hash IS NOT NULL AND m.fast_hash!=''
              AND m.content_fingerprint IS NOT NULL AND m.content_fingerprint!=''"""
        db.execute(text(f"UPDATE media_files SET status='queued', stage='queued', progress=0, error='' WHERE id IN ({phash_nameerror_file_sql})"))
        db.execute(text(f"UPDATE jobs SET status='queued', stage='queued', error='', attempts=0, retry_after=NULL, lease_until=NULL, worker_id='', heartbeat_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP WHERE status='error' AND lower(error) LIKE '%perceptual_hash%not defined%' AND file_id IN ({phash_nameerror_file_sql})"))
        db.execute(text("UPDATE media_files SET status='queued', stage='queued', progress=0 WHERE status='processing'"))
        db.execute(text("UPDATE catalogs SET scan_status='interrupted', scan_error='Сканирование было прервано перезапуском приложения' WHERE scan_status='scanning'"))
        has_jobs = db.scalar(select(models.Job.id).where(models.Job.status == 'queued').limit(1))
        # A previous process may have crashed after stage 7 committed but before
        # the separate stage-8 queue and final archive grouping were dispatched.
        has_completed_stage7 = db.scalar(
            select(models.Job.id)
            .join(models.MediaFile, models.MediaFile.id == models.Job.file_id)
            .where(
                models.Job.status == "completed",
                models.MediaFile.status.in_(("completed", "processing", "error")),
                models.MediaFile.analysis_fingerprint != "",
                models.MediaFile.is_missing.is_(False),
                models.MediaFile.is_hidden.is_(False),
                models.MediaFile.media_type.in_(("image", "video")),
            )
            .limit(1)
        )
        db.commit()
    await _publish_initialization("workers", "Запуск обработчиков", "Поднимаю главный конвейер обработки и вспомогательные индексы.", 48)
    hash_worker.start(asyncio.get_running_loop())
    _app_logger.info("[SYSTEM_EVENT] Hash worker start requested.")
    if settings.enable_siglip and module_registry.is_enabled('siglip'):
        try:
            queued_visual = visual_worker.enqueue_all()
            if queued_visual:
                _app_logger.info(
                    "Queued %s missing or stale SigLIP visual embeddings at startup",
                    queued_visual,
                )
        except Exception:
            _app_logger.warning(
                "SigLIP visual-index startup backfill could not be queued",
                exc_info=True,
            )
    visual_worker.start()
    if settings.enable_nudenet:
        try:
            queued_nude = nude_worker.enqueue_all()
            if queued_nude:
                _app_logger.info(
                    "Queued %s existing media for the current NudeNet/18+ scoring revision",
                    queued_nude,
                )
        except Exception:
            _app_logger.warning(
                "NudeNet scoring-revision startup backfill could not be queued",
                exc_info=True,
            )
    nude_worker.start()
    _app_logger.info(
        "[SYSTEM_EVENT] Auxiliary enrichment workers started: visual=%s nude=%s; stage 8 is owned by the unified Processing Worker (enabled=%s).",
        bool(settings.enable_siglip and module_registry.is_enabled("siglip")),
        bool(settings.enable_nudenet),
        bool(settings.enable_face_detection),
    )
    if has_jobs or has_completed_stage7:
        processor.start()
        _app_logger.info(
            "[SYSTEM_EVENT] AI processor start requested: queued_jobs=%s completed_stage7_backlog=%s.",
            bool(has_jobs), bool(has_completed_stage7),
        )
    await _publish_initialization("services", "Запуск фоновых служб", "Подключаю наблюдатель каталогов, резервное копирование и монитор обновлений.", 72)
    # A process restart may interrupt a large dependency download. The install
    # journal is persisted outside the process; restart any job left in 'running'.
    def publish_install_recovery(module_id, line):
        hub.publish_threadsafe({'type':'module.install.log','module_id':module_id,'line':str(line)})
        state=module_registry.install_state.get(module_id,{})
        hub.publish_threadsafe({'type':'module.install.progress','module_id':module_id,'installation':{k:v for k,v in state.items() if k in {'status','progress','eta_seconds','phase','error','updated_at'}}})
    asyncio.create_task(asyncio.to_thread(module_registry.resume_interrupted_install,publish_install_recovery))
    watcher.start(asyncio.get_running_loop())
    backup_service.start()
    _app_logger.info("[SYSTEM_EVENT] Background services started: watcher=%s backups=%s.", bool(settings.monitor_folders), True)
    update_monitor_task = asyncio.create_task(_update_monitor())
    print(f'[GraphSieve] Data directory: {DATA_DIR}')
    print(f'[GraphSieve] Vector store: {processor.vectors.mode}')
    print(f'[GraphSieve] Graph DB: {"connected" if processor.graph.conn else processor.graph.error}')
    await _publish_initialization("ready", "GraphSieve готов", "Медиа-сервер запущен. Можно открывать библиотеку и работать с архивом.", 100, "complete")


@app.on_event('shutdown')
async def shutdown():
    if update_monitor_task:
        update_monitor_task.cancel()
    hash_worker.stop()
    visual_worker.stop()
    nude_worker.stop()
    watcher.stop()
    if processor.running:
        processor.stop()
        # Give the event loop one turn to deliver the processor cancellation
        # before the final synchronous drain of queued vector writes.
        await asyncio.sleep(0)
    try:
        # Drain the bounded Qdrant upsert buffer before closing the local service.
        processor.vectors.flush()
    except Exception as exc:
        print(f'[GraphSieve] Qdrant flush during shutdown failed: {exc}')


@app.websocket('/ws/status')
async def status_socket(ws: WebSocket):
    token = ws.query_params.get('token', '')
    try:
        with SessionLocal() as db:
            if not token or not _resolve_token_user(token, db):
                await ws.close(code=4401)
                return
    except Exception:
        await ws.close(code=4401)
        return
    await ws.accept()
    try:
        while True:
            from app.workers.hash_worker import hash_worker
            # The only numbered-pipeline owner is Processor. Stage-8 details
            # are projected into its live state rather than a second worker socket.
            face_current = face_worker.current if face_worker.running else None
            live_current = face_current or processor.current
            await ws.send_json({'running': processor.running or hash_worker.current is not None or (processor.paused and hash_worker.paused),
                                'paused': processor.paused and hash_worker.paused,
                                'ai_paused': processor.paused, 'hash_paused': hash_worker.paused,
                                'hash_running': bool(hash_worker._thread and hash_worker._thread.is_alive()),
                                'hash_current': hash_worker.current,
                                'pipeline_worker': 'processor',
                                'stop_requested': processor.stop_requested, 'current': live_current})
            await asyncio.sleep(1)
    except WebSocketDisconnect:
        pass


@app.websocket('/ws/live')
async def live_socket(ws: WebSocket):
    token = ws.query_params.get('token', '')
    try:
        with SessionLocal() as db:
            if not token or not _resolve_token_user(token, db):
                await ws.close(code=4401); return
    except Exception:
        await ws.close(code=4401); return
    await ws.accept(); await hub.add(ws)
    try:
        await ws.send_json({'type': 'connected'})
        while True:
            await asyncio.sleep(30)
            await hub.send(ws, {'type': 'heartbeat'})
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        hub.remove(ws)

@app.post('/api/system/context-import')
async def context_import(request: Request):
    import hmac, ipaddress
    client_host = request.client.host if request.client else ''
    try:
        if not ipaddress.ip_address(client_host).is_loopback:
            raise HTTPException(403, 'Интеграция Проводника доступна только с этого компьютера.')
    except ValueError:
        raise HTTPException(403, 'Интеграция Проводника доступна только с этого компьютера.')
    configured_service_dir = os.environ.get("ROSH_SERVICE_DIR")
    service_dir = Path(configured_service_dir).expanduser().resolve() if configured_service_dir else (Path(__file__).resolve().parents[2] / ".runtime" / "service")
    key_path = service_dir / "context-menu.key"
    try:
        expected = key_path.read_text(encoding="ascii").strip()
    except OSError:
        raise HTTPException(503, "Интеграция Проводника не настроена. Переустанови её в настройках GraphSieve.")
    provided_key = request.headers.get("x-graphsieve-context-key") or request.headers.get("x-rosh-context-key", "")
    if not expected or not hmac.compare_digest(expected, provided_key):
        raise HTTPException(401, "Ключ интеграции GraphSieve недействителен.")
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(400, "Некорректный JSON от интеграции Проводника.") from exc
    paths = payload.get("paths") if isinstance(payload, dict) else None
    if not isinstance(paths, list) or not paths:
        raise HTTPException(400, "Проводник не передал выбранные файлы или каталоги.")

    from sqlalchemy import select
    from app.db.models import Catalog, MediaFile
    from app.services.watcher import watcher
    from app.workers.hash_worker import hash_worker
    from app.api.routes import _schedule_catalog_scan

    configured_extensions = {
        item.strip().lower()
        for item in settings.scan_extensions.split(",")
        if item.strip()
    }
    supported_extensions = IMAGE_EXT | VIDEO_EXT | AUDIO_EXT
    allowed = supported_extensions.intersection(configured_extensions) or supported_extensions
    dirs: list[dict] = []
    files: list[dict] = []
    errors: list[dict] = []
    skipped = 0

    with SessionLocal() as db:
        for raw in paths[:500]:
            try:
                raw_value = str(raw or "").strip().strip('"')
                if not raw_value:
                    errors.append({"path": str(raw), "error": "Пустой путь от Проводника"})
                    continue
                path = Path(raw_value).expanduser()
                if not path.exists():
                    errors.append({"path": raw_value, "error": "Путь не существует или недоступен"})
                    continue

                if path.is_dir():
                    resolved = str(path.resolve())
                    item = db.scalar(select(Catalog).where(Catalog.path == resolved))
                    if item is None:
                        item = Catalog(
                            path=resolved,
                            name=path.name or resolved,
                            recursive=True,
                            watch=False,
                        )
                        db.add(item)
                        db.flush()
                    item.scan_status = "scanning"
                    dirs.append({"id": item.id, "path": resolved, "name": item.name})
                    continue

                if not path.is_file():
                    errors.append({"path": raw_value, "error": "Выбранный объект не является обычным файлом или каталогом"})
                    continue

                extension = path.suffix.lower()
                media_type = media_type_for_extension(extension)
                if extension not in allowed or media_type is None:
                    errors.append({
                        "path": raw_value,
                        "error": f"Формат {extension or '(без расширения)'} не поддерживается импортом GraphSieve",
                    })
                    continue

                resolved = str(path.resolve())
                if db.scalar(select(MediaFile.id).where(MediaFile.path == resolved)):
                    skipped += 1
                    continue

                stat_result = path.stat()
                media = MediaFile(
                    path=resolved,
                    name=path.name,
                    extension=extension,
                    media_type=media_type,
                    is_raw=extension in RAW_EXT,
                    size=stat_result.st_size,
                    mtime=stat_result.st_mtime,
                    status="queued",
                )
                db.add(media)
                db.flush()
                hash_worker.enqueue(
                    db,
                    media,
                    queue_ai=bool(settings.auto_ai_analysis),
                )
                files.append({
                    "id": media.id,
                    "path": resolved,
                    "name": media.name,
                    "media_type": media_type,
                })
            except Exception as exc:
                logger.exception("Explorer import failed for path=%r", raw)
                errors.append({"path": str(raw), "error": str(exc)[:800]})

        db.commit()

    if files:
        hash_worker.wake()
    for catalog in dirs:
        _schedule_catalog_scan(catalog["id"])
    watcher.refresh()
    await hub.publish({
        "type": "library.changed",
        "reason": "explorer-import",
        "catalogs": dirs,
        "files": files,
    })
    return {
        "ok": True,
        "catalogs": dirs,
        "files": files,
        "skipped": skipped,
        "errors": errors,
    }