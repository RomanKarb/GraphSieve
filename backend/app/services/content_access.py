# SPDX-License-Identifier: GPL-3.0-only
"""Server-side access checks for sensitive adult media and collections."""
from datetime import datetime
import re
from sqlalchemy import select
from app.core.config import settings

ADULT_MARKERS = ('18+', '18 plus', 'nsfw', 'adult', 'xxx', 'эротик', 'порно', 'для взрослых')

def _has_adult_marker(*values) -> bool:
    """Match explicit marker words/phrases, never arbitrary substrings (e.g. 'xxx' inside a filename)."""
    text = ' '.join(str(value or '') for value in values).casefold()
    return any(re.search(rf'(?<![\\w]){re.escape(marker)}(?![\\w])', text) for marker in ADULT_MARKERS)
from app.db.models import Group, GroupFile, GroupPermission, GroupUnlock, AdultUnlock, AdultMediaUnlock
from app.security.auth import decode_access_token, token_from_request


def current_session_id(request) -> str | None:
    token = token_from_request(request)
    if not token:
        return None
    try:
        return str(decode_access_token(token).get("sid") or "") or None
    except Exception:
        return None


def _active_global_unlock(db, user, session_id: str | None) -> bool:
    if not session_id:
        return False
    item = db.scalar(select(AdultUnlock).where(
        AdultUnlock.user_id == user.id,
        AdultUnlock.session_id == session_id,
        AdultUnlock.expires_at > datetime.utcnow(),
    ))
    return item is not None


def _group_permission(db, group_id: int, user_id: int) -> bool:
    item = db.scalar(select(GroupPermission.id).where(
        GroupPermission.group_id == group_id,
        GroupPermission.user_id == user_id,
        GroupPermission.can_view.is_(True),
    ))
    return item is not None


def _group_unlocked(db, group_id: int, user_id: int, session_id: str | None) -> bool:
    if not session_id:
        return False
    item = db.scalar(select(GroupUnlock.id).where(
        GroupUnlock.group_id == group_id,
        GroupUnlock.user_id == user_id,
        GroupUnlock.session_id == session_id,
        GroupUnlock.expires_at > datetime.utcnow(),
    ))
    return item is not None


def media_adult_state(db, media, user, session_id: str | None, *, surface: str = "normal") -> str:
    """Return safe | locked | forbidden. Never infer authorization from a frontend toggle."""
    # Hidden is a separate private collection, not an adult-content display mode.
    # Any API surface other than the authenticated Hidden album must omit it.
    if bool(getattr(media, "is_hidden", False)) and surface != "hidden":
        return "forbidden"
    linked_groups = db.scalars(select(Group).join(GroupFile, GroupFile.group_id == Group.id).where(
        GroupFile.file_id == media.id
    )).all()
    adult_groups = [group for group in linked_groups if group.is_adult or _has_adult_marker(
        group.name, group.description, group.rules, group.auto_created_from
    )]
    path_hint = _has_adult_marker(getattr(media, 'path', '')) and getattr(media, 'adult_source', '') != 'reviewed'
    # AI's low-confidence "suspected" label must not bypass the configured
    # confidence threshold. Older pipeline code set is_adult=True for every
    # positive model boolean, even when confidence was below that threshold;
    # that made ordinary files turn into locked placeholders after a session lock.
    source = str(getattr(media, "adult_source", "") or "")
    confidence = float(getattr(media, "adult_confidence", 0.0) or 0.0)
    threshold = max(0.0, min(1.0, float(getattr(settings, "adult_classification_threshold", 0.86) or 0.86)))
    low_confidence_ai_suspect = source == "ai_suspected" and confidence < threshold
    # Folder/group flags are derived from live path/group metadata. Do not keep
    # stale flags created by the old substring matcher after that source no longer
    # contains an explicit marker or the media has left its protected group.
    derived_flag_is_stale = (source == "folder" and not path_hint) or (source == "group" and not adult_groups)
    stored_adult_flag = bool(getattr(media, "is_adult", False)) and not low_confidence_ai_suspect and not derived_flag_is_stale
    is_adult = bool(stored_adult_flag or adult_groups or path_hint)
    # Used only while serializing this already-authorized response; no DB state is
    # mutated. This also protects media indexed by an older RoSH release.
    setattr(media, '_adult_guard', is_adult)
    if not is_adult:
        return "safe"

    # Visibility modes are enforced centrally before media enters any API,
    # gallery, search, timeline, map, or AI context.
    visibility_mode = str(getattr(settings, "adult_visibility_mode", "show") or "show")
    if visibility_mode == "hide_everywhere":
        return "forbidden"
    if visibility_mode == "hidden_only" and (surface != "hidden" or not bool(getattr(media, "is_hidden", False))):
        return "forbidden"

    is_owner = user.role == "owner"
    can_adult = bool(getattr(user, "can_view_adult", False) or is_owner)
    if not can_adult:
        return "forbidden"

    for group in adult_groups:
        mode = group.adult_access_mode or "owner_admin"
        if is_owner:
            continue
        if mode == "owner_admin":
            if user.role != "admin":
                return "forbidden"
            if not can_adult:
                return "forbidden"
        elif mode == "selected_users":
            if not _group_permission(db, group.id, user.id):
                return "forbidden"
        elif mode == "password":
            if not _group_unlocked(db, group.id, user.id, session_id):
                return "locked"
        else:
            return "forbidden"

    unlock_mode = str(getattr(settings, "adult_unlock_mode", "session") or "session")
    if unlock_mode == "per_media":
        media_unlock = None
        if session_id:
            media_unlock = db.scalar(select(AdultMediaUnlock.id).where(
                AdultMediaUnlock.media_id == media.id,
                AdultMediaUnlock.user_id == user.id,
                AdultMediaUnlock.session_id == session_id,
                AdultMediaUnlock.expires_at > datetime.utcnow(),
            ))
        if not media_unlock:
            return "locked"
    elif bool(settings.adult_shield_enabled or settings.adult_password_required or getattr(settings, "adult_pin_hash", "")) and not _active_global_unlock(db, user, session_id):
        return "locked"
    return "safe"


