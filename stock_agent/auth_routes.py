"""登录相关的 HTTP 入口：账号密码登录、退出与当前身份。"""

from __future__ import annotations

import threading
import time
from collections import deque

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from stock_agent import auth
from stock_agent.config import get_settings
from stock_agent.database import real_session_factory

router = APIRouter()

# 同一个来源 IP 在窗口期内最多允许连续失败这么多次，超过后返回 429。
LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SECONDS = 300
# 防止被大量来源刷爆内存：超过这个数量的来源只保留最近活跃的。
_MAX_TRACKED_CLIENTS = 1000

_login_failures: dict[str, deque[float]] = {}
_login_lock = threading.Lock()


def reset_login_rate_limit() -> None:
    """清空登录失败计数；测试用，也方便运维在特殊情况下复位。"""
    with _login_lock:
        _login_failures.clear()


def _client_key(request: Request) -> str:
    client = request.client
    return client.host if client and client.host else "unknown"


def _prune(bucket: deque[float], now: float) -> None:
    while bucket and now - bucket[0] >= LOGIN_WINDOW_SECONDS:
        bucket.popleft()


def login_retry_after(key: str, now: float | None = None) -> int:
    """还需等多少秒才能再试；未触发限流返回 0。"""
    now = time.monotonic() if now is None else now
    with _login_lock:
        bucket = _login_failures.get(key)
        if not bucket:
            return 0
        _prune(bucket, now)
        if not bucket:
            _login_failures.pop(key, None)
            return 0
        if len(bucket) < LOGIN_MAX_FAILURES:
            return 0
        return max(1, int(LOGIN_WINDOW_SECONDS - (now - bucket[0])))


def _record_login_failure(key: str) -> None:
    now = time.monotonic()
    with _login_lock:
        bucket = _login_failures.get(key)
        if bucket is None:
            if len(_login_failures) >= _MAX_TRACKED_CLIENTS:
                oldest = next(iter(_login_failures))
                _login_failures.pop(oldest, None)
            bucket = deque()
            _login_failures[key] = bucket
        _prune(bucket, now)
        bucket.append(now)


def _clear_login_failures(key: str) -> None:
    with _login_lock:
        _login_failures.pop(key, None)


class LoginIn(BaseModel):
    username: str = ""
    password: str = ""


def _cookie_token(request: Request) -> str | None:
    return request.cookies.get(auth.COOKIE_NAME)


@router.post("/api/auth/login")
def login(payload: LoginIn, request: Request) -> JSONResponse:
    settings = get_settings()
    if not auth.auth_enabled():
        raise HTTPException(400, "当前未启用登录")
    key = _client_key(request)
    retry_after = login_retry_after(key)
    if retry_after:
        return JSONResponse(
            {"detail": "登录尝试过于频繁，请稍后再试"},
            status_code=429,
            headers={"Retry-After": str(retry_after)},
        )
    ctx = auth.authenticate_user(payload.username, payload.password)
    if ctx is None:
        _record_login_failure(key)
        raise HTTPException(401, "账号或密码不对")
    _clear_login_failures(key)
    with real_session_factory()() as db:
        token = auth.create_session(db, ctx.id, settings.auth_session_days)
    response = JSONResponse(auth.me_payload(ctx))
    auth.set_session_cookie(response, token, settings, days=settings.auth_session_days)
    return response


@router.post("/api/auth/logout")
def logout(request: Request) -> JSONResponse:
    settings = get_settings()
    auth.revoke_session(_cookie_token(request))
    response = JSONResponse({"ok": True})
    auth.clear_session_cookie(response, settings)
    return response


@router.get("/api/auth/me")
def me() -> dict:
    if not auth.auth_enabled():
        return auth.me_payload(None)
    return auth.me_payload(auth.current_user())
