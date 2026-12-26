"""应用内账号体系：owner / guest、会话 cookie、访客配额与请求级鉴权。

站点挂在公网后由应用自己登录（网关放行 /stock-agent/）：
- 未登录访问 /api/* 返回 401；
- 站长（owner）读写真实库；
- 访客（guest）只读，且所有数据库读取按请求上下文路由到独立示例库。
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import threading
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.cookies import SimpleCookie
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from stock_agent.config import Settings, get_settings
from stock_agent.database import (
    AuthGuestUsage,
    AuthSession,
    AuthUser,
    get_demo_session_factory,
    real_session_factory,
    reset_database_scope,
    set_database_scope,
)

logger = logging.getLogger(__name__)

COOKIE_NAME = "sa_session"
# 浏览器级访客身份：退出访客只清会话 cookie，不清它；同一浏览器再进访客还是同一个人
GUEST_COOKIE_NAME = "sa_guest"
PUBLIC_API_PATHS = frozenset(
    {
        "/api/auth/login",
        "/api/auth/guest",
        "/api/auth/logout",
        "/api/auth/me",
        # Gatus 探针不带登录态直接探这个接口；访客仍由 GUEST_BLOCKED_PREFIXES 挡 403
        "/api/datasource/health",
    }
)
# 语义上是「读」的 POST：打开个股页建档（只写示例库）、AI 助理问答（单独按配额）
GUEST_ALLOWED_POST = frozenset({"/api/securities/open", "/api/assistant/chat"})
# 助理「重新生成最后一条」也是带配额的写 POST；路径带消息 id，用正则放行
GUEST_ALLOWED_POST_RE = re.compile(r"^/api/assistant/messages/[0-9]+/regenerate$")
# 暴露站长配置 / 外部集成 / 密钥状态的接口，访客一律不可见
GUEST_BLOCKED_PREFIXES = (
    "/api/agent-activity",
    "/api/agent-kernel",
    "/api/assistant/permissions",
    "/api/settings",
    "/api/feishu",
    "/api/ifind",
    "/api/backup",
    "/api/datasource",
    "/api/screener",
)

_QUOTA_LOCK = threading.Lock()
_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1


class AuthUnavailable(RuntimeError):
    """会话库暂时不可用（例如 SQLite 写锁）：调用方应回 503，不能当成未登录 401。"""


@dataclass(frozen=True)
class AuthContext:
    id: int
    username: str
    role: str
    display_name: str

    @property
    def is_guest(self) -> bool:
        return self.role == "guest"


_current_user: ContextVar[AuthContext | None] = ContextVar(
    "stock_agent_current_user", default=None
)


def current_user() -> AuthContext | None:
    return _current_user.get()


def is_guest() -> bool:
    user = _current_user.get()
    return user is not None and user.is_guest


def auth_enabled() -> bool:
    """测试会 monkeypatch 这个函数；生产看 AUTH_ENABLED。"""
    return bool(get_settings().auth_enabled)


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
        with real_session_factory()() as db:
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
                role=user.role,
                display_name=user.display_name or user.username,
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
    with real_session_factory()() as db:
        db.execute(delete(AuthSession).where(AuthSession.token_hash == _token_hash(token)))
        db.commit()


def upsert_owner(
    db: Session, username: str, password: str, display_name: str = ""
) -> AuthUser:
    username = (username or "").strip()
    if not username or not password:
        raise ValueError("owner 账号和密码都不能为空")
    user = db.scalar(select(AuthUser).where(AuthUser.username == username))
    if user is None:
        user = AuthUser(
            username=username,
            password_hash=hash_password(password),
            role="owner",
            display_name=display_name or username,
        )
        db.add(user)
    else:
        user.role = "owner"
        user.disabled = False
        if display_name:
            user.display_name = display_name
        if not verify_password(password, user.password_hash):
            user.password_hash = hash_password(password)
    db.commit()
    db.refresh(user)
    return user


def bootstrap_owner(settings: Settings) -> None:
    if not settings.auth_owner_username or not settings.auth_owner_password:
        with real_session_factory()() as db:
            exists = db.scalar(
                select(AuthUser.id).where(
                    AuthUser.role == "owner", AuthUser.disabled.is_(False)
                )
            )
        if exists is None:
            logger.warning(
                "AUTH_ENABLED=true 但未配置 AUTH_OWNER_USERNAME / AUTH_OWNER_PASSWORD，站长无法登录"
            )
        return
    try:
        with real_session_factory()() as db:
            upsert_owner(
                db,
                settings.auth_owner_username,
                settings.auth_owner_password,
                settings.auth_owner_display_name,
            )
    except Exception:  # noqa: BLE001 - 初始化失败不挡服务启动，但必须留痕
        logger.exception("初始化站长账号失败")


def authenticate_owner(username: str, password: str) -> AuthContext | None:
    username = (username or "").strip()
    if not username or not password:
        return None
    with real_session_factory()() as db:
        user = db.scalar(select(AuthUser).where(AuthUser.username == username))
        if (
            user is None
            or user.role != "owner"
            or user.disabled
            or not verify_password(password, user.password_hash)
        ):
            return None
        user.last_login_at = _now()
        db.commit()
        return AuthContext(
            id=int(user.id),
            username=user.username,
            role="owner",
            display_name=user.display_name or user.username,
        )


# ---------------------------------------------------------------- 访客账号与配额


def start_guest_session(settings: Settings) -> tuple[str, AuthContext]:
    """为一位新访客建独立 guest 账号 + 会话；不同访客的对话和配额互不影响。"""
    with real_session_factory()() as db:
        now = _now()
        db.execute(delete(AuthSession).where(AuthSession.expires_at < now))
        username = ""
        for _ in range(5):
            candidate = f"guest-{secrets.token_hex(4)}"
            exists = db.scalar(select(AuthUser.id).where(AuthUser.username == candidate))
            if exists is None:
                username = candidate
                break
        if not username:
            raise RuntimeError("生成访客账号失败")
        user = AuthUser(
            username=username,
            password_hash="",
            role="guest",
            display_name="访客",
        )
        db.add(user)
        db.flush()
        token = secrets.token_urlsafe(32)
        db.add(
            AuthSession(
                token_hash=_token_hash(token),
                user_id=user.id,
                created_at=now,
                expires_at=now + timedelta(days=max(1, int(settings.guest_session_days))),
            )
        )
        db.commit()
        return token, AuthContext(
            id=int(user.id), username=username, role="guest", display_name="访客"
        )


_GUEST_USERNAME_RE = re.compile(r"^guest-[0-9a-f]{8}$")


def resume_guest_session(
    username: str | None, settings: Settings
) -> tuple[str, AuthContext] | None:
    """按浏览器里的访客身份 cookie 认回原访客号：退出访客再进不重置当日配额。"""
    if not username or not _GUEST_USERNAME_RE.match(username):
        return None
    try:
        with real_session_factory()() as db:
            user = db.scalar(select(AuthUser).where(AuthUser.username == username))
            if user is None or user.role != "guest" or user.disabled:
                return None
            token = create_session(db, int(user.id), settings.guest_session_days)
            return token, AuthContext(
                id=int(user.id),
                username=user.username,
                role="guest",
                display_name=user.display_name or "访客",
            )
    except SQLAlchemyError as exc:
        logger.exception("恢复访客会话失败")
        raise AuthUnavailable("会话库暂时不可用") from exc


def _usage_day(settings: Settings) -> str:
    return datetime.now(ZoneInfo(settings.app_timezone)).strftime("%Y-%m-%d")


def guest_quota(user_id: int, settings: Settings) -> dict[str, int]:
    limit = max(0, int(settings.guest_assistant_daily_limit))
    with real_session_factory()() as db:
        row = db.scalar(
            select(AuthGuestUsage).where(
                AuthGuestUsage.user_id == user_id,
                AuthGuestUsage.usage_date == _usage_day(settings),
            )
        )
        used = int(row.count) if row is not None else 0
    return {"daily_limit": limit, "used": used, "remaining": max(0, limit - used)}


def consume_guest_assistant(user_id: int, settings: Settings) -> tuple[bool, str]:
    """占用一次访客当日助理额度；返回是否成功与拒绝原因。"""
    limit = max(0, int(settings.guest_assistant_daily_limit))
    global_limit = max(0, int(settings.guest_assistant_global_daily_limit))
    day = _usage_day(settings)
    with _QUOTA_LOCK, real_session_factory()() as db:
        row = db.scalar(
            select(AuthGuestUsage).where(
                AuthGuestUsage.user_id == user_id,
                AuthGuestUsage.usage_date == day,
            )
        )
        used = int(row.count) if row is not None else 0
        if used >= limit:
            return False, f"今日 AI 助理次数已用完（每位访客每天 {limit} 次）"
        total = db.scalar(
            select(func.coalesce(func.sum(AuthGuestUsage.count), 0)).where(
                AuthGuestUsage.usage_date == day
            )
        )
        if int(total or 0) >= global_limit:
            return False, "今天访客体验的 AI 助理次数已用完，请明天再来"
        now = _now()
        if row is None:
            db.add(
                AuthGuestUsage(
                    user_id=user_id, usage_date=day, count=1, updated_at=now
                )
            )
        else:
            row.count = used + 1
            row.updated_at = now
        db.commit()
        return True, ""


def refund_guest_assistant(user_id: int, settings: Settings) -> None:
    """请求在真正开始模型调用前失败时，把刚才占的额度退回去。"""
    day = _usage_day(settings)
    with _QUOTA_LOCK, real_session_factory()() as db:
        row = db.scalar(
            select(AuthGuestUsage).where(
                AuthGuestUsage.user_id == user_id,
                AuthGuestUsage.usage_date == day,
            )
        )
        if row is not None and row.count > 0:
            row.count -= 1
            row.updated_at = _now()
            db.commit()


def me_payload(ctx: AuthContext | None, settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or get_settings()
    if not auth_enabled():
        return {
            "authenticated": True,
            "auth_enabled": False,
            "user": {
                "id": 0,
                "username": "local",
                "role": "owner",
                "display_name": "本地",
            },
            "guest": None,
        }
    if ctx is None:
        return {
            "authenticated": False,
            "auth_enabled": True,
            "user": None,
            "guest": None,
        }
    payload: dict[str, Any] = {
        "authenticated": True,
        "auth_enabled": True,
        "user": {
            "id": ctx.id,
            "username": ctx.username,
            "role": ctx.role,
            "display_name": ctx.display_name,
        },
        "guest": None,
    }
    if ctx.is_guest:
        payload["guest"] = guest_quota(ctx.id, settings)
    return payload


def warm_demo_database() -> None:
    try:
        get_demo_session_factory()
    except Exception:  # noqa: BLE001 - 首次访客到来还会重试
        logger.exception("初始化访客示例库失败")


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


def set_guest_cookie(
    response: Any, username: str, settings: Settings, *, days: int
) -> None:
    """把访客号记在独立的长效 cookie 里：退出访客不清它，重进时按它找回同一位访客。"""
    response.set_cookie(
        key=GUEST_COOKIE_NAME,
        value=username,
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


def _guest_blocked(path: str) -> bool:
    return any(path.startswith(prefix) for prefix in GUEST_BLOCKED_PREFIXES)


def _is_guest_allowed_write(method: str, path: str) -> bool:
    if path.startswith("/api/auth/"):
        return True
    if method != "POST":
        return False
    return path in GUEST_ALLOWED_POST or GUEST_ALLOWED_POST_RE.match(path) is not None


class AuthMiddleware:
    """纯 ASGI 中间件：解析会话、拦截未登录/访客越权，并按身份切换数据库作用域。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or not auth_enabled():
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or "/"
        if not path.startswith("/api/"):
            # 静态资源、SPA 外壳放行；/guest 入口自己处理 cookie
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method") or "GET").upper()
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

        if user is not None and user.is_guest:
            if path.startswith("/api/auth/"):
                pass
            elif _guest_blocked(path):
                await _send_json(scope, receive, send, 403, "访客账号不能访问该接口")
                return
            elif method not in {"GET", "HEAD", "OPTIONS"} and not _is_guest_allowed_write(
                method, path
            ):
                await _send_json(
                    scope, receive, send, 403, "访客账号为只读模式，不能修改数据"
                )
                return

        user_token = _current_user.set(user)
        scope_name = "demo" if user is not None and user.is_guest else "real"
        db_token = set_database_scope(scope_name)
        try:
            if scope_name == "demo":
                try:
                    get_demo_session_factory()
                except Exception:  # noqa: BLE001 - 示例库坏了不能回退到真实库
                    logger.exception("初始化访客示例库失败")
                    await _send_json(scope, receive, send, 503, "访客示例数据暂不可用")
                    return
            await self.app(scope, receive, send)
        finally:
            reset_database_scope(db_token)
            _current_user.reset(user_token)


async def _send_json(
    scope: Scope, receive: Receive, send: Send, status: int, detail: str
) -> None:
    response = JSONResponse({"detail": detail}, status_code=status)
    await response(scope, receive, send)