def safe_media_payload(media, state: str) -> dict:
    """Return a redacted placeholder for locked content; never leak filenames or thumbnail URLs."""
    if state == "locked":
        return {
            "id": media.id, "name": "Контент 18+", "path": "", "extension": media.extension,
            "media_type": media.media_type, "size": 0, "status": "locked", "stage": "locked",
            "progress": 0, "description": "", "transcript": "", "ocr_text": "", "tags": [],
            "objects": [], "scene": "", "thumbnail": "",
            # Keep safe date metadata so locked placeholders retain their chronological position.
            "taken_at": media.taken_at.isoformat() if getattr(media, "taken_at", None) else None,
            "timeline_at": (
                media.taken_at.isoformat() if getattr(media, "taken_at", None)
                else datetime.fromtimestamp(float(getattr(media, "mtime", 0) or 0)).isoformat()
                if float(getattr(media, "mtime", 0) or 0) > 0
                else media.created_at.isoformat() if getattr(media, "created_at", None) else None
            ),
            "timeline_date_source": (
                getattr(media, "date_source", "") or "taken_at" if getattr(media, "taken_at", None)
                else "file_mtime" if float(getattr(media, "mtime", 0) or 0) > 0
                else "indexed_at"
            ),
            "date_source": getattr(media, "date_source", "") or "",
            "duration": 0, "width": 0, "height": 0, "visual_width": 0, "visual_height": 0, "gps_lat": None, "gps_lon": None,
            "face_count": 0, "duplicate_of": None, "sha256": None, "error": "",
            "content_url": None, "thumbnail_url": None, "is_adult": True, "adult_locked": True,
            "adult_classification": "hidden",
        }
    return None


def group_adult_state(db, group, user, session_id: str | None) -> str:
    is_adult_group = bool(group.is_adult or _has_adult_marker(group.name, group.description, group.rules, group.auto_created_from))
    if not is_adult_group:
        return "safe"
    if str(getattr(settings, "adult_visibility_mode", "show") or "show") != "show":
        return "forbidden"
    is_owner = user.role == "owner"
    can_adult = bool(getattr(user, "can_view_adult", False) or is_owner)
    if not can_adult:
        return "forbidden"
    mode = group.adult_access_mode or "owner_admin"
    if not is_owner:
        if mode == "owner_admin" and user.role != "admin":
            return "forbidden"
        if mode == "selected_users" and not _group_permission(db, group.id, user.id):
            return "forbidden"
        if mode == "password" and not _group_unlocked(db, group.id, user.id, session_id):
            return "locked"
    if str(getattr(settings, "adult_unlock_mode", "session") or "session") != "per_media" and bool(settings.adult_shield_enabled or settings.adult_password_required or getattr(settings, "adult_pin_hash", "")) and not _active_global_unlock(db, user, session_id):
        return "locked"
    return "safe"
