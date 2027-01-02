# SPDX-License-Identifier: GPL-3.0-only
import json, os, re, asyncio, sys, time, subprocess, shutil, logging, tempfile, threading, math, secrets, socket
import httpx
from datetime import datetime, timedelta
from collections import defaultdict
from typing import Any
from pathlib import Path
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, UploadFile, File, Form
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from sqlalchemy import select, func, or_, and_, case, cast, Integer, text as sql_text
from sqlalchemy.exc import IntegrityError
from app.db.database import get_db, SessionLocal
from app.db.models import Catalog, MediaFile, Group, GroupFile, Job, HashJob, Event, MediaEvent, FaceRegion, FaceProfile, MediaOCRBlock, MediaObjectBox, TranscriptSegment, IgnoredFace, FaceScanJob, ProcessingStageRecord, VisualEmbeddingJob, NudeDetectionJob, User, GroupPermission, GroupUnlock, AdultUnlock, AdultMediaUnlock, AdultSettingsUnlock, UnlockAttempt, HiddenAlbumPermission, HiddenAlbumUnlock, ArchiveGroupingState, AnalyticsSettings, ProcessingAnalyticsBucket
from app.workers.processor import processor, IMAGE, VIDEO, AUDIO
from app.services.archive_grouping import archive_grouping_scope_key, archive_grouping_catalog_scopes
from app.services.search_utils import fts_has_results as _fts_has_results
from app.services.similarity import capture_datetime, hybrid_similarity, parse_perceptual_hash, perceptual_hash_distances
from app.services.ai import OllamaService, normalize_ollama_model_name, ollama_model_matches, ollama_error_message
from app.services.stores import GraphStore
from app.core.config import settings, resolve_data_path
from app.services.watcher import watcher
from app.services.content_access import current_session_id, media_adult_state, group_adult_state, safe_media_payload, _has_adult_marker
from app.services.group_management import delete_all_groups as delete_all_groups_service
from app.services.database_performance import load_database_settings, save_database_settings, database_storage_stats, optimize_database_storage, graph_resync_status, mark_graph_resync_queued, rebuild_graph_background
from app.services.policy import public_config, save_config, apply_preset, PRESETS, POLICY_KEYS, MODEL_KEYS
from app.services.runtime_config_guard import (
    ANALYSIS_RUNTIME_KEYS, pending_config_snapshot, runtime_guard_status,
    stage_runtime_config_changes,
)
from app.services.realtime import hub

from app.services.discovery import discovery
from app.services.modules import module_registry
from app.services.backups import backup_service
from app.services.processing_stage_summary import processing_stage_rows_query
from app.services.analytics import (
    get_analytics_settings, save_analytics_settings, analytics_summary,
    estimate_operation_seconds, estimate_image_ocr_stage_seconds,
    fallback_operation_seconds, merge_estimation_buckets,
    file_size_bucket, media_duration_bucket, reset_analytics_data,
    stage_sample_is_after_reset,
)
from app.services.system_notifications import get_notification_settings, save_notification_settings
from app.workers.hash_worker import hash_worker
from app.workers.face_worker import face_worker, create_face_profile, recompute_profile_centroid
from app.services.face_engine import ensure_face_models, face_models_status, _persist_lock
from app.services.face_stage import face_observation_key
from app.services.face_cleanup import clear_face_data_for_media, prune_orphaned_face_crops
from app.services.processing_scope import processing_scope, catalog_path_filter, catalog_id_for_path
from app.security.auth import require_user, require_admin, password_hasher, token_from_request, decode_access_token

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
from update_progress import (
    ACTIVE_STATUSES as UPDATE_ACTIVE_STATUSES,
    TERMINAL_STATUSES as UPDATE_TERMINAL_STATUSES,
    public_update_progress,
    read_update_progress,
    write_update_progress,
)

logger=logging.getLogger(__name__)
_frontend_log_lock = threading.Lock()
router=APIRouter(prefix='/api', dependencies=[Depends(require_user)])

def _publish_adult_access_changed(actor, unlocked: bool):
    """Broadcast adult-access changes without making websocket availability part of API success."""
    try:
        hub.publish_threadsafe({
            "type": "adult.access.changed",
            "user_id": int(actor.id),
            "unlocked": bool(unlocked),
            "updated_at": time.time(),
        })
    except Exception:
        logger.debug("Could not publish adult access change.", exc_info=True)


def _publish_settings_updated(keys, source="settings"):
    try:
        hub.publish_threadsafe({
            "type": "settings.updated",
            "source": str(source),
            "keys": sorted(str(key) for key in (keys or [])),
            "updated_at": time.time(),
        })
    except Exception:
        logger.debug("Could not publish settings.updated websocket event.", exc_info=True)

_UPDATE_APPLY_LOCK = asyncio.Lock()



def _sync_person_index(profile_id:int, name:str, media_ids:list[int]) -> None:
    """Refresh Kùzu Person links and Qdrant payload after the API response."""
    try:
        with _persist_lock:
            processor.graph.rename_person(str(profile_id),name,media_ids)
            with SessionLocal() as db:
                for media_id in media_ids:
                    current_people=db.scalars(
                        select(FaceProfile).join(FaceRegion,FaceRegion.profile_id==FaceProfile.id)
                        .where(FaceRegion.file_id==media_id,FaceProfile.name!='').distinct()
                    ).all()
                    payload_people=[{"id":str(person.id),"name":person.name} for person in current_people]
                    try:
                        processor.vectors.update_payload(media_id,{
                            "people":payload_people,"people_names":[person["name"] for person in payload_people]
                        })
                    except Exception as exc:
                        logger.warning("Qdrant people payload sync failed for media %s: %s",media_id,exc)
    except Exception as exc:
        logger.warning("Person graph/index synchronization failed for profile %s: %s",profile_id,exc)


def _sync_group_index(group_id:int, name:str) -> None:
    """Refresh group graph nodes and Qdrant metadata without re-embedding media."""
    try:
        with _persist_lock:
            processor.graph.rename_group(str(group_id),name)
            with SessionLocal() as db:
                linked_ids=db.scalars(select(GroupFile.file_id).where(GroupFile.group_id==group_id)).all()
                for media_id in linked_ids:
                    current_groups=db.scalars(
                        select(Group).join(GroupFile,GroupFile.group_id==Group.id)
                        .where(GroupFile.file_id==media_id)
                    ).all()
                    values=[{"id":str(item.id),"name":item.name,"kind":item.kind} for item in current_groups]
                    try:
                        processor.vectors.update_payload(media_id,{
                            "groups":values,"group_names":[item["name"] for item in values],
                            "ai_groups":[item["name"] for item in values if item["kind"]=="semantic"]
                        })
                        processor.graph.add_multimodal_context(str(media_id),groups=values)
                    except Exception as exc:
                        logger.warning("Group index sync failed for media %s: %s",media_id,exc)
    except Exception as exc:
        logger.warning("Group graph/index synchronization failed for group %s: %s",group_id,exc)


def _assert_face_stage_mutable():
    """Reject all profile/region mutations while the unified stage-eight job is active."""
    state = face_worker.status()
    if state.get("stage8_active") or state.get("stage8_state") == "processing":
        raise HTTPException(
            409,
            "Полный ИИ-анализ и группировка лиц выполняются. Изменение профилей временно заблокировано.",
        )


def _face_mutation_guard(endpoint):
    """Serialize face corrections and reject them while stage 8 owns the face database."""
    from functools import wraps
    @wraps(endpoint)
    def guarded(*args, **kwargs):
        _assert_face_stage_mutable()
        with _persist_lock, face_worker._mutation_lock:
            # Recheck after acquiring the same locks used by FaceWorker. This closes
            # the race where stage 8 starts while an HTTP request is waiting.
            _assert_face_stage_mutable()
            return endpoint(*args, **kwargs)
    return guarded
from app.api.map_routes import map_router
router.include_router(map_router)

def _verify_unlock_password(db: Session, scope_key: str, stored_hash: str | None, supplied: str, invalid_message: str) -> None:
    """Verify a protected-area password with persistent brute-force throttling."""
    from datetime import timedelta
    if not stored_hash:
        raise HTTPException(409, 'Пароль для этой защищённой области ещё не установлен.')
    now = datetime.utcnow()
    attempt = db.get(UnlockAttempt, scope_key)
    if attempt and attempt.locked_until and attempt.locked_until > now:
        seconds = max(1, int((attempt.locked_until - now).total_seconds()))
        raise HTTPException(429, f'Слишком много неверных попыток. Повтори через {seconds} сек.')
    try:
        password_hasher.verify(stored_hash, supplied)
    except Exception:
        if attempt is None:
            attempt = UnlockAttempt(scope_key=scope_key, failed_attempts=0)
            db.add(attempt)
        attempt.failed_attempts = int(attempt.failed_attempts or 0) + 1
        attempt.updated_at = now
        if attempt.failed_attempts >= 5:
            attempt.locked_until = now + timedelta(minutes=15)
            db.commit()
            raise HTTPException(429, 'Пять неверных попыток. Разблокировка пароля через 15 минут.')
        db.commit()
        raise HTTPException(401, invalid_message)
    if attempt:
        attempt.failed_attempts = 0
        attempt.locked_until = None
        attempt.updated_at = now
        db.commit()


def _service_dir() -> Path:
    configured = os.environ.get('ROSH_SERVICE_DIR')
    if configured:
        return Path(configured).expanduser().resolve()
    project_root = Path(os.environ.get('ROSH_PROJECT_ROOT') or Path(__file__).resolve().parents[3])
    return project_root / '.runtime' / 'service'



def _reserve_update_status_channel() -> dict:
    """Reserve a LAN-reachable, per-attempt WebSocket channel for every authenticated client."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as status_socket:
        status_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        status_socket.bind(("0.0.0.0", 0))
        port = int(status_socket.getsockname()[1])
    return {"port": port, "token": secrets.token_urlsafe(36), "path": "/ws"}


async def _broadcast_update_installing(
    version: str,
    manifest: dict,
    attempt_id: str,
    source: str,
    *,
    update_status_ws: dict | None = None,
) -> None:
    """Notify every authenticated client and give it the same live progress channel."""
    from app.services.realtime import hub
    event = {
        "type": "update.installing",
        "version": str(version),
        "release_notes": str(manifest.get("release_notes") or ""),
        "attempt_id": str(attempt_id),
        "source": "automatic" if source == "automatic" else "manual",
    }
    if isinstance(update_status_ws, dict):
        port = int(update_status_ws.get("port") or 0)
        token = str(update_status_ws.get("token") or "")
        if 1 <= port <= 65535 and len(token) >= 24:
            event["update_status_ws"] = {
                "port": port,
                "token": token,
                "path": str(update_status_ws.get("path") or "/ws"),
            }
    await hub.publish(event)




def _write_update_result(payload: dict) -> Path:
    """Atomically persist update lifecycle state for clients reconnecting after restart."""
    service_dir = _service_dir()
    service_dir.mkdir(parents=True, exist_ok=True)
    target = service_dir / "update-result.json"
    temporary = target.with_name(target.name + f".{time.time_ns()}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def _project_root() -> Path:
    return Path(os.environ.get('ROSH_PROJECT_ROOT') or Path(__file__).resolve().parents[3]).resolve()


def _verified_service_process(pid: object, role: str) -> bool:
    """Only trust PIDs whose command line and working directory belong to this checkout."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        import psutil
        process = psutil.Process(pid)
        if not process.is_running() or process.status() == psutil.STATUS_ZOMBIE:
            return False
        command = ' '.join(process.cmdline()).casefold().replace('\\', '/')
        cwd = Path(process.cwd()).resolve()
        root = _project_root()
        cwd_text = os.path.normcase(str(cwd))
        root_text = os.path.normcase(str(root))
        if os.path.commonpath([cwd_text, root_text]) != root_text:
            return False
        if role == 'manager':
            return 'service.py' in command and 'serve' in command
        if role == 'backend':
            return Path(cwd).name.casefold() == 'backend' and ('uvicorn' in command or 'app.main:app' in command)
        if role == 'frontend':
            return Path(cwd).name.casefold() == 'frontend' and 'preview' in command and ('vite' in command or 'vite.js' in command)
    except Exception:
        return False
    return False


def _find_verified_service_pid(role: str) -> int | None:
    """Find a process belonging to this checkout if state.json contains stale PIDs."""
    try:
        import psutil
        for process in psutil.process_iter(['pid']):
            pid = process.info.get('pid')
            if _verified_service_process(pid, role):
                return int(pid)
    except Exception:
        return None
    return None


def _terminate_verified_process(pid: object, role: str) -> bool:
    if not _verified_service_process(pid, role):
        return False
    try:
        if os.name == 'nt':
            result = subprocess.run(
                ['taskkill', '/PID', str(pid), '/T', '/F'],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), timeout=12, check=False,
            )
            return result.returncode == 0
        import psutil
        process = psutil.Process(int(pid))
        children = process.children(recursive=True)
        for child in reversed(children):
            try: child.terminate()
            except psutil.Error: pass
        try: process.terminate()
        except psutil.Error: pass
        _gone, alive = psutil.wait_procs([*children, process], timeout=4)
        for item in alive:
            try: item.kill()
            except psutil.Error: pass
        return True
    except Exception:
        return False


def _cleanup_orphaned_stack(frontend_pid: object, backend_pid: object, backend_is_current: bool) -> None:
    """Delayed cleanup so the HTTP response is delivered before killing its own proxy."""
    _terminate_verified_process(frontend_pid, 'frontend')
    if backend_is_current:
        os._exit(0)
    _terminate_verified_process(backend_pid, 'backend')


def _read_service_state() -> dict:
    path = _service_dir() / 'state.json'
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        state = {}
    manager_pid = state.get('manager_pid')
    manager_alive = _verified_service_process(manager_pid, 'manager')
    if not manager_alive:
        try:
            manager_pid = int((_service_dir() / 'manager.pid').read_text(encoding='ascii').strip())
            manager_alive = _verified_service_process(manager_pid, 'manager')
        except Exception:
            manager_pid = state.get('manager_pid')
    backend_alive = _verified_service_process(state.get('backend_pid'), 'backend')
    frontend_alive = _verified_service_process(state.get('frontend_pid'), 'frontend')
    state['manager_pid'] = manager_pid
    state['manager_alive'] = manager_alive
    state['backend_alive'] = backend_alive
    state['frontend_alive'] = frontend_alive
    state['orphaned'] = bool((backend_alive or frontend_alive) and not manager_alive)
    stop_file = _service_dir() / 'stop.request'
    restart_file = _service_dir() / 'restart.request'
    state['stopping'] = bool(state.get('stopping') or stop_file.exists())
    state['restart_requested'] = restart_file.exists()
    state['running'] = bool((state.get('running') and manager_alive) or backend_alive or frontend_alive)
    return state


def _context_menu_definitions(pythonw: str, sender: str, service_dir: str) -> list[tuple[str, str, str]]:
    """Build shell verbs with explicit argument names and correctly quoted paths."""
    py = '"' + str(pythonw) + '"'
    script = '"' + str(sender) + '"'
    service_arg = '--service-dir "' + str(service_dir) + '"'
    return [
        (
            r"Software\Classes\Directory\shell\GraphSieve",
            f'{py} {script} {service_arg} --folder "%1"',
            "Добавить папку в GraphSieve",
        ),
        (
            r"Software\Classes\Directory\Background\shell\GraphSieve",
            f'{py} {script} {service_arg} --folder "%V"',
            "Добавить текущую папку в GraphSieve",
        ),
        (
            r"Software\Classes\*\shell\GraphSieve",
            f'{py} {script} {service_arg} --path "%1"',
            "Добавить в GraphSieve",
        ),
    ]


def _context_menu_roots() -> list[str]:
    """Current GraphSieve keys plus the old RoSH Memory keys for clean upgrades."""
    current = [
        r"Software\Classes\Directory\shell\GraphSieve",
        r"Software\Classes\Directory\Background\shell\GraphSieve",
        r"Software\Classes\*\shell\GraphSieve",
    ]
    legacy = [
        r"Software\Classes\Directory\shell\RoSHMemory",
        r"Software\Classes\Directory\Background\shell\RoSHMemory",
        r"Software\Classes\SystemFileAssociations\image\shell\RoSHMemory",
        r"Software\Classes\SystemFileAssociations\video\shell\RoSHMemory",
    ]
    return current + legacy


def _notify_shell_associations_changed() -> None:
    if os.name == "nt":
        try:
            import ctypes
            # SHCNE_ASSOCCHANGED | SHCNF_IDLIST: force Explorer to reload shell verbs.
            ctypes.windll.shell32.SHChangeNotify(0x08000000, 0x0000, None, None)
        except Exception:
            logger.debug("Could not notify Explorer about updated context-menu verbs.", exc_info=True)


def _context_menu_status() -> dict:
    if os.name != "nt":
        return {"supported": False, "installed": False, "items": 0, "message": "Контекстное меню доступно только в Windows."}
    try:
        import winreg
        current_roots = _context_menu_roots()[:3]
        installed = 0
        for root in current_roots:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, root + r"\command") as key:
                    command, _ = winreg.QueryValueEx(key, None)
                    if command:
                        installed += 1
            except OSError:
                pass
        legacy_present = False
        for root in _context_menu_roots()[3:]:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, root):
                    legacy_present = True
                    break
            except OSError:
                continue
        return {
            "supported": True,
            "installed": installed == len(current_roots),
            "items": installed,
            "total": len(current_roots),
            "legacy_keys_present": legacy_present,
        }
    except Exception as exc:
        return {"supported": True, "installed": False, "items": 0, "total": 3, "error": str(exc)}


def _delete_registry_tree(winreg, root: str) -> None:
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            root,
            0,
            winreg.KEY_READ | winreg.KEY_WRITE,
        ) as key:
            while True:
                try:
                    child = winreg.EnumKey(key, 0)
                except OSError:
                    break
                _delete_registry_tree(winreg, root + "\\" + child)
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, root)
    except OSError:
        pass


def _install_context_menu() -> dict:
    if os.name != "nt":
        raise HTTPException(400, "Контекстное меню можно установить только в Windows.")
    import secrets
    import winreg

    project_root = _project_root()
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.exists():
        pythonw = Path(sys.executable)
    sender = project_root / "desktop" / "windows" / "send_folder.py"
    if not sender.is_file():
        raise HTTPException(500, f"Не найден обработчик Проводника: {sender}")

    service_dir = _service_dir()
    service_dir.mkdir(parents=True, exist_ok=True)
    key_file = service_dir / "context-menu.key"
    secret = secrets.token_urlsafe(48)
    temp_key = key_file.with_suffix(".key.tmp")
    temp_key.write_text(secret, encoding="ascii")
    temp_key.replace(key_file)
    try:
        import subprocess
        subprocess.run(
            [
                "icacls", str(key_file), "/inheritance:r", "/grant:r",
                f'{os.environ.get("USERNAME", "%USERNAME%")}:(R)',
            ],
            capture_output=True,
            timeout=10,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        logger.warning("Could not tighten context integration key ACL.", exc_info=True)

    for root, command, label in _context_menu_definitions(str(pythonw), str(sender), str(service_dir)):
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, root, 0, winreg.KEY_WRITE) as key:
            winreg.SetValueEx(key, None, 0, winreg.REG_SZ, label)
            winreg.SetValueEx(key, "Icon", 0, winreg.REG_SZ, "shell32.dll,3")
            # This verb deliberately handles one Explorer item per invocation.
            # It avoids Explorer invoking a legacy command with an empty/partial
            # selection; multiple items can be sent in separate invocations.
            winreg.SetValueEx(key, "MultiSelectModel", 0, winreg.REG_SZ, "Single")
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER,
            root + r"\command",
            0,
            winreg.KEY_WRITE,
        ) as key:
            winreg.SetValueEx(key, None, 0, winreg.REG_SZ, command)

    # Remove stale duplicate RoSHMemory verbs so Windows cannot invoke the old
    # handler after the new GraphSieve command has been installed.
    for root in _context_menu_roots()[3:]:
        _delete_registry_tree(winreg, root)
    _notify_shell_associations_changed()
    return _context_menu_status()


def _uninstall_context_menu() -> dict:
    if os.name != "nt":
        return _context_menu_status()
    import winreg
    for root in _context_menu_roots():
        _delete_registry_tree(winreg, root)
    try:
        (_service_dir() / "context-menu.key").unlink(missing_ok=True)
    except OSError:
        pass
    _notify_shell_associations_changed()
    return _context_menu_status()


def media_dict(f, adult_state: str = "safe"):
    if adult_state == "locked":
        return safe_media_payload(f, adult_state)
    try:
        stored_metadata = json.loads(getattr(f, "source_metadata", "{}") or "{}")
        if not isinstance(stored_metadata, dict):
            stored_metadata = {}
    except (TypeError, ValueError):
        stored_metadata = {}
    timeline_date=f.taken_at
    timeline_source=f.date_source or 'unknown'
    if timeline_date is None and f.mtime:
        try:
            timeline_date=datetime.fromtimestamp(float(f.mtime))
            timeline_source='filesystem_mtime'
        except (TypeError, ValueError, OSError):
            timeline_date=None
    if timeline_date is None:
        timeline_date=f.created_at
        if timeline_date is not None: timeline_source='imported_at'
    return {"id":f.id,"path":f.path,"name":f.name,"extension":f.extension,"media_type":f.media_type,"size":f.size,
        "status":f.status,"stage":f.stage,"progress":f.progress,"description":f.description,"analysis_quality":getattr(f,"analysis_quality","complete"),"analysis_error":getattr(f,"analysis_error",""),"transcript":f.transcript,
        "ocr_text":f.ocr_text,"tags":json.loads(f.tags or '[]'),"objects":json.loads(f.objects or '[]'),"scene":f.scene,
        "nsfw_nudenet_score":float(getattr(f,"nsfw_nudenet_score",0) or 0),
        "nsfw_llm_score":float(getattr(f,"nsfw_llm_score",0) or 0),
        "nsfw_final_score":float(getattr(f,"nsfw_final_score",0) or 0),
        "is_nsfw":bool(getattr(f,"is_nsfw",False)),
        "nsfw_category":getattr(f,"nsfw_category","unknown"),
        "ai_media_type":getattr(f,"ai_media_type",""),
        "location_country":getattr(f,"location_country",""),
        "location_region":getattr(f,"location_region",""),
        "location_city":getattr(f,"location_city",""),
        "location_label":getattr(f,"location_label",""),
        "thumbnail":f.thumbnail,"taken_at":f.taken_at.isoformat() if f.taken_at else None,"date_source":f.date_source,
        "duration":f.duration,"width":f.width,"height":f.height,"visual_width":f.width,"visual_height":f.height,
        "display_width":int(stored_metadata.get("display_width") or f.width or 0),
        "display_height":int(stored_metadata.get("display_height") or f.height or 0),
        "coded_width":int(stored_metadata.get("coded_width") or f.width or 0),
        "coded_height":int(stored_metadata.get("coded_height") or f.height or 0),
        "rotation":int(stored_metadata.get("rotation") or 0),
        "rotation_degrees":float(stored_metadata.get("rotation_degrees") or 0.0),
        "rotation_source":str(stored_metadata.get("rotation_source") or "none"),
        "gps_lat":f.gps_lat,"gps_lon":f.gps_lon,
        "is_raw":bool(getattr(f,"is_raw",False)),
        "audio_title":getattr(f,"audio_title",""),"audio_artist":getattr(f,"audio_artist",""),
        "audio_album":getattr(f,"audio_album",""),"audio_genre":getattr(f,"audio_genre",""),
        "audio_year":getattr(f,"audio_year",""),"audio_type":getattr(f,"audio_type",""),
        "audio_bpm":getattr(f,"audio_bpm",None),"audio_key":getattr(f,"audio_key",""),
        "audio_scale":getattr(f,"audio_scale",""),"audio_mood":getattr(f,"audio_mood",""),
        "audio_energy":float(getattr(f,"audio_energy",0) or 0),
        "audio_rms":float(getattr(f,"audio_rms",0) or 0),
        "audio_spectral_centroid":float(getattr(f,"audio_spectral_centroid",0) or 0),
        "audio_sample_rate":int(getattr(f,"audio_sample_rate",0) or 0),
        "audio_bitrate":int(getattr(f,"audio_bitrate",0) or 0),
        "audio_has_vocals":bool(getattr(f,"audio_has_vocals",False)),
        "audio_features":json.loads(getattr(f,"audio_features","{}") or "{}"),
        "face_count":f.face_count,"vision_face_audit":stored_metadata.get("vision_face_audit"),"duplicate_of":f.duplicate_of,"sha256":f.sha256,"error":f.error,"content_url":f'/api/media/{f.id}/content',
        "thumbnail_url":f'/api/media/{f.id}/preview' if f.media_type in ('image','audio') else f'/api/thumbs/{Path(f.thumbnail).name}' if f.thumbnail else f'/api/media/{f.id}/preview',"timeline_at":timeline_date.isoformat() if timeline_date else None,"timeline_date_source":timeline_source,"fast_hash":f.fast_hash,"perceptual_hash":f.perceptual_hash,"visual_embedding_status":f.visual_embedding_status,"is_hidden":bool(f.is_hidden),"is_favorite":bool(f.is_favorite),
        "is_adult":bool(getattr(f, '_adult_guard', f.is_adult)),"adult_classification":f.adult_classification,"adult_confidence":f.adult_confidence,
        "adult_reason":f.adult_reason,"adult_source":f.adult_source,"adult_locked":False,"is_missing":bool(f.is_missing)}

def _visible_rows(db: Session, stmt, actor: User, request: Request, *, limit: int = 1000):
    session_id = current_session_id(request)
    rows = db.scalars(stmt.limit(limit)).unique().all()
    result = []
    for item in rows:
        state = media_adult_state(db, item, actor, session_id)
        if state == 'forbidden':
            continue
        result.append((item, state))
    return result


def _current_session(request: Request) -> str | None:
    return current_session_id(request)


@router.get('/health')
def health():
    return {"ok":True,"service":"GraphSieve","version":"0.17.100"}

@router.get('/dashboard')
def dashboard(request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    count=lambda stmt: db.scalar(stmt) or 0
    media_filters=[MediaFile.is_hidden.is_(False)]
    catalog_filters=[]
    if actor.role!='owner':
        # Do not leak protected-media counts through aggregate dashboard cards.
        patterns=('%18+%','%18 plus%','%nsfw%','%adult%','%xxx%','%эротик%','%порно%','%для взрослых%')
        group_marker=or_(Group.is_adult.is_(True), *[expr for pattern in patterns for expr in (
            Group.name.ilike(pattern),Group.description.ilike(pattern),Group.rules.ilike(pattern),Group.auto_created_from.ilike(pattern))])
        protected_ids=select(GroupFile.file_id).join(Group,GroupFile.group_id==Group.id).where(group_marker)
        path_marker=or_(*[MediaFile.path.ilike(pattern) for pattern in patterns])
        media_filters=[MediaFile.is_adult.is_(False),MediaFile.adult_classification!='suspected',
                       ~MediaFile.id.in_(protected_ids),or_(MediaFile.adult_source=='reviewed',~path_marker)]
        catalog_filters=[~or_(*[Catalog.path.ilike(pattern) for pattern in patterns])]

    def media_count(*criteria):
        stmt=select(func.count(MediaFile.id)).where(*media_filters,*criteria)
        return count(stmt)
    total=media_count()
    completed=media_count(MediaFile.status=='completed')
    pending=media_count(MediaFile.status.in_(['pending','queued']))
    processing=media_count(MediaFile.status=='processing')
    errors=media_count(MediaFile.status=='error')
    photos=media_count(MediaFile.media_type=='image')
    videos=media_count(MediaFile.media_type=='video')
    size=count(select(func.sum(MediaFile.size)).where(*media_filters))
    catalogs=count(select(func.count(Catalog.id)).where(*catalog_filters))
    if actor.role=='owner':
        groups=count(select(func.count(Group.id)))
    else:
        groups=sum(1 for g in db.scalars(select(Group)).all() if group_adult_state(db,g,actor,_current_session(request))=='safe')
    safe_media_ids=select(MediaFile.id).where(*media_filters)
    visible_event_ids=select(MediaEvent.event_id).where(MediaEvent.file_id.in_(safe_media_ids)).distinct()
    events=count(select(func.count(Event.id)).where(Event.id.in_(visible_event_ids)))
    faces=count(select(func.sum(MediaFile.face_count)).where(*media_filters))
    duplicates=media_count(MediaFile.duplicate_of.is_not(None))
    return {"total":total,"completed":completed,"pending":pending,"processing":processing,"errors":errors,"photos":photos,"videos":videos,
        "size":size,"catalogs":catalogs,"groups":groups,"events":events,"faces":faces,"duplicates":duplicates,
        "processor":{"running":processor.running,"paused":processor.paused,"stop_requested":processor.stop_requested,"current":processor.current}}

@router.get('/system')
def system_info():
    import shutil
    data=resolve_data_path(settings.data_dir)
    total,used,free=shutil.disk_usage(data if data.exists() else data.parent)
    hardware={"cpu_percent":None,"ram_total":None,"ram_available":None,"ram_percent":None,"gpu":None}
    try:
        import psutil
        memory=psutil.virtual_memory()
        hardware.update({"cpu_percent":psutil.cpu_percent(interval=None),"ram_total":memory.total,"ram_available":memory.available,"ram_percent":memory.percent})
    except Exception: pass
    try:
        from app.services.resource_scheduler import scheduler
        snapshot=scheduler.snapshot(force=True)
        if snapshot.gpu_name:
            hardware['gpu']={"name":snapshot.gpu_name,"utilization_percent":snapshot.gpu_utilization_percent,
                             "memory_used_mb":snapshot.gpu_used_mb,"memory_total_mb":snapshot.gpu_total_mb}
    except Exception: pass
    return {"data_dir":str(data),"qdrant_mode":processor.vectors.mode,"qdrant_collection":processor.vectors.collection_name,"graph":processor.graph.overview(),"disk":{"total":total,"used":used,"free":free},
        "hardware":hardware,"ollama_url":settings.ollama_url,"qdrant_local":settings.qdrant_local}

@router.get('/system/database-performance', dependencies=[Depends(require_admin)])
def get_database_performance_settings(actor:User=Depends(require_admin)):
    return {
        "settings": load_database_settings(),
        "storage": database_storage_stats(),
        "graph_resync": graph_resync_status(),
    }


@router.post('/system/database-performance', dependencies=[Depends(require_admin)])
def update_database_performance_settings(payload:dict, actor:User=Depends(require_admin)):
    try:
        updated = save_database_settings(payload)
        _publish_settings_updated(updated.keys() if isinstance(updated, dict) else payload.keys(), source="database_performance")
        # Apply a changed cache_size to new SQLite connections immediately.
        from app.db.database import engine
        engine.dispose()
        warning = ""
        try:
            processor.vectors.apply_collection_settings()
        except Exception as exc:
            warning = f"Настройки сохранены, но параметры коллекции Qdrant применятся при следующем подключении: {exc}"
        return {
            "settings": updated,
            "storage": database_storage_stats(),
            "warning": warning,
        }
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc))


@router.post('/system/database-performance/optimize', dependencies=[Depends(require_admin)])
def optimize_database_performance(actor:User=Depends(require_admin)):
    if processor.running:
        raise HTTPException(409, "Перед обслуживанием баз данных приостанови обработку медиа.")
    try:
        from app.services.graph_intelligence import graph_intelligence
        if graph_intelligence.status().get("active"):
            raise HTTPException(409, "Дождись завершения построения AI-графа перед обслуживанием баз данных.")
    except HTTPException:
        raise
    except Exception:
        pass
    try:
        result = optimize_database_storage()
        return result
    except Exception as exc:
        raise HTTPException(503, f"Не удалось выполнить обслуживание БД: {exc}") from exc


@router.get('/system/database-performance/graph-resync', dependencies=[Depends(require_admin)])
def get_database_graph_resync_status(actor:User=Depends(require_admin)):
    return graph_resync_status()


@router.post('/system/database-performance/graph-resync', dependencies=[Depends(require_admin)])
def start_database_graph_resync(background_tasks:BackgroundTasks, actor:User=Depends(require_admin)):
    current = graph_resync_status()
    if current.get("running"):
        return {"started": False, "message": "Синхронизация графа уже выполняется.", "status": current}
    try:
        from app.services.graph_intelligence import graph_intelligence
        if graph_intelligence.status().get("active"):
            raise HTTPException(409, "Сначала останови построение AI-графа.")
    except HTTPException:
        raise
    except Exception:
        pass
    if processor.running:
        raise HTTPException(409, "Сначала приостанови обработку медиа, чтобы граф и SQLite не менялись одновременно.")
    if not mark_graph_resync_queued():
        return {"started": False, "message": "Синхронизация графа уже выполняется.", "status": graph_resync_status()}
    background_tasks.add_task(rebuild_graph_background)
    return {"started": True, "message": "Пересинхронизация Kùzu с SQLite запущена.", "status": graph_resync_status()}




@router.get('/system/analytics/settings', dependencies=[Depends(require_admin)])
def system_analytics_settings():
    """Read local opt-in analytics controls and the coarse hardware profile."""
    return get_analytics_settings(refresh_hardware=True)


@router.post('/system/analytics/settings', dependencies=[Depends(require_admin)])
async def save_system_analytics_settings(request: Request):
    payload = await request.json()
    if not isinstance(payload, dict):
        raise HTTPException(400, "Ожидается объект настроек аналитики.")
    saved = save_analytics_settings(payload)
    _publish_settings_updated(saved.keys() if isinstance(saved, dict) else payload.keys(), source="analytics")
    return saved


@router.get('/system/analytics/summary', dependencies=[Depends(require_admin)])
def system_analytics_summary():
    """Return size/duration-bucket aggregates; individual file activity is not stored."""
    return analytics_summary()


@router.post('/system/analytics/reset', dependencies=[Depends(require_admin)])
def reset_system_analytics():
    """Clear local timing samples and reset the ETA history cutoff."""
    try:
        result = reset_analytics_data()
        logger.info(
            "[SYSTEM_EVENT] Local analytics reset: processing_samples=%s update_records=%s reset_at=%s",
            result.get("processing_samples_cleared", 0),
            result.get("update_records_cleared", 0),
            result.get("performance_reset_at", ""),
        )
        return result
    except Exception as exc:
        logger.exception("Could not reset local analytics.")
        raise HTTPException(500, "Не удалось сбросить локальную аналитику.") from exc

@router.get('/system/service')
def system_service():
    state = _read_service_state()
    # This request is served by this backend process: even when an old state.json
    # cannot be matched to its PID, the backend is definitely alive right now.
    current_backend_pid = os.getpid()
    backend_alive = True
    frontend_pid = state.get('frontend_pid')
    frontend_alive = bool(state.get('frontend_alive'))
    if not frontend_alive:
        frontend_pid = _find_verified_service_pid('frontend')
        frontend_alive = frontend_pid is not None
    manager_alive = bool(state.get('manager_alive'))
    return {
        'running': True,
        'stopping': bool(state.get('stopping')),
        'restart_requested': bool(state.get('restart_requested')),
        'manager_alive': manager_alive,
        'backend_alive': backend_alive,
        'frontend_alive': frontend_alive,
        'orphaned': bool(not manager_alive and (backend_alive or frontend_alive)),
        'manager_pid': state.get('manager_pid'),
        'backend_pid': current_backend_pid,
        'frontend_pid': frontend_pid,
        'ollama_pid': state.get('ollama_pid'),
        'started_at': state.get('started_at'),
        'error': state.get('error'),
        'logs': {
            'service': str(_service_dir() / 'service.log'),
            'backend': str(_service_dir() / 'backend.log'),
            'frontend': str(_service_dir() / 'frontend.log'),
        },
    }


@router.post('/system/shutdown', dependencies=[Depends(require_admin)])
async def shutdown_background_service():
    state = _read_service_state()
    service_dir = _service_dir()
    service_dir.mkdir(parents=True, exist_ok=True)

    # Always signal the supervisor. Do not make shutdown depend on psutil being able
    # to inspect a Windows pythonw.exe command line: the API route itself proves that
    # this project backend is running and authorised this request.
    (service_dir / 'stop.request').write_text('requested\n', encoding='ascii')
    (service_dir / 'restart.request').unlink(missing_ok=True)
    try:
        processor.stop()
    except Exception:
        pass

    backend_pid = os.getpid()
    frontend_pid = state.get('frontend_pid')
    if not state.get('frontend_alive'):
        frontend_pid = _find_verified_service_pid('frontend') or frontend_pid

    # The supervisor normally stops both children itself. This delayed backstop
    # runs only if this backend is still alive after the supervisor's grace period;
    # it terminates the matching Vite tree and then exits this backend process.
    loop = asyncio.get_running_loop()
    loop.call_later(6.0, _cleanup_orphaned_stack, frontend_pid, backend_pid, True)
    return {
        'ok': True,
        'stopping': True,
        'orphaned': not bool(state.get('manager_alive')),
        'message': 'Команда остановки принята. Диспетчер завершает backend и frontend; включён резервный контроль остановки.',
    }



def _recovery_preferences_path() -> Path:
    path = _service_dir() / "recovery.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _recovery_preferences() -> dict:
    defaults = {"auto_restart_after_crash": False}
    try:
        raw = json.loads(_recovery_preferences_path().read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            defaults.update(raw)
    except Exception:
        pass
    defaults["auto_restart_after_crash"] = bool(defaults.get("auto_restart_after_crash", False))
    return defaults


@router.get('/system/notifications')
def get_system_notification_settings():
    return get_notification_settings()


@router.post('/system/notifications', dependencies=[Depends(require_admin)])
def update_system_notification_settings(payload: dict):
    try:
        saved = save_notification_settings(payload or {})
        _publish_settings_updated(saved.keys() if isinstance(saved, dict) else ("enabled",), source="system_notifications")
        return {"saved": True, **saved}
    except Exception as exc:
        logger.exception("Could not save Windows notification preferences.")
        raise HTTPException(500, "Не удалось сохранить настройки уведомлений Windows.") from exc


@router.get('/system/recovery')
def get_recovery_settings():
    return _recovery_preferences()


@router.post('/system/recovery', dependencies=[Depends(require_admin)])
def save_recovery_settings(payload: dict):
    value = {
        "auto_restart_after_crash": bool(payload.get("auto_restart_after_crash", False)),
    }
    path = _recovery_preferences_path()
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    _publish_settings_updated(value.keys(), source="recovery")
    return {"saved": True, **value}


@router.get('/system/logs', dependencies=[Depends(require_admin)])
def get_system_logs(
    source: str = "all",
    level: str = "problems",
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    allowed_sources = {"all", "service", "backend", "frontend", "watchdog", "ollama", "explorer"}
    allowed_levels = {"all", "problems", "critical", "crash", "error", "warning", "event", "info", "debug"}
    if source not in allowed_sources or level not in allowed_levels:
        raise HTTPException(400, "Неизвестный фильтр журнала.")
    paths = {
        "service": _service_dir() / "service.log",
        "backend": _service_dir() / "backend.log",
        "frontend": _service_dir() / "frontend.log",
        "watchdog": _service_dir() / "watchdog.log",
        "ollama": _service_dir() / "ollama.log",
        "explorer": _service_dir() / "explorer-bridge.log",
    }
    selected = paths if source == "all" else {source: paths[source]}
    rows = []
    markers = {
        "critical": ("CRITICAL", "FATAL", "PANIC"),
        "crash": ("CRASH", "UNEXPECTEDLY", "ACCESS VIOLATION", "SEGMENTATION", "SEGFAULT", "EXITED UNEXPECTEDLY", "CHILD PROCESS EXITED"),
        "error": ("ERROR", "EXCEPTION", "TRACEBACK", "FAILED", "FAILURE"),
        "warning": ("WARNING", "WARN"),
        "event": ("[SYSTEM_EVENT]", "SYSTEM_EVENT", "SYSTEM EVENT:"),
        "debug": ("DEBUG",),
    }
    from app.services.system_logs import split_system_log_line

    for name, path in selected.items():
        # Include rotated generations as well as the active file; older generations come first.
        generations = [path.with_name(path.name + f".{index}") for index in range(4, 0, -1)] + [path]
        for generation in generations:
            try:
                lines = generation.read_text(encoding="utf-8", errors="replace").splitlines()
            except FileNotFoundError:
                continue
            except Exception as exc:
                rows.append({"source": name, "level": "error", "timestamp": None, "message": f"Не удалось прочитать лог: {exc}"})
                continue
            for line in lines:
                timestamp, display_message = split_system_log_line(line)
                upper = line.upper()
                detected = next((key for key, tokens in markers.items() if any(token in upper for token in tokens)), "info")
                include = (
                    level == "all"
                    or detected == level
                    or (level == "problems" and detected in {"critical", "crash", "error", "warning", "event"})
                )
                if include:
                    rows.append({
                        "source": name,
                        "level": detected,
                        "timestamp": timestamp,
                        "message": display_message,
                    })
    # The API returns newest entries first so the client can request older pages by offset.
    rows.reverse()
    total = len(rows)
    page = rows[offset:offset + limit]
    return {
        "items": page,
        "count": len(page),
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(page) < total,
        "sources": {name: str(path) for name, path in paths.items()},
        "updated_at": time.time(),
    }


@router.post('/system/logs/frontend')
def ingest_frontend_log(payload: dict):
    """Persist browser warnings/errors in frontend.log without accepting arbitrary log levels."""
    level = str(payload.get("level") or "error").strip().lower()
    if level not in {"warning", "error", "critical", "crash"}:
        raise HTTPException(400, "Frontend-журнал принимает только предупреждения, ошибки и вылеты.")
    event_type = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(payload.get("event") or "browser").strip())[:48]
    raw_message = str(payload.get("message") or "Пустое сообщение frontend")[:9000]
    raw_stack = str(payload.get("stack") or "")[:12000]
    message = raw_message + ("\n" + raw_stack if raw_stack else "")
    # Never persist common credential-like values or URL query parameters from browser errors.
    message = re.sub(
        r"(?i)(authorization|access[_-]?token|refresh[_-]?token|password|secret|api[_-]?key)\s*[:=]\s*[^\s,;]+",
        r"\1=[REDACTED]",
        message,
    )
    message = re.sub(r"(https?://[^\s?]+)\?[^\s]+", r"\1?[REDACTED]", message)
    line = f"{datetime.utcnow().isoformat(timespec='seconds')}Z {level.upper()} frontend.browser.{event_type}: {message}\n"
    try:
        log_path = _service_dir() / "frontend.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with _frontend_log_lock:
            with log_path.open("a", encoding="utf-8", errors="replace") as stream:
                stream.write(line)
                stream.flush()
    except Exception as exc:
        logger.exception("Could not append browser diagnostic to frontend.log")
        raise HTTPException(500, "Не удалось записать frontend-событие в журнал.") from exc
    return {"logged": True, "source": "frontend", "level": level}


def _update_version_tuple(value: str) -> tuple[int, int, int]:
    """Parse stable x.y.z versions consistently; reject malformed manifests."""
    match = re.fullmatch(r"\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?\s*", str(value or ""))
    if not match:
        raise ValueError(f"Некорректный номер версии: {value!r}")
    return tuple(int(part or 0) for part in match.groups())


def _update_state_path() -> Path:
    path = _service_dir() / "update-state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _read_update_state() -> dict:
    try:
        value = json.loads(_update_state_path().read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_update_state(payload: dict) -> dict:
    path = _update_state_path()
    current = _read_update_state()
    current.update(payload)
    temporary = path.with_name(path.name + f".{time.time_ns()}.tmp")
    temporary.write_text(json.dumps(current, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    return current


def _server_rollback_offer(installed_version: str, server_version: str, state: dict | None = None) -> dict | None:
    try:
        from update_recovery import detect_server_rollback
        current_state = state if isinstance(state, dict) else _read_update_state()
        return detect_server_rollback(
            _project_root(),
            installed_version=str(installed_version or "unknown"),
            server_version=str(server_version or "unknown"),
            dismissed_server_version=str(current_state.get("dismissed_server_rollback_version") or ""),
        )
    except Exception:
        logger.warning("Could not inspect last-known-good update rollback metadata", exc_info=True)
        return None


def _update_error_log(limit: int = 120) -> list[str]:
    try:
        from update_recovery import tail_log
        service_dir = _service_dir()
        service_lines = tail_log(service_dir / "service.log", limit)
        backend_lines = tail_log(service_dir / "backend.log", min(60, limit))
        return service_lines + (["--- backend.log ---"] + backend_lines if backend_lines else [])
    except Exception:
        return []


def _update_preferences_path() -> Path:
    path = resolve_data_path(settings.data_dir) / "update_settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _update_preferences() -> dict:
    defaults = {"enabled": True, "mode": "ask"}
    try:
        raw = json.loads(_update_preferences_path().read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            defaults.update(raw)
    except Exception:
        pass
    defaults["enabled"] = bool(defaults.get("enabled", True))
    if defaults.get("mode") not in {"ask", "auto"}:
        defaults["mode"] = "ask"
    return defaults


_UPDATE_PROGRESS_STALE_SECONDS = 180.0


def _update_handoff_process_alive() -> bool:
    """Check for the updater coordinator belonging to this exact checkout."""
    try:
        import psutil
    except ImportError:
        # Fail closed: without process inspection, do not misclassify a live update.
        return True

    project_root = _project_root()
    target = os.path.normcase(str((project_root / "scripts" / "update_handoff.py").resolve())).replace("\\", "/").casefold()
    root = os.path.normcase(str(project_root.resolve())).replace("\\", "/").casefold()
    try:
        for process in psutil.process_iter(["cmdline"]):
            try:
                command = process.info.get("cmdline") or []
                normalized = " ".join(str(part) for part in command).replace("\\", "/").casefold()
                if target in normalized and root in normalized and process.is_running():
                    return True
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
    except Exception:
        logger.warning("Could not inspect update handoff processes", exc_info=True)
        return True
    return False


def _update_progress_age_seconds(progress: dict) -> float:
    try:
        updated = datetime.fromisoformat(str(progress.get("updated_at") or "").replace("Z", "+00:00"))
        return max(0.0, time.time() - updated.timestamp())
    except (TypeError, ValueError, OverflowError):
        return float("inf")


def _reconcile_orphaned_update_progress(progress: dict | None, installed_version: str):
    """Turn an abandoned updater state into a durable terminal error, never a forever spinner."""
    if not isinstance(progress, dict) or str(progress.get("status") or "") not in UPDATE_ACTIVE_STATUSES:
        return progress, None
    age = _update_progress_age_seconds(progress)
    if age < _UPDATE_PROGRESS_STALE_SECONDS or _update_handoff_process_alive():
        return progress, None

    service_dir = _service_dir()
    attempt_id = str(progress.get("attempt_id") or "")
    if not attempt_id:
        return progress, None

    # A terminal result may have been committed immediately before the updater
    # process exited. Prefer that authoritative result over a synthetic failure.
    result_path = service_dir / "update-result.json"
    try:
        existing = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        existing = {}
    if (
        isinstance(existing, dict)
        and str(existing.get("attempt_id") or "") == attempt_id
        and str(existing.get("status") or "") in UPDATE_TERMINAL_STATUSES
    ):
        terminal = str(existing["status"])
        progress = write_update_progress(service_dir, {
            "attempt_id": attempt_id,
            "status": terminal,
            "phase": "completed" if terminal == "completed" else "rollback_completed" if terminal in {"rolled_back", "restored"} else "failed",
            "phase_label": "Обновление завершено" if terminal == "completed" else "Предыдущая версия восстановлена" if terminal in {"rolled_back", "restored"} else "Обновление завершилось ошибкой",
            "message": str(existing.get("message") or "")[:1000],
            "progress_percent": 100 if terminal in {"completed", "rolled_back", "restored"} else None,
        })
        return progress, existing

    attempted_version = str(progress.get("version") or "")
    previous_version = ""
    backup_dir = ""
    handoff_path = service_dir / "update-handoff.json"
    try:
        handoff = json.loads(handoff_path.read_text(encoding="utf-8"))
        attempted_version = str(handoff.get("version") or attempted_version)
        snapshot = handoff.get("snapshot") if isinstance(handoff.get("snapshot"), dict) else {}
        previous_version = str(snapshot.get("previous_version") or "")
        candidate_backup = Path(str(snapshot.get("backup_dir") or "")).resolve()
        updates_root = (_project_root() / ".runtime" / "updates").resolve()
        if candidate_backup.is_dir() and updates_root in candidate_backup.parents:
            backup_dir = str(candidate_backup)
    except (OSError, ValueError, TypeError):
        pass

    finished_at = datetime.now().astimezone().isoformat()
    result = {
        "status": "failed",
        "version": attempted_version or "unknown",
        "installed_version": installed_version,
        "previous_version": previous_version or installed_version,
        "attempted_version": attempted_version or "unknown",
        "attempt_id": attempt_id,
        "rollback_completed": False,
        "rollback_backup": backup_dir,
        "message": (
            "Процесс установщика обновления завершился без конечного результата. "
            "Автоматический откат не подтверждён; резервная копия сохранена. "
            "Перезапусти приложение и открой диагностику обновления."
        ),
        "error_log": _update_error_log(),
        "completed_at": finished_at,
        "reconciled_after_process_exit": True,
        "progress_age_seconds": round(age, 1),
    }
    _write_update_result(result)
    _write_update_state({
        "last_update_status": "failed",
        "last_attempt_id": attempt_id,
        "installed_version": installed_version,
        "previous_version": previous_version or installed_version,
        "attempted_version": attempted_version or "unknown",
        "last_rollback_at": finished_at,
    })
    progress = write_update_progress(service_dir, {
        "attempt_id": attempt_id,
        "status": "failed",
        "phase": "orphaned_update",
        "phase_label": "Установка прервана",
        "message": result["message"],
        "detail": f"Процесс updater не найден; последнее обновление прогресса было {round(age, 1)} с назад. Резервная копия: {backup_dir or 'путь не записан'}.",
        "progress_percent": None,
        "reconciled_after_process_exit": True,
        "completed_at": finished_at,
    })
    logger.error("Abandoned update transaction finalized as failed: attempt_id=%s age=%.1fs backup=%s", attempt_id, age, backup_dir)
    return progress, result


@router.get('/system/updates/progress')
def get_update_progress_for_authenticated_user():
    """Expose the current attempt and its short-lived progress socket to signed-in clients."""
    service_dir = _service_dir()
    progress = read_update_progress(service_dir)
    result = None
    status_ws = None
    if isinstance(progress, dict):
        status = str(progress.get("status") or "")
        try:
            port = int(progress.get("status_ws_port") or 0)
        except (TypeError, ValueError, OverflowError):
            port = 0
        token = str(progress.get("status_ws_token") or "")
        if status in UPDATE_ACTIVE_STATUSES and 1 <= port <= 65535 and len(token) >= 24:
            status_ws = {"port": port, "token": token, "path": "/ws"}
    try:
        candidate = json.loads((service_dir / "update-result.json").read_text(encoding="utf-8"))
        if isinstance(candidate, dict) and candidate.get("status"):
            result = candidate
    except (OSError, ValueError, TypeError):
        pass
    return {
        "update_progress": public_update_progress(progress),
        "update_status_ws": status_ws,
        "last_update": result,
        "current_version": str(json.loads((_project_root() / "version.json").read_text(encoding="utf-8")).get("version") or "unknown"),
    }


@router.get('/system/updates', dependencies=[Depends(require_admin)])
def get_update_settings():
    try:
        current = json.loads((_project_root() / "version.json").read_text(encoding="utf-8"))
    except Exception:
        current = {"version": "unknown", "release_notes": ""}
    installed_version = str(current.get("version") or "unknown")
    preferences = _update_preferences()
    available = None
    cached_manifest = resolve_data_path(settings.data_dir) / "update_available.json"
    try:
        candidate = json.loads(cached_manifest.read_text(encoding="utf-8"))
        candidate_version = str(candidate.get("version", ""))
        if preferences["enabled"] and _update_version_tuple(candidate_version) > _update_version_tuple(installed_version):
            available = candidate
        else:
            cached_manifest.unlink(missing_ok=True)
    except FileNotFoundError:
        pass
    except Exception:
        logger.warning("Ignoring invalid cached GraphSieve update manifest", exc_info=True)
        cached_manifest.unlink(missing_ok=True)

    version_state = _read_update_state()
    server_version = str(version_state.get("server_version") or version_state.get("last_checked_server_version") or "")
    rollback_offer = _server_rollback_offer(installed_version, server_version, version_state) if server_version else None
    if rollback_offer:
        version_state["rollback_offer"] = rollback_offer
    elif version_state.get("rollback_offer"):
        version_state["rollback_offer"] = None

    last_update = None
    try:
        candidate_result = json.loads((_service_dir() / "update-result.json").read_text(encoding="utf-8"))
        if isinstance(candidate_result, dict) and candidate_result.get("status"):
            result_version = str(candidate_result.get("version") or "")
            if candidate_result.get("status") != "completed" or not result_version or _update_version_tuple(result_version) == _update_version_tuple(installed_version):
                last_update = candidate_result
                if candidate_result.get("status") in {"failed", "rolled_back"} and not candidate_result.get("diagnostics_acknowledged_at"):
                    if not candidate_result.get("error_log"):
                        candidate_result["error_log"] = _update_error_log()
                    last_update = candidate_result
    except Exception:
        logger.warning("Could not read the last GraphSieve update result", exc_info=True)

    # The durable version-state is committed before the short-lived handoff
    # marker is removed. Reconcile from it if Windows stopped between those writes.
    terminal_status = str(version_state.get("last_update_status") or "")
    progress_before_state = read_update_progress(_service_dir())
    progress_attempt_before_state = str((progress_before_state or {}).get("attempt_id") or "")
    progress_is_active_before_state = str((progress_before_state or {}).get("status") or "") in UPDATE_ACTIVE_STATUSES
    state_attempt = str(version_state.get("last_attempt_id") or "")
    state_matches_active_progress = not (
        progress_is_active_before_state
        and progress_attempt_before_state
        and state_attempt
        and progress_attempt_before_state != state_attempt
    )
    if terminal_status in {"completed", "rolled_back", "failed", "restored"} and state_matches_active_progress:
        result_is_pending = not isinstance(last_update, dict) or last_update.get("status") in {"installing", "rolling_back"}
        result_attempt = str((last_update or {}).get("attempt_id") or "")
        state_attempt = str(version_state.get("last_attempt_id") or "")
        if result_is_pending or (state_attempt and result_attempt and state_attempt != result_attempt):
            installed_state_version = str(version_state.get("installed_version") or installed_version)
            previous_state_version = str(version_state.get("previous_version") or "unknown")
            attempted_state_version = str(version_state.get("attempted_version") or "unknown")
            message_by_status = {
                "completed": f"GraphSieve успешно запущен на версии {installed_state_version}. Резервная копия предыдущей рабочей версии сохранена.",
                "rolled_back": f"Предыдущая рабочая версия {installed_state_version} восстановлена после ошибки обновления.",
                "failed": "Обновление завершилось ошибкой; автоматическое восстановление требует внимания.",
                "restored": f"По подтверждению восстановлена рабочая версия {installed_state_version}.",
            }
            last_update = {
                "status": terminal_status,
                "version": attempted_state_version if terminal_status == "rolled_back" else installed_state_version,
                "installed_version": installed_state_version,
                "previous_version": previous_state_version,
                "attempted_version": attempted_state_version,
                "server_version": str(version_state.get("server_version") or ""),
                "attempt_id": state_attempt,
                "rollback_completed": terminal_status in {"rolled_back", "restored"},
                "message": message_by_status[terminal_status],
                "completed_at": version_state.get("last_successful_update_at") or version_state.get("last_rollback_at"),
                "error_log": _update_error_log() if terminal_status in {"failed", "rolled_back"} else [],
            }

    # The progress file is durable and owned by the updater process. Prefer
    # its terminal state over stale "installing" markers written by the old API.
    update_progress = read_update_progress(_service_dir())
    if isinstance(last_update, dict) and last_update.get("status") in UPDATE_TERMINAL_STATUSES:
        terminal_attempt = str(last_update.get("attempt_id") or "")
        if update_progress and str(update_progress.get("attempt_id") or "") == terminal_attempt:
            if str(update_progress.get("status") or "") in UPDATE_ACTIVE_STATUSES:
                try:
                    update_progress = write_update_progress(_service_dir(), {
                        "attempt_id": terminal_attempt,
                        "status": str(last_update["status"]),
                        "phase": "completed" if last_update["status"] == "completed" else "rollback_completed" if last_update["status"] == "rolled_back" else "failed",
                        "phase_label": "Обновление завершено" if last_update["status"] == "completed" else "Предыдущая версия восстановлена" if last_update["status"] == "rolled_back" else "Обновление завершилось ошибкой",
                        "message": str(last_update.get("message") or "")[:1000],
                        "progress_percent": 100 if last_update["status"] in {"completed", "rolled_back", "restored"} else None,
                    })
                except Exception:
                    logger.exception("Could not reconcile durable updater progress with terminal update result")
    update_progress, abandoned_result = _reconcile_orphaned_update_progress(update_progress, installed_version)
    if abandoned_result is not None:
        last_update = abandoned_result
        version_state = _read_update_state()

    public_progress = public_update_progress(update_progress)
    status_ws = None
    if update_progress and str(update_progress.get("status") or "") in UPDATE_ACTIVE_STATUSES:
        try:
            progress_age = max(0.0, time.time() - datetime.fromisoformat(
                str(update_progress.get("updated_at") or "").replace("Z", "+00:00")
            ).timestamp())
        except (ValueError, TypeError, OverflowError):
            progress_age = 0.0
        if progress_age < 15 * 60:
            port = int(update_progress.get("status_ws_port") or 0)
            token = str(update_progress.get("status_ws_token") or "")
            if 1 <= port <= 65535 and len(token) >= 24:
                status_ws = {"port": port, "token": token, "path": "/ws"}

    return {
        "settings": preferences,
        "current_version": installed_version,
        "current_release_notes": current.get("release_notes", ""),
        "last_update": last_update,
        "update_progress": public_progress,
        "update_status_ws": status_ws,
        "available_update": available,
        "version_state": version_state,
        "rollback_offer": rollback_offer,
        "check_interval_minutes": 30,
        "check_interval_hours": 0.5,
        "source": "github.com/RomanKarb/GraphSieve",
    }


def _fetch_github_update_manifest(user_agent: str) -> dict:
    """Fetch the latest manifest through GitHub's JSON Contents API with a cache-busting query."""
    import base64
    import urllib.request

    url = "https://api.github.com/repos/RomanKarb/GraphSieve/contents/version.json?ref=main&cachebust={time.time_ns()}"
    request = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "Cache-Control": "no-cache",
        "User-Agent": user_agent,
        "X-GitHub-Api-Version": "2022-11-28",
    })
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = json.loads(response.read().decode("utf-8"))

    manifest = payload
    if isinstance(payload, dict) and payload.get("encoding") == "base64" and isinstance(payload.get("content"), str):
        manifest = json.loads(base64.b64decode(payload["content"]).decode("utf-8"))

    if not isinstance(manifest, dict) or not manifest.get("version"):
        raise ValueError("GitHub вернул некорректный version.json.")
    return manifest


@router.post('/system/updates/check', dependencies=[Depends(require_admin)])
def check_updates_now():
    try:
        manifest = _fetch_github_update_manifest("GraphSieve-Updater")
        if not isinstance(manifest, dict) or not manifest.get("version"):
            raise ValueError("GitHub вернул некорректный version.json.")
        current = json.loads((_project_root() / "version.json").read_text(encoding="utf-8"))
        latest = str(manifest["version"])
        installed = str(current.get("version", "unknown"))
        available = _update_version_tuple(latest) > _update_version_tuple(installed)
        state = _write_update_state({
            "installed_version": installed,
            "server_version": latest,
            "last_checked_server_version": latest,
            "last_checked_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
            "attempted_version": str(_read_update_state().get("attempted_version") or ""),
        })
        rollback_offer = _server_rollback_offer(installed, latest, state)
        state = _write_update_state({"rollback_offer": rollback_offer})
        target = resolve_data_path(settings.data_dir) / "update_available.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        if available and _update_preferences()["enabled"]:
            target.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        else:
            target.unlink(missing_ok=True)
        return {
            "ok": True, "available": available, "current_version": installed,
            "latest_version": latest, "manifest": manifest if available else None,
            "rollback_offer": rollback_offer, "version_state": state,
            "message": (
                f"Доступно обновление {latest}." if available
                else f"GitHub сообщает версию {latest}; установлена {installed}."
            ),
        }
    except Exception as exc:
        raise HTTPException(502, f"Не удалось проверить обновления GitHub: {exc}")


@router.post('/system/updates/rollback', dependencies=[Depends(require_admin)])
async def request_server_rollback(payload: dict):
    if not _read_service_state().get("manager_alive"):
        raise HTTPException(409, "Фоновый диспетчер не найден. Запусти ЗАПУСТИТЬ.bat.")
    async with _UPDATE_APPLY_LOCK:
        try:
            from update_recovery import load_last_good_snapshot
            current = json.loads((_project_root() / "version.json").read_text(encoding="utf-8"))
            installed = str(current.get("version") or "unknown")
            snapshot, recovery = load_last_good_snapshot(_project_root())
            state = _read_update_state()
            server_version = str(state.get("server_version") or state.get("last_checked_server_version") or "")
            offer = _server_rollback_offer(installed, server_version, state)
            requested = str(payload.get("restore_version") or "")
            if not offer or requested != str(offer.get("restore_version") or ""):
                raise HTTPException(409, "Предложение отката устарело или серверная версия уже изменилась. Проверь обновления заново.")
            if _update_version_tuple(str(recovery.get("installed_version"))) != _update_version_tuple(installed):
                raise HTTPException(409, "Текущая версия не совпадает с версией из резервной копии. Откат не запущен.")
            service_dir = _service_dir()
            rollback_marker = service_dir / "rollback.request"
            if rollback_marker.exists() or (service_dir / "update.request").exists():
                raise HTTPException(409, "Другой процесс обновления или отката уже выполняется.")
            attempt_id = f"rollback-{time.time_ns()}"
            marker_payload = {
                "restore_version": requested,
                "installed_version": installed,
                "server_version": server_version,
                "attempt_id": attempt_id,
                "created_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
            }
            _write_update_state({
                "rollback_offer": offer,
                "rollback_pending": True,
                "rollback_attempt_id": attempt_id,
                "last_attempt_id": attempt_id,
                "last_update_status": "rolling_back",
            })
            _write_update_result({
                "status": "rolling_back",
                "version": requested,
                "installed_version": installed,
                "previous_version": requested,
                "attempted_version": str(recovery.get("attempted_version") or installed),
                "server_version": server_version,
                "attempt_id": attempt_id,
                "message": f"Восстанавливается рабочая версия {requested} по твоему подтверждению.",
                "started_at": time.time(),
            })
            await _broadcast_update_installing(requested, {
                "release_notes": "Восстановление последней рабочей версии. База данных и оригиналы медиа не изменяются."
            }, attempt_id, "rollback")
            try:
                processor.stop()
            except Exception:
                logger.warning("Could not stop active processor before rollback; supervisor will stop the stack.", exc_info=True)
            # Publish the rolling_back state before creating the control marker.
            # The supervisor cannot observe the request until all UI metadata is durable.
            temporary_marker = rollback_marker.with_name(rollback_marker.name + f".{time.time_ns()}.tmp")
            try:
                temporary_marker.write_text(json.dumps(marker_payload, ensure_ascii=False, indent=2), encoding="utf-8")
                temporary_marker.replace(rollback_marker)
            except Exception as marker_error:
                temporary_marker.unlink(missing_ok=True)
                _write_update_state({"rollback_pending": False, "last_update_status": "failed"})
                _write_update_result({
                    "status": "failed",
                    "version": requested,
                    "installed_version": installed,
                    "previous_version": requested,
                    "attempted_version": str(recovery.get("attempted_version") or installed),
                    "server_version": server_version,
                    "attempt_id": attempt_id,
                    "message": f"Не удалось создать запрос безопасного отката: {marker_error}",
                    "completed_at": time.time(),
                })
                raise HTTPException(500, f"Не удалось записать запрос отката: {marker_error}") from marker_error
            return {
                "ok": True, "rollback_requested": True,
                "restore_version": requested, "attempt_id": attempt_id,
                "message": f"Запрошено безопасное восстановление версии {requested}.",
            }
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Could not queue last-known-good restore")
            raise HTTPException(500, f"Не удалось запустить безопасный откат: {exc}")


@router.post('/system/updates/rollback/dismiss', dependencies=[Depends(require_admin)])
def dismiss_server_rollback(payload: dict):
    server_version = str(payload.get("server_version") or "").strip()
    if not server_version:
        raise HTTPException(400, "Не указана версия GitHub.")
    try:
        _update_version_tuple(server_version)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    state = _read_update_state()
    actual_server = str(state.get("server_version") or state.get("last_checked_server_version") or "")
    if actual_server and actual_server != server_version:
        raise HTTPException(409, "Версия GitHub уже изменилась. Обнови данные перед закрытием предложения.")
    updated = _write_update_state({
        "dismissed_server_rollback_version": server_version,
        "rollback_offer": None,
        "rollback_pending": False,
    })
    return {"ok": True, "version_state": updated}


@router.post('/system/updates/diagnostics/dismiss', dependencies=[Depends(require_admin)])
def dismiss_update_diagnostics(payload: dict | None = None):
    result_path = _service_dir() / "update-result.json"
    try:
        result = json.loads(result_path.read_text(encoding="utf-8"))
        if not isinstance(result, dict):
            result = {}
    except (OSError, ValueError):
        result = {}
    attempt_id = str((payload or {}).get("attempt_id") or "")
    stored_attempt = str(result.get("attempt_id") or "")
    if attempt_id and stored_attempt and attempt_id != stored_attempt:
        raise HTTPException(409, "Диагностика относится к другой попытке обновления.")
    result["diagnostics_acknowledged_at"] = datetime.utcnow().isoformat(timespec="seconds") + "Z"
    result["diagnostics_acknowledged_attempt_id"] = stored_attempt
    _write_update_result(result)
    return {"ok": True}


@router.post('/system/updates', dependencies=[Depends(require_admin)])
def save_update_settings(payload: dict):
    mode = str(payload.get("mode", "ask"))
    if mode not in {"ask", "auto"}:
        raise HTTPException(400, "Неизвестный режим обновлений.")
    value = {"enabled": bool(payload.get("enabled", True)), "mode": mode}
    _update_preferences_path().write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    _publish_settings_updated(value.keys(), source="update_preferences")
    return {"settings": value, "saved": True}


@router.post('/system/updates/apply', dependencies=[Depends(require_admin)])
async def apply_available_update():
    if not _read_service_state().get("manager_alive"):
        raise HTTPException(409, "Фоновый диспетчер не найден. Запусти ЗАПУСТИТЬ.bat.")

    async with _UPDATE_APPLY_LOCK:
        try:
            manifest = _fetch_github_update_manifest("RoSH-Memory-Updater")
            if not isinstance(manifest, dict) or not manifest.get("version"):
                raise ValueError("Некорректный version.json.")

            current = json.loads((_project_root() / "version.json").read_text(encoding="utf-8"))
            latest_version = str(manifest["version"])
            installed_version = str(current.get("version", "0.0.0"))
            if _update_version_tuple(latest_version) <= _update_version_tuple(installed_version):
                stale_cache = resolve_data_path(settings.data_dir) / "update_available.json"
                stale_cache.unlink(missing_ok=True)
                raise HTTPException(409, f"Обновление не требуется: установлена версия {installed_version}, доступна {latest_version}.")

            service_dir = _service_dir()
            service_dir.mkdir(parents=True, exist_ok=True)
            request_marker = service_dir / "update.request"
            if request_marker.exists():
                raise HTTPException(409, "Обновление уже выполняется или ожидает запуска. Повторный запуск заблокирован.")

            attempt_id = f"{latest_version}-{time.time_ns()}"
            # This detached bridge survives Uvicorn and supervisor replacement.
            status_ws = _reserve_update_status_channel()
            status_ws_port = status_ws["port"]
            status_ws_token = status_ws["token"]
            manifest = {
                **manifest,
                "attempt_id": attempt_id,
                "previous_version": installed_version,
                "installed_version": installed_version,
                "attempted_version": latest_version,
                "server_version": latest_version,
            }
            manifest_path = service_dir / "update.json"
            temporary_manifest = service_dir / f"update.json.{time.time_ns()}.tmp"
            temporary_manifest.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
            temporary_manifest.replace(manifest_path)
            previous_state = _read_update_state()
            _write_update_state({
                "installed_version": installed_version,
                "previous_version": installed_version,
                "attempted_version": latest_version,
                "server_version": latest_version,
                "last_checked_server_version": latest_version,
                "last_checked_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
                "last_attempt_id": attempt_id,
                "last_update_status": "installing",
                "rollback_pending": False,
                "rollback_offer": None,
            })
            _write_update_result({
                "status": "installing",
                "version": latest_version,
                "installed_version": installed_version,
                "previous_version": installed_version,
                "attempted_version": latest_version,
                "server_version": latest_version,
                "attempt_id": attempt_id,
                "started_at": time.time(),
                "message": f"Обновление {installed_version} → {latest_version} принято. Установка и проверка запуска выполняются.",
            })
            write_update_progress(service_dir, {
                "attempt_id": attempt_id,
                "status": "installing",
                "version": latest_version,
                "installed_version": installed_version,
                "previous_version": installed_version,
                "server_version": latest_version,
                "phase": "queued",
                "phase_label": "Подготовка обновления",
                "message": "Обновление принято. Готовлю отдельный канал прогресса перед перезапуском служб…",
                "progress_percent": 1,
                "started_at": datetime.utcnow().isoformat(timespec="milliseconds") + "Z",
                "manager_pid": int((_read_service_state() or {}).get("manager_pid") or 0),
                "status_ws_port": status_ws_port,
                "status_ws_token": status_ws_token,
            })

            # All admin/owner tabs receive this before update.request stops Uvicorn.
            await _broadcast_update_installing(
                latest_version, manifest, attempt_id, "manual", update_status_ws=status_ws
            )

            try:
                # Exclusive create prevents a second supervisor update request.
                with request_marker.open("x", encoding="ascii") as marker:
                    marker.write("requested\\n")
            except FileExistsError:
                _write_update_result({
                    "status": "failed",
                    "version": latest_version,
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
                raise HTTPException(409, "Обновление уже запрошено. Дождись завершения текущего процесса.")

            try:
                processor.stop()
            except Exception:
                logger.warning("Could not stop active processor before update; supervisor will stop the stack.", exc_info=True)

            return {
                "ok": True,
                "updating": True,
                "version": latest_version,
                "attempt_id": attempt_id,
                "update_progress": public_update_progress(read_update_progress(service_dir)),
                "update_status_ws": {"port": status_ws_port, "token": status_ws_token, "path": "/ws"},
                "message": f"Обновление до {latest_version} подготовлено. Служба перезапустится после установки.",
            }
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Could not queue GraphSieve update")
            raise HTTPException(502, f"Не удалось получить или запустить обновление с GitHub: {exc}")


@router.get('/system/context-menu')
def get_context_menu_status():
    return _context_menu_status()


@router.post('/system/context-menu', dependencies=[Depends(require_admin)])
def install_context_menu():
    try:
        return _install_context_menu()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, f'Не удалось добавить команды в Проводник: {exc}')


@router.delete('/system/context-menu', dependencies=[Depends(require_admin)])
def remove_context_menu():
    try:
        return _uninstall_context_menu()
    except Exception as exc:
        raise HTTPException(500, f'Не удалось удалить команды из Проводника: {exc}')


def _network_file() -> Path:
    path = _service_dir() / 'network.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(json.dumps({"client_port": 5173, "api_port": 8000, "lan_enabled": False}, indent=2), encoding='utf-8')
    return path


def _get_network_config() -> dict:
    defaults = {"client_port": 5173, "api_port": 8000, "lan_enabled": False}
    try:
        raw = json.loads(_network_file().read_text(encoding='utf-8'))
        defaults.update(raw if isinstance(raw, dict) else {})
    except Exception:
        pass
    return defaults


def _local_ipv4_addresses() -> list[str]:
    import socket
    result = set()
    try:
        for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            value = item[4][0]
            if not value.startswith('127.'):
                result.add(value)
    except Exception:
        pass
    try:
        import psutil
        for entries in psutil.net_if_addrs().values():
            for entry in entries:
                if entry.family == socket.AF_INET and not entry.address.startswith('127.'):
                    result.add(entry.address)
    except Exception:
        pass
    return sorted(result)


@router.get('/system/network')
def get_network_settings():
    config = _get_network_config()
    addresses = _local_ipv4_addresses()
    port = int(config['client_port'])
    return {**config, "restart_required": False,
            "local_url": f"http://127.0.0.1:{port}",
            "lan_urls": [f"http://{address}:{port}" for address in addresses],
            "addresses": addresses}


@router.post('/system/network', dependencies=[Depends(require_admin)])
def save_network_settings(payload: dict):
    current = _get_network_config()
    try:
        client_port = int(payload.get('client_port', current['client_port']))
        api_port = int(payload.get('api_port', current['api_port']))
    except (TypeError, ValueError):
        raise HTTPException(400, 'Порты должны быть целыми числами.')
    if not (1024 <= client_port <= 65535) or not (1024 <= api_port <= 65535):
        raise HTTPException(400, 'Используй порты от 1024 до 65535.')
    if client_port == api_port:
        raise HTTPException(400, 'Порт веб-клиента и API должен различаться.')
    config = {"client_port": client_port, "api_port": api_port,
              "lan_enabled": bool(payload.get('lan_enabled', current['lan_enabled']))}
    path = _network_file()
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding='utf-8')
    temp.replace(path)
    _publish_settings_updated(config.keys(), source="network")
    return {**config, "restart_required": config != current,
            "message": "Настройки сохранены. Для применения потребуется перезапуск GraphSieve."}


@router.post('/system/restart', dependencies=[Depends(require_admin)])
def restart_background_service():
    state = _read_service_state()
    if not state.get('manager_alive'):
        raise HTTPException(409, 'Фоновый диспетчер не найден. Запусти ЗАПУСТИТЬ.bat.')
    service_dir = _service_dir()
    service_dir.mkdir(parents=True, exist_ok=True)
    (service_dir / 'restart.request').write_text('requested\n', encoding='ascii')
    (service_dir / 'stop.request').unlink(missing_ok=True)
    try:
        processor.stop()
    except Exception:
        pass
    return {"ok": True, "restarting": True, "message": "Перезапуск запрошен. Новые порты вступят в силу после старта."}


@router.post('/system/firewall', dependencies=[Depends(require_admin)])
def configure_lan_firewall(payload: dict):
    action = str(payload.get('action', 'enable')).lower()
    if action not in {'enable', 'disable'}:
        raise HTTPException(400, 'Действие должно быть enable или disable.')
    if os.name != 'nt':
        raise HTTPException(400, 'Автоматическое правило Windows Firewall доступно только в Windows.')
    import subprocess
    rule_name = 'GraphSieve LAN Client'
    delete = subprocess.run(['netsh', 'advfirewall', 'firewall', 'delete', 'rule', f'name={rule_name}'],
                            capture_output=True, text=True, timeout=15, check=False)
    if action == 'disable':
        return {"ok": True, "enabled": False, "message": "Правило локальной сети удалено."}
    config = _get_network_config()
    if not config['lan_enabled']:
        raise HTTPException(409, 'Сначала включи доступ по локальной сети и сохрани настройки.')
    port = int(config['client_port'])
    add = subprocess.run(['netsh', 'advfirewall', 'firewall', 'add', 'rule', f'name={rule_name}',
                          'dir=in', 'action=allow', 'protocol=TCP', f'localport={port}', 'profile=private'],
                         capture_output=True, text=True, timeout=15, check=False)
    if add.returncode != 0:
        raise HTTPException(500, 'Не удалось создать правило брандмауэра. Проверь запуск от имени администратора: ' + (add.stderr or add.stdout)[-500:])
    return {"ok": True, "enabled": True, "port": port,
            "message": f"Разрешён входящий TCP-порт {port} только для профиля Private."}


@router.get('/thumbs/{filename}')
def get_thumbnail(filename: str, request: Request, actor: User = Depends(require_user), db: Session = Depends(get_db)):
    from fastapi.responses import FileResponse
    folder = resolve_data_path(settings.data_dir) / 'thumbnails'
    safe_name = Path(filename).name
    # Thumbnails are named by media id. This check prevents a locked source from leaking
    # through a direct URL even when its gallery card is redacted.
    try:
        media_id = int(Path(safe_name).stem)
    except ValueError:
        raise HTTPException(404, 'Миниатюра не найдена.')
    media = db.get(MediaFile, media_id)
    if not media:
        raise HTTPException(404, 'Миниатюра не найдена.')
    if media.is_hidden: _require_hidden_album_access(db,actor,request)
    state = media_adult_state(db, media, actor, current_session_id(request), surface="hidden" if media.is_hidden else "normal")
    if state != 'safe':
        raise HTTPException(404, 'Миниатюра недоступна.')
    path = folder / safe_name
    if not path.is_file():
        raise HTTPException(404, 'Миниатюра не найдена.')
    return FileResponse(path, headers={'Cache-Control': 'private, no-store'})


@router.get('/catalogs')
def catalogs(actor:User=Depends(require_user),db:Session=Depends(get_db)):
    output=[]
    for c in db.scalars(select(Catalog).order_by(Catalog.id.desc())).all():
        # Do not expose private adult-marked folder names or absolute paths to shared accounts.
        if actor.role != 'owner' and _has_adult_marker(c.path, c.name):
            continue
        count=db.scalar(select(func.count(MediaFile.id)).where(MediaFile.path.startswith(c.path.rstrip('/\\')+os.sep))) or 0
        output.append({"id":c.id,"path":c.path,"name":c.name,"enabled":c.enabled,"recursive":c.recursive,"watch":c.watch,"exists":Path(c.path).is_dir(),"files":count,"scan_status":c.scan_status,"scan_seen":c.scan_seen,"scan_added":c.scan_added,"scan_errors":c.scan_errors,"scan_error":c.scan_error})
    return output

@router.post('/catalogs')
def add_catalog(payload:dict,db:Session=Depends(get_db)):
    raw=str(payload.get('path','')).strip().strip('"')
    if not raw: raise HTTPException(400,'Укажи абсолютный путь к каталогу')
    p=Path(raw).expanduser()
    if not p.exists() or not p.is_dir(): raise HTTPException(400,'Каталог не существует или нет доступа. Проверь путь и права Windows.')
    path=str(p.resolve())
    existing=db.scalar(select(Catalog).where(Catalog.path==path))
    if existing: return {"id":existing.id,"message":"Каталог уже добавлен","path":path}
    c=Catalog(path=path,name=payload.get('name') or p.name,recursive=bool(payload.get('recursive',True)),watch=bool(payload.get('watch',False)))
    db.add(c); db.commit(); db.refresh(c); watcher.refresh()
    from app.services.realtime import hub
    hub.publish_threadsafe({'type':'library.changed','reason':'catalog-added','catalogs':[{'id':c.id,'path':c.path,'name':c.name}],'files':[]})
    return {"id":c.id,"path":path,"name":c.name}

@router.patch('/catalogs/{catalog_id}')
def update_catalog(catalog_id:int,payload:dict,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    c=db.get(Catalog,catalog_id)
    if not c: raise HTTPException(404,'Каталог не найден')
    was_enabled=bool(c.enabled)
    disabled_info={}
    restored={}
    for key in ('name','recursive','watch'):
        if key in payload: setattr(c,key,payload[key])
    if 'enabled' in payload:
        next_enabled=bool(payload['enabled'])
        if was_enabled and not next_enabled:
            disabled_info=_disable_catalog_and_queues(db,c)
        elif not was_enabled and next_enabled:
            restored=_enable_catalog_and_queues(db,c)
        else:
            c.enabled=next_enabled
    db.commit()
    watcher.refresh()
    if disabled_info:
        scan_task=_active_catalog_scans.get(catalog_id)
        if scan_task and not scan_task.done():
            scan_task.cancel()
        keep=set(disabled_info.get('shared_file_ids') or [])
        processor.cancel_catalog(catalog_id,keep_file_ids=keep)
        hash_worker.cancel_catalog(catalog_id,keep_file_ids=keep)
        if processing_scope.get_active_catalog_id()==catalog_id:
            processing_scope.set_active_catalog_id(None)
    if c.enabled and restored:
        hash_worker.resume(); hash_worker.wake()
        processor.resume()
    disabled_summary={key:value for key,value in disabled_info.items() if key not in {"exclusive_file_ids","shared_file_ids"}}
    return {"ok":True,"enabled":bool(c.enabled),"disabled":disabled_summary,"restored":restored}

_active_catalog_scans: dict[int, asyncio.Task] = {}

_catalog_removal_progress: dict[int, dict[str, Any]] = {}


def _set_catalog_removal_progress(catalog_id: int, **updates) -> dict[str, Any]:
    state = dict(_catalog_removal_progress.get(int(catalog_id)) or {})
    state.update(updates)
    state["catalog_id"] = int(catalog_id)
    state["updated_at"] = datetime.utcnow().isoformat()
    _catalog_removal_progress[int(catalog_id)] = state
    return dict(state)


_vector_reindex_task: asyncio.Task | None = None
_vector_reindex_state = {"running": False, "processed": 0, "total": 0, "errors": 0, "last_error": "", "error": "", "model": ""}


async def _run_vector_reindex():
    _vector_reindex_state.update({"running": True, "processed": 0, "total": 0, "errors": 0, "last_error": "", "error": "", "model": settings.embedding_model})
    try:
        if not processor.vectors.client:
            raise RuntimeError('Qdrant недоступен. Проверь установку qdrant-client и папку data/qdrant.')
        with SessionLocal() as db:
            ids=db.scalars(select(MediaFile.id).where(MediaFile.status=='completed').order_by(MediaFile.id)).all()
        _vector_reindex_state['total']=len(ids)
        ai=OllamaService()
        for file_id in ids:
            try:
                with SessionLocal() as db:
                    media=db.get(MediaFile,file_id)
                    if not media:
                        _vector_reindex_state['processed']+=1
                        continue
                    try: tags=json.loads(media.tags or '[]')
                    except Exception: tags=[]
                    try: objects=json.loads(media.objects or '[]')
                    except Exception: objects=[]
                    text='\n'.join(x for x in [media.name,media.path,media.description,media.ocr_text,media.transcript,media.scene,' '.join(map(str,tags)),' '.join(map(str,objects))] if x)
                    payload={"path":media.path,"name":media.name,"type":media.media_type,"tags":tags}
                vector=await ai.embed(text[:16000],model=_vector_reindex_state['model'])
                processor.vectors.upsert(file_id,vector,payload)
            except Exception as item_error:
                _vector_reindex_state['errors']+=1
                _vector_reindex_state['last_error']=f'Файл #{file_id}: {item_error}'
            finally:
                _vector_reindex_state['processed']+=1
            await asyncio.sleep(0)
    except Exception as exc:
        _vector_reindex_state['error']=str(exc)
    finally:
        _vector_reindex_state['running']=False


@router.get('/vectors/reindex')
def vector_reindex_status():
    return dict(_vector_reindex_state)


@router.post('/vectors/reindex')
async def vector_reindex_start():
    global _vector_reindex_task
    if _vector_reindex_task and not _vector_reindex_task.done():
        return dict(_vector_reindex_state)
    if not processor.vectors.client:
        raise HTTPException(503,'Qdrant недоступен. Установи зависимости и перезапусти приложение.')
    _vector_reindex_task=asyncio.create_task(_run_vector_reindex())
    return {"started":True,"model":settings.embedding_model,"message":"Перестроение векторов запущено в фоне"}


# Existing libraries need a one-time EXIF-aware dimension and thumbnail backfill.
_media_dimensions_task: asyncio.Task | None = None
_media_dimensions_state = {
    "running": False, "processed": 0, "total": 0, "updated": 0,
    "thumbnails": 0, "skipped": 0, "errors": 0, "last_error": "",
}


def _recalculate_media_dimensions_sync():
    from app.services.metadata import extract_image_metadata, extract_video_metadata
    from app.services.media_preview import create_media_thumbnail, create_video_thumbnail

    _media_dimensions_state.update({
        "running": True, "processed": 0, "total": 0, "updated": 0,
        "thumbnails": 0, "skipped": 0, "errors": 0, "last_error": "",
    })
    supported_types = ("image", "video")
    with SessionLocal() as db:
        _media_dimensions_state["total"] = db.scalar(
            select(func.count(MediaFile.id)).where(
                MediaFile.media_type.in_(supported_types),
                MediaFile.is_missing.is_(False),
            )
        ) or 0

    last_id = 0
    batch_size = 80
    while True:
        with SessionLocal() as db:
            batch = db.scalars(
                select(MediaFile)
                .where(
                    MediaFile.media_type.in_(supported_types),
                    MediaFile.is_missing.is_(False),
                    MediaFile.id > last_id,
                )
                .order_by(MediaFile.id)
                .limit(batch_size)
            ).all()
            if not batch:
                break

            for media in batch:
                last_id = media.id
                source = Path(media.path)
                if not source.is_file():
                    _media_dimensions_state["skipped"] += 1
                    _media_dimensions_state["processed"] += 1
                    continue
                try:
                    metadata = (
                        extract_video_metadata(str(source))
                        if media.media_type == "video"
                        else extract_image_metadata(str(source))
                    )
                    width = int(metadata.get("width") or 0)
                    height = int(metadata.get("height") or 0)
                    if width <= 0 or height <= 0:
                        raise ValueError("Не удалось определить визуальные размеры медиа.")
                    dimensions_changed = media.width != width or media.height != height
                    if dimensions_changed:
                        media.width = width
                        media.height = height
                    # Keep the same canonical metadata contract as a fresh stage-1
                    # scan, including encoded dimensions and the source rotation tag.
                    refreshed_metadata = json.dumps(metadata, ensure_ascii=False, default=str)
                    metadata_changed = media.source_metadata != refreshed_metadata
                    if metadata_changed:
                        media.source_metadata = refreshed_metadata
                    if dimensions_changed or metadata_changed:
                        _media_dimensions_state["updated"] += 1
                    try:
                        if media.media_type == "video":
                            media.thumbnail = create_video_thumbnail(source, media.id, frame_time=0.2)
                        else:
                            media.thumbnail = create_media_thumbnail(source, media.id, max_side=640, quality=82)
                        _media_dimensions_state["thumbnails"] += 1
                    except Exception as thumbnail_error:
                        _media_dimensions_state["errors"] += 1
                        _media_dimensions_state["last_error"] = str(thumbnail_error)[:500]
                        logger.warning("Не удалось обновить миниатюру медиа %s: %s", media.id, thumbnail_error)
                except Exception as exc:
                    _media_dimensions_state["errors"] += 1
                    _media_dimensions_state["last_error"] = str(exc)[:500]
                    logger.warning("Не удалось пересчитать размеры медиа %s: %s", media.id, exc)
                finally:
                    _media_dimensions_state["processed"] += 1

            db.commit()

async def _run_media_dimensions_repair():
    try:
        await asyncio.to_thread(_recalculate_media_dimensions_sync)
    except Exception as exc:
        _media_dimensions_state["last_error"] = str(exc)[:500]
        logger.exception("Ошибка пересчёта EXIF-размеров медиатеки")
    finally:
        _media_dimensions_state["running"] = False


@router.get('/maintenance/media-dimensions', dependencies=[Depends(require_admin)])
def media_dimensions_repair_status(actor: User = Depends(require_admin)):
    return dict(_media_dimensions_state)


@router.post('/maintenance/media-dimensions', dependencies=[Depends(require_admin)])
async def start_media_dimensions_repair(actor: User = Depends(require_admin)):
    global _media_dimensions_task
    if _media_dimensions_task and not _media_dimensions_task.done():
        return {"started": False, "status": dict(_media_dimensions_state)}
    _media_dimensions_state.update({
        "running": True, "processed": 0, "total": 0, "updated": 0,
        "thumbnails": 0, "skipped": 0, "errors": 0, "last_error": "",
    })
    _media_dimensions_task = asyncio.create_task(_run_media_dimensions_repair())
    return {"started": True, "status": dict(_media_dimensions_state)}


def _scan_catalog_sync(catalog_id: int):
    """Reconcile a catalog without duplicate rows; apply current privacy/group policies to old files too."""
    allowed = {x.strip().lower() for x in settings.scan_extensions.split(',') if x.strip()} | IMAGE | VIDEO | AUDIO
    adult_markers = ('18+', '18 plus', 'nsfw', 'adult', 'xxx', 'эротик', 'порно', 'для взрослых')
    found = skipped = errors = seen = changed_count = 0
    with SessionLocal() as db:
        catalog = db.get(Catalog, catalog_id)
        if not catalog:
            raise RuntimeError('Каталог был удалён до начала сканирования')
        root = Path(catalog.path)
        if not root.is_dir():
            raise RuntimeError('Каталог сейчас недоступен. Проверь диск и подключение.')
        root_path = str(root.resolve())
        prefix = root_path.rstrip('/\\') + os.sep
        path_prefix = func.lower(MediaFile.path).startswith(prefix.lower()) if os.name == 'nt' else MediaFile.path.startswith(prefix)
        existing_rows = db.execute(select(MediaFile.id, MediaFile.path, MediaFile.size, MediaFile.mtime, MediaFile.is_missing)
                                   .where(path_prefix)).all()
        path_key = lambda value: os.path.normcase(os.path.normpath(str(value)))
        existing = {path_key(row.path): (row.id, row.size, row.mtime, row.is_missing) for row in existing_rows}
        catalog.scan_status = 'scanning'; catalog.scan_seen = 0; catalog.scan_added = 0
        catalog.scan_errors = 0; catalog.scan_error = ''; db.commit()
        generated_count = db.scalar(select(func.count(Group.id)).where(Group.is_auto_generated.is_(True), Group.kind == 'folder')) or 0
        batch = 0
        current = root_path
        last_progress_publish = time.monotonic()

        def publish_progress(force=False):
            nonlocal last_progress_publish
            now = time.monotonic()
            if not force and now - last_progress_publish < 2.0:
                return
            last_progress_publish = now
            from app.services.realtime import hub
            payload = {'type':'catalog.progress','catalog_id':catalog_id,'seen':seen,'added':found,
                       'updated':changed_count-found,'skipped':skipped,'errors':errors,
                       'status':'scanning','current_path':current}
            hub.publish_threadsafe(payload)
            hub.publish_threadsafe({'type':'library.changed','source':'catalog-scan','batch':True,
                                    'catalog_id':catalog_id,'files_checked':seen,'added':found})

        publish_progress(force=True)

        def onerror(exc):
            nonlocal errors
            errors += 1

        def apply_privacy_and_folder_groups(media, media_path: str):
            nonlocal generated_count
            path_folded = media_path.casefold()
            if any(token in path_folded for token in adult_markers) and media.adult_source != 'reviewed':
                media.is_adult = True; media.adult_classification = 'confirmed'; media.adult_source = 'folder'
                media.adult_confidence = 1.0; media.adult_reason = 'Обнаружен маркер 18+ в пути каталога.'
            if not settings.auto_create_groups and not settings.auto_fill_groups:
                return
            for folder in Path(media_path).parents:
                try:
                    folder_resolved = str(folder.resolve())
                    if os.path.normcase(folder_resolved) == os.path.normcase(root_path):
                        break
                    if os.path.normcase(os.path.commonpath([root_path, folder_resolved])) != os.path.normcase(root_path):
                        continue
                except (OSError, ValueError):
                    continue
                normalized = os.path.normcase(folder_resolved)
                folder_group = db.scalar(select(Group).where(Group.kind == 'folder', Group.auto_created_from == normalized))
                folder_adult = any(token in (folder.name + ' ' + folder_resolved).casefold() for token in adult_markers)
                if not folder_group and settings.auto_create_groups and generated_count < 250:
                    folder_group = Group(name=folder.name[:255], description=f'Материалы из каталога {folder}',
                        kind='folder', rules=folder_resolved, auto_enabled=True, threshold=.95,
                        is_auto_generated=True, auto_created_from=normalized, is_adult=folder_adult,
                        adult_access_mode='owner_admin')
                    db.add(folder_group); db.flush(); generated_count += 1
                elif folder_group and folder_adult and not folder_group.is_adult:
                    folder_group.is_adult = True; folder_group.adult_access_mode = 'owner_admin'
                if folder_group and folder_group.auto_enabled and settings.auto_fill_groups:
                    linked = db.scalar(select(GroupFile.id).where(GroupFile.group_id == folder_group.id, GroupFile.file_id == media.id))
                    if not linked:
                        db.add(GroupFile(group_id=folder_group.id, file_id=media.id, source='folder-scan'))
                    if (folder_group.is_adult or any(token in (folder_group.name + ' ' + folder_group.description + ' ' + (folder_group.rules or '')).casefold() for token in adult_markers)) and not media.is_adult:
                        media.is_adult = True; media.adult_classification = 'confirmed'; media.adult_source = 'group'
                        media.adult_confidence = 1.0; media.adult_reason = 'Материал входит в защищённую группу 18+.'

        for current, dirs, filenames in os.walk(root_path, topdown=True, onerror=onerror, followlinks=False):
            if not catalog.recursive:
                dirs[:] = []
            else:
                dirs[:] = [d for d in dirs if not d.startswith('.') and d.casefold() not in {
                    '$recycle.bin', 'system volume information', 'windows', 'program files',
                    'program files (x86)', 'programdata', 'recovery', 'perflogs', 'appdata',
                    'node_modules', '.git', '.venv', '__pycache__', '.runtime'
                }]
            for filename in filenames:
                candidate = Path(current) / filename
                if candidate.suffix.lower() not in allowed:
                    continue
                seen += 1
                try:
                    path = str(candidate.resolve())
                    stat = candidate.stat()
                    key_path = path_key(path)
                    previous = existing.get(key_path)
                    if previous:
                        media_id, previous_size, previous_mtime, was_missing = previous
                        unchanged = previous_size == stat.st_size and previous_mtime == stat.st_mtime and not was_missing
                        if unchanged and not settings.auto_create_groups and not settings.auto_fill_groups and not any(token in path.casefold() for token in adult_markers):
                            skipped += 1
                            publish_progress()
                            continue
                        media = db.get(MediaFile, media_id)
                        if not media:
                            existing.pop(key_path, None)
                            previous = None
                        elif not unchanged:
                            media.size = stat.st_size; media.mtime = stat.st_mtime; media.is_missing = False
                            media.status = 'pending'; media.progress = 0; media.stage = 'hashing'; media.error = ''; media.sha256=None; media.fast_hash=None; media.content_fingerprint=''; media.hash_status='pending'; media.analysis_fingerprint=''; media.analyzed_at=None
                            db.query(Job).filter(Job.file_id == media.id, Job.status.in_(['queued', 'error'])).delete(synchronize_session=False)
                            hash_worker.enqueue(db, media, queue_ai=bool(settings.auto_ai_analysis))
                            changed_count += 1
                        else:
                            skipped += 1
                    if not previous:
                        kind = 'audio' if candidate.suffix.lower() in AUDIO else 'video' if candidate.suffix.lower() in VIDEO else 'image'
                        media = MediaFile(path=path, name=candidate.name, extension=candidate.suffix.lower(), media_type=kind,
                            size=stat.st_size, mtime=stat.st_mtime, status='pending')
                        try:
                            # Isolate a concurrent duplicate insert to a SAVEPOINT. A watcher
                            # may index this same path while this scan is in progress.
                            with db.begin_nested():
                                db.add(media)
                                db.flush()
                        except IntegrityError:
                            media = db.scalar(select(MediaFile).where(MediaFile.path == path))
                            if media is None and os.name == 'nt':
                                media = db.scalar(select(MediaFile).where(func.lower(MediaFile.path) == path.lower()).limit(1))
                            if media is None:
                                raise
                            unchanged_after_race = media.size == stat.st_size and media.mtime == stat.st_mtime and not media.is_missing
                            if not unchanged_after_race:
                                media.size=stat.st_size; media.mtime=stat.st_mtime; media.is_missing=False
                                media.status='pending'; media.progress=0; media.stage='hashing'; media.error=''
                                media.sha256=None; media.fast_hash=None; media.content_fingerprint=''; media.hash_status='pending'
                                media.analysis_fingerprint=''; media.analyzed_at=None
                                hash_worker.enqueue(db, media, queue_ai=bool(settings.auto_ai_analysis))
                                changed_count += 1
                            else:
                                skipped += 1
                        else:
                            found += 1
                            hash_worker.enqueue(db, media, queue_ai=bool(settings.auto_ai_analysis))
                            changed_count += 1
                        existing[key_path] = (media.id, stat.st_size, stat.st_mtime, False)
                    else:
                        existing[key_path] = (media.id, stat.st_size, stat.st_mtime, False)
                    apply_privacy_and_folder_groups(media, path)
                    batch += 1
                except (OSError, PermissionError):
                    errors += 1
                except Exception as exc:
                    import logging
                    logging.getLogger('rosh.catalog_scan').exception('Ошибка индексации файла %s', candidate)
                    errors += 1
                if batch >= 400 or seen % 1000 == 0:
                    catalog.scan_seen = seen; catalog.scan_added = found; catalog.scan_errors = errors
                    db.commit(); batch = 0
                publish_progress()
        catalog.scan_seen = seen; catalog.scan_added = found; catalog.scan_errors = errors
        catalog.scan_status = 'completed_with_errors' if errors else 'completed'
        catalog.scan_error = f'Ошибок доступа: {errors}' if errors else ''
        catalog.last_scanned_at = datetime.utcnow()
        db.commit()
    from app.services.realtime import hub
    hub.publish_threadsafe({'type':'catalog.progress','catalog_id':catalog_id,'seen':seen,'added':found,
                            'updated':changed_count-found,'skipped':skipped,'errors':errors,
                            'status':catalog.scan_status,'current_path':''})
    hub.publish_threadsafe({'type':'library.changed','reason':'catalog-scan-complete','catalogs':[{'id':catalog_id,'scan_status':catalog.scan_status,'files_added':found}],'files':[]})
    return {"discovered": found, "updated": changed_count - found, "skipped": skipped,
            "errors": errors, "total_seen": seen}


async def _run_catalog_scan(catalog_id: int):
    try:
        result=await asyncio.to_thread(_scan_catalog_sync,catalog_id)
        if result.get('discovered') or result.get('updated'):
            hash_worker.wake()
    except Exception as exc:
        with SessionLocal() as db:
            catalog=db.get(Catalog,catalog_id)
            if catalog:
                catalog.scan_status='error';catalog.scan_error=str(exc);db.commit()
    finally:
        _active_catalog_scans.pop(catalog_id,None)


def _schedule_catalog_scan(catalog_id: int):
    task=_active_catalog_scans.get(catalog_id)
    if task and not task.done():
        return False
    _active_catalog_scans[catalog_id]=asyncio.create_task(_run_catalog_scan(catalog_id))
    return True


@router.post('/catalogs/{catalog_id}/scan')
async def scan_catalog(catalog_id:int,db:Session=Depends(get_db)):
    c=db.get(Catalog,catalog_id)
    if not c: raise HTTPException(404,'Каталог не найден')
    if not Path(c.path).is_dir(): raise HTTPException(400,'Каталог сейчас недоступен. Проверь диск E: и подключение.')
    if not _schedule_catalog_scan(catalog_id):
        return {"status":"scanning","message":"Сканирование этого каталога уже идёт"}
    c.scan_status='scanning';c.scan_seen=0;c.scan_added=0;c.scan_errors=0;c.scan_error='';db.commit()
    return {"status":"scanning","message":"Сканирование запущено в фоне. Можно закрыть это окно и следить за прогрессом в админке."}


@router.post('/scan-all')
async def scan_all(db:Session=Depends(get_db)):
    ids=[c.id for c in db.scalars(select(Catalog).where(Catalog.enabled.is_(True))).all()]
    started=[catalog_id for catalog_id in ids if _schedule_catalog_scan(catalog_id)]
    return {"catalogs":ids,"started":started,"message":"Сканирование подключённых каталогов запущено в фоне."}

@router.delete('/catalogs/{catalog_id}')
def delete_catalog(catalog_id:int,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    raise HTTPException(
        409,
        "Безопасное удаление требует выбора: POST /catalogs/{id}/remove с mode='hide' или mode='delete'. Исходные файлы никогда не удаляются."
    )


@router.get('/catalogs/{catalog_id}/remove/progress')
def catalog_removal_progress(catalog_id:int,actor:User=Depends(require_admin)):
    state = _catalog_removal_progress.get(int(catalog_id))
    if state is None:
        return {
            "catalog_id": int(catalog_id), "active": False, "completed": False,
            "error": False, "percent": 0, "processed": 0, "total": 0,
            "stage": "idle", "message": "",
        }
    return dict(state)


@router.post('/catalogs/{catalog_id}/remove')
async def remove_catalog(catalog_id:int,payload:dict,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    catalog=db.get(Catalog,catalog_id)
    if not catalog: raise HTTPException(404,'Каталог не найден')
    mode=str(payload.get('mode') or '').strip().lower()
    if mode not in {'hide','delete'}:
        raise HTTPException(400,"Выбери режим удаления: hide или delete.")

    _set_catalog_removal_progress(
        catalog_id, mode=mode, active=True, completed=False, error=False,
        percent=2, stage="preparing", message="Подготовка каталога к безопасной очистке…",
        processed=0, total=0,
    )
    root=catalog.path
    # Cancel an in-progress scan before changing the catalog's visibility.
    scan_task=_active_catalog_scans.get(catalog_id)
    if scan_task and not scan_task.done():
        scan_task.cancel()
    _set_catalog_removal_progress(
        catalog_id, percent=7, stage="stopping_scan",
        message="Останавливаем сканирование каталога…",
    )
    disable_info=_disable_catalog_and_queues(db,catalog)
    db.commit()
    watcher.refresh()
    _set_catalog_removal_progress(
        catalog_id, percent=13, stage="stopping_workers",
        message="Каталог отключён. Останавливаем связанные фоновые задачи…",
    )
    # The graph builder owns Kuzu while processing a batch. Ask it to stop
    # before catalog deletion so it cannot recreate groups after cleanup.
    from app.services.graph_intelligence import graph_intelligence
    if graph_intelligence.status().get("active"):
        _set_catalog_removal_progress(
            catalog_id, percent=16, stage="stopping_graph",
            message="Останавливаем построение графа знаний…",
        )
        graph_intelligence.stop()
        graph_deadline=time.monotonic()+6.0
        while graph_intelligence.status().get("active") and time.monotonic()<graph_deadline:
            _set_catalog_removal_progress(
                catalog_id, percent=18, stage="stopping_graph",
                message="Граф знаний завершает текущий пакет…",
            )
            await asyncio.sleep(0.05)
        if graph_intelligence.status().get("active"):
            _set_catalog_removal_progress(
                catalog_id, active=False, error=True, stage="error",
                message="Не удалось безопасно остановить построение графа. Каталог уже отключён; повтори операцию после остановки AI.",
            )
            raise HTTPException(
                409,
                "AI-построитель графа ещё завершает текущий пакет. Каталог уже выключен; повтори удаление после остановки построения."
            )
    # Cancel only exclusive work. A shared file remains active under another enabled source.
    keep=set(disable_info.get('shared_file_ids') or [])
    processor.cancel_catalog(catalog_id,keep_file_ids=keep)
    hash_worker.cancel_catalog(catalog_id,keep_file_ids=keep)
    if processing_scope.get_active_catalog_id()==catalog_id:
        processing_scope.set_active_catalog_id(None)
    _set_catalog_removal_progress(
        catalog_id, percent=23, stage="canceling_queues",
        message="Очереди AI, хеширования и распознавания лиц остановлены для файлов этого каталога…",
    )
    exclusive_catalog_ids = set(disable_info.get('exclusive_file_ids') or []) - keep

    def is_active_exclusive(current):
        return (
            int((current or {}).get('catalog_id') or 0)==catalog_id
            and (current or {}).get("file_id") is not None
            and int(current["file_id"]) in exclusive_catalog_ids
        )

    def is_face_active_exclusive():
        current = face_worker.current or {}
        current_ids = set()
        for value in (current.get("file_ids") or []):
            try:
                current_ids.add(int(value))
            except (TypeError, ValueError):
                continue
        try:
            if current.get("file_id") is not None:
                current_ids.add(int(current["file_id"]))
        except (TypeError, ValueError):
            pass
        return bool(current_ids & exclusive_catalog_ids)

    deadline=time.monotonic()+6.0
    while time.monotonic()<deadline:
        ai_active=is_active_exclusive(processor.current)
        hash_active=is_active_exclusive(hash_worker.current)
        face_active=is_face_active_exclusive()
        if not ai_active and not hash_active and not face_active:
            break
        elapsed = 6.0 - max(0.0, deadline - time.monotonic())
        wait_percent = 25 + min(9, int(elapsed / 6.0 * 9))
        _set_catalog_removal_progress(
            catalog_id, percent=wait_percent, stage="waiting_for_workers",
            message="Ждём завершения текущего файла, чтобы не повредить базу анализа…",
        )
        await asyncio.sleep(0.05)
    ai_active=is_active_exclusive(processor.current)
    hash_active=is_active_exclusive(hash_worker.current)
    face_active=is_face_active_exclusive()
    _set_catalog_removal_progress(
        catalog_id, percent=37, stage="workers_stopped",
        message="Фоновые операции завершены. Подготавливаем данные каталога…",
    )

    if mode=='hide':
        if ai_active or hash_active or face_active:
            db.commit()
            _set_catalog_removal_progress(
                catalog_id, active=False, error=True, stage="error",
                message="Каталог выключен, но один из текущих процессов ещё работает. Повтори операцию после его завершения.",
            )
            raise HTTPException(
                409,
                'Каталог уже выключен, но текущая операция ещё работает. Повтори скрытие после завершения операции: очистка лиц должна выполняться без гонки с анализатором.'
            )

        # A hidden catalog must not leave face cards, face crops or searchable
        # person profiles behind. Original media and non-face analysis are kept.
        _set_catalog_removal_progress(
            catalog_id, percent=56, stage="clearing_faces",
            message="Очищаем лица и персональные миниатюры скрытого каталога…",
        )
        with face_worker._mutation_lock:
            face_cleanup = clear_face_data_for_media(
                db,
                disable_info.get('exclusive_file_ids') or [],
                rescan_on_restore=True,
            )
        db.commit()
        _set_catalog_removal_progress(
            catalog_id, percent=84, stage="pruning_previews",
            message="Удаляем неиспользуемые миниатюры лиц…",
            processed=int(face_cleanup.get('regions') or 0),
            total=int(face_cleanup.get('regions') or 0),
        )
        crop_cleanup = prune_orphaned_face_crops(db)
        watcher.refresh()
        _set_catalog_removal_progress(
            catalog_id, active=False, completed=True, error=False, percent=100,
            stage="completed", message="Каталог скрыт, анализ остановлен, данные лиц очищены.",
        )
        hub.publish_threadsafe({
            'type':'library.changed',
            'reason':'catalog-hidden-face-data-cleared',
            'catalogs':[catalog_id],
            'files':[],
        })
        return {
            'ok':True,'mode':'hide','catalog_id':catalog_id,
            'current_operation_finishing':False,
            'hidden_media':len(disable_info.get('exclusive_file_ids') or []),
            'preserved_shared_media':len(disable_info.get('shared_file_ids') or []),
            'removed_face_regions':face_cleanup['regions'],
            'removed_face_profiles':face_cleanup['profiles'],
            'removed_face_previews':crop_cleanup['files'],
            'queued_face_rescans_on_restore':face_cleanup['queued_scans'],
            'message':'Каталог скрыт. Его файлы исключены из поиска, лица и превью лиц удалены, пустые профили очищены. При повторном включении лица можно построить заново; оригинальные медиа и остальной анализ сохранены.'
        }

    if ai_active or hash_active or face_active:
        db.commit()
        _set_catalog_removal_progress(
            catalog_id, active=False, error=True, stage="error",
            message="Текущая задача ещё завершает безопасную отмену. Каталог уже выключен; повтори удаление после выхода файла из очереди.",
        )
        raise HTTPException(409,'Текущая операция ещё завершает безопасную отмену. Каталог уже выключен; повтори удаление данных после исчезновения текущего файла из очереди.')

    # Delete derived records only for media exclusively owned by this catalog.
    # A nested/overlapping catalog keeps its shared media and analysis.
    other_catalogs=db.scalars(select(Catalog).where(Catalog.id!=catalog_id)).all()
    media_rows=db.scalars(select(MediaFile).where(
        MediaFile.path==root
    )).all()
    prefix=root.rstrip('/\\')+os.sep
    media_rows.extend(db.scalars(select(MediaFile).where(MediaFile.path.startswith(prefix))).all())
    unique={int(item.id):item for item in media_rows}
    delete_ids=[]
    shared_ids=[]
    for media in unique.values():
        shared=any(_catalog_path_contains(media.path,other.path) for other in other_catalogs)
        if shared:
            shared_ids.append(int(media.id))
        else:
            delete_ids.append(int(media.id))

    _set_catalog_removal_progress(
        catalog_id, percent=42, stage="counting_media",
        message=f"Найдено файлов для очистки: {len(delete_ids)}. Общие файлы другого каталога будут сохранены.",
        processed=0, total=len(delete_ids),
    )
    _set_catalog_removal_progress(
        catalog_id, percent=46, stage="clearing_faces",
        message="Удаляем кластеры лиц и связанные персональные данные…",
    )
    face_cleanup = clear_face_data_for_media(db, delete_ids, rescan_on_restore=False)
    _set_catalog_removal_progress(
        catalog_id, percent=50, stage="cleaning_previews_and_vectors",
        message="Очищаем векторы, хеши, миниатюры и кадры файлов…",
        processed=0, total=len(delete_ids),
    )
    event_ids=[]
    removed_bytes=0
    thumbnails_dir=resolve_data_path(settings.data_dir)/'thumbnails'
    frames_dir=resolve_data_path(settings.data_dir)/'frames'
    progress_interval = max(1, len(delete_ids) // 80)
    for index, media_id in enumerate(delete_ids, start=1):
        media=db.get(MediaFile,media_id)
        if not media:
            if index % progress_interval == 0 or index == len(delete_ids):
                _set_catalog_removal_progress(
                    catalog_id, percent=50 + int(index / max(1, len(delete_ids)) * 20),
                    processed=index, total=len(delete_ids),
                    stage="cleaning_previews_and_vectors",
                    message=f"Очищены индексы и превью: {index} из {len(delete_ids)} файлов…",
                )
                await asyncio.sleep(0)
            continue
        removed_bytes+=int(media.size or 0)
        event_ids.extend(db.scalars(select(MediaEvent.event_id).where(MediaEvent.file_id==media_id)).all())
        try: processor.vectors.delete(media_id)
        except Exception as exc: logger.warning("Vector cleanup for media %s: %s",media_id,exc)
        try:
            target=(thumbnails_dir/Path(media.thumbnail).name) if media.thumbnail else (thumbnails_dir/f'{media_id}.jpg')
            target.unlink(missing_ok=True)
            shutil.rmtree(frames_dir/str(media_id),ignore_errors=True)
        except OSError:
            pass
        if index % progress_interval == 0 or index == len(delete_ids):
            _set_catalog_removal_progress(
                catalog_id, percent=50 + int(index / max(1, len(delete_ids)) * 20),
                processed=index, total=len(delete_ids),
                stage="cleaning_previews_and_vectors",
                message=f"Очищены индексы и превью: {index} из {len(delete_ids)} файлов…",
            )
            await asyncio.sleep(0)

    _set_catalog_removal_progress(
        catalog_id, percent=72, stage="cleaning_graph",
        message="Удаляем связи файлов в графе знаний…",
    )
    if delete_ids:
        try:
            processor.graph.delete_media_batch(delete_ids)
        except Exception as exc:
            logger.warning("Batch graph cleanup for catalog %s failed: %s", catalog_id, exc)
        batch_size = 500
        batch_total = (len(delete_ids) + batch_size - 1) // batch_size
        for batch_index, start in enumerate(range(0,len(delete_ids),batch_size), start=1):
            batch=delete_ids[start:start+batch_size]
            db.query(ProcessingStageRecord).filter(ProcessingStageRecord.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(Job).filter(Job.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(HashJob).filter(HashJob.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(VisualEmbeddingJob).filter(VisualEmbeddingJob.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(NudeDetectionJob).filter(NudeDetectionJob.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(FaceRegion).filter(FaceRegion.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(GroupFile).filter(GroupFile.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(MediaEvent).filter(MediaEvent.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(MediaFile).filter(MediaFile.id.in_(batch)).delete(synchronize_session=False)
            _set_catalog_removal_progress(
                catalog_id,
                percent=74 + int(batch_index / max(1, batch_total) * 17),
                processed=min(batch_index * batch_size, len(delete_ids)),
                total=len(delete_ids),
                stage="deleting_database_rows",
                message=f"Удаление записей анализа: {min(batch_index * batch_size, len(delete_ids))} из {len(delete_ids)} файлов…",
            )
            await asyncio.sleep(0)

    _set_catalog_removal_progress(
        catalog_id, percent=93, stage="deleting_events",
        message="Удаляем пустые события и запись каталога…",
        processed=len(delete_ids), total=len(delete_ids),
    )
    for event_id in set(map(int,event_ids)):
        if not db.scalar(select(MediaEvent.id).where(MediaEvent.event_id==event_id).limit(1)):
            event=db.get(Event,event_id)
            if event: db.delete(event)
    db.delete(catalog)
    db.commit()
    _set_catalog_removal_progress(
        catalog_id, percent=96, stage="pruning_previews",
        message="Удаляем оставшиеся неиспользуемые миниатюры…",
    )
    crop_cleanup = prune_orphaned_face_crops(db)
    try:
        _set_catalog_removal_progress(
            catalog_id, percent=98, stage="pruning_graph",
            message="Завершаем очистку AI-графа и осиротевших связей…",
        )
        # The catalog has been deleted, so remove its AI hierarchy as well.
        # Shared media rows remain in other catalog branches and are preserved.
        processor.graph.clear_ai_clusters_for_catalog_paths([root])
        # Reconcile the remaining graph against authoritative SQLite state.
        # This also removes orphaned multimodal nodes after the last file link
        # disappears (people, places, folders, groups, audio and transcript nodes).
        valid_media_ids=db.scalars(select(MediaFile.id)).all()
        valid_catalog_paths=db.scalars(select(Catalog.path)).all()
        cleanup=processor.graph.prune_orphaned(valid_media_ids,valid_catalog_paths)
        logger.info("Catalog %s graph cleanup completed: %s",catalog_id,cleanup)
    except Exception as exc:
        logger.warning("AI graph cleanup for catalog %s failed: %s", catalog_id, exc)
    watcher.refresh()
    from app.services.realtime import hub
    _set_catalog_removal_progress(
        catalog_id, active=False, completed=True, error=False, percent=100,
        processed=len(delete_ids), total=len(delete_ids),
        stage="completed", message=f"Удаление завершено. Очищено файлов: {len(delete_ids)}.",
    )
    hub.publish_threadsafe({'type':'library.changed','reason':'catalog-data-deleted','catalogs':[],'files':[]})
    return {
        'ok':True,'mode':'delete','catalog_id':catalog_id,
        'deleted_media':len(delete_ids),'preserved_shared_media':len(shared_ids),
        'deleted_face_regions':face_cleanup['regions'],
        'deleted_face_profiles':face_cleanup['profiles'],
        'deleted_face_previews':crop_cleanup['files'],
        'deleted_source_bytes':0,'unindexed_source_bytes':removed_bytes,
        'message':f'Удалены анализы, хеши, очереди, лица, превью лиц, пустые профили, связи и индексы для {len(delete_ids)} файлов. Оригиналы на диске не удалялись; общие файлы другого каталога сохранены.'
    }

@router.post('/import-files')
def import_files(payload:dict,db:Session=Depends(get_db)):
    paths=payload.get('paths') or []
    if not isinstance(paths,list) or not paths: raise HTTPException(400,'Список путей пуст')
    imported=0; skipped=0; errors=[]; changed_items=[]
    allowed={x.strip().lower() for x in settings.scan_extensions.split(',') if x.strip()} | IMAGE | VIDEO | AUDIO
    for raw in paths[:500]:
        try:
            path=Path(str(raw).strip().strip('"')).expanduser()
            if not path.is_file() or path.suffix.lower() not in allowed:
                errors.append({"path":str(raw),"error":"Файл не найден или формат не поддерживается"}); continue
            resolved=str(path.resolve())
            existing=db.scalar(select(MediaFile).where(MediaFile.path==resolved))
            if existing:
                skipped+=1; changed_items.append({'id':existing.id,'path':existing.path,'name':existing.name,'media_type':existing.media_type}); continue
            stat=path.stat(); kind='audio' if path.suffix.lower() in AUDIO else 'video' if path.suffix.lower() in VIDEO else 'image'
            media=MediaFile(path=resolved,name=path.name,extension=path.suffix.lower(),media_type=kind,size=stat.st_size,mtime=stat.st_mtime,status='queued')
            db.add(media); db.flush()
            hash_worker.enqueue(db, media, queue_ai=bool(settings.auto_ai_analysis))
            changed_items.append({'id':media.id,'path':media.path,'name':media.name,'media_type':media.media_type})
            imported+=1
        except Exception as exc: errors.append({"path":str(raw),"error":str(exc)})
    db.commit()
    if imported: hash_worker.wake()
    if changed_items:
        from app.services.realtime import hub
        hub.publish_threadsafe({'type':'library.changed','reason':'external-media-import','catalogs':[],'files':changed_items,'imported':imported,'skipped':skipped})
    return {"imported":imported,"skipped":skipped,"errors":errors,"hashing_queued":bool(imported),"ai_analysis_queued":bool(imported and settings.auto_ai_analysis)}




@router.get('/nudenet/status')
def nudenet_status(actor:User=Depends(require_user)):
    from app.workers.nude_worker import nude_worker
    return nude_worker.status()


@router.post('/nudenet/rebuild')
def nudenet_rebuild(actor:User=Depends(require_admin)):
    if not settings.enable_nudenet: raise HTTPException(409,'Сначала включи NudeNet в настройках.')
    try: from nudenet import NudeDetector  # noqa: F401
    except Exception: raise HTTPException(409,'NudeNet не установлен. Установи backend/requirements-advanced.txt.')
    from app.workers.nude_worker import nude_worker
    count=nude_worker.enqueue_all()
    return {'queued':count,'message':f'В очередь NudeNet добавлено: {count}. Ollama Vision и Whisper повторно не запускаются.'}


@router.get('/visual-index/status')
def visual_index_status(actor:User=Depends(require_user)):
    from app.workers.visual_worker import visual_worker
    return visual_worker.status()


@router.post('/visual-index/rebuild')
def rebuild_visual_index(actor:User=Depends(require_admin)):
    if not settings.enable_siglip:
        raise HTTPException(409,'Сначала включи SigLIP в настройках.')
    from app.workers.visual_worker import visual_worker
    try:
        import torch, transformers, sentencepiece  # noqa: F401
        import google.protobuf  # noqa: F401
    except Exception:
        raise HTTPException(
            409,
            'Для SigLIP нужны PyTorch, Transformers, SentencePiece и Protobuf. '
            'Установи модуль «SigLIP» в разделе «Модули» или выполни '
            'python -m pip install -r backend/requirements.txt; затем перезапусти GraphSieve.',
        )
    try: count=visual_worker.enqueue_all()
    except Exception as exc: raise HTTPException(503,f'Не удалось поставить визуальный индекс в очередь: {exc}')
    return {'queued':count,'message':f'В очередь визуальных эмбеддингов добавлено: {count}'}


@router.get('/processing/capabilities')
def processing_capabilities(actor:User=Depends(require_user)):
    from app.services.resource_scheduler import scheduler
    from app.services.siglip import siglip_encoder
    try: resources=scheduler.snapshot().__dict__
    except Exception as exc: resources={'error':str(exc)}
    optional={}
    optional_imports = {
        'scenedetect': 'scenedetect',
        'imagehash': 'imagehash',
        'nudenet': 'nudenet',
        'transformers': 'transformers',
        'torch': 'torch',
        'sentencepiece': 'sentencepiece',
        'protobuf': 'google.protobuf',
    }
    for label, module in optional_imports.items():
        try:
            __import__(module); optional[label]=True
        except Exception:
            optional[label]=False
    return {'resources':resources,'optional_dependencies':optional,'siglip':siglip_encoder.status(),
            'settings':{'scene_detection':settings.enable_scene_detection,'perceptual_hash':settings.enable_perceptual_hash,
                        'nudenet':settings.enable_nudenet,'siglip':settings.enable_siglip,
                        'pause_heavy_on_pressure':settings.pause_heavy_on_pressure,'compute_device_mode':settings.compute_device_mode,
                        'resource_gpu_free_mb':settings.resource_gpu_free_mb,'resource_cpu_limit':settings.resource_cpu_limit,
                        'resource_memory_limit':settings.resource_memory_limit}}


@router.post('/queue/hash/build-perceptual')
def build_perceptual_hashes(actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    if not settings.enable_perceptual_hash:
        raise HTTPException(409,'Сначала включи perceptual hash в настройках.')
    try: import imagehash  # noqa: F401
    except Exception: raise HTTPException(409,'ImageHash не установлен. Обнови зависимости backend.')
    rows=db.scalars(select(MediaFile).where(MediaFile.media_type=='image',MediaFile.is_missing.is_(False),MediaFile.sha256.is_not(None),MediaFile.hash_status=='done',or_(MediaFile.perceptual_hash.is_(None),MediaFile.perceptual_hash=='',func.length(MediaFile.perceptual_hash)<32))).all()
    count=0
    for media in rows:
        job=db.scalar(select(HashJob).where(HashJob.file_id==media.id))
        if job and job.status=='processing': continue
        if job:
            job.status='pending'; job.perceptual_only=True; job.queue_ai=False; job.error=''; job.retry_after=None; job.lease_until=None; job.worker_id=''; job.attempts=0
        else: db.add(HashJob(file_id=media.id,status='pending',perceptual_only=True,queue_ai=False))
        count+=1
    db.commit()
    if count:
        hash_worker.resume()
        hash_worker.wake()
    return {'queued':count,'message':f'В очередь pHash поставлено: {count}. AI-анализ повторно не запускается.'}


@router.post('/queue/hash/retry-failed')
def retry_failed_hash_jobs(actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    failed=db.scalars(select(HashJob).where(HashJob.status=='failed')).all()
    count=0
    for job in failed:
        job.status='pending'; job.attempts=0; job.error=''; job.retry_after=None; job.lease_until=None; job.worker_id=''
        media=db.get(MediaFile,job.file_id)
        if media: media.hash_status='pending'
        count+=1
    db.commit()
    if count:
        hash_worker.resume()
        hash_worker.wake()
    return {'requeued':count,'message':f'Повторно поставлено в очередь: {count}'}


@router.get('/queue/hash-status')
def hash_queue_status():
    """Operational status for the persistent, lightweight hashing queue."""
    return hash_worker.status()


@router.get('/queue/hash-audit')
def hash_queue_audit(
    catalog_id:int|None=Query(None,ge=1),
    actor:User=Depends(require_user),
    db:Session=Depends(get_db),
):
    """Count media whose primary checksums or optional perceptual hashes are missing."""
    core_missing=or_(
        MediaFile.fast_hash.is_(None),MediaFile.fast_hash=='',
        MediaFile.sha256.is_(None),MediaFile.sha256=='',
        MediaFile.content_fingerprint.is_(None),MediaFile.content_fingerprint=='',
        MediaFile.hash_status!='done',
    )
    perceptual_missing=and_(
        MediaFile.media_type=='image',
        or_(MediaFile.perceptual_hash.is_(None),MediaFile.perceptual_hash=='',func.length(MediaFile.perceptual_hash)<32),
    )
    base=select(MediaFile.id).where(MediaFile.is_missing.is_(False))
    if catalog_id is not None:
        if not db.get(Catalog,catalog_id):
            raise HTTPException(404,'Каталог не найден.')
        scope_filter=catalog_path_filter(db,catalog_id)
        if scope_filter is not None:
            base=base.where(scope_filter)
    total=int(db.scalar(select(func.count()).select_from(base.subquery())) or 0)
    core_count=int(db.scalar(select(func.count(MediaFile.id)).where(MediaFile.id.in_(base),core_missing)) or 0)
    p_hash_count=int(db.scalar(select(func.count(MediaFile.id)).where(MediaFile.id.in_(base),perceptual_missing)) or 0)
    queue=hash_worker.status()
    try:
        import imagehash  # noqa: F401
        imagehash_available=True
    except Exception:
        imagehash_available=False
    return {
        'total_media':total,
        'missing_core_hashes':core_count,
        'missing_perceptual_hashes':p_hash_count,
        'perceptual_enabled':bool(settings.enable_perceptual_hash),
        'perceptual_available':imagehash_available,
        'hash_worker_running':bool(queue.get('running')),
        'queue_counts':queue.get('counts') or {},
    }


@router.post('/queue/hash/rebuild-missing')
def rebuild_missing_hashes(
    include_perceptual:bool=True,
    catalog_id:int|None=Query(None,ge=1),
    actor:User=Depends(require_admin),
    db:Session=Depends(get_db),
):
    """Queue only files with missing primary hashes and/or optional image pHash."""
    if catalog_id is not None and not db.get(Catalog,catalog_id):
        raise HTTPException(404,'Каталог не найден.')

    p_hash_available=True
    if include_perceptual and settings.enable_perceptual_hash:
        try:
            import imagehash  # noqa: F401
        except Exception:
            p_hash_available=False

    queue_perceptual=bool(include_perceptual and settings.enable_perceptual_hash and p_hash_available)
    core_missing=or_(
        MediaFile.fast_hash.is_(None),MediaFile.fast_hash=='',
        MediaFile.sha256.is_(None),MediaFile.sha256=='',
        MediaFile.content_fingerprint.is_(None),MediaFile.content_fingerprint=='',
        MediaFile.hash_status!='done',
    )
    perceptual_missing=and_(
        MediaFile.media_type=='image',
        or_(MediaFile.perceptual_hash.is_(None),MediaFile.perceptual_hash=='',func.length(MediaFile.perceptual_hash)<32),
    )
    needs_work=or_(core_missing,perceptual_missing) if queue_perceptual else core_missing

    base=select(
        MediaFile.id,MediaFile.path,MediaFile.media_type,
        MediaFile.fast_hash,MediaFile.sha256,MediaFile.content_fingerprint,
        MediaFile.hash_status,MediaFile.perceptual_hash,
    ).where(MediaFile.is_missing.is_(False),needs_work).order_by(MediaFile.id.asc())
    if catalog_id is not None:
        scope_filter=catalog_path_filter(db,catalog_id)
        if scope_filter is not None:
            base=base.where(scope_filter)

    queued_core=0
    queued_perceptual=0
    already_processing=0
    missing_source=0
    offset=0
    batch_size=500
    while True:
        rows=db.execute(base.offset(offset).limit(batch_size)).all()
        if not rows:
            break
        offset+=len(rows)
        ids=[int(row.id) for row in rows]
        existing_jobs={
            int(job.file_id):job
            for job in db.scalars(select(HashJob).where(HashJob.file_id.in_(ids))).all()
        }
        for row in rows:
            path=Path(str(row.path or ''))
            if not path.is_file():
                missing_source+=1
                continue
            missing_core=(
                not row.fast_hash or not row.sha256 or
                not row.content_fingerprint or row.hash_status!='done'
            )
            missing_p_hash=bool(
                queue_perceptual and row.media_type=='image'
                and (not row.perceptual_hash or len(str(row.perceptual_hash))<32)
            )
            if not missing_core and not missing_p_hash:
                continue
            job=existing_jobs.get(int(row.id))
            if job and job.status=='processing':
                already_processing+=1
                continue
            perceptual_only=bool(not missing_core and missing_p_hash)
            if job is None:
                job=HashJob(
                    file_id=int(row.id),
                    status='pending',
                    attempts=0,
                    queue_ai=False,
                    perceptual_only=perceptual_only,
                )
                db.add(job)
                existing_jobs[int(row.id)]=job
            else:
                job.status='pending'
                job.attempts=0
                job.error=''
                job.retry_after=None
                job.lease_until=None
                job.worker_id=''
                job.queue_ai=False if perceptual_only else bool(job.queue_ai)
                job.perceptual_only=perceptual_only
                job.updated_at=datetime.utcnow()
            if missing_core:
                media=db.get(MediaFile,int(row.id))
                if media:
                    media.hash_status='pending'
                queued_core+=1
            elif missing_p_hash:
                queued_perceptual+=1
        db.commit()

    total_queued=queued_core+queued_perceptual
    if total_queued:
        hash_worker.resume()
        hash_worker.wake()
    details=[]
    if queued_core:
        details.append(f'основные хеши (SHA-256 + XXH3): {queued_core}')
    if queued_perceptual:
        details.append(f'перцептивные хеши (pHash): {queued_perceptual}')
    if not p_hash_available and include_perceptual:
        details.append('pHash пропущен: модуль ImageHash не установлен')
    if missing_source:
        details.append(f'исходный файл отсутствует: {missing_source}')
    if already_processing:
        details.append(f'уже обрабатываются: {already_processing}')
    message=('В очередь добавлено: '+', '.join(details)) if details else 'Недостающих хешей не найдено.'
    return {
        'queued':total_queued,
        'queued_core':queued_core,
        'queued_perceptual':queued_perceptual,
        'already_processing':already_processing,
        'missing_source':missing_source,
        'perceptual_enabled':queue_perceptual,
        'message':message,
    }


@router.get('/queue/hash-jobs')
def hash_jobs(
    offset:int=Query(0,ge=0),
    limit:int=Query(100,ge=1,le=500),
    status_filter:str|None=None,
    catalog_id:int|None=Query(None,ge=1),
    request:Request=None,
    actor:User=Depends(require_user),
    db:Session=Depends(get_db),
):
    """Return paginated hash-queue details for the processing dashboard."""
    allowed_statuses={None,'pending','processing','done','failed','cancelled'}
    if status_filter not in allowed_statuses:
        raise HTTPException(400,'Недопустимый статус задания хеширования.')

    query=select(HashJob).join(MediaFile,MediaFile.id==HashJob.file_id).where(
        MediaFile.is_missing.is_(False)
    )
    if catalog_id is not None:
        catalog=db.get(Catalog,catalog_id)
        if not catalog:
            raise HTTPException(404,'Каталог не найден.')
        if actor.role!='owner' and _has_adult_marker(catalog.path,catalog.name):
            raise HTTPException(403,'Нет доступа к этому каталогу.')
        scope_filter=catalog_path_filter(db,catalog_id)
        if scope_filter is not None:
            query=query.where(scope_filter)
    elif actor.role!='owner':
        protected_catalogs=db.scalars(select(Catalog).where(Catalog.enabled.is_(True))).all()
        allowed_filters=[
            catalog_path_filter(db,item.id)
            for item in protected_catalogs
            if not _has_adult_marker(item.path,item.name)
        ]
        if allowed_filters:
            query=query.where(or_(*allowed_filters))
        else:
            query=query.where(False)
    if status_filter:
        query=query.where(HashJob.status==status_filter)

    filtered=query.subquery()
    total=int(db.scalar(select(func.count()).select_from(filtered)) or 0)
    rows=db.execute(
        query.order_by(HashJob.id.desc()).offset(offset).limit(limit)
    ).all()
    items=[]
    for job, in rows:
        media=db.get(MediaFile,job.file_id)
        if not media:
            continue
        state=media_adult_state(db,media,actor,_current_session(request),surface="hidden" if media.is_hidden else "normal")
        if state=='forbidden':
            continue
        items.append({
            'id':job.id,'file_id':job.file_id,
            'file':'Контент 18+' if state=='locked' else media.name,
            'path':'' if state=='locked' else media.path,
            'status':job.status,'stage':'hashing',
            'error':'' if state=='locked' else job.error,
            'attempts':job.attempts,
            'updated_at':job.updated_at.isoformat() if job.updated_at else None,
        })
    return {
        'items':items,'total':total,'offset':offset,'limit':limit,
        'has_more':offset+len(rows)<total,
        'status_filter':status_filter,'catalog_id':catalog_id,
    }


@router.get('/queue/hash-errors')
def hash_errors(offset:int=Query(0,ge=0),limit:int=Query(100,ge=1,le=500),request:Request=None,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    total=int(db.scalar(select(func.count(HashJob.id)).where(HashJob.status=='failed')) or 0)
    rows=db.scalars(select(HashJob).where(HashJob.status=='failed').order_by(HashJob.id.desc()).offset(offset).limit(limit)).all()
    output=[]
    for item in rows:
        media=db.get(MediaFile,item.file_id)
        if not media: continue
        state=media_adult_state(db,media,actor,_current_session(request),surface="hidden" if media.is_hidden else "normal")
        if state=='forbidden': continue
        output.append({'id':item.id,'file_id':item.file_id,
                       'file':'Контент 18+' if state=='locked' else media.name,
                       'path':'' if state=='locked' else media.path,
                       'error':'' if state=='locked' else item.error,
                       'attempts':item.attempts,'status':item.status,'stage':'hashing'})
    return {'items':output,'total':total,'offset':offset,'limit':limit,'has_more':offset+len(rows)<total}


@router.get('/similar')
@router.get('/duplicates/visual')
def visual_duplicates(
    media_id:int,
    threshold:int|None=Query(None,ge=0,le=16),
    sensitivity:int=Query(55,ge=0,le=100),
    limit:int=Query(10,ge=1,le=50),
    request:Request=None,
    actor:User=Depends(require_user),
    db:Session=Depends(get_db),
):
    """Rank nearby media with SigLIP, face vectors, pHash+dHash and capture time."""
    sensitivity=max(0,min(100,int(sensitivity)))
    limit=max(1,min(50,int(limit)))
    hash_limit=int(threshold) if threshold is not None else 6+round(sensitivity*0.10)
    visual_limit=0.92-(sensitivity*0.0014)

    source=db.get(MediaFile,media_id)
    if not source or source.is_missing or source.media_type not in ('image','video'):
        raise HTTPException(404,'Фото или видео не найдено.')
    session_id=_current_session(request)
    source_state=media_adult_state(db,source,actor,session_id)
    if source_state=='forbidden':
        raise HTTPException(404,'Материал не найден.')

    # 1. Perceptual candidates. Legacy 64-bit pHash rows and new 128-bit
    # pHash+dHash rows are both accepted during the gradual backfill.
    hash_rows=[]
    hash_matches={}
    source_hash=str(source.perceptual_hash or '')
    source_p,source_d=parse_perceptual_hash(source_hash)
    if source_p is not None:
        hash_rows=db.execute(
            select(MediaFile.id,MediaFile.perceptual_hash)
            .where(
                MediaFile.id!=source.id,
                MediaFile.media_type==source.media_type,
                MediaFile.is_missing.is_(False),
                MediaFile.perceptual_hash.is_not(None),
            )
            .limit(500000)
        ).all()
        for candidate_id,candidate_hash in hash_rows:
            p_distance,d_distance,combined=perceptual_hash_distances(source_hash,candidate_hash)
            if combined is not None and combined<=hash_limit:
                hash_matches[int(candidate_id)]={
                    'distance':round(float(combined),2),
                    'phash_distance':p_distance,
                    'dhash_distance':d_distance,
                }

    # 2. SigLIP cosine neighbours. The visual index is queried independently
    # of pHash, so a camera shift/rotation does not remove a candidate upfront.
    siglip_scores={}
    source_vector=None
    visual_index_ready=False
    if settings.enable_siglip:
        try:
            stored=processor.vectors.retrieve_visual_vectors([source.id],batch_size=1)
            source_vector=getattr(stored[0],'vector',None) if stored else None
            if isinstance(source_vector,dict):
                source_vector=next(iter(source_vector.values()),None)
            if isinstance(source_vector,(list,tuple)) and source_vector:
                visual_index_ready=True
                visual_points=processor.vectors.search_visual(
                    list(source_vector),limit=max(200,limit*20)
                )
                for point in visual_points:
                    point_id=getattr(point,'id',None)
                    if str(point_id).isdigit() and int(point_id)!=source.id:
                        score=max(0.0,min(1.0,float(getattr(point,'score',0) or 0)))
                        siglip_scores[int(point_id)]=score
        except Exception:
            logger.warning('SigLIP similar-media lookup failed for media_id=%s',source.id,exc_info=True)

    candidate_ids=set(hash_matches)|set(siglip_scores)

    # 3. Burst/series candidates are constrained to the exact same folder and
    # capture-time window. This is only a candidate source; visual similarity
    # must still be >= 0.80 before the pair is labelled as a series.
    source_time=capture_datetime(source)
    source_parent=Path(source.path).parent
    time_deltas={}
    if source_time is not None and source.path:
        folder_prefix=str(source_parent)+os.sep
        folder_rows=db.scalars(
            select(MediaFile).where(
                MediaFile.id!=source.id,
                MediaFile.media_type==source.media_type,
                MediaFile.is_missing.is_(False),
                MediaFile.path.like(folder_prefix+'%'),
            ).limit(10000)
        ).all()
        for candidate in folder_rows:
            try:
                if Path(candidate.path).parent!=source_parent:
                    continue
                candidate_time=capture_datetime(candidate)
                if candidate_time is None:
                    continue
                delta=abs((candidate_time-source_time).total_seconds())
                if delta<=180.0:
                    time_deltas[int(candidate.id)]=delta
                    candidate_ids.add(int(candidate.id))
            except (TypeError,ValueError,OSError):
                continue

    # 4. Compare existing AdaFace face vectors for the candidate pool. Same
    # clustered profile is a strong corroborating signal; raw normalized face
    # vectors still help when the face has not yet been assigned to a profile.
    face_scores={}
    source_face_rows=db.execute(
        select(FaceRegion.profile_id,FaceRegion.feature).where(
            FaceRegion.file_id==source.id,
            FaceRegion.status!='ignored',
            FaceRegion.feature.is_not(None),
        )
    ).all()
    source_profile_ids={int(profile_id) for profile_id,_feature in source_face_rows if profile_id is not None}
    source_face_vectors=[]
    try:
        import numpy as np
        for _profile_id,blob in source_face_rows:
            if not blob:
                continue
            vector=np.frombuffer(blob,dtype=np.float32)
            if vector.size==512 and np.isfinite(vector).all():
                norm=float(np.linalg.norm(vector))
                if norm>1e-12:
                    source_face_vectors.append((vector/norm).astype(np.float32))
        if source_face_vectors:
            face_rows_by_id={}
            ids=list(candidate_ids)
            for offset in range(0,len(ids),400):
                chunk=ids[offset:offset+400]
                rows=db.execute(
                    select(FaceRegion.file_id,FaceRegion.profile_id,FaceRegion.feature)
                    .where(
                        FaceRegion.file_id.in_(chunk),
                        FaceRegion.status!='ignored',
                    )
                ).all()
                for file_id,profile_id,feature in rows:
                    face_rows_by_id.setdefault(int(file_id),[]).append((profile_id,feature))
            profile_ids=list(source_profile_ids)
            for offset in range(0,len(profile_ids),400):
                chunk=profile_ids[offset:offset+400]
                rows=db.execute(
                    select(FaceRegion.file_id,FaceRegion.profile_id,FaceRegion.feature)
                    .where(
                        FaceRegion.profile_id.in_(chunk),
                        FaceRegion.status!='ignored',
                    )
                ).all()
                for file_id,profile_id,feature in rows:
                    face_rows_by_id.setdefault(int(file_id),[]).append((profile_id,feature))
                    candidate_ids.add(int(file_id))

            source_matrix=np.stack(source_face_vectors)
            for candidate_id,regions in face_rows_by_id.items():
                best=0.0
                for profile_id,blob in regions:
                    if profile_id is not None and int(profile_id) in source_profile_ids:
                        best=1.0
                        break
                    if not blob:
                        continue
                    vector=np.frombuffer(blob,dtype=np.float32)
                    if vector.size!=512 or not np.isfinite(vector).all():
                        continue
                    norm=float(np.linalg.norm(vector))
                    if norm<=1e-12:
                        continue
                    cosine=float(np.max(source_matrix @ (vector/norm)))
                    # Rescale AdaFace cosine into a bounded confidence component.
                    best=max(best,max(0.0,min(1.0,(cosine-0.30)/0.50)))
                if best>0:
                    face_scores[candidate_id]=best
    except Exception:
        logger.warning('Face-embedding similarity lookup failed for media_id=%s',source.id,exc_info=True)

    candidate_ids.update(face_scores)
    ranked=[]
    for candidate_id in candidate_ids:
        if candidate_id==source.id:
            continue
        visual=siglip_scores.get(candidate_id)
        face=face_scores.get(candidate_id)
        hash_info=hash_matches.get(candidate_id,{})
        hash_distance=hash_info.get('distance')
        delta=time_deltas.get(candidate_id)
        visual_match=visual is not None and visual>=visual_limit
        series_match=visual is not None and visual>=0.80 and delta is not None and delta<=180.0
        hash_match=hash_distance is not None and hash_distance<=hash_limit
        face_match=face is not None and face>=0.70 and (
            (visual is not None and visual>=0.55) or hash_match
        )
        if not (visual_match or series_match or hash_match or face_match):
            continue

        scored=hybrid_similarity(
            visual_similarity=visual,
            face_similarity=face,
            phash_distance=hash_info.get('phash_distance'),
            dhash_distance=hash_info.get('dhash_distance'),
            time_delta_seconds=delta,
            same_folder=delta is not None,
        )
        ranked.append((candidate_id,scored,hash_info))

    ranked.sort(
        key=lambda item:(
            -float(item[1]['score']),
            -float(item[1]['visual_similarity']),
            item[2].get('distance',65),
        )
    )
    ranked=ranked[:limit]
    ids=[candidate_id for candidate_id,_scores,_hash in ranked]
    rows=db.scalars(select(MediaFile).where(MediaFile.id.in_(ids))).all() if ids else []
    rows_by_id={int(row.id):row for row in rows}
    matches=[]
    for candidate_id,scores,hash_info in ranked:
        item=rows_by_id.get(candidate_id)
        if not item or item.is_missing:
            continue
        item_state=media_adult_state(db,item,actor,session_id)
        if item_state=='forbidden':
            continue
        matches.append({
            'distance':hash_info.get('distance'),
            'phash_distance':hash_info.get('phash_distance'),
            'dhash_distance':hash_info.get('dhash_distance'),
            'similarity':scores['score'],
            'visual_similarity':scores['visual_similarity'],
            'face_similarity':scores['face_similarity'],
            'hash_similarity':scores['hash_similarity'],
            'time_delta_seconds':scores['time_delta_seconds'],
            'kind':scores['kind'],
            'label':scores['label'],
            'media':media_dict(item,item_state),
        })

    return {
        'source':media_dict(source,source_state),
        'matches':matches,
        'sensitivity':sensitivity,
        'threshold':hash_limit,
        'visual_threshold':round(visual_limit,3),
        'candidate_count':len(candidate_ids),
        'visual_index_enabled':visual_index_ready,
        'face_index_enabled':bool(source_face_vectors),
        'truncated':len(hash_rows)>=500000,
    }

@router.get('/duplicates')
def duplicates(
    page:int=Query(1,ge=1),
    include_sha256:bool=True,
    include_phash:bool=False,
    include_series:bool=False,
    sensitivity:int=Query(55,ge=0,le=100),
    request:Request=None,
    actor:User=Depends(require_user),
    db:Session=Depends(get_db),
):
    """Return exact SHA-256 groups, perceptual near-duplicates and SigLIP bursts."""
    from app.services.file_similarity import (
        perceptual_duplicate_groups,
        series_candidate_pairs,
        visual_vector_from_point,
        vector_cosine,
        hamming_threshold_from_sensitivity,
        visual_threshold_from_sensitivity,
    )

    if not any((include_sha256,include_phash,include_series)):
        raise HTTPException(400,'Включи хотя бы один режим поиска дубликатов.')
    session_id=_current_session(request)
    groups=[]
    exact_count=phash_count=series_count=0
    phash_candidates=0
    phash_truncated=False
    series_truncated=False
    hash_threshold=hamming_threshold_from_sensitivity(sensitivity)
    visual_threshold=max(0.80,visual_threshold_from_sensitivity(sensitivity))

    if include_sha256:
        digests=db.scalars(
            select(MediaFile.sha256)
            .where(
                MediaFile.sha256.is_not(None),
                MediaFile.sha256!='',
                MediaFile.is_missing.is_(False),
                MediaFile.is_hidden.is_(False),
            )
            .group_by(MediaFile.sha256)
            .having(func.count(MediaFile.id)>1)
            .order_by(MediaFile.sha256)
        ).all()
        for digest in digests:
            files=db.scalars(
                select(MediaFile)
                .where(
                    MediaFile.sha256==digest,
                    MediaFile.is_missing.is_(False),
                    MediaFile.is_hidden.is_(False),
                )
                .order_by(MediaFile.id)
            ).all()
            visible=[]
            for item in files:
                state=media_adult_state(db,item,actor,session_id)
                if state!='forbidden':
                    visible.append(media_dict(item,state))
            if len(visible)>1:
                groups.append({
                    'kind':'sha256',
                    'key':'sha256:'+str(digest),
                    'label':'Точные дубликаты · SHA-256',
                    'score':1.0,
                    'similarity_percent':100,
                    'sha256':digest,
                    'count':len(visible),
                    'items':visible,
                })
                exact_count+=1

    if include_phash:
        image_rows=db.scalars(
            select(MediaFile)
            .where(
                MediaFile.media_type=='image',
                MediaFile.is_missing.is_(False),
                MediaFile.is_hidden.is_(False),
                MediaFile.perceptual_hash.is_not(None),
                MediaFile.perceptual_hash!='',
            )
            .order_by(MediaFile.id)
            .limit(50000)
        ).all()
        perceptual_groups,phash_candidates,phash_truncated=perceptual_duplicate_groups(
            image_rows,hash_threshold,max_candidates=250000
        )
        for group in perceptual_groups:
            visible=[]
            for item in group.pop('_media',[]):
                state=media_adult_state(db,item,actor,session_id)
                if state!='forbidden':
                    visible.append(media_dict(item,state))
            if len(visible)>1:
                group['items']=visible
                groups.append(group)
                phash_count+=1
        if len(image_rows)>=50000:
            phash_truncated=True

    if include_series:
        burst_rows=db.scalars(
            select(MediaFile)
            .where(
                MediaFile.media_type.in_(('image','video')),
                MediaFile.is_missing.is_(False),
                MediaFile.is_hidden.is_(False),
            )
            .order_by(MediaFile.id)
            .limit(10001)
        ).all()
        pairs,series_truncated=series_candidate_pairs(burst_rows,window_seconds=180,max_files=10000)
        candidate_ids=sorted({value for left,right,_delta in pairs for value in (left,right)})
        visual_vectors={}
        try:
            if settings.enable_siglip and candidate_ids:
                points=processor.vectors.retrieve_visual_vectors(candidate_ids,batch_size=500)
                visual_vectors={
                    int(point.id):visual_vector_from_point(point)
                    for point in points
                    if str(getattr(point,'id','')).isdigit()
                }
        except Exception:
            logger.warning('SigLIP burst grouping failed while retrieving vectors',exc_info=True)

        parents={int(item.id):int(item.id) for item in burst_rows}
        component_sizes={int(item.id):1 for item in burst_rows}
        edge_scores=defaultdict(list)
        accepted_series_edges=[]
        def series_find(value):
            while parents[value]!=value:
                parents[value]=parents[parents[value]]
                value=parents[value]
            return value
        for left,right,delta in pairs:
            left_vector=visual_vectors.get(left)
            right_vector=visual_vectors.get(right)
            if left_vector is None or right_vector is None:
                continue
            cosine=vector_cosine(left_vector,right_vector)
            if cosine is None or cosine<visual_threshold:
                continue
            a,b=series_find(left),series_find(right)
            if a!=b:
                if component_sizes[a]<component_sizes[b]:
                    a,b=b,a
                parents[b]=a
                component_sizes[a]+=component_sizes[b]
            accepted_series_edges.append((left,right,float(cosine)))
        for left,right,score in accepted_series_edges:
            edge_scores[series_find(left)].append(score)
        component_members=defaultdict(set)
        for media_id in parents:
            root=series_find(media_id)
            if component_sizes[root]>1:
                component_members[root].add(media_id)
        rows_by_id={int(item.id):item for item in burst_rows}
        for root,member_ids in component_members.items():
            items=[]
            for media_id in sorted(member_ids):
                media_item=rows_by_id.get(media_id)
                if not media_item:
                    continue
                state=media_adult_state(db,media_item,actor,session_id)
                if state!='forbidden':
                    items.append(media_dict(media_item,state))
            if len(items)>1:
                scores=edge_scores.get(root,[])
                score=(sum(scores)/len(scores)) if scores else visual_threshold
                groups.append({
                    'kind':'series',
                    'key':'series:'+str(root),
                    'label':'Серии и близкие ракурсы · SigLIP + EXIF',
                    'score':round(score,4),
                    'similarity_percent':round(score*100),
                    'count':len(items),
                    'items':items,
                })
                series_count+=1

    groups.sort(
        key=lambda item:(
            0 if item['kind']=='sha256' else 1 if item['kind']=='phash' else 2,
            -int(item.get('similarity_percent',0)),
            -int(item.get('count',0)),
            str(item.get('key','')),
        )
    )
    total=len(groups)
    offset=(page-1)*30
    return {
        'groups':groups[offset:offset+30],
        'total_groups':total,
        'page':page,
        'pages':(total+29)//30,
        'modes':{
            'sha256':bool(include_sha256),
            'phash':bool(include_phash),
            'series':bool(include_series),
        },
        'counts':{
            'sha256':exact_count,
            'phash':phash_count,
            'series':series_count,
        },
        'thresholds':{
            'phash_hamming':hash_threshold,
            'siglip_cosine':round(visual_threshold,3),
            'series_seconds':180,
        },
        'candidate_counts':{
            'phash_pairs':phash_candidates,
        },
        'truncated':{
            'phash':bool(phash_truncated),
            'series':bool(series_truncated),
        },
    }

def _timeline_datetime_sql():
    """SQL expression matching the local-time fallback used by media_dict/calendar."""
    return func.coalesce(
        MediaFile.taken_at,
        func.datetime(func.nullif(MediaFile.mtime, 0), 'unixepoch', 'localtime'),
        MediaFile.created_at,
    )


@router.get('/media')
def media(page:int=1,limit:int=48,type:str='all',status:str='all',q:str='',group_id:int|None=None,year:int|None=None,date:str|None=None,date_from:str|None=None,date_to:str|None=None,hidden:bool=False,favorite:bool=False,
         request:Request=None,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    if hidden: _require_hidden_album_access(db,actor,request)
    page=max(1,page); limit=max(1,min(limit,100)); stmt=select(MediaFile).where(MediaFile.is_missing.is_(False),MediaFile.is_hidden.is_(hidden))
    if favorite: stmt=stmt.where(MediaFile.is_favorite.is_(True))
    if type in ('image','video','audio'): stmt=stmt.where(MediaFile.media_type==type)
    if status!='all': stmt=stmt.where(MediaFile.status==status)
    if year: stmt=stmt.where(func.strftime('%Y',_timeline_datetime_sql())==str(year))
    if date:
        try: datetime.strptime(date,'%Y-%m-%d')
        except ValueError: raise HTTPException(400,'Дата должна быть в формате YYYY-MM-DD')
        stmt=stmt.where(func.date(_timeline_datetime_sql())==date)
    if date_from or date_to:
        try:
            if date_from: datetime.strptime(date_from,'%Y-%m-%d')
            if date_to: datetime.strptime(date_to,'%Y-%m-%d')
        except ValueError: raise HTTPException(400,'Диапазон дат должен быть в формате YYYY-MM-DD')
        effective=func.date(_timeline_datetime_sql())
        if date_from: stmt=stmt.where(effective>=date_from)
        if date_to: stmt=stmt.where(effective<=date_to)
    if q:
        term=f'%{q}%'; stmt=stmt.where(or_(MediaFile.name.ilike(term),MediaFile.description.ilike(term),MediaFile.transcript.ilike(term),MediaFile.ocr_text.ilike(term),MediaFile.tags.ilike(term),MediaFile.path.ilike(term)))
    if group_id: stmt=stmt.join(GroupFile,GroupFile.file_id==MediaFile.id).where(GroupFile.group_id==group_id)
    stmt=stmt.order_by(_timeline_datetime_sql().desc(),MediaFile.id.desc())
    # Iterate in bounded batches so hidden collections are filtered server-side without loading an entire archive.
    offset=0; batch_size=max(100,limit*3); visible=[]; total_visible=0; target_end=page*limit
    while True:
        batch=db.scalars(stmt.offset(offset).limit(batch_size)).unique().all()
        if not batch: break
        for item in batch:
            state=media_adult_state(db,item,actor,_current_session(request),surface="hidden" if hidden else "normal")
            if state=='forbidden': continue
            total_visible+=1
            if (page-1)*limit <= total_visible-1 < target_end:
                visible.append(media_dict(item,state))
        offset+=len(batch)
        if len(batch)<batch_size: break
    image_ids=[item["id"] for item in visible if item.get("media_type")=="image" and not item.get("adult_locked")]
    if image_ids:
        face_rows=db.execute(
            select(FaceRegion.file_id,FaceRegion.x,FaceRegion.y,FaceRegion.width,FaceRegion.height,FaceRegion.score)
            .where(
                FaceRegion.file_id.in_(image_ids),
                FaceRegion.width>0,
                FaceRegion.height>0,
                FaceRegion.status!="ignored",
            )
            .order_by(FaceRegion.file_id,FaceRegion.score.desc())
        ).all()
        regions_by_file={}
        for row in face_rows:
            regions_by_file.setdefault(int(row.file_id),[]).append({
                "x":int(row.x),"y":int(row.y),"width":int(row.width),"height":int(row.height),
                "score":float(row.score or 0),
            })
        for item in visible:
            regions=regions_by_file.get(int(item["id"]))
            if regions:
                item["face_regions"]=regions
    return {"items":visible,"total":total_visible,"page":page,"pages":(total_visible+limit-1)//limit}


@router.post('/media/{file_id}/favorite')
def set_media_favorite(file_id:int,payload:dict,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    media=db.get(MediaFile,file_id)
    if not media or media.is_missing: raise HTTPException(404,'Файл не найден')
    media.is_favorite=bool(payload.get('favorite',True))
    db.commit()
    return {'ok':True,'is_favorite':media.is_favorite}


def _require_hidden_album_access(db:Session,actor:User,request:Request):
    """Enforce Hidden album account ACL and session unlock before any hidden bytes or metadata are returned."""
    sid=_current_session(request)
    if actor.role!="owner":
        permission=db.scalar(select(HiddenAlbumPermission).where(
            HiddenAlbumPermission.user_id==actor.id,
            HiddenAlbumPermission.can_view.is_(True),
        ))
        if permission is None:
            raise HTTPException(404,"Скрытый альбом недоступен для этого аккаунта.")
    if not sid:
        raise HTTPException(401,"Не удалось определить текущую сессию.")
    unlock=db.scalar(select(HiddenAlbumUnlock).where(
        HiddenAlbumUnlock.user_id==actor.id,
        HiddenAlbumUnlock.session_id==sid,
        HiddenAlbumUnlock.expires_at>datetime.utcnow(),
    ))
    if unlock is None:
        raise HTTPException(423,"Скрытый альбом заблокирован. Подтверди PIN-код.")


@router.get('/hidden/status')
def hidden_album_status(request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    sid=_current_session(request)
    permission=actor.role=="owner" or db.scalar(select(HiddenAlbumPermission.id).where(
        HiddenAlbumPermission.user_id==actor.id,HiddenAlbumPermission.can_view.is_(True))) is not None
    unlock=db.scalar(select(HiddenAlbumUnlock).where(
        HiddenAlbumUnlock.user_id==actor.id,HiddenAlbumUnlock.session_id==sid,
        HiddenAlbumUnlock.expires_at>datetime.utcnow())) if sid else None
    users=db.scalars(select(User).where(User.is_active.is_(True),User.role!="owner").order_by(User.username)).all() if actor.role=="owner" else []
    allowed={item.user_id for item in db.scalars(select(HiddenAlbumPermission).where(HiddenAlbumPermission.can_view.is_(True))).all()} if actor.role=="owner" else set()
    return {
        "is_owner":actor.role=="owner","allowed":bool(permission),"pin_set":bool(getattr(settings,"hidden_album_pin_hash","")),
        "unlocked":bool(unlock),"unlock_mode":str(getattr(settings,"hidden_album_unlock_mode","page") or "page"),
        "unlock_minutes":max(1,min(1440,int(getattr(settings,"hidden_album_unlock_minutes",20) or 20))),
        "users":[{"id":item.id,"username":item.username,"display_name":item.display_name,"allowed":item.id in allowed} for item in users],
    }


@router.post('/hidden/pin')
def set_hidden_album_pin(payload:dict,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    if actor.role!="owner":
        raise HTTPException(403,"Настраивать PIN скрытого альбома может только владелец.")
    current=str(payload.get("owner_password") or "")
    try:
        password_hasher.verify(actor.password_hash,current)
    except Exception:
        raise HTTPException(401,"Неверный пароль аккаунта владельца.")
    raw_pin=str(payload.get("pin") or "").strip()
    try:
        import unicodedata
        pin="".join(str(unicodedata.decimal(char)) for char in raw_pin)
    except (TypeError,ValueError):
        pin=""
    if not re.fullmatch(r"[0-9]{4,12}",pin):
        raise HTTPException(400,"PIN скрытого альбома должен содержать от 4 до 12 цифр.")
    settings.hidden_album_pin_hash=password_hasher.hash(pin)
    db.query(HiddenAlbumUnlock).delete(synchronize_session=False)
    db.commit()
    save_config()
    return {"ok":True,"pin_set":True}


@router.post('/hidden/permissions')
def set_hidden_album_permissions(payload:dict,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    if actor.role!="owner":
        raise HTTPException(403,"Управлять доступом к скрытому альбому может только владелец.")
    raw=payload.get("user_ids") or []
    if not isinstance(raw,list) or len(raw)>500:
        raise HTTPException(400,"Некорректный список аккаунтов.")
    try:
        user_ids={int(value) for value in raw}
    except (TypeError,ValueError):
        raise HTTPException(400,"Некорректный список аккаунтов.")
    active={item.id for item in db.scalars(select(User).where(User.id.in_(user_ids),User.is_active.is_(True),User.role!="owner")).all()} if user_ids else set()
    if active!=user_ids:
        raise HTTPException(400,"В списке есть неактивный или недоступный аккаунт.")
    db.query(HiddenAlbumPermission).delete(synchronize_session=False)
    for user_id in sorted(user_ids):
        db.add(HiddenAlbumPermission(user_id=user_id,can_view=True))
    db.query(HiddenAlbumUnlock).delete(synchronize_session=False)
    db.commit()
    return {"ok":True,"user_ids":sorted(user_ids)}


@router.post('/hidden/unlock')
def unlock_hidden_album(payload:dict,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    if actor.role!="owner" and db.scalar(select(HiddenAlbumPermission.id).where(
        HiddenAlbumPermission.user_id==actor.id,HiddenAlbumPermission.can_view.is_(True))) is None:
        raise HTTPException(404,"Скрытый альбом недоступен для этого аккаунта.")
    stored=str(getattr(settings,"hidden_album_pin_hash","") or "")
    if not stored:
        raise HTTPException(409,"Сначала владелец должен установить отдельный PIN скрытого альбома.")
    _verify_unlock_password(db,f"hidden-album:{actor.id}",stored,str(payload.get("pin") or ""),"Неверный PIN скрытого альбома.")
    sid=_current_session(request)
    if not sid:
        raise HTTPException(401,"Не удалось определить текущую сессию.")
    from datetime import timedelta
    mode=str(getattr(settings,"hidden_album_unlock_mode","page") or "page")
    minutes=max(1,min(1440,int(getattr(settings,"hidden_album_unlock_minutes",20) or 20)))
    # Page mode still has a server-side safety expiry; the UI explicitly locks on route exit.
    expires=datetime.utcnow()+timedelta(minutes=minutes if mode=="timed" else 60)
    item=db.scalar(select(HiddenAlbumUnlock).where(HiddenAlbumUnlock.session_id==sid))
    if item:
        item.user_id=actor.id;item.expires_at=expires
    else:
        db.add(HiddenAlbumUnlock(user_id=actor.id,session_id=sid,expires_at=expires))
    db.commit()
    return {"ok":True,"unlocked":True,"expires_at":expires.isoformat()}


@router.post('/hidden/lock')
def lock_hidden_album(request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    sid=_current_session(request)
    if sid:
        db.query(HiddenAlbumUnlock).filter(HiddenAlbumUnlock.user_id==actor.id,HiddenAlbumUnlock.session_id==sid).delete(synchronize_session=False)
        db.commit()
    return {"ok":True,"locked":True}


@router.get('/hidden/count')
def hidden_count(request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    _require_hidden_album_access(db,actor,request)
    rows=db.scalars(select(MediaFile).where(MediaFile.is_hidden.is_(True),MediaFile.is_missing.is_(False))).all()
    count=sum(1 for item in rows if media_adult_state(db,item,actor,_current_session(request),surface="hidden") in {'safe','locked'})
    return {'count':count}

@router.post('/media/{file_id}/hidden')
def set_media_hidden(file_id:int,payload:dict,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    media=db.get(MediaFile,file_id)
    if not media or media.is_missing: raise HTTPException(404,'Файл не найден')
    media.is_hidden=bool(payload.get('hidden',True))
    db.commit()
    return {'ok':True,'is_hidden':media.is_hidden}


@router.get('/media/{file_id}')
def get_media(file_id:int,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    f=db.get(MediaFile,file_id)
    if not f or f.is_missing: raise HTTPException(404,'Файл не найден')
    if f.is_hidden: _require_hidden_album_access(db,actor,request)
    state=media_adult_state(db,f,actor,_current_session(request),surface="hidden" if f.is_hidden else "normal")
    if state=='forbidden': raise HTTPException(404,'Файл не найден')
    payload=media_dict(f,state)
    if state=='locked':
        payload['groups']=[];payload['events']=[]
        return payload
    payload['groups']=[{'id':g.id,'name':g.name} for g in db.scalars(select(Group).join(GroupFile,GroupFile.group_id==Group.id).where(GroupFile.file_id==file_id)).all() if group_adult_state(db,g,actor,_current_session(request))=='safe']
    payload['events']=[{'id':e.id,'name':e.name,'date_start':e.date_start.isoformat() if e.date_start else None} for e in db.scalars(select(Event).join(MediaEvent,MediaEvent.event_id==Event.id).where(MediaEvent.file_id==file_id)).all()]
    return payload


@router.get('/media/{file_id}/ocr-blocks')
def media_ocr_blocks(file_id:int,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    media=db.get(MediaFile,file_id)
    if not media or media.is_missing:
        raise HTTPException(404,'Файл не найден')
    if media.is_hidden: _require_hidden_album_access(db,actor,request)
    state=media_adult_state(db,media,actor,_current_session(request),surface="hidden" if media.is_hidden else "normal")
    if state!='safe':
        raise HTTPException(404,'OCR недоступен или заблокирован.')
    blocks=db.scalars(
        select(MediaOCRBlock).where(MediaOCRBlock.media_id==file_id).order_by(MediaOCRBlock.id).limit(5000)
    ).all()
    return {'media_id':file_id,'width':media.width,'height':media.height,'blocks':[
        {'id':b.id,'text':b.text,'x':b.x,'y':b.y,'width':b.width,'height':b.height,'confidence':b.confidence}
        for b in blocks
    ]}


@router.post('/media/{file_id}/ocr/rescan')
def rescan_media_ocr(file_id:int,request:Request,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    """Re-run only OCR for a single image, without restarting the AI pipeline."""
    media=db.get(MediaFile,file_id)
    if not media or media.is_missing:
        raise HTTPException(404,'Файл не найден')
    if media.is_hidden: _require_hidden_album_access(db,actor,request)
    if media.media_type!='image':
        raise HTTPException(415,'Повторное OCR поддерживается только для изображений.')
    if media_adult_state(db,media,actor,_current_session(request),surface="hidden" if media.is_hidden else "normal")!='safe':
        raise HTTPException(404,'OCR недоступен или заблокирован.')
    source=Path(media.path)
    if not source.is_file():
        raise HTTPException(410,'Исходный файл недоступен.')
    from app.services.analysis import extract_ocr_blocks_detailed, normalize_ocr_text
    text,status,message,blocks=extract_ocr_blocks_detailed(str(source))
    if status!='completed':
        raise HTTPException(503,message or 'Не удалось выполнить OCR.')
    media.ocr_text=normalize_ocr_text(text)
    db.query(MediaOCRBlock).filter(MediaOCRBlock.media_id==file_id).delete(synchronize_session=False)
    for block in blocks:
        db.add(MediaOCRBlock(
            media_id=file_id,
            text=normalize_ocr_text(block.get('text'))[:4000],
            x=float(block.get('x') or 0),
            y=float(block.get('y') or 0),
            width=float(block.get('width') or 0),
            height=float(block.get('height') or 0),
            confidence=float(block.get('confidence') or 0),
        ))
    db.commit()
    saved_blocks=db.scalars(select(MediaOCRBlock).where(
        MediaOCRBlock.media_id==file_id
    ).order_by(MediaOCRBlock.id).limit(5000)).all()
    return {'ok':True,'media_id':file_id,'status':status,'message':message,'text':media.ocr_text,
            'width':media.width,'height':media.height,'blocks':[
                {'id':b.id,'text':b.text,'x':b.x,'y':b.y,'width':b.width,'height':b.height,'confidence':b.confidence}
                for b in saved_blocks
            ]}


@router.get('/maintenance/previews-ocr')
def preview_ocr_rebuild_status(actor:User=Depends(require_admin)):
    from app.workers.preview_worker import preview_ocr_rebuild_worker
    return preview_ocr_rebuild_worker.status()


@router.post('/maintenance/previews-ocr')
def preview_ocr_rebuild_start(actor:User=Depends(require_admin)):
    from app.workers.preview_worker import preview_ocr_rebuild_worker
    state = preview_ocr_rebuild_worker.start()
    state["message"] = (
        "Пересоздание миниатюр и повторное OCR запущено пакетно."
        if state.get("running") else "Обслуживание изображений уже выполняется."
    )
    return state


@router.get('/media/{file_id}/preview')
def media_preview(file_id:int,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    """Return a compact cached preview without decoding large RAW files in model-sized memory."""
    media=db.get(MediaFile,file_id)
    if not media or media.is_missing:
        raise HTTPException(404,'Файл не найден')
    if media.is_hidden: _require_hidden_album_access(db,actor,request)
    if media_adult_state(db,media,actor,_current_session(request),surface="hidden" if media.is_hidden else "normal")!='safe':
        raise HTTPException(404,'Предпросмотр недоступен или заблокирован.')
    source=Path(media.path)
    if not source.is_file():
        raise HTTPException(410,'Исходный файл недоступен.')
    folder=resolve_data_path(settings.data_dir)/'thumbnails'
    folder.mkdir(parents=True,exist_ok=True)

    def send_thumbnail(path):
        suffix=Path(path).suffix.lower()
        mime='image/webp' if suffix=='.webp' else 'image/jpeg'
        return FileResponse(path,media_type=mime,headers={'Cache-Control':'private, no-store'})

    existing=(folder/Path(media.thumbnail).name) if media.thumbnail else None
    if existing and existing.is_file():
        # Lazily migrate old still-image/album-art thumbnails as users browse.
        if media.media_type in ('image','video','audio') and existing.suffix.lower() != '.webp':
            try:
                if media.media_type == 'audio':
                    from app.services.audio_analysis import extract_audio_metadata
                    regenerated=extract_audio_metadata(str(source),media_id=media.id).get('thumbnail') or ''
                elif media.media_type == 'video':
                    from app.services.media_preview import create_video_thumbnail
                    regenerated=create_video_thumbnail(source,media.id,frame_time=0.2)
                else:
                    from app.services.media_preview import create_media_thumbnail
                    regenerated=create_media_thumbnail(source,media.id,max_side=512,quality=80)
                if regenerated:
                    media.thumbnail=Path(regenerated).name
                    db.commit()
                    compact=folder/Path(media.thumbnail).name
                    if compact.is_file():
                        try:
                            if compact != existing:
                                existing.unlink(missing_ok=True)
                        except OSError:
                            pass
                        return send_thumbnail(compact)
            except Exception:
                # The cached preview remains usable when an optional RAW decoder
                # is not installed yet; a later browse retries the conversion.
                pass
        return send_thumbnail(existing)
    legacy=folder/f'{media.id}.jpg'
    if legacy.is_file():
        if media.media_type in {'image','video'}:
            try:
                if media.media_type == 'video':
                    from app.services.media_preview import create_video_thumbnail
                    regenerated=create_video_thumbnail(source,media.id,frame_time=0.2)
                else:
                    from app.services.media_preview import create_media_thumbnail
                    regenerated=create_media_thumbnail(source,media.id,max_side=512,quality=80)
                media.thumbnail=Path(regenerated).name
                db.commit()
                modern=folder/Path(media.thumbnail).name
                if modern.is_file():
                    try: legacy.unlink(missing_ok=True)
                    except OSError: pass
                    return send_thumbnail(modern)
            except Exception:
                pass
        media.thumbnail=legacy.name
        db.commit()
        return send_thumbnail(legacy)
    try:
        if media.media_type=='video' or source.suffix.lower() in VIDEO:
            from app.services.media_preview import create_video_thumbnail
            media.thumbnail=create_video_thumbnail(source,media.id,frame_time=0.2)
            target=folder/Path(media.thumbnail).name
        elif media.media_type=='audio' or source.suffix.lower() in AUDIO:
            from app.services.audio_analysis import extract_audio_metadata
            audio_meta=extract_audio_metadata(str(source),media_id=media.id)
            media.thumbnail=str(audio_meta.get('thumbnail') or '')
            if not media.thumbnail:
                raise RuntimeError('Не удалось создать миниатюру аудио.')
            target=folder/Path(media.thumbnail).name
        else:
            from app.services.media_preview import create_media_thumbnail
            media.thumbnail=create_media_thumbnail(source,media.id,max_side=512,quality=80)
            target=folder/Path(media.thumbnail).name
        db.commit()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503,f'Не удалось создать предпросмотр: {exc}') from exc
    final_path=(folder/Path(media.thumbnail).name) if media.thumbnail else (target if 'target' in locals() else legacy)
    if not final_path.is_file():
        raise HTTPException(503,'Миниатюра не была создана.')
    return send_thumbnail(final_path)


@router.api_route('/media/{file_id}/content', methods=['GET', 'HEAD'])
def media_content(file_id:int,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    f=db.get(MediaFile,file_id)
    if not f or f.is_missing: raise HTTPException(404,'Файл не найден')
    if f.is_hidden: _require_hidden_album_access(db,actor,request)
    if media_adult_state(db,f,actor,_current_session(request),surface="hidden" if f.is_hidden else "normal")!='safe':
        raise HTTPException(404,'Файл недоступен или заблокирован.')
    path=Path(f.path)
    if not path.is_file(): raise HTTPException(410,'Исходный файл недоступен. Возможно, диск отключён или файл перемещён.')
    # Chromium's media stack and some player integrations probe the resource with
    # HEAD before issuing the actual GET/Range requests. A GET-only route returns
    # 405 for that harmless probe and Vidstack can leave the player in a loading
    # state even though opening the URL directly works.
    if request.method == 'HEAD':
        import mimetypes
        from email.utils import formatdate
        from app.services.metadata import RAW_EXT
        is_raw = path.suffix.lower() in RAW_EXT
        stat = path.stat()
        headers = {
            'Cache-Control': 'private, no-store',
            'Accept-Ranges': 'bytes' if not is_raw else 'none',
            'Last-Modified': formatdate(stat.st_mtime, usegmt=True),
            'Content-Disposition': 'inline',
        }
        if is_raw:
            headers['Content-Type'] = 'image/jpeg'
        else:
            headers['Content-Type'] = mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
            headers['Content-Length'] = str(stat.st_size)
        from fastapi.responses import Response
        return Response(status_code=200, headers=headers)
    # Browsers cannot display camera RAW containers; render a high-quality, bounded
    # 2048px JPEG directly from the developed RAW without persisting another copy.
    from app.services.metadata import RAW_EXT
    if path.suffix.lower() in RAW_EXT:
        from fastapi.responses import Response
        from app.services.media_preview import prepare_media_image_bytes
        try:
            rendered = prepare_media_image_bytes(path, "lightbox")
        except Exception as exc:
            raise HTTPException(503, f'Не удалось проявить RAW для просмотра: {exc}') from exc
        return Response(
            content=rendered, media_type="image/jpeg",
            headers={"Cache-Control":"private, no-store"},
        )
    mime=None
    try:
        import mimetypes
        mime=mimetypes.guess_type(path.name)[0]
    except Exception: pass
    return FileResponse(path,media_type=mime or 'application/octet-stream',filename=path.name,content_disposition_type='inline',headers={'Cache-Control':'private, no-store'})


@router.post('/media/{file_id}/adult')
def set_media_adult(file_id:int,payload:dict,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    media=db.get(MediaFile,file_id)
    if not media: raise HTTPException(404,'Файл не найден')
    next_value=bool(payload.get('is_adult',True))
    if not next_value:
        protected_groups=db.scalars(select(Group).join(GroupFile,GroupFile.group_id==Group.id).where(GroupFile.file_id==file_id)).all()
        protected_groups=[g for g in protected_groups if g.is_adult or _has_adult_marker(g.name,g.description,g.rules,g.auto_created_from)]
        if protected_groups:
            names=', '.join(g.name for g in protected_groups[:3])
            raise HTTPException(409,f'Сначала удали материал из защищённых групп: {names}. Отметка файла не может отменить защиту группы.')
    media.is_adult=next_value
    media.adult_classification='confirmed' if media.is_adult else 'safe'
    media.adult_source='manual' if media.is_adult else 'reviewed'
    media.adult_reason='Отмечено пользователем' if media.is_adult else 'Снята отметка 18+ пользователем'
    media.adult_confidence=1.0 if media.is_adult else 0.0
    db.commit()
    return {'ok':True,'is_adult':media.is_adult}



@router.get('/groups')
def groups(request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    session_id=_current_session(request); items=[]
    for g in db.scalars(select(Group).order_by(Group.name)).all():
        state=group_adult_state(db,g,actor,session_id)
        if state=='forbidden': continue
        visible_count = None
        if state != 'locked':
            members = db.scalars(select(MediaFile).join(GroupFile, GroupFile.file_id == MediaFile.id).where(
                GroupFile.group_id == g.id, MediaFile.is_missing.is_(False)
            )).all()
            visible_count = sum(1 for media in members if media_adult_state(db, media, actor, session_id) != 'forbidden')
        items.append({"id":g.id,"name":"Закрытая группа 18+" if state=='locked' else g.name,
            "description":"" if state=='locked' else g.description,"kind":g.kind,"rules":"" if state=='locked' else g.rules,
            "auto_enabled":g.auto_enabled,"threshold":g.threshold,"count":visible_count,
            "is_adult":bool(g.is_adult or any(token in (g.name + " " + g.description + " " + g.rules).casefold() for token in ("18+", "18 plus", "nsfw", "adult", "xxx", "эротик", "порно", "для взрослых"))),"adult_locked":state=='locked',"adult_access_mode":g.adult_access_mode,
            "is_auto_generated":bool(g.is_auto_generated),
            "is_album":bool(g.is_auto_generated and (
                (g.auto_created_from or "").startswith(("ai-album:", "ai-archive:"))
                or g.auto_created_from == "ai"
            )),
            "is_user_modified":bool(g.is_user_modified),"is_pinned":bool(g.is_pinned)})
    return items


@router.post('/groups/regenerate-ai')
def request_ai_group_regeneration(
    actor:User=Depends(require_admin),
    db:Session=Depends(get_db),
):
    """Queue an explicit replacement of the AI-generated groups for the current scope."""
    catalog_id = processing_scope.get_active_catalog_id()
    if catalog_id is not None:
        catalog = db.get(Catalog, int(catalog_id))
        if not catalog:
            raise HTTPException(404, "Выбранный каталог больше не существует.")
        scope_label = catalog.name
    else:
        scope_label = "Вся библиотека"

    grouping_scopes = archive_grouping_catalog_scopes(db, catalog_id)

    scope_keys = []
    for grouping_scope in grouping_scopes:
        scope_key = archive_grouping_scope_key(grouping_scope)
        scope_keys.append(scope_key)
        state = db.get(ArchiveGroupingState, scope_key)
        if state is None:
            state = ArchiveGroupingState(scope_key=scope_key, catalog_id=grouping_scope)
            db.add(state)
        state.catalog_id = grouping_scope
        state.force_requested = True
        state.status = "queued"
        state.error = "Пользователь запросил принудительную пакетную генерацию групп."
    db.commit()

    # Start an idle worker without unpausing it. If processing is paused, the
    # explicit request remains durable until the queue is resumed.
    try:
        processor.start()
    except RuntimeError:
        logger.warning("AI grouping request was saved but the processor loop is not bound yet.")

    return {
        "ok": True,
        "queued": True,
        "catalog_id": catalog_id,
        "scope_keys": scope_keys,
        "message": (
            f"Перегенерация AI-групп для области «{scope_label}» поставлена в очередь. "
            "Она начнётся на финальном этапе 9 только после завершения этапов 1–8, включая Qdrant, Kùzu и распознавание лиц; "
            "предыдущие группы останутся доступны до успешной замены."
        ),
    }


@router.post('/groups')
def create_group(payload:dict,request:Request,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    name=str(payload.get('name','')).strip()
    if not name: raise HTTPException(400,'Название обязательно')
    kind=payload.get('kind','semantic')
    if kind not in ('semantic','folder'): raise HTTPException(400,'Тип группы должен быть semantic или folder')
    is_adult=bool(payload.get('is_adult',False))
    path_hint=any(token in (name+' '+str(payload.get('rules') or '')).casefold() for token in ('18+','18 plus','nsfw','adult','xxx','эротик','порно','для взрослых'))
    is_adult = is_adult or path_hint
    access_mode=str(payload.get('adult_access_mode','owner_admin'))
    if access_mode not in ('owner_admin','selected_users','password'): raise HTTPException(400,'Неизвестный режим доступа 18+')
    password_hash=None
    if is_adult and access_mode=='password':
        password=str(payload.get('password') or '')
        if len(password)<12: raise HTTPException(400,'Пароль группы должен содержать минимум 12 символов.')
        password_hash=password_hasher.hash(password)
    if is_adult and actor.role!='owner' and access_mode!='owner_admin':
        raise HTTPException(403,'Только владелец может создавать группы с расширенными правилами доступа.')
    g=Group(name=name,description=payload.get('description',''),kind=kind,rules=payload.get('rules',''),
        auto_enabled=bool(payload.get('auto_enabled',False)),threshold=max(.1,min(1,float(payload.get('threshold',.65)))),
        is_adult=is_adult,adult_access_mode=access_mode,password_hash=password_hash)
    db.add(g); db.commit(); db.refresh(g)
    return {"id":g.id,"name":g.name,"is_adult":g.is_adult,"adult_access_mode":g.adult_access_mode}


@router.patch('/groups/{group_id}')
def update_group(group_id:int,payload:dict,background_tasks:BackgroundTasks,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    g=db.get(Group,group_id)
    if not g: raise HTTPException(404,'Группа не найдена')
    for key in ('name','description','kind','rules','auto_enabled'):
        if key in payload: setattr(g,key,payload[key])
    if g.is_auto_generated and any(key in payload for key in ('name','description','kind','rules','threshold')):
        g.is_user_modified = True
    if 'is_pinned' in payload:
        g.is_pinned = bool(payload.get('is_pinned'))
    if 'threshold' in payload: g.threshold=max(.1,min(1,float(payload['threshold'])))
    if 'is_adult' in payload or 'adult_access_mode' in payload or 'password' in payload:
        if actor.role!='owner': raise HTTPException(403,'Только владелец может изменять защиту группы 18+.')
        if 'is_adult' in payload: g.is_adult=bool(payload['is_adult'])
        if 'adult_access_mode' in payload:
            mode=str(payload['adult_access_mode'])
            if mode not in ('owner_admin','selected_users','password'): raise HTTPException(400,'Неизвестный режим доступа 18+')
            if mode=='password' and not (payload.get('password') or g.password_hash):
                raise HTTPException(400,'Для парольной группы задай пароль минимум из 12 символов.')
            if mode != g.adult_access_mode:
                db.query(GroupPermission).filter(GroupPermission.group_id==g.id).delete(synchronize_session=False)
            g.adult_access_mode=mode
        if 'password' in payload:
            password=str(payload.get('password') or '')
            if password and len(password)<12: raise HTTPException(400,'Пароль группы должен содержать минимум 12 символов.')
            g.password_hash=password_hasher.hash(password) if password else None
            if password: g.adult_access_mode='password'
        db.query(GroupUnlock).filter(GroupUnlock.group_id==g.id).delete(synchronize_session=False)
    db.commit()
    background_tasks.add_task(_sync_group_index,group_id,g.name)
    return {"ok":True,"sync_queued":True}


@router.get('/groups/{group_id}/permissions')
def group_permissions(group_id:int,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    group=db.get(Group,group_id)
    if not group: raise HTTPException(404,'Группа не найдена')
    if actor.role!='owner': raise HTTPException(403,'Список разрешённых пользователей виден только владельцу.')
    return {'user_ids':db.scalars(select(GroupPermission.user_id).where(GroupPermission.group_id==group_id,GroupPermission.can_view.is_(True))).all()}


@router.put('/groups/{group_id}/permissions')
def set_group_permissions(group_id:int,payload:dict,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    group=db.get(Group,group_id)
    if not group: raise HTTPException(404,'Группа не найдена')
    if actor.role!='owner': raise HTTPException(403,'Только владелец может выдавать доступ к группе 18+.')
    ids=payload.get('user_ids') or []
    if not isinstance(ids,list) or len(ids)>500: raise HTTPException(400,'Некорректный список пользователей')
    db.query(GroupPermission).filter(GroupPermission.group_id==group_id).delete(synchronize_session=False)
    for raw_id in ids:
        try: uid=int(raw_id)
        except (TypeError,ValueError): continue
        user=db.get(User,uid)
        if user and user.is_active and user.can_view_adult:
            db.add(GroupPermission(group_id=group_id,user_id=uid,can_view=True))
    db.commit()
    return {'ok':True,'granted':len(ids)}


@router.post('/groups/{group_id}/unlock')
def unlock_group(group_id:int,payload:dict,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    group=db.get(Group,group_id)
    if not group or not (group.is_adult or any(token in (group.name + ' ' + group.description + ' ' + group.rules).casefold() for token in ('18+', '18 plus', 'nsfw', 'adult', 'xxx', 'эротик', 'порно', 'для взрослых'))): raise HTTPException(404,'Группа не найдена')
    if actor.role!='owner' and not actor.can_view_adult: raise HTTPException(403,'У аккаунта нет доступа к материалам 18+.')
    if group.adult_access_mode=='owner_admin' and actor.role not in ('owner','admin'):
        raise HTTPException(403,'Группа доступна только владельцу и администраторам.')
    if group.adult_access_mode=='selected_users' and actor.role!='owner':
        if not db.scalar(select(GroupPermission.id).where(GroupPermission.group_id==group.id,GroupPermission.user_id==actor.id,GroupPermission.can_view.is_(True))):
            raise HTTPException(403,'Владелец не предоставил доступ к этой группе.')
    if group.adult_access_mode=='password' and actor.role!='owner':
        _verify_unlock_password(db, f'group:{group.id}:{actor.id}', group.password_hash,
                                str(payload.get('password') or ''), 'Неверный пароль группы.')
    sid=_current_session(request)
    if not sid: raise HTTPException(401,'Сессия не найдена.')
    from datetime import timedelta
    expires=datetime.utcnow()+timedelta(minutes=max(1,min(1440,int(getattr(settings,"adult_unlock_minutes",20) or 20))))
    item=db.scalar(select(GroupUnlock).where(GroupUnlock.group_id==group.id,GroupUnlock.session_id==sid))
    if item: item.expires_at=expires; item.user_id=actor.id
    else: db.add(GroupUnlock(group_id=group.id,session_id=sid,user_id=actor.id,expires_at=expires))
    db.commit()
    return {'ok':True,'expires_at':expires.isoformat(),'message':'Группа разблокирована на 20 минут для этой сессии.'}


@router.post('/groups/{group_id}/populate')
async def populate_group(group_id:int,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    group=db.get(Group,group_id)
    if not group: raise HTTPException(404,'Группа не найдена')
    if not group.auto_enabled: return {"added":0,"message":"Автодобавление выключено для этой группы"}
    stmt=select(MediaFile).where(MediaFile.status=='completed',MediaFile.is_missing.is_(False))
    if group.kind=='folder':
        root=(group.rules or '').strip().strip('"')
        if not root: raise HTTPException(400,'Для группы по каталогу укажи абсолютный путь в поле правил')
        candidates=db.scalars(stmt.where(MediaFile.path.startswith(root.rstrip('/\\')+os.sep))).all()
        selected=[f.id for f in candidates]
    else:
        prompt=f"{group.name}. {group.description}. Правила: {group.rules}. Подходящий материал для этой коллекции."
        try:
            vector=await OllamaService().embed(prompt)
            points=processor.vectors.search(vector,limit=10000)
            selected=[int(point.id) for point in points if float(getattr(point,'score',0) or 0)>=group.threshold]
        except Exception as exc:
            raise HTTPException(502,f'Семантическое наполнение недоступно: {exc}')
    added=0
    group_is_adult = bool(group.is_adult or any(token in (group.name + ' ' + group.description + ' ' + group.rules).casefold() for token in ('18+', '18 plus', 'nsfw', 'adult', 'xxx', 'эротик', 'порно', 'для взрослых')))
    for file_id in selected:
        media = db.get(MediaFile,file_id)
        if media and not db.scalar(select(GroupFile.id).where(GroupFile.group_id==group_id,GroupFile.file_id==file_id)):
            db.add(GroupFile(group_id=group_id,file_id=file_id,source='semantic-backfill' if group.kind=='semantic' else 'folder-backfill')); added+=1
        if media and group_is_adult and not media.is_adult:
            media.is_adult=True; media.adult_classification='confirmed'; media.adult_source='group'
            media.adult_confidence=1.0; media.adult_reason='Материал добавлен в защищённую группу 18+.'
    db.commit()
    if processor.graph.conn:
        for file_id in selected:
            if db.scalar(select(GroupFile.id).where(GroupFile.group_id==group_id,GroupFile.file_id==file_id)):
                processor.graph.add_group_link(str(file_id),str(group.id),group.name)
    return {"added":added,"checked":len(selected),"message":"Исторические материалы проверены"}


@router.delete('/groups/{group_id}')
def delete_group(group_id:int,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    g=db.get(Group,group_id)
    if not g: raise HTTPException(404,'Группа не найдена')
    processor.graph.delete_group_links(str(group_id))
    if g.is_adult or any(token in (g.name + ' ' + g.description + ' ' + g.rules).casefold() for token in ('18+', '18 plus', 'nsfw', 'adult', 'xxx', 'эротик', 'порно', 'для взрослых')):
        member_ids = db.scalars(select(GroupFile.file_id).where(GroupFile.group_id == group_id)).all()
        for file_id in member_ids:
            media = db.get(MediaFile, file_id)
            if media and not media.is_adult:
                media.is_adult = True; media.adult_classification = 'confirmed'; media.adult_source = 'group'
                media.adult_confidence = 1.0; media.adult_reason = 'Защита сохранена после удаления группы 18+.'
    db.query(GroupFile).filter(GroupFile.group_id==group_id).delete(synchronize_session=False)
    db.delete(g); db.commit(); return {"ok":True}


@router.delete('/groups')
def delete_all_groups_endpoint(actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    """Delete every group; original media and file-level adult protections remain."""
    return delete_all_groups_service(db, processor.graph.delete_group_links)


@router.get('/groups/{group_id}/files')
def group_files(group_id:int,page:int=1,request:Request=None,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    group=db.get(Group,group_id)
    if not group: raise HTTPException(404,'Группа не найдена')
    group_state=group_adult_state(db,group,actor,_current_session(request))
    if group_state=='forbidden': raise HTTPException(404,'Группа не найдена')
    stmt=select(MediaFile).join(GroupFile,GroupFile.file_id==MediaFile.id).where(GroupFile.group_id==group_id,MediaFile.is_missing.is_(False),MediaFile.is_hidden.is_(False)).order_by(_timeline_datetime_sql().desc(), MediaFile.id.desc())
    rows=db.scalars(stmt.offset((max(1,page)-1)*48).limit(144)).all()
    items=[]
    for f in rows:
        state=media_adult_state(db,f,actor,_current_session(request))
        if state!='forbidden': items.append(media_dict(f,state))
    return {"items":items[:48],"adult_locked":group_state=='locked'}


@router.post('/groups/{group_id}/files/{file_id}')
def add_to_group(group_id:int,file_id:int,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    if not db.get(Group,group_id) or not db.get(MediaFile,file_id): raise HTTPException(404,'Группа или файл не найдены')
    if not db.scalar(select(GroupFile).where(GroupFile.group_id==group_id,GroupFile.file_id==file_id)):
        db.add(GroupFile(group_id=group_id,file_id=file_id,source='manual'))
    group=db.get(Group,group_id)
    if group and group.is_auto_generated:
        group.is_user_modified = True
    db.commit()
    if group and (group.is_adult or any(token in (group.name + ' ' + group.description + ' ' + group.rules).casefold() for token in ('18+', '18 plus', 'nsfw', 'adult', 'xxx', 'эротик', 'порно', 'для взрослых'))):
        media=db.get(MediaFile,file_id)
        if media and not media.is_adult:
            media.is_adult=True; media.adult_source='group'; media.adult_classification='confirmed'
            media.adult_confidence=1.0; media.adult_reason='Материал добавлен в защищённую группу 18+.'
            db.commit()
    if group and processor.graph.conn:
        processor.graph.add_group_link(str(file_id),str(group.id),group.name)
    return {"ok":True}


@router.delete('/groups/{group_id}/files/{file_id}')
def remove_from_group(group_id:int,file_id:int,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    row=db.scalar(select(GroupFile).where(GroupFile.group_id==group_id,GroupFile.file_id==file_id))
    if row:
        group = db.get(Group, group_id)
        if group and group.is_auto_generated:
            group.is_user_modified = True
        db.delete(row)
        # File-level adult marking is persistent: removing group membership must
        # never make the item public. Only an explicit unmark action may do that.
        db.commit()
        processor.graph.remove_group_link(str(file_id),str(group_id))
    return {"ok":True}


def _normalize_job_status_counts(raw_counts: dict[str, int]) -> dict[str, int]:
    """Normalize legacy/retry statuses into the four stable dashboard buckets."""
    values = {str(key): max(0, int(value or 0)) for key, value in (raw_counts or {}).items()}
    return {
        "queued": values.get("queued", 0) + values.get("retry_wait", 0),
        "processing": values.get("processing", 0),
        "completed": values.get("completed", 0),
        "error": values.get("error", 0) + values.get("failed", 0),
        "cancelled": values.get("cancelled", 0),
    }


@router.get('/jobs')
def jobs(
    offset:int=Query(0,ge=0),
    limit:int=Query(100,ge=1,le=500),
    status_filter:str|None=None,
    catalog_id:int|None=Query(None,ge=1),
    request:Request=None,
    actor:User=Depends(require_user),
    db:Session=Depends(get_db),
):
    # The dashboard describes the current state of each file, not its historical
    # retry records. Use only the newest Job row per media file for counts and pages.
    allowed_statuses={None,'queued','retry_wait','processing','completed','error','failed','cancelled'}
    if status_filter not in allowed_statuses:
        raise HTTPException(400,'Недопустимый фильтр статуса задачи.')

    latest_jobs=(
        select(func.max(Job.id).label("job_id"))
        .group_by(Job.file_id)
        .subquery()
    )
    base_query=(
        select(Job)
        .join(latest_jobs,Job.id==latest_jobs.c.job_id)
        .join(MediaFile,MediaFile.id==Job.file_id)
        .where(MediaFile.is_missing.is_(False))
    )
    if catalog_id is not None:
        catalog=db.get(Catalog,catalog_id)
        if not catalog:
            raise HTTPException(404,'Каталог не найден.')
        if actor.role!='owner' and _has_adult_marker(catalog.path,catalog.name):
            raise HTTPException(403,'Нет доступа к этому каталогу.')
        scope_filter=catalog_path_filter(db,catalog_id)
        if scope_filter is not None:
            base_query=base_query.where(scope_filter)
    elif actor.role!='owner':
        protected_catalogs=db.scalars(select(Catalog).where(Catalog.enabled.is_(True))).all()
        allowed_filters=[
            catalog_path_filter(db,item.id)
            for item in protected_catalogs
            if not _has_adult_marker(item.path,item.name)
        ]
        if allowed_filters:
            base_query=base_query.where(or_(*allowed_filters))
        else:
            base_query=base_query.where(False)

    if status_filter == "error":
        base_query=base_query.where(Job.status.in_(("error", "failed")))
    elif status_filter == "queued":
        base_query=base_query.where(Job.status.in_(("queued", "retry_wait")))
    elif status_filter:
        base_query=base_query.where(Job.status==status_filter)
    filtered_query=base_query.subquery()
    total=int(db.scalar(select(func.count()).select_from(filtered_query)) or 0)
    raw_counts={
        str(status):int(count)
        for status,count in db.execute(
            select(filtered_query.c.status,func.count()).group_by(filtered_query.c.status)
        ).all()
    }
    counts=_normalize_job_status_counts(raw_counts)
    output=[]
    rows=db.scalars(base_query.order_by(Job.id.desc()).offset(offset).limit(limit)).all()
    for job in rows:
        media=db.get(MediaFile,job.file_id)
        if not media:
            continue
        state=media_adult_state(db,media,actor,_current_session(request),surface="hidden" if media.is_hidden else "normal")
        if state=='forbidden':
            continue
        output.append({
            "id":job.id,"file_id":job.file_id,
            "file":"Контент 18+" if state=='locked' else media.name,
            "path":"" if state=='locked' else media.path,
            "status":job.status,"stage":job.stage,
            "error":"" if state=='locked' else job.error,
            "attempts":job.attempts,
            "updated_at":job.updated_at.isoformat() if job.updated_at else None,
        })
    return {
        "items":output,"total":total,"offset":offset,"limit":limit,"counts":counts,
        "has_more":offset+len(rows)<total,"status_filter":status_filter,"catalog_id":catalog_id,
    }

@router.post('/jobs/{job_id}/retry')
def retry_job(job_id:int,db:Session=Depends(get_db)):
    job=db.get(Job,job_id)
    if not job: raise HTTPException(404,'Задача не найдена')
    media=db.get(MediaFile,job.file_id)
    resume_stage=_resume_stage_for_job(db,job,media) if media else 1
    # Keep verified earlier stages and regenerate the failed stage onward.
    for record in db.scalars(select(ProcessingStageRecord).where(
        ProcessingStageRecord.job_id==job.id,
        ProcessingStageRecord.stage_index>=resume_stage
    )).all():
        db.delete(record)
    job.status='queued'
    job.stage=f"resume:{resume_stage}" if resume_stage>1 else 'queued'
    job.error='';job.attempts=0;job.retry_after=None;job.lease_until=None;job.worker_id=''
    if media:
        media.status='queued';media.stage=job.stage
        media.progress=max(0,(resume_stage-1)*12)
        media.error='';media.analysis_fingerprint=''
    db.commit()
    processor.resume()
    processor.start()
    return {"ok":True,"resume_stage":resume_stage,"message":f"Повторный запуск с этапа {resume_stage}/9."}

@router.post('/processing/restart-current')
def restart_current_processing(payload:dict,actor:User=Depends(require_admin)):
    """Safely reset only the expected active AI file and restart it from metadata."""
    expected_job_id=payload.get('job_id')
    try:
        expected_job_id=int(expected_job_id) if expected_job_id is not None else None
    except (TypeError,ValueError):
        raise HTTPException(400,'Некорректный ID AI-задачи.')
    try:
        current=processor.request_reset_current(expected_job_id=expected_job_id)
    except RuntimeError as exc:
        raise HTTPException(409,str(exc)) from exc
    # The processor exits the current model/FFmpeg/OCR operation at its next
    # safe checkpoint, clears only this file's partial AI results, and queues it
    # from stage 1. Resume so the requested reset actually starts over.
    processor.resume()
    return {
        'ok':True,
        'job_id':current['job_id'],
        'file_id':current['file_id'],
        'file':current['name'],
        'message':f"Запрошен безопасный сброс файла «{current['name']}». После завершения текущего вызова он будет поставлен в очередь заново с этапа 1/9."
    }


_PROCESSING_STAGES = [
    (1, "Метаданные и дата съёмки"),
    (2, "Создание миниатюр"),
    (3, "Whisper, кадры, OCR и обнаружение лиц"),
    (4, "Ollama Vision и итоговая сводка"),
    (5, "События и локальные связи"),
    (6, "Векторизация и Qdrant"),
    (7, "Граф связей KùzuDB"),
    (8, "Глобальная кластеризация лиц"),
    (9, "Макро-кластеризация и ИИ-альбомы"),
]
_STAGE_INDEX_BY_KEY = {
    "metadata": 1, "preprocessing": 2, "transcription": 3,
    "video_frames": 3, "ocr": 3, "visual_analysis": 4,
    "summarization": 4, "grouping": 5, "embedding": 6,
    "graph": 7, "completed": 7, "face_detection": 8, "face_ai": 8,
    "archive_grouping_batch": 9, "stage_9_failed": 9, "catalog_completed": 9,
}
_STAGE_LABEL_BY_INDEX = {
    1: "Метаданные",
    2: "Подготовка",
    3: "OCR и локальное обнаружение лиц",
    4: "Vision и сводка",
    5: "События и связи",
    6: "Семантический индекс",
    7: "Граф связей",
    8: "Кластеризация лиц",
}


def _archive_album_stage_projection(
    db: Session,
    catalog_id: int | None,
    total_files: int,
    actor: User | None = None,
) -> dict[str, Any]:
    """Project durable per-scope album state as the catalog-wide ninth progress stage."""
    if catalog_id is None and actor is not None and actor.role != "owner":
        # Aggregate only catalogs the caller may already see. Do not expose
        # progress/errors for protected catalogs through a library-wide summary.
        visible_catalogs = db.scalars(select(Catalog).where(Catalog.enabled.is_(True))).all()
        scopes = sorted(
            int(catalog.id)
            for catalog in visible_catalogs
            if not _has_adult_marker(catalog.path, catalog.name)
        )
    else:
        scopes = archive_grouping_catalog_scopes(db, catalog_id)
    if not scopes and catalog_id is not None:
        scopes = [catalog_id]
    states = []
    for scope_id in scopes:
        state = db.get(ArchiveGroupingState, archive_grouping_scope_key(scope_id))
        if state is not None:
            states.append(state)

    if total_files <= 0:
        state_name = "skipped"
        progress = processed = 0
    elif not settings.auto_create_groups and not any(bool(item.force_requested) for item in states):
        state_name = "skipped"
        progress = 100
        processed = total_files
    elif len(states) == len(scopes) and all(
        str(item.status or "") in {"completed", "empty", "cached", "disabled"}
        and int(item.progress or 0) >= 100
        for item in states
    ):
        state_name = "skipped" if all(str(item.status or "") == "disabled" for item in states) else "completed"
        progress = 100
        processed = total_files
    elif any(str(item.status or "") == "failed" for item in states):
        state_name = "failed"
        progress = 0
        processed = 0
    elif any(str(item.status or "") in {"processing", "writing"} for item in states):
        state_name = "processing"
        progress = round(sum(max(0, min(100, int(item.progress or 0))) for item in states) / max(1, len(states)))
        processed = int(total_files * progress / 100)
    else:
        state_name = "pending"
        progress = 0
        processed = 0

    return {
        "index": 9,
        "key": "stage_9",
        "label": "Макро-кластеризация и ИИ-альбомы",
        "state": state_name,
        "description": (
            "После Qdrant, связей Kùzu и глобальной кластеризации лиц создаются крупные "
            "семантические альбомы. Кластеры меньше порога не публикуются."
        ),
        "total": total_files,
        "eligible_total": total_files,
        "completed": total_files if state_name in {"completed", "skipped"} else 0,
        "skipped": total_files if state_name == "skipped" else 0,
        "processed": processed,
        "estimated_processed": processed,
        "verified": total_files if state_name in {"completed", "skipped"} else 0,
        "unverified": 0,
        "remaining": max(0, total_files - processed),
        "queued": max(0, total_files - processed) if state_name == "pending" else 0,
        "processing": 1 if state_name == "processing" else 0,
        "errors": sum(1 for item in states if str(item.status or "") == "failed"),
        "progress": progress,
        "eta_seconds": None,
        "eta_sample_count": 0,
        "eta_estimated_files": 0,
        "eta_missing_files": max(0, total_files - processed),
        "eta_coverage_percent": 0,
        "eta_complete": state_name in {"completed", "skipped"},
        "group_count": sum(int(item.group_count or 0) for item in states),
        "cluster_count": sum(int(item.cluster_count or 0) for item in states),
        "state_details": [
            {
                "scope_key": str(item.scope_key),
                "status": str(item.status or ""),
                "progress": int(item.progress or 0),
                "error": str(item.error or "")[:500],
            }
            for item in states
        ],
    }


def _catalog_path_contains(path_value: str, root_value: str) -> bool:
    try:
        path_norm=os.path.normcase(os.path.abspath(str(path_value)))
        root_norm=os.path.normcase(os.path.abspath(str(root_value))).rstrip(os.sep)
        return path_norm==root_norm or path_norm.startswith(root_norm+os.sep)
    except (OSError,ValueError,TypeError):
        return False


def _resume_stage_for_job(db: Session, job: Job, media: MediaFile) -> int:
    """Return a stage only when every earlier stage has a durable success/skip record."""
    records=db.scalars(select(ProcessingStageRecord).where(
        ProcessingStageRecord.job_id==job.id
    )).all()
    by_index={int(record.stage_index):record for record in records}
    stage=str(job.stage or "")
    target=0
    if stage.startswith("resume:"):
        try: target=max(1,min(7,int(stage.split(":",1)[1])))
        except (TypeError,ValueError): target=0
    if not target:
        target=_STAGE_INDEX_BY_KEY.get(stage) or _STAGE_INDEX_BY_KEY.get(str(media.stage or "")) or 0
    if not target:
        active=next((record for record in records if record.status in {"processing","failed","pending"}),None)
        if active:
            target=max(1,min(7,int(active.stage_index)))
        else:
            completed=max(
                (int(record.stage_index) for record in records if record.status in {"completed","skipped"}),
                default=0
            )
            target=max(1,min(7,completed+1))
    for required in range(1,target):
        record=by_index.get(required)
        if record is None or record.status not in {"completed","skipped"}:
            return 1
    return max(1,min(7,target))


def _disable_catalog_and_queues(db: Session, catalog: Catalog) -> dict:
    catalog_id=int(catalog.id)
    catalog.enabled=False
    catalog.watch=False
    scope_filter=catalog_path_filter(db,catalog_id)
    media_rows=db.scalars(select(MediaFile).where(scope_filter)).all()
    other_enabled=db.scalars(select(Catalog).where(
        Catalog.enabled.is_(True),Catalog.id!=catalog_id
    )).all()
    exclusive_ids=[]
    shared_ids=[]
    for media in media_rows:
        shared=any(_catalog_path_contains(media.path,other.path) for other in other_enabled)
        if shared:
            shared_ids.append(int(media.id))
        else:
            exclusive_ids.append(int(media.id))
            media.is_missing=True

    queued_ai=0
    for job in db.scalars(select(Job).where(
        Job.file_id.in_(exclusive_ids),Job.status.in_(("queued","processing"))
    )).all() if exclusive_ids else []:
        media=db.get(MediaFile,job.file_id)
        resume_at=_resume_stage_for_job(db,job,media) if media else 1
        job.status="cancelled"
        job.stage=f"resume:{resume_at}"
        job.error="Каталог выключен пользователем"
        job.lease_until=None;job.retry_after=None;job.worker_id=""
        if media and media.status!="completed":
            media.status="cancelled";media.stage=f"resume:{resume_at}";media.error=""
        queued_ai+=1

    queued_hash=0
    for job in db.scalars(select(HashJob).where(
        HashJob.file_id.in_(exclusive_ids),HashJob.status.in_(("pending","processing"))
    )).all() if exclusive_ids else []:
        job.status="cancelled";job.error="Каталог выключен пользователем"
        job.lease_until=None;job.retry_after=None;job.worker_id=""
        media=db.get(MediaFile,job.file_id)
        if media and media.hash_status!="done":
            media.hash_status="cancelled"
        queued_hash+=1

    return {
        "media_count":len(media_rows),
        "hidden_count":len(exclusive_ids),
        "exclusive_file_ids":exclusive_ids,
        "shared_file_ids":shared_ids,
        "cancelled_ai":queued_ai,
        "cancelled_hash":queued_hash,
    }


def _enable_catalog_and_queues(db: Session, catalog: Catalog) -> dict:
    catalog.enabled=True
    scope_filter=catalog_path_filter(db,catalog.id)
    media_rows=db.scalars(select(MediaFile).where(scope_filter)).all()
    restored=0;queued_ai=0;queued_hash=0
    for media in media_rows:
        if Path(media.path).is_file() and media.is_missing:
            media.is_missing=False
            restored+=1
        job=db.scalar(select(Job).where(Job.file_id==media.id,Job.status=="cancelled").order_by(Job.id.desc()).limit(1))
        if job:
            job.status="queued"
            if not str(job.stage or "").startswith("resume:"):
                job.stage="queued"
            job.error="";job.attempts=0;job.retry_after=None;job.lease_until=None;job.worker_id=""
            if media.status!="completed":
                media.status="queued";media.stage=job.stage;media.progress=0;media.error=""
            queued_ai+=1
        hash_job=db.scalar(select(HashJob).where(HashJob.file_id==media.id,HashJob.status=="cancelled"))
        if hash_job and Path(media.path).is_file():
            hash_job.status="pending";hash_job.error="";hash_job.attempts=0
            hash_job.retry_after=None;hash_job.lease_until=None;hash_job.worker_id=""
            if not hash_job.perceptual_only:
                media.hash_status="pending"
            queued_hash+=1
    processing_scope.set_active_catalog_id(catalog.id)
    return {"restored":restored,"queued_ai":queued_ai,"queued_hash":queued_hash}


def _processing_stage_summary_impl(
    catalog_id: int | None = Query(None, ge=1),
    actor: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    """Return real per-stage counters from durable stage records and latest jobs."""
    if catalog_id is not None:
        catalog = db.get(Catalog, catalog_id)
        if not catalog:
            raise HTTPException(404, "Каталог не найден.")
        if actor.role != "owner" and _has_adult_marker(catalog.path, catalog.name):
            raise HTTPException(403, "Нет доступа к этому каталогу.")
        scope_filter = catalog_path_filter(db, catalog_id)
    else:
        scope_filter = None

    latest_jobs = (
        select(func.max(Job.id).label("job_id"), Job.file_id.label("file_id"))
        .group_by(Job.file_id).subquery()
    )
    # Load only the columns consumed by this endpoint. Hydrating the full
    # MediaFile model makes the dashboard depend on every optional column in
    # the current release and can raise "no such column" on older SQLite DBs.
    query = processing_stage_rows_query(latest_jobs, scope_filter)
    if catalog_id is None and actor.role != "owner":
        # Do not expose protected catalog rows in an account-wide summary.
        protected_catalogs = db.scalars(select(Catalog).where(Catalog.enabled.is_(True))).all()
        allowed_filters = [catalog_path_filter(db, item.id) for item in protected_catalogs
                           if not _has_adult_marker(item.path, item.name)]
        if allowed_filters:
            query = query.where(or_(*allowed_filters))
        else:
            query = query.where(False)
    rows = db.execute(query).all()
    job_ids = [int(job.id) for _media, job in rows if job is not None]
    record_map = {}
    if job_ids:
        try:
            records = []
            # Keep the query below SQLite's variable limit for large photo libraries.
            for offset in range(0, len(job_ids), 500):
                batch_ids = job_ids[offset:offset + 500]
                records.extend(db.execute(
                    select(
                        ProcessingStageRecord.job_id.label("job_id"),
                        ProcessingStageRecord.stage_index.label("stage_index"),
                        ProcessingStageRecord.status.label("status"),
                        ProcessingStageRecord.message.label("message"),
                        ProcessingStageRecord.started_at.label("started_at"),
                        ProcessingStageRecord.completed_at.label("completed_at"),
                        ProcessingStageRecord.updated_at.label("updated_at"),
                    ).where(ProcessingStageRecord.job_id.in_(batch_ids))
                ).all())
            record_map = {
                (int(item.job_id), int(item.stage_index)): item
                for item in records
            }
        except Exception:
            # A stale/additive journal schema is optional. Roll back the failed
            # statement before running the independent worker/job-based projection.
            logger.exception("Could not read processing stage journal; using inferred legacy progress.")
            db.rollback()
            record_map = {}

    stage_output = []
    total = len(rows)
    try:
        eta_analytics = analytics_summary()
    except Exception:
        # ETA is an optional UI enrichment. A malformed/legacy telemetry table
        # must never turn the complete processing dashboard into HTTP 500.
        logger.exception("Could not read processing analytics; using stage journal and mathematical ETA.")
        eta_analytics = {"enabled": False, "collect_performance": False, "buckets": []}

    saved_eta_buckets = eta_analytics.get("buckets") or []
    analytics_settings_row = db.get(AnalyticsSettings, 1)
    analytics_reset_at = analytics_settings_row.performance_reset_at if analytics_settings_row else None
    observed_eta_buckets = []
    for media_row, job_row in rows:
        if job_row is None:
            continue
        # Stage 8 is an archive-wide worker with separate YuNet/AdaFace
        # measurements below. Its per-file journal timestamps include batch
        # waiting time and must never be treated as execution-duration samples.
        for observed_index in range(1, 8):
            timing_record = record_map.get((int(job_row.id), observed_index))
            if not timing_record or timing_record.status not in {"completed", "skipped"}:
                continue
            started_at = timing_record.started_at
            finished_at = timing_record.completed_at or timing_record.updated_at
            if started_at is None or finished_at is None:
                continue
            # A user reset clears historical ETA samples without deleting the
            # durable stage journal needed for progress and recovery. Only stages
            # that both started and finished after the reset become new samples.
            if not stage_sample_is_after_reset(started_at, finished_at, analytics_reset_at):
                continue
            try:
                elapsed_seconds = max(0.0, (finished_at - started_at).total_seconds())
            except (TypeError, ValueError, OverflowError):
                continue
            # Ignore zero-duration optional skips and implausible/corrupt samples.
            if elapsed_seconds < 0.1 or elapsed_seconds > 24 * 60 * 60:
                continue
            kind = str(media_row.media_type or "unknown").lower()
            observed_eta_buckets.append({
                "operation": f"stage_{observed_index}",
                "media_type": kind,
                "size_bucket": file_size_bucket(media_row.size),
                "duration_bucket": (
                    media_duration_bucket(media_row.duration)
                    if kind in {"audio", "video"} else "not_applicable"
                ),
                "sample_count": 1,
                "total_seconds": elapsed_seconds,
            })

    eta_buckets = merge_estimation_buckets(saved_eta_buckets, observed_eta_buckets)
    saved_sample_count = sum(max(0, int(item.get("sample_count") or 0)) for item in saved_eta_buckets)
    journal_sample_count = len(observed_eta_buckets)
    if saved_sample_count and journal_sample_count:
        eta_source = "saved_analytics+stage_journal"
        eta_source_label = "Сохранённая аналитика + реальные длительности этапов"
    elif saved_sample_count:
        eta_source = "saved_analytics"
        eta_source_label = "Сохранённая аналитика скорости обработки"
    elif journal_sample_count:
        eta_source = "stage_journal"
        eta_source_label = "Фактические длительности ранее обработанных файлов"
    else:
        eta_source = "mathematical_fallback"
        eta_source_label = "Математическая оценка по типу, размеру и длительности файла"

    # ETA is always available as an estimate. Analytics controls data collection,
    # not whether the user is allowed to see a remaining-time prediction.
    eta_enabled = True
    eta_collection_enabled = bool(
        eta_analytics.get("enabled") and eta_analytics.get("collect_performance")
    )

    fallback_eta_count = 0

    def predict_stage_seconds(media_row: MediaFile, stage_index: int) -> dict[str, Any]:
        nonlocal fallback_eta_count
        # Still-image stage 3 is two distinct operations, not one generic wall
        # clock: OCR has its own perf_counter sample and inline face detection is
        # measured separately. Ignore legacy stage_3 image averages that may
        # include unrelated waiting/persistence time.
        if stage_index == 3 and str(media_row.media_type or "").lower() == "image":
            prediction = estimate_image_ocr_stage_seconds(
                eta_buckets,
                media_row.media_type,
                media_row.size,
                media_row.duration,
                face_detection_enabled=bool(settings.enable_face_detection),
            )
            if int(prediction.get("sample_count") or 0) <= 0:
                fallback_eta_count += 1
            return prediction
        prediction = estimate_operation_seconds(
            eta_buckets,
            f"stage_{stage_index}",
            media_row.media_type,
            media_row.size,
            media_row.duration,
        )
        if prediction.get("average_seconds") is not None:
            return prediction
        fallback_eta_count += 1
        return fallback_operation_seconds(
            f"stage_{stage_index}",
            media_row.media_type,
            media_row.size,
            media_row.duration,
        )

    pipeline_current = processor.current or {}
    eta_now = datetime.utcnow()
    eta_required = 0
    eta_predicted = 0
    eta_measured_files = 0
    eta_missing = 0
    eta_blocked_file_ids: set[int] = set()
    eta_core_seconds = 0.0
    eta_core_complete = True
    eta_stage_values: dict[int, dict[str, Any]] = {}
    unattributed_errors = []
    unattributed_error_count = 0
    known_recorded_jobs = {
        job_id for job_id, _stage_index in record_map
    }
    for _media, job in rows:
        if job is not None and job.status == "error" and int(job.id) not in known_recorded_jobs:
            unattributed_error_count += 1
            if len(unattributed_errors) < 10:
                unattributed_errors.append({
                    "file": _media.name,
                    "stage": job.stage or "unknown",
                    "message": str(job.error or "Нет текста ошибки")[:700],
                })

    for index, label in _PROCESSING_STAGES:
        # Stage 8 and stage 9 have independent durable workers/state projections below.
        if index in {8, 9}:
            continue
        counts = {"completed": 0, "skipped": 0, "processing": 0, "pending": 0, "failed": 0, "unverified": 0}
        inferred_completed = 0
        error_samples = []
        eta_media: list[tuple[MediaFile, Job | None, ProcessingStageRecord | None, str]] = []
        stage_reached = (index == 1)
        waiting_previous_stage_count = 0
        for media, job in rows:
            status = "pending"
            inferred_legacy_status = False
            record = record_map.get((int(job.id), index)) if job else None
            prior_stage_failed = bool(job) and any(
                (
                    prior_record := record_map.get((int(job.id), prior_index))
                ) is not None
                and prior_record.status in {"failed", "unverified"}
                for prior_index in range(1, index)
            )
            active_index_for_file = (
                _STAGE_INDEX_BY_KEY.get(str(job.stage or "")) or _STAGE_INDEX_BY_KEY.get(str(media.stage or ""))
            ) if job else 0
            if record and record.status in {"processing", "completed", "skipped", "failed"}:
                stage_reached = True
            elif job and job.status == "processing" and active_index_for_file >= index:
                stage_reached = True
            elif job and job.status == "queued":
                queued_stage = str(job.stage or "")
                resume_index = int(queued_stage.split(":", 1)[1]) if queued_stage.startswith("resume:") and queued_stage.split(":", 1)[1].isdigit() else 0
                if resume_index and index <= resume_index:
                    stage_reached = True
            elif job and job.status == "completed":
                # Legacy completed jobs may not have a stage journal. Keep their
                # state visible as unverified rather than inventing future progress.
                stage_reached = True
            if prior_stage_failed:
                # A file cannot enter a downstream stage until its failed or
                # explicitly unverified predecessor has been repaired/retried.
                status = "unverified"
            elif record:
                status = record.status if record.status in counts else "pending"
            elif job and job.status == "queued":
                stage_key = str(job.stage or "")
                resume_index = int(stage_key.split(":", 1)[1]) if stage_key.startswith("resume:") and stage_key.split(":", 1)[1].isdigit() else 0
                if resume_index:
                    status = "unverified" if index < resume_index else "pending"
            elif job and job.status == "processing":
                # Older databases may have no per-stage journal rows. The live
                # worker's stage is still a reliable lower bound: earlier stages
                # were passed, this one is running, and later stages remain pending.
                active_index = _STAGE_INDEX_BY_KEY.get(str(job.stage or "")) or _STAGE_INDEX_BY_KEY.get(str(media.stage or ""))
                if active_index:
                    if index < active_index:
                        status = "unverified"
                        inferred_completed += 1
                        inferred_legacy_status = True
                    elif index == active_index:
                        status = "processing"
                    else:
                        status = "pending"
                else:
                    status = "unverified"
            elif job and job.status == "completed":
                # A completed legacy job is useful progress evidence even when
                # its old installation did not persist stage-level records.
                status = "unverified"
                inferred_completed += 1
                inferred_legacy_status = True
            elif job and job.status == "error":
                # Do not guess which stage failed when the old worker overwrote
                # Job.stage with the generic "error" value.
                status = "unverified"
            counts[status] += 1
            if status in {"pending", "processing"}:
                eta_media.append((media, job, record, status))
            elif status in {"failed", "unverified"}:
                if not inferred_legacy_status:
                    eta_blocked_file_ids.add(int(media.id))
            if status == "failed" and len(error_samples) < 3:
                error_samples.append({
                    "file": media.name,
                    "message": (record.message if record else "")[:500],
                })
        # A pending journal row is often pre-created for every stage. It is not
        # evidence that the worker has reached that stage. Hide future queues and
        # stale/inferred completion until a real stage operation has started.
        if not stage_reached:
            counts = {"completed": 0, "skipped": 0, "processing": 0, "pending": 0, "failed": 0, "unverified": 0}
            waiting_previous_stage_count = total
            inferred_completed = 0
            error_samples = []
        stage_eta_seconds = 0.0
        stage_eta_samples = 0
        stage_eta_estimated = 0
        stage_eta_measured_files = 0
        stage_eta_missing = 0
        stage_eta_overrun = False
        stage_eta_uncertain = False
        stage_blocked_files = counts["failed"] + max(0, counts["unverified"] - inferred_completed)
        active_job_id = int(pipeline_current.get("job_id") or 0)
        active_stage_index = int(pipeline_current.get("stage_index") or 0)
        for eta_media_row, eta_job, eta_record, eta_status in eta_media:
            prediction = predict_stage_seconds(eta_media_row, index)
            seconds = max(0.1, float(prediction.get("average_seconds") or 0.1))
            if (
                eta_status == "processing"
                and eta_job is not None
                and int(eta_job.id) == active_job_id
                and active_stage_index == index
            ):
                elapsed = 0.0
                # The durable active stage record is the source of truth:
                # the UI/live worker clock can be reinitialized by status transitions.
                if eta_record and eta_record.status == "processing" and eta_record.started_at:
                    try:
                        age = (eta_now - eta_record.started_at).total_seconds()
                        if math.isfinite(age) and 0.0 <= age <= 24 * 60 * 60:
                            elapsed = age
                    except (TypeError, ValueError, OverflowError):
                        elapsed = 0.0
                if elapsed <= 0.0:
                    started_timestamp = pipeline_current.get("stage_started_at")
                    if started_timestamp:
                        try:
                            age = time.time() - float(started_timestamp)
                            if math.isfinite(age) and 0.0 <= age <= 24 * 60 * 60:
                                elapsed = age
                        except (TypeError, ValueError, OverflowError):
                            elapsed = 0.0
                # Remaining time must move down with elapsed time. When the observed
                # run exceeds its historical mean, report the overrun separately;
                # never invent a growing 15% tail.
                # A fallback/model estimate is not a historical average.
                # Only claim an overrun when at least one real timing sample exists.
                prediction_samples = int(prediction.get("sample_count") or 0)
                if elapsed >= seconds:
                    # An exceeded estimate cannot be presented as zero remaining.
                    # Without observed samples, even the "overrun" is only a
                    # model warning, not a measured timing conclusion.
                    if prediction_samples > 0:
                        stage_eta_overrun = True
                    else:
                        stage_eta_uncertain = True
                    seconds = 0.0
                else:
                    seconds = max(0.0, seconds - elapsed)
            stage_eta_seconds += max(0.0, seconds)
            prediction_samples = int(prediction.get("sample_count") or 0)
            stage_eta_samples += prediction_samples
            if prediction_samples > 0:
                stage_eta_measured_files += 1
            stage_eta_estimated += 1
        eta_required += len(eta_media)
        eta_predicted += stage_eta_estimated
        eta_measured_files += stage_eta_measured_files
        eta_missing += stage_eta_missing
        if stage_eta_missing:
            eta_core_complete = False
        eta_core_seconds += stage_eta_seconds
        processed = counts["completed"] + counts["skipped"]
        estimated_processed = min(total, processed + inferred_completed)
        remaining = waiting_previous_stage_count + counts["pending"] + counts["processing"] + counts["failed"] + max(0, counts["unverified"] - inferred_completed)
        coverage_denominator = len(eta_media) + stage_blocked_files
        stage_eta_coverage = (
            round(stage_eta_measured_files * 100 / coverage_denominator)
            if coverage_denominator else 100
        )
        stage_eta_complete = (
            stage_eta_missing == 0
            and stage_blocked_files == 0
            and not stage_eta_overrun
            and not stage_eta_uncertain
        )
        eta_stage_values[index] = {
            "seconds": round(stage_eta_seconds, 1),
            "sample_count": stage_eta_samples,
            "estimated_files": stage_eta_estimated,
            "measured_files": stage_eta_measured_files,
            "mathematical_fallback_files": max(0, stage_eta_estimated - stage_eta_measured_files),
            "missing_files": stage_eta_missing,
            "blocked_files": stage_blocked_files,
            "coverage_percent": stage_eta_coverage,
            "overrun": stage_eta_overrun,
            "uncertain": stage_eta_uncertain,
            "complete": stage_eta_complete,
        }
        stage_output.append({
            "index": index, "key": f"stage_{index}", "label": label,
            "state": "active" if stage_reached else "waiting_previous_stage",
            "state_label": "Выполняется" if counts["processing"] else ("Доступен" if stage_reached else "Ожидает предыдущий этап"),
            "waiting_for_stage": None if stage_reached else max(1, index - 1),
            "total": total, "completed": counts["completed"], "skipped": counts["skipped"],
            "processed": processed, "estimated_processed": estimated_processed,
            "inferred": inferred_completed, "verified": processed, "unverified": counts["unverified"],
            "remaining": remaining, "waiting_previous_stage_count": waiting_previous_stage_count,
            "queued": counts["pending"], "processing": counts["processing"],
            "errors": counts["failed"], "error_samples": error_samples,
            "progress": round(estimated_processed * 100 / total) if total else 100,
            "eta_seconds": (
                round(stage_eta_seconds, 1)
                if stage_eta_complete and stage_eta_estimated
                else (0.0 if stage_eta_complete and remaining == 0 else None)
            ),
            "eta_sample_count": stage_eta_samples,
            "eta_estimated_files": stage_eta_estimated,
            "eta_missing_files": stage_eta_missing,
            "eta_blocked_files": stage_blocked_files,
            "eta_overrun": stage_eta_overrun,
            "eta_uncertain": stage_eta_uncertain,
            "eta_coverage_percent": eta_stage_values[index]["coverage_percent"],
            "eta_complete": stage_eta_complete,
        })
        # Face stage is supplemental and must not break the main pipeline summary.
    from app.services.face_recognition_settings import get_face_recognition_settings
    from app.services.face_stage import face_stage_media_types
    face_disabled = not bool(settings.enable_face_detection)
    face_video_enabled = bool(get_face_recognition_settings().get("video_enabled"))
    face_allowed_types = face_stage_media_types(face_video_enabled)
    eligible_media_total = sum(1 for media_row, _job_row in rows if media_row.media_type in {'image', 'video'} and not media_row.is_missing and not media_row.is_hidden)
    face_video_skipped = 0
    face_video_skipped_ready = 0
    face_required_total = sum(
        1 for media_row, _job_row in rows
        if media_row.media_type in face_allowed_types
        and not media_row.is_missing and not media_row.is_hidden
    )
    face_total = eligible_media_total
    face_done_file_ids = set()
    face_error_file_ids = set()
    region_counts = {}
    face_status = {'current': face_worker.current or {}, 'models': {}, 'last_error': ''}
    face_done = face_processing = face_errors = 0
    face_pending = eligible_media_total
    face_skipped = eligible_media_total if face_disabled else 0
    face_processed = face_skipped
    non_visual_skipped = max(0, total - eligible_media_total)
    face_remaining = 0 if face_disabled else eligible_media_total
    face_queued = 0 if face_disabled else eligible_media_total
    stage8_state = 'skipped' if face_disabled or eligible_media_total == 0 else 'pending'
    face_error_samples = []
    try:
    # Stage 8: separate YuNet/AdaFace worker. Count every eligible media file,
        # including files that have not yet been added to FaceScanJob.
        latest_stage_jobs = (
            select(func.max(Job.id).label("job_id"), Job.file_id.label("file_id"))
            .group_by(Job.file_id)
            .subquery()
        )
        completed_stage7_file_ids = (
            select(MediaFile.id)
            .join(latest_stage_jobs, latest_stage_jobs.c.file_id == MediaFile.id)
            .join(Job, Job.id == latest_stage_jobs.c.job_id)
            .outerjoin(
                ProcessingStageRecord,
                and_(
                    ProcessingStageRecord.job_id == Job.id,
                    ProcessingStageRecord.stage_index == 7,
                ),
            )
            .where(
                Job.status == "completed",
                MediaFile.media_type.in_(("image", "video")),
                MediaFile.is_missing.is_(False),
                MediaFile.is_hidden.is_(False),
                or_(
                    ProcessingStageRecord.status.in_(("completed", "skipped")),
                    and_(
                        ProcessingStageRecord.id.is_(None),
                        MediaFile.status == "completed",
                        MediaFile.analysis_fingerprint != "",
                    ),
                ),
            )
        )
        face_media_filters = (
            MediaFile.is_missing.is_(False),
            MediaFile.is_hidden.is_(False),
            MediaFile.media_type.in_(("image", "video")),
            MediaFile.id.in_(completed_stage7_file_ids),
        )
        face_worker_media_filters = face_media_filters + (
            MediaFile.media_type.in_(face_allowed_types),
        )
        face_media_query = select(func.count(MediaFile.id)).where(*face_worker_media_filters)
        if scope_filter is not None:
            face_media_query = face_media_query.where(scope_filter)
        face_total = int(db.scalar(face_media_query) or 0)
        face_video_skipped_ready = 0
        if not face_disabled and not face_video_enabled:
            for media_row, job_row in rows:
                if (
                    media_row.media_type != "video"
                    or media_row.is_missing or media_row.is_hidden
                    or job_row is None or job_row.status != "completed"
                ):
                    continue
                stage7_record = record_map.get((int(job_row.id), 7))
                stage7_ready = (
                    stage7_record is not None and stage7_record.status in {"completed", "skipped"}
                ) or (stage7_record is None and bool(media_row.analysis_fingerprint))
                stage8_record = record_map.get((int(job_row.id), 8))
                stage8_terminal = stage8_record is not None and stage8_record.status in {"completed", "failed"}
                if stage7_ready and not stage8_terminal:
                    face_video_skipped_ready += 1
        eligible_media_query = select(func.count(MediaFile.id)).where(
            MediaFile.is_missing.is_(False),
            MediaFile.is_hidden.is_(False),
            MediaFile.media_type.in_(("image", "video")),
        )
        if scope_filter is not None:
            eligible_media_query = eligible_media_query.where(scope_filter)
        eligible_media_total = int(db.scalar(eligible_media_query) or 0)
        face_required_total = int(db.scalar(
            select(func.count(MediaFile.id)).where(
                MediaFile.is_missing.is_(False),
                MediaFile.is_hidden.is_(False),
                MediaFile.media_type.in_(face_allowed_types),
                *([scope_filter] if scope_filter is not None else []),
            )
        ) or 0) if not face_disabled else 0
        face_video_skipped = face_video_skipped_ready if not face_disabled else 0
    
        face_query = (
            select(FaceScanJob.status, func.count(FaceScanJob.id))
            .join(MediaFile, FaceScanJob.file_id == MediaFile.id)
            .where(*face_worker_media_filters)
        )
        if scope_filter is not None:
            face_query = face_query.where(scope_filter)
        face_counts = {
            str(state): int(count)
            for state, count in db.execute(face_query.group_by(FaceScanJob.status)).all()
        }
        region_query = (
            select(FaceRegion.status, func.count(FaceRegion.id))
            .join(MediaFile, FaceRegion.file_id == MediaFile.id)
            .where(*face_worker_media_filters)
        )
        if scope_filter is not None:
            region_query = region_query.where(scope_filter)
        region_counts = {
            str(state): int(count)
            for state, count in db.execute(region_query.group_by(FaceRegion.status)).all()
        }
    
        scan_file_query = (
            select(FaceScanJob.file_id, FaceScanJob.status)
            .join(MediaFile, FaceScanJob.file_id == MediaFile.id)
            .where(*face_worker_media_filters)
        )
        if scope_filter is not None:
            scan_file_query = scan_file_query.where(scope_filter)
        scan_file_states = db.execute(scan_file_query).all()
    
        # A completed YuNet scan is not a completed stage 8. The durable per-file
        # stage journal is set to completed only after AdaFace and Vision have both run.
        stage8_record_query = (
            select(ProcessingStageRecord.file_id, ProcessingStageRecord.status)
            .join(Job, ProcessingStageRecord.job_id == Job.id)
            .join(
                latest_stage_jobs,
                and_(
                    latest_stage_jobs.c.job_id == Job.id,
                    latest_stage_jobs.c.file_id == Job.file_id,
                ),
            )
            .join(MediaFile, MediaFile.id == Job.file_id)
            .where(*face_worker_media_filters, ProcessingStageRecord.stage_index == 8)
        )
        if scope_filter is not None:
            stage8_record_query = stage8_record_query.where(scope_filter)
        stage8_record_states = db.execute(stage8_record_query).all()
    
        detected_region_query = (
            select(FaceRegion.file_id)
            .join(MediaFile, FaceRegion.file_id == MediaFile.id)
            .where(*face_worker_media_filters, FaceRegion.status == "detected")
        )
        if scope_filter is not None:
            detected_region_query = detected_region_query.where(scope_filter)
        detected_file_ids = set(db.scalars(detected_region_query).all())
    
        error_region_query = (
            select(FaceRegion.file_id)
            .join(MediaFile, FaceRegion.file_id == MediaFile.id)
            .where(*face_worker_media_filters, FaceRegion.status == "error")
        )
        if scope_filter is not None:
            error_region_query = error_region_query.where(scope_filter)
        region_error_file_ids = set(db.scalars(error_region_query).all())
    
        scan_status_by_file = {int(file_id): str(status) for file_id, status in scan_file_states}
        stage8_status_by_file = {
            int(file_id): str(status) for file_id, status in stage8_record_states
        }
        face_status = face_worker.status()
        scan_error_file_ids = {file_id for file_id, status in scan_status_by_file.items() if status == "error"}
        record_error_file_ids = {
            file_id for file_id, status in stage8_status_by_file.items() if status == "failed"
        }
        face_error_file_ids = scan_error_file_ids | region_error_file_ids | record_error_file_ids
        face_done_file_ids = {
            file_id for file_id, status in scan_status_by_file.items()
            if status == "completed"
            and stage8_status_by_file.get(file_id) in {"completed", "skipped"}
            and file_id not in detected_file_ids
            and file_id not in face_error_file_ids
        }
        face_done = len(face_done_file_ids)
    
        # Count only a live YuNet claim or the IDs in the active AdaFace/Vision batch
        # as "processing". Detected files not yet taken by AdaFace remain in the queue.
        face_current = face_status.get("current") or {}
        active_face_file_ids = {
            int(value) for value in (face_current.get("file_ids") or [])
            if str(value).isdigit()
        }
        if face_current.get("file_id") is not None and str(face_current.get("file_id")).isdigit():
            active_face_file_ids.add(int(face_current["file_id"]))
        face_processing_file_ids = {
            file_id for file_id, status in scan_status_by_file.items() if status == "processing"
        }
        face_processing_file_ids.update(active_face_file_ids & (detected_file_ids | set(scan_status_by_file)))
        face_processing_file_ids.difference_update(face_done_file_ids | face_error_file_ids)
        face_processing = len(face_processing_file_ids)
        face_errors = len(face_error_file_ids)
        face_disabled = not bool(settings.enable_face_detection)
        face_skipped = eligible_media_total if face_disabled else face_video_skipped
        if face_disabled:
            face_done = face_processing = face_errors = 0
        # Videos intentionally excluded by the current setting are terminal skips,
        # not YuNet backlog. The worker queue contains only enabled media types.
        face_pending = 0 if face_disabled else max(0, face_required_total - face_done - face_processing - face_errors)
        face_attempted = face_done + face_errors + face_skipped
        face_processed = face_done + face_skipped
        non_visual_skipped = max(0, total - eligible_media_total)
        face_remaining = 0 if face_disabled else max(0, face_required_total - face_done - face_errors - face_processing)
        face_queued = 0 if face_disabled else max(
            0, face_total - face_done - face_processing - face_errors
        )
        stage8_state = (
            "skipped" if face_disabled or eligible_media_total == 0 else
            "processing" if face_processing else
            "failed" if face_errors else
            "completed" if face_done + face_skipped == eligible_media_total else
            "pending"
        )
        face_error_samples = []
        if face_error_file_ids:
            sample_ids = sorted(face_error_file_ids)[:8]
            stage8_error_messages = (
                select(
                    ProcessingStageRecord.file_id.label("file_id"),
                    func.max(ProcessingStageRecord.message).label("message"),
                )
                .join(Job, Job.id == ProcessingStageRecord.job_id)
                .join(
                    latest_stage_jobs,
                    and_(
                        latest_stage_jobs.c.job_id == Job.id,
                        latest_stage_jobs.c.file_id == Job.file_id,
                    ),
                )
                .where(
                    ProcessingStageRecord.stage_index == 8,
                    ProcessingStageRecord.status == "failed",
                )
                .group_by(ProcessingStageRecord.file_id)
                .subquery()
            )
            sample_rows = db.execute(
                select(
                    MediaFile.id,
                    MediaFile.name,
                    FaceScanJob.error,
                    func.max(FaceRegion.error),
                    stage8_error_messages.c.message,
                )
                .outerjoin(FaceScanJob, FaceScanJob.file_id == MediaFile.id)
                .outerjoin(
                    FaceRegion,
                    and_(FaceRegion.file_id == MediaFile.id, FaceRegion.status == "error"),
                )
                .outerjoin(
                    stage8_error_messages,
                    stage8_error_messages.c.file_id == MediaFile.id,
                )
                .where(MediaFile.id.in_(sample_ids))
                .group_by(
                    MediaFile.id,
                    MediaFile.name,
                    FaceScanJob.error,
                    stage8_error_messages.c.message,
                )
                .order_by(MediaFile.id.asc())
                .limit(3)
            ).all()
            for media_id, name, scan_error, region_error, record_error in sample_rows:
                message = str(
                    scan_error or region_error or record_error
                    or "Этап 8 завершился ошибкой без подробного сообщения."
                )[:1200]
                face_error_samples.append({
                    "file": str(name or f"Media #{int(media_id)}"),
                    "message": message,
                })
    except Exception:
        # Keep stages 1-7 available if the optional face worker/schema is stale.
        # SQLAlchemy may leave the Session unusable after an OperationalError.
        logger.exception('Could not build Face Worker stage-8 summary; using journal-only counters.')
        db.rollback()
        face_status = {'current': face_worker.current or {}, 'models': {}, 'last_error': 'Статистика Face Worker временно недоступна.'}
        face_done_file_ids = set()
        face_error_file_ids = set()
        face_processing_file_ids = set()
        for media_row, job_row in rows:
            if job_row is None or media_row.media_type not in {'image', 'video'}:
                continue
            record = record_map.get((int(job_row.id), 8))
            if record and record.status == 'completed':
                face_done_file_ids.add(int(media_row.id))
            elif (
                record and record.status == 'skipped'
                and not (media_row.media_type == "video" and not face_video_enabled and not face_disabled)
            ):
                face_done_file_ids.add(int(media_row.id))
            elif record and record.status == 'failed':
                face_error_file_ids.add(int(media_row.id))
            elif record and record.status == 'processing':
                face_processing_file_ids.add(int(media_row.id))
        live_face_current = face_status.get('current') or {}
        for value in (live_face_current.get('file_ids') or []):
            if str(value).isdigit():
                face_processing_file_ids.add(int(value))
        if str(live_face_current.get('file_id') or '').isdigit():
            face_processing_file_ids.add(int(live_face_current['file_id']))
        face_done = len(face_done_file_ids)
        face_errors = len(face_error_file_ids)
        face_processing_file_ids.difference_update(face_done_file_ids | face_error_file_ids)
        if not face_disabled and not face_video_enabled:
            face_video_skipped = sum(
                1 for media_row, job_row in rows
                if media_row.media_type == "video"
                and not media_row.is_missing and not media_row.is_hidden
                and job_row is not None and job_row.status == "completed"
                and (
                    (record_map.get((int(job_row.id), 7)) is not None
                     and record_map[(int(job_row.id), 7)].status in {"completed", "skipped"})
                    or (
                        record_map.get((int(job_row.id), 7)) is None
                        and bool(media_row.analysis_fingerprint)
                    )
                )
            )
        face_processing = len(face_processing_file_ids)
        if face_disabled:
            face_done = face_errors = face_processing = 0
            face_skipped = eligible_media_total
        else:
            face_skipped = face_video_skipped
        face_processed = face_done + face_skipped
        face_pending = max(0, face_required_total - face_done - face_processing - face_errors)
        face_remaining = 0 if face_disabled else max(0, face_required_total - face_done - face_processing - face_errors)
        # Only supported image/video work enters the YuNet/AdaFace queue.
        face_queued = 0 if face_disabled else max(
            0, face_total - face_done - face_processing - face_errors
        )
        stage8_state = ('skipped' if face_disabled or face_required_total == 0 else 'processing' if face_processing else 'failed' if face_errors else 'completed' if face_done >= face_required_total else 'pending')
        face_error_samples = []
    # Face Worker runs independently from the main processor. Estimate its
    # outstanding work from every eligible image/video, including files that
    # have not reached stage 7 yet and therefore have no FaceScanJob row.
    eligible_face_file_ids = {
        int(media.id)
        for media, _job in rows
        if media.media_type in face_allowed_types and not media.is_missing and not media.is_hidden
    }
    face_upstream_blocked_ids = eligible_face_file_ids & eta_blocked_file_ids
    eta_face_media = [
        media for media, _job in rows
        if not face_disabled
        and media.media_type in face_allowed_types
        and not media.is_missing
        and not media.is_hidden
        and int(media.id) not in face_done_file_ids
        and int(media.id) not in face_error_file_ids
        and int(media.id) not in face_upstream_blocked_ids
    ]
    face_current_eta = face_status.get("current") or {}
    active_face_file_id = face_current_eta.get("file_id")
    active_face_kind = str(face_current_eta.get("kind") or face_current_eta.get("phase") or "")
    active_face_stage_elapsed = 0.0
    if active_face_file_id is not None and str(active_face_file_id).isdigit():
        started_timestamp = face_current_eta.get("stage_started_at")
        try:
            if started_timestamp:
                active_face_stage_elapsed = max(
                    0.0,
                    time.time() - float(started_timestamp),
                )
        except (TypeError, ValueError, OverflowError):
            active_face_stage_elapsed = 0.0
    eta_face_seconds = 0.0
    eta_face_samples = 0
    eta_face_estimated = 0
    eta_face_measured_files = 0
    eta_face_missing = 0
    eta_face_overrun = False
    active_face_file_eta_seconds = None
    for face_media in eta_face_media:
        # Stage 8 has two separately measured workloads: YuNet scans a media
        # file once; AdaFace vectorizes a batch of face crops. The batch duration
        # is attributed to source files by their crop counts.
        detection = estimate_operation_seconds(
            eta_buckets, "face_detection", face_media.media_type,
            face_media.size, face_media.duration,
        )
        if detection.get("average_seconds") is None:
            detection = fallback_operation_seconds(
                "stage_8", face_media.media_type, face_media.size, face_media.duration,
            )
        vectorization = estimate_operation_seconds(
            eta_buckets, "face_vectorization", face_media.media_type,
            face_media.size, face_media.duration,
        )
        detection_seconds = max(0.1, float(detection.get("average_seconds") or 0.1))
        vector_samples = int(vectorization.get("sample_count") or 0)
        vector_seconds = max(0.0, float(vectorization.get("average_seconds") or 0.0)) if vector_samples else 0.0
        # A zero-second AdaFace estimate is not a real estimate. Until at least
        # one vectorization batch has been measured, keep ETA explicitly partial.
        if vector_samples <= 0:
            eta_face_missing += 1
        seconds = detection_seconds + vector_seconds
        if active_face_file_id is not None and int(face_media.id) == int(active_face_file_id):
            active_estimate = None
            if active_face_kind in {"vectorization", "vision_review"}:
                # YuNet has already finished. Only AdaFace's remaining batch
                # duration belongs to the active file; an exceeded/missing mean
                # must be shown as unknown, never as a false "0 sec".
                if vector_samples and active_face_stage_elapsed < vector_seconds:
                    active_estimate = vector_seconds - active_face_stage_elapsed
                    seconds = active_estimate
                else:
                    if vector_samples and active_face_stage_elapsed >= vector_seconds:
                        eta_face_overrun = True
                        eta_face_missing += 1
                    seconds = 0.0
            else:
                # During YuNet, subtract elapsed time only from its own measured
                # average. If it is already overrun, report only a measured
                # later AdaFace share; otherwise an unknown later phase keeps
                # the current-file ETA unavailable.
                if active_face_stage_elapsed >= detection_seconds:
                    eta_face_overrun = True
                    if vector_samples:
                        active_estimate = vector_seconds
                        seconds = vector_seconds
                    else:
                        seconds = 0.0
                elif vector_samples:
                    active_estimate = (detection_seconds - active_face_stage_elapsed) + vector_seconds
                    seconds = active_estimate
                else:
                    active_estimate = None
                    seconds = detection_seconds - active_face_stage_elapsed
            active_face_file_eta_seconds = round(active_estimate, 1) if active_estimate is not None else None
        eta_face_seconds += max(0.0, seconds)
        prediction_samples = int(detection.get("sample_count") or 0) + vector_samples
        eta_face_samples += prediction_samples
        if int(detection.get("sample_count") or 0) > 0:
            eta_face_measured_files += 1
        eta_face_estimated += 1
    eta_required += len(eta_face_media)
    eta_predicted += eta_face_estimated
    eta_measured_files += eta_face_measured_files
    eta_missing += eta_face_missing
    eta_face_complete = eta_face_missing == 0 and (face_disabled or not face_upstream_blocked_ids)
    eta_blocked_file_ids.update(int(value) for value in face_error_file_ids)
    if eta_face_missing:
        # Keep the known partial value available in diagnostics, but do not
        # publish it as a complete whole-stage estimate.
        pass
    eta_face_blocked_files = face_errors + (0 if face_disabled else len(face_upstream_blocked_ids))
    eta_face_coverage_denominator = len(eta_face_media) + eta_face_blocked_files
    eta_face_coverage = (
        round(eta_face_measured_files * 100 / eta_face_coverage_denominator)
        if eta_face_coverage_denominator else 100
    )
    eta_face_values = {
        "seconds": round(eta_face_seconds, 1),
        "sample_count": eta_face_samples,
        "estimated_files": eta_face_estimated,
        "measured_files": eta_face_measured_files,
        "mathematical_fallback_files": max(0, eta_face_estimated - eta_face_measured_files),
        "missing_files": eta_face_missing,
        "blocked_files": eta_face_blocked_files,
        "coverage_percent": eta_face_coverage,
        "overrun": eta_face_overrun,
        "complete": eta_face_complete,
    }
    eta_stage_values[8] = eta_face_values

    # Stage 9 is a catalog-wide barrier after stages 1–7 AND the Face Worker.
    # Measure real archive-grouping runs separately; if we have never measured
    # this catalog-size bucket, show a partial lower bound instead of inventing
    # a one-minute completion time.
    upstream_has_work = any(
        int(item.get("remaining") or 0) > 0
        for item in stage_output
        if int(item.get("index") or 0) <= 7
    ) or face_remaining > 0
    album_eta_seconds = 0.0
    album_eta_samples = 0
    album_eta_estimated = 0
    album_eta_measured = 0
    album_eta_missing = 0
    album_eta_overrun = False
    album_eta_scopes = []
    album_scopes = archive_grouping_catalog_scopes(db, catalog_id)
    for album_scope in album_scopes:
        album_state = db.get(ArchiveGroupingState, archive_grouping_scope_key(album_scope))
        album_status = str(album_state.status or "pending") if album_state else "pending"
        album_force = bool(album_state and album_state.force_requested)
        if not settings.auto_create_groups and not album_force:
            album_eta_scopes.append({"catalog_id": album_scope, "status": "disabled", "seconds": 0.0})
            continue
        if album_status == "failed":
            album_eta_missing += 1
            album_eta_scopes.append({
                "catalog_id": album_scope,
                "status": album_status,
                "seconds": None,
                "reason": "Финальный этап завершился ошибкой и требует повторного запуска.",
            })
            continue
        if (not upstream_has_work and album_status in {"completed", "empty", "cached"}):
            album_eta_scopes.append({"catalog_id": album_scope, "status": album_status, "seconds": 0.0})
            continue

        album_scope_filter = catalog_path_filter(db, album_scope)
        album_count_query = select(func.count(MediaFile.id)).where(
            MediaFile.is_missing.is_(False),
            MediaFile.is_hidden.is_(False),
            MediaFile.is_adult.is_(False),
        )
        if album_scope_filter is not None:
            album_count_query = album_count_query.where(album_scope_filter)
        current_scope_file_count = int(db.scalar(album_count_query) or 0)
        previous_scope_file_count = int(album_state.last_media_count or 0) if album_state else 0
        album_file_count = max(current_scope_file_count, previous_scope_file_count)
        if album_file_count < 15:
            album_eta_scopes.append({
                "catalog_id": album_scope,
                "status": album_status,
                "seconds": 0.0,
                "reason": "Для генерации макро-альбомов нужно минимум 15 файлов.",
            })
            continue
        prediction = estimate_operation_seconds(
            eta_buckets,
            "stage_9",
            "catalog",
            album_file_count * 1024,
        )
        average_seconds = prediction.get("average_seconds")
        if average_seconds is None or not math.isfinite(float(average_seconds)) or float(average_seconds) <= 0:
            album_eta_missing += 1
            album_eta_scopes.append({
                "catalog_id": album_scope,
                "status": album_status,
                "seconds": None,
                "reason": "Нет сохранённого измерения этого этапа для каталога сопоставимого размера.",
            })
            continue

        seconds = max(0.1, float(average_seconds))
        album_active = album_status in {"processing", "writing"} and (
            str(pipeline_current.get("stage") or "") == "archive_grouping_batch"
            and (
                album_scope is None
                or int(pipeline_current.get("catalog_id") or 0) == int(album_scope)
            )
        )
        if album_active:
            try:
                album_elapsed = max(
                    0.0,
                    time.time() - float(pipeline_current.get("stage_started_at") or time.time()),
                )
            except (TypeError, ValueError, OverflowError):
                album_elapsed = 0.0
            if album_elapsed >= seconds:
                album_eta_overrun = True
            seconds = max(0.0, seconds - album_elapsed)

        sample_count = max(0, int(prediction.get("sample_count") or 0))
        album_eta_seconds += seconds
        album_eta_samples += sample_count
        album_eta_estimated += 1
        if sample_count:
            album_eta_measured += 1
        album_eta_scopes.append({
            "catalog_id": album_scope,
            "status": album_status,
            "seconds": round(seconds, 1),
            "sample_count": sample_count,
            "active": album_active,
        })

    eta_album_complete = album_eta_missing == 0
    eta_core_value = round(eta_core_seconds, 1) if eta_core_complete else None
    eta_face_value = round(eta_face_seconds, 1) if eta_face_complete else None
    eta_album_value = round(album_eta_seconds, 1) if eta_album_complete else None
    eta_total_known_value = (
        round(
            eta_core_seconds
            + (eta_face_seconds if eta_face_complete else 0.0)
            + album_eta_seconds,
            1,
        )
        if eta_core_complete else None
    )
    eta_catalog_complete = (
        eta_core_complete
        and eta_face_complete
        and eta_album_complete
        and not eta_blocked_file_ids
    )
    eta_catalog_value = eta_total_known_value if eta_catalog_complete else None
    eta_total_work_value = eta_catalog_value
    eta_available = bool(eta_enabled and eta_catalog_complete)
    eta_coverage_denominator = eta_required + len(eta_blocked_file_ids)
    eta_coverage = (
        round(eta_measured_files * 100 / eta_coverage_denominator)
        if eta_coverage_denominator else 100
    )

    # Predict the currently running file through all remaining stages using
    # that file's own media/size/duration bucket rather than a catalog-wide mean.
    current_file_eta_seconds = None
    current_file_eta_id = None
    current_file_eta_complete = False
    current_file_precision_samples = 0
    current_file_fallback_stages = 0
    current_file_overrun = False
    current_file_eta_uncertain = False
    current_file_stage_breakdown = []
    current_pipeline_job_id = int(pipeline_current.get("job_id") or 0)
    current_pipeline_stage = int(pipeline_current.get("stage_index") or 0)
    current_file_elapsed_seconds = None
    current_stage_elapsed_seconds = None
    # The worker dequeues the same file again at every catalog-wide stage
    # barrier, so its live file_started_at is reset on every stage. The first
    # durable stage record is the stable start of this file's current run.
    if current_pipeline_job_id and current_pipeline_stage in range(1, 8):
        first_stage_record = record_map.get((current_pipeline_job_id, 1))
        first_file_started_at = first_stage_record.started_at if first_stage_record else None
        if first_file_started_at is not None:
            try:
                file_age = (eta_now - first_file_started_at).total_seconds()
                if math.isfinite(file_age) and 0.0 <= file_age <= 7 * 24 * 60 * 60:
                    current_file_elapsed_seconds = round(file_age, 1)
            except (TypeError, ValueError, OverflowError):
                pass
        active_stage_record = record_map.get((current_pipeline_job_id, current_pipeline_stage))
        if active_stage_record and active_stage_record.status == "processing" and active_stage_record.started_at:
            try:
                age = (eta_now - active_stage_record.started_at).total_seconds()
                if math.isfinite(age) and 0.0 <= age <= 24 * 60 * 60:
                    current_stage_elapsed_seconds = round(age, 1)
            except (TypeError, ValueError, OverflowError):
                pass
        if current_stage_elapsed_seconds is None:
            try:
                started_epoch = float(pipeline_current.get("stage_started_at") or 0)
                age = time.time() - started_epoch
                if started_epoch > 0 and math.isfinite(age) and 0.0 <= age <= 24 * 60 * 60:
                    current_stage_elapsed_seconds = round(age, 1)
            except (TypeError, ValueError, OverflowError):
                pass
        # The file clock above is anchored to stage 1 and includes time spent
        # waiting at catalog barriers between the file's individual stages.
    if current_pipeline_job_id and current_pipeline_stage in range(1, 8):
        current_pair = next(
            ((media, job) for media, job in rows if job is not None and int(job.id) == current_pipeline_job_id),
            None,
        )
        if current_pair is not None:
            current_media, current_job = current_pair
            current_file_eta_id = int(current_media.id)
            estimate_total = 0.0
            estimate_complete = int(current_media.id) not in eta_blocked_file_ids
            for estimate_stage in range(current_pipeline_stage, 8):
                if not estimate_complete:
                    break
                stage_record = record_map.get((int(current_job.id), estimate_stage))
                if stage_record and stage_record.status in {"completed", "skipped"}:
                    continue
                if stage_record and stage_record.status in {"failed", "unverified"}:
                    estimate_complete = False
                    break
                prediction = predict_stage_seconds(current_media, estimate_stage)
                predicted_seconds = max(0.1, float(prediction.get("average_seconds") or 0.1))
                seconds = predicted_seconds
                prediction_samples = int(prediction.get("sample_count") or 0)
                component_samples = int(prediction.get("component_sample_count") or 0)
                if prediction_samples > 0:
                    current_file_precision_samples += 1
                else:
                    current_file_fallback_stages += 1
                elapsed = 0.0
                if estimate_stage == current_pipeline_stage:
                    elapsed = max(0.0, float(current_stage_elapsed_seconds or 0.0))
                    if elapsed >= seconds:
                        # The active step is still running beyond its prediction.
                        # The remaining time is unknown; never return a false 0s.
                        current_file_eta_uncertain = True
                        if prediction_samples > 0:
                            current_file_overrun = True
                        seconds = 0.0
                    else:
                        seconds = max(0.0, seconds - elapsed)
                estimate_total += max(0.0, seconds)
                current_file_stage_breakdown.append({
                    "stage_index": estimate_stage,
                    "label": _STAGE_LABEL_BY_INDEX.get(estimate_stage, f"Этап {estimate_stage}"),
                    "estimated_seconds": round(predicted_seconds, 1),
                    "elapsed_seconds": round(elapsed, 1),
                    "remaining_seconds": (
                        None if estimate_stage == current_pipeline_stage and current_file_eta_uncertain
                        else round(max(0.0, seconds), 1)
                    ),
                    "sample_count": prediction_samples,
                    "component_sample_count": component_samples,
                    "source": (
                        "measured" if prediction_samples > 0
                        else "mixed" if component_samples > 0
                        else "model"
                    ),
                })

            if (
                estimate_complete
                and not face_disabled
                and current_media.media_type in {"image", "video"}
                and int(current_media.id) not in face_done_file_ids
                and int(current_media.id) not in face_error_file_ids
            ):
                face_prediction = predict_stage_seconds(current_media, 8)
                face_seconds = max(0.1, float(face_prediction.get("average_seconds") or 0.1))
                face_samples = int(face_prediction.get("sample_count") or 0)
                face_components = int(face_prediction.get("component_sample_count") or 0)
                if face_samples > 0:
                    current_file_precision_samples += 1
                else:
                    current_file_fallback_stages += 1
                estimate_total += face_seconds
                current_file_stage_breakdown.append({
                    "stage_index": 8,
                    "label": _STAGE_LABEL_BY_INDEX[8],
                    "estimated_seconds": round(face_seconds, 1),
                    "elapsed_seconds": 0.0,
                    "remaining_seconds": round(face_seconds, 1),
                    "sample_count": face_samples,
                    "component_sample_count": face_components,
                    "source": "measured" if face_samples > 0 else "mixed" if face_components > 0 else "model",
                })
            if estimate_complete and not current_file_eta_uncertain:
                current_file_eta_seconds = round(estimate_total, 1)
                current_file_eta_complete = True
            else:
                current_file_eta_seconds = None
                current_file_eta_complete = False

    if not current_pipeline_job_id and active_face_file_id is not None and str(active_face_file_id).isdigit():
        active_media = next(
            (media for media, _job in rows if int(media.id) == int(active_face_file_id)),
            None,
        )
        if active_media is not None:
            prediction = predict_stage_seconds(active_media, 8)
            current_file_eta_id = int(active_media.id)
            estimated_face_seconds = max(0.1, float(prediction.get("average_seconds") or 0.1))
            if int(prediction.get("sample_count") or 0) > 0:
                current_file_precision_samples += 1
            else:
                current_file_fallback_stages += 1
            if active_face_stage_elapsed >= estimated_face_seconds:
                if int(prediction.get("sample_count") or 0) > 0:
                    current_file_overrun = True
                else:
                    current_file_eta_uncertain = True
                current_file_eta_seconds = None
                current_file_eta_complete = False
                face_remaining = None
            else:
                face_remaining = round(estimated_face_seconds - active_face_stage_elapsed, 1)
                current_file_eta_seconds = face_remaining
                current_file_eta_complete = True
            current_file_stage_breakdown.append({
                "stage_index": 8,
                "label": _STAGE_LABEL_BY_INDEX[8],
                "estimated_seconds": round(estimated_face_seconds, 1),
                "elapsed_seconds": round(active_face_stage_elapsed, 1),
                "remaining_seconds": face_remaining,
                "sample_count": int(prediction.get("sample_count") or 0),
                "component_sample_count": int(prediction.get("component_sample_count") or 0),
                "source": (
                    "measured" if int(prediction.get("sample_count") or 0) > 0
                    else "mixed" if int(prediction.get("component_sample_count") or 0) > 0
                    else "model"
                ),
            })

    if fallback_eta_count:
        if saved_sample_count and journal_sample_count:
            eta_source_label = "Сохранённая аналитика + реальные этапы; для остальных — математическая оценка"
        elif saved_sample_count:
            eta_source_label = "Сохранённая аналитика; для несовпадающих файлов — математическая оценка"
        elif journal_sample_count:
            eta_source_label = "Фактические длительности этапов; для остальных — математическая оценка"

    stage8_waiting = bool(
        not face_disabled and face_required_total > 0 and face_total == 0
        and not face_processing and not face_done and not face_errors
    )
    if stage8_waiting:
        stage8_state = "waiting_previous_stage"
    stage_output.append({
        "index": 8, "key": "stage_8", "label": "Полный ИИ-анализ лиц · YuNet + AdaFace + HDBSCAN + Ollama VLM",
        "state": stage8_state,
        "state_label": (
            "Ожидает завершения этапа 7" if stage8_waiting
            else "Пропущен" if face_disabled or face_required_total == 0
            else "Часть файлов ещё ожидает этап 7" if face_total < face_required_total
            else "Выполняется" if face_processing else "Доступен"
        ),
        "waiting_for_stage": 7 if face_total < face_required_total and not face_disabled else None,
        "description": (
            "Этап отключён настройкой — обработка файлов корректно пропущена."
            if face_disabled else
            "YuNet обнаруживает лица, AdaFace строит 512D-эмбеддинги, HDBSCAN глобально группирует лица, Ollama VLM проверяет спорные пары."
        ),
        # The overall progress meter counts every media file through all eight
        # stages. Files outside the face worker's image/video scope are explicit
        # skips, not missing work and not omitted from the denominator.
        "total": total, "eligible_total": eligible_media_total, "stage7_ready_total": face_total,
        "completed": face_done, "skipped": face_skipped + non_visual_skipped,
        "video_skipped": face_video_skipped,
        "video_enabled": face_video_enabled,
        "processed": face_processed + non_visual_skipped,
        "estimated_processed": face_processed + non_visual_skipped,
        "verified": face_done, "unverified": 0,
        "remaining": face_remaining,
        "waiting_previous_stage_count": max(0, face_required_total - face_total),
        "queued": face_queued, "processing": face_processing, "errors": face_errors,
        "progress": (
            0 if stage8_waiting else
            100 if face_disabled or not total else
            round((face_processed + non_visual_skipped) * 100 / total)
        ),
        "eta_seconds": round(eta_face_seconds, 1) if eta_face_estimated else (0.0 if not eta_face_media else None),
        "eta_sample_count": eta_face_samples,
        "eta_estimated_files": eta_face_estimated,
        "eta_missing_files": eta_face_missing,
        "eta_coverage_percent": eta_stage_values[8]["coverage_percent"],
        "eta_overrun": eta_face_overrun,
        "eta_complete": eta_face_complete,
        "current_file_eta_seconds": active_face_file_eta_seconds,
        "detected_faces": 0 if face_disabled else region_counts.get("detected", 0),
        "clustered_faces": 0 if face_disabled else region_counts.get("clustered", 0),
        "stage8_state": stage8_state,
        "models_ready": bool(face_status.get("ready")),
        "model_download": face_status.get("download", {}),
        "worker_running": bool(face_status.get("running")),
        "worker_error": str(face_status.get("last_error") or "")[:1600],
        "worker_blocked_reason": str(face_status.get("blocked_reason") or "")[:1600],
        "stage7_barrier_pending": bool(face_status.get("stage7_barrier_pending")),
        "stage7_barrier_counts": face_status.get("stage7_barrier_counts") or {},
        "current": face_status.get("current"), "error_samples": face_error_samples,
    })
    # Stage 9 is a downstream global operation. Cached album states from an
    # earlier run must not make it look complete before stage 8 has finished.
    stage8_complete = bool(
        face_disabled
        or (
            not stage8_waiting
            and face_total >= face_required_total
            and face_remaining == 0
            and face_processing == 0
            and face_errors == 0
            and face_pending == 0
        )
    )
    album_stage_row = _archive_album_stage_projection(db, catalog_id, total, actor)
    if not stage8_complete:
        album_stage_row.update({
            "state": "waiting_previous_stage",
            "state_label": "Ожидает завершения этапа 8",
            "waiting_for_stage": 8,
            "progress": 0,
            "completed": 0,
            "processed": 0,
            "estimated_processed": 0,
            "remaining": total,
            "queued": 0,
            "processing": 0,
            "errors": 0,
            "eta_seconds": None,
            "eta_coverage_percent": 0,
            "eta_complete": False,
        })
    album_stage_row.update({
        "eta_seconds": eta_album_value,
        "eta_sample_count": album_eta_samples,
        "eta_estimated_catalogs": album_eta_estimated,
        "eta_measured_catalogs": album_eta_measured,
        "eta_missing_catalogs": album_eta_missing,
        "eta_coverage_percent": round(album_eta_measured * 100 / album_eta_estimated) if album_eta_estimated else (100 if eta_album_complete else 0),
        "eta_complete": eta_album_complete,
        "eta_overrun": album_eta_overrun,
        "eta_scope_details": album_eta_scopes[:20],
    })
    if not stage8_complete:
        album_stage_row.update({
            "state": "waiting_previous_stage",
            "state_label": "Ожидает завершения этапа 8",
            "waiting_for_stage": 8,
            "progress": 0,
            "completed": 0,
            "processed": 0,
            "estimated_processed": 0,
            "remaining": total,
            "queued": 0,
            "processing": 0,
            "errors": 0,
            "eta_seconds": None,
            "eta_coverage_percent": 0,
            "eta_complete": False,
        })
    stage_output.append(album_stage_row)
    current = processor.current or {}
    return {
        "catalog_name": db.get(Catalog, catalog_id).name if catalog_id is not None else "Все доступные каталоги",
        "total_files": total,
        "stages": stage_output,
        "eta": {
            "enabled": eta_enabled,
            "available": eta_available,
            "source": eta_source,
            "source_label": eta_source_label,
            "analytics_collection_enabled": eta_collection_enabled,
            "saved_sample_count": saved_sample_count,
            "stage_journal_sample_count": journal_sample_count,
            "mathematical_fallback": fallback_eta_count > 0,
            "mathematical_fallback_files": fallback_eta_count,
            "blocked_files": len(eta_blocked_file_ids),
            "catalog_seconds": eta_catalog_value if eta_enabled else None,
            "catalog_partial_seconds": eta_total_known_value if eta_enabled else None,
            "catalog_work_seconds": eta_total_work_value if eta_enabled else None,
            "catalog_eta_complete": bool(eta_enabled and eta_catalog_complete),
            "catalog_eta_missing_stages": (
                (["stage_1_to_7"] if not eta_core_complete else [])
                + (["stage_8"] if not eta_face_complete else [])
                + (["stage_9"] if not eta_album_complete else [])
                + (["blocked_files"] if eta_blocked_file_ids else [])
            ),
            "core_pipeline_seconds": eta_core_value if eta_enabled else None,
            "face_worker_seconds": eta_face_value if eta_enabled else None,
            "album_builder_seconds": eta_album_value if eta_enabled else None,
            "album_builder_sample_count": album_eta_samples,
            "album_builder_missing_catalogs": album_eta_missing,
            "album_builder_measured_catalogs": album_eta_measured,
            "album_builder_overrun": album_eta_overrun,
            "coverage_percent": eta_coverage if eta_enabled else 0,
            "estimated_files": eta_predicted if eta_enabled else 0,
            "measured_files": eta_measured_files if eta_enabled else 0,
            "mathematical_fallback_files": fallback_eta_count,
            "required_estimates": eta_required if eta_enabled else 0,
            "missing_predictions": eta_missing if eta_enabled else 0,
            "current_file_id": current_file_eta_id,
            "current_file_elapsed_seconds": current_file_elapsed_seconds,
            "current_stage_elapsed_seconds": current_stage_elapsed_seconds,
            "current_file_seconds": current_file_eta_seconds if eta_enabled else None,
            "current_file_complete": bool(eta_enabled and current_file_eta_complete),
            "current_file_eta_uncertain": bool(current_file_eta_uncertain),
            "current_file_stage_breakdown": current_file_stage_breakdown,
            "current_file_precision_samples": current_file_precision_samples if eta_enabled else 0,
            "current_file_mathematical_fallback_stages": current_file_fallback_stages if eta_enabled else 0,
            "current_file_overrun": current_file_overrun,
            "model": "sequential(stage_1_to_7 + stage_8_face_worker + stage_9_album_builder)",
        },
        "unattributed_errors": {"count": unattributed_error_count, "items": unattributed_errors},
        "current": {key: value for key, value in current.items() if key not in {"resources"}},
    }




def _processing_stage_summary_fallback(catalog_id: int | None, actor: User, db: Session, reason: str) -> dict[str, Any]:
    """Return queue counters without optional analytics/journal/Face Worker enrichment."""
    from app.services.face_recognition_settings import get_face_recognition_settings
    from app.services.face_stage import face_stage_media_types
    face_video_enabled = bool(get_face_recognition_settings().get("video_enabled"))
    face_allowed_types = face_stage_media_types(face_video_enabled)
    catalog = None
    if catalog_id is not None:
        catalog = db.get(Catalog, catalog_id)
        if catalog is None:
            raise HTTPException(404, "Каталог не найден.")
        if actor.role != "owner" and _has_adult_marker(catalog.path, catalog.name):
            raise HTTPException(403, "Нет доступа к этому каталогу.")
        scope_filter = catalog_path_filter(db, catalog_id)
    else:
        scope_filter = None

    latest_jobs = (
        select(func.max(Job.id).label("job_id"), Job.file_id.label("file_id"))
        .group_by(Job.file_id)
        .subquery()
    )
    query = processing_stage_rows_query(latest_jobs, scope_filter)
    if catalog_id is None and actor.role != "owner":
        protected = db.scalars(select(Catalog).where(Catalog.enabled.is_(True))).all()
        allowed = [
            catalog_path_filter(db, item.id)
            for item in protected
            if not _has_adult_marker(item.path, item.name)
        ]
        query = query.where(or_(*allowed)) if allowed else query.where(False)

    rows = db.execute(query).all()
    total = len(rows)
    current = processor.current or {}
    if not isinstance(current, dict):
        current = {}

    stage_output = []
    error_items = []
    error_count = 0
    for media, job in rows:
        if job is not None and job.status in {"error", "failed"}:
            error_count += 1
            if len(error_items) < 10:
                error_items.append({
                    "file": str(media.name or f"Media #{media.id}"),
                    "stage": str(job.stage or "unknown"),
                    "message": str(job.error or "Нет текста ошибки")[:700],
                })

    for index, label in _PROCESSING_STAGES:
        if index in {8, 9}:
            continue
        counts = {"completed": 0, "skipped": 0, "processing": 0, "pending": 0, "failed": 0, "unverified": 0}
        inferred_completed = 0
        stage_reached = index == 1
        waiting_previous_stage_count = 0
        for media, job in rows:
            status = "pending"
            inferred = False
            if job is not None and job.status == "queued":
                stage_key = str(job.stage or "")
                resume_text = stage_key.split(":", 1)[1] if stage_key.startswith("resume:") else ""
                resume_index = int(resume_text) if resume_text.isdigit() else 0
                if resume_index:
                    if index <= resume_index:
                        stage_reached = True
                    if index < resume_index:
                        status = "unverified"
                        inferred = True
            elif job is not None and job.status == "processing":
                active_index = (
                    _STAGE_INDEX_BY_KEY.get(str(job.stage or ""))
                    or _STAGE_INDEX_BY_KEY.get(str(media.stage or ""))
                )
                if active_index:
                    if active_index >= index:
                        stage_reached = True
                    if index < active_index:
                        status = "unverified"
                        inferred = True
                    elif index == active_index:
                        status = "processing"
                else:
                    status = "unverified"
            elif job is not None and job.status == "completed":
                stage_reached = True
                status = "unverified"
                inferred = True
            elif job is not None and job.status in {"error", "failed"}:
                status = "unverified"
            counts[status] += 1
            if inferred:
                inferred_completed += 1

        if not stage_reached:
            counts = {"completed": 0, "skipped": 0, "processing": 0, "pending": 0, "failed": 0, "unverified": 0}
            waiting_previous_stage_count = total
            inferred_completed = 0
        processed = counts["completed"] + counts["skipped"]
        estimated_processed = min(total, processed + inferred_completed)
        remaining = waiting_previous_stage_count + counts["pending"] + counts["processing"] + counts["failed"] + max(
            0, counts["unverified"] - inferred_completed
        )
        stage_output.append({
            "index": index,
            "key": f"stage_{index}",
            "label": label,
            "state": "active" if stage_reached else "waiting_previous_stage",
            "state_label": "Выполняется" if counts["processing"] else ("Доступен" if stage_reached else "Ожидает предыдущий этап"),
            "waiting_for_stage": None if stage_reached else max(1, index - 1),
            "total": total,
            "completed": counts["completed"],
            "skipped": counts["skipped"],
            "processed": processed,
            "estimated_processed": estimated_processed,
            "inferred": inferred_completed,
            "verified": processed,
            "unverified": counts["unverified"],
            "remaining": remaining,
            "waiting_previous_stage_count": waiting_previous_stage_count,
            "queued": counts["pending"],
            "processing": counts["processing"],
            "errors": counts["failed"],
            "error_samples": [],
            "progress": round(estimated_processed * 100 / total) if total else 100,
            "eta_seconds": None if remaining else 0.0,
            "eta_sample_count": 0,
            "eta_estimated_files": 0,
            "eta_missing_files": remaining,
            "eta_coverage_percent": 0 if remaining else 100,
            "eta_complete": not remaining,
        })

    eligible_all_ids = {
        int(media.id)
        for media, _job in rows
        if media.media_type in {"image", "video"} and not media.is_missing and not media.is_hidden
    }
    eligible_video_ids = {
        int(media.id)
        for media, _job in rows
        if media.media_type == "video" and not media.is_missing and not media.is_hidden
    }
    eligible_ids = {
        int(media.id)
        for media, _job in rows
        if media.media_type in face_allowed_types and not media.is_missing and not media.is_hidden
    }
    face_disabled = not bool(settings.enable_face_detection)
    face_total = len(eligible_all_ids)
    face_video_skipped = 0
    face_required_total = len(eligible_ids) if not face_disabled else 0
    face_current = {}
    face_state = {}
    try:
        face_state = face_worker.status() or {}
        face_current = face_state.get("current") or {}
    except Exception:
        logger.exception("Face Worker status unavailable in degraded processing summary.")
    active_face_ids = {
        int(value) for value in (face_current.get("file_ids") or [])
        if str(value).isdigit()
    }
    active_one = face_current.get("file_id")
    if str(active_one or "").isdigit():
        active_face_ids.add(int(active_one))
    face_processing = len(eligible_ids & active_face_ids) if not face_disabled else 0
    stage7_ready_ids = {
        int(value) for value in db.scalars(
            select(ProcessingStageRecord.file_id)
            .join(Job, ProcessingStageRecord.job_id == Job.id)
            .where(
                ProcessingStageRecord.stage_index == 7,
                ProcessingStageRecord.status.in_(("completed", "skipped")),
                Job.status == "completed",
            )
        ).all() if value is not None
    }
    stage7_ready_ids.update(
        int(media.id) for media, job in rows
        if job is not None and job.status == "completed" and media.media_type in {"image", "video"}
    )
    stage7_ready_total = len(eligible_ids & stage7_ready_ids)
    if not face_disabled and not face_video_enabled:
        terminal_video_ids = {
            int(value) for value in db.scalars(
                select(ProcessingStageRecord.file_id)
                .join(Job, ProcessingStageRecord.job_id == Job.id)
                .join(
                    latest_jobs,
                    and_(
                        latest_jobs.c.job_id == Job.id,
                        latest_jobs.c.file_id == Job.file_id,
                    ),
                )
                .where(
                    ProcessingStageRecord.file_id.in_(eligible_video_ids),
                    ProcessingStageRecord.stage_index == 8,
                    ProcessingStageRecord.status.in_(("completed", "failed")),
                )
            ).all() if value is not None
        }
        face_video_skipped = len((eligible_video_ids & stage7_ready_ids) - terminal_video_ids)
    face_skipped = face_total if face_disabled else face_video_skipped
    face_pending = 0 if face_disabled else max(0, face_required_total - face_processing)
    stage8_waiting = bool(not face_disabled and face_required_total > 0 and stage7_ready_total == 0)
    stage8_state = (
        "skipped" if face_disabled or face_required_total == 0 else
        "waiting_previous_stage" if stage8_waiting else
        "processing" if face_processing else "pending"
    )
    non_visual_skipped = max(0, total - face_total)
    stage_output.append({
        "index": 8,
        "key": "stage_8",
        "label": "Полный ИИ-анализ лиц · YuNet + AdaFace + HDBSCAN + Ollama VLM",
        "state": stage8_state,
        "description": "Упрощённая сводка: дополнительные данные Face Worker временно недоступны.",
        "total": total,
        "eligible_total": face_total,
        "video_enabled": face_video_enabled,
        "video_skipped": face_video_skipped,
        "stage7_ready_total": stage7_ready_total,
        "completed": 0,
        "skipped": face_skipped + non_visual_skipped,
        "processed": face_skipped + non_visual_skipped,
        "estimated_processed": face_skipped + non_visual_skipped,
        "verified": 0,
        "unverified": 0,
        "remaining": face_pending,
        "waiting_previous_stage_count": max(0, face_required_total - stage7_ready_total),
        "waiting_for_stage": 7 if stage7_ready_total < face_required_total and not face_disabled else None,
        "queued": 0 if face_disabled else max(0, stage7_ready_total - face_processing),
        "processing": face_processing,
        "errors": 0,
        "progress": 0 if stage8_waiting else (100 if face_disabled or not total else round((face_skipped + non_visual_skipped) * 100 / total)),
        "eta_seconds": None if face_pending else 0.0,
        "eta_sample_count": 0,
        "eta_estimated_files": 0,
        "eta_missing_files": face_pending,
        "eta_coverage_percent": 0 if face_pending else 100,
        "eta_complete": not face_pending,
        "detected_faces": 0,
        "clustered_faces": 0,
        "stage8_state": stage8_state,
        "models_ready": False,
        "model_download": {},
        "worker_running": bool(face_state.get("running")),
        "worker_error": "Статистика Face Worker временно недоступна.",
        "worker_blocked_reason": str(face_state.get("blocked_reason") or "Расширенная статистика Face Worker временно недоступна."),
        "current": face_current,
        "error_samples": [],
    })
    album_stage = _archive_album_stage_projection(db, catalog_id, total, actor)
    if not face_disabled and face_required_total > 0 and face_total > 0:
        album_stage.update({
            "state": "waiting_previous_stage",
            "state_label": "Ожидает завершения этапа 8",
            "waiting_for_stage": 8,
            "progress": 0,
            "completed": 0,
            "processed": 0,
            "estimated_processed": 0,
            "remaining": total,
            "queued": 0,
            "processing": 0,
            "errors": 0,
            "eta_seconds": None,
            "eta_coverage_percent": 0,
            "eta_complete": False,
        })
    stage_output.append(album_stage)

    return {
        "catalog_name": catalog.name if catalog is not None else "Все доступные каталоги",
        "total_files": total,
        "stages": stage_output,
        "eta": {
            "enabled": True,
            "available": False,
            "source": "degraded_queue_projection",
            "source_label": "Оценка времени временно недоступна; показаны реальные счётчики очереди.",
            "analytics_collection_enabled": False,
            "saved_sample_count": 0,
            "stage_journal_sample_count": 0,
            "mathematical_fallback": False,
            "mathematical_fallback_files": 0,
            "blocked_files": 0,
            "catalog_seconds": None,
            "catalog_work_seconds": None,
            "core_pipeline_seconds": None,
            "face_worker_seconds": None,
            "coverage_percent": 0,
            "estimated_files": 0,
            "measured_files": 0,
            "required_estimates": 0,
            "missing_predictions": total,
            "current_file_id": current.get("file_id"),
            "current_file_seconds": None,
            "current_file_complete": False,
            "model": "queue_state_fallback",
        },
        "unattributed_errors": {"count": error_count, "items": error_items},
        "current": {key: value for key, value in current.items() if key != "resources"},
        "summary_degraded": True,
        "summary_warning": str(reason or "Дополнительная статистика временно недоступна.")[:500],
    }


@router.get('/processing/stage-summary')
def processing_stage_summary(
    catalog_id: int | None = Query(None, ge=1),
    actor: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    try:
        return _processing_stage_summary_impl(catalog_id=catalog_id, actor=actor, db=db)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception(
            "[SYSTEM_EVENT] processing stage summary failed; retrying with queue-only projection "
            "(catalog_id=%s)",
            catalog_id,
        )
        try:
            db.rollback()
        except Exception:
            logger.exception("Could not rollback failed stage-summary database session.")
        try:
            return _processing_stage_summary_fallback(catalog_id, actor, db, str(exc))
        except HTTPException:
            raise
        except Exception:
            logger.exception(
                "[SYSTEM_EVENT] processing stage summary fallback failed (catalog_id=%s)",
                catalog_id,
            )
            try:
                db.rollback()
            except Exception:
                pass
            # Even a broken summary projection must not take down the processing page.
            return {
                "catalog_name": "Выбранный каталог",
                "total_files": 0,
                "stages": [],
                "eta": {
                    "enabled": True, "available": False,
                    "source": "unavailable",
                    "source_label": "Не удалось прочитать очередь; подробности записаны в backend.log.",
                    "analytics_collection_enabled": False,
                    "saved_sample_count": 0, "stage_journal_sample_count": 0,
                    "mathematical_fallback": False, "mathematical_fallback_files": 0,
                    "blocked_files": 0, "catalog_seconds": None,
                    "catalog_work_seconds": None, "core_pipeline_seconds": None,
                    "face_worker_seconds": None, "coverage_percent": 0,
                    "estimated_files": 0, "measured_files": 0,
                    "required_estimates": 0, "missing_predictions": 0,
                    "current_file_id": None, "current_file_seconds": None,
                    "current_file_complete": False, "model": "unavailable",
                },
                "unattributed_errors": {"count": 0, "items": []},
                "current": {},
                "summary_degraded": True,
                "summary_warning": "Не удалось прочитать очередь. Подробности записаны в backend.log.",
            }

@router.get('/processing/stage-jobs')
def processing_stage_jobs(
    catalog_id: int = Query(..., ge=1),
    stage_index: int = Query(..., ge=1, le=9),
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    status_filter: str | None = None,
    request: Request = None,
    actor: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    """Return a paginated list using the same per-stage status rules as stage-summary."""
    allowed_statuses = {"pending", "processing", "completed", "skipped", "failed", "unverified"}
    if status_filter is not None and status_filter not in allowed_statuses:
        raise HTTPException(400, "Недопустимый статус этапа.")

    catalog = db.get(Catalog, catalog_id)
    if not catalog:
        raise HTTPException(404, "Каталог не найден.")
    if actor.role != "owner" and _has_adult_marker(catalog.path, catalog.name):
        raise HTTPException(403, "Нет доступа к этому каталогу.")
    scope_filter = catalog_path_filter(db, catalog_id)

    if stage_index == 9:
        album_scopes = archive_grouping_catalog_scopes(db, catalog_id)
        scope_names = {
            int(item.id): str(item.name or f"Каталог {item.id}")
            for item in db.scalars(select(Catalog).where(Catalog.id.in_(
                [value for value in album_scopes if value is not None]
            ))).all()
        } if any(value is not None for value in album_scopes) else {}
        rows = []
        for scope_id in album_scopes:
            state = db.get(ArchiveGroupingState, archive_grouping_scope_key(scope_id))
            resolved = str(state.status or "pending") if state else "pending"
            if resolved == "writing":
                resolved = "processing"
            elif resolved in {"idle", "queued"}:
                resolved = "pending"
            if resolved in {"empty", "cached"}:
                resolved = "completed"
            elif resolved == "disabled":
                resolved = "skipped"
            if status_filter == "completed" and resolved not in {"completed", "skipped"}:
                continue
            if status_filter and status_filter != "completed" and resolved != status_filter:
                continue
            rows.append({
                "id": int(scope_id or 0) * -1 - 900000,
                "file_id": None,
                "file": f"ИИ-альбомы · {scope_names.get(int(scope_id), 'Вся библиотека') if scope_id is not None else 'Вся библиотека'}",
                "path": "",
                "status": resolved,
                "stage": "Этап 9 · Макро-кластеры, Ollama и BELONGS_TO_ALBUM",
                "error": str(state.error or "")[:1600] if state else "",
                "attempts": 0,
                "retryable": False,
                "progress": int(state.progress or 0) if state else 0,
                "groups": int(state.group_count or 0) if state else 0,
                "clusters": int(state.cluster_count or 0) if state else 0,
            })
        total = len(rows)
        items = rows[offset:offset + limit]
        return {
            "items": items,
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": offset + len(items) < total,
            "status_filter": status_filter,
            "catalog_id": catalog_id,
            "stage_index": 9,
        }

    if stage_index == 8:
        from app.services.face_recognition_settings import get_face_recognition_settings
        face_video_enabled = bool(get_face_recognition_settings().get("video_enabled"))
        media_filters = (
            MediaFile.is_missing.is_(False),
            MediaFile.is_hidden.is_(False),
            scope_filter,
        )
        detected_files = (
            select(FaceRegion.file_id.label("file_id"))
            .where(FaceRegion.status == "detected")
            .distinct()
            .subquery()
        )
        error_files = (
            select(
                FaceRegion.file_id.label("file_id"),
                func.max(FaceRegion.error).label("message"),
            )
            .where(FaceRegion.status == "error")
            .group_by(FaceRegion.file_id)
            .subquery()
        )
        active_face_ids = {
            int(value) for value in ((face_worker.current or {}).get("file_ids") or [])
            if str(value).isdigit()
        }
        active_file_id = (face_worker.current or {}).get("file_id")
        if active_file_id is not None and str(active_file_id).isdigit():
            active_face_ids.add(int(active_file_id))
        latest_face_jobs = (
            select(Job.file_id.label("file_id"), func.max(Job.id).label("job_id"))
            .group_by(Job.file_id)
            .subquery()
        )
        latest_stage8_records = (
            select(
                ProcessingStageRecord.file_id.label("file_id"),
                ProcessingStageRecord.status.label("status"),
                ProcessingStageRecord.message.label("message"),
            )
            .join(
                latest_face_jobs,
                and_(
                    latest_face_jobs.c.file_id == ProcessingStageRecord.file_id,
                    latest_face_jobs.c.job_id == ProcessingStageRecord.job_id,
                ),
            )
            .where(ProcessingStageRecord.stage_index == 8)
            .subquery()
        )
        active_condition = (
            MediaFile.id.in_(sorted(active_face_ids))
            if active_face_ids else MediaFile.id == -1
        )
        stage_status = (
            case(
                (MediaFile.id.is_not(None), "skipped"),
                else_="pending",
            ).label("stage_status")
            if not settings.enable_face_detection else
            case(
                (
                    MediaFile.media_type.notin_(("image", "video")),
                    "skipped",
                ),
                (
                    or_(
                        FaceScanJob.status == "error",
                        error_files.c.file_id.is_not(None),
                        latest_stage8_records.c.status == "failed",
                    ),
                    "failed",
                ),
                (
                    and_(MediaFile.media_type == "video", not face_video_enabled),
                    "skipped",
                ),
                (
                    or_(
                        FaceScanJob.status == "processing",
                        active_condition,
                    ),
                    "processing",
                ),
                (
                    and_(
                        FaceScanJob.status == "completed",
                        latest_stage8_records.c.status.in_(("completed", "skipped")),
                        detected_files.c.file_id.is_(None),
                        error_files.c.file_id.is_(None),
                    ),
                    "completed",
                ),
                else_="pending",
            ).label("stage_status")
        )
        query = (
            select(
                MediaFile, FaceScanJob, stage_status,
                error_files.c.message, detected_files.c.file_id,
                latest_stage8_records.c.status, latest_stage8_records.c.message,
            )
            .outerjoin(FaceScanJob, FaceScanJob.file_id == MediaFile.id)
            .outerjoin(detected_files, detected_files.c.file_id == MediaFile.id)
            .outerjoin(error_files, error_files.c.file_id == MediaFile.id)
            .outerjoin(latest_stage8_records, latest_stage8_records.c.file_id == MediaFile.id)
            .where(*media_filters)
        )
        if status_filter == "completed":
            query = query.where(stage_status.in_(("completed", "skipped")))
        elif status_filter:
            query = query.where(stage_status == status_filter)
        total = int(db.scalar(select(func.count()).select_from(query.order_by(None).subquery())) or 0)
        rows = db.execute(
            query.order_by(MediaFile.id.asc()).offset(offset).limit(limit)
        ).all()
        items = []
        for media, scan, resolved_status, region_error_message, has_detected_faces, _stage8_journal_status, stage8_journal_message in rows:
            access_state = media_adult_state(db, media, actor, _current_session(request))
            if access_state == "forbidden":
                continue
            active_face = int(media.id) in active_face_ids
            stage_label = (
                "Не требуется · не фото/видео"
                if str(media.media_type or "").lower() not in {"image", "video"}
                else "Пропущено · поиск лиц в видео выключен"
                if str(media.media_type or "").lower() == "video" and not face_video_enabled
                else "Vision · проверка качества и групп"
                if active_face and str((face_worker.current or {}).get("kind") or "") == "vision_review"
                else "AdaFace · векторизация и группировка"
                if active_face or has_detected_faces is not None
                else "YuNet · обнаружение лиц"
            )
            items.append({
                "id": int(scan.id) if scan else -int(media.id),
                "file_id": int(media.id),
                "file": "Контент 18+" if access_state == "locked" else media.name,
                "path": "" if access_state == "locked" else media.path,
                "status": str(resolved_status),
                "stage": stage_label,
                "error": (
                    "" if access_state == "locked"
                    else str((scan.error if scan else "") or region_error_message or stage8_journal_message or "")
                ),
                "attempts": int(scan.attempts or 0) if scan else 0,
                "retryable": False,
            })
    else:
        latest_jobs = (
            select(func.max(Job.id).label("job_id"), Job.file_id.label("file_id"))
            .group_by(Job.file_id)
            .subquery()
        )
        known_record_statuses = ("completed", "skipped", "processing", "pending", "failed", "unverified")
        resume_index = cast(func.substr(Job.stage, 8), Integer)
        stage_status = case(
            (ProcessingStageRecord.status.in_(known_record_statuses), ProcessingStageRecord.status),
            (
                and_(
                    Job.status == "queued",
                    Job.stage.like("resume:%"),
                    stage_index < resume_index,
                ),
                "unverified",
            ),
            (
                and_(
                    Job.status.in_(("completed", "processing", "error")),
                    ProcessingStageRecord.id.is_(None),
                ),
                "unverified",
            ),
            else_="pending",
        ).label("stage_status")
        query = (
            select(MediaFile, Job, ProcessingStageRecord, stage_status)
            .outerjoin(latest_jobs, latest_jobs.c.file_id == MediaFile.id)
            .outerjoin(Job, Job.id == latest_jobs.c.job_id)
            .outerjoin(
                ProcessingStageRecord,
                and_(
                    ProcessingStageRecord.job_id == Job.id,
                    ProcessingStageRecord.stage_index == stage_index,
                ),
            )
            .where(MediaFile.is_missing.is_(False), scope_filter)
        )
        if status_filter == "completed":
            query = query.where(stage_status.in_(("completed", "skipped")))
        elif status_filter:
            query = query.where(stage_status == status_filter)
        total = int(db.scalar(select(func.count()).select_from(query.order_by(None).subquery())) or 0)
        rows = db.execute(
            query.order_by(MediaFile.id.asc()).offset(offset).limit(limit)
        ).all()
        items = []
        stage_label = _PROCESSING_STAGES[stage_index - 1][1]
        for media, job, record, resolved_status in rows:
            access_state = media_adult_state(db, media, actor, _current_session(request))
            if access_state == "forbidden":
                continue
            items.append({
                "id": int(job.id) if job else -int(media.id),
                "file_id": int(media.id),
                "file": "Контент 18+" if access_state == "locked" else media.name,
                "path": "" if access_state == "locked" else media.path,
                "status": str(resolved_status),
                "stage": record.stage_key if record and record.stage_key else stage_label,
                "error": "" if access_state == "locked" else str((record.message if record else "") or (job.error if job else "")),
                "attempts": int(record.attempts or 0) if record else int(job.attempts or 0) if job else 0,
                "retryable": bool(job and resolved_status == "failed"),
            })

    return {
        "items": items,
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(items) < total,
        "status_filter": status_filter,
        "catalog_id": catalog_id,
        "stage_index": stage_index,
    }


def _reset_face_stage_for_media(db: Session, media: MediaFile, job_id: int) -> None:
    """Reset only automatic face clusters; preserve manually named/verified people."""
    if media.media_type not in {"image", "video"} or not settings.enable_face_detection:
        return
    scan = db.scalar(select(FaceScanJob).where(FaceScanJob.file_id == media.id))
    if scan is None:
        db.add(FaceScanJob(file_id=media.id, status="pending", attempts=0, error=""))
    else:
        scan.status = "pending"
        scan.attempts = 0
        scan.error = ""
        scan.updated_at = datetime.utcnow()

    automatic_profiles = select(FaceProfile.id).where(FaceProfile.manual_name.is_(False))
    automatic_regions = db.scalars(select(FaceRegion).where(
        FaceRegion.file_id == media.id,
        FaceRegion.is_verified.is_(False),
        or_(
            FaceRegion.profile_id.in_(automatic_profiles),
            FaceRegion.status == "error",
        ),
    )).all()
    affected_profile_ids = {
        int(region.profile_id) for region in automatic_regions if region.profile_id
    }
    for region in automatic_regions:
        region.profile_id = None
        region.status = "detected"
        region.is_single = True
        region.error = ""
    for profile_id in affected_profile_ids:
        profile = db.get(FaceProfile, profile_id)
        if profile is None or profile.manual_name:
            continue
        remaining = db.scalar(select(FaceRegion.id).where(
            FaceRegion.profile_id == profile_id,
            FaceRegion.status == "clustered",
        ).limit(1))
        if remaining is None:
            db.delete(profile)
        else:
            recompute_profile_centroid(db, profile)

    stage_record = db.scalar(select(ProcessingStageRecord).where(
        ProcessingStageRecord.job_id == job_id,
        ProcessingStageRecord.stage_index == 8,
    ))
    if stage_record is None:
        db.add(ProcessingStageRecord(
            job_id=job_id,
            file_id=media.id,
            stage_index=8,
            stage_key="face_ai",
            status="pending",
            message="Этап 8 сброшен; запустится после повторного завершения этапа 7.",
        ))
    else:
        stage_record.stage_key = "face_ai"
        stage_record.status = "pending"
        stage_record.started_at = None
        stage_record.completed_at = None
        stage_record.message = "Этап 8 сброшен; запустится после повторного завершения этапа 7."


@router.post('/processing/catalogs/{catalog_id}/restart-from-stage')
async def restart_catalog_from_stage(
    catalog_id: int,
    payload: dict,
    actor: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    catalog = db.get(Catalog, catalog_id)
    if not catalog:
        raise HTTPException(404, "Каталог не найден.")
    try:
        stage_index = int(payload.get("stage_index", 0))
    except (TypeError, ValueError):
        stage_index = 0
    if stage_index < 1 or stage_index > 9:
        raise HTTPException(400, "Этап должен быть в диапазоне от 1 до 9.")

    active_before_restart = processor.current or {}
    if (
        processor.running
        and int(active_before_restart.get("stage_index") or 0) == 9
        and int(active_before_restart.get("catalog_id") or 0) == catalog_id
    ):
        # A request to restart an earlier stage must also invalidate an active
        # catalog-wide album batch before any upstream results are rolled back.
        processor.stop()
        deadline = time.monotonic() + 15.0
        while processor.task and not processor.task.done() and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        if processor.task and not processor.task.done():
            processor.resume()
            raise HTTPException(504, "Активный этап 9 не остановился за 15 секунд. Повтори запуск позже.")

    if stage_index == 9:
        active = processor.current or {}
        if (
            processor.running
            and int(active.get("stage_index") or 0) == 9
            and int(active.get("catalog_id") or 0) == catalog_id
        ):
            # Album generation is catalog-wide and has no per-file pause
            # checkpoint. Cancel only the active stage-9 task; its durable
            # ArchiveGroupingState is reset to queued immediately below.
            processor.stop()
            deadline = time.monotonic() + 15.0
            while processor.task and not processor.task.done() and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            if processor.task and not processor.task.done():
                processor.resume()
                raise HTTPException(504, "Этап 9 не остановился за 15 секунд. Повтори запуск позже.")
        grouping_scopes = archive_grouping_catalog_scopes(db, catalog_id)
        scope_keys = []
        for grouping_scope in grouping_scopes:
            scope_key = archive_grouping_scope_key(grouping_scope)
            scope_keys.append(scope_key)
            state = db.get(ArchiveGroupingState, scope_key)
            if state is None:
                state = ArchiveGroupingState(scope_key=scope_key, catalog_id=grouping_scope)
                db.add(state)
            state.catalog_id = grouping_scope
            state.force_requested = True
            state.status = "queued"
            state.progress = 0
            state.error = "Перезапуск финального этапа ИИ-альбомов запрошен пользователем."
        db.commit()
        try:
            processor.start()
        except RuntimeError:
            logger.warning("Stage-9 album rebuild was queued but the processor loop is not bound yet.")
        return {
            "ok": True,
            "catalog_id": catalog_id,
            "stage_index": 9,
            "queued": len(scope_keys),
            "message": "Финальная генерация альбомов поставлена в очередь. Она начнётся только после повторной проверки готовности этапов 1–8.",
        }

    if stage_index == 8:
        face_worker.pause()
        face_deadline = time.monotonic() + 90.0
        while face_worker.current and time.monotonic() < face_deadline:
            await asyncio.sleep(0.1)
        if face_worker.current:
            face_worker.resume()
            raise HTTPException(
                504,
                "Face Worker не достиг безопасной границы за 90 секунд. Его обработка возобновлена; повтори запуск этапа позже.",
            )
        scope_filter = catalog_path_filter(db, catalog_id)
        latest_restart_jobs = (
            select(
                Job.file_id.label("file_id"),
                func.max(Job.id).label("job_id"),
            )
            .group_by(Job.file_id)
            .subquery()
        )
        completed_stage7_file_ids = (
            select(ProcessingStageRecord.file_id)
            .join(Job, ProcessingStageRecord.job_id == Job.id)
            .join(
                latest_restart_jobs,
                and_(
                    latest_restart_jobs.c.job_id == Job.id,
                    latest_restart_jobs.c.file_id == Job.file_id,
                ),
            )
            .where(
                Job.status == "completed",
                ProcessingStageRecord.stage_index == 7,
                ProcessingStageRecord.status.in_(("completed", "skipped")),
            )
        )
        media_rows = db.scalars(select(MediaFile).where(
            scope_filter, MediaFile.is_missing.is_(False), MediaFile.is_hidden.is_(False),
            MediaFile.media_type.in_(("image", "video")),
            MediaFile.id.in_(completed_stage7_file_ids),
        ).order_by(MediaFile.id.asc())).all()
        queued = 0
        media_ids = [int(media.id) for media in media_rows]
        for media in media_rows:
            latest_job_id = db.scalar(select(func.max(Job.id)).where(Job.file_id == media.id))
            media.status = "processing"
            media.stage = "face_detection"
            media.progress = 88
            if latest_job_id:
                _reset_face_stage_for_media(db, media, int(latest_job_id))
            queued += 1
        for grouping_scope in archive_grouping_catalog_scopes(db, catalog_id):
            scope_key = archive_grouping_scope_key(grouping_scope)
            album_state = db.get(ArchiveGroupingState, scope_key)
            if album_state is None:
                album_state = ArchiveGroupingState(scope_key=scope_key, catalog_id=grouping_scope)
                db.add(album_state)
            album_state.force_requested = True
            album_state.status = "queued"
            album_state.progress = 0
            album_state.error = "Этап 8 перезапущен; ИИ-альбомы будут пересчитаны после его завершения."
        db.commit()
        face_worker.resume()
        processor._last_archive_grouping_gate = None
        processor.start()
        return {"ok": True, "catalog_id": catalog_id, "stage_index": 8, "queued": queued,
                "message": f"Этап 8 (YuNet + AdaFace): в очередь повторного распознавания поставлено {queued} файлов. Профили и ручные подтверждения сохранены."}

    # Stages 1–7 invalidate stage 8 as a downstream product too. Pause the
    # unified Processor at the stage-8 file boundary before catalog rollback.
    face_worker.pause()
    face_deadline = time.monotonic() + 90.0
    while face_worker.current and time.monotonic() < face_deadline:
        await asyncio.sleep(0.1)
    if face_worker.current:
        face_worker.resume()
        raise HTTPException(
            504,
            "Этап 8 не достиг безопасной границы за 90 секунд. Конвейер возобновлён; повтори запуск позже.",
        )

    active = processor.current or {}
    active_job_id = int(active.get("job_id") or 0)
    active_catalog_matches = bool(active_job_id and int(active.get("catalog_id") or 0) == catalog_id)
    if active_catalog_matches:
        if stage_index > 7:
            raise HTTPException(409, "Этапы 8–9 выполняются общим Processing Worker. Дождись безопасной границы текущей операции и повтори запуск.")
        processor.pause()
        try:
            request = processor.request_restart_current_at_stage(
                stage_index,
                expected_job_id=active_job_id,
            )
        except RuntimeError as exc:
            face_worker.resume()
            processor.resume()
            raise HTTPException(409, str(exc)) from exc
        deadline = time.monotonic() + 90.0
        while time.monotonic() < deadline:
            if processor.reset_target_job_id is None and not (
                int((processor.current or {}).get("job_id") or 0) == active_job_id
            ):
                break
            await asyncio.sleep(0.1)
        else:
            face_worker.resume()
            processor.resume()
            raise HTTPException(
                504,
                "Текущая операция не достигла безопасной границы за 90 секунд. Анализ возобновлён; повтори запуск этапа позже.",
            )
    elif processor.running:
        processor.pause()
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            current = processor.current or {}
            if not current.get("job_id") or current.get("waiting_for_pause"):
                break
            await asyncio.sleep(0.1)
        else:
            face_worker.resume()
            processor.resume()
            raise HTTPException(504, "Не удалось безопасно приостановить очередь перед перезапуском этапа.")

    scope_filter = catalog_path_filter(db, catalog_id)
    media_rows = db.scalars(select(MediaFile).where(
        scope_filter, MediaFile.is_missing.is_(False)
    ).order_by(MediaFile.id.asc())).all()
    queued = 0
    left_at_stage_one = 0
    legacy_restarted_from_one = 0
    progress_by_stage = {1: 0, 2: 12, 3: 28, 4: 48, 5: 62, 6: 70, 7: 86}
    for media in media_rows:
        job = db.scalar(select(Job).where(Job.file_id == media.id).order_by(Job.id.desc()).limit(1))
        if job is not None and job.status == "processing":
            continue

        stage_records = []
        if job is not None:
            stage_records = db.scalars(select(ProcessingStageRecord).where(
                ProcessingStageRecord.job_id == job.id
            )).all()

        # A fresh queued file has not passed the earlier steps. Keep it at the
        # beginning; resuming it at stage 4 would silently skip metadata/OCR.
        if (job is not None and job.status == "queued" and not stage_records
                and job.stage == "queued" and media.status != "completed"):
            left_at_stage_one += 1
            continue

        if job is None:
            start_at = stage_index if media.status == "completed" else 1
            job = Job(file_id=media.id, status="queued",
                      stage=f"resume:{start_at}" if start_at > 1 else "queued")
            db.add(job)
            db.flush()
        else:
            # Older workers overwrote Job.stage with "error"/"retry_wait" and
            # never persisted per-stage evidence. For those failed legacy jobs,
            # restart from the beginning instead of skipping unrecorded OCR/metadata.
            resume_stage = 1 if job.status in {"error", "cancelled"} and not stage_records else stage_index
            if job.status == "queued" and not stage_records and job.stage != "queued":
                resume_stage = 1
            if resume_stage == 1 and stage_index > 1:
                legacy_restarted_from_one += 1
            job.status = "queued"
            job.stage = f"resume:{resume_stage}" if resume_stage > 1 else "queued"
            job.error = ""
            job.attempts = 0
            job.retry_after = None
            job.lease_until = None
            job.worker_id = ""
            job.heartbeat_at = datetime.utcnow()

        media.status = "queued"
        resume_stage = int(job.stage.split(":", 1)[1]) if str(job.stage).startswith("resume:") else 1
        media.stage = f"resume:{resume_stage}" if resume_stage > 1 else "queued"
        media.progress = progress_by_stage[resume_stage]
        media.error = ""

        # Roll back durable products of this stage and every descendant, while
        # retaining outputs from earlier completed stages.
        if resume_stage <= 1:
            media.source_metadata = "{}"
            media.taken_at = None
            media.date_source = "unknown"
            media.width = 0
            media.height = 0
            media.gps_lat = None
            media.gps_lon = None
            media.location_country = ""
            media.location_region = ""
            media.location_city = ""
            media.location_label = ""
            media.audio_title = ""
            media.audio_artist = ""
            media.audio_album = ""
            media.audio_genre = ""
            media.audio_year = ""
            media.audio_type = ""
            media.audio_metadata = "{}"
        if resume_stage <= 2:
            media.thumbnail = ""
        if resume_stage <= 3:
            media.transcript = ""
            media.ocr_text = ""
            media.audio_features = "{}"
            media.audio_bpm = None
            media.audio_key = ""
            media.audio_scale = ""
            media.audio_mood = ""
            media.audio_energy = 0.0
            media.audio_rms = 0.0
            media.audio_spectral_centroid = 0.0
            media.audio_sample_rate = 0
            media.audio_bitrate = 0
            media.audio_has_vocals = False
            db.query(MediaOCRBlock).filter(MediaOCRBlock.media_id == media.id).delete(synchronize_session=False)
            db.query(TranscriptSegment).filter(TranscriptSegment.media_id == media.id).delete(synchronize_session=False)
        if resume_stage <= 4:
            media.description = ""
            media.tags = "[]"
            media.objects = "[]"
            media.scene = ""
            media.semantic_note = ""
            media.ai_media_type = ""
            media.is_nsfw = False
            media.nsfw_category = "unknown"
            media.nsfw_nudenet_score = 0.0
            media.nsfw_llm_score = 0.0
            media.nsfw_final_score = 0.0
            media.analysis_quality = "complete"
            media.analysis_error = ""
            media.ai_raw_response = ""
            media.analysis_fingerprint = ""
            media.analyzed_at = None
        if resume_stage <= 6:
            media.visual_embedding_status = "pending"
        if resume_stage <= 5:
            db.query(MediaEvent).filter(
                MediaEvent.file_id == media.id,
                MediaEvent.event_id.in_(select(Event.id).where(Event.source != "manual")),
            ).delete(synchronize_session=False)
            db.query(GroupFile).filter(
                GroupFile.file_id == media.id,
                GroupFile.source != "manual",
            ).delete(synchronize_session=False)
        if resume_stage <= 6:
            try:
                processor.vectors.delete(int(media.id))
            except Exception:
                logger.warning("Could not clear stale vectors for file %s during stage restart.", media.id, exc_info=True)
        if resume_stage <= 7:
            try:
                processor.graph.delete_media(int(media.id))
            except Exception:
                logger.warning("Could not clear stale graph links for file %s during stage restart.", media.id, exc_info=True)

        # Keep records before the selected stage; delete records from the selected
        # stage onward so they are freshly written by the resumed worker.
        existing_indexes = set()
        for record in stage_records:
            existing_indexes.add(int(record.stage_index))
            if record.stage_index < resume_stage:
                if record.status in {"pending", "processing"}:
                    record.status = "unverified"
                    record.completed_at = None
                    record.message = "Предыдущий этап не перезапускался; сохранённый результат не проверен."
            else:
                db.delete(record)
        for previous_index in range(1, resume_stage):
            if previous_index not in existing_indexes:
                db.add(ProcessingStageRecord(
                    job_id=job.id, file_id=media.id, stage_index=previous_index,
                    stage_key="legacy_unverified", status="unverified",
                    message="Этап пропущен при продолжении; результат сохранён, но не проверен."
                ))
        if media.media_type in {"image", "video"}:
            _reset_face_stage_for_media(db, media, int(job.id))
        queued += 1

    if stage_index <= 7:
        grouping_state = db.get(ArchiveGroupingState, archive_grouping_scope_key(catalog_id))
        if grouping_state:
            grouping_state.force_requested = True

    db.commit()
    if stage_index <= 7:
        processor._last_archive_grouping_gate = None
    processing_scope.set_active_catalog_id(catalog_id)
    hash_worker.resume()
    hash_worker.wake()
    face_worker.resume()
    processor.resume()
    if queued:
        processor.start()
    return {
        "ok": True, "catalog_id": catalog_id, "stage_index": stage_index,
        "queued": queued, "left_at_stage_one": left_at_stage_one,
        "legacy_restarted_from_one": legacy_restarted_from_one,
        "message": (
            f"Повторно поставлено {queued} файлов. "
            f"Задачи без достоверной истории этапов ({legacy_restarted_from_one}) запущены с этапа 1; "
            f"остальные продолжаются с этапа {stage_index}/9. "
            f"Свежая очередь ({left_at_stage_one}) остаётся на этапе 1."
        )
    }

@router.get('/processing/catalogs')
def processing_catalogs(request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    """Per-catalog queue state for the processing dashboard."""
    active_catalog_id=processing_scope.get_active_catalog_id()
    ai_current=processor.current or {}
    hash_current=hash_worker.current or {}
    if ai_current.get('stage')=='waiting_for_resources' and ai_current.get('catalog_id') is None:
        ai_current={**ai_current,'catalog_id':active_catalog_id}
    ai_catalog_id=ai_current.get('catalog_id')
    hash_catalog_id=hash_current.get('catalog_id')
    current_catalog_id=ai_catalog_id if ai_catalog_id is not None else hash_catalog_id
    display_current=ai_current if ai_current.get('stage') else hash_current
    face_current=face_worker.current or {}
    if ai_current.get('stage')=='stage_8_wait' and face_current:
        display_current={**face_current,'catalog_id':ai_catalog_id or active_catalog_id}
    current_catalog=db.get(Catalog,int(current_catalog_id)) if current_catalog_id is not None else None
    if display_current and current_catalog:
        display_current={**display_current,'catalog_id':current_catalog.id,'catalog_name':current_catalog.name}
    output=[]
    latest_jobs=(
        select(func.max(Job.id).label("job_id"))
        .group_by(Job.file_id)
        .subquery()
    )
    catalogs=db.scalars(select(Catalog).order_by(Catalog.id.asc())).all()
    for catalog in catalogs:
        if actor.role!='owner' and _has_adult_marker(catalog.path,catalog.name):
            continue
        scope_filter=catalog_path_filter(db,catalog.id)
        media_total=int(db.scalar(select(func.count(MediaFile.id)).where(scope_filter,MediaFile.is_missing.is_(False))) or 0)
        hash_rows=(
            db.query(HashJob.status,func.count(HashJob.id))
            .join(MediaFile,HashJob.file_id==MediaFile.id)
            .filter(scope_filter,MediaFile.is_missing.is_(False))
            .group_by(HashJob.status)
            .all()
        )
        ai_rows=(
            db.query(Job.status,func.count(Job.id))
            .join(latest_jobs,Job.id==latest_jobs.c.job_id)
            .join(MediaFile,Job.file_id==MediaFile.id)
            .filter(scope_filter,MediaFile.is_missing.is_(False))
            .group_by(Job.status)
            .all()
        )
        hash_counts={str(status):int(count) for status,count in hash_rows}
        ai_counts=_normalize_job_status_counts({
            str(status):int(count) for status,count in ai_rows
        })
        is_selected=int(active_catalog_id or 0)==catalog.id
        ai_stage_name=str(ai_current.get('stage') or '')
        hash_stage_name=str(hash_current.get('stage') or '')
        ai_is_current=(
            int(ai_catalog_id or 0)==catalog.id
            and processor.running
            and not processor.paused
            and ai_stage_name not in {'stage_blocked','stage_retry_wait','catalog_completed'}
        )
        hash_is_current=(
            int(hash_catalog_id or 0)==catalog.id
            and bool(hash_current.get('path') or hash_current.get('file_id'))
            and hash_worker.running
            and not hash_worker.paused
        )
        is_current=ai_is_current or hash_is_current
        paused=bool(is_selected and (processor.paused or hash_worker.paused))
        current_item=(display_current if ai_is_current and display_current else ai_current) if ai_is_current else hash_current if hash_is_current else {}
        current_stage=current_item.get('stage') or ('hashing' if hash_is_current else '')

        stage_jobs=(
            db.query(Job,MediaFile)
            .join(latest_jobs,Job.id==latest_jobs.c.job_id)
            .join(MediaFile,Job.file_id==MediaFile.id)
            .filter(
                scope_filter,
                MediaFile.is_missing.is_(False),
                Job.status.in_(("queued","retry_wait","error","failed","processing"))
            )
            .all()
        )
        stage_candidates=[
            (_resume_stage_for_job(db,stage_job,stage_media),stage_job,stage_media)
            for stage_job,stage_media in stage_jobs
        ]
        blocked=[]
        blocked_name=''
        blocked_error=''
        blocked_job_id=None
        if stage_candidates:
            stage_index=min(item[0] for item in stage_candidates)
            blocked=[item for item in stage_candidates if item[0]==stage_index and item[1].status in {"error","failed"}]
            if blocked:
                blocked_name=blocked[0][2].name
                blocked_job_id=int(blocked[0][1].id)
                blocked_error=str(blocked[0][1].error or "Ошибка этапа")[:1200]
                stage_label=f"Этап {stage_index}/9 заблокирован ошибкой"
            else:
                stage_label=f"Этап {stage_index}/9: ожидает обработки"
        else:
            stage_index=1 if hash_counts.get('pending',0)>0 else 7
            stage_label='Подготовка файлов · хеширование' if stage_index==1 else 'Очередь завершена'

        if is_current:
            stage_index=int(current_item.get('stage_index') or (1 if hash_is_current else 2))
            stage_label=current_item.get('stage_label') or ('Хеширование' if hash_is_current else 'Ожидание AI-анализа')

        has_errors=bool(ai_counts.get('error',0) or hash_counts.get('failed',0))
        has_queue=bool(
            hash_counts.get('pending',0)
            or hash_counts.get('processing',0)
            or ai_counts.get('queued',0)
            or ai_counts.get('processing',0)
            or ai_counts.get('error',0)
            or hash_counts.get('failed',0)
        )
        # The lower catalog list is a queue, not a second representation of the
        # active file. A paused or blocked catalog belongs there; a running one does not.
        if paused:
            state='paused'
        elif has_errors:
            state='error'
        elif is_current:
            state='processing'
        elif has_queue:
            state='queued' if not is_selected else 'waiting'
        else:
            state='idle'
        output.append({
            'id':catalog.id,'name':catalog.name,'path':catalog.path,'enabled':bool(catalog.enabled),
            'total':media_total,'hash_pending':hash_counts.get('pending',0),'hash_processing':hash_counts.get('processing',0),
            'hash_done':hash_counts.get('done',0),'hash_failed':hash_counts.get('failed',0),
            'hash_cancelled':hash_counts.get('cancelled',0),'ai_queued':ai_counts.get('queued',0),
            'ai_processing':ai_counts.get('processing',0),'ai_completed':ai_counts.get('completed',0),
            'ai_error':ai_counts.get('error',0),'ai_cancelled':ai_counts.get('cancelled',0),
            'has_queue':has_queue,'has_errors':has_errors,'is_blocked':bool(blocked),
            'blocked_job_id':blocked_job_id,'blocked_file':blocked_name,'blocked_error':blocked_error,
            'state':state,'is_current':is_current,'is_ai_current':ai_is_current,
            'is_hash_current':hash_is_current,'is_selected':is_selected,'paused':paused,
            'current_file':current_item.get('name') or (Path(current_item.get('path')).name if current_item.get('path') else ''),
            'current_path':current_item.get('path') or '',
            'current_stage':current_stage,'stage_index':stage_index,'stage_total':9,'stage_label':stage_label,
            'stage_progress':int(current_item.get('progress') or 0) if is_current else 0,
            'ai_current_file':ai_current.get('name') if ai_is_current else '',
            'hash_current_file':Path(hash_current.get('path')).name if hash_is_current and hash_current.get('path') else '',
        })
    current_payload={k:v for k,v in display_current.items() if k not in {'resources'}}
    if current_payload:
        current_payload['stage_total']=8
    ai_current_payload={k:v for k,v in ai_current.items() if k not in {'resources'}}
    if ai_current_payload:
        ai_current_payload['stage_total']=8
    return {'items':output,'active_catalog_id':active_catalog_id,'current_catalog_id':current_catalog_id,
            'current':current_payload,
            'current_catalog':({'id':current_catalog.id,'name':current_catalog.name,'path':current_catalog.path} if current_catalog else None),
            'ai_current':ai_current_payload,
            'hash_current':{k:v for k,v in hash_current.items() if k not in {'resources'}},
            'paused':bool(processor.paused or hash_worker.paused)}


@router.post('/processing/catalogs/{catalog_id}/{action}')
def catalog_processing_action(catalog_id:int,action:str,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    catalog=db.get(Catalog,catalog_id)
    if not catalog:
        raise HTTPException(404,'Каталог не найден')
    if action not in {'start','pause','cancel'}:
        raise HTTPException(400,'Неизвестное действие каталога')
    if action=='start' and not catalog.enabled:
        raise HTTPException(409,'Каталог выключен. Сначала включи его в разделе «Каталоги».')
    scope_filter=catalog_path_filter(db,catalog_id)
    media_ids=select(MediaFile.id).where(scope_filter)
    cancelled_ai=0
    cancelled_hash=0
    requeued_ai=0
    requeued_hash=0

    if action=='start':
        for item in db.scalars(select(HashJob).join(MediaFile,HashJob.file_id==MediaFile.id).where(
            scope_filter,HashJob.status=='cancelled')).all():
            item.status='pending';item.error='';item.retry_after=None;item.lease_until=None;item.worker_id=''
            item.attempts=0;requeued_hash+=1
            media=db.get(MediaFile,item.file_id)
            if media: media.hash_status='pending';media.status='queued';media.stage='hashing';media.progress=0
        for item in db.scalars(select(Job).where(Job.file_id.in_(media_ids),Job.status=='cancelled')).all():
            item.status='queued';item.stage='queued';item.error='';item.retry_after=None;item.lease_until=None;item.worker_id=''
            item.attempts=0;requeued_ai+=1
            media=db.get(MediaFile,item.file_id)
            if media: media.status='queued';media.stage='queued';media.progress=0;media.error=''
        # A hash job cancelled while it was already reading the file may finish as
        # hash_status=done without ever creating an AI job. An explicit Start
        # re-creates that missing AI task rather than leaving the item stranded.
        for media in db.scalars(select(MediaFile).where(scope_filter,MediaFile.status=='cancelled',MediaFile.hash_status=='done')).all():
            existing=db.scalars(select(Job).where(Job.file_id==media.id)).all()
            if not existing:
                db.add(Job(file_id=media.id,status='queued',stage='queued'))
                media.status='queued';media.stage='queued';media.progress=0;media.error=''
                requeued_ai+=1
        db.commit()
        # Switching the scope makes the current workers yield the previous file
        # at their next safe checkpoint and pick work from this catalog.
        processing_scope.set_active_catalog_id(catalog_id)
        hash_worker.resume()
        processor.resume()
        hash_worker.wake()
        return {'ok':True,'action':action,'catalog_id':catalog_id,'requeued_ai':requeued_ai,
                'requeued_hash':requeued_hash,'message':'Каталог выбран. Текущая операция другого каталога безопасно вернётся в очередь.'}

    if action=='pause':
        processing_scope.set_active_catalog_id(catalog_id)
        processor.pause()
        hash_worker.pause()
        return {'ok':True,'action':action,'catalog_id':catalog_id,
                'message':'Пауза запрошена; текущий вызов модели завершится до безопасной точки.'}

    # Cancel waiting work, but never kill FFmpeg or a model call mid-write.
    # An already-running AI file may finish; all remaining files stay cancelled.
    for item in db.scalars(select(Job).where(Job.file_id.in_(media_ids),Job.status=='queued')).all():
        item.status='cancelled';item.stage='cancelled';item.error='Отменено пользователем'
        item.lease_until=None;item.worker_id='';cancelled_ai+=1
        media=db.get(MediaFile,item.file_id)
        if media and media.status!='completed':
            media.status='cancelled';media.stage='cancelled';media.progress=0;media.error=''
    active_hash_file_id=(hash_worker.current or {}).get('file_id')
    for item in db.scalars(select(HashJob).join(MediaFile,HashJob.file_id==MediaFile.id).where(
        scope_filter,HashJob.status.in_(['pending','failed']))).all():
        item.status='cancelled';item.error='Отменено пользователем';item.retry_after=None
        item.lease_until=None;item.worker_id='';cancelled_hash+=1
        media=db.get(MediaFile,item.file_id)
        if media and media.status!='completed':
            media.hash_status='cancelled';media.status='cancelled';media.stage='cancelled';media.progress=0;media.error=''
    if active_hash_file_id is not None:
        current_hash=db.scalar(select(HashJob).join(MediaFile,HashJob.file_id==MediaFile.id).where(
            HashJob.file_id==int(active_hash_file_id),scope_filter))
        if current_hash and current_hash.status=='processing':
            current_hash.queue_ai=False
            current_hash.status='cancelled'
            current_hash.error='Каталог отменён; активное хеширование завершится без постановки AI-задачи'
            current_media=db.get(MediaFile,current_hash.file_id)
            if current_media and current_media.status!='completed':
                current_media.status='cancelled';current_media.stage='cancelled';current_media.progress=0
    db.commit()
    # Cancelling a queued catalog must not steal the active worker scope from
    # a different catalog that is currently being processed.
    return {'ok':True,'action':action,'catalog_id':catalog_id,'cancelled_ai':cancelled_ai,
            'cancelled_hash':cancelled_hash,'current_file_finishes':bool(
                (processor.current or {}).get('catalog_id')==catalog_id or
                (hash_worker.current or {}).get('catalog_id')==catalog_id
            ),'message':'Ожидающие задачи каталога отменены. Уже выполняющийся файл завершится безопасно.'}


@router.post('/processing/{action}')
def processing(action:str):
    if action=='start':
        processing_scope.set_active_catalog_id(None)
        processor.resume()
        hash_worker.resume()
        hash_worker.wake()
    elif action=='pause':
        # Pause is reversible; both workers retain their current durable tasks.
        processor.pause()
        hash_worker.pause()
    elif action=='resume':
        hash_worker.resume()
        hash_worker.wake()
        processor.resume()
    elif action=='stop':
        # Stop cancels the current AI request and stops hashing at its next 4 MB chunk.
        # Both tasks are persisted for an explicit later resume.
        processor.stop()
        hash_worker.stop()
    else:
        raise HTTPException(400,'Неизвестное действие')
    return {"running":processor.running or hash_worker.status().get("running") or hash_worker.current is not None,
            "paused":processor.paused and hash_worker.paused,
            "ai_paused":processor.paused,"hash_paused":hash_worker.paused,
            "stop_requested":processor.stop_requested,"current":processor.current,
            "hash_current":hash_worker.current}

def _ollama_model_key(name: str) -> str:
    """Backward-compatible helper shared with the Ollama service normalizer."""
    return normalize_ollama_model_name(name)


def _ollama_has_model(models: list[dict], requested: str) -> bool:
    return any(
        ollama_model_matches(item.get('name') or item.get('model') or '', requested)
        for item in models if isinstance(item, dict)
    )


def _ollama_matching_model(models: list[dict], requested: str) -> str:
    for item in models:
        if not isinstance(item, dict):
            continue
        name = str(item.get('name') or item.get('model') or '').strip()
        if name and ollama_model_matches(name, requested):
            return name
    return requested


@router.get('/models')
async def models():
    service=OllamaService()
    try:
        installed=await service.models()
        return {"models":installed,"connected":True,"source":getattr(service,'models_source','/api/tags'),
                "warning":getattr(service,'models_warning',''),"url":service.base}
    except Exception as exc:
        friendly = ollama_error_message(exc)
        logger.exception("Ollama model discovery failed: base_url=%s error=%s",service.base,friendly)
        return {"models":[],"connected":False,"error":friendly,"source":"/api/tags","url":service.base}


@router.get('/models/running')
async def running_models():
    try:
        models=await OllamaService().running_models()
        return {"models":models,"connected":True}
    except Exception as exc:
        friendly=ollama_error_message(exc)
        logger.exception("Ollama running-model query failed: error=%s",friendly)
        return {"models":[],"connected":False,"error":friendly}


@router.post('/models/pull')
async def pull_model(payload:dict):
    from app.services.realtime import hub

    name=str(payload.get('name','')).strip()
    if not re.fullmatch(r'[A-Za-z0-9._:/-]{1,120}',name):
        raise HTTPException(400,'Некорректное имя модели')

    service=OllamaService()
    latest={'status':'starting','completed':0,'total':0,'model':name}
    last_publish=0.0

    await hub.publish({'type':'model.pull.progress',**latest})

    async def on_progress(event:dict):
        nonlocal last_publish
        latest.update({
            key:event[key] for key in ('status','completed','total','digest')
            if key in event
        })
        now=time.monotonic()
        terminal=latest.get('status')=='success'
        if terminal or now-last_publish>=1.5:
            await hub.publish({'type':'model.pull.progress',**latest})
            last_publish=now

    try:
        result=await service.pull(name,on_progress=on_progress)
        installed_name=result.get('installed_name') or name
        final_status=result.get('status') or 'success'
        latest.update({
            'status':final_status,
            'installed_name':installed_name,
            'completed':latest.get('total') or latest.get('completed',0),
        })
        await hub.publish({'type':'model.pull.completed',**latest})
        return {
            'ok':True,
            'name':name,
            'installed_name':installed_name,
            'status':final_status,
            'already_installed':bool(result.get('already_installed')),
        }
    except Exception as exc:
        friendly_error=ollama_error_message(exc)
        logger.exception(
            'Ollama model pull failed: model=%s base_url=%s error=%s',
            name,service.base,friendly_error,
        )
        latest.update({'status':'error','error':friendly_error})
        await hub.publish({'type':'model.pull.failed',**latest})
        raise HTTPException(502,f'Не удалось скачать модель {name}: {friendly_error}') from exc


@router.post('/models/unload')
async def unload_model(payload:dict):
    name=str(payload.get('name','')).strip()
    try: return await OllamaService().unload(name)
    except Exception as exc: raise HTTPException(502,f'Не удалось выгрузить модель: {exc}')

@router.get('/model-config')
def get_model_config():
    pending = pending_config_snapshot()
    result = public_config(overrides=pending)
    result['analysis_config_guard'] = runtime_guard_status((processor.current or {}).get('stage'))
    return result


def _sync_generated_semantic_group_fill(enabled: bool) -> None:
    """Apply the global auto-fill switch to AI-created groups; per-group edits remain authoritative afterwards."""
    with SessionLocal() as db:
        groups = db.scalars(select(Group).where(Group.kind == 'semantic', Group.is_auto_generated.is_(True))).all()
        for group in groups:
            group.auto_enabled = bool(enabled)
        db.commit()


@router.post('/model-config')
def set_model_config(payload:dict, request:Request, actor:User=Depends(require_admin), db:Session=Depends(get_db)):
    pending_before = pending_config_snapshot()
    previous_auto_fill = bool(pending_before.get('auto_fill_groups', settings.auto_fill_groups))
    previous_siglip_runtime = (
        bool(settings.enable_siglip),
        str(settings.siglip_model),
        str(settings.siglip_device),
        str(settings.compute_device_mode),
    )
    bool_keys={"enable_ocr","enable_face_detection","auto_grouping","monitor_folders","auto_discover_folders","auto_ai_analysis","auto_create_groups","auto_fill_groups","auto_classify_adult","adult_shield_enabled","adult_password_required","low_resource_mode","full_scan_include_removable","enable_scene_detection","enable_perceptual_hash","enable_nudenet","enable_siglip","pause_heavy_on_pressure","enable_ollama_nsfw_review","nsfw_ollama_full_check","enable_reverse_geocoding","vision_thinking","assistant_thinking","grouping_thinking","block_analysis_on_stage_errors"}
    int_ranges={"vision_image_size":(256,2048),"video_frame_interval":(1,120),"video_max_frames":(1,120),"discovery_throttle_ms":(0,2000),"resource_cpu_limit":(40,99),"resource_memory_limit":(50,99),"resource_gpu_free_mb":(256,12000),"nsfw_score_threshold":(0,100),"adult_unlock_minutes":(1,1440),"hidden_album_unlock_minutes":(1,1440)}
    float_ranges={"adult_classification_threshold":(0.5,0.999),"monitor_debounce_seconds":(0.5,30.0),"scene_detection_threshold":(5.0,80.0),"scene_min_seconds":(0.2,30.0),"nudenet_threshold":(0.5,0.99)}
    string_keys={"vision_model","text_model","chat_model","embedding_model","whisper_model","siglip_model","siglip_device","compute_device_mode","ocr_profile","ollama_keep_alive","adult_visibility_mode","adult_unlock_mode","adult_settings_auth_mode","hidden_album_unlock_mode"}
    owner_only={'auto_classify_adult','adult_classification_threshold','adult_shield_enabled','adult_password_required','adult_visibility_mode','adult_unlock_mode','adult_unlock_minutes','adult_settings_auth_mode','hidden_album_unlock_mode','hidden_album_unlock_minutes','enable_nudenet','nudenet_threshold','nsfw_score_threshold','enable_ollama_nsfw_review','nsfw_ollama_full_check','enable_reverse_geocoding'}

    # Validate against the user's desired state (runtime + already queued edits),
    # not only the currently active runtime settings.
    desired = dict(pending_before)
    updates = {}
    for key,value in payload.items():
        if key not in POLICY_KEYS|MODEL_KEYS or key=='workload_preset':
            continue
        if key in owner_only and actor.role!='owner':
            raise HTTPException(403,'Настройки приватности 18+ доступны только владельцу.')
        if key=='adult_password_required' and bool(value) and not settings.adult_vault_password_hash:
            raise HTTPException(409,'Сначала установи пароль хранилища 18+ в разделе защиты.')
        if key=='adult_unlock_mode' and str(value)=='per_media' and not getattr(settings,'adult_pin_hash',''):
            raise HTTPException(409,'Сначала установи PIN-код 18+, затем включай режим «Для каждого медиа отдельно».')
        if key in bool_keys:
            normalized = bool(value)
        elif key in int_ranges:
            low,high=int_ranges[key]
            normalized=max(low,min(high,int(value)))
        elif key in float_ranges:
            low,high=float_ranges[key]
            normalized=max(low,min(high,float(value)))
        elif key in string_keys and isinstance(value,str) and value.strip():
            normalized=value.strip()[:160]
            if key=='compute_device_mode' and normalized not in {'auto','cpu','gpu','balanced'}:
                raise HTTPException(400,'Неизвестный режим вычислений.')
            if key=='hidden_album_unlock_mode' and normalized not in {'page','timed'}:
                raise HTTPException(400,'Неизвестный режим разблокировки скрытого альбома.')
            if key=='ocr_profile' and normalized not in {'auto','fast','balanced','maximum'}:
                raise HTTPException(400,'Неизвестный профиль OCR.')
            if key=='ollama_keep_alive' and normalized not in {'0','10s','15s','30s','1m','2m','5m','15m'}:
                raise HTTPException(400,'Неизвестный интервал удержания модели Ollama.')
            if key=='adult_visibility_mode' and normalized not in {'show','hidden_only','hide_everywhere'}:
                raise HTTPException(400,'Неизвестный режим отображения 18+.')
            if key=='adult_unlock_mode' and normalized not in {'session','per_media'}:
                raise HTTPException(400,'Неизвестный режим разблокировки 18+.')
            if key=='adult_settings_auth_mode' and normalized not in {'pin','owner_password'}:
                raise HTTPException(400,'Неизвестный способ подтверждения настроек 18+.')
            if key=='adult_settings_auth_mode' and normalized=='pin' and not getattr(settings,'adult_pin_hash',''):
                raise HTTPException(409,'Сначала установи PIN 18+.')
            if key=='adult_unlock_mode' and normalized=='per_media' and not (getattr(settings,'adult_pin_hash','') or settings.adult_vault_password_hash):
                raise HTTPException(409,'Для режима «каждое медиа отдельно» сначала установи PIN 18+ или пароль хранилища.')
        else:
            continue
        desired[key] = normalized
        updates[key] = normalized

    # Legacy UI compatibility: automatic group filling remains the source of truth.
    if 'auto_fill_groups' in updates or 'auto_grouping' in updates:
        alias = bool(desired.get('auto_fill_groups', settings.auto_fill_groups))
        updates['auto_grouping'] = alias
        desired['auto_grouping'] = alias

    adult_setting_keys = {
        'adult_shield_enabled','adult_password_required','adult_visibility_mode',
        'adult_unlock_mode','adult_unlock_minutes','adult_settings_auth_mode',
        'auto_classify_adult','adult_classification_threshold','nsfw_score_threshold',
        'enable_nudenet','nudenet_threshold','enable_ollama_nsfw_review','nsfw_ollama_full_check',
    }
    if actor.role == 'owner' and adult_setting_keys.intersection(updates):
        sid = _current_session(request)
        verified = bool(sid and db.scalar(select(AdultSettingsUnlock.id).where(
            AdultSettingsUnlock.session_id == sid,
            AdultSettingsUnlock.user_id == actor.id,
            AdultSettingsUnlock.expires_at > datetime.utcnow(),
        )))
        if not verified:
            raise HTTPException(428, 'Подтверди PIN 18+ или пароль владельца перед изменением настроек защиты.')

    try:
        stage8_active = bool(face_worker.status().get('stage8_active'))
    except Exception:
        stage8_active = False
    analysis_busy = bool(processor.running or (processor.task and not processor.task.done()) or stage8_active)
    deferred_keys = {key for key in updates if analysis_busy and key in ANALYSIS_RUNTIME_KEYS}
    pending = stage_runtime_config_changes(updates, deferred_keys)

    # Persist the desired state immediately, while runtime workers continue using
    # their stable settings until the safe checkpoint publishes the staged diff.
    save_config(overrides=pending)
    if "enable_face_detection" in updates:
        from app.services.face_recognition_settings import save_face_recognition_settings
        save_face_recognition_settings({"enabled": bool(pending.get("enable_face_detection", settings.enable_face_detection))})
    current_siglip_runtime = (
        bool(settings.enable_siglip),
        str(settings.siglip_model),
        str(settings.siglip_device),
        str(settings.compute_device_mode),
    )
    if current_siglip_runtime != previous_siglip_runtime:
        try:
            from app.services.siglip import siglip_encoder
            siglip_encoder.unload()
        except Exception:
            logger.warning("Could not refresh SigLIP resources after settings change", exc_info=True)
    effective_auto_fill = bool(pending.get('auto_fill_groups', settings.auto_fill_groups))
    if previous_auto_fill != effective_auto_fill and 'auto_fill_groups' not in pending:
        _sync_generated_semantic_group_fill(effective_auto_fill)
    watcher.refresh()
    if settings.auto_ai_analysis:
        processor.start()
    _publish_settings_updated(updates.keys(), source='model_config')
    result = public_config(overrides=pending)
    result['analysis_config_guard'] = runtime_guard_status((processor.current or {}).get('stage'))
    return result


@router.post('/workload-preset', dependencies=[Depends(require_admin)])
def set_workload_preset(payload:dict):
    name=str(payload.get('name') or '')
    if name not in PRESETS:
        raise HTTPException(400,f'Неизвестный пресет: {name}')
    pending_before = pending_config_snapshot()
    previous_auto_fill = bool(pending_before.get('auto_fill_groups', settings.auto_fill_groups))
    previous_siglip_runtime = (
        bool(settings.enable_siglip),
        str(settings.siglip_model),
        str(settings.siglip_device),
        str(settings.compute_device_mode),
    )
    updates = {'workload_preset': name, **PRESETS[name]}
    if 'auto_fill_groups' in updates:
        updates['auto_grouping'] = bool(updates['auto_fill_groups'])
    try:
        stage8_active = bool(face_worker.status().get('stage8_active'))
    except Exception:
        stage8_active = False
    analysis_busy = bool(processor.running or (processor.task and not processor.task.done()) or stage8_active)
    deferred_keys = {key for key in updates if analysis_busy and key in ANALYSIS_RUNTIME_KEYS}
    pending = stage_runtime_config_changes(updates, deferred_keys)
    save_config(overrides=pending)
    if "enable_face_detection" in updates:
        from app.services.face_recognition_settings import save_face_recognition_settings
        save_face_recognition_settings({"enabled": bool(pending.get("enable_face_detection", settings.enable_face_detection))})
    current_siglip_runtime = (
        bool(settings.enable_siglip),
        str(settings.siglip_model),
        str(settings.siglip_device),
        str(settings.compute_device_mode),
    )
    if current_siglip_runtime != previous_siglip_runtime:
        try:
            from app.services.siglip import siglip_encoder
            siglip_encoder.unload()
        except Exception:
            logger.warning("Could not refresh SigLIP resources after workload preset change", exc_info=True)
    effective_auto_fill = bool(pending.get('auto_fill_groups', settings.auto_fill_groups))
    if previous_auto_fill != effective_auto_fill and 'auto_fill_groups' not in pending:
        _sync_generated_semantic_group_fill(effective_auto_fill)
    watcher.refresh()
    if settings.auto_ai_analysis:
        processor.start()
    _publish_settings_updated(updates.keys(), source='workload_preset')
    result = public_config(overrides=pending)
    result['analysis_config_guard'] = runtime_guard_status((processor.current or {}).get('stage'))
    return result


@router.get('/adult/status')
def adult_status(request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    sid=_current_session(request)
    unlocked=bool(sid and db.scalar(select(AdultUnlock.id).where(AdultUnlock.user_id==actor.id,AdultUnlock.session_id==sid,AdultUnlock.expires_at>datetime.utcnow())))
    return {"can_view_adult":bool(actor.role=='owner' or actor.can_view_adult),"shield_enabled":bool(settings.adult_shield_enabled),
            "unlocked":unlocked or not (settings.adult_shield_enabled or settings.adult_password_required or getattr(settings,"adult_pin_hash","")),"password_required":bool(settings.adult_password_required),
            "password_set":bool(settings.adult_vault_password_hash),"pin_set":bool(getattr(settings,"adult_pin_hash","")),
            "unlock_mode":str(getattr(settings,"adult_unlock_mode","session") or "session"),
            "unlock_minutes":max(1,min(1440,int(getattr(settings,"adult_unlock_minutes",20) or 20))),
            "visibility_mode":str(getattr(settings,"adult_visibility_mode","show") or "show"),
            "settings_auth_mode":str(getattr(settings,"adult_settings_auth_mode","owner_password") or "owner_password"),
            "settings_verified":bool(sid and db.scalar(select(AdultSettingsUnlock.id).where(
                AdultSettingsUnlock.session_id==sid,AdultSettingsUnlock.user_id==actor.id,
                AdultSettingsUnlock.expires_at>datetime.utcnow()))),
            "classification_enabled":bool(settings.auto_classify_adult),
            "classification_threshold":float(settings.adult_classification_threshold)}


@router.post('/adult/unlock')
def adult_unlock(payload:dict,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    if actor.role!='owner' and not actor.can_view_adult:
        raise HTTPException(403,'Для этого аккаунта владелец не разрешил просмотр 18+ материалов.')
    if str(getattr(settings,"adult_unlock_mode","session") or "session") == "per_media":
        raise HTTPException(400,"В режиме «каждое медиа отдельно» открой конкретную плашку 18+.")
    pin_hash=str(getattr(settings,"adult_pin_hash","") or "")
    vault_hash=str(getattr(settings,"adult_vault_password_hash","") or "")
    if pin_hash:
        supplied=str(payload.get("pin") or payload.get("password") or "")
        _verify_unlock_password(db,f'adult:{actor.id}',pin_hash,supplied,'Неверный PIN-код 18+.')
    elif settings.adult_password_required:
        supplied=str(payload.get("password") or "")
        _verify_unlock_password(db,f'adult:{actor.id}',vault_hash,supplied,'Неверный пароль хранилища 18+.')
    else:
        # Without a dedicated PIN, only the owner account password may change the global visibility toggle.
        if actor.role!="owner":
            raise HTTPException(403,"Без PIN-кода открыть 18+ может только владелец.")
        supplied=str(payload.get("owner_password") or payload.get("password") or "")
        try:
            password_hasher.verify(actor.password_hash,supplied)
        except Exception:
            raise HTTPException(401,"Подтверди действие паролем аккаунта владельца.")
    sid=_current_session(request)
    if not sid: raise HTTPException(401,'Не удалось определить текущую сессию.')
    from datetime import timedelta
    item=db.scalar(select(AdultUnlock).where(AdultUnlock.session_id==sid))
    expires=datetime.utcnow()+timedelta(minutes=max(1,min(1440,int(getattr(settings,"adult_unlock_minutes",20) or 20))))
    if item: item.user_id=actor.id; item.expires_at=expires
    else: db.add(AdultUnlock(user_id=actor.id,session_id=sid,expires_at=expires))
    db.commit()
    _publish_adult_access_changed(actor, True)
    return {"ok":True,"unlocked":True,"expires_at":expires.isoformat(),"message":f"Защита 18+ временно снята для этой сессии на {max(1,min(1440,int(getattr(settings,'adult_unlock_minutes',20) or 20)))} мин."}


@router.post('/adult/media/{file_id}/unlock')
def adult_media_unlock(file_id:int,payload:dict,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    """Unlock one adult item in per-media mode; original bytes remain server-protected."""
    if actor.role!='owner' and not actor.can_view_adult:
        raise HTTPException(403,'Для этого аккаунта нет разрешения на просмотр 18+.')
    media=db.get(MediaFile,file_id)
    if not media or media.is_missing:
        raise HTTPException(404,'Медиа не найдено.')
    sid=_current_session(request)
    if not sid:
        raise HTTPException(401,'Не удалось определить текущую сессию.')
    pin_hash=str(getattr(settings,"adult_pin_hash","") or "")
    vault_hash=str(getattr(settings,"adult_vault_password_hash","") or "")
    if pin_hash:
        supplied=str(payload.get("pin") or payload.get("password") or "")
        _verify_unlock_password(db,f'adult-media:{actor.id}:{file_id}',pin_hash,supplied,'Неверный PIN-код 18+.')
    elif settings.adult_password_required:
        supplied=str(payload.get("password") or "")
        _verify_unlock_password(db,f'adult-media:{actor.id}:{file_id}',vault_hash,supplied,'Неверный пароль хранилища 18+.')
    else:
        if actor.role!="owner":
            raise HTTPException(403,"Без PIN-кода открыть это медиа может только владелец.")
        try:
            password_hasher.verify(actor.password_hash,str(payload.get("owner_password") or payload.get("password") or ""))
        except Exception:
            raise HTTPException(401,"Подтверди действие паролем аккаунта владельца.")
    from datetime import timedelta
    expires=datetime.utcnow()+timedelta(days=30)
    item=db.scalar(select(AdultMediaUnlock).where(AdultMediaUnlock.media_id==file_id,AdultMediaUnlock.session_id==sid))
    if item:
        item.user_id=actor.id;item.expires_at=expires
    else:
        db.add(AdultMediaUnlock(media_id=file_id,user_id=actor.id,session_id=sid,expires_at=expires))
    db.commit()
    return {"ok":True,"media_id":file_id,"expires_at":expires.isoformat()}


@router.post('/adult/lock')
def adult_lock(request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    sid=_current_session(request)
    if sid:
        db.query(AdultUnlock).filter(AdultUnlock.user_id==actor.id,AdultUnlock.session_id==sid).delete(synchronize_session=False)
        db.query(GroupUnlock).filter(GroupUnlock.user_id==actor.id,GroupUnlock.session_id==sid).delete(synchronize_session=False)
        db.query(AdultMediaUnlock).filter(AdultMediaUnlock.user_id==actor.id,AdultMediaUnlock.session_id==sid).delete(synchronize_session=False)
        db.commit()
    _publish_adult_access_changed(actor, False)
    return {"ok":True,"locked":True}


@router.post('/adult/password', dependencies=[Depends(require_admin)])
def set_adult_password(payload:dict,request:Request,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    if actor.role!='owner': raise HTTPException(403,'Установить главный пароль 18+ может только владелец.')
    sid=_current_session(request)
    verified=bool(sid and db.scalar(select(AdultSettingsUnlock.id).where(
        AdultSettingsUnlock.session_id==sid,AdultSettingsUnlock.user_id==actor.id,
        AdultSettingsUnlock.expires_at>datetime.utcnow())))
    if not verified: raise HTTPException(428,'Сначала подтверди изменение настроек PIN-кодом или паролем владельца.')
    password=str(payload.get('password') or '')
    if len(password)<12 or len(password)>256: raise HTTPException(400,'Пароль должен содержать от 12 до 256 символов.')
    settings.adult_vault_password_hash=password_hasher.hash(password)
    settings.adult_password_required=True
    db.query(AdultUnlock).delete(synchronize_session=False)
    db.query(AdultMediaUnlock).delete(synchronize_session=False)
    db.query(AdultSettingsUnlock).delete(synchronize_session=False)
    db.commit()
    save_config()
    return {"ok":True,"password_set":True,"password_required":True}


@router.post('/adult/settings/verify')
def verify_adult_settings(payload:dict,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    if actor.role!='owner':
        raise HTTPException(403,'Настройки защиты 18+ доступны только владельцу.')
    sid=_current_session(request)
    if not sid:
        raise HTTPException(401,'Не удалось определить текущую сессию.')
    supplied=str(payload.get("credential") or "")
    mode=str(getattr(settings,"adult_settings_auth_mode","owner_password") or "owner_password")
    try:
        if mode=="pin":
            stored=getattr(settings,"adult_pin_hash","")
            if not stored:
                raise HTTPException(409,'PIN 18+ ещё не установлен.')
            password_hasher.verify(stored,supplied)
        else:
            password_hasher.verify(actor.password_hash,supplied)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(401,'Неверный PIN или пароль владельца.')
    from datetime import timedelta
    item=db.scalar(select(AdultSettingsUnlock).where(AdultSettingsUnlock.session_id==sid))
    expires=datetime.utcnow()+timedelta(minutes=10)
    if item:
        item.user_id=actor.id;item.expires_at=expires
    else:
        db.add(AdultSettingsUnlock(session_id=sid,user_id=actor.id,expires_at=expires))
    db.commit()
    return {"ok":True,"verified":True,"expires_at":expires.isoformat()}


@router.post('/adult/pin', dependencies=[Depends(require_admin)])
def set_adult_pin(payload:dict,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    if actor.role!='owner':
        raise HTTPException(403,'Настроить PIN 18+ может только владелец.')
    current=str(payload.get("owner_password") or "")
    try:
        password_hasher.verify(actor.password_hash,current)
    except Exception:
        raise HTTPException(401,'Неверный пароль аккаунта владельца.')
    raw_pin=str(payload.get("pin") or "").strip()
    try:
        import unicodedata
        pin="".join(str(unicodedata.decimal(char)) for char in raw_pin)
    except (TypeError, ValueError):
        pin=""
    if not re.fullmatch(r"[0-9]{4,12}", pin):
        raise HTTPException(400,'PIN должен содержать от 4 до 12 цифр (только цифры, без пробелов).')
    settings.adult_pin_hash=password_hasher.hash(pin)
    db.query(AdultUnlock).delete(synchronize_session=False)
    db.query(AdultMediaUnlock).delete(synchronize_session=False)
    db.query(AdultSettingsUnlock).delete(synchronize_session=False)
    db.commit()
    save_config()
    return {"ok":True,"pin_set":True}


@router.delete('/adult/password', dependencies=[Depends(require_admin)])
def clear_adult_password(request:Request,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    if actor.role!='owner': raise HTTPException(403,'Снять главный пароль 18+ может только владелец.')
    sid=_current_session(request)
    verified=bool(sid and db.scalar(select(AdultSettingsUnlock.id).where(
        AdultSettingsUnlock.session_id==sid,AdultSettingsUnlock.user_id==actor.id,
        AdultSettingsUnlock.expires_at>datetime.utcnow())))
    if not verified: raise HTTPException(428,'Сначала подтверди изменение настроек PIN-кодом или паролем владельца.')
    settings.adult_vault_password_hash=''
    settings.adult_password_required=False
    db.query(AdultUnlock).delete(synchronize_session=False)
    db.query(AdultMediaUnlock).delete(synchronize_session=False)
    db.query(AdultSettingsUnlock).delete(synchronize_session=False)
    db.commit()
    save_config()
    return {"ok":True,"password_set":False,"password_required":False}


@router.get('/discovery/status')
def discovery_status():
    return discovery.status()


@router.post('/discovery/start', dependencies=[Depends(require_admin)])
def start_discovery(payload:dict|None=None):
    roots=(payload or {}).get('roots')
    try: return discovery.start(roots if isinstance(roots,list) and roots else None)
    except (RuntimeError,ValueError) as exc: raise HTTPException(400,str(exc))


@router.post('/discovery/pause', dependencies=[Depends(require_admin)])
def pause_discovery(): return discovery.pause()


@router.post('/discovery/resume', dependencies=[Depends(require_admin)])
def resume_discovery(): return discovery.resume()


@router.post('/discovery/stop', dependencies=[Depends(require_admin)])
def stop_discovery(): return discovery.stop()


@router.post('/analysis/queue-pending', dependencies=[Depends(require_admin)])
def queue_pending_analysis(db:Session=Depends(get_db)):
    rows=db.scalars(select(MediaFile).where(MediaFile.is_missing.is_(False),MediaFile.status.in_(['pending','error']))).all()
    queued=0
    hashing=0
    for media in rows:
        active=db.scalar(select(Job.id).where(Job.file_id==media.id,Job.status.in_(['queued','processing'])).limit(1))
        if active: continue
        if not media.sha256:
            hash_worker.enqueue(db, media, queue_ai=True)
            media.status='pending'; media.stage='hashing'; media.progress=0; media.error=''
            hashing+=1
        else:
            db.add(Job(file_id=media.id,status='queued',stage='queued'))
            media.status='queued'; media.stage='queued'; media.progress=0; media.error=''; media.analysis_fingerprint=''
            queued+=1
    db.commit()
    if queued: processor.start()
    if hashing: hash_worker.wake()
    return {"queued":queued,"hashing":hashing,"message":f"AI: {queued}; сначала хеширование: {hashing}"}

@router.get('/graph')
def graph(actor:User=Depends(require_user),db:Session=Depends(get_db)):
    # Keep the compatibility endpoint lightweight. The interactive page uses
    # /graph/hierarchy and fetches only the branch the user expands.
    store=processor.graph.overview()
    media_count=int(db.scalar(select(func.count(MediaFile.id)).where(
        MediaFile.status=='completed',
        MediaFile.is_missing.is_(False),
        MediaFile.is_adult.is_(False),
        MediaFile.is_hidden.is_(False),
    )) or 0)
    return {
        "available":store.get("available",False),
        "hierarchical":True,
        "endpoint":"/api/graph/hierarchy",
        "nodes":[],
        "edges":[],
        "media_nodes":media_count,
        "ai_groups":store.get("ai_cluster_nodes",0),
        "truncated":False,
    }


@router.get('/search/visual')
async def visual_search(q:str=Query(min_length=2),request:Request=None,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    async def fallback(reason: str):
        logger.warning("SigLIP visual search unavailable; using local hybrid search: %s", reason)
        return await search(q=q, request=request, actor=actor, db=db)

    if not settings.enable_siglip:
        reason = "SigLIP отключён в настройках."
    else:
        reason = ""
        try:
            from app.services.siglip import siglip_encoder
            vector=await asyncio.to_thread(siglip_encoder.text_vector,q.strip())
            points=processor.vectors.search_visual(vector,limit=100)
            ids=[int(p.id) for p in points if str(p.id).isdigit()]
            if not ids:
                return {'items':[],'query':q,'visual_enabled':True,'visual_fallback':False,'count':0,'scores':{}}
            rows=db.scalars(select(MediaFile).where(MediaFile.id.in_(ids),MediaFile.is_missing.is_(False))).all()
            scores={int(p.id):float(getattr(p,'score',0) or 0) for p in points}
            session_id=_current_session(request)
            visible=[row for row in rows if media_adult_state(db,row,actor,session_id)!='forbidden']
            visible.sort(key=lambda row:scores.get(row.id,0),reverse=True)
            return {'items':[media_dict(row,media_adult_state(db,row,actor,session_id)) for row in visible[:100]],
                    'query':q,'visual_enabled':True,'visual_fallback':False,'count':len(visible),
                    'scores':{str(row.id):round(scores.get(row.id,0),4) for row in visible[:100]}}
        except Exception as exc:
            reason = str(exc) or type(exc).__name__

    try:
        result = await fallback(reason)
        items = result.get('items', []) if isinstance(result, dict) else []
        return {
            'items': items,
            'query': q,
            'visual_enabled': False,
            'visual_fallback': True,
            'fallback_mode': 'hybrid_text_vector',
            'fallback_reason': reason[:500],
            'message': 'SigLIP недоступен. Показаны результаты обычного текстового и векторного поиска.',
            'count': len(items),
            'semantic_enabled': bool(result.get('semantic_enabled', False)) if isinstance(result, dict) else False,
            'fts_enabled': bool(result.get('fts_enabled', False)) if isinstance(result, dict) else False,
        }
    except Exception as fallback_exc:
        logger.exception("Both SigLIP and hybrid fallback failed for visual query %r", q)
        raise HTTPException(
            503,
            'SigLIP недоступен, а резервный поиск не смог выполнить запрос: '
            + (str(fallback_exc) or type(fallback_exc).__name__)[:500],
        ) from fallback_exc


@router.get('/search')
async def search(q:str=Query(min_length=2),kind:str='all',year:int|None=None,group_id:int|None=None,
                 request:Request=None,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    search_config = load_database_settings()
    search_mode = search_config["search_mode"]
    source_weights = search_config["weights"]
    score_threshold = float(search_config["score_threshold"])
    term=q.strip()
    if len(term)<2:
        raise HTTPException(400,'Запрос должен содержать минимум два символа')
    folded=term.casefold()
    stmt=select(MediaFile).where(MediaFile.is_missing.is_(False),MediaFile.is_hidden.is_(False))
    inferred_video=any(token in folded for token in ('видео','видеозапись','ролик'))
    if kind in ('image','video'):
        stmt=stmt.where(MediaFile.media_type==kind)
    elif inferred_video:
        stmt=stmt.where(MediaFile.media_type=='video')
    if year:
        stmt=stmt.where(func.strftime('%Y',func.coalesce(MediaFile.taken_at,func.datetime(MediaFile.mtime,'unixepoch'),MediaFile.created_at))==str(year))
    if group_id:
        stmt=stmt.where(MediaFile.id.in_(select(GroupFile.file_id).where(GroupFile.group_id==group_id)))

    # Resolve entities against the user's own library, not a hard-coded dictionary.
    people=db.scalars(select(FaceProfile).where(FaceProfile.name!='')).all()
    matched_people=[p for p in people if re.search(r'(?<![\w])'+re.escape(p.name.casefold())+r'(?![\w])',folded)]
    group_rows=db.scalars(select(Group)).all()
    matched_groups=[g for g in group_rows if g.name and g.name.casefold() in folded]
    catalogs=db.scalars(select(Catalog).where(Catalog.enabled.is_(True))).all()
    matched_catalogs=[c for c in catalogs if c.name and c.name.casefold() in folded]
    known_locations=set()
    for column in (MediaFile.location_country,MediaFile.location_region,MediaFile.location_city,MediaFile.location_label):
        try:
            known_locations.update(str(value[0]).strip() for value in db.query(column).filter(column!='').distinct().all() if value[0])
        except Exception:
            pass
    def _russian_stem(token:str)->str:
        token=token.casefold().replace('ё','е')
        for suffix in ('иями','ями','ами','его','ого','ему','ому','ыми','ими','иях','ьям',
                       'ая','яя','ое','ее','ый','ий','ой','ые','ие','ых','их','ую','юю',
                       'ам','ям','ах','ях','ом','ем','ей','ю','а','я','ы','и','е','й'):
            if len(token)>len(suffix)+2 and token.endswith(suffix):
                return token[:-len(suffix)]
        return token
    query_stems={_russian_stem(token) for token in re.findall(r'[^\W_]+',folded,flags=re.UNICODE)}
    matched_locations=[
        value for value in known_locations
        if value.casefold() in folded or
        set(_russian_stem(token) for token in re.findall(r'[^\W_]+',value.casefold(),flags=re.UNICODE)).issubset(query_stems)
    ]

    entity_terms=(
        [p.name for p in matched_people]+[g.name for g in matched_groups]+
        [c.name for c in matched_catalogs]+matched_locations
        if search_mode != "wide" else []
    )
    entity_stems=set()
    for entity in entity_terms:
        entity_stems.update(
            _russian_stem(token)
            for token in re.findall(r'[^\W_]+',str(entity).casefold(),flags=re.UNICODE)
        )
        term=re.sub(re.escape(entity),' ',term,flags=re.IGNORECASE)
    # Remove inflected variants of recognized entity words as well as exact spellings.
    term=' '.join(
        word for word in term.split()
        if _russian_stem(re.sub(r'[^\w-]','',word)) not in entity_stems
    )
    core=term
    if inferred_video:
        core=re.sub(r'\b(видео|видеозапись|ролик)\b',' ',core,flags=re.IGNORECASE)
    core=re.sub(r'\b(где|который|которая|которые|был|была|были|есть|находился|находилась|на|в|во|из|про|о|об|что|то|и|а|где|говорилось|сказали|говорил|говорила|видно|покажи|найди|мне)\b',' ',core,flags=re.IGNORECASE)
    core=' '.join(re.sub(r'[^\w\s-]',' ',core,flags=re.UNICODE).split())
    if len(core)<2:
        core=q.strip()
    core_pattern=f'%{core}%'
    if matched_people and search_mode != "wide":
        profile_ids=[p.id for p in matched_people]
        person_media=select(FaceRegion.file_id).where(FaceRegion.profile_id.in_(profile_ids))
        stmt=stmt.where(MediaFile.id.in_(person_media))
    if matched_groups and search_mode != "wide":
        ids=[g.id for g in matched_groups]
        stmt=stmt.where(MediaFile.id.in_(select(GroupFile.file_id).where(GroupFile.group_id.in_(ids))))
    if matched_catalogs and search_mode != "wide":
        folder_filters=[]
        for catalog in matched_catalogs:
            root=str(catalog.path or '').rstrip('/\\')
            if root:
                folder_filters.extend([MediaFile.path==root,MediaFile.path.like(root+os.sep+'%'),MediaFile.path.like(root+'/%')])
        if folder_filters:
            stmt=stmt.where(or_(*folder_filters))
    if matched_locations and search_mode != "wide":
        location_filters=[]
        for value in matched_locations:
            pattern=f'%{value}%'
            location_filters.extend([
                MediaFile.location_country.ilike(pattern),MediaFile.location_region.ilike(pattern),
                MediaFile.location_city.ilike(pattern),MediaFile.location_label.ilike(pattern),
            ])
        stmt=stmt.where(or_(*location_filters))

    direct_filter=or_(
        MediaFile.name.ilike(core_pattern),MediaFile.path.ilike(core_pattern),
        MediaFile.description.ilike(core_pattern),MediaFile.transcript.ilike(core_pattern),
        MediaFile.ocr_text.ilike(core_pattern),MediaFile.tags.ilike(core_pattern),
    )
    lexical=db.scalars(stmt.where(direct_filter).limit(250)).unique().all()

    # Timestamped transcript matching yields a precise seek target for the player.
    tokens=re.findall(r'[^\W_]+',core.casefold(),flags=re.UNICODE)[:10]
    segment_rows=[]
    if tokens:
        segment_predicates=[TranscriptSegment.text.ilike(f'%{token}%') for token in tokens if len(token)>1]
        if segment_predicates:
            try:
                segment_rows=db.scalars(
                    select(TranscriptSegment).where(
                        TranscriptSegment.media_id.in_(select(MediaFile.id).where(stmt.whereclause)),
                        or_(*segment_predicates)
                    ).order_by(TranscriptSegment.start_seconds).limit(600)
                ).all()
            except Exception:
                segment_rows=[]

    fts_rows_by_source={"name_path":[],"ocr":[],"transcript":[],"vision":[]}
    if tokens:
        try:
            # FTS5 column filters keep the source weights independent instead of
            # giving every hit from OCR, speech and vision the same fixed score.
            fts_columns={
                "name_path":("name","path"),
                "ocr":("ocr_text",),
                "transcript":("transcript",),
                "vision":("description",),
            }
            for source, columns in fts_columns.items():
                source_query=" OR ".join(
                    f'{column} : "'+token.replace('"','""')+'"'
                    for column in columns for token in tokens
                )
                rows=db.execute(
                    sql_text("SELECT rowid, bm25(media_search_fts) FROM media_search_fts "
                             "WHERE media_search_fts MATCH :query ORDER BY bm25(media_search_fts) LIMIT 250"),
                    {"query":source_query}
                ).all()
                fts_rows_by_source[source]=[int(row[0]) for row in rows]
        except Exception:
            fts_rows_by_source={"name_path":[],"ocr":[],"transcript":[],"vision":[]}

    # Strict mode keeps exact database/text filters only. Wide mode expands the
    # semantic candidate pool; hybrid uses the balanced default candidate count.
    vector_filter=None
    try:
        # Apply the same explicit and entity filters before approximate-nearest-neighbour
        # search, so Qdrant does not return large numbers of candidates that SQLite drops.
        from qdrant_client.models import Filter, FieldCondition, MatchValue, MatchAny
        must_conditions=[]
        selected_type=kind if kind in ("image","video") else ("video" if inferred_video else None)
        if selected_type:
            must_conditions.append(FieldCondition(key="media_type",match=MatchValue(value=selected_type)))
        if year:
            must_conditions.append(FieldCondition(key="year",match=MatchValue(value=int(year))))
        if group_id:
            must_conditions.append(FieldCondition(key="groups[].id",match=MatchValue(value=str(group_id))))
        if search_mode != "wide":
            if matched_people:
                must_conditions.append(FieldCondition(
                    key="people[].id",match=MatchAny(any=[str(person.id) for person in matched_people])
                ))
            if matched_groups:
                must_conditions.append(FieldCondition(
                    key="groups[].id",match=MatchAny(any=[str(group.id) for group in matched_groups])
                ))
            # Catalog matching is path-prefix based in SQLite and can include
            # nested roots; do not narrow ANN candidates by an exact catalog label.
        location_conditions=[]
        if search_mode != "wide" and matched_locations and len(matched_locations) <= 100:
            # Avoid silently narrowing results if the archive has many distinct
            # location labels; SQLite retains the authoritative complete filter.
            location_values=matched_locations
            location_conditions=[
                FieldCondition(key=field,match=MatchAny(any=location_values))
                for field in ("country","region","city","location_label")
            ]
        if location_conditions:
            # Nested should filter makes one location match mandatory while
            # preserving OR semantics across country/region/city/label fields.
            must_conditions.append(Filter(should=location_conditions))
        if must_conditions:
            vector_filter=Filter(must=must_conditions)
    except Exception:
        # Keep semantic search available if an optional Qdrant filter cannot be built
        # (for example, when a library is connected to an older remote server).
        vector_filter=None

    async def _retrieve_text_vectors():
        vector = await OllamaService().embed(core[:4000])
        vector_limit = 240 if search_mode == "wide" else 100
        points = await asyncio.to_thread(
            processor.vectors.search,
            vector,
            vector_limit,
            query_filter=vector_filter,
        )
        return {
            int(point.id): float(getattr(point, "score", 0) or 0)
            for point in points
            if str(point.id).isdigit()
            and float(getattr(point, "score", 0) or 0) >= score_threshold
        }

    async def _retrieve_visual_vectors():
        if not settings.enable_siglip:
            return {}, "", False
        from app.services.siglip import siglip_encoder
        from app.services.resource_scheduler import scheduler

        def _encode_visual_query():
            with scheduler.inference_lock():
                return siglip_encoder.text_vector(core[:512])

        vector = await asyncio.to_thread(_encode_visual_query)
        points = await asyncio.to_thread(
            processor.vectors.search_visual,
            vector,
            limit=240,
            query_filter=vector_filter,
        )
        scores = {
            int(point.id): float(getattr(point, "score", 0) or 0)
            for point in points
            if str(point.id).isdigit()
        }
        return scores, "", True

    # Run both embedding towers concurrently. A failure in either optional
    # index is isolated and does not suppress lexical or the other vector source.
    vector_scores = {}
    visual_scores = {}
    visual_error = ""
    visual_enabled = False
    if search_mode != "strict":
        text_result, visual_result = await asyncio.gather(
            _retrieve_text_vectors(),
            _retrieve_visual_vectors(),
            return_exceptions=True,
        )
        if isinstance(text_result, BaseException):
            logger.warning("Text semantic search failed for %r: %s", q, text_result)
        else:
            vector_scores = text_result
        if isinstance(visual_result, BaseException):
            visual_error = f"{type(visual_result).__name__}: {visual_result}"
            logger.warning("SigLIP visual search failed for %r: %s", q, visual_error)
        else:
            visual_scores, visual_error, visual_enabled = visual_result

    # Reciprocal-rank fusion: exact SQLite/FTS, Whisper segments and both vector spaces vote.
    score_map={}
    def add_ranked(rows,weight=1.0):
        for index,item in enumerate(rows):
            item_id=int(item if isinstance(item,(int,str)) else item.id)
            score_map[item_id]=score_map.get(item_id,0.0)+weight/(60.0+index+1)
    lexical_ranked=sorted(
        [item for item in lexical if
         core.casefold() in (item.name or '').casefold() or core.casefold() in (item.path or '').casefold()],
        key=lambda f:(
            0 if core.casefold() in (f.name or '').casefold() else 1
        )
    )
    add_ranked(lexical_ranked,1.3)
    add_ranked(fts_rows_by_source["name_path"],1.3)
    # Rank independent FTS columns and LIKE fallbacks with the same source
    # weights so the sliders materially change the relative contribution.
    ocr_rows=db.scalars(stmt.where(MediaFile.ocr_text.ilike(core_pattern)).limit(250)).unique().all()
    vision_rows=db.scalars(stmt.where(or_(
        MediaFile.description.ilike(core_pattern), MediaFile.tags.ilike(core_pattern)
    )).limit(250)).unique().all()
    add_ranked(fts_rows_by_source["ocr"],source_weights["ocr"])
    add_ranked([item.id for item in ocr_rows],source_weights["ocr"])
    add_ranked(fts_rows_by_source["transcript"],source_weights["whisper"])
    best_segments={}
    for segment in segment_rows:
        current=best_segments.get(segment.media_id)
        if current is None or segment.start_seconds<current.start_seconds:
            best_segments[segment.media_id]=segment
    add_ranked(list(best_segments.keys()),source_weights["whisper"])
    add_ranked(fts_rows_by_source["vision"],source_weights["vision"])
    add_ranked([item.id for item in vision_rows],source_weights["vision"] * 0.6)
    add_ranked(sorted(vector_scores,key=vector_scores.get,reverse=True),source_weights["vision"])
    add_ranked(sorted(visual_scores,key=visual_scores.get,reverse=True),1.25)
    graph_entity_ids=[]
    if search_mode != "strict":
        graph_entity_ids=processor.graph.search_media_by_entities(
            person_ids=[str(person.id) for person in matched_people],
            group_ids=[str(group.id) for group in matched_groups if group.kind=='semantic'],
            location_names=matched_locations,
            folder_names=[catalog.name for catalog in matched_catalogs],
            limit=500 if search_mode == "hybrid" else 1000,
        )
        add_ranked(graph_entity_ids,source_weights["graph"])

    found={f.id:f for f in lexical}
    candidate_ids=set(score_map)
    if vector_scores:
        candidate_ids.update(vector_scores)
    if visual_scores:
        candidate_ids.update(visual_scores)
    if candidate_ids:
        candidate_order = sorted(
            candidate_ids,
            key=lambda item: (
                -score_map.get(item, 0.0),
                -visual_scores.get(item, 0.0),
                -vector_scores.get(item, 0.0),
                item,
            ),
        )
        rows=db.scalars(stmt.where(MediaFile.id.in_(candidate_order[:1000]))).unique().all()
        found.update({f.id:f for f in rows})
    seed_ids=list(found.keys())[:40]
    graph_ids=(processor.graph.related_media(seed_ids,limit=240 if search_mode == "wide" else 120)
               if seed_ids and search_mode != "strict" else [])
    graph_ids=[item_id for item_id in graph_ids if item_id not in found]
    if graph_ids:
        graph_rows=db.scalars(stmt.where(MediaFile.id.in_(graph_ids))).unique().all()
        found.update({f.id:f for f in graph_rows})
        add_ranked(graph_ids,source_weights["graph"] * 0.5)
    # Legacy media imported before timestamped segment storage is still seekable.
    from types import SimpleNamespace
    for media_item in found.values():
        if media_item.id in best_segments or not media_item.transcript:
            continue
        try:
            from app.services.multimodal import parse_transcript_segments
            legacy_segments=parse_transcript_segments(media_item.id,media_item.transcript)
        except Exception:
            legacy_segments=[]
        matched=[
            item for item in legacy_segments
            if any(token in item["text"].casefold() for token in tokens if len(token)>1)
        ]
        if matched:
            earliest=min(matched,key=lambda item:item["start_seconds"])
            best_segments[media_item.id]=SimpleNamespace(**earliest)
            score_map[media_item.id]=score_map.get(media_item.id,0.0)+0.012

    session_id=_current_session(request)
    states={f.id:media_adult_state(db,f,actor,session_id) for f in found.values()}
    visible=[f for f in found.values() if states[f.id]!='forbidden']
    graph_set=set(graph_ids)
    visible.sort(key=lambda f:(
        -score_map.get(f.id,0.0),
        -visual_scores.get(f.id,0.0),
        -vector_scores.get(f.id,0.0),
        -(f.taken_at.timestamp()/1e12 if f.taken_at else 0)
    ))
    payload=[]
    for media_item in visible[:100]:
        state=states[media_item.id]
        row=media_dict(media_item,state)
        if state=='safe':
            row['graph_related']=media_item.id in graph_set
            row['semantic_score']=round(vector_scores.get(media_item.id,0.0),4)
            row['visual_score']=round(visual_scores.get(media_item.id,0.0),4)
            segment=best_segments.get(media_item.id)
            if segment:
                row['seek_to']=float(segment.start_seconds)
                row['matched_transcript']={
                    'start_seconds':float(segment.start_seconds),
                    'end_seconds':float(segment.end_seconds),
                    'speaker':segment.speaker,
                    'text':segment.text,
                }
            row['hybrid_score']=round(score_map.get(media_item.id,0.0),6)
        payload.append(row)
    return {
        "items":payload,"query":q,"query_core":core,
        "semantic_enabled":bool(vector_scores),"fts_enabled":_fts_has_results(fts_rows_by_source),
        "visual_enabled":visual_enabled,"visual_count":len(visual_scores),
        "visual_error":visual_error,
        "lexical_count":len(lexical),"vector_count":len(vector_scores),
        "graph_count":len(graph_ids),"transcript_count":len(best_segments),
        "search_tuning":{"mode":search_mode,"score_threshold":score_threshold,"weights":source_weights},
        "detected_filters":{
            "media_type":"video" if inferred_video else kind,
            "people":[p.name for p in matched_people],
            "groups":[g.name for g in matched_groups],
            "folders":[c.name for c in matched_catalogs],
            "locations":matched_locations,
        }
    }


@router.post('/search/by-file')
async def search_by_file(
    file:UploadFile=File(...),
    analyze_visual_ai:bool=Form(True),
    analyze_audio_ai:bool=Form(True),
    use_siglip:bool=Form(True),
    use_phash:bool=Form(False),
    sensitivity:int=Form(55),
    limit:int=Form(30),
    request:Request=None,
    actor:User=Depends(require_user),
    db:Session=Depends(get_db),
):
    """Search the private media archive from a temporary photo, video or audio sample."""
    from app.services.file_similarity import (
        sha256_file,
        normalized_vector,
        visual_vector_from_point,
        hamming_threshold_from_sensitivity,
        visual_threshold_from_sensitivity,
    )

    sensitivity=max(0,min(100,int(sensitivity)))
    limit=max(1,min(100,int(limit)))
    filename=Path(str(file.filename or "sample")).name
    extension=Path(filename).suffix.lower()
    if extension not in set(IMAGE)|set(VIDEO)|set(AUDIO):
        raise HTTPException(415,'Поддерживаются только файлы фото, видео и аудио из списка форматов медиатеки.')
    media_type='image' if extension in IMAGE else 'video' if extension in VIDEO else 'audio'
    max_upload_bytes=max(1,min(int(settings.max_file_size_mb or 512),1024))*1024*1024
    hash_threshold=hamming_threshold_from_sensitivity(sensitivity)
    visual_threshold=visual_threshold_from_sensitivity(sensitivity)
    warnings=[]
    if use_siglip and media_type in ('image','video') and not settings.enable_siglip:
        warnings.append('SigLIP выключен в Настройки → Модули; визуальный поиск по эмбеддингу пропущен.')
    if use_phash and media_type=='audio':
        warnings.append('pHash применим к фото/кадрам видео; для аудио этот сигнал не используется.')
    analysis={
        'filename':filename,
        'media_type':media_type,
        'description':'',
        'scene':'',
        'mood':'',
        'tags':[],
        'objects':[],
        'ocr_text':'',
        'transcript':'',
        'audio_vibe':'',
        'frames_analyzed':0,
    }
    candidate_map:dict[int,dict[str,Any]]={}

    def add_signal(media_id:int, signal:str, score:float, label:str, weight:float):
        try:
            identifier=int(media_id)
            value=max(0.0,min(1.0,float(score)))
        except (TypeError,ValueError,OverflowError):
            return
        if identifier<=0:
            return
        current=candidate_map.setdefault(identifier,{'signals':{},'weights':{},'labels':[]})
        current['signals'][signal]=max(float(current['signals'].get(signal,0.0)),value)
        current['weights'][signal]=float(weight)
        if label not in current['labels']:
            current['labels'].append(label)

    with tempfile.TemporaryDirectory(prefix='graphsieve-file-search-') as temporary:
        temp_root=Path(temporary)
        source_path=temp_root/('sample'+extension)
        bytes_written=0
        try:
            with source_path.open('wb') as target:
                while True:
                    chunk=await file.read(1024*1024)
                    if not chunk:
                        break
                    bytes_written+=len(chunk)
                    if bytes_written>max_upload_bytes:
                        raise HTTPException(413,f'Файл превышает лимит поиска {max_upload_bytes//(1024*1024)} МБ.')
                    target.write(chunk)
        finally:
            await file.close()
        if bytes_written<=0:
            raise HTTPException(400,'Загруженный файл пуст.')

        source_digest=await asyncio.to_thread(sha256_file,source_path)
        exact_rows=db.scalars(
            select(MediaFile).where(
                MediaFile.sha256==source_digest,
                MediaFile.is_missing.is_(False),
                MediaFile.is_hidden.is_(False),
            ).limit(100)
        ).all()
        for item in exact_rows:
            add_signal(item.id,'sha256',1.0,'Точная копия · SHA-256',1.0)

        image_paths=[]
        duration=0.0
        if media_type=='image':
            image_paths=[str(source_path)]
            analysis['frames_analyzed']=1
        elif media_type in ('video','audio'):
            try:
                from app.services.metadata import extract_metadata
                metadata=await asyncio.to_thread(extract_metadata,str(source_path),None)
                duration=float((metadata or {}).get('duration') or 0.0)
            except Exception as exc:
                warnings.append('Не удалось прочитать длительность медиа: '+str(exc)[:240])
            if media_type=='video':
                frame_dir=temp_root/'keyframes'
                try:
                    frames=await asyncio.to_thread(
                        scene_frames,
                        str(source_path),
                        str(frame_dir),
                        interval_seconds=max(1,int(duration/4) if duration else 3),
                        max_frames=5,
                        min_scene_seconds=0.5,
                        use_scenes=bool(settings.enable_scene_detection),
                        duration_seconds=duration,
                    )
                    image_paths=[str(frame_path) for frame_path,_stamp in frames[:5]]
                    analysis['frames_analyzed']=len(image_paths)
                except Exception as exc:
                    warnings.append('Не удалось извлечь ключевые кадры: '+str(exc)[:240])

        sample_hashes=[]
        if use_phash and image_paths:
            try:
                from app.services.advanced_media import perceptual_hash
                # A photo uses its EXIF-normalized original; a video contributes
                # up to five representative frames without importing them.
                hash_paths=image_paths[:5]
                for image_path in hash_paths:
                    value=await asyncio.to_thread(perceptual_hash,image_path)
                    if value:
                        sample_hashes.append(value)
                if not sample_hashes:
                    warnings.append('pHash/dHash не рассчитались для образца.')
            except Exception as exc:
                warnings.append('pHash/dHash недоступен: '+str(exc)[:240])

            if sample_hashes:
                library_rows=db.execute(
                    select(MediaFile.id,MediaFile.perceptual_hash)
                    .where(
                        MediaFile.media_type=='image',
                        MediaFile.is_missing.is_(False),
                        MediaFile.is_hidden.is_(False),
                        MediaFile.perceptual_hash.is_not(None),
                    )
                    .limit(500000)
                ).all()
                from app.services.similarity import perceptual_hash_distances
                for candidate_id,candidate_hash in library_rows:
                    best_distance=None
                    for sample_hash in sample_hashes:
                        _p_distance,_d_distance,distance=perceptual_hash_distances(sample_hash,candidate_hash)
                        if distance is not None and (best_distance is None or distance<best_distance):
                            best_distance=distance
                    if best_distance is not None and best_distance<=hash_threshold:
                        hash_score=max(0.0,1.0-(best_distance/64.0))
                        label='pHash копия' if best_distance<=6 else 'Похоже по pHash/dHash'
                        add_signal(candidate_id,'phash',hash_score,label,0.42)

        visual_scores={}
        if use_siglip and media_type in ('image','video') and image_paths and settings.enable_siglip:
            try:
                from app.services.siglip import siglip_encoder
                from app.services.resource_scheduler import scheduler
                def encode_visual_sample():
                    vectors=[]
                    with scheduler.inference_lock():
                        for image_path in image_paths[:5]:
                            vectors.append(normalized_vector(siglip_encoder.image_vector(image_path)))
                    vectors=[value for value in vectors if value is not None]
                    if not vectors:
                        return None
                    import numpy as np
                    average=np.mean(np.stack(vectors),axis=0)
                    norm=float(np.linalg.norm(average))
                    return (average/norm).astype(np.float32).tolist() if norm>1e-12 else None
                sample_vector=await asyncio.to_thread(encode_visual_sample)
                if sample_vector:
                    from qdrant_client.models import Filter,FieldCondition,MatchAny
                    points=await asyncio.to_thread(
                        processor.vectors.search_visual,
                        sample_vector,
                        limit=250,
                        query_filter=Filter(must=[
                            FieldCondition(key='media_type',match=MatchAny(any=['image','video']))
                        ]),
                    )
                    for point in points:
                        if not str(getattr(point,'id','')).isdigit():
                            continue
                        score=max(0.0,min(1.0,float(getattr(point,'score',0) or 0)))
                        visual_scores[int(point.id)]=score
                        if score>=visual_threshold:
                            add_signal(point.id,'siglip',score,'Похоже визуально · SigLIP',0.48)
            except Exception as exc:
                warnings.append('SigLIP недоступен: '+str(exc)[:300])

        if analyze_visual_ai and image_paths and media_type in ('image','video'):
            descriptions=[]
            scenes=[]
            moods=[]
            objects=[]
            tags=[]
            visible_text=[]
            for index,image_path in enumerate(image_paths[:5]):
                try:
                    result=await processor.ai.describe_image(
                        image_path,
                        context=f'Загруженный образец {filename}. Ключевой кадр {index+1} из {min(5,len(image_paths))}.',
                        file_name=filename,
                        is_final=index==min(4,len(image_paths)-1),
                    )
                    if isinstance(result,dict):
                        if result.get('description'):
                            descriptions.append(str(result['description']))
                        if result.get('scene'):
                            scenes.append(str(result['scene']))
                        if result.get('mood'):
                            moods.append(str(result['mood']))
                        objects.extend(result.get('objects') or [])
                        tags.extend(result.get('tags') or [])
                        if result.get('visible_text'):
                            visible_text.append(str(result['visible_text']))
                except Exception as exc:
                    warnings.append(f'Vision кадр {index+1}: {str(exc)[:220]}')
            analysis['description']=' '.join(dict.fromkeys(descriptions))[:8000]
            analysis['scene']='; '.join(dict.fromkeys(scenes))[:1800]
            analysis['mood']='; '.join(dict.fromkeys(moods))[:1800]
            analysis['objects']=list(dict.fromkeys(str(value) for value in objects if str(value).strip()))[:30]
            analysis['tags']=list(dict.fromkeys(str(value) for value in tags if str(value).strip()))[:40]
            analysis['ocr_text']='\n'.join(dict.fromkeys(visible_text))[:8000]
            # Run the local OCR engine as an additional evidence source. Vision's
            # visible_text remains available when the OCR module is not installed.
            if settings.enable_ocr:
                try:
                    from app.services.analysis import extract_ocr_detailed
                    ocr_parts=[]
                    for image_path in image_paths[:5]:
                        try:
                            text_value,status,_message=await asyncio.to_thread(extract_ocr_detailed,image_path)
                            if status not in {'error','unavailable'} and text_value:
                                ocr_parts.append(str(text_value))
                        except Exception:
                            continue
                    if ocr_parts:
                        analysis['ocr_text']='\n'.join(dict.fromkeys([analysis['ocr_text'],*ocr_parts]))[:10000]
                except Exception as exc:
                    warnings.append('OCR недоступен: '+str(exc)[:220])

        if analyze_audio_ai and media_type in ('video','audio'):
            try:
                if not processor._whisper_is_enabled():
                    warnings.append('Whisper отключён или не установлен; транскрипция пропущена.')
                analysis['transcript']=await processor._transcribe(str(source_path))
            except Exception as exc:
                warnings.append('Whisper: '+str(exc)[:300])
            finally:
                # The catalog pipeline and upload search share one Whisper engine;
                # always release its potentially large CUDA context after this request.
                try:
                    await processor._release_whisper_model_safely()
                except Exception:
                    logger.debug('Could not release Whisper after uploaded-file search',exc_info=True)
            try:
                from app.services.audio_analysis import analyze_audio
                audio_features=await asyncio.to_thread(analyze_audio,str(source_path),duration)
                analysis['audio_vibe']='; '.join(str(value) for value in (
                    audio_features.get('audio_type'),audio_features.get('mood'),
                    ', '.join(audio_features.get('tags') or []),
                ) if value)
            except Exception as exc:
                warnings.append('Акустический анализ: '+str(exc)[:220])
            transcript_context=str(analysis.get('transcript') or '')[:8000]
            if transcript_context or analysis['audio_vibe']:
                try:
                    prompt=(
                        'Проанализируй текст транскрипции и акустические признаки аудиофайла для поиска в личном архиве. '
                        'Верни 2-4 короткие фразы на русском: тема, настроение/вайб, характер звучания, ключевые слова. '
                        'Не выдумывай слова, которых нет в транскрипции. Think Mode выключен.\\n\\n'
                        + 'Транскрипция:\\n'+transcript_context
                        + '\\nАкустические признаки:\\n'+analysis['audio_vibe']
                    )
                    analysis['audio_vibe']=await processor.ai.generate(
                        prompt,
                        model=settings.text_model,
                        thinking_role='vision',
                        thinking_override=False,
                        options={'temperature':0.2,'num_ctx':2048,'num_predict':180},
                    )
                except Exception as exc:
                    warnings.append('Ollama-анализ аудио: '+str(exc)[:220])

        semantic_text=' '.join(value for value in (
            analysis.get('description',''),
            analysis.get('scene',''),
            analysis.get('mood',''),
            ' '.join(analysis.get('objects') or []),
            ' '.join(analysis.get('tags') or []),
            analysis.get('ocr_text',''),
        ) if value).strip()
        audio_text=' '.join(value for value in (
            analysis.get('transcript',''),
            analysis.get('audio_vibe',''),
        ) if value).strip()
        text_search_threshold=max(0.25,float(load_database_settings().get('score_threshold',0.35))*0.75)

        try:
            from qdrant_client.models import Filter,FieldCondition,MatchAny
            semantic_filter=Filter(must=[
                FieldCondition(key='media_type',match=MatchAny(any=['image','video','audio']))
            ])
            audio_filter=Filter(must=[
                FieldCondition(key='media_type',match=MatchAny(any=['video','audio']))
            ])
        except Exception:
            semantic_filter=None
            audio_filter=None

        semantic_enabled=False
        if semantic_text and analyze_visual_ai:
            try:
                semantic_vector=await processor.ai.embed(semantic_text[:12000])
                semantic_points=await asyncio.to_thread(
                    processor.vectors.search,semantic_vector,limit=250,query_filter=semantic_filter
                )
                semantic_enabled=True
                for point in semantic_points:
                    if str(getattr(point,'id','')).isdigit():
                        score=max(0.0,min(1.0,float(getattr(point,'score',0) or 0)))
                        if score>=text_search_threshold:
                            add_signal(point.id,'semantic',score,'Похожий вайб и сюжет · AI',0.38)
            except Exception as exc:
                warnings.append('Смысловой embedding недоступен: '+str(exc)[:260])

        audio_search_enabled=False
        if audio_text and analyze_audio_ai:
            try:
                audio_vector=await processor.ai.embed(audio_text[:12000])
                audio_points=await asyncio.to_thread(
                    processor.vectors.search,audio_vector,limit=250,query_filter=audio_filter
                )
                audio_search_enabled=True
                for point in audio_points:
                    if str(getattr(point,'id','')).isdigit():
                        score=max(0.0,min(1.0,float(getattr(point,'score',0) or 0)))
                        if score>=text_search_threshold:
                            add_signal(point.id,'audio',score,'Похожая тема / речь · Whisper + AI',0.34)
            except Exception as exc:
                warnings.append('Аудио-embedding недоступен: '+str(exc)[:260])

        ids=list(candidate_map)
        rows_by_id={}
        for offset in range(0,len(ids),400):
            chunk=ids[offset:offset+400]
            rows=db.scalars(
                select(MediaFile).where(
                    MediaFile.id.in_(chunk),
                    MediaFile.is_missing.is_(False),
                    MediaFile.is_hidden.is_(False),
                )
            ).all()
            rows_by_id.update({int(item.id):item for item in rows})

        ranked=[]
        for identifier,details in candidate_map.items():
            media_item=rows_by_id.get(identifier)
            if not media_item:
                continue
            signals=details['signals']
            weights=details['weights']
            denominator=sum(weights.values())
            if not denominator:
                continue
            similarity=1.0 if 'sha256' in signals else sum(float(signals[key])*float(weights[key]) for key in signals)/denominator
            ranked.append((identifier,similarity,details))
        ranked.sort(key=lambda item:(-item[1],-float(item[2]['signals'].get('siglip',0)),item[0]))

        session_id=_current_session(request)
        matches=[]
        for identifier,score,details in ranked:
            media_item=rows_by_id.get(identifier)
            if not media_item:
                continue
            state=media_adult_state(db,media_item,actor,session_id)
            if state=='forbidden':
                continue
            matches.append({
                'similarity':round(float(score),4),
                'similarity_percent':round(float(score)*100),
                'badges':details['labels'],
                'signals':{key:round(float(value),4) for key,value in details['signals'].items()},
                'media':media_dict(media_item,state),
            })
            if len(matches)>=limit:
                break

        enabled_modes={
            'visual_ai':bool(analyze_visual_ai and image_paths),
            'audio_ai':bool(analyze_audio_ai and media_type in ('video','audio')),
            'siglip':bool(use_siglip and media_type in ('image','video') and settings.enable_siglip),
            'phash':bool(use_phash and bool(sample_hashes)),
            'sha256':True,
        }
        return {
            'filename':filename,
            'media_type':media_type,
            'bytes':bytes_written,
            'matches':matches,
            'count':len(matches),
            'candidate_count':len(candidate_map),
            'analysis':analysis,
            'enabled_modes':enabled_modes,
            'thresholds':{
                'phash_hamming':hash_threshold,
                'siglip_cosine':visual_threshold,
                'semantic_cosine':round(text_search_threshold,3),
            },
            'warnings':warnings,
            'temporary_file':True,
            'temporary_file_persisted':False,
        }

@router.get('/calendar')
def calendar(year:int,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    rows=db.scalars(select(MediaFile).where(MediaFile.is_missing.is_(False))).all()
    counts={}; samples={}
    for f in rows:
        # Legacy imports may predate EXIF extraction. Keep the original taken_at untouched;
        # use filesystem mtime, then database import time, only as a timeline fallback.
        effective_date=f.taken_at
        if effective_date is None and f.mtime:
            try: effective_date=datetime.fromtimestamp(float(f.mtime))
            except (TypeError, ValueError, OSError): effective_date=None
        if effective_date is None: effective_date=f.created_at
        state=media_adult_state(db,f,actor,_current_session(request))
        # Locked adult items retain their calendar position but never provide thumbnails.
        if effective_date and effective_date.year==year and not f.is_hidden and state in {'safe','locked'}:
            key=effective_date.strftime('%Y-%m-%d'); counts[key]=counts.get(key,0)+1
            if state=='safe' and key not in samples and f.thumbnail: samples[key]=f'/api/thumbs/{Path(f.thumbnail).name}'
    return {"year":year,"days":counts,"samples":samples,"total":sum(counts.values())}

@router.get('/events')
def events(request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    result=[]
    for event in db.scalars(select(Event).order_by(Event.date_start.desc()).limit(1000)).all():
        links=db.scalars(select(MediaEvent).where(MediaEvent.event_id==event.id)).all()
        visible_count=0
        for link in links:
            media=db.get(MediaFile,link.file_id)
            if media and not media.is_missing and media_adult_state(db,media,actor,_current_session(request))=='safe': visible_count+=1
        if visible_count:
            result.append({"id":event.id,"name":event.name,"date_start":event.date_start.isoformat() if event.date_start else None,"date_end":event.date_end.isoformat() if event.date_end else None,
                "description":event.description,"source":event.source,"count":visible_count})
    return result

@router.get('/places')
def places(request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    rows=db.scalars(select(MediaFile).where(MediaFile.gps_lat.is_not(None),MediaFile.gps_lon.is_not(None),MediaFile.is_missing.is_(False)).limit(2000)).all()
    visible=[f for f in rows if media_adult_state(db,f,actor,_current_session(request))=='safe']
    return {"items":[{"id":f.id,"name":f.name,"lat":f.gps_lat,"lon":f.gps_lon,"taken_at":f.taken_at.isoformat() if f.taken_at else None,"thumbnail_url":f'/api/thumbs/{Path(f.thumbnail).name}' if f.thumbnail else None} for f in visible]}

@router.get('/places/map')
def places_map(
    request:Request,
    north:float=Query(85.05112878,ge=-85.05112878,le=85.05112878),
    south:float=Query(-85.05112878,ge=-85.05112878,le=85.05112878),
    east:float=Query(180,ge=-180,le=180),
    west:float=Query(-180,ge=-180,le=180),
    zoom:int=Query(2,ge=0,le=19),
    media_type:str=Query('all'),
    actor:User=Depends(require_user),
    db:Session=Depends(get_db),
):
    """Viewport-bounded, privacy-filtered photo clusters for the OSM map."""
    if south>north:
        raise HTTPException(400,'Некорректные границы карты: south больше north.')
    if media_type not in {'all','image','video'}:
        raise HTTPException(400,'Недопустимый тип медиа для карты.')
    precision=0 if zoom<=3 else 1 if zoom<=6 else 2 if zoom<=9 else 3 if zoom<=12 else 4 if zoom<=15 else 5
    scale_label=('Регион / край' if zoom<=3 else 'Область' if zoom<=6 else
                 'Город / район' if zoom<=9 else 'Район / квартал' if zoom<=12 else
                 'Отдельные места' if zoom<=15 else 'Точные точки')
    # The map intentionally includes only non-protected media. This SQL
    # pre-filter avoids an N+1 privacy lookup for every pin and prevents even
    # cluster counts from leaking the existence of locked/hidden assets.
    adult_patterns=('%18+%','%18 plus%','%nsfw%','%adult%','%xxx%','%эротик%','%порно%','%для взрослых%')
    group_marker=or_(Group.is_adult.is_(True), *[
        expr for pattern in adult_patterns for expr in (
            Group.name.ilike(pattern),Group.description.ilike(pattern),
            Group.rules.ilike(pattern),Group.auto_created_from.ilike(pattern)
        )
    ])
    protected_ids=select(GroupFile.file_id).join(Group,GroupFile.group_id==Group.id).where(group_marker)
    path_marker=or_(*[MediaFile.path.ilike(pattern) for pattern in adult_patterns])
    # Select only map fields; descriptions/transcripts can be large and are
    # not needed to draw a marker or its preview.
    stmt=select(
        MediaFile.id,MediaFile.name,MediaFile.gps_lat,MediaFile.gps_lon,
        MediaFile.media_type,MediaFile.taken_at,MediaFile.thumbnail,
    ).where(
        MediaFile.gps_lat.is_not(None),MediaFile.gps_lon.is_not(None),
        MediaFile.gps_lat>=south,MediaFile.gps_lat<=north,
        MediaFile.is_missing.is_(False),MediaFile.is_hidden.is_(False),
        MediaFile.is_adult.is_(False),MediaFile.adult_classification!='suspected',
        ~MediaFile.id.in_(protected_ids),
        or_(MediaFile.adult_source=='reviewed',~path_marker),
    )
    if west<=east:
        stmt=stmt.where(MediaFile.gps_lon>=west,MediaFile.gps_lon<=east)
    else:
        stmt=stmt.where(or_(MediaFile.gps_lon>=west,MediaFile.gps_lon<=east))
    if media_type in {'image','video'}:
        stmt=stmt.where(MediaFile.media_type==media_type)
    stmt=stmt.order_by(MediaFile.id.desc())

    groups={}
    scanned=0
    visible_total=0
    scan_limit=30000
    batch_size=750
    offset=0
    while scanned<scan_limit:
        batch=db.execute(stmt.offset(offset).limit(min(batch_size,scan_limit-scanned))).all()
        if not batch:
            break
        offset+=len(batch)
        scanned+=len(batch)
        for media in batch:
            lat=float(media.gps_lat)
            lon=float(media.gps_lon)
            key=(round(lat,precision),round(lon,precision))
            group=groups.get(key)
            if group is None:
                group={
                    'key':f'{key[0]:.{precision}f}:{key[1]:.{precision}f}',
                    'count':0,'lat_sum':0.0,'lon_sum':0.0,
                    'south':lat,'north':lat,'west':lon,'east':lon,
                    'samples':[],
                }
                groups[key]=group
            group['count']+=1
            group['lat_sum']+=lat
            group['lon_sum']+=lon
            group['south']=min(group['south'],lat)
            group['north']=max(group['north'],lat)
            group['west']=min(group['west'],lon)
            group['east']=max(group['east'],lon)
            visible_total+=1
            if len(group['samples'])<6:
                group['samples'].append({
                    'id':media.id,'name':media.name,
                    'media_type':media.media_type,
                    'taken_at':media.taken_at.isoformat() if media.taken_at else None,
                    'lat':lat,'lon':lon,
                    'thumbnail_url':f'/api/thumbs/{Path(media.thumbnail).name}' if media.thumbnail else f'/api/media/{media.id}/preview',
                    'content_url':f'/api/media/{media.id}/content',
                })
        if len(batch)<batch_size:
            break

    items=[]
    for group in groups.values():
        count=group['count']
        items.append({
            'key':group['key'],'count':count,
            'lat':group['lat_sum']/count,'lon':group['lon_sum']/count,
            'bounds':[group['south'],group['west'],group['north'],group['east']],
            'thumbnail_url':group['samples'][0]['thumbnail_url'] if group['samples'] else None,
            'samples':group['samples'],
            'label':scale_label,
        })
    truncated=scanned>=scan_limit
    return {
        'items':items,
        'visible_total':visible_total,
        'cluster_count':len(items),
        'precision':precision,
        'scale_label':scale_label,
        'truncated':truncated,
        'scan_limit':scan_limit,
    }


@router.get('/faces/models')
def faces_models_status(actor:User=Depends(require_user)):
    return face_models_status()


@router.post('/faces/models/verify')
def faces_models_verify(actor:User=Depends(require_admin)):
    """Force an on-disk SHA-256 verification without downloading or initializing PyTorch."""
    return face_models_status(force_verify=True)


@router.post('/faces/models/download')
async def faces_models_download(actor:User=Depends(require_admin)):
    from app.services.realtime import hub
    def progress(state):
        hub.publish_threadsafe({"type":"faces.models.progress","models":state})
    try:
        paths=await asyncio.to_thread(ensure_face_models,progress,True)
        return {"ok":True,"ready":True,"models":face_models_status(),"directory":str(next(iter(paths.values())).parent)}
    except Exception as exc:
        raise HTTPException(502,f"Не удалось загрузить YuNet/AdaFace: {exc}")


@router.get('/faces')
def faces(request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    from app.services.face_recognition_settings import get_face_recognition_settings
    recognition = get_face_recognition_settings()
    minimum_appearances = int(recognition["min_appearances"])
    profiles=db.scalars(select(FaceProfile).order_by(FaceProfile.id)).all()
    grouped={}
    session_id=_current_session(request)
    face_thumb_root=resolve_data_path(settings.data_dir).resolve()
    stmt=select(FaceRegion,MediaFile).join(MediaFile,MediaFile.id==FaceRegion.file_id).where(
        FaceRegion.status=="clustered",
        FaceRegion.profile_id.is_not(None),
        MediaFile.is_missing.is_(False),
        MediaFile.is_hidden.is_(False),
    ).order_by(FaceRegion.id.desc())
    for region,media in db.execute(stmt).yield_per(500):
        if media_adult_state(db,media,actor,session_id)!="safe":
            continue
        profile_id=int(region.profile_id)
        item=grouped.setdefault(profile_id,{
            "face_count":0,"media_ids":set(),"photo_ids":set(),"video_ids":set(),
            "frame_ids":set(),
            "avatar":None,"avatar_rank":-1.0,
            "avatar_url":None,"avatar_fallback_rank":-1.0,
        })
        item["face_count"]+=1
        item["media_ids"].add(media.id)
        if media.media_type=="video": item["video_ids"].add(media.id)
        else: item["photo_ids"].add(media.id)
        item["frame_ids"].add(face_observation_key(media.id, region.frame_time))
        area=max(1,int(region.width or 0)*int(region.height or 0))
        sharpness=float(getattr(region,"sharpness",0.0) or 0.0)
        rank=min(sharpness,1000.0)/1000.0*0.55+float(region.score or 0)*0.35+min(area,2000000)/2000000*0.10
        thumbnail_valid=False
        if region.thumbnail_path:
            try:
                thumbnail_path=(face_thumb_root/Path(region.thumbnail_path)).resolve()
                thumbnail_path.relative_to(face_thumb_root)
                thumbnail_valid=thumbnail_path.is_file() and thumbnail_path.stat().st_size>128
            except (OSError,ValueError):
                thumbnail_valid=False
        if thumbnail_valid and rank>item["avatar_rank"]:
            item["avatar_rank"]=rank
            item["avatar"]=region.id
            item["avatar_url"]=None
        elif not item["avatar"] and rank>item["avatar_fallback_rank"]:
            # Older databases may reference a deleted/empty crop. Never render a
            # broken <img>; show the original media preview until it is rebuilt.
            item["avatar_fallback_rank"]=rank
            item["avatar_url"]=f"/api/media/{media.id}/preview"

    people=[]
    singles=[]
    for profile in profiles:
        counts=grouped.get(profile.id)
        if not counts or not counts["media_ids"]:
            continue
        card={
            "id":profile.id,
            "name":profile.name,
            "manual_name":bool(profile.manual_name),
            "is_single":len(counts["frame_ids"])==1,
            "is_single_passerby":len(counts["frame_ids"])==1,
            "face_count":counts["face_count"],
            "media_count":len(counts["media_ids"]),
            "photo_count":len(counts["photo_ids"]),
            "video_count":len(counts["video_ids"]),
            "thumbnail_url":(
                f"/api/faces/regions/{counts['avatar']}/thumbnail"
                if counts["avatar"] else counts["avatar_url"]
            ),
        }
        if card["is_single"]:
            singles.append(card)
        elif card["media_count"] >= minimum_appearances:
            people.append(card)

    sort_key=lambda item:(item["name"].casefold(),item["id"])
    people.sort(key=sort_key)
    singles.sort(key=sort_key)

    # Poor-quality detections are retained for transparent review, but are
    # never represented as a person profile or included in identity clustering.
    poor_quality = []
    poor_rows = db.execute(
        select(FaceRegion, MediaFile)
        .join(MediaFile, MediaFile.id == FaceRegion.file_id)
        .where(
            FaceRegion.status == "poor_quality",
            MediaFile.is_missing.is_(False),
            MediaFile.is_hidden.is_(False),
        )
        .order_by(FaceRegion.id.desc())
        .limit(500)
    ).all()
    for region, media in poor_rows:
        if media_adult_state(db, media, actor, session_id) != "safe":
            continue
        thumbnail_url = None
        if region.thumbnail_path:
            try:
                thumbnail_path = (face_thumb_root / Path(region.thumbnail_path)).resolve()
                thumbnail_path.relative_to(face_thumb_root)
                if thumbnail_path.is_file() and thumbnail_path.stat().st_size > 128:
                    thumbnail_url = f"/api/faces/regions/{region.id}/thumbnail"
            except (OSError, ValueError):
                thumbnail_url = None
        poor_quality.append({
            "id": int(region.id),
            "file_id": int(media.id),
            "name": str(media.name or ""),
            "media_type": str(media.media_type or "image"),
            "taken_at": media.taken_at.isoformat() if media.taken_at else None,
            "frame_time": region.frame_time,
            "score": float(region.score or 0.0),
            "width": int(region.width or 0),
            "height": int(region.height or 0),
            "sharpness": float(region.sharpness or 0.0),
            "thumbnail_url": thumbnail_url or f"/api/media/{media.id}/preview",
            "reason": str(region.error or ""),
        })
    worker_status = face_worker.status()
    stage8_state = str(worker_status.get("stage8_state") or "pending")
    stage8_messages = {
        "pending": "Полный ИИ-анализ лиц ещё не начат",
        "processing": "Идёт полный ИИ-анализ и группировка лиц...",
        "completed": "Все лица проанализированы и сгруппированы ИИ",
        "failed": "Полный ИИ-анализ лиц завершился с ошибками. Повторите обработку ошибок.",
    }
    return {
        "enabled":bool(settings.enable_face_detection),
        "profiles":people,
        "singles":singles,
        "poor_quality":poor_quality,
        "total_profiles":len(people),
        "total_singles":len(singles),
        "total_poor_quality":len(poor_quality),
        "poor_quality_truncated":len(poor_quality) >= 500,
        "stage8_status": {
            "state": stage8_state,
            "message": stage8_messages.get(stage8_state, stage8_messages["pending"]),
            "active": bool(worker_status.get("stage8_active")),
        },
        "worker":worker_status,
    }


@router.get('/faces/profiles/{profile_id}/regions')
def face_profile_regions(
    profile_id:int,
    request:Request,
    after:int=Query(0,ge=0),
    limit:int=Query(48,ge=1,le=100),
    view:str=Query("faces",pattern="^(faces|media)$"),
    actor:User=Depends(require_user),
    db:Session=Depends(get_db),
):
    profile=db.get(FaceProfile,profile_id)
    if not profile: raise HTTPException(404,"Профиль человека не найден.")
    stmt=select(FaceRegion,MediaFile).join(MediaFile,MediaFile.id==FaceRegion.file_id).where(
        FaceRegion.profile_id==profile_id,
        FaceRegion.status=="clustered",
        FaceRegion.id>after,
        MediaFile.is_missing.is_(False),
        MediaFile.is_hidden.is_(False),
    ).order_by(FaceRegion.id).limit(limit*4)
    rows=db.execute(stmt).all()
    items=[]
    cursor=after
    session_id=_current_session(request)
    for region,media in rows:
        cursor=region.id
        if media_adult_state(db,media,actor,session_id)!="safe":
            continue
        media_payload=media_dict(media)
        face_thumbnail_url=None
        if region.thumbnail_path:
            try:
                face_thumbnail_path=(resolve_data_path(settings.data_dir).resolve()/Path(region.thumbnail_path)).resolve()
                face_thumbnail_path.relative_to(resolve_data_path(settings.data_dir).resolve())
                if face_thumbnail_path.is_file() and face_thumbnail_path.stat().st_size>128:
                    face_thumbnail_url=f"/api/faces/regions/{region.id}/thumbnail"
            except (OSError,ValueError):
                face_thumbnail_url=None
        if not face_thumbnail_url:
            face_thumbnail_url=media_payload.get("thumbnail_url") or f"/api/media/{media.id}/preview"
        items.append({
            "id":region.id,
            "file_id":media.id,
            "name":media.name,
            "media_type":media.media_type,
            "taken_at":media.taken_at.isoformat() if media.taken_at else None,
            "frame_time":region.frame_time,
            "x":region.x,"y":region.y,"width":region.width,"height":region.height,
            "score":region.score,
            "is_verified":bool(region.is_verified),
            "thumbnail_url":face_thumbnail_url,
            "media_thumbnail_url":media_payload.get("thumbnail_url"),
            "content_url":media_payload.get("content_url"),
            "media":media_payload if view=="media" else None,
        })
        if len(items)>=limit: break
    return {
        "items":items,
        "next_cursor":cursor if rows and (len(rows)>=limit*4 or len(items)>=limit) else None,
        "has_more":bool(rows and (len(rows)>=limit*4 or len(items)>=limit)),
        "limit":limit,
    }


@router.get('/faces/regions/{region_id}/thumbnail')
def face_region_thumbnail(region_id:int,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    region=db.get(FaceRegion,region_id)
    if not region or not region.thumbnail_path: raise HTTPException(404,"Кроп лица не найден.")
    media=db.get(MediaFile,region.file_id)
    if not media or media.is_missing or media.is_hidden: raise HTTPException(404,"Медиафайл недоступен.")
    if media_adult_state(db,media,actor,_current_session(request))!="safe":
        raise HTTPException(404,"Медиафайл недоступен.")
    root=resolve_data_path(settings.data_dir).resolve()
    path=(root/Path(region.thumbnail_path)).resolve()
    try: path.relative_to(root)
    except ValueError: raise HTTPException(400,"Недопустимый путь к миниатюре.")
    if not path.is_file(): raise HTTPException(404,"Файл миниатюры отсутствует.")
    return FileResponse(path,media_type="image/jpeg",headers={"Cache-Control":"private, max-age=86400"})


@router.patch('/faces/profiles/{profile_id}')
@_face_mutation_guard
def rename_face_profile(profile_id:int,payload:dict,background_tasks:BackgroundTasks,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    profile=db.get(FaceProfile,profile_id)
    if not profile: raise HTTPException(404,"Профиль человека не найден.")
    name=str(payload.get("name") or "").strip()
    if not name or len(name)>120: raise HTTPException(400,"Имя должно содержать от 1 до 120 символов.")
    profile.name=name
    profile.manual_name=True
    profile.updated_at=datetime.utcnow()
    db.commit()
    media_ids=db.scalars(select(FaceRegion.file_id).where(FaceRegion.profile_id==profile_id).distinct()).all()
    background_tasks.add_task(_sync_person_index,profile_id,name,media_ids)
    moved=face_worker.recompute_and_reevaluate([profile_id])
    return {"ok":True,"id":profile.id,"name":profile.name,"manual_name":True,
            "reevaluated":moved,"sync_queued":True,"synced_media":len(media_ids)}


@router.post('/faces/profiles/{profile_id}/verify')
@_face_mutation_guard
def verify_face_regions(profile_id:int,payload:dict,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    profile=db.get(FaceProfile,profile_id)
    if not profile: raise HTTPException(404,"Профиль человека не найден.")
    ids=payload.get("region_ids") or []
    ids=list({int(value) for value in ids if str(value).isdigit()})
    if not ids: raise HTTPException(400,"Не выбраны лица для подтверждения.")
    rows=db.scalars(select(FaceRegion).where(FaceRegion.id.in_(ids),FaceRegion.profile_id==profile_id)).all()
    for row in rows:
        row.is_verified=True
    recompute_profile_centroid(db,profile)
    db.commit()
    moved=face_worker.recompute_and_reevaluate([profile_id])
    return {"ok":True,"updated":len(rows),"reevaluated":moved}


@router.post('/faces/regions/move')
@_face_mutation_guard
def move_face_regions(payload:dict,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    ids=payload.get("region_ids") or []
    ids=list({int(value) for value in ids if str(value).isdigit()})
    if not ids: raise HTTPException(400,"Не выбраны лица для переназначения.")
    rows=db.scalars(select(FaceRegion).where(FaceRegion.id.in_(ids))).all()
    if len(rows)!=len(ids): raise HTTPException(404,"Некоторые выбранные лица уже удалены.")
    source_ids={int(row.profile_id) for row in rows if row.profile_id}
    target_id=payload.get("target_profile_id")
    if target_id is not None:
        target=db.get(FaceProfile,int(target_id))
        if not target: raise HTTPException(404,"Целевой профиль не найден.")
    else:
        new_name=str(payload.get("new_name") or "").strip()
        if not new_name: raise HTTPException(400,"Для нового профиля укажи имя.")
        target=create_face_profile(db,new_name,manual_name=True)
    for row in rows:
        row.profile_id=target.id
        row.status="clustered"
        row.is_verified=True
        row.is_single=False
    for source_id in source_ids:
        source=db.get(FaceProfile,source_id)
        if source: recompute_profile_centroid(db,source)
    recompute_profile_centroid(db,target)
    db.commit()
    moved=face_worker.recompute_and_reevaluate(list(source_ids|{target.id}))
    return {"ok":True,"target_profile_id":target.id,"moved":len(rows),"reevaluated":moved}


@router.post('/faces/profiles/merge')
@_face_mutation_guard
def merge_face_profiles(payload:dict,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    source_id=int(payload.get("source_profile_id") or 0)
    target_id=int(payload.get("target_profile_id") or 0)
    if not source_id or not target_id or source_id==target_id:
        raise HTTPException(400,"Выбери два разных профиля.")
    source=db.get(FaceProfile,source_id)
    target=db.get(FaceProfile,target_id)
    if not source or not target: raise HTTPException(404,"Один из профилей не найден.")
    rows=db.scalars(select(FaceRegion).where(FaceRegion.profile_id==source_id)).all()
    for row in rows:
        row.profile_id=target_id
        row.is_verified=True
        row.status="clustered"
        row.is_single=False
    if not target.manual_name and source.manual_name:
        target.name=source.name
        target.manual_name=True
    db.delete(source)
    recompute_profile_centroid(db,target)
    db.commit()
    moved=face_worker.recompute_and_reevaluate([target_id])
    return {"ok":True,"merged":source_id,"into":target_id,"moved":len(rows),"reevaluated":moved}


@router.post('/faces/regions/ignore')
@_face_mutation_guard
def ignore_face_regions(payload:dict,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    ids=payload.get("region_ids") or []
    ids=list({int(value) for value in ids if str(value).isdigit()})
    if not ids: raise HTTPException(400,"Не выбраны лица для удаления.")
    rows=db.scalars(select(FaceRegion).where(FaceRegion.id.in_(ids))).all()
    affected_profiles={int(row.profile_id) for row in rows if row.profile_id}
    for row in rows:
        db.add(IgnoredFace(
            file_id=row.file_id,frame_time=row.frame_time,x=row.x,y=row.y,
            width=row.width,height=row.height
        ))
        media=db.get(MediaFile,row.file_id)
        db.delete(row)
        if media:
            media.face_count=max(0,int(media.face_count or 0)-1)
    for profile_id in affected_profiles:
        profile=db.get(FaceProfile,profile_id)
        if profile: recompute_profile_centroid(db,profile)
    db.commit()
    moved=face_worker.recompute_and_reevaluate(list(affected_profiles)) if affected_profiles else 0
    return {"ok":True,"ignored":len(rows),"reevaluated":moved}


@router.post('/faces/re-evaluate')
@_face_mutation_guard
def reevaluate_faces(actor:User=Depends(require_admin)):
    try:
        moved=face_worker.recompute_and_reevaluate()
        return {"ok":True,"moved":moved,"message":f"Эталонные векторы пересчитаны; переназначено одиночных лиц: {moved}."}
    except Exception as exc:
        raise HTTPException(500,f"Не удалось пересчитать группы: {exc}")


@router.post('/faces/rescan')
@_face_mutation_guard
def rescan_faces(actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    if not settings.enable_face_detection:
        raise HTTPException(409,"Сначала включи «Обнаружение лиц» в настройках анализа.")
    # Keep user-confirmed assignments and the permanent ignore list. Remove
    # only old/unverified automatic detections and rebuild them with YuNet.
    db.query(FaceRegion).filter(
        FaceRegion.is_verified.is_(False),
        or_(
            FaceRegion.profile_id.is_(None),
            FaceRegion.profile_id.not_in(select(FaceProfile.id).where(FaceProfile.manual_name.is_(True))),
        ),
    ).delete(synchronize_session=False)
    for profile in db.scalars(select(FaceProfile).where(FaceProfile.manual_name.is_(False))).all():
        if db.scalar(select(FaceRegion.id).where(FaceRegion.profile_id==profile.id).limit(1)) is None:
            db.delete(profile)
    queued=face_worker.enqueue_all(db)
    return {"ok":True,"queued":queued,"message":f"Очередь YuNet создана для {queued} файлов. Подтверждённые лица и список игнорирования сохранены."}


@router.post('/faces/retry-errors')
@_face_mutation_guard
def retry_face_errors(actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    count=db.query(FaceRegion).filter(FaceRegion.status=="error").update(
        {"status":"detected","error":""},synchronize_session=False
    )
    scan_count=db.query(FaceScanJob).filter(FaceScanJob.status=="error").update(
        {"status":"pending","error":""},synchronize_session=False
    )
    db.commit()
    face_worker.wake()
    return {"ok":True,"queued":count+scan_count,"regions":count,"files":scan_count}


@router.get('/faces/worker/status')
def face_worker_status(actor:User=Depends(require_user)):
    return face_worker.status()

@router.get('/faces/settings')
def get_face_recognition_settings_api(actor:User=Depends(require_user)):
    from app.services.face_recognition_settings import get_face_recognition_settings
    return get_face_recognition_settings(refresh=True)


@router.put('/faces/settings')
def update_face_recognition_settings_api(payload:dict, actor:User=Depends(require_admin)):
    from app.services.face_recognition_settings import save_face_recognition_settings
    from app.services.policy import save_config
    try:
        updated = save_face_recognition_settings(payload)
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc

    # Keep the existing stage-8 master switch compatible with older clients.
    settings.enable_face_detection = bool(updated["enabled"])
    save_config(overrides={"enable_face_detection": bool(updated["enabled"])})
    _publish_settings_updated(updated.keys(), source="face_recognition")
    return updated


@router.post('/faces/settings/reset')
def reset_face_recognition_settings_api(actor:User=Depends(require_admin)):
    from app.services.face_recognition_settings import reset_face_recognition_settings
    from app.services.policy import save_config
    updated = reset_face_recognition_settings()
    settings.enable_face_detection = bool(updated["enabled"])
    save_config(overrides={"enable_face_detection": bool(updated["enabled"])})
    _publish_settings_updated(updated.keys(), source="face_recognition_reset")
    return updated


@router.post('/faces/recluster')
@_face_mutation_guard
def start_face_recluster(background_tasks:BackgroundTasks, actor:User=Depends(require_admin)):
    state = face_worker.status().get("recluster") or {}
    if state.get("running"):
        return {"started": False, "message": "Пересборка кластеров уже выполняется.", "status": state}
    background_tasks.add_task(face_worker.recluster_existing)
    return {
        "started": True,
        "message": "Пересборка кластеров запущена на сохранённых эмбеддингах — без повторной детекции и AdaFace.",
    }


@router.post('/chat')
async def memory_chat(payload:dict,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    question=str(payload.get('message','')).strip()
    if len(question)<2: raise HTTPException(400,'Напиши вопрос')
    # Retrieval first; the model only sees already indexed local metadata, never entire folders.
    try:
        result=await search(question,request=request,actor=actor,db=db)
        snippets=[]
        for item in result['items'][:18]:
            snippets.append(f"ID {item['id']} | {item['name']} | дата {item['taken_at']} | {item['description']} | OCR {item['ocr_text'][:500]} | речь {item['transcript'][:700]}")
        context='\n'.join(snippets) or 'По локальному индексу ничего не найдено.'
        prompt=("Ты помощник по личной медиатеке. Отвечай строго по найденным материалам. "
                "Не выдумывай факты и даты. Если данных мало, прямо скажи об этом. "
                "Указывай ID файлов в квадратных скобках, например [ID 12].\n\n"+context+"\n\nВопрос: "+question)
        answer=await OllamaService().generate(prompt)
        return {"answer":answer,"items":result['items'][:18],"semantic_enabled":result['semantic_enabled']}
    except Exception as exc:
        raise HTTPException(502,f'Не удалось выполнить AI-запрос: {exc}')


@router.get('/backups', dependencies=[Depends(require_admin)])
def get_backup_status():
    return backup_service.status()


@router.post('/backups/config', dependencies=[Depends(require_admin)])
def save_backup_config(payload: dict):
    try:
        result = backup_service.save(payload)
        _publish_settings_updated(("backup.enabled", "backup.destination", "backup.interval_hours", "backup.encrypt", "backup.retention_count"), source="backups")
        return result
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc))


@router.post('/backups/create', dependencies=[Depends(require_admin)])
def create_backup(payload: dict):
    password = str(payload.get('password') or '') or None
    try:
        return backup_service.create(password=password)
    except (ValueError, RuntimeError, OSError) as exc:
        raise HTTPException(400, str(exc))


@router.get('/modules')
def modules_status():
    return module_registry.scan()

@router.get('/modules/siglip/status')
def siglip_module_status(actor:User=Depends(require_user)):
    from app.services.siglip import siglip_encoder
    scan=module_registry.scan()
    module=next((item for item in scan.get('modules',[]) if item.get('id')=='siglip'),{})
    return {'module':module,'encoder':siglip_encoder.status(),'installation':module_registry.install_state.get('siglip',{})}

@router.post('/modules/siglip/check', dependencies=[Depends(require_admin)])
async def siglip_module_check():
    from app.services.siglip import siglip_encoder
    return await asyncio.to_thread(siglip_encoder.diagnose)

@router.post('/modules/scan', dependencies=[Depends(require_admin)])
def modules_scan():
    return module_registry.scan(deep=True)

@router.patch('/modules/{module_id}', dependencies=[Depends(require_admin)])
def modules_update(module_id: str, payload: dict):
    try:
        result=module_registry.update(module_id, payload)
        _publish_settings_updated(payload.keys(), source=f"module:{module_id}")
        if module_id=='ollama':processor.ai.base=str(module_registry.state.get('ollama_url') or settings.ollama_url).rstrip('/')
        if module_id=='siglip' and payload.get('enabled') is False:
            from app.services.siglip import siglip_encoder
            siglip_encoder.unload()
        return result
    except ValueError as exc: raise HTTPException(400, str(exc))

@router.post('/modules/{module_id}/install', dependencies=[Depends(require_admin)])
async def modules_install(module_id: str):
    from app.services.realtime import hub
    def emit(line):
        hub.publish_threadsafe({'type':'module.install.log','module_id':module_id,'line':str(line)})
        hub.publish_threadsafe({'type':'module.install.progress','module_id':module_id,'installation':{k:v for k,v in module_registry.install_state.get(module_id,{}).items() if k in {'status','progress','eta_seconds','phase','error','updated_at'}}})
    emit(f'Подготовка установки модуля {module_id}…')
    try:
        result = await asyncio.to_thread(module_registry.install, module_id, emit)
        emit(f'Установка {module_id} завершена успешно.')
        hub.publish_threadsafe({'type':'module.install.done','module_id':module_id,'ok':True})
        return result
    except ValueError as exc:
        emit(f'ОШИБКА: {exc}'); hub.publish_threadsafe({'type':'module.install.done','module_id':module_id,'ok':False})
        raise HTTPException(400, str(exc))
    except Exception as exc:
        emit(f'ОШИБКА: {exc}'); hub.publish_threadsafe({'type':'module.install.done','module_id':module_id,'ok':False})
        raise HTTPException(500, f'Не удалось установить модуль: {exc}')

@router.delete('/modules/{module_id}', dependencies=[Depends(require_admin)])
def modules_uninstall(module_id: str):
    try: return module_registry.uninstall(module_id)
    except ValueError as exc: raise HTTPException(400, str(exc))
    except Exception as exc: raise HTTPException(500, f'Не удалось удалить модуль из окружения проекта: {exc}')@router.get('/health')
def health():
    return {"ok":True,"service":"GraphSieve","version":"0.17.100"}

@router.get('/dashboard')
def dashboard(request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    count=lambda stmt: db.scalar(stmt) or 0
    media_filters=[MediaFile.is_hidden.is_(False)]
    catalog_filters=[]
    if actor.role!='owner':
        # Do not leak protected-media counts through aggregate dashboard cards.
        patterns=('%18+%','%18 plus%','%nsfw%','%adult%','%xxx%','%эротик%','%порно%','%для взрослых%')
        group_marker=or_(Group.is_adult.is_(True), *[expr for pattern in patterns for expr in (
            Group.name.ilike(pattern),Group.description.ilike(pattern),Group.rules.ilike(pattern),Group.auto_created_from.ilike(pattern))])
        protected_ids=select(GroupFile.file_id).join(Group,GroupFile.group_id==Group.id).where(group_marker)
        path_marker=or_(*[MediaFile.path.ilike(pattern) for pattern in patterns])
        media_filters=[MediaFile.is_adult.is_(False),MediaFile.adult_classification!='suspected',
                       ~MediaFile.id.in_(protected_ids),or_(MediaFile.adult_source=='reviewed',~path_marker)]
        catalog_filters=[~or_(*[Catalog.path.ilike(pattern) for pattern in patterns])]

    def media_count(*criteria):
        stmt=select(func.count(MediaFile.id)).where(*media_filters,*criteria)
        return count(stmt)
    total=media_count()
    completed=media_count(MediaFile.status=='completed')
    pending=media_count(MediaFile.status.in_(['pending','queued']))
    processing=media_count(MediaFile.status=='processing')
    errors=media_count(MediaFile.status=='error')
    photos=media_count(MediaFile.media_type=='image')
    videos=media_count(MediaFile.media_type=='video')
    size=count(select(func.sum(MediaFile.size)).where(*media_filters))
    catalogs=count(select(func.count(Catalog.id)).where(*catalog_filters))
    if actor.role=='owner':
        groups=count(select(func.count(Group.id)))
    else:
        groups=sum(1 for g in db.scalars(select(Group)).all() if group_adult_state(db,g,actor,_current_session(request))=='safe')
    safe_media_ids=select(MediaFile.id).where(*media_filters)
    visible_event_ids=select(MediaEvent.event_id).where(MediaEvent.file_id.in_(safe_media_ids)).distinct()
    events=count(select(func.count(Event.id)).where(Event.id.in_(visible_event_ids)))
    faces=count(select(func.sum(MediaFile.face_count)).where(*media_filters))
    duplicates=media_count(MediaFile.duplicate_of.is_not(None))
    return {"total":total,"completed":completed,"pending":pending,"processing":processing,"errors":errors,"photos":photos,"videos":videos,
        "size":size,"catalogs":catalogs,"groups":groups,"events":events,"faces":faces,"duplicates":duplicates,
        "processor":{"running":processor.running,"paused":processor.paused,"stop_requested":processor.stop_requested,"current":processor.current}}

@router.get('/system')
def system_info():
    import shutil
    data=resolve_data_path(settings.data_dir)
    total,used,free=shutil.disk_usage(data if data.exists() else data.parent)
    hardware={"cpu_percent":None,"ram_total":None,"ram_available":None,"ram_percent":None,"gpu":None}
    try:
        import psutil
        memory=psutil.virtual_memory()
        hardware.update({"cpu_percent":psutil.cpu_percent(interval=None),"ram_total":memory.total,"ram_available":memory.available,"ram_percent":memory.percent})
    except Exception: pass
    try:
        from app.services.resource_scheduler import scheduler
        snapshot=scheduler.snapshot(force=True)
        if snapshot.gpu_name:
            hardware['gpu']={"name":snapshot.gpu_name,"utilization_percent":snapshot.gpu_utilization_percent,
                             "memory_used_mb":snapshot.gpu_used_mb,"memory_total_mb":snapshot.gpu_total_mb}
    except Exception: pass
    return {"data_dir":str(data),"qdrant_mode":processor.vectors.mode,"qdrant_collection":processor.vectors.collection_name,"graph":processor.graph.overview(),"disk":{"total":total,"used":used,"free":free},
        "hardware":hardware,"ollama_url":settings.ollama_url,"qdrant_local":settings.qdrant_local}

@router.get('/system/database-performance', dependencies=[Depends(require_admin)])
def get_database_performance_settings(actor:User=Depends(require_admin)):
    return {
        "settings": load_database_settings(),
        "storage": database_storage_stats(),
        "graph_resync": graph_resync_status(),
    }


@router.post('/system/database-performance', dependencies=[Depends(require_admin)])
def update_database_performance_settings(payload:dict, actor:User=Depends(require_admin)):
    try:
        updated = save_database_settings(payload)
        _publish_settings_updated(updated.keys() if isinstance(updated, dict) else payload.keys(), source="database_performance")
        # Apply a changed cache_size to new SQLite connections immediately.
        from app.db.database import engine
        engine.dispose()
        warning = ""
        try:
            processor.vectors.apply_collection_settings()
        except Exception as exc:
            warning = f"Настройки сохранены, но параметры коллекции Qdrant применятся при следующем подключении: {exc}"
        return {
            "settings": updated,
            "storage": database_storage_stats(),
            "warning": warning,
        }
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc))


@router.post('/system/database-performance/optimize', dependencies=[Depends(require_admin)])
def optimize_database_performance(actor:User=Depends(require_admin)):
    if processor.running:
        raise HTTPException(409, "Перед обслуживанием баз данных приостанови обработку медиа.")
    try:
        from app.services.graph_intelligence import graph_intelligence
        if graph_intelligence.status().get("active"):
            raise HTTPException(409, "Дождись завершения построения AI-графа перед обслуживанием баз данных.")
    except HTTPException:
        raise
    except Exception:
        pass
    try:
        result = optimize_database_storage()
        return result
    except Exception as exc:
        raise HTTPException(503, f"Не удалось выполнить обслуживание БД: {exc}") from exc


@router.get('/system/database-performance/graph-resync', dependencies=[Depends(require_admin)])
def get_database_graph_resync_status(actor:User=Depends(require_admin)):
    return graph_resync_status()


@router.post('/system/database-performance/graph-resync', dependencies=[Depends(require_admin)])
def start_database_graph_resync(background_tasks:BackgroundTasks, actor:User=Depends(require_admin)):
    current = graph_resync_status()
    if current.get("running"):
        return {"started": False, "message": "Синхронизация графа уже выполняется.", "status": current}
    try:
        from app.services.graph_intelligence import graph_intelligence
        if graph_intelligence.status().get("active"):
            raise HTTPException(409, "Сначала останови построение AI-графа.")
    except HTTPException:
        raise
    except Exception:
        pass
    if processor.running:
        raise HTTPException(409, "Сначала приостанови обработку медиа, чтобы граф и SQLite не менялись одновременно.")
    if not mark_graph_resync_queued():
        return {"started": False, "message": "Синхронизация графа уже выполняется.", "status": graph_resync_status()}
    background_tasks.add_task(rebuild_graph_background)
    return {"started": True, "message": "Пересинхронизация Kùzu с SQLite запущена.", "status": graph_resync_status()}




@router.get('/system/analytics/settings', dependencies=[Depends(require_admin)])
def system_analytics_settings():
    """Read local opt-in analytics controls and the coarse hardware profile."""
    return get_analytics_settings(refresh_hardware=True)


@router.post('/system/analytics/settings', dependencies=[Depends(require_admin)])
async def save_system_analytics_settings(request: Request):
    payload = await request.json()
    if not isinstance(payload, dict):
        raise HTTPException(400, "Ожидается объект настроек аналитики.")
    saved = save_analytics_settings(payload)
    _publish_settings_updated(saved.keys() if isinstance(saved, dict) else payload.keys(), source="analytics")
    return saved


@router.get('/system/analytics/summary', dependencies=[Depends(require_admin)])
def system_analytics_summary():
    """Return size/duration-bucket aggregates; individual file activity is not stored."""
    return analytics_summary()


@router.post('/system/analytics/reset', dependencies=[Depends(require_admin)])
def reset_system_analytics():
    """Clear local timing samples and reset the ETA history cutoff."""
    try:
        result = reset_analytics_data()
        logger.info(
            "[SYSTEM_EVENT] Local analytics reset: processing_samples=%s update_records=%s reset_at=%s",
            result.get("processing_samples_cleared", 0),
            result.get("update_records_cleared", 0),
            result.get("performance_reset_at", ""),
        )
        return result
    except Exception as exc:
        logger.exception("Could not reset local analytics.")
        raise HTTPException(500, "Не удалось сбросить локальную аналитику.") from exc

@router.get('/system/service')
def system_service():
    state = _read_service_state()
    # This request is served by this backend process: even when an old state.json
    # cannot be matched to its PID, the backend is definitely alive right now.
    current_backend_pid = os.getpid()
    backend_alive = True
    frontend_pid = state.get('frontend_pid')
    frontend_alive = bool(state.get('frontend_alive'))
    if not frontend_alive:
        frontend_pid = _find_verified_service_pid('frontend')
        frontend_alive = frontend_pid is not None
    manager_alive = bool(state.get('manager_alive'))
    return {
        'running': True,
        'stopping': bool(state.get('stopping')),
        'restart_requested': bool(state.get('restart_requested')),
        'manager_alive': manager_alive,
        'backend_alive': backend_alive,
        'frontend_alive': frontend_alive,
        'orphaned': bool(not manager_alive and (backend_alive or frontend_alive)),
        'manager_pid': state.get('manager_pid'),
        'backend_pid': current_backend_pid,
        'frontend_pid': frontend_pid,
        'ollama_pid': state.get('ollama_pid'),
        'started_at': state.get('started_at'),
        'error': state.get('error'),
        'logs': {
            'service': str(_service_dir() / 'service.log'),
            'backend': str(_service_dir() / 'backend.log'),
            'frontend': str(_service_dir() / 'frontend.log'),
        },
    }


@router.post('/system/shutdown', dependencies=[Depends(require_admin)])
async def shutdown_background_service():
    state = _read_service_state()
    service_dir = _service_dir()
    service_dir.mkdir(parents=True, exist_ok=True)

    # Always signal the supervisor. Do not make shutdown depend on psutil being able
    # to inspect a Windows pythonw.exe command line: the API route itself proves that
    # this project backend is running and authorised this request.
    (service_dir / 'stop.request').write_text('requested\n', encoding='ascii')
    (service_dir / 'restart.request').unlink(missing_ok=True)
    try:
        processor.stop()
    except Exception:
        pass

    backend_pid = os.getpid()
    frontend_pid = state.get('frontend_pid')
    if not state.get('frontend_alive'):
        frontend_pid = _find_verified_service_pid('frontend') or frontend_pid

    # The supervisor normally stops both children itself. This delayed backstop
    # runs only if this backend is still alive after the supervisor's grace period;
    # it terminates the matching Vite tree and then exits this backend process.
    loop = asyncio.get_running_loop()
    loop.call_later(6.0, _cleanup_orphaned_stack, frontend_pid, backend_pid, True)
    return {
        'ok': True,
        'stopping': True,
        'orphaned': not bool(state.get('manager_alive')),
        'message': 'Команда остановки принята. Диспетчер завершает backend и frontend; включён резервный контроль остановки.',
    }



def _recovery_preferences_path() -> Path:
    path = _service_dir() / "recovery.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _recovery_preferences() -> dict:
    defaults = {"auto_restart_after_crash": False}
    try:
        raw = json.loads(_recovery_preferences_path().read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            defaults.update(raw)
    except Exception:
        pass
    defaults["auto_restart_after_crash"] = bool(defaults.get("auto_restart_after_crash", False))
    return defaults


@router.get('/system/notifications')
def get_system_notification_settings():
    return get_notification_settings()


@router.post('/system/notifications', dependencies=[Depends(require_admin)])
def update_system_notification_settings(payload: dict):
    try:
        saved = save_notification_settings(payload or {})
        _publish_settings_updated(saved.keys() if isinstance(saved, dict) else ("enabled",), source="system_notifications")
        return {"saved": True, **saved}
    except Exception as exc:
        logger.exception("Could not save Windows notification preferences.")
        raise HTTPException(500, "Не удалось сохранить настройки уведомлений Windows.") from exc


@router.get('/system/recovery')
def get_recovery_settings():
    return _recovery_preferences()


@router.post('/system/recovery', dependencies=[Depends(require_admin)])
def save_recovery_settings(payload: dict):
    value = {
        "auto_restart_after_crash": bool(payload.get("auto_restart_after_crash", False)),
    }
    path = _recovery_preferences_path()
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    _publish_settings_updated(value.keys(), source="recovery")
    return {"saved": True, **value}


@router.get('/system/logs', dependencies=[Depends(require_admin)])
def get_system_logs(
    source: str = "all",
    level: str = "problems",
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    allowed_sources = {"all", "service", "backend", "frontend", "watchdog", "ollama", "explorer"}
    allowed_levels = {"all", "problems", "critical", "crash", "error", "warning", "event", "info", "debug"}
    if source not in allowed_sources or level not in allowed_levels:
        raise HTTPException(400, "Неизвестный фильтр журнала.")
    paths = {
        "service": _service_dir() / "service.log",
        "backend": _service_dir() / "backend.log",
        "frontend": _service_dir() / "frontend.log",
        "watchdog": _service_dir() / "watchdog.log",
        "ollama": _service_dir() / "ollama.log",
        "explorer": _service_dir() / "explorer-bridge.log",
    }
    selected = paths if source == "all" else {source: paths[source]}
    rows = []
    markers = {
        "critical": ("CRITICAL", "FATAL", "PANIC"),
        "crash": ("CRASH", "UNEXPECTEDLY", "ACCESS VIOLATION", "SEGMENTATION", "SEGFAULT", "EXITED UNEXPECTEDLY", "CHILD PROCESS EXITED"),
        "error": ("ERROR", "EXCEPTION", "TRACEBACK", "FAILED", "FAILURE"),
        "warning": ("WARNING", "WARN"),
        "event": ("[SYSTEM_EVENT]", "SYSTEM_EVENT", "SYSTEM EVENT:"),
        "debug": ("DEBUG",),
    }
    from app.services.system_logs import split_system_log_line

    for name, path in selected.items():
        # Include rotated generations as well as the active file; older generations come first.
        generations = [path.with_name(path.name + f".{index}") for index in range(4, 0, -1)] + [path]
        for generation in generations:
            try:
                lines = generation.read_text(encoding="utf-8", errors="replace").splitlines()
            except FileNotFoundError:
                continue
            except Exception as exc:
                rows.append({"source": name, "level": "error", "timestamp": None, "message": f"Не удалось прочитать лог: {exc}"})
                continue
            for line in lines:
                timestamp, display_message = split_system_log_line(line)
                upper = line.upper()
                detected = next((key for key, tokens in markers.items() if any(token in upper for token in tokens)), "info")
                include = (
                    level == "all"
                    or detected == level
                    or (level == "problems" and detected in {"critical", "crash", "error", "warning", "event"})
                )
                if include:
                    rows.append({
                        "source": name,
                        "level": detected,
                        "timestamp": timestamp,
                        "message": display_message,
                    })
    # The API returns newest entries first so the client can request older pages by offset.
    rows.reverse()
    total = len(rows)
    page = rows[offset:offset + limit]
    return {
        "items": page,
        "count": len(page),
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(page) < total,
        "sources": {name: str(path) for name, path in paths.items()},
        "updated_at": time.time(),
    }


@router.post('/system/logs/frontend')
def ingest_frontend_log(payload: dict):
    """Persist browser warnings/errors in frontend.log without accepting arbitrary log levels."""
    level = str(payload.get("level") or "error").strip().lower()
    if level not in {"warning", "error", "critical", "crash"}:
        raise HTTPException(400, "Frontend-журнал принимает только предупреждения, ошибки и вылеты.")
    event_type = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(payload.get("event") or "browser").strip())[:48]
    raw_message = str(payload.get("message") or "Пустое сообщение frontend")[:9000]
    raw_stack = str(payload.get("stack") or "")[:12000]
    message = raw_message + ("\n" + raw_stack if raw_stack else "")
    # Never persist common credential-like values or URL query parameters from browser errors.
    message = re.sub(
        r"(?i)(authorization|access[_-]?token|refresh[_-]?token|password|secret|api[_-]?key)\s*[:=]\s*[^\s,;]+",
        r"\1=[REDACTED]",
        message,
    )
    message = re.sub(r"(https?://[^\s?]+)\?[^\s]+", r"\1?[REDACTED]", message)
    line = f"{datetime.utcnow().isoformat(timespec='seconds')}Z {level.upper()} frontend.browser.{event_type}: {message}\n"
    try:
        log_path = _service_dir() / "frontend.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with _frontend_log_lock:
            with log_path.open("a", encoding="utf-8", errors="replace") as stream:
                stream.write(line)
                stream.flush()
    except Exception as exc:
        logger.exception("Could not append browser diagnostic to frontend.log")
        raise HTTPException(500, "Не удалось записать frontend-событие в журнал.") from exc
    return {"logged": True, "source": "frontend", "level": level}


def _update_version_tuple(value: str) -> tuple[int, int, int]:
    """Parse stable x.y.z versions consistently; reject malformed manifests."""
    match = re.fullmatch(r"\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?\s*", str(value or ""))
    if not match:
        raise ValueError(f"Некорректный номер версии: {value!r}")
    return tuple(int(part or 0) for part in match.groups())


def _update_state_path() -> Path:
    path = _service_dir() / "update-state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _read_update_state() -> dict:
    try:
        value = json.loads(_update_state_path().read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_update_state(payload: dict) -> dict:
    path = _update_state_path()
    current = _read_update_state()
    current.update(payload)
    temporary = path.with_name(path.name + f".{time.time_ns()}.tmp")
    temporary.write_text(json.dumps(current, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    return current


def _server_rollback_offer(installed_version: str, server_version: str, state: dict | None = None) -> dict | None:
    try:
        from update_recovery import detect_server_rollback
        current_state = state if isinstance(state, dict) else _read_update_state()
        return detect_server_rollback(
            _project_root(),
            installed_version=str(installed_version or "unknown"),
            server_version=str(server_version or "unknown"),
            dismissed_server_version=str(current_state.get("dismissed_server_rollback_version") or ""),
        )
    except Exception:
        logger.warning("Could not inspect last-known-good update rollback metadata", exc_info=True)
        return None


def _update_error_log(limit: int = 120) -> list[str]:
    try:
        from update_recovery import tail_log
        service_dir = _service_dir()
        service_lines = tail_log(service_dir / "service.log", limit)
        backend_lines = tail_log(service_dir / "backend.log", min(60, limit))
        return service_lines + (["--- backend.log ---"] + backend_lines if backend_lines else [])
    except Exception:
        return []


def _update_preferences_path() -> Path:
    path = resolve_data_path(settings.data_dir) / "update_settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _update_preferences() -> dict:
    defaults = {"enabled": True, "mode": "ask"}
    try:
        raw = json.loads(_update_preferences_path().read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            defaults.update(raw)
    except Exception:
        pass
    defaults["enabled"] = bool(defaults.get("enabled", True))
    if defaults.get("mode") not in {"ask", "auto"}:
        defaults["mode"] = "ask"
    return defaults


_UPDATE_PROGRESS_STALE_SECONDS = 180.0


def _update_handoff_process_alive() -> bool:
    """Check for the updater coordinator belonging to this exact checkout."""
    try:
        import psutil
    except ImportError:
        # Fail closed: without process inspection, do not misclassify a live update.
        return True

    project_root = _project_root()
    target = os.path.normcase(str((project_root / "scripts" / "update_handoff.py").resolve())).replace("\\", "/").casefold()
    root = os.path.normcase(str(project_root.resolve())).replace("\\", "/").casefold()
    try:
        for process in psutil.process_iter(["cmdline"]):
            try:
                command = process.info.get("cmdline") or []
                normalized = " ".join(str(part) for part in command).replace("\\", "/").casefold()
                if target in normalized and root in normalized and process.is_running():
                    return True
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
    except Exception:
        logger.warning("Could not inspect update handoff processes", exc_info=True)
        return True
    return False


def _update_progress_age_seconds(progress: dict) -> float:
    try:
        updated = datetime.fromisoformat(str(progress.get("updated_at") or "").replace("Z", "+00:00"))
        return max(0.0, time.time() - updated.timestamp())
    except (TypeError, ValueError, OverflowError):
        return float("inf")


def _reconcile_orphaned_update_progress(progress: dict | None, installed_version: str):
    """Turn an abandoned updater state into a durable terminal error, never a forever spinner."""
    if not isinstance(progress, dict) or str(progress.get("status") or "") not in UPDATE_ACTIVE_STATUSES:
        return progress, None
    age = _update_progress_age_seconds(progress)
    if age < _UPDATE_PROGRESS_STALE_SECONDS or _update_handoff_process_alive():
        return progress, None

    service_dir = _service_dir()
    attempt_id = str(progress.get("attempt_id") or "")
    if not attempt_id:
        return progress, None

    # A terminal result may have been committed immediately before the updater
    # process exited. Prefer that authoritative result over a synthetic failure.
    result_path = service_dir / "update-result.json"
    try:
        existing = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        existing = {}
    if (
        isinstance(existing, dict)
        and str(existing.get("attempt_id") or "") == attempt_id
        and str(existing.get("status") or "") in UPDATE_TERMINAL_STATUSES
    ):
        terminal = str(existing["status"])
        progress = write_update_progress(service_dir, {
            "attempt_id": attempt_id,
            "status": terminal,
            "phase": "completed" if terminal == "completed" else "rollback_completed" if terminal in {"rolled_back", "restored"} else "failed",
            "phase_label": "Обновление завершено" if terminal == "completed" else "Предыдущая версия восстановлена" if terminal in {"rolled_back", "restored"} else "Обновление завершилось ошибкой",
            "message": str(existing.get("message") or "")[:1000],
            "progress_percent": 100 if terminal in {"completed", "rolled_back", "restored"} else None,
        })
        return progress, existing

    attempted_version = str(progress.get("version") or "")
    previous_version = ""
    backup_dir = ""
    handoff_path = service_dir / "update-handoff.json"
    try:
        handoff = json.loads(handoff_path.read_text(encoding="utf-8"))
        attempted_version = str(handoff.get("version") or attempted_version)
        snapshot = handoff.get("snapshot") if isinstance(handoff.get("snapshot"), dict) else {}
        previous_version = str(snapshot.get("previous_version") or "")
        candidate_backup = Path(str(snapshot.get("backup_dir") or "")).resolve()
        updates_root = (_project_root() / ".runtime" / "updates").resolve()
        if candidate_backup.is_dir() and updates_root in candidate_backup.parents:
            backup_dir = str(candidate_backup)
    except (OSError, ValueError, TypeError):
        pass

    finished_at = datetime.now().astimezone().isoformat()
    result = {
        "status": "failed",
        "version": attempted_version or "unknown",
        "installed_version": installed_version,
        "previous_version": previous_version or installed_version,
        "attempted_version": attempted_version or "unknown",
        "attempt_id": attempt_id,
        "rollback_completed": False,
        "rollback_backup": backup_dir,
        "message": (
            "Процесс установщика обновления завершился без конечного результата. "
            "Автоматический откат не подтверждён; резервная копия сохранена. "
            "Перезапусти приложение и открой диагностику обновления."
        ),
        "error_log": _update_error_log(),
        "completed_at": finished_at,
        "reconciled_after_process_exit": True,
        "progress_age_seconds": round(age, 1),
    }
    _write_update_result(result)
    _write_update_state({
        "last_update_status": "failed",
        "last_attempt_id": attempt_id,
        "installed_version": installed_version,
        "previous_version": previous_version or installed_version,
        "attempted_version": attempted_version or "unknown",
        "last_rollback_at": finished_at,
    })
    progress = write_update_progress(service_dir, {
        "attempt_id": attempt_id,
        "status": "failed",
        "phase": "orphaned_update",
        "phase_label": "Установка прервана",
        "message": result["message"],
        "detail": f"Процесс updater не найден; последнее обновление прогресса было {round(age, 1)} с назад. Резервная копия: {backup_dir or 'путь не записан'}.",
        "progress_percent": None,
        "reconciled_after_process_exit": True,
        "completed_at": finished_at,
    })
    logger.error("Abandoned update transaction finalized as failed: attempt_id=%s age=%.1fs backup=%s", attempt_id, age, backup_dir)
    return progress, result


@router.get('/system/updates/progress')
def get_update_progress_for_authenticated_user():
    """Expose the current attempt and its short-lived progress socket to signed-in clients."""
    service_dir = _service_dir()
    progress = read_update_progress(service_dir)
    result = None
    status_ws = None
    if isinstance(progress, dict):
        status = str(progress.get("status") or "")
        try:
            port = int(progress.get("status_ws_port") or 0)
        except (TypeError, ValueError, OverflowError):
            port = 0
        token = str(progress.get("status_ws_token") or "")
        if status in UPDATE_ACTIVE_STATUSES and 1 <= port <= 65535 and len(token) >= 24:
            status_ws = {"port": port, "token": token, "path": "/ws"}
    try:
        candidate = json.loads((service_dir / "update-result.json").read_text(encoding="utf-8"))
        if isinstance(candidate, dict) and candidate.get("status"):
            result = candidate
    except (OSError, ValueError, TypeError):
        pass
    return {
        "update_progress": public_update_progress(progress),
        "update_status_ws": status_ws,
        "last_update": result,
        "current_version": str(json.loads((_project_root() / "version.json").read_text(encoding="utf-8")).get("version") or "unknown"),
    }


@router.get('/system/updates', dependencies=[Depends(require_admin)])
def get_update_settings():
    try:
        current = json.loads((_project_root() / "version.json").read_text(encoding="utf-8"))
    except Exception:
        current = {"version": "unknown", "release_notes": ""}
    installed_version = str(current.get("version") or "unknown")
    preferences = _update_preferences()
    available = None
    cached_manifest = resolve_data_path(settings.data_dir) / "update_available.json"
    try:
        candidate = json.loads(cached_manifest.read_text(encoding="utf-8"))
        candidate_version = str(candidate.get("version", ""))
        if preferences["enabled"] and _update_version_tuple(candidate_version) > _update_version_tuple(installed_version):
            available = candidate
        else:
            cached_manifest.unlink(missing_ok=True)
    except FileNotFoundError:
        pass
    except Exception:
        logger.warning("Ignoring invalid cached GraphSieve update manifest", exc_info=True)
        cached_manifest.unlink(missing_ok=True)

    version_state = _read_update_state()
    server_version = str(version_state.get("server_version") or version_state.get("last_checked_server_version") or "")
    rollback_offer = _server_rollback_offer(installed_version, server_version, version_state) if server_version else None
    if rollback_offer:
        version_state["rollback_offer"] = rollback_offer
    elif version_state.get("rollback_offer"):
        version_state["rollback_offer"] = None

    last_update = None
    try:
        candidate_result = json.loads((_service_dir() / "update-result.json").read_text(encoding="utf-8"))
        if isinstance(candidate_result, dict) and candidate_result.get("status"):
            result_version = str(candidate_result.get("version") or "")
            if candidate_result.get("status") != "completed" or not result_version or _update_version_tuple(result_version) == _update_version_tuple(installed_version):
                last_update = candidate_result
                if candidate_result.get("status") in {"failed", "rolled_back"} and not candidate_result.get("diagnostics_acknowledged_at"):
                    if not candidate_result.get("error_log"):
                        candidate_result["error_log"] = _update_error_log()
                    last_update = candidate_result
    except Exception:
        logger.warning("Could not read the last GraphSieve update result", exc_info=True)

    # The durable version-state is committed before the short-lived handoff
    # marker is removed. Reconcile from it if Windows stopped between those writes.
    terminal_status = str(version_state.get("last_update_status") or "")
    progress_before_state = read_update_progress(_service_dir())
    progress_attempt_before_state = str((progress_before_state or {}).get("attempt_id") or "")
    progress_is_active_before_state = str((progress_before_state or {}).get("status") or "") in UPDATE_ACTIVE_STATUSES
    state_attempt = str(version_state.get("last_attempt_id") or "")
    state_matches_active_progress = not (
        progress_is_active_before_state
        and progress_attempt_before_state
        and state_attempt
        and progress_attempt_before_state != state_attempt
    )
    if terminal_status in {"completed", "rolled_back", "failed", "restored"} and state_matches_active_progress:
        result_is_pending = not isinstance(last_update, dict) or last_update.get("status") in {"installing", "rolling_back"}
        result_attempt = str((last_update or {}).get("attempt_id") or "")
        state_attempt = str(version_state.get("last_attempt_id") or "")
        if result_is_pending or (state_attempt and result_attempt and state_attempt != result_attempt):
            installed_state_version = str(version_state.get("installed_version") or installed_version)
            previous_state_version = str(version_state.get("previous_version") or "unknown")
            attempted_state_version = str(version_state.get("attempted_version") or "unknown")
            message_by_status = {
                "completed": f"GraphSieve успешно запущен на версии {installed_state_version}. Резервная копия предыдущей рабочей версии сохранена.",
                "rolled_back": f"Предыдущая рабочая версия {installed_state_version} восстановлена после ошибки обновления.",
                "failed": "Обновление завершилось ошибкой; автоматическое восстановление требует внимания.",
                "restored": f"По подтверждению восстановлена рабочая версия {installed_state_version}.",
            }
            last_update = {
                "status": terminal_status,
                "version": attempted_state_version if terminal_status == "rolled_back" else installed_state_version,
                "installed_version": installed_state_version,
                "previous_version": previous_state_version,
                "attempted_version": attempted_state_version,
                "server_version": str(version_state.get("server_version") or ""),
                "attempt_id": state_attempt,
                "rollback_completed": terminal_status in {"rolled_back", "restored"},
                "message": message_by_status[terminal_status],
                "completed_at": version_state.get("last_successful_update_at") or version_state.get("last_rollback_at"),
                "error_log": _update_error_log() if terminal_status in {"failed", "rolled_back"} else [],
            }

    # The progress file is durable and owned by the updater process. Prefer
    # its terminal state over stale "installing" markers written by the old API.
    update_progress = read_update_progress(_service_dir())
    if isinstance(last_update, dict) and last_update.get("status") in UPDATE_TERMINAL_STATUSES:
        terminal_attempt = str(last_update.get("attempt_id") or "")
        if update_progress and str(update_progress.get("attempt_id") or "") == terminal_attempt:
            if str(update_progress.get("status") or "") in UPDATE_ACTIVE_STATUSES:
                try:
                    update_progress = write_update_progress(_service_dir(), {
                        "attempt_id": terminal_attempt,
                        "status": str(last_update["status"]),
                        "phase": "completed" if last_update["status"] == "completed" else "rollback_completed" if last_update["status"] == "rolled_back" else "failed",
                        "phase_label": "Обновление завершено" if last_update["status"] == "completed" else "Предыдущая версия восстановлена" if last_update["status"] == "rolled_back" else "Обновление завершилось ошибкой",
                        "message": str(last_update.get("message") or "")[:1000],
                        "progress_percent": 100 if last_update["status"] in {"completed", "rolled_back", "restored"} else None,
                    })
                except Exception:
                    logger.exception("Could not reconcile durable updater progress with terminal update result")
    update_progress, abandoned_result = _reconcile_orphaned_update_progress(update_progress, installed_version)
    if abandoned_result is not None:
        last_update = abandoned_result
        version_state = _read_update_state()

    public_progress = public_update_progress(update_progress)
    status_ws = None
    if update_progress and str(update_progress.get("status") or "") in UPDATE_ACTIVE_STATUSES:
        try:
            progress_age = max(0.0, time.time() - datetime.fromisoformat(
                str(update_progress.get("updated_at") or "").replace("Z", "+00:00")
            ).timestamp())
        except (ValueError, TypeError, OverflowError):
            progress_age = 0.0
        if progress_age < 15 * 60:
            port = int(update_progress.get("status_ws_port") or 0)
            token = str(update_progress.get("status_ws_token") or "")
            if 1 <= port <= 65535 and len(token) >= 24:
                status_ws = {"port": port, "token": token, "path": "/ws"}

    return {
        "settings": preferences,
        "current_version": installed_version,
        "current_release_notes": current.get("release_notes", ""),
        "last_update": last_update,
        "update_progress": public_progress,
        "update_status_ws": status_ws,
        "available_update": available,
        "version_state": version_state,
        "rollback_offer": rollback_offer,
        "check_interval_minutes": 30,
        "check_interval_hours": 0.5,
        "source": "github.com/RomanKarb/GraphSieve",
    }


def _fetch_github_update_manifest(user_agent: str) -> dict:
    """Fetch the latest manifest through GitHub's JSON Contents API with a cache-busting query."""
    import base64
    import urllib.request

    url = "https://api.github.com/repos/RomanKarb/GraphSieve/contents/version.json?ref=main&cachebust={time.time_ns()}"
    request = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "Cache-Control": "no-cache",
        "User-Agent": user_agent,
        "X-GitHub-Api-Version": "2022-11-28",
    })
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = json.loads(response.read().decode("utf-8"))

    manifest = payload
    if isinstance(payload, dict) and payload.get("encoding") == "base64" and isinstance(payload.get("content"), str):
        manifest = json.loads(base64.b64decode(payload["content"]).decode("utf-8"))

    if not isinstance(manifest, dict) or not manifest.get("version"):
        raise ValueError("GitHub вернул некорректный version.json.")
    return manifest


@router.post('/system/updates/check', dependencies=[Depends(require_admin)])
def check_updates_now():
    try:
        manifest = _fetch_github_update_manifest("GraphSieve-Updater")
        if not isinstance(manifest, dict) or not manifest.get("version"):
            raise ValueError("GitHub вернул некорректный version.json.")
        current = json.loads((_project_root() / "version.json").read_text(encoding="utf-8"))
        latest = str(manifest["version"])
        installed = str(current.get("version", "unknown"))
        available = _update_version_tuple(latest) > _update_version_tuple(installed)
        state = _write_update_state({
            "installed_version": installed,
            "server_version": latest,
            "last_checked_server_version": latest,
            "last_checked_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
            "attempted_version": str(_read_update_state().get("attempted_version") or ""),
        })
        rollback_offer = _server_rollback_offer(installed, latest, state)
        state = _write_update_state({"rollback_offer": rollback_offer})
        target = resolve_data_path(settings.data_dir) / "update_available.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        if available and _update_preferences()["enabled"]:
            target.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        else:
            target.unlink(missing_ok=True)
        return {
            "ok": True, "available": available, "current_version": installed,
            "latest_version": latest, "manifest": manifest if available else None,
            "rollback_offer": rollback_offer, "version_state": state,
            "message": (
                f"Доступно обновление {latest}." if available
                else f"GitHub сообщает версию {latest}; установлена {installed}."
            ),
        }
    except Exception as exc:
        raise HTTPException(502, f"Не удалось проверить обновления GitHub: {exc}")


@router.post('/system/updates/rollback', dependencies=[Depends(require_admin)])
async def request_server_rollback(payload: dict):
    if not _read_service_state().get("manager_alive"):
        raise HTTPException(409, "Фоновый диспетчер не найден. Запусти ЗАПУСТИТЬ.bat.")
    async with _UPDATE_APPLY_LOCK:
        try:
            from update_recovery import load_last_good_snapshot
            current = json.loads((_project_root() / "version.json").read_text(encoding="utf-8"))
            installed = str(current.get("version") or "unknown")
            snapshot, recovery = load_last_good_snapshot(_project_root())
            state = _read_update_state()
            server_version = str(state.get("server_version") or state.get("last_checked_server_version") or "")
            offer = _server_rollback_offer(installed, server_version, state)
            requested = str(payload.get("restore_version") or "")
            if not offer or requested != str(offer.get("restore_version") or ""):
                raise HTTPException(409, "Предложение отката устарело или серверная версия уже изменилась. Проверь обновления заново.")
            if _update_version_tuple(str(recovery.get("installed_version"))) != _update_version_tuple(installed):
                raise HTTPException(409, "Текущая версия не совпадает с версией из резервной копии. Откат не запущен.")
            service_dir = _service_dir()
            rollback_marker = service_dir / "rollback.request"
            if rollback_marker.exists() or (service_dir / "update.request").exists():
                raise HTTPException(409, "Другой процесс обновления или отката уже выполняется.")
            attempt_id = f"rollback-{time.time_ns()}"
            marker_payload = {
                "restore_version": requested,
                "installed_version": installed,
                "server_version": server_version,
                "attempt_id": attempt_id,
                "created_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
            }
            _write_update_state({
                "rollback_offer": offer,
                "rollback_pending": True,
                "rollback_attempt_id": attempt_id,
                "last_attempt_id": attempt_id,
                "last_update_status": "rolling_back",
            })
            _write_update_result({
                "status": "rolling_back",
                "version": requested,
                "installed_version": installed,
                "previous_version": requested,
                "attempted_version": str(recovery.get("attempted_version") or installed),
                "server_version": server_version,
                "attempt_id": attempt_id,
                "message": f"Восстанавливается рабочая версия {requested} по твоему подтверждению.",
                "started_at": time.time(),
            })
            await _broadcast_update_installing(requested, {
                "release_notes": "Восстановление последней рабочей версии. База данных и оригиналы медиа не изменяются."
            }, attempt_id, "rollback")
            try:
                processor.stop()
            except Exception:
                logger.warning("Could not stop active processor before rollback; supervisor will stop the stack.", exc_info=True)
            # Publish the rolling_back state before creating the control marker.
            # The supervisor cannot observe the request until all UI metadata is durable.
            temporary_marker = rollback_marker.with_name(rollback_marker.name + f".{time.time_ns()}.tmp")
            try:
                temporary_marker.write_text(json.dumps(marker_payload, ensure_ascii=False, indent=2), encoding="utf-8")
                temporary_marker.replace(rollback_marker)
            except Exception as marker_error:
                temporary_marker.unlink(missing_ok=True)
                _write_update_state({"rollback_pending": False, "last_update_status": "failed"})
                _write_update_result({
                    "status": "failed",
                    "version": requested,
                    "installed_version": installed,
                    "previous_version": requested,
                    "attempted_version": str(recovery.get("attempted_version") or installed),
                    "server_version": server_version,
                    "attempt_id": attempt_id,
                    "message": f"Не удалось создать запрос безопасного отката: {marker_error}",
                    "completed_at": time.time(),
                })
                raise HTTPException(500, f"Не удалось записать запрос отката: {marker_error}") from marker_error
            return {
                "ok": True, "rollback_requested": True,
                "restore_version": requested, "attempt_id": attempt_id,
                "message": f"Запрошено безопасное восстановление версии {requested}.",
            }
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Could not queue last-known-good restore")
            raise HTTPException(500, f"Не удалось запустить безопасный откат: {exc}")


@router.post('/system/updates/rollback/dismiss', dependencies=[Depends(require_admin)])
def dismiss_server_rollback(payload: dict):
    server_version = str(payload.get("server_version") or "").strip()
    if not server_version:
        raise HTTPException(400, "Не указана версия GitHub.")
    try:
        _update_version_tuple(server_version)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    state = _read_update_state()
    actual_server = str(state.get("server_version") or state.get("last_checked_server_version") or "")
    if actual_server and actual_server != server_version:
        raise HTTPException(409, "Версия GitHub уже изменилась. Обнови данные перед закрытием предложения.")
    updated = _write_update_state({
        "dismissed_server_rollback_version": server_version,
        "rollback_offer": None,
        "rollback_pending": False,
    })
    return {"ok": True, "version_state": updated}


@router.post('/system/updates/diagnostics/dismiss', dependencies=[Depends(require_admin)])
def dismiss_update_diagnostics(payload: dict | None = None):
    result_path = _service_dir() / "update-result.json"
    try:
        result = json.loads(result_path.read_text(encoding="utf-8"))
        if not isinstance(result, dict):
            result = {}
    except (OSError, ValueError):
        result = {}
    attempt_id = str((payload or {}).get("attempt_id") or "")
    stored_attempt = str(result.get("attempt_id") or "")
    if attempt_id and stored_attempt and attempt_id != stored_attempt:
        raise HTTPException(409, "Диагностика относится к другой попытке обновления.")
    result["diagnostics_acknowledged_at"] = datetime.utcnow().isoformat(timespec="seconds") + "Z"
    result["diagnostics_acknowledged_attempt_id"] = stored_attempt
    _write_update_result(result)
    return {"ok": True}


@router.post('/system/updates', dependencies=[Depends(require_admin)])
def save_update_settings(payload: dict):
    mode = str(payload.get("mode", "ask"))
    if mode not in {"ask", "auto"}:
        raise HTTPException(400, "Неизвестный режим обновлений.")
    value = {"enabled": bool(payload.get("enabled", True)), "mode": mode}
    _update_preferences_path().write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    _publish_settings_updated(value.keys(), source="update_preferences")
    return {"settings": value, "saved": True}


@router.post('/system/updates/apply', dependencies=[Depends(require_admin)])
async def apply_available_update():
    if not _read_service_state().get("manager_alive"):
        raise HTTPException(409, "Фоновый диспетчер не найден. Запусти ЗАПУСТИТЬ.bat.")

    async with _UPDATE_APPLY_LOCK:
        try:
            manifest = _fetch_github_update_manifest("RoSH-Memory-Updater")
            if not isinstance(manifest, dict) or not manifest.get("version"):
                raise ValueError("Некорректный version.json.")

            current = json.loads((_project_root() / "version.json").read_text(encoding="utf-8"))
            latest_version = str(manifest["version"])
            installed_version = str(current.get("version", "0.0.0"))
            if _update_version_tuple(latest_version) <= _update_version_tuple(installed_version):
                stale_cache = resolve_data_path(settings.data_dir) / "update_available.json"
                stale_cache.unlink(missing_ok=True)
                raise HTTPException(409, f"Обновление не требуется: установлена версия {installed_version}, доступна {latest_version}.")

            service_dir = _service_dir()
            service_dir.mkdir(parents=True, exist_ok=True)
            request_marker = service_dir / "update.request"
            if request_marker.exists():
                raise HTTPException(409, "Обновление уже выполняется или ожидает запуска. Повторный запуск заблокирован.")

            attempt_id = f"{latest_version}-{time.time_ns()}"
            # This detached bridge survives Uvicorn and supervisor replacement.
            status_ws = _reserve_update_status_channel()
            status_ws_port = status_ws["port"]
            status_ws_token = status_ws["token"]
            manifest = {
                **manifest,
                "attempt_id": attempt_id,
                "previous_version": installed_version,
                "installed_version": installed_version,
                "attempted_version": latest_version,
                "server_version": latest_version,
            }
            manifest_path = service_dir / "update.json"
            temporary_manifest = service_dir / f"update.json.{time.time_ns()}.tmp"
            temporary_manifest.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
            temporary_manifest.replace(manifest_path)
            previous_state = _read_update_state()
            _write_update_state({
                "installed_version": installed_version,
                "previous_version": installed_version,
                "attempted_version": latest_version,
                "server_version": latest_version,
                "last_checked_server_version": latest_version,
                "last_checked_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
                "last_attempt_id": attempt_id,
                "last_update_status": "installing",
                "rollback_pending": False,
                "rollback_offer": None,
            })
            _write_update_result({
                "status": "installing",
                "version": latest_version,
                "installed_version": installed_version,
                "previous_version": installed_version,
                "attempted_version": latest_version,
                "server_version": latest_version,
                "attempt_id": attempt_id,
                "started_at": time.time(),
                "message": f"Обновление {installed_version} → {latest_version} принято. Установка и проверка запуска выполняются.",
            })
            write_update_progress(service_dir, {
                "attempt_id": attempt_id,
                "status": "installing",
                "version": latest_version,
                "installed_version": installed_version,
                "previous_version": installed_version,
                "server_version": latest_version,
                "phase": "queued",
                "phase_label": "Подготовка обновления",
                "message": "Обновление принято. Готовлю отдельный канал прогресса перед перезапуском служб…",
                "progress_percent": 1,
                "started_at": datetime.utcnow().isoformat(timespec="milliseconds") + "Z",
                "manager_pid": int((_read_service_state() or {}).get("manager_pid") or 0),
                "status_ws_port": status_ws_port,
                "status_ws_token": status_ws_token,
            })

            # All admin/owner tabs receive this before update.request stops Uvicorn.
            await _broadcast_update_installing(
                latest_version, manifest, attempt_id, "manual", update_status_ws=status_ws
            )

            try:
                # Exclusive create prevents a second supervisor update request.
                with request_marker.open("x", encoding="ascii") as marker:
                    marker.write("requested\\n")
            except FileExistsError:
                _write_update_result({
                    "status": "failed",
                    "version": latest_version,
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
                raise HTTPException(409, "Обновление уже запрошено. Дождись завершения текущего процесса.")

            try:
                processor.stop()
            except Exception:
                logger.warning("Could not stop active processor before update; supervisor will stop the stack.", exc_info=True)

            return {
                "ok": True,
                "updating": True,
                "version": latest_version,
                "attempt_id": attempt_id,
                "update_progress": public_update_progress(read_update_progress(service_dir)),
                "update_status_ws": {"port": status_ws_port, "token": status_ws_token, "path": "/ws"},
                "message": f"Обновление до {latest_version} подготовлено. Служба перезапустится после установки.",
            }
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Could not queue GraphSieve update")
            raise HTTPException(502, f"Не удалось получить или запустить обновление с GitHub: {exc}")


@router.get('/system/context-menu')
def get_context_menu_status():
    return _context_menu_status()


@router.post('/system/context-menu', dependencies=[Depends(require_admin)])
def install_context_menu():
    try:
        return _install_context_menu()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, f'Не удалось добавить команды в Проводник: {exc}')


@router.delete('/system/context-menu', dependencies=[Depends(require_admin)])
def remove_context_menu():
    try:
        return _uninstall_context_menu()
    except Exception as exc:
        raise HTTPException(500, f'Не удалось удалить команды из Проводника: {exc}')


def _network_file() -> Path:
    path = _service_dir() / 'network.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(json.dumps({"client_port": 5173, "api_port": 8000, "lan_enabled": False}, indent=2), encoding='utf-8')
    return path


def _get_network_config() -> dict:
    defaults = {"client_port": 5173, "api_port": 8000, "lan_enabled": False}
    try:
        raw = json.loads(_network_file().read_text(encoding='utf-8'))
        defaults.update(raw if isinstance(raw, dict) else {})
    except Exception:
        pass
    return defaults


def _local_ipv4_addresses() -> list[str]:
    import socket
    result = set()
    try:
        for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            value = item[4][0]
            if not value.startswith('127.'):
                result.add(value)
    except Exception:
        pass
    try:
        import psutil
        for entries in psutil.net_if_addrs().values():
            for entry in entries:
                if entry.family == socket.AF_INET and not entry.address.startswith('127.'):
                    result.add(entry.address)
    except Exception:
        pass
    return sorted(result)


@router.get('/system/network')
def get_network_settings():
    config = _get_network_config()
    addresses = _local_ipv4_addresses()
    port = int(config['client_port'])
    return {**config, "restart_required": False,
            "local_url": f"http://127.0.0.1:{port}",
            "lan_urls": [f"http://{address}:{port}" for address in addresses],
            "addresses": addresses}


@router.post('/system/network', dependencies=[Depends(require_admin)])
def save_network_settings(payload: dict):
    current = _get_network_config()
    try:
        client_port = int(payload.get('client_port', current['client_port']))
        api_port = int(payload.get('api_port', current['api_port']))
    except (TypeError, ValueError):
        raise HTTPException(400, 'Порты должны быть целыми числами.')
    if not (1024 <= client_port <= 65535) or not (1024 <= api_port <= 65535):
        raise HTTPException(400, 'Используй порты от 1024 до 65535.')
    if client_port == api_port:
        raise HTTPException(400, 'Порт веб-клиента и API должен различаться.')
    config = {"client_port": client_port, "api_port": api_port,
              "lan_enabled": bool(payload.get('lan_enabled', current['lan_enabled']))}
    path = _network_file()
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding='utf-8')
    temp.replace(path)
    _publish_settings_updated(config.keys(), source="network")
    return {**config, "restart_required": config != current,
            "message": "Настройки сохранены. Для применения потребуется перезапуск GraphSieve."}


@router.post('/system/restart', dependencies=[Depends(require_admin)])
def restart_background_service():
    state = _read_service_state()
    if not state.get('manager_alive'):
        raise HTTPException(409, 'Фоновый диспетчер не найден. Запусти ЗАПУСТИТЬ.bat.')
    service_dir = _service_dir()
    service_dir.mkdir(parents=True, exist_ok=True)
    (service_dir / 'restart.request').write_text('requested\n', encoding='ascii')
    (service_dir / 'stop.request').unlink(missing_ok=True)
    try:
        processor.stop()
    except Exception:
        pass
    return {"ok": True, "restarting": True, "message": "Перезапуск запрошен. Новые порты вступят в силу после старта."}


@router.post('/system/firewall', dependencies=[Depends(require_admin)])
def configure_lan_firewall(payload: dict):
    action = str(payload.get('action', 'enable')).lower()
    if action not in {'enable', 'disable'}:
        raise HTTPException(400, 'Действие должно быть enable или disable.')
    if os.name != 'nt':
        raise HTTPException(400, 'Автоматическое правило Windows Firewall доступно только в Windows.')
    import subprocess
    rule_name = 'GraphSieve LAN Client'
    delete = subprocess.run(['netsh', 'advfirewall', 'firewall', 'delete', 'rule', f'name={rule_name}'],
                            capture_output=True, text=True, timeout=15, check=False)
    if action == 'disable':
        return {"ok": True, "enabled": False, "message": "Правило локальной сети удалено."}
    config = _get_network_config()
    if not config['lan_enabled']:
        raise HTTPException(409, 'Сначала включи доступ по локальной сети и сохрани настройки.')
    port = int(config['client_port'])
    add = subprocess.run(['netsh', 'advfirewall', 'firewall', 'add', 'rule', f'name={rule_name}',
                          'dir=in', 'action=allow', 'protocol=TCP', f'localport={port}', 'profile=private'],
                         capture_output=True, text=True, timeout=15, check=False)
    if add.returncode != 0:
        raise HTTPException(500, 'Не удалось создать правило брандмауэра. Проверь запуск от имени администратора: ' + (add.stderr or add.stdout)[-500:])
    return {"ok": True, "enabled": True, "port": port,
            "message": f"Разрешён входящий TCP-порт {port} только для профиля Private."}


@router.get('/thumbs/{filename}')
def get_thumbnail(filename: str, request: Request, actor: User = Depends(require_user), db: Session = Depends(get_db)):
    from fastapi.responses import FileResponse
    folder = resolve_data_path(settings.data_dir) / 'thumbnails'
    safe_name = Path(filename).name
    # Thumbnails are named by media id. This check prevents a locked source from leaking
    # through a direct URL even when its gallery card is redacted.
    try:
        media_id = int(Path(safe_name).stem)
    except ValueError:
        raise HTTPException(404, 'Миниатюра не найдена.')
    media = db.get(MediaFile, media_id)
    if not media:
        raise HTTPException(404, 'Миниатюра не найдена.')
    state = media_adult_state(db, media, actor, current_session_id(request))
    if state != 'safe':
        raise HTTPException(404, 'Миниатюра недоступна.')
    path = folder / safe_name
    if not path.is_file():
        raise HTTPException(404, 'Миниатюра не найдена.')
    return FileResponse(path, headers={'Cache-Control': 'private, no-store'})


@router.get('/catalogs')
def catalogs(actor:User=Depends(require_user),db:Session=Depends(get_db)):
    output=[]
    for c in db.scalars(select(Catalog).order_by(Catalog.id.desc())).all():
        # Do not expose private adult-marked folder names or absolute paths to shared accounts.
        if actor.role != 'owner' and _has_adult_marker(c.path, c.name):
            continue
        count=db.scalar(select(func.count(MediaFile.id)).where(MediaFile.path.startswith(c.path.rstrip('/\\')+os.sep))) or 0
        output.append({"id":c.id,"path":c.path,"name":c.name,"enabled":c.enabled,"recursive":c.recursive,"watch":c.watch,"exists":Path(c.path).is_dir(),"files":count,"scan_status":c.scan_status,"scan_seen":c.scan_seen,"scan_added":c.scan_added,"scan_errors":c.scan_errors,"scan_error":c.scan_error})
    return output

@router.post('/catalogs')
def add_catalog(payload:dict,db:Session=Depends(get_db)):
    raw=str(payload.get('path','')).strip().strip('"')
    if not raw: raise HTTPException(400,'Укажи абсолютный путь к каталогу')
    p=Path(raw).expanduser()
    if not p.exists() or not p.is_dir(): raise HTTPException(400,'Каталог не существует или нет доступа. Проверь путь и права Windows.')
    path=str(p.resolve())
    existing=db.scalar(select(Catalog).where(Catalog.path==path))
    if existing: return {"id":existing.id,"message":"Каталог уже добавлен","path":path}
    c=Catalog(path=path,name=payload.get('name') or p.name,recursive=bool(payload.get('recursive',True)),watch=bool(payload.get('watch',False)))
    db.add(c); db.commit(); db.refresh(c); watcher.refresh()
    from app.services.realtime import hub
    hub.publish_threadsafe({'type':'library.changed','reason':'catalog-added','catalogs':[{'id':c.id,'path':c.path,'name':c.name}],'files':[]})
    return {"id":c.id,"path":path,"name":c.name}

@router.patch('/catalogs/{catalog_id}')
def update_catalog(catalog_id:int,payload:dict,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    c=db.get(Catalog,catalog_id)
    if not c: raise HTTPException(404,'Каталог не найден')
    was_enabled=bool(c.enabled)
    disabled_info={}
    restored={}
    for key in ('name','recursive','watch'):
        if key in payload: setattr(c,key,payload[key])
    if 'enabled' in payload:
        next_enabled=bool(payload['enabled'])
        if was_enabled and not next_enabled:
            disabled_info=_disable_catalog_and_queues(db,c)
        elif not was_enabled and next_enabled:
            restored=_enable_catalog_and_queues(db,c)
        else:
            c.enabled=next_enabled
    db.commit()
    watcher.refresh()
    if disabled_info:
        scan_task=_active_catalog_scans.get(catalog_id)
        if scan_task and not scan_task.done():
            scan_task.cancel()
        keep=set(disabled_info.get('shared_file_ids') or [])
        processor.cancel_catalog(catalog_id,keep_file_ids=keep)
        hash_worker.cancel_catalog(catalog_id,keep_file_ids=keep)
        if processing_scope.get_active_catalog_id()==catalog_id:
            processing_scope.set_active_catalog_id(None)
    if c.enabled and restored:
        hash_worker.resume(); hash_worker.wake()
        processor.resume()
    disabled_summary={key:value for key,value in disabled_info.items() if key not in {"exclusive_file_ids","shared_file_ids"}}
    return {"ok":True,"enabled":bool(c.enabled),"disabled":disabled_summary,"restored":restored}

_active_catalog_scans: dict[int, asyncio.Task] = {}
_vector_reindex_task: asyncio.Task | None = None
_vector_reindex_state = {"running": False, "processed": 0, "total": 0, "errors": 0, "last_error": "", "error": "", "model": ""}


async def _run_vector_reindex():
    _vector_reindex_state.update({"running": True, "processed": 0, "total": 0, "errors": 0, "last_error": "", "error": "", "model": settings.embedding_model})
    try:
        if not processor.vectors.client:
            raise RuntimeError('Qdrant недоступен. Проверь установку qdrant-client и папку data/qdrant.')
        with SessionLocal() as db:
            ids=db.scalars(select(MediaFile.id).where(MediaFile.status=='completed').order_by(MediaFile.id)).all()
        _vector_reindex_state['total']=len(ids)
        ai=OllamaService()
        for file_id in ids:
            try:
                with SessionLocal() as db:
                    media=db.get(MediaFile,file_id)
                    if not media:
                        _vector_reindex_state['processed']+=1
                        continue
                    try: tags=json.loads(media.tags or '[]')
                    except Exception: tags=[]
                    try: objects=json.loads(media.objects or '[]')
                    except Exception: objects=[]
                    text='\n'.join(x for x in [media.name,media.path,media.description,media.ocr_text,media.transcript,media.scene,' '.join(map(str,tags)),' '.join(map(str,objects))] if x)
                    payload={"path":media.path,"name":media.name,"type":media.media_type,"tags":tags}
                vector=await ai.embed(text[:16000],model=_vector_reindex_state['model'])
                processor.vectors.upsert(file_id,vector,payload)
            except Exception as item_error:
                _vector_reindex_state['errors']+=1
                _vector_reindex_state['last_error']=f'Файл #{file_id}: {item_error}'
            finally:
                _vector_reindex_state['processed']+=1
            await asyncio.sleep(0)
    except Exception as exc:
        _vector_reindex_state['error']=str(exc)
    finally:
        _vector_reindex_state['running']=False


@router.get('/vectors/reindex')
def vector_reindex_status():
    return dict(_vector_reindex_state)


@router.post('/vectors/reindex')
async def vector_reindex_start():
    global _vector_reindex_task
    if _vector_reindex_task and not _vector_reindex_task.done():
        return dict(_vector_reindex_state)
    if not processor.vectors.client:
        raise HTTPException(503,'Qdrant недоступен. Установи зависимости и перезапусти приложение.')
    _vector_reindex_task=asyncio.create_task(_run_vector_reindex())
    return {"started":True,"model":settings.embedding_model,"message":"Перестроение векторов запущено в фоне"}


# Existing libraries need a one-time EXIF-aware dimension and thumbnail backfill.
_media_dimensions_task: asyncio.Task | None = None
_media_dimensions_state = {
    "running": False, "processed": 0, "total": 0, "updated": 0,
    "thumbnails": 0, "skipped": 0, "errors": 0, "last_error": "",
}


def _recalculate_media_dimensions_sync():
    from app.services.metadata import extract_image_metadata
    from app.services.media_preview import create_media_thumbnail

    _media_dimensions_state.update({
        "running": True, "processed": 0, "total": 0, "updated": 0,
        "thumbnails": 0, "skipped": 0, "errors": 0, "last_error": "",
    })
    with SessionLocal() as db:
        _media_dimensions_state["total"] = db.scalar(
            select(func.count(MediaFile.id)).where(
                MediaFile.media_type == "image",
                MediaFile.is_missing.is_(False),
            )
        ) or 0

    last_id = 0
    batch_size = 80
    while True:
        with SessionLocal() as db:
            batch = db.scalars(
                select(MediaFile)
                .where(
                    MediaFile.media_type == "image",
                    MediaFile.is_missing.is_(False),
                    MediaFile.id > last_id,
                )
                .order_by(MediaFile.id)
                .limit(batch_size)
            ).all()
            if not batch:
                break

            for media in batch:
                last_id = media.id
                source = Path(media.path)
                if not source.is_file():
                    _media_dimensions_state["skipped"] += 1
                    _media_dimensions_state["processed"] += 1
                    continue
                try:
                    metadata = extract_image_metadata(str(source))
                    width = int(metadata.get("width") or 0)
                    height = int(metadata.get("height") or 0)
                    if width <= 0 or height <= 0:
                        raise ValueError("Не удалось определить визуальные размеры изображения.")
                    media.width = width
                    media.height = height
                    _media_dimensions_state["updated"] += 1
                    try:
                        media.thumbnail = create_media_thumbnail(source, media.id, max_side=640, quality=82)
                        _media_dimensions_state["thumbnails"] += 1
                    except Exception as thumbnail_error:
                        _media_dimensions_state["errors"] += 1
                        _media_dimensions_state["last_error"] = str(thumbnail_error)[:500]
                        logger.warning("Не удалось обновить миниатюру медиа %s: %s", media.id, thumbnail_error)
                except Exception as exc:
                    _media_dimensions_state["errors"] += 1
                    _media_dimensions_state["last_error"] = str(exc)[:500]
                    logger.warning("Не удалось пересчитать размеры медиа %s: %s", media.id, exc)
                finally:
                    _media_dimensions_state["processed"] += 1

            db.commit()


async def _run_media_dimensions_repair():
    try:
        await asyncio.to_thread(_recalculate_media_dimensions_sync)
    except Exception as exc:
        _media_dimensions_state["last_error"] = str(exc)[:500]
        logger.exception("Ошибка пересчёта EXIF-размеров медиатеки")
    finally:
        _media_dimensions_state["running"] = False


@router.get('/maintenance/media-dimensions', dependencies=[Depends(require_admin)])
def media_dimensions_repair_status(actor: User = Depends(require_admin)):
    return dict(_media_dimensions_state)


@router.post('/maintenance/media-dimensions', dependencies=[Depends(require_admin)])
async def start_media_dimensions_repair(actor: User = Depends(require_admin)):
    global _media_dimensions_task
    if _media_dimensions_task and not _media_dimensions_task.done():
        return {"started": False, "status": dict(_media_dimensions_state)}
    _media_dimensions_state.update({
        "running": True, "processed": 0, "total": 0, "updated": 0,
        "thumbnails": 0, "skipped": 0, "errors": 0, "last_error": "",
    })
    _media_dimensions_task = asyncio.create_task(_run_media_dimensions_repair())
    return {"started": True, "status": dict(_media_dimensions_state)}


def _scan_catalog_sync(catalog_id: int):
    """Reconcile a catalog without duplicate rows; apply current privacy/group policies to old files too."""
    allowed = {x.strip().lower() for x in settings.scan_extensions.split(',') if x.strip()} | IMAGE | VIDEO | AUDIO
    adult_markers = ('18+', '18 plus', 'nsfw', 'adult', 'xxx', 'эротик', 'порно', 'для взрослых')
    found = skipped = errors = seen = changed_count = 0
    with SessionLocal() as db:
        catalog = db.get(Catalog, catalog_id)
        if not catalog:
            raise RuntimeError('Каталог был удалён до начала сканирования')
        root = Path(catalog.path)
        if not root.is_dir():
            raise RuntimeError('Каталог сейчас недоступен. Проверь диск и подключение.')
        root_path = str(root.resolve())
        prefix = root_path.rstrip('/\\') + os.sep
        path_prefix = func.lower(MediaFile.path).startswith(prefix.lower()) if os.name == 'nt' else MediaFile.path.startswith(prefix)
        existing_rows = db.execute(select(MediaFile.id, MediaFile.path, MediaFile.size, MediaFile.mtime, MediaFile.is_missing)
                                   .where(path_prefix)).all()
        path_key = lambda value: os.path.normcase(os.path.normpath(str(value)))
        existing = {path_key(row.path): (row.id, row.size, row.mtime, row.is_missing) for row in existing_rows}
        catalog.scan_status = 'scanning'; catalog.scan_seen = 0; catalog.scan_added = 0
        catalog.scan_errors = 0; catalog.scan_error = ''; db.commit()
        generated_count = db.scalar(select(func.count(Group.id)).where(Group.is_auto_generated.is_(True), Group.kind == 'folder')) or 0
        batch = 0
        current = root_path
        last_progress_publish = time.monotonic()

        def publish_progress(force=False):
            nonlocal last_progress_publish
            now = time.monotonic()
            if not force and now - last_progress_publish < 2.0:
                return
            last_progress_publish = now
            from app.services.realtime import hub
            payload = {'type':'catalog.progress','catalog_id':catalog_id,'seen':seen,'added':found,
                       'updated':changed_count-found,'skipped':skipped,'errors':errors,
                       'status':'scanning','current_path':current}
            hub.publish_threadsafe(payload)
            hub.publish_threadsafe({'type':'library.changed','source':'catalog-scan','batch':True,
                                    'catalog_id':catalog_id,'files_checked':seen,'added':found})

        publish_progress(force=True)

        def onerror(exc):
            nonlocal errors
            errors += 1

        def apply_privacy_and_folder_groups(media, media_path: str):
            nonlocal generated_count
            path_folded = media_path.casefold()
            if any(token in path_folded for token in adult_markers) and media.adult_source != 'reviewed':
                media.is_adult = True; media.adult_classification = 'confirmed'; media.adult_source = 'folder'
                media.adult_confidence = 1.0; media.adult_reason = 'Обнаружен маркер 18+ в пути каталога.'
            if not settings.auto_create_groups and not settings.auto_fill_groups:
                return
            for folder in Path(media_path).parents:
                try:
                    folder_resolved = str(folder.resolve())
                    if os.path.normcase(folder_resolved) == os.path.normcase(root_path):
                        break
                    if os.path.normcase(os.path.commonpath([root_path, folder_resolved])) != os.path.normcase(root_path):
                        continue
                except (OSError, ValueError):
                    continue
                normalized = os.path.normcase(folder_resolved)
                folder_group = db.scalar(select(Group).where(Group.kind == 'folder', Group.auto_created_from == normalized))
                folder_adult = any(token in (folder.name + ' ' + folder_resolved).casefold() for token in adult_markers)
                if not folder_group and settings.auto_create_groups and generated_count < 250:
                    folder_group = Group(name=folder.name[:255], description=f'Материалы из каталога {folder}',
                        kind='folder', rules=folder_resolved, auto_enabled=True, threshold=.95,
                        is_auto_generated=True, auto_created_from=normalized, is_adult=folder_adult,
                        adult_access_mode='owner_admin')
                    db.add(folder_group); db.flush(); generated_count += 1
                elif folder_group and folder_adult and not folder_group.is_adult:
                    folder_group.is_adult = True; folder_group.adult_access_mode = 'owner_admin'
                if folder_group and folder_group.auto_enabled and settings.auto_fill_groups:
                    linked = db.scalar(select(GroupFile.id).where(GroupFile.group_id == folder_group.id, GroupFile.file_id == media.id))
                    if not linked:
                        db.add(GroupFile(group_id=folder_group.id, file_id=media.id, source='folder-scan'))
                    if (folder_group.is_adult or any(token in (folder_group.name + ' ' + folder_group.description + ' ' + (folder_group.rules or '')).casefold() for token in adult_markers)) and not media.is_adult:
                        media.is_adult = True; media.adult_classification = 'confirmed'; media.adult_source = 'group'
                        media.adult_confidence = 1.0; media.adult_reason = 'Материал входит в защищённую группу 18+.'

        for current, dirs, filenames in os.walk(root_path, topdown=True, onerror=onerror, followlinks=False):
            if not catalog.recursive:
                dirs[:] = []
            else:
                dirs[:] = [d for d in dirs if not d.startswith('.') and d.casefold() not in {
                    '$recycle.bin', 'system volume information', 'windows', 'program files',
                    'program files (x86)', 'programdata', 'recovery', 'perflogs', 'appdata',
                    'node_modules', '.git', '.venv', '__pycache__', '.runtime'
                }]
            for filename in filenames:
                candidate = Path(current) / filename
                if candidate.suffix.lower() not in allowed:
                    continue
                seen += 1
                try:
                    path = str(candidate.resolve())
                    stat = candidate.stat()
                    key_path = path_key(path)
                    previous = existing.get(key_path)
                    if previous:
                        media_id, previous_size, previous_mtime, was_missing = previous
                        unchanged = previous_size == stat.st_size and previous_mtime == stat.st_mtime and not was_missing
                        if unchanged and not settings.auto_create_groups and not settings.auto_fill_groups and not any(token in path.casefold() for token in adult_markers):
                            skipped += 1
                            publish_progress()
                            continue
                        media = db.get(MediaFile, media_id)
                        if not media:
                            existing.pop(key_path, None)
                            previous = None
                        elif not unchanged:
                            media.size = stat.st_size; media.mtime = stat.st_mtime; media.is_missing = False
                            media.status = 'pending'; media.progress = 0; media.stage = 'hashing'; media.error = ''; media.sha256=None; media.fast_hash=None; media.content_fingerprint=''; media.hash_status='pending'; media.analysis_fingerprint=''; media.analyzed_at=None
                            db.query(Job).filter(Job.file_id == media.id, Job.status.in_(['queued', 'error'])).delete(synchronize_session=False)
                            hash_worker.enqueue(db, media, queue_ai=bool(settings.auto_ai_analysis))
                            changed_count += 1
                        else:
                            skipped += 1
                    if not previous:
                        kind = 'audio' if candidate.suffix.lower() in AUDIO else 'video' if candidate.suffix.lower() in VIDEO else 'image'
                        media = MediaFile(path=path, name=candidate.name, extension=candidate.suffix.lower(), media_type=kind,
                            size=stat.st_size, mtime=stat.st_mtime, status='pending')
                        try:
                            # Isolate a concurrent duplicate insert to a SAVEPOINT. A watcher
                            # may index this same path while this scan is in progress.
                            with db.begin_nested():
                                db.add(media)
                                db.flush()
                        except IntegrityError:
                            media = db.scalar(select(MediaFile).where(MediaFile.path == path))
                            if media is None and os.name == 'nt':
                                media = db.scalar(select(MediaFile).where(func.lower(MediaFile.path) == path.lower()).limit(1))
                            if media is None:
                                raise
                            unchanged_after_race = media.size == stat.st_size and media.mtime == stat.st_mtime and not media.is_missing
                            if not unchanged_after_race:
                                media.size=stat.st_size; media.mtime=stat.st_mtime; media.is_missing=False
                                media.status='pending'; media.progress=0; media.stage='hashing'; media.error=''
                                media.sha256=None; media.fast_hash=None; media.content_fingerprint=''; media.hash_status='pending'
                                media.analysis_fingerprint=''; media.analyzed_at=None
                                hash_worker.enqueue(db, media, queue_ai=bool(settings.auto_ai_analysis))
                                changed_count += 1
                            else:
                                skipped += 1
                        else:
                            found += 1
                            hash_worker.enqueue(db, media, queue_ai=bool(settings.auto_ai_analysis))
                            changed_count += 1
                        existing[key_path] = (media.id, stat.st_size, stat.st_mtime, False)
                    else:
                        existing[key_path] = (media.id, stat.st_size, stat.st_mtime, False)
                    apply_privacy_and_folder_groups(media, path)
                    batch += 1
                except (OSError, PermissionError):
                    errors += 1
                except Exception as exc:
                    import logging
                    logging.getLogger('rosh.catalog_scan').exception('Ошибка индексации файла %s', candidate)
                    errors += 1
                if batch >= 400 or seen % 1000 == 0:
                    catalog.scan_seen = seen; catalog.scan_added = found; catalog.scan_errors = errors
                    db.commit(); batch = 0
                publish_progress()
        catalog.scan_seen = seen; catalog.scan_added = found; catalog.scan_errors = errors
        catalog.scan_status = 'completed_with_errors' if errors else 'completed'
        catalog.scan_error = f'Ошибок доступа: {errors}' if errors else ''
        catalog.last_scanned_at = datetime.utcnow()
        db.commit()
    from app.services.realtime import hub
    hub.publish_threadsafe({'type':'catalog.progress','catalog_id':catalog_id,'seen':seen,'added':found,
                            'updated':changed_count-found,'skipped':skipped,'errors':errors,
                            'status':catalog.scan_status,'current_path':''})
    hub.publish_threadsafe({'type':'library.changed','reason':'catalog-scan-complete','catalogs':[{'id':catalog_id,'scan_status':catalog.scan_status,'files_added':found}],'files':[]})
    return {"discovered": found, "updated": changed_count - found, "skipped": skipped,
            "errors": errors, "total_seen": seen}


async def _run_catalog_scan(catalog_id: int):
    try:
        result=await asyncio.to_thread(_scan_catalog_sync,catalog_id)
        if result.get('discovered') or result.get('updated'):
            hash_worker.wake()
    except Exception as exc:
        with SessionLocal() as db:
            catalog=db.get(Catalog,catalog_id)
            if catalog:
                catalog.scan_status='error';catalog.scan_error=str(exc);db.commit()
    finally:
        _active_catalog_scans.pop(catalog_id,None)


def _schedule_catalog_scan(catalog_id: int):
    task=_active_catalog_scans.get(catalog_id)
    if task and not task.done():
        return False
    _active_catalog_scans[catalog_id]=asyncio.create_task(_run_catalog_scan(catalog_id))
    return True


@router.post('/catalogs/{catalog_id}/scan')
async def scan_catalog(catalog_id:int,db:Session=Depends(get_db)):
    c=db.get(Catalog,catalog_id)
    if not c: raise HTTPException(404,'Каталог не найден')
    if not Path(c.path).is_dir(): raise HTTPException(400,'Каталог сейчас недоступен. Проверь диск E: и подключение.')
    if not _schedule_catalog_scan(catalog_id):
        return {"status":"scanning","message":"Сканирование этого каталога уже идёт"}
    c.scan_status='scanning';c.scan_seen=0;c.scan_added=0;c.scan_errors=0;c.scan_error='';db.commit()
    return {"status":"scanning","message":"Сканирование запущено в фоне. Можно закрыть это окно и следить за прогрессом в админке."}


@router.post('/scan-all')
async def scan_all(db:Session=Depends(get_db)):
    ids=[c.id for c in db.scalars(select(Catalog).where(Catalog.enabled.is_(True))).all()]
    started=[catalog_id for catalog_id in ids if _schedule_catalog_scan(catalog_id)]
    return {"catalogs":ids,"started":started,"message":"Сканирование подключённых каталогов запущено в фоне."}

@router.delete('/catalogs/{catalog_id}')
def delete_catalog(catalog_id:int,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    raise HTTPException(
        409,
        "Безопасное удаление требует выбора: POST /catalogs/{id}/remove с mode='hide' или mode='delete'. Исходные файлы никогда не удаляются."
    )


@router.post('/catalogs/{catalog_id}/remove')
async def remove_catalog(catalog_id:int,payload:dict,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    catalog=db.get(Catalog,catalog_id)
    if not catalog: raise HTTPException(404,'Каталог не найден')
    mode=str(payload.get('mode') or '').strip().lower()
    if mode not in {'hide','delete'}:
        raise HTTPException(400,"Выбери режим удаления: hide или delete.")

    _set_catalog_removal_progress(
        catalog_id, mode=mode, active=True, completed=False, error=False,
        percent=2, stage="preparing", message="Подготовка каталога к безопасной очистке…",
        processed=0, total=0,
    )
    root=catalog.path
    # Cancel an in-progress scan before changing the catalog's visibility.
    scan_task=_active_catalog_scans.get(catalog_id)
    if scan_task and not scan_task.done():
        scan_task.cancel()
    _set_catalog_removal_progress(
        catalog_id, percent=7, stage="stopping_scan",
        message="Останавливаем сканирование каталога…",
    )
    disable_info=_disable_catalog_and_queues(db,catalog)
    db.commit()
    watcher.refresh()
    _set_catalog_removal_progress(
        catalog_id, percent=13, stage="stopping_workers",
        message="Каталог отключён. Останавливаем связанные фоновые задачи…",
    )
    # The graph builder owns Kuzu while processing a batch. Ask it to stop
    # before catalog deletion so it cannot recreate groups after cleanup.
    from app.services.graph_intelligence import graph_intelligence
    if graph_intelligence.status().get("active"):
        _set_catalog_removal_progress(
            catalog_id, percent=16, stage="stopping_graph",
            message="Останавливаем построение графа знаний…",
        )
        graph_intelligence.stop()
        graph_deadline=time.monotonic()+6.0
        while graph_intelligence.status().get("active") and time.monotonic()<graph_deadline:
            _set_catalog_removal_progress(
                catalog_id, percent=18, stage="stopping_graph",
                message="Граф знаний завершает текущий пакет…",
            )
            await asyncio.sleep(0.05)
        if graph_intelligence.status().get("active"):
            _set_catalog_removal_progress(
                catalog_id, active=False, error=True, stage="error",
                message="Не удалось безопасно остановить построение графа. Каталог уже отключён; повтори операцию после остановки AI.",
            )
            raise HTTPException(
                409,
                "AI-построитель графа ещё завершает текущий пакет. Каталог уже выключен; повтори удаление после остановки построения."
            )
    # Cancel only exclusive work. A shared file remains active under another enabled source.
    keep=set(disable_info.get('shared_file_ids') or [])
    processor.cancel_catalog(catalog_id,keep_file_ids=keep)
    hash_worker.cancel_catalog(catalog_id,keep_file_ids=keep)
    if processing_scope.get_active_catalog_id()==catalog_id:
        processing_scope.set_active_catalog_id(None)
    _set_catalog_removal_progress(
        catalog_id, percent=23, stage="canceling_queues",
        message="Очереди AI, хеширования и распознавания лиц остановлены для файлов этого каталога…",
    )
    exclusive_catalog_ids = set(disable_info.get('exclusive_file_ids') or []) - keep

    def is_active_exclusive(current):
        return (
            int((current or {}).get('catalog_id') or 0)==catalog_id
            and (current or {}).get("file_id") is not None
            and int(current["file_id"]) in exclusive_catalog_ids
        )

    def is_face_active_exclusive():
        current = face_worker.current or {}
        current_ids = set()
        for value in (current.get("file_ids") or []):
            try:
                current_ids.add(int(value))
            except (TypeError, ValueError):
                continue
        try:
            if current.get("file_id") is not None:
                current_ids.add(int(current["file_id"]))
        except (TypeError, ValueError):
            pass
        return bool(current_ids & exclusive_catalog_ids)

    deadline=time.monotonic()+6.0
    while time.monotonic()<deadline:
        ai_active=is_active_exclusive(processor.current)
        hash_active=is_active_exclusive(hash_worker.current)
        face_active=is_face_active_exclusive()
        if not ai_active and not hash_active and not face_active:
            break
        elapsed = 6.0 - max(0.0, deadline - time.monotonic())
        wait_percent = 25 + min(9, int(elapsed / 6.0 * 9))
        _set_catalog_removal_progress(
            catalog_id, percent=wait_percent, stage="waiting_for_workers",
            message="Ждём завершения текущего файла, чтобы не повредить базу анализа…",
        )
        await asyncio.sleep(0.05)
    ai_active=is_active_exclusive(processor.current)
    hash_active=is_active_exclusive(hash_worker.current)
    face_active=is_face_active_exclusive()
    _set_catalog_removal_progress(
        catalog_id, percent=37, stage="workers_stopped",
        message="Фоновые операции завершены. Подготавливаем данные каталога…",
    )

    if mode=='hide':
        if ai_active or hash_active or face_active:
            db.commit()
            _set_catalog_removal_progress(
                catalog_id, active=False, error=True, stage="error",
                message="Каталог выключен, но один из текущих процессов ещё работает. Повтори операцию после его завершения.",
            )
            raise HTTPException(
                409,
                'Каталог уже выключен, но текущая операция ещё работает. Повтори скрытие после завершения операции: очистка лиц должна выполняться без гонки с анализатором.'
            )

        # A hidden catalog must not leave face cards, face crops or searchable
        # person profiles behind. Original media and non-face analysis are kept.
        _set_catalog_removal_progress(
            catalog_id, percent=56, stage="clearing_faces",
            message="Очищаем лица и персональные миниатюры скрытого каталога…",
        )
        with face_worker._mutation_lock:
            face_cleanup = clear_face_data_for_media(
                db,
                disable_info.get('exclusive_file_ids') or [],
                rescan_on_restore=True,
            )
        db.commit()
        _set_catalog_removal_progress(
            catalog_id, percent=84, stage="pruning_previews",
            message="Удаляем неиспользуемые миниатюры лиц…",
            processed=int(face_cleanup.get('regions') or 0),
            total=int(face_cleanup.get('regions') or 0),
        )
        crop_cleanup = prune_orphaned_face_crops(db)
        watcher.refresh()
        _set_catalog_removal_progress(
            catalog_id, active=False, completed=True, error=False, percent=100,
            stage="completed", message="Каталог скрыт, анализ остановлен, данные лиц очищены.",
        )
        hub.publish_threadsafe({
            'type':'library.changed',
            'reason':'catalog-hidden-face-data-cleared',
            'catalogs':[catalog_id],
            'files':[],
        })
        return {
            'ok':True,'mode':'hide','catalog_id':catalog_id,
            'current_operation_finishing':False,
            'hidden_media':len(disable_info.get('exclusive_file_ids') or []),
            'preserved_shared_media':len(disable_info.get('shared_file_ids') or []),
            'removed_face_regions':face_cleanup['regions'],
            'removed_face_profiles':face_cleanup['profiles'],
            'removed_face_previews':crop_cleanup['files'],
            'queued_face_rescans_on_restore':face_cleanup['queued_scans'],
            'message':'Каталог скрыт. Его файлы исключены из поиска, лица и превью лиц удалены, пустые профили очищены. При повторном включении лица можно построить заново; оригинальные медиа и остальной анализ сохранены.'
        }

    if ai_active or hash_active or face_active:
        db.commit()
        _set_catalog_removal_progress(
            catalog_id, active=False, error=True, stage="error",
            message="Текущая задача ещё завершает безопасную отмену. Каталог уже выключен; повтори удаление после выхода файла из очереди.",
        )
        raise HTTPException(409,'Текущая операция ещё завершает безопасную отмену. Каталог уже выключен; повтори удаление данных после исчезновения текущего файла из очереди.')

    # Delete derived records only for media exclusively owned by this catalog.
    # A nested/overlapping catalog keeps its shared media and analysis.
    other_catalogs=db.scalars(select(Catalog).where(Catalog.id!=catalog_id)).all()
    media_rows=db.scalars(select(MediaFile).where(
        MediaFile.path==root
    )).all()
    prefix=root.rstrip('/\\')+os.sep
    media_rows.extend(db.scalars(select(MediaFile).where(MediaFile.path.startswith(prefix))).all())
    unique={int(item.id):item for item in media_rows}
    delete_ids=[]
    shared_ids=[]
    for media in unique.values():
        shared=any(_catalog_path_contains(media.path,other.path) for other in other_catalogs)
        if shared:
            shared_ids.append(int(media.id))
        else:
            delete_ids.append(int(media.id))

    _set_catalog_removal_progress(
        catalog_id, percent=42, stage="counting_media",
        message=f"Найдено файлов для очистки: {len(delete_ids)}. Общие файлы другого каталога будут сохранены.",
        processed=0, total=len(delete_ids),
    )
    _set_catalog_removal_progress(
        catalog_id, percent=46, stage="clearing_faces",
        message="Удаляем кластеры лиц и связанные персональные данные…",
    )
    face_cleanup = clear_face_data_for_media(db, delete_ids, rescan_on_restore=False)
    _set_catalog_removal_progress(
        catalog_id, percent=50, stage="cleaning_previews_and_vectors",
        message="Очищаем векторы, хеши, миниатюры и кадры файлов…",
        processed=0, total=len(delete_ids),
    )
    event_ids=[]
    removed_bytes=0
    thumbnails_dir=resolve_data_path(settings.data_dir)/'thumbnails'
    frames_dir=resolve_data_path(settings.data_dir)/'frames'
    progress_interval = max(1, len(delete_ids) // 80)
    for index, media_id in enumerate(delete_ids, start=1):
        media=db.get(MediaFile,media_id)
        if not media:
            if index % progress_interval == 0 or index == len(delete_ids):
                _set_catalog_removal_progress(
                    catalog_id, percent=50 + int(index / max(1, len(delete_ids)) * 20),
                    processed=index, total=len(delete_ids),
                    stage="cleaning_previews_and_vectors",
                    message=f"Очищены индексы и превью: {index} из {len(delete_ids)} файлов…",
                )
                await asyncio.sleep(0)
            continue
        removed_bytes+=int(media.size or 0)
        event_ids.extend(db.scalars(select(MediaEvent.event_id).where(MediaEvent.file_id==media_id)).all())
        try: processor.vectors.delete(media_id)
        except Exception as exc: logger.warning("Vector cleanup for media %s: %s",media_id,exc)
        try:
            target=(thumbnails_dir/Path(media.thumbnail).name) if media.thumbnail else (thumbnails_dir/f'{media_id}.jpg')
            target.unlink(missing_ok=True)
            shutil.rmtree(frames_dir/str(media_id),ignore_errors=True)
        except OSError:
            pass
        if index % progress_interval == 0 or index == len(delete_ids):
            _set_catalog_removal_progress(
                catalog_id, percent=50 + int(index / max(1, len(delete_ids)) * 20),
                processed=index, total=len(delete_ids),
                stage="cleaning_previews_and_vectors",
                message=f"Очищены индексы и превью: {index} из {len(delete_ids)} файлов…",
            )
            await asyncio.sleep(0)

    _set_catalog_removal_progress(
        catalog_id, percent=72, stage="cleaning_graph",
        message="Удаляем связи файлов в графе знаний…",
    )
    if delete_ids:
        try:
            processor.graph.delete_media_batch(delete_ids)
        except Exception as exc:
            logger.warning("Batch graph cleanup for catalog %s failed: %s", catalog_id, exc)
        batch_size = 500
        batch_total = (len(delete_ids) + batch_size - 1) // batch_size
        for batch_index, start in enumerate(range(0,len(delete_ids),batch_size), start=1):
            batch=delete_ids[start:start+batch_size]
            db.query(ProcessingStageRecord).filter(ProcessingStageRecord.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(Job).filter(Job.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(HashJob).filter(HashJob.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(VisualEmbeddingJob).filter(VisualEmbeddingJob.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(NudeDetectionJob).filter(NudeDetectionJob.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(FaceRegion).filter(FaceRegion.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(GroupFile).filter(GroupFile.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(MediaEvent).filter(MediaEvent.file_id.in_(batch)).delete(synchronize_session=False)
            db.query(MediaFile).filter(MediaFile.id.in_(batch)).delete(synchronize_session=False)
            _set_catalog_removal_progress(
                catalog_id,
                percent=74 + int(batch_index / max(1, batch_total) * 17),
                processed=min(batch_index * batch_size, len(delete_ids)),
                total=len(delete_ids),
                stage="deleting_database_rows",
                message=f"Удаление записей анализа: {min(batch_index * batch_size, len(delete_ids))} из {len(delete_ids)} файлов…",
            )
            await asyncio.sleep(0)

    _set_catalog_removal_progress(
        catalog_id, percent=93, stage="deleting_events",
        message="Удаляем пустые события и запись каталога…",
        processed=len(delete_ids), total=len(delete_ids),
    )
    for event_id in set(map(int,event_ids)):
        if not db.scalar(select(MediaEvent.id).where(MediaEvent.event_id==event_id).limit(1)):
            event=db.get(Event,event_id)
            if event: db.delete(event)
    db.delete(catalog)
    db.commit()
    _set_catalog_removal_progress(
        catalog_id, percent=96, stage="pruning_previews",
        message="Удаляем оставшиеся неиспользуемые миниатюры…",
    )
    crop_cleanup = prune_orphaned_face_crops(db)
    try:
        _set_catalog_removal_progress(
            catalog_id, percent=98, stage="pruning_graph",
            message="Завершаем очистку AI-графа и осиротевших связей…",
        )
        # The catalog has been deleted, so remove its AI hierarchy as well.
        # Shared media rows remain in other catalog branches and are preserved.
        processor.graph.clear_ai_clusters_for_catalog_paths([root])
        # Reconcile the remaining graph against authoritative SQLite state.
        # This also removes orphaned multimodal nodes after the last file link
        # disappears (people, places, folders, groups, audio and transcript nodes).
        valid_media_ids=db.scalars(select(MediaFile.id)).all()
        valid_catalog_paths=db.scalars(select(Catalog.path)).all()
        cleanup=processor.graph.prune_orphaned(valid_media_ids,valid_catalog_paths)
        logger.info("Catalog %s graph cleanup completed: %s",catalog_id,cleanup)
    except Exception as exc:
        logger.warning("AI graph cleanup for catalog %s failed: %s", catalog_id, exc)
    watcher.refresh()
    from app.services.realtime import hub
    _set_catalog_removal_progress(
        catalog_id, active=False, completed=True, error=False, percent=100,
        processed=len(delete_ids), total=len(delete_ids),
        stage="completed", message=f"Удаление завершено. Очищено файлов: {len(delete_ids)}.",
    )
    hub.publish_threadsafe({'type':'library.changed','reason':'catalog-data-deleted','catalogs':[],'files':[]})
    return {
        'ok':True,'mode':'delete','catalog_id':catalog_id,
        'deleted_media':len(delete_ids),'preserved_shared_media':len(shared_ids),
        'deleted_face_regions':face_cleanup['regions'],
        'deleted_face_profiles':face_cleanup['profiles'],
        'deleted_face_previews':crop_cleanup['files'],
        'deleted_source_bytes':0,'unindexed_source_bytes':removed_bytes,
        'message':f'Удалены анализы, хеши, очереди, лица, превью лиц, пустые профили, связи и индексы для {len(delete_ids)} файлов. Оригиналы на диске не удалялись; общие файлы другого каталога сохранены.'
    }

@router.post('/import-files')
def import_files(payload:dict,db:Session=Depends(get_db)):
    paths=payload.get('paths') or []
    if not isinstance(paths,list) or not paths: raise HTTPException(400,'Список путей пуст')
    imported=0; skipped=0; errors=[]; changed_items=[]
    allowed={x.strip().lower() for x in settings.scan_extensions.split(',') if x.strip()} | IMAGE | VIDEO | AUDIO
    for raw in paths[:500]:
        try:
            path=Path(str(raw).strip().strip('"')).expanduser()
            if not path.is_file() or path.suffix.lower() not in allowed:
                errors.append({"path":str(raw),"error":"Файл не найден или формат не поддерживается"}); continue
            resolved=str(path.resolve())
            existing=db.scalar(select(MediaFile).where(MediaFile.path==resolved))
            if existing:
                skipped+=1; changed_items.append({'id':existing.id,'path':existing.path,'name':existing.name,'media_type':existing.media_type}); continue
            stat=path.stat(); kind='audio' if path.suffix.lower() in AUDIO else 'video' if path.suffix.lower() in VIDEO else 'image'
            media=MediaFile(path=resolved,name=path.name,extension=path.suffix.lower(),media_type=kind,size=stat.st_size,mtime=stat.st_mtime,status='queued')
            db.add(media); db.flush()
            hash_worker.enqueue(db, media, queue_ai=bool(settings.auto_ai_analysis))
            changed_items.append({'id':media.id,'path':media.path,'name':media.name,'media_type':media.media_type})
            imported+=1
        except Exception as exc: errors.append({"path":str(raw),"error":str(exc)})
    db.commit()
    if imported: hash_worker.wake()
    if changed_items:
        from app.services.realtime import hub
        hub.publish_threadsafe({'type':'library.changed','reason':'external-media-import','catalogs':[],'files':changed_items,'imported':imported,'skipped':skipped})
    return {"imported":imported,"skipped":skipped,"errors":errors,"hashing_queued":bool(imported),"ai_analysis_queued":bool(imported and settings.auto_ai_analysis)}




@router.get('/nudenet/status')
def nudenet_status(actor:User=Depends(require_user)):
    from app.workers.nude_worker import nude_worker
    return nude_worker.status()


@router.post('/nudenet/rebuild')
def nudenet_rebuild(actor:User=Depends(require_admin)):
    if not settings.enable_nudenet: raise HTTPException(409,'Сначала включи NudeNet в настройках.')
    try: from nudenet import NudeDetector  # noqa: F401
    except Exception: raise HTTPException(409,'NudeNet не установлен. Установи backend/requirements-advanced.txt.')
    from app.workers.nude_worker import nude_worker
    count=nude_worker.enqueue_all()
    return {'queued':count,'message':f'В очередь NudeNet добавлено: {count}. Ollama Vision и Whisper повторно не запускаются.'}


@router.get('/visual-index/status')
def visual_index_status(actor:User=Depends(require_user)):
    from app.workers.visual_worker import visual_worker
    return visual_worker.status()


@router.post('/visual-index/rebuild')
def rebuild_visual_index(actor:User=Depends(require_admin)):
    if not settings.enable_siglip:
        raise HTTPException(409,'Сначала включи SigLIP в настройках.')
    from app.workers.visual_worker import visual_worker
    try:
        import torch, transformers, sentencepiece  # noqa: F401
        import google.protobuf  # noqa: F401
    except Exception:
        raise HTTPException(
            409,
            'Для SigLIP нужны PyTorch, Transformers, SentencePiece и Protobuf. '
            'Установи модуль «SigLIP» в разделе «Модули» или выполни '
            'python -m pip install -r backend/requirements.txt; затем перезапусти GraphSieve.',
        )
    try: count=visual_worker.enqueue_all()
    except Exception as exc: raise HTTPException(503,f'Не удалось поставить визуальный индекс в очередь: {exc}')
    return {'queued':count,'message':f'В очередь визуальных эмбеддингов добавлено: {count}'}


@router.get('/processing/capabilities')
def processing_capabilities(actor:User=Depends(require_user)):
    from app.services.resource_scheduler import scheduler
    from app.services.siglip import siglip_encoder
    try: resources=scheduler.snapshot().__dict__
    except Exception as exc: resources={'error':str(exc)}
    optional={}
    optional_imports = {
        'scenedetect': 'scenedetect',
        'imagehash': 'imagehash',
        'nudenet': 'nudenet',
        'transformers': 'transformers',
        'torch': 'torch',
        'sentencepiece': 'sentencepiece',
        'protobuf': 'google.protobuf',
    }
    for label, module in optional_imports.items():
        try:
            __import__(module); optional[label]=True
        except Exception:
            optional[label]=False
    return {'resources':resources,'optional_dependencies':optional,'siglip':siglip_encoder.status(),
            'settings':{'scene_detection':settings.enable_scene_detection,'perceptual_hash':settings.enable_perceptual_hash,
                        'nudenet':settings.enable_nudenet,'siglip':settings.enable_siglip,
                        'pause_heavy_on_pressure':settings.pause_heavy_on_pressure,'compute_device_mode':settings.compute_device_mode,
                        'resource_gpu_free_mb':settings.resource_gpu_free_mb,'resource_cpu_limit':settings.resource_cpu_limit,
                        'resource_memory_limit':settings.resource_memory_limit}}


@router.post('/queue/hash/build-perceptual')
def build_perceptual_hashes(actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    if not settings.enable_perceptual_hash:
        raise HTTPException(409,'Сначала включи perceptual hash в настройках.')
    try: import imagehash  # noqa: F401
    except Exception: raise HTTPException(409,'ImageHash не установлен. Обнови зависимости backend.')
    rows=db.scalars(select(MediaFile).where(MediaFile.media_type=='image',MediaFile.is_missing.is_(False),MediaFile.sha256.is_not(None),MediaFile.hash_status=='done',or_(MediaFile.perceptual_hash.is_(None),MediaFile.perceptual_hash=='',func.length(MediaFile.perceptual_hash)<32))).all()
    count=0
    for media in rows:
        job=db.scalar(select(HashJob).where(HashJob.file_id==media.id))
        if job and job.status=='processing': continue
        if job:
            job.status='pending'; job.perceptual_only=True; job.queue_ai=False; job.error=''; job.retry_after=None; job.lease_until=None; job.worker_id=''; job.attempts=0
        else: db.add(HashJob(file_id=media.id,status='pending',perceptual_only=True,queue_ai=False))
        count+=1
    db.commit()
    if count:
        hash_worker.resume()
        hash_worker.wake()
    return {'queued':count,'message':f'В очередь pHash поставлено: {count}. AI-анализ повторно не запускается.'}


@router.post('/queue/hash/retry-failed')
def retry_failed_hash_jobs(actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    failed=db.scalars(select(HashJob).where(HashJob.status=='failed')).all()
    count=0
    for job in failed:
        job.status='pending'; job.attempts=0; job.error=''; job.retry_after=None; job.lease_until=None; job.worker_id=''
        media=db.get(MediaFile,job.file_id)
        if media: media.hash_status='pending'
        count+=1
    db.commit()
    if count:
        hash_worker.resume()
        hash_worker.wake()
    return {'requeued':count,'message':f'Повторно поставлено в очередь: {count}'}


@router.get('/queue/hash-status')
def hash_queue_status():
    """Operational status for the persistent, lightweight hashing queue."""
    return hash_worker.status()


@router.get('/queue/hash-audit')
def hash_queue_audit(
    catalog_id:int|None=Query(None,ge=1),
    actor:User=Depends(require_user),
    db:Session=Depends(get_db),
):
    """Count media whose primary checksums or optional perceptual hashes are missing."""
    core_missing=or_(
        MediaFile.fast_hash.is_(None),MediaFile.fast_hash=='',
        MediaFile.sha256.is_(None),MediaFile.sha256=='',
        MediaFile.content_fingerprint.is_(None),MediaFile.content_fingerprint=='',
        MediaFile.hash_status!='done',
    )
    perceptual_missing=and_(
        MediaFile.media_type=='image',
        or_(MediaFile.perceptual_hash.is_(None),MediaFile.perceptual_hash=='',func.length(MediaFile.perceptual_hash)<32),
    )
    base=select(MediaFile.id).where(MediaFile.is_missing.is_(False))
    if catalog_id is not None:
        if not db.get(Catalog,catalog_id):
            raise HTTPException(404,'Каталог не найден.')
        scope_filter=catalog_path_filter(db,catalog_id)
        if scope_filter is not None:
            base=base.where(scope_filter)
    total=int(db.scalar(select(func.count()).select_from(base.subquery())) or 0)
    core_count=int(db.scalar(select(func.count(MediaFile.id)).where(MediaFile.id.in_(base),core_missing)) or 0)
    p_hash_count=int(db.scalar(select(func.count(MediaFile.id)).where(MediaFile.id.in_(base),perceptual_missing)) or 0)
    queue=hash_worker.status()
    try:
        import imagehash  # noqa: F401
        imagehash_available=True
    except Exception:
        imagehash_available=False
    return {
        'total_media':total,
        'missing_core_hashes':core_count,
        'missing_perceptual_hashes':p_hash_count,
        'perceptual_enabled':bool(settings.enable_perceptual_hash),
        'perceptual_available':imagehash_available,
        'hash_worker_running':bool(queue.get('running')),
        'queue_counts':queue.get('counts') or {},
    }


@router.post('/queue/hash/rebuild-missing')
def rebuild_missing_hashes(
    include_perceptual:bool=True,
    catalog_id:int|None=Query(None,ge=1),
    actor:User=Depends(require_admin),
    db:Session=Depends(get_db),
):
    """Queue only files with missing primary hashes and/or optional image pHash."""
    if catalog_id is not None and not db.get(Catalog,catalog_id):
        raise HTTPException(404,'Каталог не найден.')

    p_hash_available=True
    if include_perceptual and settings.enable_perceptual_hash:
        try:
            import imagehash  # noqa: F401
        except Exception:
            p_hash_available=False

    queue_perceptual=bool(include_perceptual and settings.enable_perceptual_hash and p_hash_available)
    core_missing=or_(
        MediaFile.fast_hash.is_(None),MediaFile.fast_hash=='',
        MediaFile.sha256.is_(None),MediaFile.sha256=='',
        MediaFile.content_fingerprint.is_(None),MediaFile.content_fingerprint=='',
        MediaFile.hash_status!='done',
    )
    perceptual_missing=and_(
        MediaFile.media_type=='image',
        or_(MediaFile.perceptual_hash.is_(None),MediaFile.perceptual_hash=='',func.length(MediaFile.perceptual_hash)<32),
    )
    needs_work=or_(core_missing,perceptual_missing) if queue_perceptual else core_missing

    base=select(
        MediaFile.id,MediaFile.path,MediaFile.media_type,
        MediaFile.fast_hash,MediaFile.sha256,MediaFile.content_fingerprint,
        MediaFile.hash_status,MediaFile.perceptual_hash,
    ).where(MediaFile.is_missing.is_(False),needs_work).order_by(MediaFile.id.asc())
    if catalog_id is not None:
        scope_filter=catalog_path_filter(db,catalog_id)
        if scope_filter is not None:
            base=base.where(scope_filter)

    queued_core=0
    queued_perceptual=0
    already_processing=0
    missing_source=0
    offset=0
    batch_size=500
    while True:
        rows=db.execute(base.offset(offset).limit(batch_size)).all()
        if not rows:
            break
        offset+=len(rows)
        ids=[int(row.id) for row in rows]
        existing_jobs={
            int(job.file_id):job
            for job in db.scalars(select(HashJob).where(HashJob.file_id.in_(ids))).all()
        }
        for row in rows:
            path=Path(str(row.path or ''))
            if not path.is_file():
                missing_source+=1
                continue
            missing_core=(
                not row.fast_hash or not row.sha256 or
                not row.content_fingerprint or row.hash_status!='done'
            )
            missing_p_hash=bool(
                queue_perceptual and row.media_type=='image'
                and (not row.perceptual_hash or len(str(row.perceptual_hash))<32)
            )
            if not missing_core and not missing_p_hash:
                continue
            job=existing_jobs.get(int(row.id))
            if job and job.status=='processing':
                already_processing+=1
                continue
            perceptual_only=bool(not missing_core and missing_p_hash)
            if job is None:
                job=HashJob(
                    file_id=int(row.id),
                    status='pending',
                    attempts=0,
                    queue_ai=False,
                    perceptual_only=perceptual_only,
                )
                db.add(job)
                existing_jobs[int(row.id)]=job
            else:
                job.status='pending'
                job.attempts=0
                job.error=''
                job.retry_after=None
                job.lease_until=None
                job.worker_id=''
                job.queue_ai=False if perceptual_only else bool(job.queue_ai)
                job.perceptual_only=perceptual_only
                job.updated_at=datetime.utcnow()
            if missing_core:
                media=db.get(MediaFile,int(row.id))
                if media:
                    media.hash_status='pending'
                queued_core+=1
            elif missing_p_hash:
                queued_perceptual+=1
        db.commit()

    total_queued=queued_core+queued_perceptual
    if total_queued:
        hash_worker.resume()
        hash_worker.wake()
    details=[]
    if queued_core:
        details.append(f'основные хеши (SHA-256 + XXH3): {queued_core}')
    if queued_perceptual:
        details.append(f'перцептивные хеши (pHash): {queued_perceptual}')
    if not p_hash_available and include_perceptual:
        details.append('pHash пропущен: модуль ImageHash не установлен')
    if missing_source:
        details.append(f'исходный файл отсутствует: {missing_source}')
    if already_processing:
        details.append(f'уже обрабатываются: {already_processing}')
    message=('В очередь добавлено: '+', '.join(details)) if details else 'Недостающих хешей не найдено.'
    return {
        'queued':total_queued,
        'queued_core':queued_core,
        'queued_perceptual':queued_perceptual,
        'already_processing':already_processing,
        'missing_source':missing_source,
        'perceptual_enabled':queue_perceptual,
        'message':message,
    }


@router.get('/queue/hash-jobs')
def hash_jobs(
    offset:int=Query(0,ge=0),
    limit:int=Query(100,ge=1,le=500),
    status_filter:str|None=None,
    catalog_id:int|None=Query(None,ge=1),
    request:Request=None,
    actor:User=Depends(require_user),
    db:Session=Depends(get_db),
):
    """Return paginated hash-queue details for the processing dashboard."""
    allowed_statuses={None,'pending','processing','done','failed','cancelled'}
    if status_filter not in allowed_statuses:
        raise HTTPException(400,'Недопустимый статус задания хеширования.')

    query=select(HashJob).join(MediaFile,MediaFile.id==HashJob.file_id).where(
        MediaFile.is_missing.is_(False)
    )
    if catalog_id is not None:
        catalog=db.get(Catalog,catalog_id)
        if not catalog:
            raise HTTPException(404,'Каталог не найден.')
        if actor.role!='owner' and _has_adult_marker(catalog.path,catalog.name):
            raise HTTPException(403,'Нет доступа к этому каталогу.')
        scope_filter=catalog_path_filter(db,catalog_id)
        if scope_filter is not None:
            query=query.where(scope_filter)
    elif actor.role!='owner':
        protected_catalogs=db.scalars(select(Catalog).where(Catalog.enabled.is_(True))).all()
        allowed_filters=[
            catalog_path_filter(db,item.id)
            for item in protected_catalogs
            if not _has_adult_marker(item.path,item.name)
        ]
        if allowed_filters:
            query=query.where(or_(*allowed_filters))
        else:
            query=query.where(False)
    if status_filter:
        query=query.where(HashJob.status==status_filter)

    filtered=query.subquery()
    total=int(db.scalar(select(func.count()).select_from(filtered)) or 0)
    rows=db.execute(
        query.order_by(HashJob.id.desc()).offset(offset).limit(limit)
    ).all()
    items=[]
    for job, in rows:
        media=db.get(MediaFile,job.file_id)
        if not media:
            continue
        state=media_adult_state(db,media,actor,_current_session(request),surface="hidden" if media.is_hidden else "normal")
        if state=='forbidden':
            continue
        items.append({
            'id':job.id,'file_id':job.file_id,
            'file':'Контент 18+' if state=='locked' else media.name,
            'path':'' if state=='locked' else media.path,
            'status':job.status,'stage':'hashing',
            'error':'' if state=='locked' else job.error,
            'attempts':job.attempts,
            'updated_at':job.updated_at.isoformat() if job.updated_at else None,
        })
    return {
        'items':items,'total':total,'offset':offset,'limit':limit,
        'has_more':offset+len(rows)<total,
        'status_filter':status_filter,'catalog_id':catalog_id,
    }


@router.get('/queue/hash-errors')
def hash_errors(offset:int=Query(0,ge=0),limit:int=Query(100,ge=1,le=500),request:Request=None,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    total=int(db.scalar(select(func.count(HashJob.id)).where(HashJob.status=='failed')) or 0)
    rows=db.scalars(select(HashJob).where(HashJob.status=='failed').order_by(HashJob.id.desc()).offset(offset).limit(limit)).all()
    output=[]
    for item in rows:
        media=db.get(MediaFile,item.file_id)
        if not media: continue
        state=media_adult_state(db,media,actor,_current_session(request),surface="hidden" if media.is_hidden else "normal")
        if state=='forbidden': continue
        output.append({'id':item.id,'file_id':item.file_id,
                       'file':'Контент 18+' if state=='locked' else media.name,
                       'path':'' if state=='locked' else media.path,
                       'error':'' if state=='locked' else item.error,
                       'attempts':item.attempts,'status':item.status,'stage':'hashing'})
    return {'items':output,'total':total,'offset':offset,'limit':limit,'has_more':offset+len(rows)<total}


@router.get('/similar')
@router.get('/duplicates/visual')
def visual_duplicates(
    media_id:int,
    threshold:int|None=Query(None,ge=0,le=16),
    sensitivity:int=Query(55,ge=0,le=100),
    limit:int=Query(10,ge=1,le=50),
    request:Request=None,
    actor:User=Depends(require_user),
    db:Session=Depends(get_db),
):
    """Rank nearby media with SigLIP, face vectors, pHash+dHash and capture time."""
    sensitivity=max(0,min(100,int(sensitivity)))
    limit=max(1,min(50,int(limit)))
    hash_limit=int(threshold) if threshold is not None else 6+round(sensitivity*0.10)
    visual_limit=0.92-(sensitivity*0.0014)

    source=db.get(MediaFile,media_id)
    if not source or source.is_missing or source.media_type not in ('image','video'):
        raise HTTPException(404,'Фото или видео не найдено.')
    session_id=_current_session(request)
    source_state=media_adult_state(db,source,actor,session_id)
    if source_state=='forbidden':
        raise HTTPException(404,'Материал не найден.')

    # 1. Perceptual candidates. Legacy 64-bit pHash rows and new 128-bit
    # pHash+dHash rows are both accepted during the gradual backfill.
    hash_rows=[]
    hash_matches={}
    source_hash=str(source.perceptual_hash or '')
    source_p,source_d=parse_perceptual_hash(source_hash)
    if source_p is not None:
        hash_rows=db.execute(
            select(MediaFile.id,MediaFile.perceptual_hash)
            .where(
                MediaFile.id!=source.id,
                MediaFile.media_type==source.media_type,
                MediaFile.is_missing.is_(False),
                MediaFile.perceptual_hash.is_not(None),
            )
            .limit(500000)
        ).all()
        for candidate_id,candidate_hash in hash_rows:
            p_distance,d_distance,combined=perceptual_hash_distances(source_hash,candidate_hash)
            if combined is not None and combined<=hash_limit:
                hash_matches[int(candidate_id)]={
                    'distance':round(float(combined),2),
                    'phash_distance':p_distance,
                    'dhash_distance':d_distance,
                }

    # 2. SigLIP cosine neighbours. The visual index is queried independently
    # of pHash, so a camera shift/rotation does not remove a candidate upfront.
    siglip_scores={}
    source_vector=None
    visual_index_ready=False
    if settings.enable_siglip:
        try:
            stored=processor.vectors.retrieve_visual_vectors([source.id],batch_size=1)
            source_vector=getattr(stored[0],'vector',None) if stored else None
            if isinstance(source_vector,dict):
                source_vector=next(iter(source_vector.values()),None)
            if isinstance(source_vector,(list,tuple)) and source_vector:
                visual_index_ready=True
                visual_points=processor.vectors.search_visual(
                    list(source_vector),limit=max(200,limit*20)
                )
                for point in visual_points:
                    point_id=getattr(point,'id',None)
                    if str(point_id).isdigit() and int(point_id)!=source.id:
                        score=max(0.0,min(1.0,float(getattr(point,'score',0) or 0)))
                        siglip_scores[int(point_id)]=score
        except Exception:
            logger.warning('SigLIP similar-media lookup failed for media_id=%s',source.id,exc_info=True)

    candidate_ids=set(hash_matches)|set(siglip_scores)

    # 3. Burst/series candidates are constrained to the exact same folder and
    # capture-time window. This is only a candidate source; visual similarity
    # must still be >= 0.80 before the pair is labelled as a series.
    source_time=capture_datetime(source)
    source_parent=Path(source.path).parent
    time_deltas={}
    if source_time is not None and source.path:
        folder_prefix=str(source_parent)+os.sep
        folder_rows=db.scalars(
            select(MediaFile).where(
                MediaFile.id!=source.id,
                MediaFile.media_type==source.media_type,
                MediaFile.is_missing.is_(False),
                MediaFile.path.like(folder_prefix+'%'),
            ).limit(10000)
        ).all()
        for candidate in folder_rows:
            try:
                if Path(candidate.path).parent!=source_parent:
                    continue
                candidate_time=capture_datetime(candidate)
                if candidate_time is None:
                    continue
                delta=abs((candidate_time-source_time).total_seconds())
                if delta<=180.0:
                    time_deltas[int(candidate.id)]=delta
                    candidate_ids.add(int(candidate.id))
            except (TypeError,ValueError,OSError):
                continue

    # 4. Compare existing AdaFace face vectors for the candidate pool. Same
    # clustered profile is a strong corroborating signal; raw normalized face
    # vectors still help when the face has not yet been assigned to a profile.
    face_scores={}
    source_face_rows=db.execute(
        select(FaceRegion.profile_id,FaceRegion.feature).where(
            FaceRegion.file_id==source.id,
            FaceRegion.status!='ignored',
            FaceRegion.feature.is_not(None),
        )
    ).all()
    source_profile_ids={int(profile_id) for profile_id,_feature in source_face_rows if profile_id is not None}
    source_face_vectors=[]
    try:
        import numpy as np
        for _profile_id,blob in source_face_rows:
            if not blob:
                continue
            vector=np.frombuffer(blob,dtype=np.float32)
            if vector.size==512 and np.isfinite(vector).all():
                norm=float(np.linalg.norm(vector))
                if norm>1e-12:
                    source_face_vectors.append((vector/norm).astype(np.float32))
        if source_face_vectors:
            face_rows_by_id={}
            ids=list(candidate_ids)
            for offset in range(0,len(ids),400):
                chunk=ids[offset:offset+400]
                rows=db.execute(
                    select(FaceRegion.file_id,FaceRegion.profile_id,FaceRegion.feature)
                    .where(
                        FaceRegion.file_id.in_(chunk),
                        FaceRegion.status!='ignored',
                    )
                ).all()
                for file_id,profile_id,feature in rows:
                    face_rows_by_id.setdefault(int(file_id),[]).append((profile_id,feature))
            profile_ids=list(source_profile_ids)
            for offset in range(0,len(profile_ids),400):
                chunk=profile_ids[offset:offset+400]
                rows=db.execute(
                    select(FaceRegion.file_id,FaceRegion.profile_id,FaceRegion.feature)
                    .where(
                        FaceRegion.profile_id.in_(chunk),
                        FaceRegion.status!='ignored',
                    )
                ).all()
                for file_id,profile_id,feature in rows:
                    face_rows_by_id.setdefault(int(file_id),[]).append((profile_id,feature))
                    candidate_ids.add(int(file_id))

            source_matrix=np.stack(source_face_vectors)
            for candidate_id,regions in face_rows_by_id.items():
                best=0.0
                for profile_id,blob in regions:
                    if profile_id is not None and int(profile_id) in source_profile_ids:
                        best=1.0
                        break
                    if not blob:
                        continue
                    vector=np.frombuffer(blob,dtype=np.float32)
                    if vector.size!=512 or not np.isfinite(vector).all():
                        continue
                    norm=float(np.linalg.norm(vector))
                    if norm<=1e-12:
                        continue
                    cosine=float(np.max(source_matrix @ (vector/norm)))
                    # Rescale AdaFace cosine into a bounded confidence component.
                    best=max(best,max(0.0,min(1.0,(cosine-0.30)/0.50)))
                if best>0:
                    face_scores[candidate_id]=best
    except Exception:
        logger.warning('Face-embedding similarity lookup failed for media_id=%s',source.id,exc_info=True)

    candidate_ids.update(face_scores)
    ranked=[]
    for candidate_id in candidate_ids:
        if candidate_id==source.id:
            continue
        visual=siglip_scores.get(candidate_id)
        face=face_scores.get(candidate_id)
        hash_info=hash_matches.get(candidate_id,{})
        hash_distance=hash_info.get('distance')
        delta=time_deltas.get(candidate_id)
        visual_match=visual is not None and visual>=visual_limit
        series_match=visual is not None and visual>=0.80 and delta is not None and delta<=180.0
        hash_match=hash_distance is not None and hash_distance<=hash_limit
        face_match=face is not None and face>=0.70 and (
            (visual is not None and visual>=0.55) or hash_match
        )
        if not (visual_match or series_match or hash_match or face_match):
            continue

        scored=hybrid_similarity(
            visual_similarity=visual,
            face_similarity=face,
            phash_distance=hash_info.get('phash_distance'),
            dhash_distance=hash_info.get('dhash_distance'),
            time_delta_seconds=delta,
            same_folder=delta is not None,
        )
        ranked.append((candidate_id,scored,hash_info))

    ranked.sort(
        key=lambda item:(
            -float(item[1]['score']),
            -float(item[1]['visual_similarity']),
            item[2].get('distance',65),
        )
    )
    ranked=ranked[:limit]
    ids=[candidate_id for candidate_id,_scores,_hash in ranked]
    rows=db.scalars(select(MediaFile).where(MediaFile.id.in_(ids))).all() if ids else []
    rows_by_id={int(row.id):row for row in rows}
    matches=[]
    for candidate_id,scores,hash_info in ranked:
        item=rows_by_id.get(candidate_id)
        if not item or item.is_missing:
            continue
        item_state=media_adult_state(db,item,actor,session_id)
        if item_state=='forbidden':
            continue
        matches.append({
            'distance':hash_info.get('distance'),
            'phash_distance':hash_info.get('phash_distance'),
            'dhash_distance':hash_info.get('dhash_distance'),
            'similarity':scores['score'],
            'visual_similarity':scores['visual_similarity'],
            'face_similarity':scores['face_similarity'],
            'hash_similarity':scores['hash_similarity'],
            'time_delta_seconds':scores['time_delta_seconds'],
            'kind':scores['kind'],
            'label':scores['label'],
            'media':media_dict(item,item_state),
        })

    return {
        'source':media_dict(source,source_state),
        'matches':matches,
        'sensitivity':sensitivity,
        'threshold':hash_limit,
        'visual_threshold':round(visual_limit,3),
        'candidate_count':len(candidate_ids),
        'visual_index_enabled':visual_index_ready,
        'face_index_enabled':bool(source_face_vectors),
        'truncated':len(hash_rows)>=500000,
    }

@router.get('/duplicates')
def duplicates(
    page:int=Query(1,ge=1),
    include_sha256:bool=True,
    include_phash:bool=False,
    include_series:bool=False,
    sensitivity:int=Query(55,ge=0,le=100),
    request:Request=None,
    actor:User=Depends(require_user),
    db:Session=Depends(get_db),
):
    """Return exact SHA-256 groups, perceptual near-duplicates and SigLIP bursts."""
    from app.services.file_similarity import (
        perceptual_duplicate_groups,
        series_candidate_pairs,
        visual_vector_from_point,
        vector_cosine,
        hamming_threshold_from_sensitivity,
        visual_threshold_from_sensitivity,
    )

    if not any((include_sha256,include_phash,include_series)):
        raise HTTPException(400,'Включи хотя бы один режим поиска дубликатов.')
    session_id=_current_session(request)
    groups=[]
    exact_count=phash_count=series_count=0
    phash_candidates=0
    phash_truncated=False
    series_truncated=False
    hash_threshold=hamming_threshold_from_sensitivity(sensitivity)
    visual_threshold=max(0.80,visual_threshold_from_sensitivity(sensitivity))

    if include_sha256:
        digests=db.scalars(
            select(MediaFile.sha256)
            .where(
                MediaFile.sha256.is_not(None),
                MediaFile.sha256!='',
                MediaFile.is_missing.is_(False),
                MediaFile.is_hidden.is_(False),
            )
            .group_by(MediaFile.sha256)
            .having(func.count(MediaFile.id)>1)
            .order_by(MediaFile.sha256)
        ).all()
        for digest in digests:
            files=db.scalars(
                select(MediaFile)
                .where(
                    MediaFile.sha256==digest,
                    MediaFile.is_missing.is_(False),
                    MediaFile.is_hidden.is_(False),
                )
                .order_by(MediaFile.id)
            ).all()
            visible=[]
            for item in files:
                state=media_adult_state(db,item,actor,session_id)
                if state!='forbidden':
                    visible.append(media_dict(item,state))
            if len(visible)>1:
                groups.append({
                    'kind':'sha256',
                    'key':'sha256:'+str(digest),
                    'label':'Точные дубликаты · SHA-256',
                    'score':1.0,
                    'similarity_percent':100,
                    'sha256':digest,
                    'count':len(visible),
                    'items':visible,
                })
                exact_count+=1

    if include_phash:
        image_rows=db.scalars(
            select(MediaFile)
            .where(
                MediaFile.media_type=='image',
                MediaFile.is_missing.is_(False),
                MediaFile.is_hidden.is_(False),
                MediaFile.perceptual_hash.is_not(None),
                MediaFile.perceptual_hash!='',
            )
            .order_by(MediaFile.id)
            .limit(50000)
        ).all()
        perceptual_groups,phash_candidates,phash_truncated=perceptual_duplicate_groups(
            image_rows,hash_threshold,max_candidates=250000
        )
        for group in perceptual_groups:
            visible=[]
            for item in group.pop('_media',[]):
                state=media_adult_state(db,item,actor,session_id)
                if state!='forbidden':
                    visible.append(media_dict(item,state))
            if len(visible)>1:
                group['items']=visible
                groups.append(group)
                phash_count+=1
        if len(image_rows)>=50000:
            phash_truncated=True

    if include_series:
        burst_rows=db.scalars(
            select(MediaFile)
            .where(
                MediaFile.media_type.in_(('image','video')),
                MediaFile.is_missing.is_(False),
                MediaFile.is_hidden.is_(False),
            )
            .order_by(MediaFile.id)
            .limit(10001)
        ).all()
        pairs,series_truncated=series_candidate_pairs(burst_rows,window_seconds=180,max_files=10000)
        candidate_ids=sorted({value for left,right,_delta in pairs for value in (left,right)})
        visual_vectors={}
        try:
            if settings.enable_siglip and candidate_ids:
                points=processor.vectors.retrieve_visual_vectors(candidate_ids,batch_size=500)
                visual_vectors={
                    int(point.id):visual_vector_from_point(point)
                    for point in points
                    if str(getattr(point,'id','')).isdigit()
                }
        except Exception:
            logger.warning('SigLIP burst grouping failed while retrieving vectors',exc_info=True)

        parents={int(item.id):int(item.id) for item in burst_rows}
        component_sizes={int(item.id):1 for item in burst_rows}
        edge_scores=defaultdict(list)
        accepted_series_edges=[]
        def series_find(value):
            while parents[value]!=value:
                parents[value]=parents[parents[value]]
                value=parents[value]
            return value
        for left,right,delta in pairs:
            left_vector=visual_vectors.get(left)
            right_vector=visual_vectors.get(right)
            if left_vector is None or right_vector is None:
                continue
            cosine=vector_cosine(left_vector,right_vector)
            if cosine is None or cosine<visual_threshold:
                continue
            a,b=series_find(left),series_find(right)
            if a!=b:
                if component_sizes[a]<component_sizes[b]:
                    a,b=b,a
                parents[b]=a
                component_sizes[a]+=component_sizes[b]
            accepted_series_edges.append((left,right,float(cosine)))
        for left,right,score in accepted_series_edges:
            edge_scores[series_find(left)].append(score)
        component_members=defaultdict(set)
        for media_id in parents:
            root=series_find(media_id)
            if component_sizes[root]>1:
                component_members[root].add(media_id)
        rows_by_id={int(item.id):item for item in burst_rows}
        for root,member_ids in component_members.items():
            items=[]
            for media_id in sorted(member_ids):
                media_item=rows_by_id.get(media_id)
                if not media_item:
                    continue
                state=media_adult_state(db,media_item,actor,session_id)
                if state!='forbidden':
                    items.append(media_dict(media_item,state))
            if len(items)>1:
                scores=edge_scores.get(root,[])
                score=(sum(scores)/len(scores)) if scores else visual_threshold
                groups.append({
                    'kind':'series',
                    'key':'series:'+str(root),
                    'label':'Серии и близкие ракурсы · SigLIP + EXIF',
                    'score':round(score,4),
                    'similarity_percent':round(score*100),
                    'count':len(items),
                    'items':items,
                })
                series_count+=1

    groups.sort(
        key=lambda item:(
            0 if item['kind']=='sha256' else 1 if item['kind']=='phash' else 2,
            -int(item.get('similarity_percent',0)),
            -int(item.get('count',0)),
            str(item.get('key','')),
        )
    )
    total=len(groups)
    offset=(page-1)*30
    return {
        'groups':groups[offset:offset+30],
        'total_groups':total,
        'page':page,
        'pages':(total+29)//30,
        'modes':{
            'sha256':bool(include_sha256),
            'phash':bool(include_phash),
            'series':bool(include_series),
        },
        'counts':{
            'sha256':exact_count,
            'phash':phash_count,
            'series':series_count,
        },
        'thresholds':{
            'phash_hamming':hash_threshold,
            'siglip_cosine':round(visual_threshold,3),
            'series_seconds':180,
        },
        'candidate_counts':{
            'phash_pairs':phash_candidates,
        },
        'truncated':{
            'phash':bool(phash_truncated),
            'series':bool(series_truncated),
        },
    }

def _timeline_datetime_sql():
    """SQL expression matching the local-time fallback used by media_dict/calendar."""
    return func.coalesce(
        MediaFile.taken_at,
        func.datetime(func.nullif(MediaFile.mtime, 0), 'unixepoch', 'localtime'),
        MediaFile.created_at,
    )


@router.get('/media')
def media(page:int=1,limit:int=48,type:str='all',status:str='all',q:str='',group_id:int|None=None,year:int|None=None,date:str|None=None,date_from:str|None=None,date_to:str|None=None,hidden:bool=False,favorite:bool=False,
         request:Request=None,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    page=max(1,page); limit=max(1,min(limit,100)); stmt=select(MediaFile).where(MediaFile.is_missing.is_(False),MediaFile.is_hidden.is_(hidden))
    if favorite: stmt=stmt.where(MediaFile.is_favorite.is_(True))
    if type in ('image','video','audio'): stmt=stmt.where(MediaFile.media_type==type)
    if status!='all': stmt=stmt.where(MediaFile.status==status)
    if year: stmt=stmt.where(func.strftime('%Y',_timeline_datetime_sql())==str(year))
    if date:
        try: datetime.strptime(date,'%Y-%m-%d')
        except ValueError: raise HTTPException(400,'Дата должна быть в формате YYYY-MM-DD')
        stmt=stmt.where(func.date(_timeline_datetime_sql())==date)
    if date_from or date_to:
        try:
            if date_from: datetime.strptime(date_from,'%Y-%m-%d')
            if date_to: datetime.strptime(date_to,'%Y-%m-%d')
        except ValueError: raise HTTPException(400,'Диапазон дат должен быть в формате YYYY-MM-DD')
        effective=func.date(_timeline_datetime_sql())
        if date_from: stmt=stmt.where(effective>=date_from)
        if date_to: stmt=stmt.where(effective<=date_to)
    if q:
        term=f'%{q}%'; stmt=stmt.where(or_(MediaFile.name.ilike(term),MediaFile.description.ilike(term),MediaFile.transcript.ilike(term),MediaFile.ocr_text.ilike(term),MediaFile.tags.ilike(term),MediaFile.path.ilike(term)))
    if group_id: stmt=stmt.join(GroupFile,GroupFile.file_id==MediaFile.id).where(GroupFile.group_id==group_id)
    stmt=stmt.order_by(_timeline_datetime_sql().desc(),MediaFile.id.desc())
    # Iterate in bounded batches so hidden collections are filtered server-side without loading an entire archive.
    offset=0; batch_size=max(100,limit*3); visible=[]; total_visible=0; target_end=page*limit
    while True:
        batch=db.scalars(stmt.offset(offset).limit(batch_size)).unique().all()
        if not batch: break
        for item in batch:
            state=media_adult_state(db,item,actor,_current_session(request),surface="hidden" if hidden else "normal")
            if state=='forbidden': continue
            total_visible+=1
            if (page-1)*limit <= total_visible-1 < target_end:
                visible.append(media_dict(item,state))
        offset+=len(batch)
        if len(batch)<batch_size: break
    image_ids=[item["id"] for item in visible if item.get("media_type")=="image" and not item.get("adult_locked")]
    if image_ids:
        face_rows=db.execute(
            select(FaceRegion.file_id,FaceRegion.x,FaceRegion.y,FaceRegion.width,FaceRegion.height,FaceRegion.score)
            .where(
                FaceRegion.file_id.in_(image_ids),
                FaceRegion.width>0,
                FaceRegion.height>0,
                FaceRegion.status!="ignored",
            )
            .order_by(FaceRegion.file_id,FaceRegion.score.desc())
        ).all()
        regions_by_file={}
        for row in face_rows:
            regions_by_file.setdefault(int(row.file_id),[]).append({
                "x":int(row.x),"y":int(row.y),"width":int(row.width),"height":int(row.height),
                "score":float(row.score or 0),
            })
        for item in visible:
            regions=regions_by_file.get(int(item["id"]))
            if regions:
                item["face_regions"]=regions
    return {"items":visible,"total":total_visible,"page":page,"pages":(total_visible+limit-1)//limit}


@router.post('/media/{file_id}/favorite')
def set_media_favorite(file_id:int,payload:dict,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    media=db.get(MediaFile,file_id)
    if not media or media.is_missing: raise HTTPException(404,'Файл не найден')
    media.is_favorite=bool(payload.get('favorite',True))
    db.commit()
    return {'ok':True,'is_favorite':media.is_favorite}


@router.get('/hidden/count')
def hidden_count(request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    rows=db.scalars(select(MediaFile).where(MediaFile.is_hidden.is_(True),MediaFile.is_missing.is_(False))).all()
    count=sum(1 for item in rows if media_adult_state(db,item,actor,_current_session(request),surface="hidden") in {'safe','locked'})
    return {'count':count}

@router.post('/media/{file_id}/hidden')
def set_media_hidden(file_id:int,payload:dict,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    media=db.get(MediaFile,file_id)
    if not media or media.is_missing: raise HTTPException(404,'Файл не найден')
    media.is_hidden=bool(payload.get('hidden',True))
    db.commit()
    return {'ok':True,'is_hidden':media.is_hidden}


@router.get('/media/{file_id}')
def get_media(file_id:int,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    f=db.get(MediaFile,file_id)
    if not f or f.is_missing: raise HTTPException(404,'Файл не найден')
    state=media_adult_state(db,f,actor,_current_session(request),surface="hidden" if f.is_hidden else "normal")
    if state=='forbidden': raise HTTPException(404,'Файл не найден')
    payload=media_dict(f,state)
    if state=='locked':
        payload['groups']=[];payload['events']=[]
        return payload
    payload['groups']=[{'id':g.id,'name':g.name} for g in db.scalars(select(Group).join(GroupFile,GroupFile.group_id==Group.id).where(GroupFile.file_id==file_id)).all() if group_adult_state(db,g,actor,_current_session(request))=='safe']
    payload['events']=[{'id':e.id,'name':e.name,'date_start':e.date_start.isoformat() if e.date_start else None} for e in db.scalars(select(Event).join(MediaEvent,MediaEvent.event_id==Event.id).where(MediaEvent.file_id==file_id)).all()]
    return payload


@router.get('/media/{file_id}/ocr-blocks')
def media_ocr_blocks(file_id:int,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    media=db.get(MediaFile,file_id)
    if not media or media.is_missing:
        raise HTTPException(404,'Файл не найден')
    state=media_adult_state(db,media,actor,_current_session(request),surface="hidden" if media.is_hidden else "normal")
    if state!='safe':
        raise HTTPException(404,'OCR недоступен или заблокирован.')
    blocks=db.scalars(
        select(MediaOCRBlock).where(MediaOCRBlock.media_id==file_id).order_by(MediaOCRBlock.id).limit(5000)
    ).all()
    return {'media_id':file_id,'width':media.width,'height':media.height,'blocks':[
        {'id':b.id,'text':b.text,'x':b.x,'y':b.y,'width':b.width,'height':b.height,'confidence':b.confidence}
        for b in blocks
    ]}



@router.get('/media/{file_id}/object-boxes')
def media_object_boxes(file_id:int,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    """Return saved Vision object rectangles in normalized image coordinates."""
    media=db.get(MediaFile,file_id)
    if not media or media.is_missing:
        raise HTTPException(404,'Файл не найден')
    if media.is_hidden:
        _require_hidden_album_access(db,actor,request)
    state=media_adult_state(db,media,actor,_current_session(request),surface="hidden" if media.is_hidden else "normal")
    if state!='safe':
        raise HTTPException(404,'Рамки объектов недоступны или заблокированы.')
    if media.media_type!='image':
        raise HTTPException(415,'Рамки объектов доступны только для изображений.')
    rows=db.scalars(
        select(MediaObjectBox).where(MediaObjectBox.media_id==file_id)
        .order_by(MediaObjectBox.id).limit(1000)
    ).all()
    return {'media_id':file_id,'width':media.width,'height':media.height,'objects':[
        {
            'id':row.id,'label':row.label,'description':row.description,
            'x':row.x,'y':row.y,'width':row.width,'height':row.height,
            'confidence':row.confidence,
        }
        for row in rows
    ]}


@router.post('/media/{file_id}/ocr/rescan')
def rescan_media_ocr(file_id:int,request:Request,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    """Re-run only OCR for a single image, without restarting the AI pipeline."""
    media=db.get(MediaFile,file_id)
    if not media or media.is_missing:
        raise HTTPException(404,'Файл не найден')
    if media.media_type!='image':
        raise HTTPException(415,'Повторное OCR поддерживается только для изображений.')
    if media_adult_state(db,media,actor,_current_session(request),surface="hidden" if media.is_hidden else "normal")!='safe':
        raise HTTPException(404,'OCR недоступен или заблокирован.')
    source=Path(media.path)
    if not source.is_file():
        raise HTTPException(410,'Исходный файл недоступен.')
    from app.services.analysis import extract_ocr_blocks_detailed, normalize_ocr_text
    text,status,message,blocks=extract_ocr_blocks_detailed(str(source))
    if status!='completed':
        raise HTTPException(503,message or 'Не удалось выполнить OCR.')
    media.ocr_text=normalize_ocr_text(text)
    db.query(MediaOCRBlock).filter(MediaOCRBlock.media_id==file_id).delete(synchronize_session=False)
    for block in blocks:
        db.add(MediaOCRBlock(
            media_id=file_id,
            text=normalize_ocr_text(block.get('text'))[:4000],
            x=float(block.get('x') or 0),
            y=float(block.get('y') or 0),
            width=float(block.get('width') or 0),
            height=float(block.get('height') or 0),
            confidence=float(block.get('confidence') or 0),
        ))
    db.commit()
    saved_blocks=db.scalars(select(MediaOCRBlock).where(
        MediaOCRBlock.media_id==file_id
    ).order_by(MediaOCRBlock.id).limit(5000)).all()
    return {'ok':True,'media_id':file_id,'status':status,'message':message,'text':media.ocr_text,
            'width':media.width,'height':media.height,'blocks':[
                {'id':b.id,'text':b.text,'x':b.x,'y':b.y,'width':b.width,'height':b.height,'confidence':b.confidence}
                for b in saved_blocks
            ]}


@router.get('/maintenance/previews-ocr')
def preview_ocr_rebuild_status(actor:User=Depends(require_admin)):
    from app.workers.preview_worker import preview_ocr_rebuild_worker
    return preview_ocr_rebuild_worker.status()


@router.post('/maintenance/previews-ocr')
def preview_ocr_rebuild_start(actor:User=Depends(require_admin)):
    from app.workers.preview_worker import preview_ocr_rebuild_worker
    state = preview_ocr_rebuild_worker.start()
    state["message"] = (
        "Пересоздание миниатюр и повторное OCR запущено пакетно."
        if state.get("running") else "Обслуживание изображений уже выполняется."
    )
    return state


@router.get('/media/{file_id}/preview')
def media_preview(file_id:int,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    """Return a compact cached preview without decoding large RAW files in model-sized memory."""
    media=db.get(MediaFile,file_id)
    if not media or media.is_missing:
        raise HTTPException(404,'Файл не найден')
    if media_adult_state(db,media,actor,_current_session(request),surface="hidden" if media.is_hidden else "normal")!='safe':
        raise HTTPException(404,'Предпросмотр недоступен или заблокирован.')
    source=Path(media.path)
    if not source.is_file():
        raise HTTPException(410,'Исходный файл недоступен.')
    folder=resolve_data_path(settings.data_dir)/'thumbnails'
    folder.mkdir(parents=True,exist_ok=True)

    def send_thumbnail(path):
        suffix=Path(path).suffix.lower()
        mime='image/webp' if suffix=='.webp' else 'image/jpeg'
        return FileResponse(path,media_type=mime,headers={'Cache-Control':'private, no-store'})

    existing=(folder/Path(media.thumbnail).name) if media.thumbnail else None
    if existing and existing.is_file():
        # Lazily migrate old still-image/album-art thumbnails as users browse.
        if media.media_type in ('image','video','audio') and existing.suffix.lower() != '.webp':
            try:
                if media.media_type == 'audio':
                    from app.services.audio_analysis import extract_audio_metadata
                    regenerated=extract_audio_metadata(str(source),media_id=media.id).get('thumbnail') or ''
                elif media.media_type == 'video':
                    from app.services.media_preview import create_video_thumbnail
                    regenerated=create_video_thumbnail(source,media.id,frame_time=0.2)
                else:
                    from app.services.media_preview import create_media_thumbnail
                    regenerated=create_media_thumbnail(source,media.id,max_side=512,quality=80)
                if regenerated:
                    media.thumbnail=Path(regenerated).name
                    db.commit()
                    compact=folder/Path(media.thumbnail).name
                    if compact.is_file():
                        try:
                            if compact != existing:
                                existing.unlink(missing_ok=True)
                        except OSError:
                            pass
                        return send_thumbnail(compact)
            except Exception:
                # The cached preview remains usable when an optional RAW decoder
                # is not installed yet; a later browse retries the conversion.
                pass
        return send_thumbnail(existing)
    legacy=folder/f'{media.id}.jpg'
    if legacy.is_file():
        if media.media_type in {'image','video'}:
            try:
                if media.media_type == 'video':
                    from app.services.media_preview import create_video_thumbnail
                    regenerated=create_video_thumbnail(source,media.id,frame_time=0.2)
                else:
                    from app.services.media_preview import create_media_thumbnail
                    regenerated=create_media_thumbnail(source,media.id,max_side=512,quality=80)
                media.thumbnail=Path(regenerated).name
                db.commit()
                modern=folder/Path(media.thumbnail).name
                if modern.is_file():
                    try: legacy.unlink(missing_ok=True)
                    except OSError: pass
                    return send_thumbnail(modern)
            except Exception:
                pass
        media.thumbnail=legacy.name
        db.commit()
        return send_thumbnail(legacy)
    try:
        if media.media_type=='video' or source.suffix.lower() in VIDEO:
            from app.services.media_preview import create_video_thumbnail
            media.thumbnail=create_video_thumbnail(source,media.id,frame_time=0.2)
            target=folder/Path(media.thumbnail).name
        elif media.media_type=='audio' or source.suffix.lower() in AUDIO:
            from app.services.audio_analysis import extract_audio_metadata
            audio_meta=extract_audio_metadata(str(source),media_id=media.id)
            media.thumbnail=str(audio_meta.get('thumbnail') or '')
            if not media.thumbnail:
                raise RuntimeError('Не удалось создать миниатюру аудио.')
            target=folder/Path(media.thumbnail).name
        else:
            from app.services.media_preview import create_media_thumbnail
            media.thumbnail=create_media_thumbnail(source,media.id,max_side=512,quality=80)
            target=folder/Path(media.thumbnail).name
        db.commit()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503,f'Не удалось создать предпросмотр: {exc}') from exc
    final_path=(folder/Path(media.thumbnail).name) if media.thumbnail else (target if 'target' in locals() else legacy)
    if not final_path.is_file():
        raise HTTPException(503,'Миниатюра не была создана.')
    return send_thumbnail(final_path)


@router.get('/media/{file_id}/content')
def media_content(file_id:int,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    f=db.get(MediaFile,file_id)
    if not f or f.is_missing: raise HTTPException(404,'Файл не найден')
    if media_adult_state(db,f,actor,_current_session(request),surface="hidden" if f.is_hidden else "normal")!='safe':
        raise HTTPException(404,'Файл недоступен или заблокирован.')
    path=Path(f.path)
    if not path.is_file(): raise HTTPException(410,'Исходный файл недоступен. Возможно, диск отключён или файл перемещён.')
    # Browsers cannot display camera RAW containers; render a high-quality, bounded
    # 2048px JPEG directly from the developed RAW without persisting another copy.
    from app.services.metadata import RAW_EXT
    if path.suffix.lower() in RAW_EXT:
        from fastapi.responses import Response
        from app.services.media_preview import prepare_media_image_bytes
        try:
            rendered = prepare_media_image_bytes(path, "lightbox")
        except Exception as exc:
            raise HTTPException(503, f'Не удалось проявить RAW для просмотра: {exc}') from exc
        return Response(
            content=rendered, media_type="image/jpeg",
            headers={"Cache-Control":"private, no-store"},
        )
    mime=None
    try:
        import mimetypes
        mime=mimetypes.guess_type(path.name)[0]
    except Exception: pass
    return FileResponse(path,media_type=mime or 'application/octet-stream',filename=path.name,content_disposition_type='inline',headers={'Cache-Control':'private, no-store'})


@router.post('/media/{file_id}/adult')
def set_media_adult(file_id:int,payload:dict,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    media=db.get(MediaFile,file_id)
    if not media: raise HTTPException(404,'Файл не найден')
    next_value=bool(payload.get('is_adult',True))
    if not next_value:
        protected_groups=db.scalars(select(Group).join(GroupFile,GroupFile.group_id==Group.id).where(GroupFile.file_id==file_id)).all()
        protected_groups=[g for g in protected_groups if g.is_adult or _has_adult_marker(g.name,g.description,g.rules,g.auto_created_from)]
        if protected_groups:
            names=', '.join(g.name for g in protected_groups[:3])
            raise HTTPException(409,f'Сначала удали материал из защищённых групп: {names}. Отметка файла не может отменить защиту группы.')
    media.is_adult=next_value
    media.adult_classification='confirmed' if media.is_adult else 'safe'
    media.adult_source='manual' if media.is_adult else 'reviewed'
    media.adult_reason='Отмечено пользователем' if media.is_adult else 'Снята отметка 18+ пользователем'
    media.adult_confidence=1.0 if media.is_adult else 0.0
    db.commit()
    return {'ok':True,'is_adult':media.is_adult}



@router.get('/groups')
def groups(request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    session_id=_current_session(request); items=[]
    for g in db.scalars(select(Group).order_by(Group.name)).all():
        state=group_adult_state(db,g,actor,session_id)
        if state=='forbidden': continue
        visible_count = None
        if state != 'locked':
            members = db.scalars(select(MediaFile).join(GroupFile, GroupFile.file_id == MediaFile.id).where(
                GroupFile.group_id == g.id, MediaFile.is_missing.is_(False)
            )).all()
            visible_count = sum(1 for media in members if media_adult_state(db, media, actor, session_id) != 'forbidden')
        items.append({"id":g.id,"name":"Закрытая группа 18+" if state=='locked' else g.name,
            "description":"" if state=='locked' else g.description,"kind":g.kind,"rules":"" if state=='locked' else g.rules,
            "auto_enabled":g.auto_enabled,"threshold":g.threshold,"count":visible_count,
            "is_adult":bool(g.is_adult or any(token in (g.name + " " + g.description + " " + g.rules).casefold() for token in ("18+", "18 plus", "nsfw", "adult", "xxx", "эротик", "порно", "для взрослых"))),"adult_locked":state=='locked',"adult_access_mode":g.adult_access_mode,
            "is_auto_generated":bool(g.is_auto_generated),
            "is_album":bool(g.is_auto_generated and (
                (g.auto_created_from or "").startswith(("ai-album:", "ai-archive:"))
                or g.auto_created_from == "ai"
            )),
            "is_user_modified":bool(g.is_user_modified),"is_pinned":bool(g.is_pinned)})
    return items


@router.post('/groups/regenerate-ai')
def request_ai_group_regeneration(
    actor:User=Depends(require_admin),
    db:Session=Depends(get_db),
):
    """Queue an explicit replacement of the AI-generated groups for the current scope."""
    catalog_id = processing_scope.get_active_catalog_id()
    if catalog_id is not None:
        catalog = db.get(Catalog, int(catalog_id))
        if not catalog:
            raise HTTPException(404, "Выбранный каталог больше не существует.")
        scope_label = catalog.name
    else:
        scope_label = "Вся библиотека"

    grouping_scopes = archive_grouping_catalog_scopes(db, catalog_id)

    scope_keys = []
    for grouping_scope in grouping_scopes:
        scope_key = archive_grouping_scope_key(grouping_scope)
        scope_keys.append(scope_key)
        state = db.get(ArchiveGroupingState, scope_key)
        if state is None:
            state = ArchiveGroupingState(scope_key=scope_key, catalog_id=grouping_scope)
            db.add(state)
        state.catalog_id = grouping_scope
        state.force_requested = True
        state.status = "queued"
        state.error = "Пользователь запросил принудительную пакетную генерацию групп."
    db.commit()

    # Start an idle worker without unpausing it. If processing is paused, the
    # explicit request remains durable until the queue is resumed.
    try:
        processor.start()
    except RuntimeError:
        logger.warning("AI grouping request was saved but the processor loop is not bound yet.")

    return {
        "ok": True,
        "queued": True,
        "catalog_id": catalog_id,
        "scope_keys": scope_keys,
        "message": (
            f"Перегенерация AI-групп для области «{scope_label}» поставлена в очередь. "
            "Она начнётся на финальном этапе 9 только после завершения этапов 1–8, включая Qdrant, Kùzu и распознавание лиц; "
            "предыдущие группы останутся доступны до успешной замены."
        ),
    }


@router.post('/groups')
def create_group(payload:dict,request:Request,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    name=str(payload.get('name','')).strip()
    if not name: raise HTTPException(400,'Название обязательно')
    kind=payload.get('kind','semantic')
    if kind not in ('semantic','folder'): raise HTTPException(400,'Тип группы должен быть semantic или folder')
    is_adult=bool(payload.get('is_adult',False))
    path_hint=any(token in (name+' '+str(payload.get('rules') or '')).casefold() for token in ('18+','18 plus','nsfw','adult','xxx','эротик','порно','для взрослых'))
    is_adult = is_adult or path_hint
    access_mode=str(payload.get('adult_access_mode','owner_admin'))
    if access_mode not in ('owner_admin','selected_users','password'): raise HTTPException(400,'Неизвестный режим доступа 18+')
    password_hash=None
    if is_adult and access_mode=='password':
        password=str(payload.get('password') or '')
        if len(password)<12: raise HTTPException(400,'Пароль группы должен содержать минимум 12 символов.')
        password_hash=password_hasher.hash(password)
    if is_adult and actor.role!='owner' and access_mode!='owner_admin':
        raise HTTPException(403,'Только владелец может создавать группы с расширенными правилами доступа.')
    g=Group(name=name,description=payload.get('description',''),kind=kind,rules=payload.get('rules',''),
        auto_enabled=bool(payload.get('auto_enabled',False)),threshold=max(.1,min(1,float(payload.get('threshold',.65)))),
        is_adult=is_adult,adult_access_mode=access_mode,password_hash=password_hash)
    db.add(g); db.commit(); db.refresh(g)
    return {"id":g.id,"name":g.name,"is_adult":g.is_adult,"adult_access_mode":g.adult_access_mode}


@router.patch('/groups/{group_id}')
def update_group(group_id:int,payload:dict,background_tasks:BackgroundTasks,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    g=db.get(Group,group_id)
    if not g: raise HTTPException(404,'Группа не найдена')
    for key in ('name','description','kind','rules','auto_enabled'):
        if key in payload: setattr(g,key,payload[key])
    if g.is_auto_generated and any(key in payload for key in ('name','description','kind','rules','threshold')):
        g.is_user_modified = True
    if 'is_pinned' in payload:
        g.is_pinned = bool(payload.get('is_pinned'))
    if 'threshold' in payload: g.threshold=max(.1,min(1,float(payload['threshold'])))
    if 'is_adult' in payload or 'adult_access_mode' in payload or 'password' in payload:
        if actor.role!='owner': raise HTTPException(403,'Только владелец может изменять защиту группы 18+.')
        if 'is_adult' in payload: g.is_adult=bool(payload['is_adult'])
        if 'adult_access_mode' in payload:
            mode=str(payload['adult_access_mode'])
            if mode not in ('owner_admin','selected_users','password'): raise HTTPException(400,'Неизвестный режим доступа 18+')
            if mode=='password' and not (payload.get('password') or g.password_hash):
                raise HTTPException(400,'Для парольной группы задай пароль минимум из 12 символов.')
            if mode != g.adult_access_mode:
                db.query(GroupPermission).filter(GroupPermission.group_id==g.id).delete(synchronize_session=False)
            g.adult_access_mode=mode
        if 'password' in payload:
            password=str(payload.get('password') or '')
            if password and len(password)<12: raise HTTPException(400,'Пароль группы должен содержать минимум 12 символов.')
            g.password_hash=password_hasher.hash(password) if password else None
            if password: g.adult_access_mode='password'
        db.query(GroupUnlock).filter(GroupUnlock.group_id==g.id).delete(synchronize_session=False)
    db.commit()
    background_tasks.add_task(_sync_group_index,group_id,g.name)
    return {"ok":True,"sync_queued":True}


@router.get('/groups/{group_id}/permissions')
def group_permissions(group_id:int,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    group=db.get(Group,group_id)
    if not group: raise HTTPException(404,'Группа не найдена')
    if actor.role!='owner': raise HTTPException(403,'Список разрешённых пользователей виден только владельцу.')
    return {'user_ids':db.scalars(select(GroupPermission.user_id).where(GroupPermission.group_id==group_id,GroupPermission.can_view.is_(True))).all()}


@router.put('/groups/{group_id}/permissions')
def set_group_permissions(group_id:int,payload:dict,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    group=db.get(Group,group_id)
    if not group: raise HTTPException(404,'Группа не найдена')
    if actor.role!='owner': raise HTTPException(403,'Только владелец может выдавать доступ к группе 18+.')
    ids=payload.get('user_ids') or []
    if not isinstance(ids,list) or len(ids)>500: raise HTTPException(400,'Некорректный список пользователей')
    db.query(GroupPermission).filter(GroupPermission.group_id==group_id).delete(synchronize_session=False)
    for raw_id in ids:
        try: uid=int(raw_id)
        except (TypeError,ValueError): continue
        user=db.get(User,uid)
        if user and user.is_active and user.can_view_adult:
            db.add(GroupPermission(group_id=group_id,user_id=uid,can_view=True))
    db.commit()
    return {'ok':True,'granted':len(ids)}


@router.post('/groups/{group_id}/unlock')
def unlock_group(group_id:int,payload:dict,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    group=db.get(Group,group_id)
    if not group or not (group.is_adult or any(token in (group.name + ' ' + group.description + ' ' + group.rules).casefold() for token in ('18+', '18 plus', 'nsfw', 'adult', 'xxx', 'эротик', 'порно', 'для взрослых'))): raise HTTPException(404,'Группа не найдена')
    if actor.role!='owner' and not actor.can_view_adult: raise HTTPException(403,'У аккаунта нет доступа к материалам 18+.')
    if group.adult_access_mode=='owner_admin' and actor.role not in ('owner','admin'):
        raise HTTPException(403,'Группа доступна только владельцу и администраторам.')
    if group.adult_access_mode=='selected_users' and actor.role!='owner':
        if not db.scalar(select(GroupPermission.id).where(GroupPermission.group_id==group.id,GroupPermission.user_id==actor.id,GroupPermission.can_view.is_(True))):
            raise HTTPException(403,'Владелец не предоставил доступ к этой группе.')
    if group.adult_access_mode=='password' and actor.role!='owner':
        _verify_unlock_password(db, f'group:{group.id}:{actor.id}', group.password_hash,
                                str(payload.get('password') or ''), 'Неверный пароль группы.')
    sid=_current_session(request)
    if not sid: raise HTTPException(401,'Сессия не найдена.')
    from datetime import timedelta
    expires=datetime.utcnow()+timedelta(minutes=max(1,min(1440,int(getattr(settings,"adult_unlock_minutes",20) or 20))))
    item=db.scalar(select(GroupUnlock).where(GroupUnlock.group_id==group.id,GroupUnlock.session_id==sid))
    if item: item.expires_at=expires; item.user_id=actor.id
    else: db.add(GroupUnlock(group_id=group.id,session_id=sid,user_id=actor.id,expires_at=expires))
    db.commit()
    return {'ok':True,'expires_at':expires.isoformat(),'message':'Группа разблокирована на 20 минут для этой сессии.'}


@router.post('/groups/{group_id}/populate')
async def populate_group(group_id:int,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    group=db.get(Group,group_id)
    if not group: raise HTTPException(404,'Группа не найдена')
    if not group.auto_enabled: return {"added":0,"message":"Автодобавление выключено для этой группы"}
    stmt=select(MediaFile).where(MediaFile.status=='completed',MediaFile.is_missing.is_(False))
    if group.kind=='folder':
        root=(group.rules or '').strip().strip('"')
        if not root: raise HTTPException(400,'Для группы по каталогу укажи абсолютный путь в поле правил')
        candidates=db.scalars(stmt.where(MediaFile.path.startswith(root.rstrip('/\\')+os.sep))).all()
        selected=[f.id for f in candidates]
    else:
        prompt=f"{group.name}. {group.description}. Правила: {group.rules}. Подходящий материал для этой коллекции."
        try:
            vector=await OllamaService().embed(prompt)
            points=processor.vectors.search(vector,limit=10000)
            selected=[int(point.id) for point in points if float(getattr(point,'score',0) or 0)>=group.threshold]
        except Exception as exc:
            raise HTTPException(502,f'Семантическое наполнение недоступно: {exc}')
    added=0
    group_is_adult = bool(group.is_adult or any(token in (group.name + ' ' + group.description + ' ' + group.rules).casefold() for token in ('18+', '18 plus', 'nsfw', 'adult', 'xxx', 'эротик', 'порно', 'для взрослых')))
    for file_id in selected:
        media = db.get(MediaFile,file_id)
        if media and not db.scalar(select(GroupFile.id).where(GroupFile.group_id==group_id,GroupFile.file_id==file_id)):
            db.add(GroupFile(group_id=group_id,file_id=file_id,source='semantic-backfill' if group.kind=='semantic' else 'folder-backfill')); added+=1
        if media and group_is_adult and not media.is_adult:
            media.is_adult=True; media.adult_classification='confirmed'; media.adult_source='group'
            media.adult_confidence=1.0; media.adult_reason='Материал добавлен в защищённую группу 18+.'
    db.commit()
    if processor.graph.conn:
        for file_id in selected:
            if db.scalar(select(GroupFile.id).where(GroupFile.group_id==group_id,GroupFile.file_id==file_id)):
                processor.graph.add_group_link(str(file_id),str(group.id),group.name)
    return {"added":added,"checked":len(selected),"message":"Исторические материалы проверены"}


@router.delete('/groups/{group_id}')
def delete_group(group_id:int,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    g=db.get(Group,group_id)
    if not g: raise HTTPException(404,'Группа не найдена')
    processor.graph.delete_group_links(str(group_id))
    if g.is_adult or any(token in (g.name + ' ' + g.description + ' ' + g.rules).casefold() for token in ('18+', '18 plus', 'nsfw', 'adult', 'xxx', 'эротик', 'порно', 'для взрослых')):
        member_ids = db.scalars(select(GroupFile.file_id).where(GroupFile.group_id == group_id)).all()
        for file_id in member_ids:
            media = db.get(MediaFile, file_id)
            if media and not media.is_adult:
                media.is_adult = True; media.adult_classification = 'confirmed'; media.adult_source = 'group'
                media.adult_confidence = 1.0; media.adult_reason = 'Защита сохранена после удаления группы 18+.'
    db.query(GroupFile).filter(GroupFile.group_id==group_id).delete(synchronize_session=False)
    db.delete(g); db.commit(); return {"ok":True}


@router.delete('/groups')
def delete_all_groups_endpoint(actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    """Delete every group; original media and file-level adult protections remain."""
    return delete_all_groups_service(db, processor.graph.delete_group_links)


@router.get('/groups/{group_id}/files')
def group_files(group_id:int,page:int=1,request:Request=None,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    group=db.get(Group,group_id)
    if not group: raise HTTPException(404,'Группа не найдена')
    group_state=group_adult_state(db,group,actor,_current_session(request))
    if group_state=='forbidden': raise HTTPException(404,'Группа не найдена')
    stmt=select(MediaFile).join(GroupFile,GroupFile.file_id==MediaFile.id).where(GroupFile.group_id==group_id,MediaFile.is_missing.is_(False),MediaFile.is_hidden.is_(False)).order_by(_timeline_datetime_sql().desc(), MediaFile.id.desc())
    rows=db.scalars(stmt.offset((max(1,page)-1)*48).limit(144)).all()
    items=[]
    for f in rows:
        state=media_adult_state(db,f,actor,_current_session(request))
        if state!='forbidden': items.append(media_dict(f,state))
    return {"items":items[:48],"adult_locked":group_state=='locked'}


@router.post('/groups/{group_id}/files/{file_id}')
def add_to_group(group_id:int,file_id:int,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    if not db.get(Group,group_id) or not db.get(MediaFile,file_id): raise HTTPException(404,'Группа или файл не найдены')
    if not db.scalar(select(GroupFile).where(GroupFile.group_id==group_id,GroupFile.file_id==file_id)):
        db.add(GroupFile(group_id=group_id,file_id=file_id,source='manual'))
    group=db.get(Group,group_id)
    if group and group.is_auto_generated:
        group.is_user_modified = True
    db.commit()
    if group and (group.is_adult or any(token in (group.name + ' ' + group.description + ' ' + group.rules).casefold() for token in ('18+', '18 plus', 'nsfw', 'adult', 'xxx', 'эротик', 'порно', 'для взрослых'))):
        media=db.get(MediaFile,file_id)
        if media and not media.is_adult:
            media.is_adult=True; media.adult_source='group'; media.adult_classification='confirmed'
            media.adult_confidence=1.0; media.adult_reason='Материал добавлен в защищённую группу 18+.'
            db.commit()
    if group and processor.graph.conn:
        processor.graph.add_group_link(str(file_id),str(group.id),group.name)
    return {"ok":True}


@router.delete('/groups/{group_id}/files/{file_id}')
def remove_from_group(group_id:int,file_id:int,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    row=db.scalar(select(GroupFile).where(GroupFile.group_id==group_id,GroupFile.file_id==file_id))
    if row:
        group = db.get(Group, group_id)
        if group and group.is_auto_generated:
            group.is_user_modified = True
        db.delete(row)
        # File-level adult marking is persistent: removing group membership must
        # never make the item public. Only an explicit unmark action may do that.
        db.commit()
        processor.graph.remove_group_link(str(file_id),str(group_id))
    return {"ok":True}


def _normalize_job_status_counts(raw_counts: dict[str, int]) -> dict[str, int]:
    """Normalize legacy/retry statuses into the four stable dashboard buckets."""
    values = {str(key): max(0, int(value or 0)) for key, value in (raw_counts or {}).items()}
    return {
        "queued": values.get("queued", 0) + values.get("retry_wait", 0),
        "processing": values.get("processing", 0),
        "completed": values.get("completed", 0),
        "error": values.get("error", 0) + values.get("failed", 0),
        "cancelled": values.get("cancelled", 0),
    }


@router.get('/jobs')
def jobs(
    offset:int=Query(0,ge=0),
    limit:int=Query(100,ge=1,le=500),
    status_filter:str|None=None,
    catalog_id:int|None=Query(None,ge=1),
    request:Request=None,
    actor:User=Depends(require_user),
    db:Session=Depends(get_db),
):
    # The dashboard describes the current state of each file, not its historical
    # retry records. Use only the newest Job row per media file for counts and pages.
    allowed_statuses={None,'queued','retry_wait','processing','completed','error','failed','cancelled'}
    if status_filter not in allowed_statuses:
        raise HTTPException(400,'Недопустимый фильтр статуса задачи.')

    latest_jobs=(
        select(func.max(Job.id).label("job_id"))
        .group_by(Job.file_id)
        .subquery()
    )
    base_query=(
        select(Job)
        .join(latest_jobs,Job.id==latest_jobs.c.job_id)
        .join(MediaFile,MediaFile.id==Job.file_id)
        .where(MediaFile.is_missing.is_(False))
    )
    if catalog_id is not None:
        catalog=db.get(Catalog,catalog_id)
        if not catalog:
            raise HTTPException(404,'Каталог не найден.')
        if actor.role!='owner' and _has_adult_marker(catalog.path,catalog.name):
            raise HTTPException(403,'Нет доступа к этому каталогу.')
        scope_filter=catalog_path_filter(db,catalog_id)
        if scope_filter is not None:
            base_query=base_query.where(scope_filter)
    elif actor.role!='owner':
        protected_catalogs=db.scalars(select(Catalog).where(Catalog.enabled.is_(True))).all()
        allowed_filters=[
            catalog_path_filter(db,item.id)
            for item in protected_catalogs
            if not _has_adult_marker(item.path,item.name)
        ]
        if allowed_filters:
            base_query=base_query.where(or_(*allowed_filters))
        else:
            base_query=base_query.where(False)

    if status_filter == "error":
        base_query=base_query.where(Job.status.in_(("error", "failed")))
    elif status_filter == "queued":
        base_query=base_query.where(Job.status.in_(("queued", "retry_wait")))
    elif status_filter:
        base_query=base_query.where(Job.status==status_filter)
    filtered_query=base_query.subquery()
    total=int(db.scalar(select(func.count()).select_from(filtered_query)) or 0)
    raw_counts={
        str(status):int(count)
        for status,count in db.execute(
            select(filtered_query.c.status,func.count()).group_by(filtered_query.c.status)
        ).all()
    }
    counts=_normalize_job_status_counts(raw_counts)
    output=[]
    rows=db.scalars(base_query.order_by(Job.id.desc()).offset(offset).limit(limit)).all()
    for job in rows:
        media=db.get(MediaFile,job.file_id)
        if not media:
            continue
        state=media_adult_state(db,media,actor,_current_session(request),surface="hidden" if media.is_hidden else "normal")
        if state=='forbidden':
            continue
        output.append({
            "id":job.id,"file_id":job.file_id,
            "file":"Контент 18+" if state=='locked' else media.name,
            "path":"" if state=='locked' else media.path,
            "status":job.status,"stage":job.stage,
            "error":"" if state=='locked' else job.error,
            "attempts":job.attempts,
            "updated_at":job.updated_at.isoformat() if job.updated_at else None,
        })
    return {
        "items":output,"total":total,"offset":offset,"limit":limit,"counts":counts,
        "has_more":offset+len(rows)<total,"status_filter":status_filter,"catalog_id":catalog_id,
    }

@router.post('/jobs/{job_id}/retry')
def retry_job(job_id:int,db:Session=Depends(get_db)):
    job=db.get(Job,job_id)
    if not job: raise HTTPException(404,'Задача не найдена')
    media=db.get(MediaFile,job.file_id)
    resume_stage=_resume_stage_for_job(db,job,media) if media else 1
    # Keep verified earlier stages and regenerate the failed stage onward.
    for record in db.scalars(select(ProcessingStageRecord).where(
        ProcessingStageRecord.job_id==job.id,
        ProcessingStageRecord.stage_index>=resume_stage
    )).all():
        db.delete(record)
    job.status='queued'
    job.stage=f"resume:{resume_stage}" if resume_stage>1 else 'queued'
    job.error='';job.attempts=0;job.retry_after=None;job.lease_until=None;job.worker_id=''
    if media:
        media.status='queued';media.stage=job.stage
        media.progress=max(0,(resume_stage-1)*12)
        media.error='';media.analysis_fingerprint=''
    db.commit()
    processor.resume()
    processor.start()
    return {"ok":True,"resume_stage":resume_stage,"message":f"Повторный запуск с этапа {resume_stage}/9."}

@router.post('/processing/restart-current')
def restart_current_processing(payload:dict,actor:User=Depends(require_admin)):
    """Safely reset only the expected active AI file and restart it from metadata."""
    expected_job_id=payload.get('job_id')
    try:
        expected_job_id=int(expected_job_id) if expected_job_id is not None else None
    except (TypeError,ValueError):
        raise HTTPException(400,'Некорректный ID AI-задачи.')
    try:
        current=processor.request_reset_current(expected_job_id=expected_job_id)
    except RuntimeError as exc:
        raise HTTPException(409,str(exc)) from exc
    # The processor exits the current model/FFmpeg/OCR operation at its next
    # safe checkpoint, clears only this file's partial AI results, and queues it
    # from stage 1. Resume so the requested reset actually starts over.
    processor.resume()
    return {
        'ok':True,
        'job_id':current['job_id'],
        'file_id':current['file_id'],
        'file':current['name'],
        'message':f"Запрошен безопасный сброс файла «{current['name']}». После завершения текущего вызова он будет поставлен в очередь заново с этапа 1/9."
    }


_PROCESSING_STAGES = [
    (1, "Метаданные и дата съёмки"),
    (2, "Создание миниатюр"),
    (3, "Whisper, кадры, OCR и обнаружение лиц"),
    (4, "Ollama Vision и итоговая сводка"),
    (5, "События и локальные связи"),
    (6, "Векторизация и Qdrant"),
    (7, "Граф связей KùzuDB"),
    (8, "Глобальная кластеризация лиц"),
    (9, "Макро-кластеризация и ИИ-альбомы"),
]
_STAGE_INDEX_BY_KEY = {
    "metadata": 1, "preprocessing": 2, "transcription": 3,
    "video_frames": 3, "ocr": 3, "visual_analysis": 4,
    "summarization": 4, "grouping": 5, "embedding": 6,
    "graph": 7, "completed": 7, "face_detection": 8, "face_ai": 8,
    "archive_grouping_batch": 9, "stage_9_failed": 9, "catalog_completed": 9,
}
_STAGE_LABEL_BY_INDEX = {
    1: "Метаданные",
    2: "Подготовка",
    3: "OCR и локальное обнаружение лиц",
    4: "Vision и сводка",
    5: "События и связи",
    6: "Семантический индекс",
    7: "Граф связей",
    8: "Кластеризация лиц",
}


def _archive_album_stage_projection(
    db: Session,
    catalog_id: int | None,
    total_files: int,
    actor: User | None = None,
) -> dict[str, Any]:
    """Project durable per-scope album state as the catalog-wide ninth progress stage."""
    if catalog_id is None and actor is not None and actor.role != "owner":
        # Aggregate only catalogs the caller may already see. Do not expose
        # progress/errors for protected catalogs through a library-wide summary.
        visible_catalogs = db.scalars(select(Catalog).where(Catalog.enabled.is_(True))).all()
        scopes = sorted(
            int(catalog.id)
            for catalog in visible_catalogs
            if not _has_adult_marker(catalog.path, catalog.name)
        )
    else:
        scopes = archive_grouping_catalog_scopes(db, catalog_id)
    if not scopes and catalog_id is not None:
        scopes = [catalog_id]
    states = []
    for scope_id in scopes:
        state = db.get(ArchiveGroupingState, archive_grouping_scope_key(scope_id))
        if state is not None:
            states.append(state)

    if total_files <= 0:
        state_name = "skipped"
        progress = processed = 0
    elif not settings.auto_create_groups and not any(bool(item.force_requested) for item in states):
        state_name = "skipped"
        progress = 100
        processed = total_files
    elif len(states) == len(scopes) and all(
        str(item.status or "") in {"completed", "empty", "cached", "disabled"}
        and int(item.progress or 0) >= 100
        for item in states
    ):
        state_name = "skipped" if all(str(item.status or "") == "disabled" for item in states) else "completed"
        progress = 100
        processed = total_files
    elif any(str(item.status or "") == "failed" for item in states):
        state_name = "failed"
        progress = 0
        processed = 0
    elif any(str(item.status or "") in {"processing", "writing"} for item in states):
        state_name = "processing"
        progress = round(sum(max(0, min(100, int(item.progress or 0))) for item in states) / max(1, len(states)))
        processed = int(total_files * progress / 100)
    else:
        state_name = "pending"
        progress = 0
        processed = 0

    return {
        "index": 9,
        "key": "stage_9",
        "label": "Макро-кластеризация и ИИ-альбомы",
        "state": state_name,
        "description": (
            "После Qdrant, связей Kùzu и глобальной кластеризации лиц создаются крупные "
            "семантические альбомы. Кластеры меньше порога не публикуются."
        ),
        "total": total_files,
        "eligible_total": total_files,
        "completed": total_files if state_name in {"completed", "skipped"} else 0,
        "skipped": total_files if state_name == "skipped" else 0,
        "processed": processed,
        "estimated_processed": processed,
        "verified": total_files if state_name in {"completed", "skipped"} else 0,
        "unverified": 0,
        "remaining": max(0, total_files - processed),
        "queued": max(0, total_files - processed) if state_name == "pending" else 0,
        "processing": 1 if state_name == "processing" else 0,
        "errors": sum(1 for item in states if str(item.status or "") == "failed"),
        "progress": progress,
        "eta_seconds": None,
        "eta_sample_count": 0,
        "eta_estimated_files": 0,
        "eta_missing_files": max(0, total_files - processed),
        "eta_coverage_percent": 0,
        "eta_complete": state_name in {"completed", "skipped"},
        "group_count": sum(int(item.group_count or 0) for item in states),
        "cluster_count": sum(int(item.cluster_count or 0) for item in states),
        "state_details": [
            {
                "scope_key": str(item.scope_key),
                "status": str(item.status or ""),
                "progress": int(item.progress or 0),
                "error": str(item.error or "")[:500],
            }
            for item in states
        ],
    }


def _catalog_path_contains(path_value: str, root_value: str) -> bool:
    try:
        path_norm=os.path.normcase(os.path.abspath(str(path_value)))
        root_norm=os.path.normcase(os.path.abspath(str(root_value))).rstrip(os.sep)
        return path_norm==root_norm or path_norm.startswith(root_norm+os.sep)
    except (OSError,ValueError,TypeError):
        return False


def _resume_stage_for_job(db: Session, job: Job, media: MediaFile) -> int:
    """Return a stage only when every earlier stage has a durable success/skip record."""
    records=db.scalars(select(ProcessingStageRecord).where(
        ProcessingStageRecord.job_id==job.id
    )).all()
    by_index={int(record.stage_index):record for record in records}
    stage=str(job.stage or "")
    target=0
    if stage.startswith("resume:"):
        try: target=max(1,min(7,int(stage.split(":",1)[1])))
        except (TypeError,ValueError): target=0
    if not target:
        target=_STAGE_INDEX_BY_KEY.get(stage) or _STAGE_INDEX_BY_KEY.get(str(media.stage or "")) or 0
    if not target:
        active=next((record for record in records if record.status in {"processing","failed","pending"}),None)
        if active:
            target=max(1,min(7,int(active.stage_index)))
        else:
            completed=max(
                (int(record.stage_index) for record in records if record.status in {"completed","skipped"}),
                default=0
            )
            target=max(1,min(7,completed+1))
    for required in range(1,target):
        record=by_index.get(required)
        if record is None or record.status not in {"completed","skipped"}:
            return 1
    return max(1,min(7,target))


def _disable_catalog_and_queues(db: Session, catalog: Catalog) -> dict:
    catalog_id=int(catalog.id)
    catalog.enabled=False
    catalog.watch=False
    scope_filter=catalog_path_filter(db,catalog_id)
    media_rows=db.scalars(select(MediaFile).where(scope_filter)).all()
    other_enabled=db.scalars(select(Catalog).where(
        Catalog.enabled.is_(True),Catalog.id!=catalog_id
    )).all()
    exclusive_ids=[]
    shared_ids=[]
    for media in media_rows:
        shared=any(_catalog_path_contains(media.path,other.path) for other in other_enabled)
        if shared:
            shared_ids.append(int(media.id))
        else:
            exclusive_ids.append(int(media.id))
            media.is_missing=True

    queued_ai=0
    for job in db.scalars(select(Job).where(
        Job.file_id.in_(exclusive_ids),Job.status.in_(("queued","processing"))
    )).all() if exclusive_ids else []:
        media=db.get(MediaFile,job.file_id)
        resume_at=_resume_stage_for_job(db,job,media) if media else 1
        job.status="cancelled"
        job.stage=f"resume:{resume_at}"
        job.error="Каталог выключен пользователем"
        job.lease_until=None;job.retry_after=None;job.worker_id=""
        if media and media.status!="completed":
            media.status="cancelled";media.stage=f"resume:{resume_at}";media.error=""
        queued_ai+=1

    queued_hash=0
    for job in db.scalars(select(HashJob).where(
        HashJob.file_id.in_(exclusive_ids),HashJob.status.in_(("pending","processing"))
    )).all() if exclusive_ids else []:
        job.status="cancelled";job.error="Каталог выключен пользователем"
        job.lease_until=None;job.retry_after=None;job.worker_id=""
        media=db.get(MediaFile,job.file_id)
        if media and media.hash_status!="done":
            media.hash_status="cancelled"
        queued_hash+=1

    return {
        "media_count":len(media_rows),
        "hidden_count":len(exclusive_ids),
        "exclusive_file_ids":exclusive_ids,
        "shared_file_ids":shared_ids,
        "cancelled_ai":queued_ai,
        "cancelled_hash":queued_hash,
    }


def _enable_catalog_and_queues(db: Session, catalog: Catalog) -> dict:
    catalog.enabled=True
    scope_filter=catalog_path_filter(db,catalog.id)
    media_rows=db.scalars(select(MediaFile).where(scope_filter)).all()
    restored=0;queued_ai=0;queued_hash=0
    for media in media_rows:
        if Path(media.path).is_file() and media.is_missing:
            media.is_missing=False
            restored+=1
        job=db.scalar(select(Job).where(Job.file_id==media.id,Job.status=="cancelled").order_by(Job.id.desc()).limit(1))
        if job:
            job.status="queued"
            if not str(job.stage or "").startswith("resume:"):
                job.stage="queued"
            job.error="";job.attempts=0;job.retry_after=None;job.lease_until=None;job.worker_id=""
            if media.status!="completed":
                media.status="queued";media.stage=job.stage;media.progress=0;media.error=""
            queued_ai+=1
        hash_job=db.scalar(select(HashJob).where(HashJob.file_id==media.id,HashJob.status=="cancelled"))
        if hash_job and Path(media.path).is_file():
            hash_job.status="pending";hash_job.error="";hash_job.attempts=0
            hash_job.retry_after=None;hash_job.lease_until=None;hash_job.worker_id=""
            if not hash_job.perceptual_only:
                media.hash_status="pending"
            queued_hash+=1
    processing_scope.set_active_catalog_id(catalog.id)
    return {"restored":restored,"queued_ai":queued_ai,"queued_hash":queued_hash}


def _processing_stage_summary_impl(
    catalog_id: int | None = Query(None, ge=1),
    actor: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    """Return real per-stage counters from durable stage records and latest jobs."""
    if catalog_id is not None:
        catalog = db.get(Catalog, catalog_id)
        if not catalog:
            raise HTTPException(404, "Каталог не найден.")
        if actor.role != "owner" and _has_adult_marker(catalog.path, catalog.name):
            raise HTTPException(403, "Нет доступа к этому каталогу.")
        scope_filter = catalog_path_filter(db, catalog_id)
    else:
        scope_filter = None

    latest_jobs = (
        select(func.max(Job.id).label("job_id"), Job.file_id.label("file_id"))
        .group_by(Job.file_id).subquery()
    )
    # Load only the columns consumed by this endpoint. Hydrating the full
    # MediaFile model makes the dashboard depend on every optional column in
    # the current release and can raise "no such column" on older SQLite DBs.
    query = processing_stage_rows_query(latest_jobs, scope_filter)
    if catalog_id is None and actor.role != "owner":
        # Do not expose protected catalog rows in an account-wide summary.
        protected_catalogs = db.scalars(select(Catalog).where(Catalog.enabled.is_(True))).all()
        allowed_filters = [catalog_path_filter(db, item.id) for item in protected_catalogs
                           if not _has_adult_marker(item.path, item.name)]
        if allowed_filters:
            query = query.where(or_(*allowed_filters))
        else:
            query = query.where(False)
    rows = db.execute(query).all()
    job_ids = [int(job.id) for _media, job in rows if job is not None]
    record_map = {}
    if job_ids:
        try:
            records = []
            # Keep the query below SQLite's variable limit for large photo libraries.
            for offset in range(0, len(job_ids), 500):
                batch_ids = job_ids[offset:offset + 500]
                records.extend(db.execute(
                    select(
                        ProcessingStageRecord.job_id.label("job_id"),
                        ProcessingStageRecord.stage_index.label("stage_index"),
                        ProcessingStageRecord.status.label("status"),
                        ProcessingStageRecord.message.label("message"),
                        ProcessingStageRecord.started_at.label("started_at"),
                        ProcessingStageRecord.completed_at.label("completed_at"),
                        ProcessingStageRecord.updated_at.label("updated_at"),
                    ).where(ProcessingStageRecord.job_id.in_(batch_ids))
                ).all())
            record_map = {
                (int(item.job_id), int(item.stage_index)): item
                for item in records
            }
        except Exception:
            # A stale/additive journal schema is optional. Roll back the failed
            # statement before running the independent worker/job-based projection.
            logger.exception("Could not read processing stage journal; using inferred legacy progress.")
            db.rollback()
            record_map = {}

    stage_output = []
    total = len(rows)
    try:
        eta_analytics = analytics_summary()
    except Exception:
        # ETA is an optional UI enrichment. A malformed/legacy telemetry table
        # must never turn the complete processing dashboard into HTTP 500.
        logger.exception("Could not read processing analytics; using stage journal and mathematical ETA.")
        eta_analytics = {"enabled": False, "collect_performance": False, "buckets": []}

    saved_eta_buckets = eta_analytics.get("buckets") or []
    analytics_settings_row = db.get(AnalyticsSettings, 1)
    analytics_reset_at = analytics_settings_row.performance_reset_at if analytics_settings_row else None
    observed_eta_buckets = []
    for media_row, job_row in rows:
        if job_row is None:
            continue
        # Stage 8 is an archive-wide worker with separate YuNet/AdaFace
        # measurements below. Its per-file journal timestamps include batch
        # waiting time and must never be treated as execution-duration samples.
        for observed_index in range(1, 8):
            timing_record = record_map.get((int(job_row.id), observed_index))
            if not timing_record or timing_record.status not in {"completed", "skipped"}:
                continue
            started_at = timing_record.started_at
            finished_at = timing_record.completed_at or timing_record.updated_at
            if started_at is None or finished_at is None:
                continue
            # A user reset clears historical ETA samples without deleting the
            # durable stage journal needed for progress and recovery. Only stages
            # that both started and finished after the reset become new samples.
            if not stage_sample_is_after_reset(started_at, finished_at, analytics_reset_at):
                continue
            try:
                elapsed_seconds = max(0.0, (finished_at - started_at).total_seconds())
            except (TypeError, ValueError, OverflowError):
                continue
            # Ignore zero-duration optional skips and implausible/corrupt samples.
            if elapsed_seconds < 0.1 or elapsed_seconds > 24 * 60 * 60:
                continue
            kind = str(media_row.media_type or "unknown").lower()
            observed_eta_buckets.append({
                "operation": f"stage_{observed_index}",
                "media_type": kind,
                "size_bucket": file_size_bucket(media_row.size),
                "duration_bucket": (
                    media_duration_bucket(media_row.duration)
                    if kind in {"audio", "video"} else "not_applicable"
                ),
                "sample_count": 1,
                "total_seconds": elapsed_seconds,
            })

    eta_buckets = merge_estimation_buckets(saved_eta_buckets, observed_eta_buckets)
    saved_sample_count = sum(max(0, int(item.get("sample_count") or 0)) for item in saved_eta_buckets)
    journal_sample_count = len(observed_eta_buckets)
    if saved_sample_count and journal_sample_count:
        eta_source = "saved_analytics+stage_journal"
        eta_source_label = "Сохранённая аналитика + реальные длительности этапов"
    elif saved_sample_count:
        eta_source = "saved_analytics"
        eta_source_label = "Сохранённая аналитика скорости обработки"
    elif journal_sample_count:
        eta_source = "stage_journal"
        eta_source_label = "Фактические длительности ранее обработанных файлов"
    else:
        eta_source = "mathematical_fallback"
        eta_source_label = "Математическая оценка по типу, размеру и длительности файла"

    # ETA is always available as an estimate. Analytics controls data collection,
    # not whether the user is allowed to see a remaining-time prediction.
    eta_enabled = True
    eta_collection_enabled = bool(
        eta_analytics.get("enabled") and eta_analytics.get("collect_performance")
    )

    fallback_eta_count = 0

    def predict_stage_seconds(media_row: MediaFile, stage_index: int) -> dict[str, Any]:
        nonlocal fallback_eta_count
        # Still-image stage 3 is two distinct operations, not one generic wall
        # clock: OCR has its own perf_counter sample and inline face detection is
        # measured separately. Ignore legacy stage_3 image averages that may
        # include unrelated waiting/persistence time.
        if stage_index == 3 and str(media_row.media_type or "").lower() == "image":
            prediction = estimate_image_ocr_stage_seconds(
                eta_buckets,
                media_row.media_type,
                media_row.size,
                media_row.duration,
                face_detection_enabled=bool(settings.enable_face_detection),
            )
            if int(prediction.get("sample_count") or 0) <= 0:
                fallback_eta_count += 1
            return prediction
        prediction = estimate_operation_seconds(
            eta_buckets,
            f"stage_{stage_index}",
            media_row.media_type,
            media_row.size,
            media_row.duration,
        )
        if prediction.get("average_seconds") is not None:
            return prediction
        fallback_eta_count += 1
        return fallback_operation_seconds(
            f"stage_{stage_index}",
            media_row.media_type,
            media_row.size,
            media_row.duration,
        )

    pipeline_current = processor.current or {}
    eta_now = datetime.utcnow()
    eta_required = 0
    eta_predicted = 0
    eta_measured_files = 0
    eta_missing = 0
    eta_blocked_file_ids: set[int] = set()
    eta_core_seconds = 0.0
    eta_core_complete = True
    eta_stage_values: dict[int, dict[str, Any]] = {}
    unattributed_errors = []
    unattributed_error_count = 0
    known_recorded_jobs = {
        job_id for job_id, _stage_index in record_map
    }
    for _media, job in rows:
        if job is not None and job.status == "error" and int(job.id) not in known_recorded_jobs:
            unattributed_error_count += 1
            if len(unattributed_errors) < 10:
                unattributed_errors.append({
                    "file": _media.name,
                    "stage": job.stage or "unknown",
                    "message": str(job.error or "Нет текста ошибки")[:700],
                })

    for index, label in _PROCESSING_STAGES:
        # Stage 8 and stage 9 have independent durable workers/state projections below.
        if index in {8, 9}:
            continue
        counts = {"completed": 0, "skipped": 0, "processing": 0, "pending": 0, "failed": 0, "unverified": 0}
        inferred_completed = 0
        error_samples = []
        eta_media: list[tuple[MediaFile, Job | None, ProcessingStageRecord | None, str]] = []
        stage_reached = (index == 1)
        waiting_previous_stage_count = 0
        for media, job in rows:
            status = "pending"
            inferred_legacy_status = False
            record = record_map.get((int(job.id), index)) if job else None
            prior_stage_failed = bool(job) and any(
                (
                    prior_record := record_map.get((int(job.id), prior_index))
                ) is not None
                and prior_record.status in {"failed", "unverified"}
                for prior_index in range(1, index)
            )
            active_index_for_file = (
                _STAGE_INDEX_BY_KEY.get(str(job.stage or "")) or _STAGE_INDEX_BY_KEY.get(str(media.stage or ""))
            ) if job else 0
            if record and record.status in {"processing", "completed", "skipped", "failed"}:
                stage_reached = True
            elif job and job.status == "processing" and active_index_for_file >= index:
                stage_reached = True
            elif job and job.status == "queued":
                queued_stage = str(job.stage or "")
                resume_index = int(queued_stage.split(":", 1)[1]) if queued_stage.startswith("resume:") and queued_stage.split(":", 1)[1].isdigit() else 0
                if resume_index and index <= resume_index:
                    stage_reached = True
            elif job and job.status == "completed":
                # Legacy completed jobs may not have a stage journal. Keep their
                # state visible as unverified rather than inventing future progress.
                stage_reached = True
            if prior_stage_failed:
                # A file cannot enter a downstream stage until its failed or
                # explicitly unverified predecessor has been repaired/retried.
                status = "unverified"
            elif record:
                status = record.status if record.status in counts else "pending"
            elif job and job.status == "queued":
                stage_key = str(job.stage or "")
                resume_index = int(stage_key.split(":", 1)[1]) if stage_key.startswith("resume:") and stage_key.split(":", 1)[1].isdigit() else 0
                if resume_index:
                    status = "unverified" if index < resume_index else "pending"
            elif job and job.status == "processing":
                # Older databases may have no per-stage journal rows. The live
                # worker's stage is still a reliable lower bound: earlier stages
                # were passed, this one is running, and later stages remain pending.
                active_index = _STAGE_INDEX_BY_KEY.get(str(job.stage or "")) or _STAGE_INDEX_BY_KEY.get(str(media.stage or ""))
                if active_index:
                    if index < active_index:
                        status = "unverified"
                        inferred_completed += 1
                        inferred_legacy_status = True
                    elif index == active_index:
                        status = "processing"
                    else:
                        status = "pending"
                else:
                    status = "unverified"
            elif job and job.status == "completed":
                # A completed legacy job is useful progress evidence even when
                # its old installation did not persist stage-level records.
                status = "unverified"
                inferred_completed += 1
                inferred_legacy_status = True
            elif job and job.status == "error":
                # Do not guess which stage failed when the old worker overwrote
                # Job.stage with the generic "error" value.
                status = "unverified"
            counts[status] += 1
            if status in {"pending", "processing"}:
                eta_media.append((media, job, record, status))
            elif status in {"failed", "unverified"}:
                if not inferred_legacy_status:
                    eta_blocked_file_ids.add(int(media.id))
            if status == "failed" and len(error_samples) < 3:
                error_samples.append({
                    "file": media.name,
                    "message": (record.message if record else "")[:500],
                })
        # A pending journal row is often pre-created for every stage. It is not
        # evidence that the worker has reached that stage. Hide future queues and
        # stale/inferred completion until a real stage operation has started.
        if not stage_reached:
            counts = {"completed": 0, "skipped": 0, "processing": 0, "pending": 0, "failed": 0, "unverified": 0}
            waiting_previous_stage_count = total
            inferred_completed = 0
            error_samples = []
        stage_eta_seconds = 0.0
        stage_eta_samples = 0
        stage_eta_estimated = 0
        stage_eta_measured_files = 0
        stage_eta_missing = 0
        stage_eta_overrun = False
        stage_eta_uncertain = False
        stage_blocked_files = counts["failed"] + max(0, counts["unverified"] - inferred_completed)
        active_job_id = int(pipeline_current.get("job_id") or 0)
        active_stage_index = int(pipeline_current.get("stage_index") or 0)
        for eta_media_row, eta_job, eta_record, eta_status in eta_media:
            prediction = predict_stage_seconds(eta_media_row, index)
            seconds = max(0.1, float(prediction.get("average_seconds") or 0.1))
            if (
                eta_status == "processing"
                and eta_job is not None
                and int(eta_job.id) == active_job_id
                and active_stage_index == index
            ):
                elapsed = 0.0
                # The durable active stage record is the source of truth:
                # the UI/live worker clock can be reinitialized by status transitions.
                if eta_record and eta_record.status == "processing" and eta_record.started_at:
                    try:
                        age = (eta_now - eta_record.started_at).total_seconds()
                        if math.isfinite(age) and 0.0 <= age <= 24 * 60 * 60:
                            elapsed = age
                    except (TypeError, ValueError, OverflowError):
                        elapsed = 0.0
                if elapsed <= 0.0:
                    started_timestamp = pipeline_current.get("stage_started_at")
                    if started_timestamp:
                        try:
                            age = time.time() - float(started_timestamp)
                            if math.isfinite(age) and 0.0 <= age <= 24 * 60 * 60:
                                elapsed = age
                        except (TypeError, ValueError, OverflowError):
                            elapsed = 0.0
                # Remaining time must move down with elapsed time. When the observed
                # run exceeds its historical mean, report the overrun separately;
                # never invent a growing 15% tail.
                # A fallback/model estimate is not a historical average.
                # Only claim an overrun when at least one real timing sample exists.
                prediction_samples = int(prediction.get("sample_count") or 0)
                if elapsed >= seconds:
                    # An exceeded estimate cannot be presented as zero remaining.
                    # Without observed samples, even the "overrun" is only a
                    # model warning, not a measured timing conclusion.
                    if prediction_samples > 0:
                        stage_eta_overrun = True
                    else:
                        stage_eta_uncertain = True
                    seconds = 0.0
                else:
                    seconds = max(0.0, seconds - elapsed)
            stage_eta_seconds += max(0.0, seconds)
            prediction_samples = int(prediction.get("sample_count") or 0)
            stage_eta_samples += prediction_samples
            if prediction_samples > 0:
                stage_eta_measured_files += 1
            stage_eta_estimated += 1
        eta_required += len(eta_media)
        eta_predicted += stage_eta_estimated
        eta_measured_files += stage_eta_measured_files
        eta_missing += stage_eta_missing
        if stage_eta_missing:
            eta_core_complete = False
        eta_core_seconds += stage_eta_seconds
        processed = counts["completed"] + counts["skipped"]
        estimated_processed = min(total, processed + inferred_completed)
        remaining = waiting_previous_stage_count + counts["pending"] + counts["processing"] + counts["failed"] + max(0, counts["unverified"] - inferred_completed)
        coverage_denominator = len(eta_media) + stage_blocked_files
        stage_eta_coverage = (
            round(stage_eta_measured_files * 100 / coverage_denominator)
            if coverage_denominator else 100
        )
        stage_eta_complete = (
            stage_eta_missing == 0
            and stage_blocked_files == 0
            and not stage_eta_overrun
            and not stage_eta_uncertain
        )
        eta_stage_values[index] = {
            "seconds": round(stage_eta_seconds, 1),
            "sample_count": stage_eta_samples,
            "estimated_files": stage_eta_estimated,
            "measured_files": stage_eta_measured_files,
            "mathematical_fallback_files": max(0, stage_eta_estimated - stage_eta_measured_files),
            "missing_files": stage_eta_missing,
            "blocked_files": stage_blocked_files,
            "coverage_percent": stage_eta_coverage,
            "overrun": stage_eta_overrun,
            "uncertain": stage_eta_uncertain,
            "complete": stage_eta_complete,
        }
        stage_output.append({
            "index": index, "key": f"stage_{index}", "label": label,
            "state": "active" if stage_reached else "waiting_previous_stage",
            "state_label": "Выполняется" if counts["processing"] else ("Доступен" if stage_reached else "Ожидает предыдущий этап"),
            "waiting_for_stage": None if stage_reached else max(1, index - 1),
            "total": total, "completed": counts["completed"], "skipped": counts["skipped"],
            "processed": processed, "estimated_processed": estimated_processed,
            "inferred": inferred_completed, "verified": processed, "unverified": counts["unverified"],
            "remaining": remaining, "waiting_previous_stage_count": waiting_previous_stage_count,
            "queued": counts["pending"], "processing": counts["processing"],
            "errors": counts["failed"], "error_samples": error_samples,
            "progress": round(estimated_processed * 100 / total) if total else 100,
            "eta_seconds": (
                round(stage_eta_seconds, 1)
                if stage_eta_complete and stage_eta_estimated
                else (0.0 if stage_eta_complete and remaining == 0 else None)
            ),
            "eta_sample_count": stage_eta_samples,
            "eta_estimated_files": stage_eta_estimated,
            "eta_missing_files": stage_eta_missing,
            "eta_blocked_files": stage_blocked_files,
            "eta_overrun": stage_eta_overrun,
            "eta_uncertain": stage_eta_uncertain,
            "eta_coverage_percent": eta_stage_values[index]["coverage_percent"],
            "eta_complete": stage_eta_complete,
        })
        # Face stage is supplemental and must not break the main pipeline summary.
    from app.services.face_recognition_settings import get_face_recognition_settings
    from app.services.face_stage import face_stage_media_types
    face_disabled = not bool(settings.enable_face_detection)
    face_video_enabled = bool(get_face_recognition_settings().get("video_enabled"))
    face_allowed_types = face_stage_media_types(face_video_enabled)
    eligible_media_total = sum(1 for media_row, _job_row in rows if media_row.media_type in {'image', 'video'} and not media_row.is_missing and not media_row.is_hidden)
    face_video_skipped = 0
    face_video_skipped_ready = 0
    face_required_total = sum(
        1 for media_row, _job_row in rows
        if media_row.media_type in face_allowed_types
        and not media_row.is_missing and not media_row.is_hidden
    )
    face_total = eligible_media_total
    face_done_file_ids = set()
    face_error_file_ids = set()
    region_counts = {}
    face_status = {'current': face_worker.current or {}, 'models': {}, 'last_error': ''}
    face_done = face_processing = face_errors = 0
    face_pending = eligible_media_total
    face_skipped = eligible_media_total if face_disabled else 0
    face_processed = face_skipped
    non_visual_skipped = max(0, total - eligible_media_total)
    face_remaining = 0 if face_disabled else eligible_media_total
    face_queued = 0 if face_disabled else eligible_media_total
    stage8_state = 'skipped' if face_disabled or eligible_media_total == 0 else 'pending'
    face_error_samples = []
    try:
    # Stage 8: separate YuNet/AdaFace worker. Count every eligible media file,
        # including files that have not yet been added to FaceScanJob.
        latest_stage_jobs = (
            select(func.max(Job.id).label("job_id"), Job.file_id.label("file_id"))
            .group_by(Job.file_id)
            .subquery()
        )
        completed_stage7_file_ids = (
            select(MediaFile.id)
            .join(latest_stage_jobs, latest_stage_jobs.c.file_id == MediaFile.id)
            .join(Job, Job.id == latest_stage_jobs.c.job_id)
            .outerjoin(
                ProcessingStageRecord,
                and_(
                    ProcessingStageRecord.job_id == Job.id,
                    ProcessingStageRecord.stage_index == 7,
                ),
            )
            .where(
                Job.status == "completed",
                MediaFile.media_type.in_(("image", "video")),
                MediaFile.is_missing.is_(False),
                MediaFile.is_hidden.is_(False),
                or_(
                    ProcessingStageRecord.status.in_(("completed", "skipped")),
                    and_(
                        ProcessingStageRecord.id.is_(None),
                        MediaFile.status == "completed",
                        MediaFile.analysis_fingerprint != "",
                    ),
                ),
            )
        )
        face_media_filters = (
            MediaFile.is_missing.is_(False),
            MediaFile.is_hidden.is_(False),
            MediaFile.media_type.in_(("image", "video")),
            MediaFile.id.in_(completed_stage7_file_ids),
        )
        face_worker_media_filters = face_media_filters + (
            MediaFile.media_type.in_(face_allowed_types),
        )
        face_media_query = select(func.count(MediaFile.id)).where(*face_worker_media_filters)
        if scope_filter is not None:
            face_media_query = face_media_query.where(scope_filter)
        face_total = int(db.scalar(face_media_query) or 0)
        face_video_skipped_ready = 0
        if not face_disabled and not face_video_enabled:
            for media_row, job_row in rows:
                if (
                    media_row.media_type != "video"
                    or media_row.is_missing or media_row.is_hidden
                    or job_row is None or job_row.status != "completed"
                ):
                    continue
                stage7_record = record_map.get((int(job_row.id), 7))
                stage7_ready = (
                    stage7_record is not None and stage7_record.status in {"completed", "skipped"}
                ) or (stage7_record is None and bool(media_row.analysis_fingerprint))
                stage8_record = record_map.get((int(job_row.id), 8))
                stage8_terminal = stage8_record is not None and stage8_record.status in {"completed", "failed"}
                if stage7_ready and not stage8_terminal:
                    face_video_skipped_ready += 1
        eligible_media_query = select(func.count(MediaFile.id)).where(
            MediaFile.is_missing.is_(False),
            MediaFile.is_hidden.is_(False),
            MediaFile.media_type.in_(("image", "video")),
        )
        if scope_filter is not None:
            eligible_media_query = eligible_media_query.where(scope_filter)
        eligible_media_total = int(db.scalar(eligible_media_query) or 0)
        face_required_total = int(db.scalar(
            select(func.count(MediaFile.id)).where(
                MediaFile.is_missing.is_(False),
                MediaFile.is_hidden.is_(False),
                MediaFile.media_type.in_(face_allowed_types),
                *([scope_filter] if scope_filter is not None else []),
            )
        ) or 0) if not face_disabled else 0
        face_video_skipped = face_video_skipped_ready if not face_disabled else 0
    
        face_query = (
            select(FaceScanJob.status, func.count(FaceScanJob.id))
            .join(MediaFile, FaceScanJob.file_id == MediaFile.id)
            .where(*face_worker_media_filters)
        )
        if scope_filter is not None:
            face_query = face_query.where(scope_filter)
        face_counts = {
            str(state): int(count)
            for state, count in db.execute(face_query.group_by(FaceScanJob.status)).all()
        }
        region_query = (
            select(FaceRegion.status, func.count(FaceRegion.id))
            .join(MediaFile, FaceRegion.file_id == MediaFile.id)
            .where(*face_worker_media_filters)
        )
        if scope_filter is not None:
            region_query = region_query.where(scope_filter)
        region_counts = {
            str(state): int(count)
            for state, count in db.execute(region_query.group_by(FaceRegion.status)).all()
        }
    
        scan_file_query = (
            select(FaceScanJob.file_id, FaceScanJob.status)
            .join(MediaFile, FaceScanJob.file_id == MediaFile.id)
            .where(*face_worker_media_filters)
        )
        if scope_filter is not None:
            scan_file_query = scan_file_query.where(scope_filter)
        scan_file_states = db.execute(scan_file_query).all()
    
        # A completed YuNet scan is not a completed stage 8. The durable per-file
        # stage journal is set to completed only after AdaFace and Vision have both run.
        stage8_record_query = (
            select(ProcessingStageRecord.file_id, ProcessingStageRecord.status)
            .join(Job, ProcessingStageRecord.job_id == Job.id)
            .join(
                latest_stage_jobs,
                and_(
                    latest_stage_jobs.c.job_id == Job.id,
                    latest_stage_jobs.c.file_id == Job.file_id,
                ),
            )
            .join(MediaFile, MediaFile.id == Job.file_id)
            .where(*face_worker_media_filters, ProcessingStageRecord.stage_index == 8)
        )
        if scope_filter is not None:
            stage8_record_query = stage8_record_query.where(scope_filter)
        stage8_record_states = db.execute(stage8_record_query).all()
    
        detected_region_query = (
            select(FaceRegion.file_id)
            .join(MediaFile, FaceRegion.file_id == MediaFile.id)
            .where(*face_worker_media_filters, FaceRegion.status == "detected")
        )
        if scope_filter is not None:
            detected_region_query = detected_region_query.where(scope_filter)
        detected_file_ids = set(db.scalars(detected_region_query).all())
    
        error_region_query = (
            select(FaceRegion.file_id)
            .join(MediaFile, FaceRegion.file_id == MediaFile.id)
            .where(*face_worker_media_filters, FaceRegion.status == "error")
        )
        if scope_filter is not None:
            error_region_query = error_region_query.where(scope_filter)
        region_error_file_ids = set(db.scalars(error_region_query).all())
    
        scan_status_by_file = {int(file_id): str(status) for file_id, status in scan_file_states}
        stage8_status_by_file = {
            int(file_id): str(status) for file_id, status in stage8_record_states
        }
        face_status = face_worker.status()
        scan_error_file_ids = {file_id for file_id, status in scan_status_by_file.items() if status == "error"}
        record_error_file_ids = {
            file_id for file_id, status in stage8_status_by_file.items() if status == "failed"
        }
        face_error_file_ids = scan_error_file_ids | region_error_file_ids | record_error_file_ids
        face_done_file_ids = {
            file_id for file_id, status in scan_status_by_file.items()
            if status == "completed"
            and stage8_status_by_file.get(file_id) in {"completed", "skipped"}
            and file_id not in detected_file_ids
            and file_id not in face_error_file_ids
        }
        face_done = len(face_done_file_ids)
    
        # Count only a live YuNet claim or the IDs in the active AdaFace/Vision batch
        # as "processing". Detected files not yet taken by AdaFace remain in the queue.
        face_current = face_status.get("current") or {}
        active_face_file_ids = {
            int(value) for value in (face_current.get("file_ids") or [])
            if str(value).isdigit()
        }
        if face_current.get("file_id") is not None and str(face_current.get("file_id")).isdigit():
            active_face_file_ids.add(int(face_current["file_id"]))
        face_processing_file_ids = {
            file_id for file_id, status in scan_status_by_file.items() if status == "processing"
        }
        face_processing_file_ids.update(active_face_file_ids & (detected_file_ids | set(scan_status_by_file)))
        face_processing_file_ids.difference_update(face_done_file_ids | face_error_file_ids)
        face_processing = len(face_processing_file_ids)
        face_errors = len(face_error_file_ids)
        face_disabled = not bool(settings.enable_face_detection)
        face_skipped = eligible_media_total if face_disabled else face_video_skipped
        if face_disabled:
            face_done = face_processing = face_errors = 0
        # Videos intentionally excluded by the current setting are terminal skips,
        # not YuNet backlog. The worker queue contains only enabled media types.
        face_pending = 0 if face_disabled else max(0, face_required_total - face_done - face_processing - face_errors)
        face_attempted = face_done + face_errors + face_skipped
        face_processed = face_done + face_skipped
        non_visual_skipped = max(0, total - eligible_media_total)
        face_remaining = 0 if face_disabled else max(0, face_required_total - face_done - face_errors - face_processing)
        face_queued = 0 if face_disabled else max(
            0, face_total - face_done - face_processing - face_errors
        )
        stage8_state = (
            "skipped" if face_disabled or eligible_media_total == 0 else
            "processing" if face_processing else
            "failed" if face_errors else
            "completed" if face_done + face_skipped == eligible_media_total else
            "pending"
        )
        face_error_samples = []
        if face_error_file_ids:
            sample_ids = sorted(face_error_file_ids)[:8]
            stage8_error_messages = (
                select(
                    ProcessingStageRecord.file_id.label("file_id"),
                    func.max(ProcessingStageRecord.message).label("message"),
                )
                .join(Job, Job.id == ProcessingStageRecord.job_id)
                .join(
                    latest_stage_jobs,
                    and_(
                        latest_stage_jobs.c.job_id == Job.id,
                        latest_stage_jobs.c.file_id == Job.file_id,
                    ),
                )
                .where(
                    ProcessingStageRecord.stage_index == 8,
                    ProcessingStageRecord.status == "failed",
                )
                .group_by(ProcessingStageRecord.file_id)
                .subquery()
            )
            sample_rows = db.execute(
                select(
                    MediaFile.id,
                    MediaFile.name,
                    FaceScanJob.error,
                    func.max(FaceRegion.error),
                    stage8_error_messages.c.message,
                )
                .outerjoin(FaceScanJob, FaceScanJob.file_id == MediaFile.id)
                .outerjoin(
                    FaceRegion,
                    and_(FaceRegion.file_id == MediaFile.id, FaceRegion.status == "error"),
                )
                .outerjoin(
                    stage8_error_messages,
                    stage8_error_messages.c.file_id == MediaFile.id,
                )
                .where(MediaFile.id.in_(sample_ids))
                .group_by(
                    MediaFile.id,
                    MediaFile.name,
                    FaceScanJob.error,
                    stage8_error_messages.c.message,
                )
                .order_by(MediaFile.id.asc())
                .limit(3)
            ).all()
            for media_id, name, scan_error, region_error, record_error in sample_rows:
                message = str(
                    scan_error or region_error or record_error
                    or "Этап 8 завершился ошибкой без подробного сообщения."
                )[:1200]
                face_error_samples.append({
                    "file": str(name or f"Media #{int(media_id)}"),
                    "message": message,
                })
    except Exception:
        # Keep stages 1-7 available if the optional face worker/schema is stale.
        # SQLAlchemy may leave the Session unusable after an OperationalError.
        logger.exception('Could not build Face Worker stage-8 summary; using journal-only counters.')
        db.rollback()
        face_status = {'current': face_worker.current or {}, 'models': {}, 'last_error': 'Статистика Face Worker временно недоступна.'}
        face_done_file_ids = set()
        face_error_file_ids = set()
        face_processing_file_ids = set()
        for media_row, job_row in rows:
            if job_row is None or media_row.media_type not in {'image', 'video'}:
                continue
            record = record_map.get((int(job_row.id), 8))
            if record and record.status == 'completed':
                face_done_file_ids.add(int(media_row.id))
            elif (
                record and record.status == 'skipped'
                and not (media_row.media_type == "video" and not face_video_enabled and not face_disabled)
            ):
                face_done_file_ids.add(int(media_row.id))
            elif record and record.status == 'failed':
                face_error_file_ids.add(int(media_row.id))
            elif record and record.status == 'processing':
                face_processing_file_ids.add(int(media_row.id))
        live_face_current = face_status.get('current') or {}
        for value in (live_face_current.get('file_ids') or []):
            if str(value).isdigit():
                face_processing_file_ids.add(int(value))
        if str(live_face_current.get('file_id') or '').isdigit():
            face_processing_file_ids.add(int(live_face_current['file_id']))
        face_done = len(face_done_file_ids)
        face_errors = len(face_error_file_ids)
        face_processing_file_ids.difference_update(face_done_file_ids | face_error_file_ids)
        if not face_disabled and not face_video_enabled:
            face_video_skipped = sum(
                1 for media_row, job_row in rows
                if media_row.media_type == "video"
                and not media_row.is_missing and not media_row.is_hidden
                and job_row is not None and job_row.status == "completed"
                and (
                    (record_map.get((int(job_row.id), 7)) is not None
                     and record_map[(int(job_row.id), 7)].status in {"completed", "skipped"})
                    or (
                        record_map.get((int(job_row.id), 7)) is None
                        and bool(media_row.analysis_fingerprint)
                    )
                )
            )
        face_processing = len(face_processing_file_ids)
        if face_disabled:
            face_done = face_errors = face_processing = 0
            face_skipped = eligible_media_total
        else:
            face_skipped = face_video_skipped
        face_processed = face_done + face_skipped
        face_pending = max(0, face_required_total - face_done - face_processing - face_errors)
        face_remaining = 0 if face_disabled else max(0, face_required_total - face_done - face_processing - face_errors)
        # Only supported image/video work enters the YuNet/AdaFace queue.
        face_queued = 0 if face_disabled else max(
            0, face_total - face_done - face_processing - face_errors
        )
        stage8_state = ('skipped' if face_disabled or face_required_total == 0 else 'processing' if face_processing else 'failed' if face_errors else 'completed' if face_done >= face_required_total else 'pending')
        face_error_samples = []
    # Face Worker runs independently from the main processor. Estimate its
    # outstanding work from every eligible image/video, including files that
    # have not reached stage 7 yet and therefore have no FaceScanJob row.
    eligible_face_file_ids = {
        int(media.id)
        for media, _job in rows
        if media.media_type in face_allowed_types and not media.is_missing and not media.is_hidden
    }
    face_upstream_blocked_ids = eligible_face_file_ids & eta_blocked_file_ids
    eta_face_media = [
        media for media, _job in rows
        if not face_disabled
        and media.media_type in face_allowed_types
        and not media.is_missing
        and not media.is_hidden
        and int(media.id) not in face_done_file_ids
        and int(media.id) not in face_error_file_ids
        and int(media.id) not in face_upstream_blocked_ids
    ]
    face_current_eta = face_status.get("current") or {}
    active_face_file_id = face_current_eta.get("file_id")
    active_face_kind = str(face_current_eta.get("kind") or face_current_eta.get("phase") or "")
    active_face_stage_elapsed = 0.0
    if active_face_file_id is not None and str(active_face_file_id).isdigit():
        started_timestamp = face_current_eta.get("stage_started_at")
        try:
            if started_timestamp:
                active_face_stage_elapsed = max(
                    0.0,
                    time.time() - float(started_timestamp),
                )
        except (TypeError, ValueError, OverflowError):
            active_face_stage_elapsed = 0.0
    eta_face_seconds = 0.0
    eta_face_samples = 0
    eta_face_estimated = 0
    eta_face_measured_files = 0
    eta_face_missing = 0
    eta_face_overrun = False
    active_face_file_eta_seconds = None
    for face_media in eta_face_media:
        # Stage 8 has two separately measured workloads: YuNet scans a media
        # file once; AdaFace vectorizes a batch of face crops. The batch duration
        # is attributed to source files by their crop counts.
        detection = estimate_operation_seconds(
            eta_buckets, "face_detection", face_media.media_type,
            face_media.size, face_media.duration,
        )
        if detection.get("average_seconds") is None:
            detection = fallback_operation_seconds(
                "stage_8", face_media.media_type, face_media.size, face_media.duration,
            )
        vectorization = estimate_operation_seconds(
            eta_buckets, "face_vectorization", face_media.media_type,
            face_media.size, face_media.duration,
        )
        detection_seconds = max(0.1, float(detection.get("average_seconds") or 0.1))
        vector_samples = int(vectorization.get("sample_count") or 0)
        vector_seconds = max(0.0, float(vectorization.get("average_seconds") or 0.0)) if vector_samples else 0.0
        # A zero-second AdaFace estimate is not a real estimate. Until at least
        # one vectorization batch has been measured, keep ETA explicitly partial.
        if vector_samples <= 0:
            eta_face_missing += 1
        seconds = detection_seconds + vector_seconds
        if active_face_file_id is not None and int(face_media.id) == int(active_face_file_id):
            active_estimate = None
            if active_face_kind in {"vectorization", "vision_review"}:
                # YuNet has already finished. Only AdaFace's remaining batch
                # duration belongs to the active file; an exceeded/missing mean
                # must be shown as unknown, never as a false "0 sec".
                if vector_samples and active_face_stage_elapsed < vector_seconds:
                    active_estimate = vector_seconds - active_face_stage_elapsed
                    seconds = active_estimate
                else:
                    if vector_samples and active_face_stage_elapsed >= vector_seconds:
                        eta_face_overrun = True
                        eta_face_missing += 1
                    seconds = 0.0
            else:
                # During YuNet, subtract elapsed time only from its own measured
                # average. If it is already overrun, report only a measured
                # later AdaFace share; otherwise an unknown later phase keeps
                # the current-file ETA unavailable.
                if active_face_stage_elapsed >= detection_seconds:
                    eta_face_overrun = True
                    if vector_samples:
                        active_estimate = vector_seconds
                        seconds = vector_seconds
                    else:
                        seconds = 0.0
                elif vector_samples:
                    active_estimate = (detection_seconds - active_face_stage_elapsed) + vector_seconds
                    seconds = active_estimate
                else:
                    active_estimate = None
                    seconds = detection_seconds - active_face_stage_elapsed
            active_face_file_eta_seconds = round(active_estimate, 1) if active_estimate is not None else None
        eta_face_seconds += max(0.0, seconds)
        prediction_samples = int(detection.get("sample_count") or 0) + vector_samples
        eta_face_samples += prediction_samples
        if int(detection.get("sample_count") or 0) > 0:
            eta_face_measured_files += 1
        eta_face_estimated += 1
    eta_required += len(eta_face_media)
    eta_predicted += eta_face_estimated
    eta_measured_files += eta_face_measured_files
    eta_missing += eta_face_missing
    eta_face_complete = eta_face_missing == 0 and (face_disabled or not face_upstream_blocked_ids)
    eta_blocked_file_ids.update(int(value) for value in face_error_file_ids)
    if eta_face_missing:
        # Keep the known partial value available in diagnostics, but do not
        # publish it as a complete whole-stage estimate.
        pass
    eta_face_blocked_files = face_errors + (0 if face_disabled else len(face_upstream_blocked_ids))
    eta_face_coverage_denominator = len(eta_face_media) + eta_face_blocked_files
    eta_face_coverage = (
        round(eta_face_measured_files * 100 / eta_face_coverage_denominator)
        if eta_face_coverage_denominator else 100
    )
    eta_face_values = {
        "seconds": round(eta_face_seconds, 1),
        "sample_count": eta_face_samples,
        "estimated_files": eta_face_estimated,
        "measured_files": eta_face_measured_files,
        "mathematical_fallback_files": max(0, eta_face_estimated - eta_face_measured_files),
        "missing_files": eta_face_missing,
        "blocked_files": eta_face_blocked_files,
        "coverage_percent": eta_face_coverage,
        "overrun": eta_face_overrun,
        "complete": eta_face_complete,
    }
    eta_stage_values[8] = eta_face_values

    # Stage 9 is a catalog-wide barrier after stages 1–7 AND the Face Worker.
    # Measure real archive-grouping runs separately; if we have never measured
    # this catalog-size bucket, show a partial lower bound instead of inventing
    # a one-minute completion time.
    upstream_has_work = any(
        int(item.get("remaining") or 0) > 0
        for item in stage_output
        if int(item.get("index") or 0) <= 7
    ) or face_remaining > 0
    album_eta_seconds = 0.0
    album_eta_samples = 0
    album_eta_estimated = 0
    album_eta_measured = 0
    album_eta_missing = 0
    album_eta_overrun = False
    album_eta_scopes = []
    album_scopes = archive_grouping_catalog_scopes(db, catalog_id)
    for album_scope in album_scopes:
        album_state = db.get(ArchiveGroupingState, archive_grouping_scope_key(album_scope))
        album_status = str(album_state.status or "pending") if album_state else "pending"
        album_force = bool(album_state and album_state.force_requested)
        if not settings.auto_create_groups and not album_force:
            album_eta_scopes.append({"catalog_id": album_scope, "status": "disabled", "seconds": 0.0})
            continue
        if album_status == "failed":
            album_eta_missing += 1
            album_eta_scopes.append({
                "catalog_id": album_scope,
                "status": album_status,
                "seconds": None,
                "reason": "Финальный этап завершился ошибкой и требует повторного запуска.",
            })
            continue
        if (not upstream_has_work and album_status in {"completed", "empty", "cached"}):
            album_eta_scopes.append({"catalog_id": album_scope, "status": album_status, "seconds": 0.0})
            continue

        album_scope_filter = catalog_path_filter(db, album_scope)
        album_count_query = select(func.count(MediaFile.id)).where(
            MediaFile.is_missing.is_(False),
            MediaFile.is_hidden.is_(False),
            MediaFile.is_adult.is_(False),
        )
        if album_scope_filter is not None:
            album_count_query = album_count_query.where(album_scope_filter)
        current_scope_file_count = int(db.scalar(album_count_query) or 0)
        previous_scope_file_count = int(album_state.last_media_count or 0) if album_state else 0
        album_file_count = max(current_scope_file_count, previous_scope_file_count)
        if album_file_count < 15:
            album_eta_scopes.append({
                "catalog_id": album_scope,
                "status": album_status,
                "seconds": 0.0,
                "reason": "Для генерации макро-альбомов нужно минимум 15 файлов.",
            })
            continue
        prediction = estimate_operation_seconds(
            eta_buckets,
            "stage_9",
            "catalog",
            album_file_count * 1024,
        )
        average_seconds = prediction.get("average_seconds")
        if average_seconds is None or not math.isfinite(float(average_seconds)) or float(average_seconds) <= 0:
            album_eta_missing += 1
            album_eta_scopes.append({
                "catalog_id": album_scope,
                "status": album_status,
                "seconds": None,
                "reason": "Нет сохранённого измерения этого этапа для каталога сопоставимого размера.",
            })
            continue

        seconds = max(0.1, float(average_seconds))
        album_active = album_status in {"processing", "writing"} and (
            str(pipeline_current.get("stage") or "") == "archive_grouping_batch"
            and (
                album_scope is None
                or int(pipeline_current.get("catalog_id") or 0) == int(album_scope)
            )
        )
        if album_active:
            try:
                album_elapsed = max(
                    0.0,
                    time.time() - float(pipeline_current.get("stage_started_at") or time.time()),
                )
            except (TypeError, ValueError, OverflowError):
                album_elapsed = 0.0
            if album_elapsed >= seconds:
                album_eta_overrun = True
            seconds = max(0.0, seconds - album_elapsed)

        sample_count = max(0, int(prediction.get("sample_count") or 0))
        album_eta_seconds += seconds
        album_eta_samples += sample_count
        album_eta_estimated += 1
        if sample_count:
            album_eta_measured += 1
        album_eta_scopes.append({
            "catalog_id": album_scope,
            "status": album_status,
            "seconds": round(seconds, 1),
            "sample_count": sample_count,
            "active": album_active,
        })

    eta_album_complete = album_eta_missing == 0
    eta_core_value = round(eta_core_seconds, 1) if eta_core_complete else None
    eta_face_value = round(eta_face_seconds, 1) if eta_face_complete else None
    eta_album_value = round(album_eta_seconds, 1) if eta_album_complete else None
    eta_total_known_value = (
        round(
            eta_core_seconds
            + (eta_face_seconds if eta_face_complete else 0.0)
            + album_eta_seconds,
            1,
        )
        if eta_core_complete else None
    )
    eta_catalog_complete = (
        eta_core_complete
        and eta_face_complete
        and eta_album_complete
        and not eta_blocked_file_ids
    )
    eta_catalog_value = eta_total_known_value if eta_catalog_complete else None
    eta_total_work_value = eta_catalog_value
    eta_available = bool(eta_enabled and eta_catalog_complete)
    eta_coverage_denominator = eta_required + len(eta_blocked_file_ids)
    eta_coverage = (
        round(eta_measured_files * 100 / eta_coverage_denominator)
        if eta_coverage_denominator else 100
    )

    # Predict the currently running file through all remaining stages using
    # that file's own media/size/duration bucket rather than a catalog-wide mean.
    current_file_eta_seconds = None
    current_file_eta_id = None
    current_file_eta_complete = False
    current_file_precision_samples = 0
    current_file_fallback_stages = 0
    current_file_overrun = False
    current_file_eta_uncertain = False
    current_file_stage_breakdown = []
    current_pipeline_job_id = int(pipeline_current.get("job_id") or 0)
    current_pipeline_stage = int(pipeline_current.get("stage_index") or 0)
    current_file_elapsed_seconds = None
    current_stage_elapsed_seconds = None
    # The worker dequeues the same file again at every catalog-wide stage
    # barrier, so its live file_started_at is reset on every stage. The first
    # durable stage record is the stable start of this file's current run.
    if current_pipeline_job_id and current_pipeline_stage in range(1, 8):
        first_stage_record = record_map.get((current_pipeline_job_id, 1))
        first_file_started_at = first_stage_record.started_at if first_stage_record else None
        if first_file_started_at is not None:
            try:
                file_age = (eta_now - first_file_started_at).total_seconds()
                if math.isfinite(file_age) and 0.0 <= file_age <= 7 * 24 * 60 * 60:
                    current_file_elapsed_seconds = round(file_age, 1)
            except (TypeError, ValueError, OverflowError):
                pass
        active_stage_record = record_map.get((current_pipeline_job_id, current_pipeline_stage))
        if active_stage_record and active_stage_record.status == "processing" and active_stage_record.started_at:
            try:
                age = (eta_now - active_stage_record.started_at).total_seconds()
                if math.isfinite(age) and 0.0 <= age <= 24 * 60 * 60:
                    current_stage_elapsed_seconds = round(age, 1)
            except (TypeError, ValueError, OverflowError):
                pass
        if current_stage_elapsed_seconds is None:
            try:
                started_epoch = float(pipeline_current.get("stage_started_at") or 0)
                age = time.time() - started_epoch
                if started_epoch > 0 and math.isfinite(age) and 0.0 <= age <= 24 * 60 * 60:
                    current_stage_elapsed_seconds = round(age, 1)
            except (TypeError, ValueError, OverflowError):
                pass
        # The file clock above is anchored to stage 1 and includes time spent
        # waiting at catalog barriers between the file's individual stages.
    if current_pipeline_job_id and current_pipeline_stage in range(1, 8):
        current_pair = next(
            ((media, job) for media, job in rows if job is not None and int(job.id) == current_pipeline_job_id),
            None,
        )
        if current_pair is not None:
            current_media, current_job = current_pair
            current_file_eta_id = int(current_media.id)
            estimate_total = 0.0
            estimate_complete = int(current_media.id) not in eta_blocked_file_ids
            for estimate_stage in range(current_pipeline_stage, 8):
                if not estimate_complete:
                    break
                stage_record = record_map.get((int(current_job.id), estimate_stage))
                if stage_record and stage_record.status in {"completed", "skipped"}:
                    continue
                if stage_record and stage_record.status in {"failed", "unverified"}:
                    estimate_complete = False
                    break
                prediction = predict_stage_seconds(current_media, estimate_stage)
                predicted_seconds = max(0.1, float(prediction.get("average_seconds") or 0.1))
                seconds = predicted_seconds
                prediction_samples = int(prediction.get("sample_count") or 0)
                component_samples = int(prediction.get("component_sample_count") or 0)
                if prediction_samples > 0:
                    current_file_precision_samples += 1
                else:
                    current_file_fallback_stages += 1
                elapsed = 0.0
                if estimate_stage == current_pipeline_stage:
                    elapsed = max(0.0, float(current_stage_elapsed_seconds or 0.0))
                    if elapsed >= seconds:
                        # The active step is still running beyond its prediction.
                        # The remaining time is unknown; never return a false 0s.
                        current_file_eta_uncertain = True
                        if prediction_samples > 0:
                            current_file_overrun = True
                        seconds = 0.0
                    else:
                        seconds = max(0.0, seconds - elapsed)
                estimate_total += max(0.0, seconds)
                current_file_stage_breakdown.append({
                    "stage_index": estimate_stage,
                    "label": _STAGE_LABEL_BY_INDEX.get(estimate_stage, f"Этап {estimate_stage}"),
                    "estimated_seconds": round(predicted_seconds, 1),
                    "elapsed_seconds": round(elapsed, 1),
                    "remaining_seconds": (
                        None if estimate_stage == current_pipeline_stage and current_file_eta_uncertain
                        else round(max(0.0, seconds), 1)
                    ),
                    "sample_count": prediction_samples,
                    "component_sample_count": component_samples,
                    "source": (
                        "measured" if prediction_samples > 0
                        else "mixed" if component_samples > 0
                        else "model"
                    ),
                })

            if (
                estimate_complete
                and not face_disabled
                and current_media.media_type in {"image", "video"}
                and int(current_media.id) not in face_done_file_ids
                and int(current_media.id) not in face_error_file_ids
            ):
                face_prediction = predict_stage_seconds(current_media, 8)
                face_seconds = max(0.1, float(face_prediction.get("average_seconds") or 0.1))
                face_samples = int(face_prediction.get("sample_count") or 0)
                face_components = int(face_prediction.get("component_sample_count") or 0)
                if face_samples > 0:
                    current_file_precision_samples += 1
                else:
                    current_file_fallback_stages += 1
                estimate_total += face_seconds
                current_file_stage_breakdown.append({
                    "stage_index": 8,
                    "label": _STAGE_LABEL_BY_INDEX[8],
                    "estimated_seconds": round(face_seconds, 1),
                    "elapsed_seconds": 0.0,
                    "remaining_seconds": round(face_seconds, 1),
                    "sample_count": face_samples,
                    "component_sample_count": face_components,
                    "source": "measured" if face_samples > 0 else "mixed" if face_components > 0 else "model",
                })
            if estimate_complete and not current_file_eta_uncertain:
                current_file_eta_seconds = round(estimate_total, 1)
                current_file_eta_complete = True
            else:
                current_file_eta_seconds = None
                current_file_eta_complete = False

    if not current_pipeline_job_id and active_face_file_id is not None and str(active_face_file_id).isdigit():
        active_media = next(
            (media for media, _job in rows if int(media.id) == int(active_face_file_id)),
            None,
        )
        if active_media is not None:
            prediction = predict_stage_seconds(active_media, 8)
            current_file_eta_id = int(active_media.id)
            estimated_face_seconds = max(0.1, float(prediction.get("average_seconds") or 0.1))
            if int(prediction.get("sample_count") or 0) > 0:
                current_file_precision_samples += 1
            else:
                current_file_fallback_stages += 1
            if active_face_stage_elapsed >= estimated_face_seconds:
                if int(prediction.get("sample_count") or 0) > 0:
                    current_file_overrun = True
                else:
                    current_file_eta_uncertain = True
                current_file_eta_seconds = None
                current_file_eta_complete = False
                face_remaining = None
            else:
                face_remaining = round(estimated_face_seconds - active_face_stage_elapsed, 1)
                current_file_eta_seconds = face_remaining
                current_file_eta_complete = True
            current_file_stage_breakdown.append({
                "stage_index": 8,
                "label": _STAGE_LABEL_BY_INDEX[8],
                "estimated_seconds": round(estimated_face_seconds, 1),
                "elapsed_seconds": round(active_face_stage_elapsed, 1),
                "remaining_seconds": face_remaining,
                "sample_count": int(prediction.get("sample_count") or 0),
                "component_sample_count": int(prediction.get("component_sample_count") or 0),
                "source": (
                    "measured" if int(prediction.get("sample_count") or 0) > 0
                    else "mixed" if int(prediction.get("component_sample_count") or 0) > 0
                    else "model"
                ),
            })

    if fallback_eta_count:
        if saved_sample_count and journal_sample_count:
            eta_source_label = "Сохранённая аналитика + реальные этапы; для остальных — математическая оценка"
        elif saved_sample_count:
            eta_source_label = "Сохранённая аналитика; для несовпадающих файлов — математическая оценка"
        elif journal_sample_count:
            eta_source_label = "Фактические длительности этапов; для остальных — математическая оценка"

    stage8_waiting = bool(
        not face_disabled and face_required_total > 0 and face_total == 0
        and not face_processing and not face_done and not face_errors
    )
    if stage8_waiting:
        stage8_state = "waiting_previous_stage"
    stage_output.append({
        "index": 8, "key": "stage_8", "label": "Полный ИИ-анализ лиц · YuNet + AdaFace + HDBSCAN + Ollama VLM",
        "state": stage8_state,
        "state_label": (
            "Ожидает завершения этапа 7" if stage8_waiting
            else "Пропущен" if face_disabled or face_required_total == 0
            else "Часть файлов ещё ожидает этап 7" if face_total < face_required_total
            else "Выполняется" if face_processing else "Доступен"
        ),
        "waiting_for_stage": 7 if face_total < face_required_total and not face_disabled else None,
        "description": (
            "Этап отключён настройкой — обработка файлов корректно пропущена."
            if face_disabled else
            "YuNet обнаруживает лица, AdaFace строит 512D-эмбеддинги, HDBSCAN глобально группирует лица, Ollama VLM проверяет спорные пары."
        ),
        # The overall progress meter counts every media file through all eight
        # stages. Files outside the face worker's image/video scope are explicit
        # skips, not missing work and not omitted from the denominator.
        "total": total, "eligible_total": eligible_media_total, "stage7_ready_total": face_total,
        "completed": face_done, "skipped": face_skipped + non_visual_skipped,
        "video_skipped": face_video_skipped,
        "video_enabled": face_video_enabled,
        "processed": face_processed + non_visual_skipped,
        "estimated_processed": face_processed + non_visual_skipped,
        "verified": face_done, "unverified": 0,
        "remaining": face_remaining,
        "waiting_previous_stage_count": max(0, face_required_total - face_total),
        "queued": face_queued, "processing": face_processing, "errors": face_errors,
        "progress": (
            0 if stage8_waiting else
            100 if face_disabled or not total else
            round((face_processed + non_visual_skipped) * 100 / total)
        ),
        "eta_seconds": round(eta_face_seconds, 1) if eta_face_estimated else (0.0 if not eta_face_media else None),
        "eta_sample_count": eta_face_samples,
        "eta_estimated_files": eta_face_estimated,
        "eta_missing_files": eta_face_missing,
        "eta_coverage_percent": eta_stage_values[8]["coverage_percent"],
        "eta_overrun": eta_face_overrun,
        "eta_complete": eta_face_complete,
        "current_file_eta_seconds": active_face_file_eta_seconds,
        "detected_faces": 0 if face_disabled else region_counts.get("detected", 0),
        "clustered_faces": 0 if face_disabled else region_counts.get("clustered", 0),
        "stage8_state": stage8_state,
        "models_ready": bool(face_status.get("ready")),
        "model_download": face_status.get("download", {}),
        "worker_running": bool(face_status.get("running")),
        "worker_error": str(face_status.get("last_error") or "")[:1600],
        "worker_blocked_reason": str(face_status.get("blocked_reason") or "")[:1600],
        "stage7_barrier_pending": bool(face_status.get("stage7_barrier_pending")),
        "stage7_barrier_counts": face_status.get("stage7_barrier_counts") or {},
        "current": face_status.get("current"), "error_samples": face_error_samples,
    })
    # Stage 9 is a downstream global operation. Cached album states from an
    # earlier run must not make it look complete before stage 8 has finished.
    stage8_complete = bool(
        face_disabled
        or (
            not stage8_waiting
            and face_total >= face_required_total
            and face_remaining == 0
            and face_processing == 0
            and face_errors == 0
            and face_pending == 0
        )
    )
    album_stage_row = _archive_album_stage_projection(db, catalog_id, total, actor)
    if not stage8_complete:
        album_stage_row.update({
            "state": "waiting_previous_stage",
            "state_label": "Ожидает завершения этапа 8",
            "waiting_for_stage": 8,
            "progress": 0,
            "completed": 0,
            "processed": 0,
            "estimated_processed": 0,
            "remaining": total,
            "queued": 0,
            "processing": 0,
            "errors": 0,
            "eta_seconds": None,
            "eta_coverage_percent": 0,
            "eta_complete": False,
        })
    album_stage_row.update({
        "eta_seconds": eta_album_value,
        "eta_sample_count": album_eta_samples,
        "eta_estimated_catalogs": album_eta_estimated,
        "eta_measured_catalogs": album_eta_measured,
        "eta_missing_catalogs": album_eta_missing,
        "eta_coverage_percent": round(album_eta_measured * 100 / album_eta_estimated) if album_eta_estimated else (100 if eta_album_complete else 0),
        "eta_complete": eta_album_complete,
        "eta_overrun": album_eta_overrun,
        "eta_scope_details": album_eta_scopes[:20],
    })
    if not stage8_complete:
        album_stage_row.update({
            "state": "waiting_previous_stage",
            "state_label": "Ожидает завершения этапа 8",
            "waiting_for_stage": 8,
            "progress": 0,
            "completed": 0,
            "processed": 0,
            "estimated_processed": 0,
            "remaining": total,
            "queued": 0,
            "processing": 0,
            "errors": 0,
            "eta_seconds": None,
            "eta_coverage_percent": 0,
            "eta_complete": False,
        })
    stage_output.append(album_stage_row)
    current = processor.current or {}
    return {
        "catalog_name": db.get(Catalog, catalog_id).name if catalog_id is not None else "Все доступные каталоги",
        "total_files": total,
        "stages": stage_output,
        "eta": {
            "enabled": eta_enabled,
            "available": eta_available,
            "source": eta_source,
            "source_label": eta_source_label,
            "analytics_collection_enabled": eta_collection_enabled,
            "saved_sample_count": saved_sample_count,
            "stage_journal_sample_count": journal_sample_count,
            "mathematical_fallback": fallback_eta_count > 0,
            "mathematical_fallback_files": fallback_eta_count,
            "blocked_files": len(eta_blocked_file_ids),
            "catalog_seconds": eta_catalog_value if eta_enabled else None,
            "catalog_partial_seconds": eta_total_known_value if eta_enabled else None,
            "catalog_work_seconds": eta_total_work_value if eta_enabled else None,
            "catalog_eta_complete": bool(eta_enabled and eta_catalog_complete),
            "catalog_eta_missing_stages": (
                (["stage_1_to_7"] if not eta_core_complete else [])
                + (["stage_8"] if not eta_face_complete else [])
                + (["stage_9"] if not eta_album_complete else [])
                + (["blocked_files"] if eta_blocked_file_ids else [])
            ),
            "core_pipeline_seconds": eta_core_value if eta_enabled else None,
            "face_worker_seconds": eta_face_value if eta_enabled else None,
            "album_builder_seconds": eta_album_value if eta_enabled else None,
            "album_builder_sample_count": album_eta_samples,
            "album_builder_missing_catalogs": album_eta_missing,
            "album_builder_measured_catalogs": album_eta_measured,
            "album_builder_overrun": album_eta_overrun,
            "coverage_percent": eta_coverage if eta_enabled else 0,
            "estimated_files": eta_predicted if eta_enabled else 0,
            "measured_files": eta_measured_files if eta_enabled else 0,
            "mathematical_fallback_files": fallback_eta_count,
            "required_estimates": eta_required if eta_enabled else 0,
            "missing_predictions": eta_missing if eta_enabled else 0,
            "current_file_id": current_file_eta_id,
            "current_file_elapsed_seconds": current_file_elapsed_seconds,
            "current_stage_elapsed_seconds": current_stage_elapsed_seconds,
            "current_file_seconds": current_file_eta_seconds if eta_enabled else None,
            "current_file_complete": bool(eta_enabled and current_file_eta_complete),
            "current_file_eta_uncertain": bool(current_file_eta_uncertain),
            "current_file_stage_breakdown": current_file_stage_breakdown,
            "current_file_precision_samples": current_file_precision_samples if eta_enabled else 0,
            "current_file_mathematical_fallback_stages": current_file_fallback_stages if eta_enabled else 0,
            "current_file_overrun": current_file_overrun,
            "model": "sequential(stage_1_to_7 + stage_8_face_worker + stage_9_album_builder)",
        },
        "unattributed_errors": {"count": unattributed_error_count, "items": unattributed_errors},
        "current": {key: value for key, value in current.items() if key not in {"resources"}},
    }




def _processing_stage_summary_fallback(catalog_id: int | None, actor: User, db: Session, reason: str) -> dict[str, Any]:
    """Return queue counters without optional analytics/journal/Face Worker enrichment."""
    from app.services.face_recognition_settings import get_face_recognition_settings
    from app.services.face_stage import face_stage_media_types
    face_video_enabled = bool(get_face_recognition_settings().get("video_enabled"))
    face_allowed_types = face_stage_media_types(face_video_enabled)
    catalog = None
    if catalog_id is not None:
        catalog = db.get(Catalog, catalog_id)
        if catalog is None:
            raise HTTPException(404, "Каталог не найден.")
        if actor.role != "owner" and _has_adult_marker(catalog.path, catalog.name):
            raise HTTPException(403, "Нет доступа к этому каталогу.")
        scope_filter = catalog_path_filter(db, catalog_id)
    else:
        scope_filter = None

    latest_jobs = (
        select(func.max(Job.id).label("job_id"), Job.file_id.label("file_id"))
        .group_by(Job.file_id)
        .subquery()
    )
    query = processing_stage_rows_query(latest_jobs, scope_filter)
    if catalog_id is None and actor.role != "owner":
        protected = db.scalars(select(Catalog).where(Catalog.enabled.is_(True))).all()
        allowed = [
            catalog_path_filter(db, item.id)
            for item in protected
            if not _has_adult_marker(item.path, item.name)
        ]
        query = query.where(or_(*allowed)) if allowed else query.where(False)

    rows = db.execute(query).all()
    total = len(rows)
    current = processor.current or {}
    if not isinstance(current, dict):
        current = {}

    stage_output = []
    error_items = []
    error_count = 0
    for media, job in rows:
        if job is not None and job.status in {"error", "failed"}:
            error_count += 1
            if len(error_items) < 10:
                error_items.append({
                    "file": str(media.name or f"Media #{media.id}"),
                    "stage": str(job.stage or "unknown"),
                    "message": str(job.error or "Нет текста ошибки")[:700],
                })

    for index, label in _PROCESSING_STAGES:
        if index in {8, 9}:
            continue
        counts = {"completed": 0, "skipped": 0, "processing": 0, "pending": 0, "failed": 0, "unverified": 0}
        inferred_completed = 0
        stage_reached = index == 1
        waiting_previous_stage_count = 0
        for media, job in rows:
            status = "pending"
            inferred = False
            if job is not None and job.status == "queued":
                stage_key = str(job.stage or "")
                resume_text = stage_key.split(":", 1)[1] if stage_key.startswith("resume:") else ""
                resume_index = int(resume_text) if resume_text.isdigit() else 0
                if resume_index:
                    if index <= resume_index:
                        stage_reached = True
                    if index < resume_index:
                        status = "unverified"
                        inferred = True
            elif job is not None and job.status == "processing":
                active_index = (
                    _STAGE_INDEX_BY_KEY.get(str(job.stage or ""))
                    or _STAGE_INDEX_BY_KEY.get(str(media.stage or ""))
                )
                if active_index:
                    if active_index >= index:
                        stage_reached = True
                    if index < active_index:
                        status = "unverified"
                        inferred = True
                    elif index == active_index:
                        status = "processing"
                else:
                    status = "unverified"
            elif job is not None and job.status == "completed":
                stage_reached = True
                status = "unverified"
                inferred = True
            elif job is not None and job.status in {"error", "failed"}:
                status = "unverified"
            counts[status] += 1
            if inferred:
                inferred_completed += 1

        if not stage_reached:
            counts = {"completed": 0, "skipped": 0, "processing": 0, "pending": 0, "failed": 0, "unverified": 0}
            waiting_previous_stage_count = total
            inferred_completed = 0
        processed = counts["completed"] + counts["skipped"]
        estimated_processed = min(total, processed + inferred_completed)
        remaining = waiting_previous_stage_count + counts["pending"] + counts["processing"] + counts["failed"] + max(
            0, counts["unverified"] - inferred_completed
        )
        stage_output.append({
            "index": index,
            "key": f"stage_{index}",
            "label": label,
            "state": "active" if stage_reached else "waiting_previous_stage",
            "state_label": "Выполняется" if counts["processing"] else ("Доступен" if stage_reached else "Ожидает предыдущий этап"),
            "waiting_for_stage": None if stage_reached else max(1, index - 1),
            "total": total,
            "completed": counts["completed"],
            "skipped": counts["skipped"],
            "processed": processed,
            "estimated_processed": estimated_processed,
            "inferred": inferred_completed,
            "verified": processed,
            "unverified": counts["unverified"],
            "remaining": remaining,
            "waiting_previous_stage_count": waiting_previous_stage_count,
            "queued": counts["pending"],
            "processing": counts["processing"],
            "errors": counts["failed"],
            "error_samples": [],
            "progress": round(estimated_processed * 100 / total) if total else 100,
            "eta_seconds": None if remaining else 0.0,
            "eta_sample_count": 0,
            "eta_estimated_files": 0,
            "eta_missing_files": remaining,
            "eta_coverage_percent": 0 if remaining else 100,
            "eta_complete": not remaining,
        })

    eligible_all_ids = {
        int(media.id)
        for media, _job in rows
        if media.media_type in {"image", "video"} and not media.is_missing and not media.is_hidden
    }
    eligible_video_ids = {
        int(media.id)
        for media, _job in rows
        if media.media_type == "video" and not media.is_missing and not media.is_hidden
    }
    eligible_ids = {
        int(media.id)
        for media, _job in rows
        if media.media_type in face_allowed_types and not media.is_missing and not media.is_hidden
    }
    face_disabled = not bool(settings.enable_face_detection)
    face_total = len(eligible_all_ids)
    face_video_skipped = 0
    face_required_total = len(eligible_ids) if not face_disabled else 0
    face_current = {}
    face_state = {}
    try:
        face_state = face_worker.status() or {}
        face_current = face_state.get("current") or {}
    except Exception:
        logger.exception("Face Worker status unavailable in degraded processing summary.")
    active_face_ids = {
        int(value) for value in (face_current.get("file_ids") or [])
        if str(value).isdigit()
    }
    active_one = face_current.get("file_id")
    if str(active_one or "").isdigit():
        active_face_ids.add(int(active_one))
    face_processing = len(eligible_ids & active_face_ids) if not face_disabled else 0
    stage7_ready_ids = {
        int(value) for value in db.scalars(
            select(ProcessingStageRecord.file_id)
            .join(Job, ProcessingStageRecord.job_id == Job.id)
            .where(
                ProcessingStageRecord.stage_index == 7,
                ProcessingStageRecord.status.in_(("completed", "skipped")),
                Job.status == "completed",
            )
        ).all() if value is not None
    }
    stage7_ready_ids.update(
        int(media.id) for media, job in rows
        if job is not None and job.status == "completed" and media.media_type in {"image", "video"}
    )
    stage7_ready_total = len(eligible_ids & stage7_ready_ids)
    if not face_disabled and not face_video_enabled:
        terminal_video_ids = {
            int(value) for value in db.scalars(
                select(ProcessingStageRecord.file_id)
                .join(Job, ProcessingStageRecord.job_id == Job.id)
                .join(
                    latest_jobs,
                    and_(
                        latest_jobs.c.job_id == Job.id,
                        latest_jobs.c.file_id == Job.file_id,
                    ),
                )
                .where(
                    ProcessingStageRecord.file_id.in_(eligible_video_ids),
                    ProcessingStageRecord.stage_index == 8,
                    ProcessingStageRecord.status.in_(("completed", "failed")),
                )
            ).all() if value is not None
        }
        face_video_skipped = len((eligible_video_ids & stage7_ready_ids) - terminal_video_ids)
    face_skipped = face_total if face_disabled else face_video_skipped
    face_pending = 0 if face_disabled else max(0, face_required_total - face_processing)
    stage8_waiting = bool(not face_disabled and face_required_total > 0 and stage7_ready_total == 0)
    stage8_state = (
        "skipped" if face_disabled or face_required_total == 0 else
        "waiting_previous_stage" if stage8_waiting else
        "processing" if face_processing else "pending"
    )
    non_visual_skipped = max(0, total - face_total)
    stage_output.append({
        "index": 8,
        "key": "stage_8",
        "label": "Полный ИИ-анализ лиц · YuNet + AdaFace + HDBSCAN + Ollama VLM",
        "state": stage8_state,
        "description": "Упрощённая сводка: дополнительные данные Face Worker временно недоступны.",
        "total": total,
        "eligible_total": face_total,
        "video_enabled": face_video_enabled,
        "video_skipped": face_video_skipped,
        "stage7_ready_total": stage7_ready_total,
        "completed": 0,
        "skipped": face_skipped + non_visual_skipped,
        "processed": face_skipped + non_visual_skipped,
        "estimated_processed": face_skipped + non_visual_skipped,
        "verified": 0,
        "unverified": 0,
        "remaining": face_pending,
        "waiting_previous_stage_count": max(0, face_required_total - stage7_ready_total),
        "waiting_for_stage": 7 if stage7_ready_total < face_required_total and not face_disabled else None,
        "queued": 0 if face_disabled else max(0, stage7_ready_total - face_processing),
        "processing": face_processing,
        "errors": 0,
        "progress": 0 if stage8_waiting else (100 if face_disabled or not total else round((face_skipped + non_visual_skipped) * 100 / total)),
        "eta_seconds": None if face_pending else 0.0,
        "eta_sample_count": 0,
        "eta_estimated_files": 0,
        "eta_missing_files": face_pending,
        "eta_coverage_percent": 0 if face_pending else 100,
        "eta_complete": not face_pending,
        "detected_faces": 0,
        "clustered_faces": 0,
        "stage8_state": stage8_state,
        "models_ready": False,
        "model_download": {},
        "worker_running": bool(face_state.get("running")),
        "worker_error": "Статистика Face Worker временно недоступна.",
        "worker_blocked_reason": str(face_state.get("blocked_reason") or "Расширенная статистика Face Worker временно недоступна."),
        "current": face_current,
        "error_samples": [],
    })
    album_stage = _archive_album_stage_projection(db, catalog_id, total, actor)
    if not face_disabled and face_required_total > 0 and face_total > 0:
        album_stage.update({
            "state": "waiting_previous_stage",
            "state_label": "Ожидает завершения этапа 8",
            "waiting_for_stage": 8,
            "progress": 0,
            "completed": 0,
            "processed": 0,
            "estimated_processed": 0,
            "remaining": total,
            "queued": 0,
            "processing": 0,
            "errors": 0,
            "eta_seconds": None,
            "eta_coverage_percent": 0,
            "eta_complete": False,
        })
    stage_output.append(album_stage)

    return {
        "catalog_name": catalog.name if catalog is not None else "Все доступные каталоги",
        "total_files": total,
        "stages": stage_output,
        "eta": {
            "enabled": True,
            "available": False,
            "source": "degraded_queue_projection",
            "source_label": "Оценка времени временно недоступна; показаны реальные счётчики очереди.",
            "analytics_collection_enabled": False,
            "saved_sample_count": 0,
            "stage_journal_sample_count": 0,
            "mathematical_fallback": False,
            "mathematical_fallback_files": 0,
            "blocked_files": 0,
            "catalog_seconds": None,
            "catalog_work_seconds": None,
            "core_pipeline_seconds": None,
            "face_worker_seconds": None,
            "coverage_percent": 0,
            "estimated_files": 0,
            "measured_files": 0,
            "required_estimates": 0,
            "missing_predictions": total,
            "current_file_id": current.get("file_id"),
            "current_file_seconds": None,
            "current_file_complete": False,
            "model": "queue_state_fallback",
        },
        "unattributed_errors": {"count": error_count, "items": error_items},
        "current": {key: value for key, value in current.items() if key != "resources"},
        "summary_degraded": True,
        "summary_warning": str(reason or "Дополнительная статистика временно недоступна.")[:500],
    }


@router.get('/processing/stage-summary')
def processing_stage_summary(
    catalog_id: int | None = Query(None, ge=1),
    actor: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    try:
        return _processing_stage_summary_impl(catalog_id=catalog_id, actor=actor, db=db)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception(
            "[SYSTEM_EVENT] processing stage summary failed; retrying with queue-only projection "
            "(catalog_id=%s)",
            catalog_id,
        )
        try:
            db.rollback()
        except Exception:
            logger.exception("Could not rollback failed stage-summary database session.")
        try:
            return _processing_stage_summary_fallback(catalog_id, actor, db, str(exc))
        except HTTPException:
            raise
        except Exception:
            logger.exception(
                "[SYSTEM_EVENT] processing stage summary fallback failed (catalog_id=%s)",
                catalog_id,
            )
            try:
                db.rollback()
            except Exception:
                pass
            # Even a broken summary projection must not take down the processing page.
            return {
                "catalog_name": "Выбранный каталог",
                "total_files": 0,
                "stages": [],
                "eta": {
                    "enabled": True, "available": False,
                    "source": "unavailable",
                    "source_label": "Не удалось прочитать очередь; подробности записаны в backend.log.",
                    "analytics_collection_enabled": False,
                    "saved_sample_count": 0, "stage_journal_sample_count": 0,
                    "mathematical_fallback": False, "mathematical_fallback_files": 0,
                    "blocked_files": 0, "catalog_seconds": None,
                    "catalog_work_seconds": None, "core_pipeline_seconds": None,
                    "face_worker_seconds": None, "coverage_percent": 0,
                    "estimated_files": 0, "measured_files": 0,
                    "required_estimates": 0, "missing_predictions": 0,
                    "current_file_id": None, "current_file_seconds": None,
                    "current_file_complete": False, "model": "unavailable",
                },
                "unattributed_errors": {"count": 0, "items": []},
                "current": {},
                "summary_degraded": True,
                "summary_warning": "Не удалось прочитать очередь. Подробности записаны в backend.log.",
            }

@router.get('/processing/stage-jobs')
def processing_stage_jobs(
    catalog_id: int = Query(..., ge=1),
    stage_index: int = Query(..., ge=1, le=9),
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    status_filter: str | None = None,
    request: Request = None,
    actor: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    """Return a paginated list using the same per-stage status rules as stage-summary."""
    allowed_statuses = {"pending", "processing", "completed", "skipped", "failed", "unverified"}
    if status_filter is not None and status_filter not in allowed_statuses:
        raise HTTPException(400, "Недопустимый статус этапа.")

    catalog = db.get(Catalog, catalog_id)
    if not catalog:
        raise HTTPException(404, "Каталог не найден.")
    if actor.role != "owner" and _has_adult_marker(catalog.path, catalog.name):
        raise HTTPException(403, "Нет доступа к этому каталогу.")
    scope_filter = catalog_path_filter(db, catalog_id)

    if stage_index == 9:
        album_scopes = archive_grouping_catalog_scopes(db, catalog_id)
        scope_names = {
            int(item.id): str(item.name or f"Каталог {item.id}")
            for item in db.scalars(select(Catalog).where(Catalog.id.in_(
                [value for value in album_scopes if value is not None]
            ))).all()
        } if any(value is not None for value in album_scopes) else {}
        rows = []
        for scope_id in album_scopes:
            state = db.get(ArchiveGroupingState, archive_grouping_scope_key(scope_id))
            resolved = str(state.status or "pending") if state else "pending"
            if resolved == "writing":
                resolved = "processing"
            elif resolved in {"idle", "queued"}:
                resolved = "pending"
            if resolved in {"empty", "cached"}:
                resolved = "completed"
            elif resolved == "disabled":
                resolved = "skipped"
            if status_filter == "completed" and resolved not in {"completed", "skipped"}:
                continue
            if status_filter and status_filter != "completed" and resolved != status_filter:
                continue
            rows.append({
                "id": int(scope_id or 0) * -1 - 900000,
                "file_id": None,
                "file": f"ИИ-альбомы · {scope_names.get(int(scope_id), 'Вся библиотека') if scope_id is not None else 'Вся библиотека'}",
                "path": "",
                "status": resolved,
                "stage": "Этап 9 · Макро-кластеры, Ollama и BELONGS_TO_ALBUM",
                "error": str(state.error or "")[:1600] if state else "",
                "attempts": 0,
                "retryable": False,
                "progress": int(state.progress or 0) if state else 0,
                "groups": int(state.group_count or 0) if state else 0,
                "clusters": int(state.cluster_count or 0) if state else 0,
            })
        total = len(rows)
        items = rows[offset:offset + limit]
        return {
            "items": items,
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": offset + len(items) < total,
            "status_filter": status_filter,
            "catalog_id": catalog_id,
            "stage_index": 9,
        }

    if stage_index == 8:
        from app.services.face_recognition_settings import get_face_recognition_settings
        face_video_enabled = bool(get_face_recognition_settings().get("video_enabled"))
        media_filters = (
            MediaFile.is_missing.is_(False),
            MediaFile.is_hidden.is_(False),
            scope_filter,
        )
        detected_files = (
            select(FaceRegion.file_id.label("file_id"))
            .where(FaceRegion.status == "detected")
            .distinct()
            .subquery()
        )
        error_files = (
            select(
                FaceRegion.file_id.label("file_id"),
                func.max(FaceRegion.error).label("message"),
            )
            .where(FaceRegion.status == "error")
            .group_by(FaceRegion.file_id)
            .subquery()
        )
        active_face_ids = {
            int(value) for value in ((face_worker.current or {}).get("file_ids") or [])
            if str(value).isdigit()
        }
        active_file_id = (face_worker.current or {}).get("file_id")
        if active_file_id is not None and str(active_file_id).isdigit():
            active_face_ids.add(int(active_file_id))
        latest_face_jobs = (
            select(Job.file_id.label("file_id"), func.max(Job.id).label("job_id"))
            .group_by(Job.file_id)
            .subquery()
        )
        latest_stage8_records = (
            select(
                ProcessingStageRecord.file_id.label("file_id"),
                ProcessingStageRecord.status.label("status"),
                ProcessingStageRecord.message.label("message"),
            )
            .join(
                latest_face_jobs,
                and_(
                    latest_face_jobs.c.file_id == ProcessingStageRecord.file_id,
                    latest_face_jobs.c.job_id == ProcessingStageRecord.job_id,
                ),
            )
            .where(ProcessingStageRecord.stage_index == 8)
            .subquery()
        )
        active_condition = (
            MediaFile.id.in_(sorted(active_face_ids))
            if active_face_ids else MediaFile.id == -1
        )
        stage_status = (
            case(
                (MediaFile.id.is_not(None), "skipped"),
                else_="pending",
            ).label("stage_status")
            if not settings.enable_face_detection else
            case(
                (
                    MediaFile.media_type.notin_(("image", "video")),
                    "skipped",
                ),
                (
                    or_(
                        FaceScanJob.status == "error",
                        error_files.c.file_id.is_not(None),
                        latest_stage8_records.c.status == "failed",
                    ),
                    "failed",
                ),
                (
                    and_(MediaFile.media_type == "video", not face_video_enabled),
                    "skipped",
                ),
                (
                    or_(
                        FaceScanJob.status == "processing",
                        active_condition,
                    ),
                    "processing",
                ),
                (
                    and_(
                        FaceScanJob.status == "completed",
                        latest_stage8_records.c.status.in_(("completed", "skipped")),
                        detected_files.c.file_id.is_(None),
                        error_files.c.file_id.is_(None),
                    ),
                    "completed",
                ),
                else_="pending",
            ).label("stage_status")
        )
        query = (
            select(
                MediaFile, FaceScanJob, stage_status,
                error_files.c.message, detected_files.c.file_id,
                latest_stage8_records.c.status, latest_stage8_records.c.message,
            )
            .outerjoin(FaceScanJob, FaceScanJob.file_id == MediaFile.id)
            .outerjoin(detected_files, detected_files.c.file_id == MediaFile.id)
            .outerjoin(error_files, error_files.c.file_id == MediaFile.id)
            .outerjoin(latest_stage8_records, latest_stage8_records.c.file_id == MediaFile.id)
            .where(*media_filters)
        )
        if status_filter == "completed":
            query = query.where(stage_status.in_(("completed", "skipped")))
        elif status_filter:
            query = query.where(stage_status == status_filter)
        total = int(db.scalar(select(func.count()).select_from(query.order_by(None).subquery())) or 0)
        rows = db.execute(
            query.order_by(MediaFile.id.asc()).offset(offset).limit(limit)
        ).all()
        items = []
        for media, scan, resolved_status, region_error_message, has_detected_faces, _stage8_journal_status, stage8_journal_message in rows:
            access_state = media_adult_state(db, media, actor, _current_session(request))
            if access_state == "forbidden":
                continue
            active_face = int(media.id) in active_face_ids
            stage_label = (
                "Не требуется · не фото/видео"
                if str(media.media_type or "").lower() not in {"image", "video"}
                else "Пропущено · поиск лиц в видео выключен"
                if str(media.media_type or "").lower() == "video" and not face_video_enabled
                else "Vision · проверка качества и групп"
                if active_face and str((face_worker.current or {}).get("kind") or "") == "vision_review"
                else "AdaFace · векторизация и группировка"
                if active_face or has_detected_faces is not None
                else "YuNet · обнаружение лиц"
            )
            items.append({
                "id": int(scan.id) if scan else -int(media.id),
                "file_id": int(media.id),
                "file": "Контент 18+" if access_state == "locked" else media.name,
                "path": "" if access_state == "locked" else media.path,
                "status": str(resolved_status),
                "stage": stage_label,
                "error": (
                    "" if access_state == "locked"
                    else str((scan.error if scan else "") or region_error_message or stage8_journal_message or "")
                ),
                "attempts": int(scan.attempts or 0) if scan else 0,
                "retryable": False,
            })
    else:
        latest_jobs = (
            select(func.max(Job.id).label("job_id"), Job.file_id.label("file_id"))
            .group_by(Job.file_id)
            .subquery()
        )
        known_record_statuses = ("completed", "skipped", "processing", "pending", "failed", "unverified")
        resume_index = cast(func.substr(Job.stage, 8), Integer)
        stage_status = case(
            (ProcessingStageRecord.status.in_(known_record_statuses), ProcessingStageRecord.status),
            (
                and_(
                    Job.status == "queued",
                    Job.stage.like("resume:%"),
                    stage_index < resume_index,
                ),
                "unverified",
            ),
            (
                and_(
                    Job.status.in_(("completed", "processing", "error")),
                    ProcessingStageRecord.id.is_(None),
                ),
                "unverified",
            ),
            else_="pending",
        ).label("stage_status")
        query = (
            select(MediaFile, Job, ProcessingStageRecord, stage_status)
            .outerjoin(latest_jobs, latest_jobs.c.file_id == MediaFile.id)
            .outerjoin(Job, Job.id == latest_jobs.c.job_id)
            .outerjoin(
                ProcessingStageRecord,
                and_(
                    ProcessingStageRecord.job_id == Job.id,
                    ProcessingStageRecord.stage_index == stage_index,
                ),
            )
            .where(MediaFile.is_missing.is_(False), scope_filter)
        )
        if status_filter == "completed":
            query = query.where(stage_status.in_(("completed", "skipped")))
        elif status_filter:
            query = query.where(stage_status == status_filter)
        total = int(db.scalar(select(func.count()).select_from(query.order_by(None).subquery())) or 0)
        rows = db.execute(
            query.order_by(MediaFile.id.asc()).offset(offset).limit(limit)
        ).all()
        items = []
        stage_label = _PROCESSING_STAGES[stage_index - 1][1]
        for media, job, record, resolved_status in rows:
            access_state = media_adult_state(db, media, actor, _current_session(request))
            if access_state == "forbidden":
                continue
            items.append({
                "id": int(job.id) if job else -int(media.id),
                "file_id": int(media.id),
                "file": "Контент 18+" if access_state == "locked" else media.name,
                "path": "" if access_state == "locked" else media.path,
                "status": str(resolved_status),
                "stage": record.stage_key if record and record.stage_key else stage_label,
                "error": "" if access_state == "locked" else str((record.message if record else "") or (job.error if job else "")),
                "attempts": int(record.attempts or 0) if record else int(job.attempts or 0) if job else 0,
                "retryable": bool(job and resolved_status == "failed"),
            })

    return {
        "items": items,
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(items) < total,
        "status_filter": status_filter,
        "catalog_id": catalog_id,
        "stage_index": stage_index,
    }


def _reset_face_stage_for_media(db: Session, media: MediaFile, job_id: int) -> None:
    """Reset only automatic face clusters; preserve manually named/verified people."""
    if media.media_type not in {"image", "video"} or not settings.enable_face_detection:
        return
    scan = db.scalar(select(FaceScanJob).where(FaceScanJob.file_id == media.id))
    if scan is None:
        db.add(FaceScanJob(file_id=media.id, status="pending", attempts=0, error=""))
    else:
        scan.status = "pending"
        scan.attempts = 0
        scan.error = ""
        scan.updated_at = datetime.utcnow()

    automatic_profiles = select(FaceProfile.id).where(FaceProfile.manual_name.is_(False))
    automatic_regions = db.scalars(select(FaceRegion).where(
        FaceRegion.file_id == media.id,
        FaceRegion.is_verified.is_(False),
        or_(
            FaceRegion.profile_id.in_(automatic_profiles),
            FaceRegion.status == "error",
        ),
    )).all()
    affected_profile_ids = {
        int(region.profile_id) for region in automatic_regions if region.profile_id
    }
    for region in automatic_regions:
        region.profile_id = None
        region.status = "detected"
        region.is_single = True
        region.error = ""
    for profile_id in affected_profile_ids:
        profile = db.get(FaceProfile, profile_id)
        if profile is None or profile.manual_name:
            continue
        remaining = db.scalar(select(FaceRegion.id).where(
            FaceRegion.profile_id == profile_id,
            FaceRegion.status == "clustered",
        ).limit(1))
        if remaining is None:
            db.delete(profile)
        else:
            recompute_profile_centroid(db, profile)

    stage_record = db.scalar(select(ProcessingStageRecord).where(
        ProcessingStageRecord.job_id == job_id,
        ProcessingStageRecord.stage_index == 8,
    ))
    if stage_record is None:
        db.add(ProcessingStageRecord(
            job_id=job_id,
            file_id=media.id,
            stage_index=8,
            stage_key="face_ai",
            status="pending",
            message="Этап 8 сброшен; запустится после повторного завершения этапа 7.",
        ))
    else:
        stage_record.stage_key = "face_ai"
        stage_record.status = "pending"
        stage_record.started_at = None
        stage_record.completed_at = None
        stage_record.message = "Этап 8 сброшен; запустится после повторного завершения этапа 7."


@router.post('/processing/catalogs/{catalog_id}/restart-from-stage')
async def restart_catalog_from_stage(
    catalog_id: int,
    payload: dict,
    actor: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    catalog = db.get(Catalog, catalog_id)
    if not catalog:
        raise HTTPException(404, "Каталог не найден.")
    try:
        stage_index = int(payload.get("stage_index", 0))
    except (TypeError, ValueError):
        stage_index = 0
    if stage_index < 1 or stage_index > 9:
        raise HTTPException(400, "Этап должен быть в диапазоне от 1 до 9.")

    active_before_restart = processor.current or {}
    if (
        processor.running
        and int(active_before_restart.get("stage_index") or 0) == 9
        and int(active_before_restart.get("catalog_id") or 0) == catalog_id
    ):
        # A request to restart an earlier stage must also invalidate an active
        # catalog-wide album batch before any upstream results are rolled back.
        processor.stop()
        deadline = time.monotonic() + 15.0
        while processor.task and not processor.task.done() and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        if processor.task and not processor.task.done():
            processor.resume()
            raise HTTPException(504, "Активный этап 9 не остановился за 15 секунд. Повтори запуск позже.")

    if stage_index == 9:
        active = processor.current or {}
        if (
            processor.running
            and int(active.get("stage_index") or 0) == 9
            and int(active.get("catalog_id") or 0) == catalog_id
        ):
            # Album generation is catalog-wide and has no per-file pause
            # checkpoint. Cancel only the active stage-9 task; its durable
            # ArchiveGroupingState is reset to queued immediately below.
            processor.stop()
            deadline = time.monotonic() + 15.0
            while processor.task and not processor.task.done() and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            if processor.task and not processor.task.done():
                processor.resume()
                raise HTTPException(504, "Этап 9 не остановился за 15 секунд. Повтори запуск позже.")
        grouping_scopes = archive_grouping_catalog_scopes(db, catalog_id)
        scope_keys = []
        for grouping_scope in grouping_scopes:
            scope_key = archive_grouping_scope_key(grouping_scope)
            scope_keys.append(scope_key)
            state = db.get(ArchiveGroupingState, scope_key)
            if state is None:
                state = ArchiveGroupingState(scope_key=scope_key, catalog_id=grouping_scope)
                db.add(state)
            state.catalog_id = grouping_scope
            state.force_requested = True
            state.status = "queued"
            state.progress = 0
            state.error = "Перезапуск финального этапа ИИ-альбомов запрошен пользователем."
        db.commit()
        try:
            processor.start()
        except RuntimeError:
            logger.warning("Stage-9 album rebuild was queued but the processor loop is not bound yet.")
        return {
            "ok": True,
            "catalog_id": catalog_id,
            "stage_index": 9,
            "queued": len(scope_keys),
            "message": "Финальная генерация альбомов поставлена в очередь. Она начнётся только после повторной проверки готовности этапов 1–8.",
        }

    if stage_index == 8:
        face_worker.pause()
        face_deadline = time.monotonic() + 90.0
        while face_worker.current and time.monotonic() < face_deadline:
            await asyncio.sleep(0.1)
        if face_worker.current:
            face_worker.resume()
            raise HTTPException(
                504,
                "Face Worker не достиг безопасной границы за 90 секунд. Его обработка возобновлена; повтори запуск этапа позже.",
            )
        scope_filter = catalog_path_filter(db, catalog_id)
        latest_restart_jobs = (
            select(
                Job.file_id.label("file_id"),
                func.max(Job.id).label("job_id"),
            )
            .group_by(Job.file_id)
            .subquery()
        )
        completed_stage7_file_ids = (
            select(ProcessingStageRecord.file_id)
            .join(Job, ProcessingStageRecord.job_id == Job.id)
            .join(
                latest_restart_jobs,
                and_(
                    latest_restart_jobs.c.job_id == Job.id,
                    latest_restart_jobs.c.file_id == Job.file_id,
                ),
            )
            .where(
                Job.status == "completed",
                ProcessingStageRecord.stage_index == 7,
                ProcessingStageRecord.status.in_(("completed", "skipped")),
            )
        )
        media_rows = db.scalars(select(MediaFile).where(
            scope_filter, MediaFile.is_missing.is_(False), MediaFile.is_hidden.is_(False),
            MediaFile.media_type.in_(("image", "video")),
            MediaFile.id.in_(completed_stage7_file_ids),
        ).order_by(MediaFile.id.asc())).all()
        queued = 0
        media_ids = [int(media.id) for media in media_rows]
        for media in media_rows:
            latest_job_id = db.scalar(select(func.max(Job.id)).where(Job.file_id == media.id))
            media.status = "processing"
            media.stage = "face_detection"
            media.progress = 88
            if latest_job_id:
                _reset_face_stage_for_media(db, media, int(latest_job_id))
            queued += 1
        for grouping_scope in archive_grouping_catalog_scopes(db, catalog_id):
            scope_key = archive_grouping_scope_key(grouping_scope)
            album_state = db.get(ArchiveGroupingState, scope_key)
            if album_state is None:
                album_state = ArchiveGroupingState(scope_key=scope_key, catalog_id=grouping_scope)
                db.add(album_state)
            album_state.force_requested = True
            album_state.status = "queued"
            album_state.progress = 0
            album_state.error = "Этап 8 перезапущен; ИИ-альбомы будут пересчитаны после его завершения."
        db.commit()
        face_worker.resume()
        processor._last_archive_grouping_gate = None
        processor.start()
        return {"ok": True, "catalog_id": catalog_id, "stage_index": 8, "queued": queued,
                "message": f"Этап 8 (YuNet + AdaFace): в очередь повторного распознавания поставлено {queued} файлов. Профили и ручные подтверждения сохранены."}

    # Stages 1–7 invalidate stage 8 as a downstream product too. Pause the
    # unified Processor at the stage-8 file boundary before catalog rollback.
    face_worker.pause()
    face_deadline = time.monotonic() + 90.0
    while face_worker.current and time.monotonic() < face_deadline:
        await asyncio.sleep(0.1)
    if face_worker.current:
        face_worker.resume()
        raise HTTPException(
            504,
            "Этап 8 не достиг безопасной границы за 90 секунд. Конвейер возобновлён; повтори запуск позже.",
        )

    active = processor.current or {}
    active_job_id = int(active.get("job_id") or 0)
    active_catalog_matches = bool(active_job_id and int(active.get("catalog_id") or 0) == catalog_id)
    if active_catalog_matches:
        if stage_index > 7:
            raise HTTPException(409, "Этапы 8–9 выполняются общим Processing Worker. Дождись безопасной границы текущей операции и повтори запуск.")
        processor.pause()
        try:
            request = processor.request_restart_current_at_stage(
                stage_index,
                expected_job_id=active_job_id,
            )
        except RuntimeError as exc:
            face_worker.resume()
            processor.resume()
            raise HTTPException(409, str(exc)) from exc
        deadline = time.monotonic() + 90.0
        while time.monotonic() < deadline:
            if processor.reset_target_job_id is None and not (
                int((processor.current or {}).get("job_id") or 0) == active_job_id
            ):
                break
            await asyncio.sleep(0.1)
        else:
            face_worker.resume()
            processor.resume()
            raise HTTPException(
                504,
                "Текущая операция не достигла безопасной границы за 90 секунд. Анализ возобновлён; повтори запуск этапа позже.",
            )
    elif processor.running:
        processor.pause()
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            current = processor.current or {}
            if not current.get("job_id") or current.get("waiting_for_pause"):
                break
            await asyncio.sleep(0.1)
        else:
            face_worker.resume()
            processor.resume()
            raise HTTPException(504, "Не удалось безопасно приостановить очередь перед перезапуском этапа.")

    scope_filter = catalog_path_filter(db, catalog_id)
    media_rows = db.scalars(select(MediaFile).where(
        scope_filter, MediaFile.is_missing.is_(False)
    ).order_by(MediaFile.id.asc())).all()
    queued = 0
    left_at_stage_one = 0
    legacy_restarted_from_one = 0
    progress_by_stage = {1: 0, 2: 12, 3: 28, 4: 48, 5: 62, 6: 70, 7: 86}
    for media in media_rows:
        job = db.scalar(select(Job).where(Job.file_id == media.id).order_by(Job.id.desc()).limit(1))
        if job is not None and job.status == "processing":
            continue

        stage_records = []
        if job is not None:
            stage_records = db.scalars(select(ProcessingStageRecord).where(
                ProcessingStageRecord.job_id == job.id
            )).all()

        # A fresh queued file has not passed the earlier steps. Keep it at the
        # beginning; resuming it at stage 4 would silently skip metadata/OCR.
        if (job is not None and job.status == "queued" and not stage_records
                and job.stage == "queued" and media.status != "completed"):
            left_at_stage_one += 1
            continue

        if job is None:
            start_at = stage_index if media.status == "completed" else 1
            job = Job(file_id=media.id, status="queued",
                      stage=f"resume:{start_at}" if start_at > 1 else "queued")
            db.add(job)
            db.flush()
        else:
            # Older workers overwrote Job.stage with "error"/"retry_wait" and
            # never persisted per-stage evidence. For those failed legacy jobs,
            # restart from the beginning instead of skipping unrecorded OCR/metadata.
            resume_stage = 1 if job.status in {"error", "cancelled"} and not stage_records else stage_index
            if job.status == "queued" and not stage_records and job.stage != "queued":
                resume_stage = 1
            if resume_stage == 1 and stage_index > 1:
                legacy_restarted_from_one += 1
            job.status = "queued"
            job.stage = f"resume:{resume_stage}" if resume_stage > 1 else "queued"
            job.error = ""
            job.attempts = 0
            job.retry_after = None
            job.lease_until = None
            job.worker_id = ""
            job.heartbeat_at = datetime.utcnow()

        media.status = "queued"
        resume_stage = int(job.stage.split(":", 1)[1]) if str(job.stage).startswith("resume:") else 1
        media.stage = f"resume:{resume_stage}" if resume_stage > 1 else "queued"
        media.progress = progress_by_stage[resume_stage]
        media.error = ""

        # Roll back durable products of this stage and every descendant, while
        # retaining outputs from earlier completed stages.
        if resume_stage <= 1:
            media.source_metadata = "{}"
            media.taken_at = None
            media.date_source = "unknown"
            media.width = 0
            media.height = 0
            media.gps_lat = None
            media.gps_lon = None
            media.location_country = ""
            media.location_region = ""
            media.location_city = ""
            media.location_label = ""
            media.audio_title = ""
            media.audio_artist = ""
            media.audio_album = ""
            media.audio_genre = ""
            media.audio_year = ""
            media.audio_type = ""
            media.audio_metadata = "{}"
        if resume_stage <= 2:
            media.thumbnail = ""
        if resume_stage <= 3:
            media.transcript = ""
            media.ocr_text = ""
            media.audio_features = "{}"
            media.audio_bpm = None
            media.audio_key = ""
            media.audio_scale = ""
            media.audio_mood = ""
            media.audio_energy = 0.0
            media.audio_rms = 0.0
            media.audio_spectral_centroid = 0.0
            media.audio_sample_rate = 0
            media.audio_bitrate = 0
            media.audio_has_vocals = False
            db.query(MediaOCRBlock).filter(MediaOCRBlock.media_id == media.id).delete(synchronize_session=False)
            db.query(TranscriptSegment).filter(TranscriptSegment.media_id == media.id).delete(synchronize_session=False)
        if resume_stage <= 4:
            media.description = ""
            media.tags = "[]"
            media.objects = "[]"
            media.scene = ""
            media.semantic_note = ""
            media.ai_media_type = ""
            media.is_nsfw = False
            media.nsfw_category = "unknown"
            media.nsfw_nudenet_score = 0.0
            media.nsfw_llm_score = 0.0
            media.nsfw_final_score = 0.0
            media.analysis_quality = "complete"
            media.analysis_error = ""
            media.ai_raw_response = ""
            media.analysis_fingerprint = ""
            media.analyzed_at = None
        if resume_stage <= 6:
            media.visual_embedding_status = "pending"
        if resume_stage <= 5:
            db.query(MediaEvent).filter(
                MediaEvent.file_id == media.id,
                MediaEvent.event_id.in_(select(Event.id).where(Event.source != "manual")),
            ).delete(synchronize_session=False)
            db.query(GroupFile).filter(
                GroupFile.file_id == media.id,
                GroupFile.source != "manual",
            ).delete(synchronize_session=False)
        if resume_stage <= 6:
            try:
                processor.vectors.delete(int(media.id))
            except Exception:
                logger.warning("Could not clear stale vectors for file %s during stage restart.", media.id, exc_info=True)
        if resume_stage <= 7:
            try:
                processor.graph.delete_media(int(media.id))
            except Exception:
                logger.warning("Could not clear stale graph links for file %s during stage restart.", media.id, exc_info=True)

        # Keep records before the selected stage; delete records from the selected
        # stage onward so they are freshly written by the resumed worker.
        existing_indexes = set()
        for record in stage_records:
            existing_indexes.add(int(record.stage_index))
            if record.stage_index < resume_stage:
                if record.status in {"pending", "processing"}:
                    record.status = "unverified"
                    record.completed_at = None
                    record.message = "Предыдущий этап не перезапускался; сохранённый результат не проверен."
            else:
                db.delete(record)
        for previous_index in range(1, resume_stage):
            if previous_index not in existing_indexes:
                db.add(ProcessingStageRecord(
                    job_id=job.id, file_id=media.id, stage_index=previous_index,
                    stage_key="legacy_unverified", status="unverified",
                    message="Этап пропущен при продолжении; результат сохранён, но не проверен."
                ))
        if media.media_type in {"image", "video"}:
            _reset_face_stage_for_media(db, media, int(job.id))
        queued += 1

    if stage_index <= 7:
        grouping_state = db.get(ArchiveGroupingState, archive_grouping_scope_key(catalog_id))
        if grouping_state:
            grouping_state.force_requested = True

    db.commit()
    if stage_index <= 7:
        processor._last_archive_grouping_gate = None
    processing_scope.set_active_catalog_id(catalog_id)
    hash_worker.resume()
    hash_worker.wake()
    face_worker.resume()
    processor.resume()
    if queued:
        processor.start()
    return {
        "ok": True, "catalog_id": catalog_id, "stage_index": stage_index,
        "queued": queued, "left_at_stage_one": left_at_stage_one,
        "legacy_restarted_from_one": legacy_restarted_from_one,
        "message": (
            f"Повторно поставлено {queued} файлов. "
            f"Задачи без достоверной истории этапов ({legacy_restarted_from_one}) запущены с этапа 1; "
            f"остальные продолжаются с этапа {stage_index}/9. "
            f"Свежая очередь ({left_at_stage_one}) остаётся на этапе 1."
        )
    }

@router.get('/processing/catalogs')
def processing_catalogs(request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    """Per-catalog queue state for the processing dashboard."""
    active_catalog_id=processing_scope.get_active_catalog_id()
    ai_current=processor.current or {}
    hash_current=hash_worker.current or {}
    if ai_current.get('stage')=='waiting_for_resources' and ai_current.get('catalog_id') is None:
        ai_current={**ai_current,'catalog_id':active_catalog_id}
    ai_catalog_id=ai_current.get('catalog_id')
    hash_catalog_id=hash_current.get('catalog_id')
    current_catalog_id=ai_catalog_id if ai_catalog_id is not None else hash_catalog_id
    display_current=ai_current if ai_current.get('stage') else hash_current
    face_current=face_worker.current or {}
    if ai_current.get('stage')=='stage_8_wait' and face_current:
        display_current={**face_current,'catalog_id':ai_catalog_id or active_catalog_id}
    current_catalog=db.get(Catalog,int(current_catalog_id)) if current_catalog_id is not None else None
    if display_current and current_catalog:
        display_current={**display_current,'catalog_id':current_catalog.id,'catalog_name':current_catalog.name}
    output=[]
    latest_jobs=(
        select(func.max(Job.id).label("job_id"))
        .group_by(Job.file_id)
        .subquery()
    )
    catalogs=db.scalars(select(Catalog).order_by(Catalog.id.asc())).all()
    for catalog in catalogs:
        if actor.role!='owner' and _has_adult_marker(catalog.path,catalog.name):
            continue
        scope_filter=catalog_path_filter(db,catalog.id)
        media_total=int(db.scalar(select(func.count(MediaFile.id)).where(scope_filter,MediaFile.is_missing.is_(False))) or 0)
        hash_rows=(
            db.query(HashJob.status,func.count(HashJob.id))
            .join(MediaFile,HashJob.file_id==MediaFile.id)
            .filter(scope_filter,MediaFile.is_missing.is_(False))
            .group_by(HashJob.status)
            .all()
        )
        ai_rows=(
            db.query(Job.status,func.count(Job.id))
            .join(latest_jobs,Job.id==latest_jobs.c.job_id)
            .join(MediaFile,Job.file_id==MediaFile.id)
            .filter(scope_filter,MediaFile.is_missing.is_(False))
            .group_by(Job.status)
            .all()
        )
        hash_counts={str(status):int(count) for status,count in hash_rows}
        ai_counts=_normalize_job_status_counts({
            str(status):int(count) for status,count in ai_rows
        })
        is_selected=int(active_catalog_id or 0)==catalog.id
        ai_stage_name=str(ai_current.get('stage') or '')
        hash_stage_name=str(hash_current.get('stage') or '')
        ai_is_current=(
            int(ai_catalog_id or 0)==catalog.id
            and processor.running
            and not processor.paused
            and ai_stage_name not in {'stage_blocked','stage_retry_wait','catalog_completed'}
        )
        hash_is_current=(
            int(hash_catalog_id or 0)==catalog.id
            and bool(hash_current.get('path') or hash_current.get('file_id'))
            and hash_worker.running
            and not hash_worker.paused
        )
        is_current=ai_is_current or hash_is_current
        paused=bool(is_selected and (processor.paused or hash_worker.paused))
        current_item=(display_current if ai_is_current and display_current else ai_current) if ai_is_current else hash_current if hash_is_current else {}
        current_stage=current_item.get('stage') or ('hashing' if hash_is_current else '')

        stage_jobs=(
            db.query(Job,MediaFile)
            .join(latest_jobs,Job.id==latest_jobs.c.job_id)
            .join(MediaFile,Job.file_id==MediaFile.id)
            .filter(
                scope_filter,
                MediaFile.is_missing.is_(False),
                Job.status.in_(("queued","retry_wait","error","failed","processing"))
            )
            .all()
        )
        stage_candidates=[
            (_resume_stage_for_job(db,stage_job,stage_media),stage_job,stage_media)
            for stage_job,stage_media in stage_jobs
        ]
        blocked=[]
        blocked_name=''
        blocked_error=''
        blocked_job_id=None
        if stage_candidates:
            stage_index=min(item[0] for item in stage_candidates)
            blocked=[item for item in stage_candidates if item[0]==stage_index and item[1].status in {"error","failed"}]
            if blocked:
                blocked_name=blocked[0][2].name
                blocked_job_id=int(blocked[0][1].id)
                blocked_error=str(blocked[0][1].error or "Ошибка этапа")[:1200]
                stage_label=f"Этап {stage_index}/9 заблокирован ошибкой"
            else:
                stage_label=f"Этап {stage_index}/9: ожидает обработки"
        else:
            stage_index=1 if hash_counts.get('pending',0)>0 else 7
            stage_label='Подготовка файлов · хеширование' if stage_index==1 else 'Очередь завершена'

        if is_current:
            stage_index=int(current_item.get('stage_index') or (1 if hash_is_current else 2))
            stage_label=current_item.get('stage_label') or ('Хеширование' if hash_is_current else 'Ожидание AI-анализа')

        has_errors=bool(ai_counts.get('error',0) or hash_counts.get('failed',0))
        has_queue=bool(
            hash_counts.get('pending',0)
            or hash_counts.get('processing',0)
            or ai_counts.get('queued',0)
            or ai_counts.get('processing',0)
            or ai_counts.get('error',0)
            or hash_counts.get('failed',0)
        )
        # The lower catalog list is a queue, not a second representation of the
        # active file. A paused or blocked catalog belongs there; a running one does not.
        if paused:
            state='paused'
        elif has_errors:
            state='error'
        elif is_current:
            state='processing'
        elif has_queue:
            state='queued' if not is_selected else 'waiting'
        else:
            state='idle'
        output.append({
            'id':catalog.id,'name':catalog.name,'path':catalog.path,'enabled':bool(catalog.enabled),
            'total':media_total,'hash_pending':hash_counts.get('pending',0),'hash_processing':hash_counts.get('processing',0),
            'hash_done':hash_counts.get('done',0),'hash_failed':hash_counts.get('failed',0),
            'hash_cancelled':hash_counts.get('cancelled',0),'ai_queued':ai_counts.get('queued',0),
            'ai_processing':ai_counts.get('processing',0),'ai_completed':ai_counts.get('completed',0),
            'ai_error':ai_counts.get('error',0),'ai_cancelled':ai_counts.get('cancelled',0),
            'has_queue':has_queue,'has_errors':has_errors,'is_blocked':bool(blocked),
            'blocked_job_id':blocked_job_id,'blocked_file':blocked_name,'blocked_error':blocked_error,
            'state':state,'is_current':is_current,'is_ai_current':ai_is_current,
            'is_hash_current':hash_is_current,'is_selected':is_selected,'paused':paused,
            'current_file':current_item.get('name') or (Path(current_item.get('path')).name if current_item.get('path') else ''),
            'current_path':current_item.get('path') or '',
            'current_stage':current_stage,'stage_index':stage_index,'stage_total':9,'stage_label':stage_label,
            'stage_progress':int(current_item.get('progress') or 0) if is_current else 0,
            'ai_current_file':ai_current.get('name') if ai_is_current else '',
            'hash_current_file':Path(hash_current.get('path')).name if hash_is_current and hash_current.get('path') else '',
        })
    current_payload={k:v for k,v in display_current.items() if k not in {'resources'}}
    if current_payload:
        current_payload['stage_total']=8
    ai_current_payload={k:v for k,v in ai_current.items() if k not in {'resources'}}
    if ai_current_payload:
        ai_current_payload['stage_total']=8
    return {'items':output,'active_catalog_id':active_catalog_id,'current_catalog_id':current_catalog_id,
            'current':current_payload,
            'current_catalog':({'id':current_catalog.id,'name':current_catalog.name,'path':current_catalog.path} if current_catalog else None),
            'ai_current':ai_current_payload,
            'hash_current':{k:v for k,v in hash_current.items() if k not in {'resources'}},
            'paused':bool(processor.paused or hash_worker.paused)}


@router.post('/processing/catalogs/{catalog_id}/{action}')
def catalog_processing_action(catalog_id:int,action:str,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    catalog=db.get(Catalog,catalog_id)
    if not catalog:
        raise HTTPException(404,'Каталог не найден')
    if action not in {'start','pause','cancel'}:
        raise HTTPException(400,'Неизвестное действие каталога')
    if action=='start' and not catalog.enabled:
        raise HTTPException(409,'Каталог выключен. Сначала включи его в разделе «Каталоги».')
    scope_filter=catalog_path_filter(db,catalog_id)
    media_ids=select(MediaFile.id).where(scope_filter)
    cancelled_ai=0
    cancelled_hash=0
    requeued_ai=0
    requeued_hash=0

    if action=='start':
        for item in db.scalars(select(HashJob).join(MediaFile,HashJob.file_id==MediaFile.id).where(
            scope_filter,HashJob.status=='cancelled')).all():
            item.status='pending';item.error='';item.retry_after=None;item.lease_until=None;item.worker_id=''
            item.attempts=0;requeued_hash+=1
            media=db.get(MediaFile,item.file_id)
            if media: media.hash_status='pending';media.status='queued';media.stage='hashing';media.progress=0
        for item in db.scalars(select(Job).where(Job.file_id.in_(media_ids),Job.status=='cancelled')).all():
            item.status='queued';item.stage='queued';item.error='';item.retry_after=None;item.lease_until=None;item.worker_id=''
            item.attempts=0;requeued_ai+=1
            media=db.get(MediaFile,item.file_id)
            if media: media.status='queued';media.stage='queued';media.progress=0;media.error=''
        # A hash job cancelled while it was already reading the file may finish as
        # hash_status=done without ever creating an AI job. An explicit Start
        # re-creates that missing AI task rather than leaving the item stranded.
        for media in db.scalars(select(MediaFile).where(scope_filter,MediaFile.status=='cancelled',MediaFile.hash_status=='done')).all():
            existing=db.scalars(select(Job).where(Job.file_id==media.id)).all()
            if not existing:
                db.add(Job(file_id=media.id,status='queued',stage='queued'))
                media.status='queued';media.stage='queued';media.progress=0;media.error=''
                requeued_ai+=1
        db.commit()
        # Switching the scope makes the current workers yield the previous file
        # at their next safe checkpoint and pick work from this catalog.
        processing_scope.set_active_catalog_id(catalog_id)
        hash_worker.resume()
        processor.resume()
        hash_worker.wake()
        return {'ok':True,'action':action,'catalog_id':catalog_id,'requeued_ai':requeued_ai,
                'requeued_hash':requeued_hash,'message':'Каталог выбран. Текущая операция другого каталога безопасно вернётся в очередь.'}

    if action=='pause':
        processing_scope.set_active_catalog_id(catalog_id)
        processor.pause()
        hash_worker.pause()
        return {'ok':True,'action':action,'catalog_id':catalog_id,
                'message':'Пауза запрошена; текущий вызов модели завершится до безопасной точки.'}

    # Cancel waiting work, but never kill FFmpeg or a model call mid-write.
    # An already-running AI file may finish; all remaining files stay cancelled.
    for item in db.scalars(select(Job).where(Job.file_id.in_(media_ids),Job.status=='queued')).all():
        item.status='cancelled';item.stage='cancelled';item.error='Отменено пользователем'
        item.lease_until=None;item.worker_id='';cancelled_ai+=1
        media=db.get(MediaFile,item.file_id)
        if media and media.status!='completed':
            media.status='cancelled';media.stage='cancelled';media.progress=0;media.error=''
    active_hash_file_id=(hash_worker.current or {}).get('file_id')
    for item in db.scalars(select(HashJob).join(MediaFile,HashJob.file_id==MediaFile.id).where(
        scope_filter,HashJob.status.in_(['pending','failed']))).all():
        item.status='cancelled';item.error='Отменено пользователем';item.retry_after=None
        item.lease_until=None;item.worker_id='';cancelled_hash+=1
        media=db.get(MediaFile,item.file_id)
        if media and media.status!='completed':
            media.hash_status='cancelled';media.status='cancelled';media.stage='cancelled';media.progress=0;media.error=''
    if active_hash_file_id is not None:
        current_hash=db.scalar(select(HashJob).join(MediaFile,HashJob.file_id==MediaFile.id).where(
            HashJob.file_id==int(active_hash_file_id),scope_filter))
        if current_hash and current_hash.status=='processing':
            current_hash.queue_ai=False
            current_hash.status='cancelled'
            current_hash.error='Каталог отменён; активное хеширование завершится без постановки AI-задачи'
            current_media=db.get(MediaFile,current_hash.file_id)
            if current_media and current_media.status!='completed':
                current_media.status='cancelled';current_media.stage='cancelled';current_media.progress=0
    db.commit()
    # Cancelling a queued catalog must not steal the active worker scope from
    # a different catalog that is currently being processed.
    return {'ok':True,'action':action,'catalog_id':catalog_id,'cancelled_ai':cancelled_ai,
            'cancelled_hash':cancelled_hash,'current_file_finishes':bool(
                (processor.current or {}).get('catalog_id')==catalog_id or
                (hash_worker.current or {}).get('catalog_id')==catalog_id
            ),'message':'Ожидающие задачи каталога отменены. Уже выполняющийся файл завершится безопасно.'}


@router.post('/processing/{action}')
def processing(action:str):
    if action=='start':
        processing_scope.set_active_catalog_id(None)
        processor.resume()
        hash_worker.resume()
        hash_worker.wake()
    elif action=='pause':
        # Pause is reversible; both workers retain their current durable tasks.
        processor.pause()
        hash_worker.pause()
    elif action=='resume':
        hash_worker.resume()
        hash_worker.wake()
        processor.resume()
    elif action=='stop':
        # Stop cancels the current AI request and stops hashing at its next 4 MB chunk.
        # Both tasks are persisted for an explicit later resume.
        processor.stop()
        hash_worker.stop()
    else:
        raise HTTPException(400,'Неизвестное действие')
    return {"running":processor.running or hash_worker.status().get("running") or hash_worker.current is not None,
            "paused":processor.paused and hash_worker.paused,
            "ai_paused":processor.paused,"hash_paused":hash_worker.paused,
            "stop_requested":processor.stop_requested,"current":processor.current,
            "hash_current":hash_worker.current}

def _ollama_model_key(name: str) -> str:
    """Backward-compatible helper shared with the Ollama service normalizer."""
    return normalize_ollama_model_name(name)


def _ollama_has_model(models: list[dict], requested: str) -> bool:
    return any(
        ollama_model_matches(item.get('name') or item.get('model') or '', requested)
        for item in models if isinstance(item, dict)
    )


def _ollama_matching_model(models: list[dict], requested: str) -> str:
    for item in models:
        if not isinstance(item, dict):
            continue
        name = str(item.get('name') or item.get('model') or '').strip()
        if name and ollama_model_matches(name, requested):
            return name
    return requested


@router.get('/models')
async def models():
    service=OllamaService()
    try:
        installed=await service.models()
        return {"models":installed,"connected":True,"source":getattr(service,'models_source','/api/tags'),
                "warning":getattr(service,'models_warning',''),"url":service.base}
    except Exception as exc:
        friendly = ollama_error_message(exc)
        logger.exception("Ollama model discovery failed: base_url=%s error=%s",service.base,friendly)
        return {"models":[],"connected":False,"error":friendly,"source":"/api/tags","url":service.base}


@router.get('/models/running')
async def running_models():
    try:
        models=await OllamaService().running_models()
        return {"models":models,"connected":True}
    except Exception as exc:
        friendly=ollama_error_message(exc)
        logger.exception("Ollama running-model query failed: error=%s",friendly)
        return {"models":[],"connected":False,"error":friendly}


@router.post('/models/pull')
async def pull_model(payload:dict):
    from app.services.realtime import hub

    name=str(payload.get('name','')).strip()
    if not re.fullmatch(r'[A-Za-z0-9._:/-]{1,120}',name):
        raise HTTPException(400,'Некорректное имя модели')

    service=OllamaService()
    latest={'status':'starting','completed':0,'total':0,'model':name}
    last_publish=0.0

    await hub.publish({'type':'model.pull.progress',**latest})

    async def on_progress(event:dict):
        nonlocal last_publish
        latest.update({
            key:event[key] for key in ('status','completed','total','digest')
            if key in event
        })
        now=time.monotonic()
        terminal=latest.get('status')=='success'
        if terminal or now-last_publish>=1.5:
            await hub.publish({'type':'model.pull.progress',**latest})
            last_publish=now

    try:
        result=await service.pull(name,on_progress=on_progress)
        installed_name=result.get('installed_name') or name
        final_status=result.get('status') or 'success'
        latest.update({
            'status':final_status,
            'installed_name':installed_name,
            'completed':latest.get('total') or latest.get('completed',0),
        })
        await hub.publish({'type':'model.pull.completed',**latest})
        return {
            'ok':True,
            'name':name,
            'installed_name':installed_name,
            'status':final_status,
            'already_installed':bool(result.get('already_installed')),
        }
    except Exception as exc:
        friendly_error=ollama_error_message(exc)
        logger.exception(
            'Ollama model pull failed: model=%s base_url=%s error=%s',
            name,service.base,friendly_error,
        )
        latest.update({'status':'error','error':friendly_error})
        await hub.publish({'type':'model.pull.failed',**latest})
        raise HTTPException(502,f'Не удалось скачать модель {name}: {friendly_error}') from exc


@router.post('/models/unload')
async def unload_model(payload:dict):
    name=str(payload.get('name','')).strip()
    try: return await OllamaService().unload(name)
    except Exception as exc: raise HTTPException(502,f'Не удалось выгрузить модель: {exc}')

@router.get('/model-config')
def get_model_config():
    pending = pending_config_snapshot()
    result = public_config(overrides=pending)
    result['analysis_config_guard'] = runtime_guard_status((processor.current or {}).get('stage'))
    return result


def _sync_generated_semantic_group_fill(enabled: bool) -> None:
    """Apply the global auto-fill switch to AI-created groups; per-group edits remain authoritative afterwards."""
    with SessionLocal() as db:
        groups = db.scalars(select(Group).where(Group.kind == 'semantic', Group.is_auto_generated.is_(True))).all()
        for group in groups:
            group.auto_enabled = bool(enabled)
        db.commit()


@router.post('/model-config')
def set_model_config(payload:dict, request:Request, actor:User=Depends(require_admin), db:Session=Depends(get_db)):
    pending_before = pending_config_snapshot()
    previous_auto_fill = bool(pending_before.get('auto_fill_groups', settings.auto_fill_groups))
    previous_siglip_runtime = (
        bool(settings.enable_siglip),
        str(settings.siglip_model),
        str(settings.siglip_device),
        str(settings.compute_device_mode),
    )
    bool_keys={"enable_ocr","enable_face_detection","auto_grouping","monitor_folders","auto_discover_folders","auto_ai_analysis","auto_create_groups","auto_fill_groups","auto_classify_adult","adult_shield_enabled","adult_password_required","low_resource_mode","full_scan_include_removable","enable_scene_detection","enable_perceptual_hash","enable_nudenet","enable_siglip","pause_heavy_on_pressure","enable_ollama_nsfw_review","nsfw_ollama_full_check","enable_reverse_geocoding","vision_thinking","assistant_thinking","grouping_thinking","block_analysis_on_stage_errors"}
    int_ranges={"vision_image_size":(256,2048),"video_frame_interval":(1,120),"video_max_frames":(1,120),"discovery_throttle_ms":(0,2000),"resource_cpu_limit":(40,99),"resource_memory_limit":(50,99),"resource_gpu_free_mb":(256,12000),"nsfw_score_threshold":(0,100),"adult_unlock_minutes":(1,1440)}
    float_ranges={"adult_classification_threshold":(0.5,0.999),"monitor_debounce_seconds":(0.5,30.0),"scene_detection_threshold":(5.0,80.0),"scene_min_seconds":(0.2,30.0),"nudenet_threshold":(0.5,0.99)}
    string_keys={"vision_model","text_model","chat_model","embedding_model","whisper_model","siglip_model","siglip_device","compute_device_mode","ocr_profile","ollama_keep_alive","adult_visibility_mode","adult_unlock_mode","adult_settings_auth_mode"}
    owner_only={'auto_classify_adult','adult_classification_threshold','adult_shield_enabled','adult_password_required','adult_visibility_mode','adult_unlock_mode','adult_unlock_minutes','adult_settings_auth_mode','enable_nudenet','nudenet_threshold','nsfw_score_threshold','enable_ollama_nsfw_review','nsfw_ollama_full_check','enable_reverse_geocoding'}

    # Validate against the user's desired state (runtime + already queued edits),
    # not only the currently active runtime settings.
    desired = dict(pending_before)
    updates = {}
    for key,value in payload.items():
        if key not in POLICY_KEYS|MODEL_KEYS or key=='workload_preset':
            continue
        if key in owner_only and actor.role!='owner':
            raise HTTPException(403,'Настройки приватности 18+ доступны только владельцу.')
        if key=='adult_password_required' and bool(value) and not settings.adult_vault_password_hash:
            raise HTTPException(409,'Сначала установи пароль хранилища 18+ в разделе защиты.')
        if key in bool_keys:
            normalized = bool(value)
        elif key in int_ranges:
            low,high=int_ranges[key]
            normalized=max(low,min(high,int(value)))
        elif key in float_ranges:
            low,high=float_ranges[key]
            normalized=max(low,min(high,float(value)))
        elif key in string_keys and isinstance(value,str) and value.strip():
            normalized=value.strip()[:160]
            if key=='compute_device_mode' and normalized not in {'auto','cpu','gpu','balanced'}:
                raise HTTPException(400,'Неизвестный режим вычислений.')
            if key=='ocr_profile' and normalized not in {'auto','fast','balanced','maximum'}:
                raise HTTPException(400,'Неизвестный профиль OCR.')
            if key=='ollama_keep_alive' and normalized not in {'0','10s','15s','30s','1m','2m','5m','15m'}:
                raise HTTPException(400,'Неизвестный интервал удержания модели Ollama.')
            if key=='adult_visibility_mode' and normalized not in {'show','hidden_only','hide_everywhere'}:
                raise HTTPException(400,'Неизвестный режим отображения 18+.')
            if key=='adult_unlock_mode' and normalized not in {'session','per_media'}:
                raise HTTPException(400,'Неизвестный режим разблокировки 18+.')
            if key=='adult_settings_auth_mode' and normalized not in {'pin','owner_password'}:
                raise HTTPException(400,'Неизвестный способ подтверждения настроек 18+.')
            if key=='adult_settings_auth_mode' and normalized=='pin' and not getattr(settings,'adult_pin_hash',''):
                raise HTTPException(409,'Сначала установи PIN 18+.')
            if key=='adult_unlock_mode' and normalized=='per_media' and not (getattr(settings,'adult_pin_hash','') or settings.adult_vault_password_hash):
                raise HTTPException(409,'Для режима «каждое медиа отдельно» сначала установи PIN 18+ или пароль хранилища.')
        else:
            continue
        desired[key] = normalized
        updates[key] = normalized

    # Legacy UI compatibility: automatic group filling remains the source of truth.
    if 'auto_fill_groups' in updates or 'auto_grouping' in updates:
        alias = bool(desired.get('auto_fill_groups', settings.auto_fill_groups))
        updates['auto_grouping'] = alias
        desired['auto_grouping'] = alias

    adult_setting_keys = {
        'adult_shield_enabled','adult_password_required','adult_visibility_mode',
        'adult_unlock_mode','adult_unlock_minutes','adult_settings_auth_mode',
        'auto_classify_adult','adult_classification_threshold','nsfw_score_threshold',
        'enable_nudenet','nudenet_threshold','enable_ollama_nsfw_review','nsfw_ollama_full_check',
    }
    if actor.role == 'owner' and adult_setting_keys.intersection(updates):
        sid = _current_session(request)
        verified = bool(sid and db.scalar(select(AdultSettingsUnlock.id).where(
            AdultSettingsUnlock.session_id == sid,
            AdultSettingsUnlock.user_id == actor.id,
            AdultSettingsUnlock.expires_at > datetime.utcnow(),
        )))
        if not verified:
            raise HTTPException(428, 'Подтверди PIN 18+ или пароль владельца перед изменением настроек защиты.')

    try:
        stage8_active = bool(face_worker.status().get('stage8_active'))
    except Exception:
        stage8_active = False
    analysis_busy = bool(processor.running or (processor.task and not processor.task.done()) or stage8_active)
    deferred_keys = {key for key in updates if analysis_busy and key in ANALYSIS_RUNTIME_KEYS}
    pending = stage_runtime_config_changes(updates, deferred_keys)

    # Persist the desired state immediately, while runtime workers continue using
    # their stable settings until the safe checkpoint publishes the staged diff.
    save_config(overrides=pending)
    if "enable_face_detection" in updates:
        from app.services.face_recognition_settings import save_face_recognition_settings
        save_face_recognition_settings({"enabled": bool(pending.get("enable_face_detection", settings.enable_face_detection))})
    current_siglip_runtime = (
        bool(settings.enable_siglip),
        str(settings.siglip_model),
        str(settings.siglip_device),
        str(settings.compute_device_mode),
    )
    if current_siglip_runtime != previous_siglip_runtime:
        try:
            from app.services.siglip import siglip_encoder
            siglip_encoder.unload()
        except Exception:
            logger.warning("Could not refresh SigLIP resources after settings change", exc_info=True)
    effective_auto_fill = bool(pending.get('auto_fill_groups', settings.auto_fill_groups))
    if previous_auto_fill != effective_auto_fill and 'auto_fill_groups' not in pending:
        _sync_generated_semantic_group_fill(effective_auto_fill)
    watcher.refresh()
    if settings.auto_ai_analysis:
        processor.start()
    _publish_settings_updated(updates.keys(), source='model_config')
    result = public_config(overrides=pending)
    result['analysis_config_guard'] = runtime_guard_status((processor.current or {}).get('stage'))
    return result


@router.post('/workload-preset', dependencies=[Depends(require_admin)])
def set_workload_preset(payload:dict):
    name=str(payload.get('name') or '')
    if name not in PRESETS:
        raise HTTPException(400,f'Неизвестный пресет: {name}')
    pending_before = pending_config_snapshot()
    previous_auto_fill = bool(pending_before.get('auto_fill_groups', settings.auto_fill_groups))
    previous_siglip_runtime = (
        bool(settings.enable_siglip),
        str(settings.siglip_model),
        str(settings.siglip_device),
        str(settings.compute_device_mode),
    )
    updates = {'workload_preset': name, **PRESETS[name]}
    if 'auto_fill_groups' in updates:
        updates['auto_grouping'] = bool(updates['auto_fill_groups'])
    try:
        stage8_active = bool(face_worker.status().get('stage8_active'))
    except Exception:
        stage8_active = False
    analysis_busy = bool(processor.running or (processor.task and not processor.task.done()) or stage8_active)
    deferred_keys = {key for key in updates if analysis_busy and key in ANALYSIS_RUNTIME_KEYS}
    pending = stage_runtime_config_changes(updates, deferred_keys)
    save_config(overrides=pending)
    if "enable_face_detection" in updates:
        from app.services.face_recognition_settings import save_face_recognition_settings
        save_face_recognition_settings({"enabled": bool(pending.get("enable_face_detection", settings.enable_face_detection))})
    current_siglip_runtime = (
        bool(settings.enable_siglip),
        str(settings.siglip_model),
        str(settings.siglip_device),
        str(settings.compute_device_mode),
    )
    if current_siglip_runtime != previous_siglip_runtime:
        try:
            from app.services.siglip import siglip_encoder
            siglip_encoder.unload()
        except Exception:
            logger.warning("Could not refresh SigLIP resources after workload preset change", exc_info=True)
    effective_auto_fill = bool(pending.get('auto_fill_groups', settings.auto_fill_groups))
    if previous_auto_fill != effective_auto_fill and 'auto_fill_groups' not in pending:
        _sync_generated_semantic_group_fill(effective_auto_fill)
    watcher.refresh()
    if settings.auto_ai_analysis:
        processor.start()
    _publish_settings_updated(updates.keys(), source='workload_preset')
    result = public_config(overrides=pending)
    result['analysis_config_guard'] = runtime_guard_status((processor.current or {}).get('stage'))
    return result


@router.get('/adult/status')
def adult_status(request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    sid=_current_session(request)
    unlocked=bool(sid and db.scalar(select(AdultUnlock.id).where(AdultUnlock.user_id==actor.id,AdultUnlock.session_id==sid,AdultUnlock.expires_at>datetime.utcnow())))
    return {"can_view_adult":bool(actor.role=='owner' or actor.can_view_adult),"shield_enabled":bool(settings.adult_shield_enabled),
            "unlocked":unlocked or not (settings.adult_shield_enabled or settings.adult_password_required or getattr(settings,"adult_pin_hash","")),"password_required":bool(settings.adult_password_required),
            "password_set":bool(settings.adult_vault_password_hash),"pin_set":bool(getattr(settings,"adult_pin_hash","")),
            "unlock_mode":str(getattr(settings,"adult_unlock_mode","session") or "session"),
            "unlock_minutes":max(1,min(1440,int(getattr(settings,"adult_unlock_minutes",20) or 20))),
            "visibility_mode":str(getattr(settings,"adult_visibility_mode","show") or "show"),
            "settings_auth_mode":str(getattr(settings,"adult_settings_auth_mode","owner_password") or "owner_password"),
            "settings_verified":bool(sid and db.scalar(select(AdultSettingsUnlock.id).where(
                AdultSettingsUnlock.session_id==sid,AdultSettingsUnlock.user_id==actor.id,
                AdultSettingsUnlock.expires_at>datetime.utcnow()))),
            "classification_enabled":bool(settings.auto_classify_adult),
            "classification_threshold":float(settings.adult_classification_threshold)}


@router.post('/adult/unlock')
def adult_unlock(payload:dict,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    if actor.role!='owner' and not actor.can_view_adult:
        raise HTTPException(403,'Для этого аккаунта владелец не разрешил просмотр 18+ материалов.')
    if str(getattr(settings,"adult_unlock_mode","session") or "session") == "per_media":
        raise HTTPException(400,"В режиме «каждое медиа отдельно» открой конкретную плашку 18+.")
    if settings.adult_password_required or getattr(settings,"adult_pin_hash",""):
        stored = getattr(settings,"adult_pin_hash","") or settings.adult_vault_password_hash
        supplied = str(payload.get('pin') or payload.get('password') or '')
        _verify_unlock_password(db, f'adult:{actor.id}', stored, supplied, 'Неверный PIN или пароль хранилища 18+.')
    sid=_current_session(request)
    if not sid: raise HTTPException(401,'Не удалось определить текущую сессию.')
    from datetime import timedelta
    item=db.scalar(select(AdultUnlock).where(AdultUnlock.session_id==sid))
    expires=datetime.utcnow()+timedelta(minutes=max(1,min(1440,int(getattr(settings,"adult_unlock_minutes",20) or 20))))
    if item: item.user_id=actor.id; item.expires_at=expires
    else: db.add(AdultUnlock(user_id=actor.id,session_id=sid,expires_at=expires))
    db.commit()
    _publish_adult_access_changed(actor, True)
    return {"ok":True,"unlocked":True,"expires_at":expires.isoformat(),"message":f"Защита 18+ временно снята для этой сессии на {max(1,min(1440,int(getattr(settings,'adult_unlock_minutes',20) or 20)))} мин."}


@router.post('/adult/media/{file_id}/unlock')
def adult_media_unlock(file_id:int,payload:dict,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    """Unlock one adult item in per-media mode; original bytes remain server-protected."""
    if actor.role!='owner' and not actor.can_view_adult:
        raise HTTPException(403,'Для этого аккаунта нет разрешения на просмотр 18+.')
    media=db.get(MediaFile,file_id)
    if not media or media.is_missing:
        raise HTTPException(404,'Медиа не найдено.')
    sid=_current_session(request)
    if not sid:
        raise HTTPException(401,'Не удалось определить текущую сессию.')
    stored=getattr(settings,"adult_pin_hash","") or settings.adult_vault_password_hash
    supplied=str(payload.get("pin") or payload.get("password") or "")
    _verify_unlock_password(db,f'adult-media:{actor.id}:{file_id}',stored,supplied,'Неверный PIN или пароль владельца.')
    from datetime import timedelta
    expires=datetime.utcnow()+timedelta(days=30)
    item=db.scalar(select(AdultMediaUnlock).where(AdultMediaUnlock.media_id==file_id,AdultMediaUnlock.session_id==sid))
    if item:
        item.user_id=actor.id;item.expires_at=expires
    else:
        db.add(AdultMediaUnlock(media_id=file_id,user_id=actor.id,session_id=sid,expires_at=expires))
    db.commit()
    return {"ok":True,"media_id":file_id,"expires_at":expires.isoformat()}


@router.post('/adult/lock')
def adult_lock(request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    sid=_current_session(request)
    if sid:
        db.query(AdultUnlock).filter(AdultUnlock.user_id==actor.id,AdultUnlock.session_id==sid).delete(synchronize_session=False)
        db.query(GroupUnlock).filter(GroupUnlock.user_id==actor.id,GroupUnlock.session_id==sid).delete(synchronize_session=False)
        db.query(AdultMediaUnlock).filter(AdultMediaUnlock.user_id==actor.id,AdultMediaUnlock.session_id==sid).delete(synchronize_session=False)
        db.commit()
    _publish_adult_access_changed(actor, False)
    return {"ok":True,"locked":True}


@router.post('/adult/password', dependencies=[Depends(require_admin)])
def set_adult_password(payload:dict,request:Request,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    if actor.role!='owner': raise HTTPException(403,'Установить главный пароль 18+ может только владелец.')
    sid=_current_session(request)
    verified=bool(sid and db.scalar(select(AdultSettingsUnlock.id).where(
        AdultSettingsUnlock.session_id==sid,AdultSettingsUnlock.user_id==actor.id,
        AdultSettingsUnlock.expires_at>datetime.utcnow())))
    if not verified: raise HTTPException(428,'Сначала подтверди изменение настроек PIN-кодом или паролем владельца.')
    password=str(payload.get('password') or '')
    if len(password)<12 or len(password)>256: raise HTTPException(400,'Пароль должен содержать от 12 до 256 символов.')
    settings.adult_vault_password_hash=password_hasher.hash(password)
    settings.adult_password_required=True
    db.query(AdultUnlock).delete(synchronize_session=False)
    db.query(AdultMediaUnlock).delete(synchronize_session=False)
    db.query(AdultSettingsUnlock).delete(synchronize_session=False)
    db.commit()
    save_config()
    return {"ok":True,"password_set":True,"password_required":True}


@router.post('/adult/settings/verify')
def verify_adult_settings(payload:dict,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    if actor.role!='owner':
        raise HTTPException(403,'Настройки защиты 18+ доступны только владельцу.')
    sid=_current_session(request)
    if not sid:
        raise HTTPException(401,'Не удалось определить текущую сессию.')
    supplied=str(payload.get("credential") or "")
    mode=str(getattr(settings,"adult_settings_auth_mode","owner_password") or "owner_password")
    try:
        if mode=="pin":
            stored=getattr(settings,"adult_pin_hash","")
            if not stored:
                raise HTTPException(409,'PIN 18+ ещё не установлен.')
            password_hasher.verify(stored,supplied)
        else:
            password_hasher.verify(actor.password_hash,supplied)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(401,'Неверный PIN или пароль владельца.')
    from datetime import timedelta
    item=db.scalar(select(AdultSettingsUnlock).where(AdultSettingsUnlock.session_id==sid))
    expires=datetime.utcnow()+timedelta(minutes=10)
    if item:
        item.user_id=actor.id;item.expires_at=expires
    else:
        db.add(AdultSettingsUnlock(session_id=sid,user_id=actor.id,expires_at=expires))
    db.commit()
    return {"ok":True,"verified":True,"expires_at":expires.isoformat()}


@router.post('/adult/pin', dependencies=[Depends(require_admin)])
def set_adult_pin(payload:dict,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    if actor.role!='owner':
        raise HTTPException(403,'Настроить PIN 18+ может только владелец.')
    current=str(payload.get("owner_password") or "")
    try:
        password_hasher.verify(actor.password_hash,current)
    except Exception:
        raise HTTPException(401,'Неверный пароль аккаунта владельца.')
    pin=str(payload.get("pin") or "")
    if not pin.isdigit() or not 4 <= len(pin) <= 12:
        raise HTTPException(400,'PIN должен содержать от 4 до 12 цифр.')
    settings.adult_pin_hash=password_hasher.hash(pin)
    db.query(AdultUnlock).delete(synchronize_session=False)
    db.query(AdultMediaUnlock).delete(synchronize_session=False)
    db.query(AdultSettingsUnlock).delete(synchronize_session=False)
    db.commit()
    save_config()
    return {"ok":True,"pin_set":True}


@router.delete('/adult/password', dependencies=[Depends(require_admin)])
def clear_adult_password(request:Request,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    if actor.role!='owner': raise HTTPException(403,'Снять главный пароль 18+ может только владелец.')
    sid=_current_session(request)
    verified=bool(sid and db.scalar(select(AdultSettingsUnlock.id).where(
        AdultSettingsUnlock.session_id==sid,AdultSettingsUnlock.user_id==actor.id,
        AdultSettingsUnlock.expires_at>datetime.utcnow())))
    if not verified: raise HTTPException(428,'Сначала подтверди изменение настроек PIN-кодом или паролем владельца.')
    settings.adult_vault_password_hash=''
    settings.adult_password_required=False
    db.query(AdultUnlock).delete(synchronize_session=False)
    db.query(AdultMediaUnlock).delete(synchronize_session=False)
    db.query(AdultSettingsUnlock).delete(synchronize_session=False)
    db.commit()
    save_config()
    return {"ok":True,"password_set":False,"password_required":False}


@router.get('/discovery/status')
def discovery_status():
    return discovery.status()


@router.post('/discovery/start', dependencies=[Depends(require_admin)])
def start_discovery(payload:dict|None=None):
    roots=(payload or {}).get('roots')
    try: return discovery.start(roots if isinstance(roots,list) and roots else None)
    except (RuntimeError,ValueError) as exc: raise HTTPException(400,str(exc))


@router.post('/discovery/pause', dependencies=[Depends(require_admin)])
def pause_discovery(): return discovery.pause()


@router.post('/discovery/resume', dependencies=[Depends(require_admin)])
def resume_discovery(): return discovery.resume()


@router.post('/discovery/stop', dependencies=[Depends(require_admin)])
def stop_discovery(): return discovery.stop()


@router.post('/analysis/queue-pending', dependencies=[Depends(require_admin)])
def queue_pending_analysis(db:Session=Depends(get_db)):
    rows=db.scalars(select(MediaFile).where(MediaFile.is_missing.is_(False),MediaFile.status.in_(['pending','error']))).all()
    queued=0
    hashing=0
    for media in rows:
        active=db.scalar(select(Job.id).where(Job.file_id==media.id,Job.status.in_(['queued','processing'])).limit(1))
        if active: continue
        if not media.sha256:
            hash_worker.enqueue(db, media, queue_ai=True)
            media.status='pending'; media.stage='hashing'; media.progress=0; media.error=''
            hashing+=1
        else:
            db.add(Job(file_id=media.id,status='queued',stage='queued'))
            media.status='queued'; media.stage='queued'; media.progress=0; media.error=''; media.analysis_fingerprint=''
            queued+=1
    db.commit()
    if queued: processor.start()
    if hashing: hash_worker.wake()
    return {"queued":queued,"hashing":hashing,"message":f"AI: {queued}; сначала хеширование: {hashing}"}

@router.get('/graph')
def graph(actor:User=Depends(require_user),db:Session=Depends(get_db)):
    # Keep the compatibility endpoint lightweight. The interactive page uses
    # /graph/hierarchy and fetches only the branch the user expands.
    store=processor.graph.overview()
    media_count=int(db.scalar(select(func.count(MediaFile.id)).where(
        MediaFile.status=='completed',
        MediaFile.is_missing.is_(False),
        MediaFile.is_adult.is_(False),
        MediaFile.is_hidden.is_(False),
    )) or 0)
    return {
        "available":store.get("available",False),
        "hierarchical":True,
        "endpoint":"/api/graph/hierarchy",
        "nodes":[],
        "edges":[],
        "media_nodes":media_count,
        "ai_groups":store.get("ai_cluster_nodes",0),
        "truncated":False,
    }


@router.get('/search/visual')
async def visual_search(q:str=Query(min_length=2),request:Request=None,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    async def fallback(reason: str):
        logger.warning("SigLIP visual search unavailable; using local hybrid search: %s", reason)
        return await search(q=q, request=request, actor=actor, db=db)

    if not settings.enable_siglip:
        reason = "SigLIP отключён в настройках."
    else:
        reason = ""
        try:
            from app.services.siglip import siglip_encoder
            vector=await asyncio.to_thread(siglip_encoder.text_vector,q.strip())
            points=processor.vectors.search_visual(vector,limit=100)
            ids=[int(p.id) for p in points if str(p.id).isdigit()]
            if not ids:
                return {'items':[],'query':q,'visual_enabled':True,'visual_fallback':False,'count':0,'scores':{}}
            rows=db.scalars(select(MediaFile).where(MediaFile.id.in_(ids),MediaFile.is_missing.is_(False))).all()
            scores={int(p.id):float(getattr(p,'score',0) or 0) for p in points}
            session_id=_current_session(request)
            visible=[row for row in rows if media_adult_state(db,row,actor,session_id)!='forbidden']
            visible.sort(key=lambda row:scores.get(row.id,0),reverse=True)
            return {'items':[media_dict(row,media_adult_state(db,row,actor,session_id)) for row in visible[:100]],
                    'query':q,'visual_enabled':True,'visual_fallback':False,'count':len(visible),
                    'scores':{str(row.id):round(scores.get(row.id,0),4) for row in visible[:100]}}
        except Exception as exc:
            reason = str(exc) or type(exc).__name__

    try:
        result = await fallback(reason)
        items = result.get('items', []) if isinstance(result, dict) else []
        return {
            'items': items,
            'query': q,
            'visual_enabled': False,
            'visual_fallback': True,
            'fallback_mode': 'hybrid_text_vector',
            'fallback_reason': reason[:500],
            'message': 'SigLIP недоступен. Показаны результаты обычного текстового и векторного поиска.',
            'count': len(items),
            'semantic_enabled': bool(result.get('semantic_enabled', False)) if isinstance(result, dict) else False,
            'fts_enabled': bool(result.get('fts_enabled', False)) if isinstance(result, dict) else False,
        }
    except Exception as fallback_exc:
        logger.exception("Both SigLIP and hybrid fallback failed for visual query %r", q)
        raise HTTPException(
            503,
            'SigLIP недоступен, а резервный поиск не смог выполнить запрос: '
            + (str(fallback_exc) or type(fallback_exc).__name__)[:500],
        ) from fallback_exc


@router.get('/search')
async def search(q:str=Query(min_length=2),kind:str='all',year:int|None=None,group_id:int|None=None,
                 request:Request=None,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    search_config = load_database_settings()
    search_mode = search_config["search_mode"]
    source_weights = search_config["weights"]
    score_threshold = float(search_config["score_threshold"])
    term=q.strip()
    if len(term)<2:
        raise HTTPException(400,'Запрос должен содержать минимум два символа')
    folded=term.casefold()
    stmt=select(MediaFile).where(MediaFile.is_missing.is_(False),MediaFile.is_hidden.is_(False))
    inferred_video=any(token in folded for token in ('видео','видеозапись','ролик'))
    if kind in ('image','video'):
        stmt=stmt.where(MediaFile.media_type==kind)
    elif inferred_video:
        stmt=stmt.where(MediaFile.media_type=='video')
    if year:
        stmt=stmt.where(func.strftime('%Y',func.coalesce(MediaFile.taken_at,func.datetime(MediaFile.mtime,'unixepoch'),MediaFile.created_at))==str(year))
    if group_id:
        stmt=stmt.where(MediaFile.id.in_(select(GroupFile.file_id).where(GroupFile.group_id==group_id)))

    # Resolve entities against the user's own library, not a hard-coded dictionary.
    people=db.scalars(select(FaceProfile).where(FaceProfile.name!='')).all()
    matched_people=[p for p in people if re.search(r'(?<![\w])'+re.escape(p.name.casefold())+r'(?![\w])',folded)]
    group_rows=db.scalars(select(Group)).all()
    matched_groups=[g for g in group_rows if g.name and g.name.casefold() in folded]
    catalogs=db.scalars(select(Catalog).where(Catalog.enabled.is_(True))).all()
    matched_catalogs=[c for c in catalogs if c.name and c.name.casefold() in folded]
    known_locations=set()
    for column in (MediaFile.location_country,MediaFile.location_region,MediaFile.location_city,MediaFile.location_label):
        try:
            known_locations.update(str(value[0]).strip() for value in db.query(column).filter(column!='').distinct().all() if value[0])
        except Exception:
            pass
    def _russian_stem(token:str)->str:
        token=token.casefold().replace('ё','е')
        for suffix in ('иями','ями','ами','его','ого','ему','ому','ыми','ими','иях','ьям',
                       'ая','яя','ое','ее','ый','ий','ой','ые','ие','ых','их','ую','юю',
                       'ам','ям','ах','ях','ом','ем','ей','ю','а','я','ы','и','е','й'):
            if len(token)>len(suffix)+2 and token.endswith(suffix):
                return token[:-len(suffix)]
        return token
    query_stems={_russian_stem(token) for token in re.findall(r'[^\W_]+',folded,flags=re.UNICODE)}
    matched_locations=[
        value for value in known_locations
        if value.casefold() in folded or
        set(_russian_stem(token) for token in re.findall(r'[^\W_]+',value.casefold(),flags=re.UNICODE)).issubset(query_stems)
    ]

    entity_terms=(
        [p.name for p in matched_people]+[g.name for g in matched_groups]+
        [c.name for c in matched_catalogs]+matched_locations
        if search_mode != "wide" else []
    )
    entity_stems=set()
    for entity in entity_terms:
        entity_stems.update(
            _russian_stem(token)
            for token in re.findall(r'[^\W_]+',str(entity).casefold(),flags=re.UNICODE)
        )
        term=re.sub(re.escape(entity),' ',term,flags=re.IGNORECASE)
    # Remove inflected variants of recognized entity words as well as exact spellings.
    term=' '.join(
        word for word in term.split()
        if _russian_stem(re.sub(r'[^\w-]','',word)) not in entity_stems
    )
    core=term
    if inferred_video:
        core=re.sub(r'\b(видео|видеозапись|ролик)\b',' ',core,flags=re.IGNORECASE)
    core=re.sub(r'\b(где|который|которая|которые|был|была|были|есть|находился|находилась|на|в|во|из|про|о|об|что|то|и|а|где|говорилось|сказали|говорил|говорила|видно|покажи|найди|мне)\b',' ',core,flags=re.IGNORECASE)
    core=' '.join(re.sub(r'[^\w\s-]',' ',core,flags=re.UNICODE).split())
    if len(core)<2:
        core=q.strip()
    core_pattern=f'%{core}%'
    if matched_people and search_mode != "wide":
        profile_ids=[p.id for p in matched_people]
        person_media=select(FaceRegion.file_id).where(FaceRegion.profile_id.in_(profile_ids))
        stmt=stmt.where(MediaFile.id.in_(person_media))
    if matched_groups and search_mode != "wide":
        ids=[g.id for g in matched_groups]
        stmt=stmt.where(MediaFile.id.in_(select(GroupFile.file_id).where(GroupFile.group_id.in_(ids))))
    if matched_catalogs and search_mode != "wide":
        folder_filters=[]
        for catalog in matched_catalogs:
            root=str(catalog.path or '').rstrip('/\\')
            if root:
                folder_filters.extend([MediaFile.path==root,MediaFile.path.like(root+os.sep+'%'),MediaFile.path.like(root+'/%')])
        if folder_filters:
            stmt=stmt.where(or_(*folder_filters))
    if matched_locations and search_mode != "wide":
        location_filters=[]
        for value in matched_locations:
            pattern=f'%{value}%'
            location_filters.extend([
                MediaFile.location_country.ilike(pattern),MediaFile.location_region.ilike(pattern),
                MediaFile.location_city.ilike(pattern),MediaFile.location_label.ilike(pattern),
            ])
        stmt=stmt.where(or_(*location_filters))

    direct_filter=or_(
        MediaFile.name.ilike(core_pattern),MediaFile.path.ilike(core_pattern),
        MediaFile.description.ilike(core_pattern),MediaFile.transcript.ilike(core_pattern),
        MediaFile.ocr_text.ilike(core_pattern),MediaFile.tags.ilike(core_pattern),
    )
    lexical=db.scalars(stmt.where(direct_filter).limit(250)).unique().all()

    # Timestamped transcript matching yields a precise seek target for the player.
    tokens=re.findall(r'[^\W_]+',core.casefold(),flags=re.UNICODE)[:10]
    segment_rows=[]
    if tokens:
        segment_predicates=[TranscriptSegment.text.ilike(f'%{token}%') for token in tokens if len(token)>1]
        if segment_predicates:
            try:
                segment_rows=db.scalars(
                    select(TranscriptSegment).where(
                        TranscriptSegment.media_id.in_(select(MediaFile.id).where(stmt.whereclause)),
                        or_(*segment_predicates)
                    ).order_by(TranscriptSegment.start_seconds).limit(600)
                ).all()
            except Exception:
                segment_rows=[]

    fts_rows_by_source={"name_path":[],"ocr":[],"transcript":[],"vision":[]}
    if tokens:
        try:
            # FTS5 column filters keep the source weights independent instead of
            # giving every hit from OCR, speech and vision the same fixed score.
            fts_columns={
                "name_path":("name","path"),
                "ocr":("ocr_text",),
                "transcript":("transcript",),
                "vision":("description",),
            }
            for source, columns in fts_columns.items():
                source_query=" OR ".join(
                    f'{column} : "'+token.replace('"','""')+'"'
                    for column in columns for token in tokens
                )
                rows=db.execute(
                    sql_text("SELECT rowid, bm25(media_search_fts) FROM media_search_fts "
                             "WHERE media_search_fts MATCH :query ORDER BY bm25(media_search_fts) LIMIT 250"),
                    {"query":source_query}
                ).all()
                fts_rows_by_source[source]=[int(row[0]) for row in rows]
        except Exception:
            fts_rows_by_source={"name_path":[],"ocr":[],"transcript":[],"vision":[]}

    # Strict mode keeps exact database/text filters only. Wide mode expands the
    # semantic candidate pool; hybrid uses the balanced default candidate count.
    vector_filter=None
    try:
        # Apply the same explicit and entity filters before approximate-nearest-neighbour
        # search, so Qdrant does not return large numbers of candidates that SQLite drops.
        from qdrant_client.models import Filter, FieldCondition, MatchValue, MatchAny
        must_conditions=[]
        selected_type=kind if kind in ("image","video") else ("video" if inferred_video else None)
        if selected_type:
            must_conditions.append(FieldCondition(key="media_type",match=MatchValue(value=selected_type)))
        if year:
            must_conditions.append(FieldCondition(key="year",match=MatchValue(value=int(year))))
        if group_id:
            must_conditions.append(FieldCondition(key="groups[].id",match=MatchValue(value=str(group_id))))
        if search_mode != "wide":
            if matched_people:
                must_conditions.append(FieldCondition(
                    key="people[].id",match=MatchAny(any=[str(person.id) for person in matched_people])
                ))
            if matched_groups:
                must_conditions.append(FieldCondition(
                    key="groups[].id",match=MatchAny(any=[str(group.id) for group in matched_groups])
                ))
            # Catalog matching is path-prefix based in SQLite and can include
            # nested roots; do not narrow ANN candidates by an exact catalog label.
        location_conditions=[]
        if search_mode != "wide" and matched_locations and len(matched_locations) <= 100:
            # Avoid silently narrowing results if the archive has many distinct
            # location labels; SQLite retains the authoritative complete filter.
            location_values=matched_locations
            location_conditions=[
                FieldCondition(key=field,match=MatchAny(any=location_values))
                for field in ("country","region","city","location_label")
            ]
        if location_conditions:
            # Nested should filter makes one location match mandatory while
            # preserving OR semantics across country/region/city/label fields.
            must_conditions.append(Filter(should=location_conditions))
        if must_conditions:
            vector_filter=Filter(must=must_conditions)
    except Exception:
        # Keep semantic search available if an optional Qdrant filter cannot be built
        # (for example, when a library is connected to an older remote server).
        vector_filter=None

    async def _retrieve_text_vectors():
        vector = await OllamaService().embed(core[:4000])
        vector_limit = 240 if search_mode == "wide" else 100
        points = await asyncio.to_thread(
            processor.vectors.search,
            vector,
            vector_limit,
            query_filter=vector_filter,
        )
        return {
            int(point.id): float(getattr(point, "score", 0) or 0)
            for point in points
            if str(point.id).isdigit()
            and float(getattr(point, "score", 0) or 0) >= score_threshold
        }

    async def _retrieve_visual_vectors():
        if not settings.enable_siglip:
            return {}, "", False
        from app.services.siglip import siglip_encoder
        from app.services.resource_scheduler import scheduler

        def _encode_visual_query():
            with scheduler.inference_lock():
                return siglip_encoder.text_vector(core[:512])

        vector = await asyncio.to_thread(_encode_visual_query)
        points = await asyncio.to_thread(
            processor.vectors.search_visual,
            vector,
            limit=240,
            query_filter=vector_filter,
        )
        scores = {
            int(point.id): float(getattr(point, "score", 0) or 0)
            for point in points
            if str(point.id).isdigit()
        }
        return scores, "", True

    # Run both embedding towers concurrently. A failure in either optional
    # index is isolated and does not suppress lexical or the other vector source.
    vector_scores = {}
    visual_scores = {}
    visual_error = ""
    visual_enabled = False
    if search_mode != "strict":
        text_result, visual_result = await asyncio.gather(
            _retrieve_text_vectors(),
            _retrieve_visual_vectors(),
            return_exceptions=True,
        )
        if isinstance(text_result, BaseException):
            logger.warning("Text semantic search failed for %r: %s", q, text_result)
        else:
            vector_scores = text_result
        if isinstance(visual_result, BaseException):
            visual_error = f"{type(visual_result).__name__}: {visual_result}"
            logger.warning("SigLIP visual search failed for %r: %s", q, visual_error)
        else:
            visual_scores, visual_error, visual_enabled = visual_result

    # Reciprocal-rank fusion: exact SQLite/FTS, Whisper segments and both vector spaces vote.
    score_map={}
    def add_ranked(rows,weight=1.0):
        for index,item in enumerate(rows):
            item_id=int(item if isinstance(item,(int,str)) else item.id)
            score_map[item_id]=score_map.get(item_id,0.0)+weight/(60.0+index+1)
    lexical_ranked=sorted(
        [item for item in lexical if
         core.casefold() in (item.name or '').casefold() or core.casefold() in (item.path or '').casefold()],
        key=lambda f:(
            0 if core.casefold() in (f.name or '').casefold() else 1
        )
    )
    add_ranked(lexical_ranked,1.3)
    add_ranked(fts_rows_by_source["name_path"],1.3)
    # Rank independent FTS columns and LIKE fallbacks with the same source
    # weights so the sliders materially change the relative contribution.
    ocr_rows=db.scalars(stmt.where(MediaFile.ocr_text.ilike(core_pattern)).limit(250)).unique().all()
    vision_rows=db.scalars(stmt.where(or_(
        MediaFile.description.ilike(core_pattern), MediaFile.tags.ilike(core_pattern)
    )).limit(250)).unique().all()
    add_ranked(fts_rows_by_source["ocr"],source_weights["ocr"])
    add_ranked([item.id for item in ocr_rows],source_weights["ocr"])
    add_ranked(fts_rows_by_source["transcript"],source_weights["whisper"])
    best_segments={}
    for segment in segment_rows:
        current=best_segments.get(segment.media_id)
        if current is None or segment.start_seconds<current.start_seconds:
            best_segments[segment.media_id]=segment
    add_ranked(list(best_segments.keys()),source_weights["whisper"])
    add_ranked(fts_rows_by_source["vision"],source_weights["vision"])
    add_ranked([item.id for item in vision_rows],source_weights["vision"] * 0.6)
    add_ranked(sorted(vector_scores,key=vector_scores.get,reverse=True),source_weights["vision"])
    add_ranked(sorted(visual_scores,key=visual_scores.get,reverse=True),1.25)
    graph_entity_ids=[]
    if search_mode != "strict":
        graph_entity_ids=processor.graph.search_media_by_entities(
            person_ids=[str(person.id) for person in matched_people],
            group_ids=[str(group.id) for group in matched_groups if group.kind=='semantic'],
            location_names=matched_locations,
            folder_names=[catalog.name for catalog in matched_catalogs],
            limit=500 if search_mode == "hybrid" else 1000,
        )
        add_ranked(graph_entity_ids,source_weights["graph"])

    found={f.id:f for f in lexical}
    candidate_ids=set(score_map)
    if vector_scores:
        candidate_ids.update(vector_scores)
    if visual_scores:
        candidate_ids.update(visual_scores)
    if candidate_ids:
        candidate_order = sorted(
            candidate_ids,
            key=lambda item: (
                -score_map.get(item, 0.0),
                -visual_scores.get(item, 0.0),
                -vector_scores.get(item, 0.0),
                item,
            ),
        )
        rows=db.scalars(stmt.where(MediaFile.id.in_(candidate_order[:1000]))).unique().all()
        found.update({f.id:f for f in rows})
    seed_ids=list(found.keys())[:40]
    graph_ids=(processor.graph.related_media(seed_ids,limit=240 if search_mode == "wide" else 120)
               if seed_ids and search_mode != "strict" else [])
    graph_ids=[item_id for item_id in graph_ids if item_id not in found]
    if graph_ids:
        graph_rows=db.scalars(stmt.where(MediaFile.id.in_(graph_ids))).unique().all()
        found.update({f.id:f for f in graph_rows})
        add_ranked(graph_ids,source_weights["graph"] * 0.5)
    # Legacy media imported before timestamped segment storage is still seekable.
    from types import SimpleNamespace
    for media_item in found.values():
        if media_item.id in best_segments or not media_item.transcript:
            continue
        try:
            from app.services.multimodal import parse_transcript_segments
            legacy_segments=parse_transcript_segments(media_item.id,media_item.transcript)
        except Exception:
            legacy_segments=[]
        matched=[
            item for item in legacy_segments
            if any(token in item["text"].casefold() for token in tokens if len(token)>1)
        ]
        if matched:
            earliest=min(matched,key=lambda item:item["start_seconds"])
            best_segments[media_item.id]=SimpleNamespace(**earliest)
            score_map[media_item.id]=score_map.get(media_item.id,0.0)+0.012

    session_id=_current_session(request)
    states={f.id:media_adult_state(db,f,actor,session_id) for f in found.values()}
    visible=[f for f in found.values() if states[f.id]!='forbidden']
    graph_set=set(graph_ids)
    visible.sort(key=lambda f:(
        -score_map.get(f.id,0.0),
        -visual_scores.get(f.id,0.0),
        -vector_scores.get(f.id,0.0),
        -(f.taken_at.timestamp()/1e12 if f.taken_at else 0)
    ))
    payload=[]
    for media_item in visible[:100]:
        state=states[media_item.id]
        row=media_dict(media_item,state)
        if state=='safe':
            row['graph_related']=media_item.id in graph_set
            row['semantic_score']=round(vector_scores.get(media_item.id,0.0),4)
            row['visual_score']=round(visual_scores.get(media_item.id,0.0),4)
            segment=best_segments.get(media_item.id)
            if segment:
                row['seek_to']=float(segment.start_seconds)
                row['matched_transcript']={
                    'start_seconds':float(segment.start_seconds),
                    'end_seconds':float(segment.end_seconds),
                    'speaker':segment.speaker,
                    'text':segment.text,
                }
            row['hybrid_score']=round(score_map.get(media_item.id,0.0),6)
        payload.append(row)
    return {
        "items":payload,"query":q,"query_core":core,
        "semantic_enabled":bool(vector_scores),"fts_enabled":_fts_has_results(fts_rows_by_source),
        "visual_enabled":visual_enabled,"visual_count":len(visual_scores),
        "visual_error":visual_error,
        "lexical_count":len(lexical),"vector_count":len(vector_scores),
        "graph_count":len(graph_ids),"transcript_count":len(best_segments),
        "search_tuning":{"mode":search_mode,"score_threshold":score_threshold,"weights":source_weights},
        "detected_filters":{
            "media_type":"video" if inferred_video else kind,
            "people":[p.name for p in matched_people],
            "groups":[g.name for g in matched_groups],
            "folders":[c.name for c in matched_catalogs],
            "locations":matched_locations,
        }
    }


@router.post('/search/by-file')
async def search_by_file(
    file:UploadFile=File(...),
    analyze_visual_ai:bool=Form(True),
    analyze_audio_ai:bool=Form(True),
    use_siglip:bool=Form(True),
    use_phash:bool=Form(False),
    sensitivity:int=Form(55),
    limit:int=Form(30),
    request:Request=None,
    actor:User=Depends(require_user),
    db:Session=Depends(get_db),
):
    """Search the private media archive from a temporary photo, video or audio sample."""
    from app.services.file_similarity import (
        sha256_file,
        normalized_vector,
        visual_vector_from_point,
        hamming_threshold_from_sensitivity,
        visual_threshold_from_sensitivity,
    )

    sensitivity=max(0,min(100,int(sensitivity)))
    limit=max(1,min(100,int(limit)))
    filename=Path(str(file.filename or "sample")).name
    extension=Path(filename).suffix.lower()
    if extension not in set(IMAGE)|set(VIDEO)|set(AUDIO):
        raise HTTPException(415,'Поддерживаются только файлы фото, видео и аудио из списка форматов медиатеки.')
    media_type='image' if extension in IMAGE else 'video' if extension in VIDEO else 'audio'
    max_upload_bytes=max(1,min(int(settings.max_file_size_mb or 512),1024))*1024*1024
    hash_threshold=hamming_threshold_from_sensitivity(sensitivity)
    visual_threshold=visual_threshold_from_sensitivity(sensitivity)
    warnings=[]
    if use_siglip and media_type in ('image','video') and not settings.enable_siglip:
        warnings.append('SigLIP выключен в Настройки → Модули; визуальный поиск по эмбеддингу пропущен.')
    if use_phash and media_type=='audio':
        warnings.append('pHash применим к фото/кадрам видео; для аудио этот сигнал не используется.')
    analysis={
        'filename':filename,
        'media_type':media_type,
        'description':'',
        'scene':'',
        'mood':'',
        'tags':[],
        'objects':[],
        'ocr_text':'',
        'transcript':'',
        'audio_vibe':'',
        'frames_analyzed':0,
    }
    candidate_map:dict[int,dict[str,Any]]={}

    def add_signal(media_id:int, signal:str, score:float, label:str, weight:float):
        try:
            identifier=int(media_id)
            value=max(0.0,min(1.0,float(score)))
        except (TypeError,ValueError,OverflowError):
            return
        if identifier<=0:
            return
        current=candidate_map.setdefault(identifier,{'signals':{},'weights':{},'labels':[]})
        current['signals'][signal]=max(float(current['signals'].get(signal,0.0)),value)
        current['weights'][signal]=float(weight)
        if label not in current['labels']:
            current['labels'].append(label)

    with tempfile.TemporaryDirectory(prefix='graphsieve-file-search-') as temporary:
        temp_root=Path(temporary)
        source_path=temp_root/('sample'+extension)
        bytes_written=0
        try:
            with source_path.open('wb') as target:
                while True:
                    chunk=await file.read(1024*1024)
                    if not chunk:
                        break
                    bytes_written+=len(chunk)
                    if bytes_written>max_upload_bytes:
                        raise HTTPException(413,f'Файл превышает лимит поиска {max_upload_bytes//(1024*1024)} МБ.')
                    target.write(chunk)
        finally:
            await file.close()
        if bytes_written<=0:
            raise HTTPException(400,'Загруженный файл пуст.')

        source_digest=await asyncio.to_thread(sha256_file,source_path)
        exact_rows=db.scalars(
            select(MediaFile).where(
                MediaFile.sha256==source_digest,
                MediaFile.is_missing.is_(False),
                MediaFile.is_hidden.is_(False),
            ).limit(100)
        ).all()
        for item in exact_rows:
            add_signal(item.id,'sha256',1.0,'Точная копия · SHA-256',1.0)

        image_paths=[]
        duration=0.0
        if media_type=='image':
            image_paths=[str(source_path)]
            analysis['frames_analyzed']=1
        elif media_type in ('video','audio'):
            try:
                from app.services.metadata import extract_metadata
                metadata=await asyncio.to_thread(extract_metadata,str(source_path),None)
                duration=float((metadata or {}).get('duration') or 0.0)
            except Exception as exc:
                warnings.append('Не удалось прочитать длительность медиа: '+str(exc)[:240])
            if media_type=='video':
                frame_dir=temp_root/'keyframes'
                try:
                    frames=await asyncio.to_thread(
                        scene_frames,
                        str(source_path),
                        str(frame_dir),
                        interval_seconds=max(1,int(duration/4) if duration else 3),
                        max_frames=5,
                        min_scene_seconds=0.5,
                        use_scenes=bool(settings.enable_scene_detection),
                        duration_seconds=duration,
                    )
                    image_paths=[str(frame_path) for frame_path,_stamp in frames[:5]]
                    analysis['frames_analyzed']=len(image_paths)
                except Exception as exc:
                    warnings.append('Не удалось извлечь ключевые кадры: '+str(exc)[:240])

        sample_hashes=[]
        if use_phash and image_paths:
            try:
                from app.services.advanced_media import perceptual_hash
                # A photo uses its EXIF-normalized original; a video contributes
                # up to five representative frames without importing them.
                hash_paths=image_paths[:5]
                for image_path in hash_paths:
                    value=await asyncio.to_thread(perceptual_hash,image_path)
                    if value:
                        sample_hashes.append(value)
                if not sample_hashes:
                    warnings.append('pHash/dHash не рассчитались для образца.')
            except Exception as exc:
                warnings.append('pHash/dHash недоступен: '+str(exc)[:240])

            if sample_hashes:
                library_rows=db.execute(
                    select(MediaFile.id,MediaFile.perceptual_hash)
                    .where(
                        MediaFile.media_type=='image',
                        MediaFile.is_missing.is_(False),
                        MediaFile.is_hidden.is_(False),
                        MediaFile.perceptual_hash.is_not(None),
                    )
                    .limit(500000)
                ).all()
                from app.services.similarity import perceptual_hash_distances
                for candidate_id,candidate_hash in library_rows:
                    best_distance=None
                    for sample_hash in sample_hashes:
                        _p_distance,_d_distance,distance=perceptual_hash_distances(sample_hash,candidate_hash)
                        if distance is not None and (best_distance is None or distance<best_distance):
                            best_distance=distance
                    if best_distance is not None and best_distance<=hash_threshold:
                        hash_score=max(0.0,1.0-(best_distance/64.0))
                        label='pHash копия' if best_distance<=6 else 'Похоже по pHash/dHash'
                        add_signal(candidate_id,'phash',hash_score,label,0.42)

        visual_scores={}
        if use_siglip and media_type in ('image','video') and image_paths and settings.enable_siglip:
            try:
                from app.services.siglip import siglip_encoder
                from app.services.resource_scheduler import scheduler
                def encode_visual_sample():
                    vectors=[]
                    with scheduler.inference_lock():
                        for image_path in image_paths[:5]:
                            vectors.append(normalized_vector(siglip_encoder.image_vector(image_path)))
                    vectors=[value for value in vectors if value is not None]
                    if not vectors:
                        return None
                    import numpy as np
                    average=np.mean(np.stack(vectors),axis=0)
                    norm=float(np.linalg.norm(average))
                    return (average/norm).astype(np.float32).tolist() if norm>1e-12 else None
                sample_vector=await asyncio.to_thread(encode_visual_sample)
                if sample_vector:
                    from qdrant_client.models import Filter,FieldCondition,MatchAny
                    points=await asyncio.to_thread(
                        processor.vectors.search_visual,
                        sample_vector,
                        limit=250,
                        query_filter=Filter(must=[
                            FieldCondition(key='media_type',match=MatchAny(any=['image','video']))
                        ]),
                    )
                    for point in points:
                        if not str(getattr(point,'id','')).isdigit():
                            continue
                        score=max(0.0,min(1.0,float(getattr(point,'score',0) or 0)))
                        visual_scores[int(point.id)]=score
                        if score>=visual_threshold:
                            add_signal(point.id,'siglip',score,'Похоже визуально · SigLIP',0.48)
            except Exception as exc:
                warnings.append('SigLIP недоступен: '+str(exc)[:300])

        if analyze_visual_ai and image_paths and media_type in ('image','video'):
            descriptions=[]
            scenes=[]
            moods=[]
            objects=[]
            tags=[]
            visible_text=[]
            for index,image_path in enumerate(image_paths[:5]):
                try:
                    result=await processor.ai.describe_image(
                        image_path,
                        context=f'Загруженный образец {filename}. Ключевой кадр {index+1} из {min(5,len(image_paths))}.',
                        file_name=filename,
                        is_final=index==min(4,len(image_paths)-1),
                    )
                    if isinstance(result,dict):
                        if result.get('description'):
                            descriptions.append(str(result['description']))
                        if result.get('scene'):
                            scenes.append(str(result['scene']))
                        if result.get('mood'):
                            moods.append(str(result['mood']))
                        objects.extend(result.get('objects') or [])
                        tags.extend(result.get('tags') or [])
                        if result.get('visible_text'):
                            visible_text.append(str(result['visible_text']))
                except Exception as exc:
                    warnings.append(f'Vision кадр {index+1}: {str(exc)[:220]}')
            analysis['description']=' '.join(dict.fromkeys(descriptions))[:8000]
            analysis['scene']='; '.join(dict.fromkeys(scenes))[:1800]
            analysis['mood']='; '.join(dict.fromkeys(moods))[:1800]
            analysis['objects']=list(dict.fromkeys(str(value) for value in objects if str(value).strip()))[:30]
            analysis['tags']=list(dict.fromkeys(str(value) for value in tags if str(value).strip()))[:40]
            analysis['ocr_text']='\n'.join(dict.fromkeys(visible_text))[:8000]
            # Run the local OCR engine as an additional evidence source. Vision's
            # visible_text remains available when the OCR module is not installed.
            if settings.enable_ocr:
                try:
                    from app.services.analysis import extract_ocr_detailed
                    ocr_parts=[]
                    for image_path in image_paths[:5]:
                        try:
                            text_value,status,_message=await asyncio.to_thread(extract_ocr_detailed,image_path)
                            if status not in {'error','unavailable'} and text_value:
                                ocr_parts.append(str(text_value))
                        except Exception:
                            continue
                    if ocr_parts:
                        analysis['ocr_text']='\n'.join(dict.fromkeys([analysis['ocr_text'],*ocr_parts]))[:10000]
                except Exception as exc:
                    warnings.append('OCR недоступен: '+str(exc)[:220])

        if analyze_audio_ai and media_type in ('video','audio'):
            try:
                if not processor._whisper_is_enabled():
                    warnings.append('Whisper отключён или не установлен; транскрипция пропущена.')
                analysis['transcript']=await processor._transcribe(str(source_path))
            except Exception as exc:
                warnings.append('Whisper: '+str(exc)[:300])
            finally:
                # The catalog pipeline and upload search share one Whisper engine;
                # always release its potentially large CUDA context after this request.
                try:
                    await processor._release_whisper_model_safely()
                except Exception:
                    logger.debug('Could not release Whisper after uploaded-file search',exc_info=True)
            try:
                from app.services.audio_analysis import analyze_audio
                audio_features=await asyncio.to_thread(analyze_audio,str(source_path),duration)
                analysis['audio_vibe']='; '.join(str(value) for value in (
                    audio_features.get('audio_type'),audio_features.get('mood'),
                    ', '.join(audio_features.get('tags') or []),
                ) if value)
            except Exception as exc:
                warnings.append('Акустический анализ: '+str(exc)[:220])
            transcript_context=str(analysis.get('transcript') or '')[:8000]
            if transcript_context or analysis['audio_vibe']:
                try:
                    prompt=(
                        'Проанализируй текст транскрипции и акустические признаки аудиофайла для поиска в личном архиве. '
                        'Верни 2-4 короткие фразы на русском: тема, настроение/вайб, характер звучания, ключевые слова. '
                        'Не выдумывай слова, которых нет в транскрипции. Think Mode выключен.\\n\\n'
                        + 'Транскрипция:\\n'+transcript_context
                        + '\\nАкустические признаки:\\n'+analysis['audio_vibe']
                    )
                    analysis['audio_vibe']=await processor.ai.generate(
                        prompt,
                        model=settings.text_model,
                        thinking_role='vision',
                        thinking_override=False,
                        options={'temperature':0.2,'num_ctx':2048,'num_predict':180},
                    )
                except Exception as exc:
                    warnings.append('Ollama-анализ аудио: '+str(exc)[:220])

        semantic_text=' '.join(value for value in (
            analysis.get('description',''),
            analysis.get('scene',''),
            analysis.get('mood',''),
            ' '.join(analysis.get('objects') or []),
            ' '.join(analysis.get('tags') or []),
            analysis.get('ocr_text',''),
        ) if value).strip()
        audio_text=' '.join(value for value in (
            analysis.get('transcript',''),
            analysis.get('audio_vibe',''),
        ) if value).strip()
        text_search_threshold=max(0.25,float(load_database_settings().get('score_threshold',0.35))*0.75)

        try:
            from qdrant_client.models import Filter,FieldCondition,MatchAny
            semantic_filter=Filter(must=[
                FieldCondition(key='media_type',match=MatchAny(any=['image','video','audio']))
            ])
            audio_filter=Filter(must=[
                FieldCondition(key='media_type',match=MatchAny(any=['video','audio']))
            ])
        except Exception:
            semantic_filter=None
            audio_filter=None

        semantic_enabled=False
        if semantic_text and analyze_visual_ai:
            try:
                semantic_vector=await processor.ai.embed(semantic_text[:12000])
                semantic_points=await asyncio.to_thread(
                    processor.vectors.search,semantic_vector,limit=250,query_filter=semantic_filter
                )
                semantic_enabled=True
                for point in semantic_points:
                    if str(getattr(point,'id','')).isdigit():
                        score=max(0.0,min(1.0,float(getattr(point,'score',0) or 0)))
                        if score>=text_search_threshold:
                            add_signal(point.id,'semantic',score,'Похожий вайб и сюжет · AI',0.38)
            except Exception as exc:
                warnings.append('Смысловой embedding недоступен: '+str(exc)[:260])

        audio_search_enabled=False
        if audio_text and analyze_audio_ai:
            try:
                audio_vector=await processor.ai.embed(audio_text[:12000])
                audio_points=await asyncio.to_thread(
                    processor.vectors.search,audio_vector,limit=250,query_filter=audio_filter
                )
                audio_search_enabled=True
                for point in audio_points:
                    if str(getattr(point,'id','')).isdigit():
                        score=max(0.0,min(1.0,float(getattr(point,'score',0) or 0)))
                        if score>=text_search_threshold:
                            add_signal(point.id,'audio',score,'Похожая тема / речь · Whisper + AI',0.34)
            except Exception as exc:
                warnings.append('Аудио-embedding недоступен: '+str(exc)[:260])

        ids=list(candidate_map)
        rows_by_id={}
        for offset in range(0,len(ids),400):
            chunk=ids[offset:offset+400]
            rows=db.scalars(
                select(MediaFile).where(
                    MediaFile.id.in_(chunk),
                    MediaFile.is_missing.is_(False),
                    MediaFile.is_hidden.is_(False),
                )
            ).all()
            rows_by_id.update({int(item.id):item for item in rows})

        ranked=[]
        for identifier,details in candidate_map.items():
            media_item=rows_by_id.get(identifier)
            if not media_item:
                continue
            signals=details['signals']
            weights=details['weights']
            denominator=sum(weights.values())
            if not denominator:
                continue
            similarity=1.0 if 'sha256' in signals else sum(float(signals[key])*float(weights[key]) for key in signals)/denominator
            ranked.append((identifier,similarity,details))
        ranked.sort(key=lambda item:(-item[1],-float(item[2]['signals'].get('siglip',0)),item[0]))

        session_id=_current_session(request)
        matches=[]
        for identifier,score,details in ranked:
            media_item=rows_by_id.get(identifier)
            if not media_item:
                continue
            state=media_adult_state(db,media_item,actor,session_id)
            if state=='forbidden':
                continue
            matches.append({
                'similarity':round(float(score),4),
                'similarity_percent':round(float(score)*100),
                'badges':details['labels'],
                'signals':{key:round(float(value),4) for key,value in details['signals'].items()},
                'media':media_dict(media_item,state),
            })
            if len(matches)>=limit:
                break

        enabled_modes={
            'visual_ai':bool(analyze_visual_ai and image_paths),
            'audio_ai':bool(analyze_audio_ai and media_type in ('video','audio')),
            'siglip':bool(use_siglip and media_type in ('image','video') and settings.enable_siglip),
            'phash':bool(use_phash and bool(sample_hashes)),
            'sha256':True,
        }
        return {
            'filename':filename,
            'media_type':media_type,
            'bytes':bytes_written,
            'matches':matches,
            'count':len(matches),
            'candidate_count':len(candidate_map),
            'analysis':analysis,
            'enabled_modes':enabled_modes,
            'thresholds':{
                'phash_hamming':hash_threshold,
                'siglip_cosine':visual_threshold,
                'semantic_cosine':round(text_search_threshold,3),
            },
            'warnings':warnings,
            'temporary_file':True,
            'temporary_file_persisted':False,
        }

@router.get('/calendar')
def calendar(year:int,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    rows=db.scalars(select(MediaFile).where(MediaFile.is_missing.is_(False))).all()
    counts={}; samples={}
    for f in rows:
        # Legacy imports may predate EXIF extraction. Keep the original taken_at untouched;
        # use filesystem mtime, then database import time, only as a timeline fallback.
        effective_date=f.taken_at
        if effective_date is None and f.mtime:
            try: effective_date=datetime.fromtimestamp(float(f.mtime))
            except (TypeError, ValueError, OSError): effective_date=None
        if effective_date is None: effective_date=f.created_at
        state=media_adult_state(db,f,actor,_current_session(request))
        # Locked adult items retain their calendar position but never provide thumbnails.
        if effective_date and effective_date.year==year and not f.is_hidden and state in {'safe','locked'}:
            key=effective_date.strftime('%Y-%m-%d'); counts[key]=counts.get(key,0)+1
            if state=='safe' and key not in samples and f.thumbnail: samples[key]=f'/api/thumbs/{Path(f.thumbnail).name}'
    return {"year":year,"days":counts,"samples":samples,"total":sum(counts.values())}

@router.get('/events')
def events(request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    result=[]
    for event in db.scalars(select(Event).order_by(Event.date_start.desc()).limit(1000)).all():
        links=db.scalars(select(MediaEvent).where(MediaEvent.event_id==event.id)).all()
        visible_count=0
        for link in links:
            media=db.get(MediaFile,link.file_id)
            if media and not media.is_missing and media_adult_state(db,media,actor,_current_session(request))=='safe': visible_count+=1
        if visible_count:
            result.append({"id":event.id,"name":event.name,"date_start":event.date_start.isoformat() if event.date_start else None,"date_end":event.date_end.isoformat() if event.date_end else None,
                "description":event.description,"source":event.source,"count":visible_count})
    return result

@router.get('/places')
def places(request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    rows=db.scalars(select(MediaFile).where(MediaFile.gps_lat.is_not(None),MediaFile.gps_lon.is_not(None),MediaFile.is_missing.is_(False)).limit(2000)).all()
    visible=[f for f in rows if media_adult_state(db,f,actor,_current_session(request))=='safe']
    return {"items":[{"id":f.id,"name":f.name,"lat":f.gps_lat,"lon":f.gps_lon,"taken_at":f.taken_at.isoformat() if f.taken_at else None,"thumbnail_url":f'/api/thumbs/{Path(f.thumbnail).name}' if f.thumbnail else None} for f in visible]}

@router.get('/places/map')
def places_map(
    request:Request,
    north:float=Query(85.05112878,ge=-85.05112878,le=85.05112878),
    south:float=Query(-85.05112878,ge=-85.05112878,le=85.05112878),
    east:float=Query(180,ge=-180,le=180),
    west:float=Query(-180,ge=-180,le=180),
    zoom:int=Query(2,ge=0,le=19),
    media_type:str=Query('all'),
    actor:User=Depends(require_user),
    db:Session=Depends(get_db),
):
    """Viewport-bounded, privacy-filtered photo clusters for the OSM map."""
    if south>north:
        raise HTTPException(400,'Некорректные границы карты: south больше north.')
    if media_type not in {'all','image','video'}:
        raise HTTPException(400,'Недопустимый тип медиа для карты.')
    precision=0 if zoom<=3 else 1 if zoom<=6 else 2 if zoom<=9 else 3 if zoom<=12 else 4 if zoom<=15 else 5
    scale_label=('Регион / край' if zoom<=3 else 'Область' if zoom<=6 else
                 'Город / район' if zoom<=9 else 'Район / квартал' if zoom<=12 else
                 'Отдельные места' if zoom<=15 else 'Точные точки')
    # The map intentionally includes only non-protected media. This SQL
    # pre-filter avoids an N+1 privacy lookup for every pin and prevents even
    # cluster counts from leaking the existence of locked/hidden assets.
    adult_patterns=('%18+%','%18 plus%','%nsfw%','%adult%','%xxx%','%эротик%','%порно%','%для взрослых%')
    group_marker=or_(Group.is_adult.is_(True), *[
        expr for pattern in adult_patterns for expr in (
            Group.name.ilike(pattern),Group.description.ilike(pattern),
            Group.rules.ilike(pattern),Group.auto_created_from.ilike(pattern)
        )
    ])
    protected_ids=select(GroupFile.file_id).join(Group,GroupFile.group_id==Group.id).where(group_marker)
    path_marker=or_(*[MediaFile.path.ilike(pattern) for pattern in adult_patterns])
    # Select only map fields; descriptions/transcripts can be large and are
    # not needed to draw a marker or its preview.
    stmt=select(
        MediaFile.id,MediaFile.name,MediaFile.gps_lat,MediaFile.gps_lon,
        MediaFile.media_type,MediaFile.taken_at,MediaFile.thumbnail,
    ).where(
        MediaFile.gps_lat.is_not(None),MediaFile.gps_lon.is_not(None),
        MediaFile.gps_lat>=south,MediaFile.gps_lat<=north,
        MediaFile.is_missing.is_(False),MediaFile.is_hidden.is_(False),
        MediaFile.is_adult.is_(False),MediaFile.adult_classification!='suspected',
        ~MediaFile.id.in_(protected_ids),
        or_(MediaFile.adult_source=='reviewed',~path_marker),
    )
    if west<=east:
        stmt=stmt.where(MediaFile.gps_lon>=west,MediaFile.gps_lon<=east)
    else:
        stmt=stmt.where(or_(MediaFile.gps_lon>=west,MediaFile.gps_lon<=east))
    if media_type in {'image','video'}:
        stmt=stmt.where(MediaFile.media_type==media_type)
    stmt=stmt.order_by(MediaFile.id.desc())

    groups={}
    scanned=0
    visible_total=0
    scan_limit=30000
    batch_size=750
    offset=0
    while scanned<scan_limit:
        batch=db.execute(stmt.offset(offset).limit(min(batch_size,scan_limit-scanned))).all()
        if not batch:
            break
        offset+=len(batch)
        scanned+=len(batch)
        for media in batch:
            lat=float(media.gps_lat)
            lon=float(media.gps_lon)
            key=(round(lat,precision),round(lon,precision))
            group=groups.get(key)
            if group is None:
                group={
                    'key':f'{key[0]:.{precision}f}:{key[1]:.{precision}f}',
                    'count':0,'lat_sum':0.0,'lon_sum':0.0,
                    'south':lat,'north':lat,'west':lon,'east':lon,
                    'samples':[],
                }
                groups[key]=group
            group['count']+=1
            group['lat_sum']+=lat
            group['lon_sum']+=lon
            group['south']=min(group['south'],lat)
            group['north']=max(group['north'],lat)
            group['west']=min(group['west'],lon)
            group['east']=max(group['east'],lon)
            visible_total+=1
            if len(group['samples'])<6:
                group['samples'].append({
                    'id':media.id,'name':media.name,
                    'media_type':media.media_type,
                    'taken_at':media.taken_at.isoformat() if media.taken_at else None,
                    'lat':lat,'lon':lon,
                    'thumbnail_url':f'/api/thumbs/{Path(media.thumbnail).name}' if media.thumbnail else f'/api/media/{media.id}/preview',
                    'content_url':f'/api/media/{media.id}/content',
                })
        if len(batch)<batch_size:
            break

    items=[]
    for group in groups.values():
        count=group['count']
        items.append({
            'key':group['key'],'count':count,
            'lat':group['lat_sum']/count,'lon':group['lon_sum']/count,
            'bounds':[group['south'],group['west'],group['north'],group['east']],
            'thumbnail_url':group['samples'][0]['thumbnail_url'] if group['samples'] else None,
            'samples':group['samples'],
            'label':scale_label,
        })
    truncated=scanned>=scan_limit
    return {
        'items':items,
        'visible_total':visible_total,
        'cluster_count':len(items),
        'precision':precision,
        'scale_label':scale_label,
        'truncated':truncated,
        'scan_limit':scan_limit,
    }


@router.get('/faces/models')
def faces_models_status(actor:User=Depends(require_user)):
    return face_models_status()


@router.post('/faces/models/verify')
def faces_models_verify(actor:User=Depends(require_admin)):
    """Force an on-disk SHA-256 verification without downloading or initializing PyTorch."""
    return face_models_status(force_verify=True)


@router.post('/faces/models/download')
async def faces_models_download(actor:User=Depends(require_admin)):
    from app.services.realtime import hub
    def progress(state):
        hub.publish_threadsafe({"type":"faces.models.progress","models":state})
    try:
        paths=await asyncio.to_thread(ensure_face_models,progress,True)
        return {"ok":True,"ready":True,"models":face_models_status(),"directory":str(next(iter(paths.values())).parent)}
    except Exception as exc:
        raise HTTPException(502,f"Не удалось загрузить YuNet/AdaFace: {exc}")


@router.get('/faces')
def faces(request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    profiles=db.scalars(select(FaceProfile).order_by(FaceProfile.id)).all()
    grouped={}
    session_id=_current_session(request)
    face_thumb_root=resolve_data_path(settings.data_dir).resolve()
    stmt=select(FaceRegion,MediaFile).join(MediaFile,MediaFile.id==FaceRegion.file_id).where(
        FaceRegion.status=="clustered",
        FaceRegion.profile_id.is_not(None),
        MediaFile.is_missing.is_(False),
        MediaFile.is_hidden.is_(False),
    ).order_by(FaceRegion.id.desc())
    for region,media in db.execute(stmt).yield_per(500):
        if media_adult_state(db,media,actor,session_id)!="safe":
            continue
        profile_id=int(region.profile_id)
        item=grouped.setdefault(profile_id,{
            "face_count":0,"media_ids":set(),"photo_ids":set(),"video_ids":set(),
            "frame_ids":set(),
            "avatar":None,"avatar_rank":-1.0,
            "avatar_url":None,"avatar_fallback_rank":-1.0,
        })
        item["face_count"]+=1
        item["media_ids"].add(media.id)
        if media.media_type=="video": item["video_ids"].add(media.id)
        else: item["photo_ids"].add(media.id)
        item["frame_ids"].add(face_observation_key(media.id, region.frame_time))
        area=max(1,int(region.width or 0)*int(region.height or 0))
        sharpness=float(getattr(region,"sharpness",0.0) or 0.0)
        rank=min(sharpness,1000.0)/1000.0*0.55+float(region.score or 0)*0.35+min(area,2000000)/2000000*0.10
        thumbnail_valid=False
        if region.thumbnail_path:
            try:
                thumbnail_path=(face_thumb_root/Path(region.thumbnail_path)).resolve()
                thumbnail_path.relative_to(face_thumb_root)
                thumbnail_valid=thumbnail_path.is_file() and thumbnail_path.stat().st_size>128
            except (OSError,ValueError):
                thumbnail_valid=False
        if thumbnail_valid and rank>item["avatar_rank"]:
            item["avatar_rank"]=rank
            item["avatar"]=region.id
            item["avatar_url"]=None
        elif not item["avatar"] and rank>item["avatar_fallback_rank"]:
            # Older databases may reference a deleted/empty crop. Never render a
            # broken <img>; show the original media preview until it is rebuilt.
            item["avatar_fallback_rank"]=rank
            item["avatar_url"]=f"/api/media/{media.id}/preview"

    people=[]
    singles=[]
    for profile in profiles:
        counts=grouped.get(profile.id)
        if not counts or not counts["media_ids"]:
            continue
        card={
            "id":profile.id,
            "name":profile.name,
            "manual_name":bool(profile.manual_name),
            "is_single":len(counts["frame_ids"])==1,
            "is_single_passerby":len(counts["frame_ids"])==1,
            "face_count":counts["face_count"],
            "media_count":len(counts["media_ids"]),
            "photo_count":len(counts["photo_ids"]),
            "video_count":len(counts["video_ids"]),
            "thumbnail_url":(
                f"/api/faces/regions/{counts['avatar']}/thumbnail"
                if counts["avatar"] else counts["avatar_url"]
            ),
        }
        (singles if card["is_single"] else people).append(card)

    sort_key=lambda item:(item["name"].casefold(),item["id"])
    people.sort(key=sort_key)
    singles.sort(key=sort_key)

    # Poor-quality detections are retained for transparent review, but are
    # never represented as a person profile or included in identity clustering.
    poor_quality = []
    poor_rows = db.execute(
        select(FaceRegion, MediaFile)
        .join(MediaFile, MediaFile.id == FaceRegion.file_id)
        .where(
            FaceRegion.status == "poor_quality",
            MediaFile.is_missing.is_(False),
            MediaFile.is_hidden.is_(False),
        )
        .order_by(FaceRegion.id.desc())
        .limit(500)
    ).all()
    for region, media in poor_rows:
        if media_adult_state(db, media, actor, session_id) != "safe":
            continue
        thumbnail_url = None
        if region.thumbnail_path:
            try:
                thumbnail_path = (face_thumb_root / Path(region.thumbnail_path)).resolve()
                thumbnail_path.relative_to(face_thumb_root)
                if thumbnail_path.is_file() and thumbnail_path.stat().st_size > 128:
                    thumbnail_url = f"/api/faces/regions/{region.id}/thumbnail"
            except (OSError, ValueError):
                thumbnail_url = None
        poor_quality.append({
            "id": int(region.id),
            "file_id": int(media.id),
            "name": str(media.name or ""),
            "media_type": str(media.media_type or "image"),
            "taken_at": media.taken_at.isoformat() if media.taken_at else None,
            "frame_time": region.frame_time,
            "score": float(region.score or 0.0),
            "width": int(region.width or 0),
            "height": int(region.height or 0),
            "sharpness": float(region.sharpness or 0.0),
            "thumbnail_url": thumbnail_url or f"/api/media/{media.id}/preview",
            "reason": str(region.error or ""),
        })
    worker_status = face_worker.status()
    stage8_state = str(worker_status.get("stage8_state") or "pending")
    stage8_messages = {
        "pending": "Полный ИИ-анализ лиц ещё не начат",
        "processing": "Идёт полный ИИ-анализ и группировка лиц...",
        "completed": "Все лица проанализированы и сгруппированы ИИ",
        "failed": "Полный ИИ-анализ лиц завершился с ошибками. Повторите обработку ошибок.",
    }
    return {
        "enabled":bool(settings.enable_face_detection),
        "profiles":people,
        "singles":singles,
        "poor_quality":poor_quality,
        "total_profiles":len(people),
        "total_singles":len(singles),
        "total_poor_quality":len(poor_quality),
        "poor_quality_truncated":len(poor_quality) >= 500,
        "stage8_status": {
            "state": stage8_state,
            "message": stage8_messages.get(stage8_state, stage8_messages["pending"]),
            "active": bool(worker_status.get("stage8_active")),
        },
        "worker":worker_status,
    }


@router.get('/faces/profiles/{profile_id}/regions')
def face_profile_regions(
    profile_id:int,
    request:Request,
    after:int=Query(0,ge=0),
    limit:int=Query(48,ge=1,le=100),
    view:str=Query("faces",pattern="^(faces|media)$"),
    actor:User=Depends(require_user),
    db:Session=Depends(get_db),
):
    profile=db.get(FaceProfile,profile_id)
    if not profile: raise HTTPException(404,"Профиль человека не найден.")
    stmt=select(FaceRegion,MediaFile).join(MediaFile,MediaFile.id==FaceRegion.file_id).where(
        FaceRegion.profile_id==profile_id,
        FaceRegion.status=="clustered",
        FaceRegion.id>after,
        MediaFile.is_missing.is_(False),
        MediaFile.is_hidden.is_(False),
    ).order_by(FaceRegion.id).limit(limit*4)
    rows=db.execute(stmt).all()
    items=[]
    cursor=after
    session_id=_current_session(request)
    for region,media in rows:
        cursor=region.id
        if media_adult_state(db,media,actor,session_id)!="safe":
            continue
        media_payload=media_dict(media)
        face_thumbnail_url=None
        if region.thumbnail_path:
            try:
                face_thumbnail_path=(resolve_data_path(settings.data_dir).resolve()/Path(region.thumbnail_path)).resolve()
                face_thumbnail_path.relative_to(resolve_data_path(settings.data_dir).resolve())
                if face_thumbnail_path.is_file() and face_thumbnail_path.stat().st_size>128:
                    face_thumbnail_url=f"/api/faces/regions/{region.id}/thumbnail"
            except (OSError,ValueError):
                face_thumbnail_url=None
        if not face_thumbnail_url:
            face_thumbnail_url=media_payload.get("thumbnail_url") or f"/api/media/{media.id}/preview"
        items.append({
            "id":region.id,
            "file_id":media.id,
            "name":media.name,
            "media_type":media.media_type,
            "taken_at":media.taken_at.isoformat() if media.taken_at else None,
            "frame_time":region.frame_time,
            "x":region.x,"y":region.y,"width":region.width,"height":region.height,
            "score":region.score,
            "is_verified":bool(region.is_verified),
            "thumbnail_url":face_thumbnail_url,
            "media_thumbnail_url":media_payload.get("thumbnail_url"),
            "content_url":media_payload.get("content_url"),
            "media":media_payload if view=="media" else None,
        })
        if len(items)>=limit: break
    return {
        "items":items,
        "next_cursor":cursor if rows and (len(rows)>=limit*4 or len(items)>=limit) else None,
        "has_more":bool(rows and (len(rows)>=limit*4 or len(items)>=limit)),
        "limit":limit,
    }


@router.get('/faces/regions/{region_id}/thumbnail')
def face_region_thumbnail(region_id:int,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    region=db.get(FaceRegion,region_id)
    if not region or not region.thumbnail_path: raise HTTPException(404,"Кроп лица не найден.")
    media=db.get(MediaFile,region.file_id)
    if not media or media.is_missing or media.is_hidden: raise HTTPException(404,"Медиафайл недоступен.")
    if media_adult_state(db,media,actor,_current_session(request))!="safe":
        raise HTTPException(404,"Медиафайл недоступен.")
    root=resolve_data_path(settings.data_dir).resolve()
    path=(root/Path(region.thumbnail_path)).resolve()
    try: path.relative_to(root)
    except ValueError: raise HTTPException(400,"Недопустимый путь к миниатюре.")
    if not path.is_file(): raise HTTPException(404,"Файл миниатюры отсутствует.")
    return FileResponse(path,media_type="image/jpeg",headers={"Cache-Control":"private, max-age=86400"})


@router.patch('/faces/profiles/{profile_id}')
@_face_mutation_guard
def rename_face_profile(profile_id:int,payload:dict,background_tasks:BackgroundTasks,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    profile=db.get(FaceProfile,profile_id)
    if not profile: raise HTTPException(404,"Профиль человека не найден.")
    name=str(payload.get("name") or "").strip()
    if not name or len(name)>120: raise HTTPException(400,"Имя должно содержать от 1 до 120 символов.")
    profile.name=name
    profile.manual_name=True
    profile.updated_at=datetime.utcnow()
    db.commit()
    media_ids=db.scalars(select(FaceRegion.file_id).where(FaceRegion.profile_id==profile_id).distinct()).all()
    background_tasks.add_task(_sync_person_index,profile_id,name,media_ids)
    moved=face_worker.recompute_and_reevaluate([profile_id])
    return {"ok":True,"id":profile.id,"name":profile.name,"manual_name":True,
            "reevaluated":moved,"sync_queued":True,"synced_media":len(media_ids)}


@router.post('/faces/profiles/{profile_id}/verify')
@_face_mutation_guard
def verify_face_regions(profile_id:int,payload:dict,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    profile=db.get(FaceProfile,profile_id)
    if not profile: raise HTTPException(404,"Профиль человека не найден.")
    ids=payload.get("region_ids") or []
    ids=list({int(value) for value in ids if str(value).isdigit()})
    if not ids: raise HTTPException(400,"Не выбраны лица для подтверждения.")
    rows=db.scalars(select(FaceRegion).where(FaceRegion.id.in_(ids),FaceRegion.profile_id==profile_id)).all()
    for row in rows:
        row.is_verified=True
    recompute_profile_centroid(db,profile)
    db.commit()
    moved=face_worker.recompute_and_reevaluate([profile_id])
    return {"ok":True,"updated":len(rows),"reevaluated":moved}


@router.post('/faces/regions/move')
@_face_mutation_guard
def move_face_regions(payload:dict,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    ids=payload.get("region_ids") or []
    ids=list({int(value) for value in ids if str(value).isdigit()})
    if not ids: raise HTTPException(400,"Не выбраны лица для переназначения.")
    rows=db.scalars(select(FaceRegion).where(FaceRegion.id.in_(ids))).all()
    if len(rows)!=len(ids): raise HTTPException(404,"Некоторые выбранные лица уже удалены.")
    source_ids={int(row.profile_id) for row in rows if row.profile_id}
    target_id=payload.get("target_profile_id")
    if target_id is not None:
        target=db.get(FaceProfile,int(target_id))
        if not target: raise HTTPException(404,"Целевой профиль не найден.")
    else:
        new_name=str(payload.get("new_name") or "").strip()
        if not new_name: raise HTTPException(400,"Для нового профиля укажи имя.")
        target=create_face_profile(db,new_name,manual_name=True)
    for row in rows:
        row.profile_id=target.id
        row.status="clustered"
        row.is_verified=True
        row.is_single=False
    for source_id in source_ids:
        source=db.get(FaceProfile,source_id)
        if source: recompute_profile_centroid(db,source)
    recompute_profile_centroid(db,target)
    db.commit()
    moved=face_worker.recompute_and_reevaluate(list(source_ids|{target.id}))
    return {"ok":True,"target_profile_id":target.id,"moved":len(rows),"reevaluated":moved}


@router.post('/faces/profiles/merge')
@_face_mutation_guard
def merge_face_profiles(payload:dict,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    source_id=int(payload.get("source_profile_id") or 0)
    target_id=int(payload.get("target_profile_id") or 0)
    if not source_id or not target_id or source_id==target_id:
        raise HTTPException(400,"Выбери два разных профиля.")
    source=db.get(FaceProfile,source_id)
    target=db.get(FaceProfile,target_id)
    if not source or not target: raise HTTPException(404,"Один из профилей не найден.")
    rows=db.scalars(select(FaceRegion).where(FaceRegion.profile_id==source_id)).all()
    for row in rows:
        row.profile_id=target_id
        row.is_verified=True
        row.status="clustered"
        row.is_single=False
    if not target.manual_name and source.manual_name:
        target.name=source.name
        target.manual_name=True
    db.delete(source)
    recompute_profile_centroid(db,target)
    db.commit()
    moved=face_worker.recompute_and_reevaluate([target_id])
    return {"ok":True,"merged":source_id,"into":target_id,"moved":len(rows),"reevaluated":moved}


@router.post('/faces/regions/ignore')
@_face_mutation_guard
def ignore_face_regions(payload:dict,actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    ids=payload.get("region_ids") or []
    ids=list({int(value) for value in ids if str(value).isdigit()})
    if not ids: raise HTTPException(400,"Не выбраны лица для удаления.")
    rows=db.scalars(select(FaceRegion).where(FaceRegion.id.in_(ids))).all()
    affected_profiles={int(row.profile_id) for row in rows if row.profile_id}
    for row in rows:
        db.add(IgnoredFace(
            file_id=row.file_id,frame_time=row.frame_time,x=row.x,y=row.y,
            width=row.width,height=row.height
        ))
        media=db.get(MediaFile,row.file_id)
        db.delete(row)
        if media:
            media.face_count=max(0,int(media.face_count or 0)-1)
    for profile_id in affected_profiles:
        profile=db.get(FaceProfile,profile_id)
        if profile: recompute_profile_centroid(db,profile)
    db.commit()
    moved=face_worker.recompute_and_reevaluate(list(affected_profiles)) if affected_profiles else 0
    return {"ok":True,"ignored":len(rows),"reevaluated":moved}


@router.post('/faces/re-evaluate')
@_face_mutation_guard
def reevaluate_faces(actor:User=Depends(require_admin)):
    try:
        moved=face_worker.recompute_and_reevaluate()
        return {"ok":True,"moved":moved,"message":f"Эталонные векторы пересчитаны; переназначено одиночных лиц: {moved}."}
    except Exception as exc:
        raise HTTPException(500,f"Не удалось пересчитать группы: {exc}")


@router.post('/faces/rescan')
@_face_mutation_guard
def rescan_faces(actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    if not settings.enable_face_detection:
        raise HTTPException(409,"Сначала включи «Обнаружение лиц» в настройках анализа.")
    # Keep user-confirmed assignments and the permanent ignore list. Remove
    # only old/unverified automatic detections and rebuild them with YuNet.
    db.query(FaceRegion).filter(
        FaceRegion.is_verified.is_(False),
        or_(
            FaceRegion.profile_id.is_(None),
            FaceRegion.profile_id.not_in(select(FaceProfile.id).where(FaceProfile.manual_name.is_(True))),
        ),
    ).delete(synchronize_session=False)
    for profile in db.scalars(select(FaceProfile).where(FaceProfile.manual_name.is_(False))).all():
        if db.scalar(select(FaceRegion.id).where(FaceRegion.profile_id==profile.id).limit(1)) is None:
            db.delete(profile)
    queued=face_worker.enqueue_all(db)
    return {"ok":True,"queued":queued,"message":f"Очередь YuNet создана для {queued} файлов. Подтверждённые лица и список игнорирования сохранены."}


@router.post('/faces/retry-errors')
@_face_mutation_guard
def retry_face_errors(actor:User=Depends(require_admin),db:Session=Depends(get_db)):
    count=db.query(FaceRegion).filter(FaceRegion.status=="error").update(
        {"status":"detected","error":""},synchronize_session=False
    )
    scan_count=db.query(FaceScanJob).filter(FaceScanJob.status=="error").update(
        {"status":"pending","error":""},synchronize_session=False
    )
    db.commit()
    face_worker.wake()
    return {"ok":True,"queued":count+scan_count,"regions":count,"files":scan_count}


@router.get('/faces/worker/status')
def face_worker_status(actor:User=Depends(require_user)):
    return face_worker.status()

@router.post('/chat')
async def memory_chat(payload:dict,request:Request,actor:User=Depends(require_user),db:Session=Depends(get_db)):
    question=str(payload.get('message','')).strip()
    if len(question)<2: raise HTTPException(400,'Напиши вопрос')
    # Retrieval first; the model only sees already indexed local metadata, never entire folders.
    try:
        result=await search(question,request=request,actor=actor,db=db)
        snippets=[]
        for item in result['items'][:18]:
            snippets.append(f"ID {item['id']} | {item['name']} | дата {item['taken_at']} | {item['description']} | OCR {item['ocr_text'][:500]} | речь {item['transcript'][:700]}")
        context='\n'.join(snippets) or 'По локальному индексу ничего не найдено.'
        prompt=("Ты помощник по личной медиатеке. Отвечай строго по найденным материалам. "
                "Не выдумывай факты и даты. Если данных мало, прямо скажи об этом. "
                "Указывай ID файлов в квадратных скобках, например [ID 12].\n\n"+context+"\n\nВопрос: "+question)
        answer=await OllamaService().generate(prompt)
        return {"answer":answer,"items":result['items'][:18],"semantic_enabled":result['semantic_enabled']}
    except Exception as exc:
        raise HTTPException(502,f'Не удалось выполнить AI-запрос: {exc}')


@router.get('/backups', dependencies=[Depends(require_admin)])
def get_backup_status():
    return backup_service.status()


@router.post('/backups/config', dependencies=[Depends(require_admin)])
def save_backup_config(payload: dict):
    try:
        result = backup_service.save(payload)
        _publish_settings_updated(("backup.enabled", "backup.destination", "backup.interval_hours", "backup.encrypt", "backup.retention_count"), source="backups")
        return result
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc))


@router.post('/backups/create', dependencies=[Depends(require_admin)])
def create_backup(payload: dict):
    password = str(payload.get('password') or '') or None
    try:
        return backup_service.create(password=password)
    except (ValueError, RuntimeError, OSError) as exc:
        raise HTTPException(400, str(exc))


@router.get('/modules')
def modules_status():
    return module_registry.scan()

@router.get('/modules/siglip/status')
def siglip_module_status(actor:User=Depends(require_user)):
    from app.services.siglip import siglip_encoder
    scan=module_registry.scan()
    module=next((item for item in scan.get('modules',[]) if item.get('id')=='siglip'),{})
    return {'module':module,'encoder':siglip_encoder.status(),'installation':module_registry.install_state.get('siglip',{})}

@router.post('/modules/siglip/check', dependencies=[Depends(require_admin)])
async def siglip_module_check():
    from app.services.siglip import siglip_encoder
    return await asyncio.to_thread(siglip_encoder.diagnose)

@router.post('/modules/scan', dependencies=[Depends(require_admin)])
def modules_scan():
    return module_registry.scan(deep=True)

@router.patch('/modules/{module_id}', dependencies=[Depends(require_admin)])
def modules_update(module_id: str, payload: dict):
    try:
        result=module_registry.update(module_id, payload)
        _publish_settings_updated(payload.keys(), source=f"module:{module_id}")
        if module_id=='ollama':processor.ai.base=str(module_registry.state.get('ollama_url') or settings.ollama_url).rstrip('/')
        if module_id=='siglip' and payload.get('enabled') is False:
            from app.services.siglip import siglip_encoder
            siglip_encoder.unload()
        return result
    except ValueError as exc: raise HTTPException(400, str(exc))

@router.post('/modules/{module_id}/install', dependencies=[Depends(require_admin)])
async def modules_install(module_id: str):
    from app.services.realtime import hub
    def emit(line):
        hub.publish_threadsafe({'type':'module.install.log','module_id':module_id,'line':str(line)})
        hub.publish_threadsafe({'type':'module.install.progress','module_id':module_id,'installation':{k:v for k,v in module_registry.install_state.get(module_id,{}).items() if k in {'status','progress','eta_seconds','phase','error','updated_at'}}})
    emit(f'Подготовка установки модуля {module_id}…')
    try:
        result = await asyncio.to_thread(module_registry.install, module_id, emit)
        emit(f'Установка {module_id} завершена успешно.')
        hub.publish_threadsafe({'type':'module.install.done','module_id':module_id,'ok':True})
        return result
    except ValueError as exc:
        emit(f'ОШИБКА: {exc}'); hub.publish_threadsafe({'type':'module.install.done','module_id':module_id,'ok':False})
        raise HTTPException(400, str(exc))
    except Exception as exc:
        emit(f'ОШИБКА: {exc}'); hub.publish_threadsafe({'type':'module.install.done','module_id':module_id,'ok':False})
        raise HTTPException(500, f'Не удалось установить модуль: {exc}')

@router.delete('/modules/{module_id}', dependencies=[Depends(require_admin)])
def modules_uninstall(module_id: str):
    try: return module_registry.uninstall(module_id)
    except ValueError as exc: raise HTTPException(400, str(exc))
    except Exception as exc: raise HTTPException(500, f'Не удалось удалить модуль из окружения проекта: {exc}')
