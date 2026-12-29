# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import hashlib
import secrets
import uuid
import time
import threading
from collections import defaultdict, deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import jwt
from argon2 import PasswordHasher, Type
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import select, update, func
from sqlalchemy.orm import Session

from app.core.config import settings, resolve_data_path
from app.db.database import get_db
from app.db.models import User, AuthSession, RefreshToken

AUTH_ISSUER = "rosh-memory"
ACCESS_TTL_MINUTES = 15
REFRESH_TTL_DAYS = 30
COOKIE_ACCESS = "rosh_access"
COOKIE_REFRESH = "rosh_refresh"
password_hasher = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=2, type=Type.ID)
_BOOTSTRAP_LOCK = threading.Lock()
_DUMMY_PASSWORD_HASH = password_hasher.hash("not-a-real-user-password-000000")
_LOGIN_IP_ATTEMPTS: dict[str, deque[float]] = defaultdict(deque)
auth_router = APIRouter(prefix="/api/auth", tags=["authentication"])


def _now() -> datetime:
    return datetime.utcnow()


def _secret() -> str:
    data_dir = resolve_data_path(settings.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    secret_file = data_dir / "auth_secret.key"
    if not secret_file.exists():
        value = secrets.token_urlsafe(64)
        try:
            with secret_file.open("x", encoding="ascii") as stream:
                stream.write(value)
        except FileExistsError:
            pass
        try:
            secret_file.chmod(0o600)
        except OSError:
            pass
    return secret_file.read_text(encoding="ascii").strip()


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_access_token(user: User, session_id: str) -> str:
    now = datetime.utcnow()
    payload = {
        "sub": str(user.id), "sid": session_id, "role": user.role,
        "iat": now, "exp": now + timedelta(minutes=ACCESS_TTL_MINUTES),
        "iss": AUTH_ISSUER, "jti": secrets.token_hex(16),
    }
    return jwt.encode(payload, _secret(), algorithm="HS256")


def decode_access_token(token: str) -> dict[str, Any]:
    return jwt.decode(token, _secret(), algorithms=["HS256"], issuer=AUTH_ISSUER,
                      options={"require": ["sub", "sid", "exp", "iat", "iss", "jti"]})


def _cookie_options(request: Request) -> dict[str, Any]:
    return {"httponly": True, "secure": request.url.scheme == "https", "samesite": "strict"}


def _set_auth_cookies(response: Response, request: Request, access_token: str, refresh_token: str) -> None:
    opts = _cookie_options(request)
    response.set_cookie(COOKIE_ACCESS, access_token, max_age=ACCESS_TTL_MINUTES * 60, path="/", **opts)
    response.set_cookie(COOKIE_REFRESH, refresh_token, max_age=REFRESH_TTL_DAYS * 86400,
                        path="/api/auth", **opts)


def clear_auth_cookies(response: Response) -> None:
    response.delete_cookie(COOKIE_ACCESS, path="/")
    response.delete_cookie(COOKIE_REFRESH, path="/api/auth")


def _check_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if not origin:
        return
    from urllib.parse import urlsplit
    origin_host = urlsplit(origin).netloc.lower()
    request_host = request.headers.get("host", "").lower()
    if origin_host != request_host:
        raise HTTPException(403, "Запрос отклонён: Origin не совпадает с текущим адресом RoSH Memory.")


def _client_details(request: Request) -> tuple[str, str, str]:
    # Uvicorn trusts forwarded headers only from the local Vite proxy (127.0.0.1).
    # Do not read X-Forwarded-For directly: a client must not be able to spoof its IP.
    ip = request.client.host if request.client else ""
    agent = request.headers.get("user-agent", "")[:512]
    label = "Mobile device" if any(x in agent.lower() for x in ("android", "iphone", "ipad")) else "Desktop browser"
    return ip[:80], agent, label


def _user_payload(user: User) -> dict[str, Any]:
    return {"id": user.id, "username": user.username, "display_name": user.display_name,
            "role": user.role, "is_active": user.is_active, "can_view_adult": bool(getattr(user, "can_view_adult", False) or user.role == "owner"),
            "created_at": user.created_at.isoformat() if user.created_at else None,
            "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None}


def _new_session(db: Session, user: User, request: Request) -> tuple[str, str, AuthSession]:
    raw_refresh = secrets.token_urlsafe(48)
    session_id = str(uuid.uuid4())
    now = _now()
    ip, agent, label = _client_details(request)
    session = AuthSession(id=session_id, user_id=user.id, label=label, ip_address=ip,
                          user_agent=agent, created_at=now, last_seen_at=now,
                          expires_at=now + timedelta(days=REFRESH_TTL_DAYS))
    db.add(session)
    db.add(RefreshToken(session_id=session_id, token_hash=_hash_token(raw_refresh),
                        created_at=now, expires_at=now + timedelta(days=REFRESH_TTL_DAYS)))
    db.flush()
    return create_access_token(user, session_id), raw_refresh, session


def _set_login_response(db: Session, user: User, request: Request, response: Response) -> dict[str, Any]:
    access, refresh, session = _new_session(db, user, request)
    db.commit()
    _set_auth_cookies(response, request, access, refresh)
    return {"ok": True, "access_token": access, "user": _user_payload(user),
            "session_id": session.id, "expires_in": ACCESS_TTL_MINUTES * 60}


def _resolve_token_user(token: str, db: Session) -> tuple[User, AuthSession] | None:
    try:
        payload = decode_access_token(token)
        user = db.get(User, int(payload["sub"]))
        session = db.get(AuthSession, payload["sid"])
        if not user or not user.is_active or not session or session.revoked_at or session.expires_at <= _now():
            return None
        if session.user_id != user.id:
            return None
        return user, session
    except (jwt.PyJWTError, ValueError, TypeError, KeyError):
        return None


def token_from_request(request: Request, allow_cookie: bool = True) -> str | None:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    if allow_cookie:
        return request.cookies.get(COOKIE_ACCESS)
    return None


def require_user(request: Request, db: Session = Depends(get_db)) -> User:
    token = token_from_request(request)
    if not token:
        raise HTTPException(401, "Требуется вход в RoSH Memory.")
    result = _resolve_token_user(token, db)
    if not result:
        raise HTTPException(401, "Сессия истекла или отозвана. Войди снова.")
    user, session = result
    session.last_seen_at = _now()
    db.commit()
    return user


def require_admin(user: User = Depends(require_user)) -> User:
    if user.role not in {"owner", "admin"}:
        raise HTTPException(403, "Недостаточно прав. Это действие доступно администратору.")
    return user


def count_users(db: Session) -> int:
    return int(db.scalar(select(func.count(User.id))) or 0)


@auth_router.get("/status")
def auth_status(db: Session = Depends(get_db)):
    return {"setup_required": count_users(db) == 0, "accounts_exist": count_users(db) > 0,
            "access_ttl_minutes": ACCESS_TTL_MINUTES, "refresh_ttl_days": REFRESH_TTL_DAYS}


@auth_router.post("/bootstrap")
def bootstrap(payload: dict, request: Request, response: Response, db: Session = Depends(get_db)):
    _check_origin(request)
    client_ip = request.client.host if request.client else ""
    if client_ip not in {"127.0.0.1", "::1", "localhost", "testclient"}:
        raise HTTPException(403, "Первого владельца можно создать только на самом компьютере сервера. Открой RoSH Memory по адресу 127.0.0.1.")
    # One process-wide lock prevents two simultaneous first-run requests from
    # creating competing owner accounts on a fresh database.
    with _BOOTSTRAP_LOCK:
        if count_users(db) != 0:
            raise HTTPException(409, "Первоначальная настройка уже выполнена. Попроси владельца создать аккаунт.")
        username = str(payload.get("username", "")).strip().lower()
        display = str(payload.get("display_name", "")).strip()[:120]
        password = str(payload.get("password", ""))
        if not username or len(username) < 3 or len(username) > 40 or not username.replace("_", "").replace("-", "").isalnum():
            raise HTTPException(400, "Логин: от 3 до 40 символов, латиница, цифры, дефис или подчёркивание.")
        if len(password) < 12:
            raise HTTPException(400, "Пароль должен содержать минимум 12 символов.")
        if len(password) > 256:
            raise HTTPException(400, "Пароль слишком длинный.")
        user = User(username=username, display_name=display or username,
                    password_hash=password_hasher.hash(password), role="owner", is_active=True, can_view_adult=True)
        db.add(user)
        try:
            db.flush()
            result = _set_login_response(db, user, request, response)
            return result
        except Exception:
            db.rollback()
            raise HTTPException(409, "Не удалось создать владельца. Возможно, начальная настройка уже выполнена.")


@auth_router.post("/login")
def login(payload: dict, request: Request, response: Response, db: Session = Depends(get_db)):
    _check_origin(request)
    username = str(payload.get("username", "")).strip().lower()
    password = str(payload.get("password", ""))
    ip, _agent, _label = _client_details(request)
    attempts = _LOGIN_IP_ATTEMPTS[ip]
    now_tick = time.monotonic()
    while attempts and now_tick - attempts[0] > 300:
        attempts.popleft()
    if len(attempts) >= 25:
        raise HTTPException(429, "Слишком много попыток входа с этого адреса. Повтори через несколько минут.")
    attempts.append(now_tick)
    user = db.scalar(select(User).where(User.username == username))
    now = _now()
    # Verify a dummy Argon2id hash for missing accounts to reduce username-timing leaks.
    if not user:
        try:
            password_hasher.verify(_DUMMY_PASSWORD_HASH, password)
        except Exception:
            pass
        raise HTTPException(401, "Неверный логин или пароль.")
    if not user.is_active:
        raise HTTPException(401, "Неверный логин или пароль.")
    if user.locked_until and user.locked_until > now:
        seconds = max(1, int((user.locked_until - now).total_seconds()))
        raise HTTPException(429, f"Слишком много попыток. Попробуй через {seconds} сек.")
    try:
        password_hasher.verify(user.password_hash, password)
    except Exception:
        user.failed_login_attempts += 1
        if user.failed_login_attempts >= 8:
            user.locked_until = now + timedelta(minutes=15)
            user.failed_login_attempts = 0
        db.commit()
        raise HTTPException(401, "Неверный логин или пароль.")
    user.failed_login_attempts = 0
    user.locked_until = None
    user.last_login_at = now
    return _set_login_response(db, user, request, response)


@auth_router.post("/refresh")
def refresh(request: Request, response: Response, db: Session = Depends(get_db)):
    _check_origin(request)
    raw = request.cookies.get(COOKIE_REFRESH)
    if not raw:
        clear_auth_cookies(response)
        raise HTTPException(401, "Refresh-сессия не найдена. Войди снова.")
    stored = db.scalar(select(RefreshToken).where(RefreshToken.token_hash == _hash_token(raw)))
    if not stored:
        clear_auth_cookies(response)
        raise HTTPException(401, "Refresh-токен недействителен.")
    session = db.get(AuthSession, stored.session_id)
    if not session:
        clear_auth_cookies(response)
        raise HTTPException(401, "Сессия не найдена.")
    if stored.revoked_at:
        clear_auth_cookies(response)
        raise HTTPException(401, "Refresh-токен отозван.")
    if stored.used_at:
        # A short grace window avoids false theft alarms when two tabs refresh together.
        # Reuse outside the window revokes the whole device session.
        age = (_now() - stored.used_at).total_seconds()
        if age <= 12 and not session.revoked_at and session.expires_at > _now():
            user = db.get(User, session.user_id)
            if user and user.is_active:
                session.last_seen_at = _now()
                db.commit()
                access = create_access_token(user, session.id)
                response.set_cookie(COOKIE_ACCESS, access, max_age=ACCESS_TTL_MINUTES * 60,
                                    path="/", **_cookie_options(request))
                return {"ok": True, "access_token": access, "user": _user_payload(user),
                        "session_id": session.id, "expires_in": ACCESS_TTL_MINUTES * 60}
        session.revoked_at = _now()
        db.execute(update(RefreshToken).where(RefreshToken.session_id == session.id).values(revoked_at=_now()))
        db.commit()
        clear_auth_cookies(response)
        raise HTTPException(401, "Обнаружено повторное использование refresh-токена. Сессия отозвана, войди снова.")
    if session.revoked_at or session.expires_at <= _now() or stored.expires_at <= _now():
        clear_auth_cookies(response)
        raise HTTPException(401, "Сессия истекла или отозвана.")
    claimed = db.execute(update(RefreshToken).where(
        RefreshToken.id == stored.id, RefreshToken.used_at.is_(None), RefreshToken.revoked_at.is_(None)
    ).values(used_at=_now()))
    if claimed.rowcount != 1:
        session.revoked_at = _now()
        db.commit()
        clear_auth_cookies(response)
        raise HTTPException(401, "Конфликт ротации токена. Сессия отозвана.")
    user = db.get(User, session.user_id)
    if not user or not user.is_active:
        session.revoked_at = _now()
        db.commit()
        clear_auth_cookies(response)
        raise HTTPException(401, "Аккаунт отключён.")
    new_raw = secrets.token_urlsafe(48)
    db.add(RefreshToken(session_id=session.id, token_hash=_hash_token(new_raw),
                        created_at=_now(), expires_at=session.expires_at))
    session.last_seen_at = _now()
    db.commit()
    access = create_access_token(user, session.id)
    _set_auth_cookies(response, request, access, new_raw)
    return {"ok": True, "access_token": access, "user": _user_payload(user),
            "session_id": session.id, "expires_in": ACCESS_TTL_MINUTES * 60}


@auth_router.post("/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    _check_origin(request)
    raw = request.cookies.get(COOKIE_REFRESH)
    if raw:
        stored = db.scalar(select(RefreshToken).where(RefreshToken.token_hash == _hash_token(raw)))
        if stored:
            session = db.get(AuthSession, stored.session_id)
            if session:
                session.revoked_at = _now()
                db.execute(update(RefreshToken).where(RefreshToken.session_id == session.id).values(revoked_at=_now()))
                db.commit()
    clear_auth_cookies(response)
    return {"ok": True}


@auth_router.get("/me")
def me(user: User = Depends(require_user)):
    return {"user": _user_payload(user)}


@auth_router.post("/change-password")
def change_password(payload: dict, request: Request, response: Response,
                    actor: User = Depends(require_user), db: Session = Depends(get_db)):
    _check_origin(request)
    current_password = str(payload.get("current_password", ""))
    new_password = str(payload.get("new_password", ""))
    if len(new_password) < 12 or len(new_password) > 256:
        raise HTTPException(400, "Новый пароль должен содержать от 12 до 256 символов.")
    try:
        password_hasher.verify(actor.password_hash, current_password)
    except Exception:
        raise HTTPException(400, "Текущий пароль указан неверно.")

    access = token_from_request(request, allow_cookie=False)
    claims = decode_access_token(access or "")
    current_session_id = str(claims.get("sid", ""))
    session = db.get(AuthSession, current_session_id)
    if not session or session.user_id != actor.id or session.revoked_at or session.expires_at <= _now():
        raise HTTPException(401, "Текущая сессия недействительна. Войди снова.")

    raw_refresh = request.cookies.get(COOKIE_REFRESH)
    stored_refresh = db.scalar(select(RefreshToken).where(RefreshToken.token_hash == _hash_token(raw_refresh or "")))
    if not stored_refresh or stored_refresh.session_id != session.id or stored_refresh.revoked_at or stored_refresh.expires_at <= _now():
        raise HTTPException(401, "Refresh-сессия не найдена. Войди снова перед сменой пароля.")

    now = _now()
    actor.password_hash = password_hasher.hash(new_password)
    # Revoke every other device. Keep this browser signed in, but rotate its refresh token.
    other_session_ids = db.scalars(select(AuthSession.id).where(
        AuthSession.user_id == actor.id, AuthSession.id != session.id, AuthSession.revoked_at.is_(None)
    )).all()
    if other_session_ids:
        db.execute(update(RefreshToken).where(RefreshToken.session_id.in_(other_session_ids)).values(revoked_at=now))
        db.execute(update(AuthSession).where(AuthSession.id.in_(other_session_ids)).values(revoked_at=now))
    stored_refresh.used_at = now
    new_refresh = secrets.token_urlsafe(48)
    db.add(RefreshToken(session_id=session.id, token_hash=_hash_token(new_refresh),
                        created_at=now, expires_at=session.expires_at))
    session.last_seen_at = now
    db.commit()
    new_access = create_access_token(actor, session.id)
    _set_auth_cookies(response, request, new_access, new_refresh)
    return {"ok": True, "access_token": new_access, "message": "Пароль изменён. Остальные устройства вышли из аккаунта."}


@auth_router.get("/users")
def list_users(user: User = Depends(require_admin), db: Session = Depends(get_db)):
    users = db.scalars(select(User).order_by(User.created_at)).all()
    return [_user_payload(item) for item in users]


@auth_router.post("/users")
def create_user(payload: dict, request: Request, actor: User = Depends(require_admin), db: Session = Depends(get_db)):
    _check_origin(request)
    username = str(payload.get("username", "")).strip().lower()
    password = str(payload.get("password", ""))
    display = str(payload.get("display_name", "")).strip()[:120]
    role = str(payload.get("role", "viewer"))
    if role not in ({"admin", "viewer"} if actor.role == "owner" else {"viewer"}):
        raise HTTPException(403, "Эту роль может назначить только владелец.")
    if not username or len(username) < 3 or len(username) > 40 or not username.replace("_", "").replace("-", "").isalnum():
        raise HTTPException(400, "Некорректный логин.")
    if len(password) < 12 or len(password) > 256:
        raise HTTPException(400, "Пароль должен содержать от 12 до 256 символов.")
    if db.scalar(select(User.id).where(User.username == username)):
        raise HTTPException(409, "Такой логин уже существует.")
    can_view_adult = bool(payload.get("can_view_adult", False)) if actor.role == "owner" else False
    item = User(username=username, display_name=display or username,
                password_hash=password_hasher.hash(password), role=role, is_active=True, can_view_adult=can_view_adult)
    db.add(item)
    db.commit()
    db.refresh(item)
    return _user_payload(item)


@auth_router.patch("/users/{user_id}")
def update_user(user_id: int, payload: dict, request: Request,
                actor: User = Depends(require_admin), db: Session = Depends(get_db)):
    _check_origin(request)
    item = db.get(User, user_id)
    if not item:
        raise HTTPException(404, "Пользователь не найден.")
    if item.role == "owner" and actor.role != "owner":
        raise HTTPException(403, "Управлять владельцем может только сам владелец.")
    if item.role == "admin" and actor.role != "owner" and item.id != actor.id:
        raise HTTPException(403, "Управлять другим администратором может только владелец.")
    if item.id != actor.id and actor.role != "owner" and item.role != "viewer":
        raise HTTPException(403, "Администратор может управлять только обычными пользователями.")
    if "display_name" in payload:
        item.display_name = str(payload["display_name"]).strip()[:120]
    if "is_active" in payload:
        if item.id == actor.id and not payload["is_active"]:
            raise HTTPException(400, "Нельзя отключить собственный аккаунт.")
        item.is_active = bool(payload["is_active"])
        if not item.is_active:
            db.execute(update(AuthSession).where(AuthSession.user_id == item.id, AuthSession.revoked_at.is_(None)).values(revoked_at=_now()))
    if "can_view_adult" in payload:
        if actor.role != "owner" or item.role == "owner":
            raise HTTPException(403, "Разрешение на просмотр 18+ может менять только владелец.")
        item.can_view_adult = bool(payload["can_view_adult"])
        if not item.can_view_adult:
            # Revoke active adult-unlock sessions for this account immediately.
            from app.db.models import AdultUnlock
            db.query(AdultUnlock).filter(AdultUnlock.user_id == item.id).delete(synchronize_session=False)
    if "role" in payload:
        new_role = str(payload["role"])
        if item.role == "owner" or new_role not in ({"admin", "viewer"} if actor.role == "owner" else {"viewer"}):
            raise HTTPException(403, "Недопустимое изменение роли.")
        item.role = new_role
    if payload.get("password"):
        password = str(payload["password"])
        if len(password) < 12 or len(password) > 256:
            raise HTTPException(400, "Новый пароль должен содержать от 12 до 256 символов.")
        item.password_hash = password_hasher.hash(password)
        db.execute(update(AuthSession).where(AuthSession.user_id == item.id, AuthSession.revoked_at.is_(None)).values(revoked_at=_now()))
    db.commit()
    db.refresh(item)
    return _user_payload(item)


@auth_router.delete("/users/{user_id}")
def delete_user(user_id: int, request: Request, actor: User = Depends(require_admin), db: Session = Depends(get_db)):
    _check_origin(request)
    item = db.get(User, user_id)
    if not item:
        raise HTTPException(404, "Пользователь не найден.")
    if item.role == "owner":
        raise HTTPException(403, "Аккаунт владельца нельзя удалить через админку.")
    if actor.role != "owner" and item.role != "viewer":
        raise HTTPException(403, "Администратор может удалять только обычных пользователей.")
    # Explicit cleanup keeps this valid even on SQLite installations without FK enforcement.
    session_ids = db.scalars(select(AuthSession.id).where(AuthSession.user_id == item.id)).all()
    if session_ids:
        db.query(RefreshToken).filter(RefreshToken.session_id.in_(session_ids)).delete(synchronize_session=False)
        db.query(AuthSession).filter(AuthSession.id.in_(session_ids)).delete(synchronize_session=False)
    db.delete(item)
    db.commit()
    return {"ok": True}


@auth_router.get("/sessions")
def list_sessions(request: Request, actor: User = Depends(require_user), db: Session = Depends(get_db)):
    token = token_from_request(request)
    payload = decode_access_token(token or "")
    query = select(AuthSession).where(AuthSession.revoked_at.is_(None), AuthSession.expires_at > _now())
    if actor.role not in {"owner", "admin"}:
        query = query.where(AuthSession.user_id == actor.id)
    sessions = db.scalars(query.order_by(AuthSession.last_seen_at.desc())).all()
    return [{"id": s.id, "user_id": s.user_id, "current": s.id == payload.get("sid"),
             "label": s.label, "ip_address": s.ip_address, "user_agent": s.user_agent,
             "created_at": s.created_at.isoformat(), "last_seen_at": s.last_seen_at.isoformat(),
             "expires_at": s.expires_at.isoformat()} for s in sessions]


@auth_router.delete("/sessions/{session_id}")
def revoke_session(session_id: str, actor: User = Depends(require_user), db: Session = Depends(get_db)):
    session = db.get(AuthSession, session_id)
    if not session:
        raise HTTPException(404, "Сессия не найдена.")
    if session.user_id != actor.id and actor.role not in {"owner", "admin"}:
        raise HTTPException(403, "Нельзя отзывать чужие сессии.")
    target_user = db.get(User, session.user_id)
    if target_user and target_user.role in {"owner", "admin"} and actor.role != "owner" and session.user_id != actor.id:
        raise HTTPException(403, "Сессии владельца и администраторов может отзывать только владелец.")
    session.revoked_at = _now()
    db.query(RefreshToken).filter(RefreshToken.session_id == session.id).update({"revoked_at": _now()})
    db.commit()
    return {"ok": True}
