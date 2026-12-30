"""应用内账号登录：账号密码登录、会话 cookie 与请求级鉴权。

账户来自本机 auth_users（角色 owner / user / test），业务数据按 user_id 严格隔离；
旧 guest 账号在迁移时停用并清会话，不开放注册（主人通过管理页或 CLI 建号）。
- 未登录访问 /api/* 返回 401；
- 登录后请求只读写当前账号的个人数据（主数据与全局配置共享）；
- 系统设置与账号管理接口仅主人（owner）可调用，非主人返回 403；
- 公网暴露时在反向代理前开启 HTTPS，并设置 AUTH_ENABLED=true 与账号密码。
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.cookies import SimpleCookie
from typing import Any
from urllib.parse import urlparse

from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from stock_agent import database
from stock_agent.config import Settings, get_settings
from stock_agent.database import AuthSession, AuthUser

logger = logging.getLogger(__name__)

COOKIE_NAME = "sa_session"
PUBLIC_API_PATHS = frozenset(
    {
        "/api/auth/login",
        "/api/auth/logout",
        "/api/auth/me",
        # Gatus 探针不带登录态直接探这个接口
        "/api/datasource/health",
    }
)

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1


class AuthUnavailable(RuntimeError):
    """会话库暂时不可用（例如 SQLite 写锁）：调用方应回 503，不能当成未登录 401。"""


@dataclass(frozen=True)
class AuthContext:
    id: int
    username: str
    display_name: str
    role: str = "user"


_current_user: ContextVar[AuthContext | None] = ContextVar(
    "stock_agent_current_user", default=None
)


def current_user() -> AuthContext | None:
    return _current_user.get()


def require_owner() -> AuthContext | None:
    """FastAPI 依赖：系统设置与账号管理接口仅主人可用。

    未开启登录时按本地主人放行；开启后未登录回 401，非 owner 回 403。
    """
    if not auth_enabled():
        return None
    ctx = current_user()
    if ctx is None:
        raise HTTPException(401, "请先登录")
    if ctx.role != "owner":
        raise HTTPException(403, "仅主人可以执行此操作")
    return ctx


def auth_enabled() -> bool:
    """测试会 monkeypatch 这个函数；生产看 AUTH_ENABLED。"""
    return bool(get_settings().auth_enabled)


def owner_or_background() -> bool:
    """当前动作是否按主人执行：未开启登录、后台任务（无请求上下文）或主人请求。

    外发通知与全局运维 / 重扫动作都经过这道闸门：普通账号与测试账号登录后
    返回 False，不能触发对外推送或全市场扫描。
    """
    if not auth_enabled():
        return True
    ctx = current_user()
    return ctx is None or ctx.role == "owner"


def _now() -> datetime:
    return datetime.now(UTC)


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


# ---------------------------------------------------------------- 密码与会话


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=32,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, n, r, p, salt_hex, digest_hex = encoded.split("$")
        if scheme != "scrypt":
            return False
        expected = bytes.fromhex(digest_hex)
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=bytes.fromhex(salt_hex),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(expected),
        )
        return hmac.compare_digest(actual, expected)
    except (TypeError, ValueError):
        return False


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(db: Session, user_id: int, days: int) -> str:
    token = secrets.token_urlsafe(32)
    now = _now()
    db.add(
        AuthSession(
            token_hash=_token_hash(token),
            user_id=user_id,
            created_at=now,
            expires_at=now + timedelta(days=max(1, int(days))),
        )
    )
    db.commit()
    return token


def resolve_session(token: str | None) -> AuthContext | None:
    if not token:
        return None
    try:
        with database.real_session_factory()() as db:
            row = db.execute(
                select(AuthSession, AuthUser)
                .join(AuthUser, AuthUser.id == AuthSession.user_id)
                .where(AuthSession.token_hash == _token_hash(token))
            ).first()
            if row is None:
                return None
            session_row, user = row
            if user.disabled or _as_utc(session_row.expires_at) <= _now():
                db.delete(session_row)
                db.commit()
                return None
            return AuthContext(
                id=int(user.id),
                username=user.username,
                display_name=user.display_name or user.username,
                role=user.role or "user",
            )
    except SQLAlchemyError as exc:  # 数据库暂时不可用 ≠ 未登录
        logger.exception("解析登录会话失败")
        raise AuthUnavailable("会话库暂时不可用") from exc
    except Exception:  # noqa: BLE001 - 坏 cookie 等按未登录处理，不能把页面打成 500
        logger.exception("解析登录会话失败")
        return None


def revoke_session(token: str | None) -> None:
    if not token:
        return
    with database.real_session_factory()() as db:
        db.execute(delete(AuthSession).where(AuthSession.token_hash == _token_hash(token)))
        db.commit()


def upsert_user(db: Session, username: str, password: str) -> AuthUser:
    """创建或更新登录账号。

    已有账号不重置角色、不重新启用、不改显示名；只按需更新密码，避免启动逻辑
    把主人的 owner 角色改回 user 或把已停用账号复活。
    """
    username = (username or "").strip()
    if not username or not password:
        raise ValueError("登录账号和密码都不能为空")
    user = db.scalar(select(AuthUser).where(AuthUser.username == username))
    if user is None:
        user = AuthUser(
            username=username,
            password_hash=hash_password(password),
            role="user",
            display_name=username,
        )
        db.add(user)
    else:
        if not verify_password(password, user.password_hash):
            user.password_hash = hash_password(password)
        if not (user.display_name or "").strip():
            user.display_name = username
    db.commit()
    db.refresh(user)
    return user


def bootstrap_user(settings: Settings) -> None:
    """启动时初始化主人账号：只在缺失时创建，绝不改已有账号的角色/停用状态/密码。"""
    username = settings.auth_username.strip()
    password = settings.auth_password
    if not username or not password:
        with database.real_session_factory()() as db:
            exists = db.scalar(select(AuthUser.id).limit(1))
        if exists is None:
            logger.warning(
                "AUTH_ENABLED=true 但未配置 AUTH_USERNAME / AUTH_PASSWORD，登录不可用"
            )
        return
    try:
        with database.real_session_factory()() as db:
            existing = db.scalar(select(AuthUser).where(AuthUser.username == username))
            if existing is None:
                has_owner = db.scalar(
                    select(AuthUser.id).where(AuthUser.role == "owner").limit(1)
                )
                db.add(
                    AuthUser(
                        username=username,
                        password_hash=hash_password(password),
                        role="owner" if has_owner is None else "user",
                        display_name=username,
                    )
                )
                db.commit()
    except Exception:  # noqa: BLE001 - 初始化失败不挡服务启动，但必须留痕
        logger.exception("初始化登录账号失败")


def authenticate_user(username: str, password: str) -> AuthContext | None:
    username = (username or "").strip()
    if not username or not password:
        return None
    with database.real_session_factory()() as db:
        user = db.scalar(select(AuthUser).where(AuthUser.username == username))
        if (
            user is None
            or user.disabled
            or not verify_password(password, user.password_hash)
        ):
            return None
        user.last_login_at = _now()
        db.commit()
        return AuthContext(
            id=int(user.id),
            username=user.username,
            display_name=user.display_name or user.username,
            role=user.role or "user",
        )


def me_payload(ctx: AuthContext | None) -> dict[str, Any]:
    if not auth_enabled():
        return {
            "authenticated": True,
            "auth_enabled": False,
            "user": {
                "id": 0,
                "username": "local",
                "display_name": "本地",
                "role": "owner",
            },
        }
    if ctx is None:
        return {"authenticated": False, "auth_enabled": True, "user": None}
    return {
        "authenticated": True,
        "auth_enabled": True,
        "user": {
            "id": ctx.id,
            "username": ctx.username,
            "display_name": ctx.display_name,
            "role": ctx.role,
        },
    }


# ---------------------------------------------------------------- Cookie 与中间件


def cookie_path(settings: Settings | None = None) -> str:
    """从 APP_BASE_URL 推导 cookie 路径；网关会剥掉 /stock-agent/，浏览器路径要自己带上。"""
    settings = settings or get_settings()
    parsed = urlparse(settings.app_base_url)
    path = (parsed.path or "").rstrip("/")
    return path if path.startswith("/") and path else "/"


def _cookie_secure(settings: Settings) -> bool:
    return urlparse(settings.app_base_url).scheme == "https"


def set_session_cookie(
    response: Any, token: str, settings: Settings, *, days: int
) -> None:
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=int(max(1, int(days)) * 86400),
        path=cookie_path(settings),
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(settings),
    )


def clear_session_cookie(response: Any, settings: Settings) -> None:
    response.delete_cookie(
        key=COOKIE_NAME,
        path=cookie_path(settings),
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(settings),
    )


def token_from_cookie_header(header: str | None) -> str | None:
    if not header:
        return None
    jar = SimpleCookie()
    try:
        jar.load(header)
    except Exception:  # noqa: BLE001 - 坏 cookie 当没有
        return None
    morsel = jar.get(COOKIE_NAME)
    return morsel.value if morsel is not None else None


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", []):
        if key.lower() == name:
            return value.decode("latin-1")
    return None


class AuthMiddleware:
    """纯 ASGI 中间件：解析会话，拦截未登录的 /api/* 请求。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or not auth_enabled():
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or "/"
        if not path.startswith("/api/"):
            # 静态资源、SPA 外壳放行；由前端根据 /api/auth/me 渲染登录页
            await self.app(scope, receive, send)
            return

        token = token_from_cookie_header(_header(scope, b"cookie"))
        try:
            user = resolve_session(token) if token else None
        except AuthUnavailable:
            # 库暂时不可用：保留登录态（不删 cookie），回 503 而不是 401
            await _send_json(scope, receive, send, 503, "服务繁忙，请稍后重试")
            return
        if user is None and path not in PUBLIC_API_PATHS:
            await _send_json(scope, receive, send, 401, "请先登录")
            return

        user_token = _current_user.set(user)
        try:
            await self.app(scope, receive, send)
        finally:
            _current_user.reset(user_token)


async def _send_json(
    scope: Scope, receive: Receive, send: Send, status: int, detail: str
) -> None:
    response = JSONResponse({"detail": detail}, status_code=status)
    await response(scope, receive, send)
