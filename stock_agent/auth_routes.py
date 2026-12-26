"""账号相关的 HTTP 入口：站长登录、访客一键体验、退出与当前身份。"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel

from stock_agent import auth
from stock_agent.config import Settings, get_settings
from stock_agent.database import real_session_factory

router = APIRouter()


class LoginIn(BaseModel):
    username: str = ""
    password: str = ""


def _cookie_token(request: Request) -> str | None:
    return request.cookies.get(auth.COOKIE_NAME)


def _current(request: Request) -> auth.AuthContext | None:
    try:
        return auth.resolve_session(_cookie_token(request))
    except auth.AuthUnavailable as exc:
        raise HTTPException(503, "服务繁忙，请稍后重试") from exc


def _resume_guest(
    request: Request, settings: Settings
) -> tuple[str, auth.AuthContext] | None:
    try:
        return auth.resume_guest_session(
            request.cookies.get(auth.GUEST_COOKIE_NAME), settings
        )
    except auth.AuthUnavailable as exc:
        raise HTTPException(503, "服务繁忙，请稍后重试") from exc


@router.post("/api/auth/login")
def login(payload: LoginIn) -> JSONResponse:
    settings = get_settings()
    if not auth.auth_enabled():
        raise HTTPException(400, "当前未启用登录")
    ctx = auth.authenticate_owner(payload.username, payload.password)
    if ctx is None:
        raise HTTPException(401, "账号或密码不对")
    with real_session_factory()() as db:
        token = auth.create_session(db, ctx.id, settings.auth_session_days)
    response = JSONResponse(auth.me_payload(ctx, settings))
    auth.set_session_cookie(
        response, token, settings, days=settings.auth_session_days
    )
    return response


@router.post("/api/auth/guest")
def guest_login(request: Request) -> JSONResponse:
    """登录页的「访客体验」：有合法访客会话就复用，否则领一个新访客号。"""
    settings = get_settings()
    if not auth.auth_enabled():
        return JSONResponse(auth.me_payload(None, settings))
    existing = _current(request)
    if existing is not None and existing.is_guest:
        return JSONResponse(auth.me_payload(existing, settings))
    resumed = _resume_guest(request, settings)
    if resumed is not None:
        token, ctx = resumed
        response = JSONResponse(auth.me_payload(ctx, settings))
        auth.set_session_cookie(
            response, token, settings, days=settings.guest_session_days
        )
        return response
    token, ctx = auth.start_guest_session(settings)
    response = JSONResponse(auth.me_payload(ctx, settings))
    auth.set_session_cookie(
        response, token, settings, days=settings.guest_session_days
    )
    auth.set_guest_cookie(
        response, ctx.username, settings, days=settings.guest_session_days
    )
    return response


@router.get("/guest")
def guest_entry(request: Request) -> RedirectResponse:
    """主页「访客体验」直达入口：设好访客 cookie 后 302 进应用。"""
    settings = get_settings()
    base = auth.cookie_path(settings)
    target = "/" if base == "/" else base + "/"
    if not auth.auth_enabled():
        return RedirectResponse(target, status_code=302)
    existing = _current(request)
    if existing is not None and existing.is_guest:
        return RedirectResponse(target, status_code=302)
    resumed = _resume_guest(request, settings)
    if resumed is not None:
        token, _ = resumed
        response = RedirectResponse(target, status_code=302)
        auth.set_session_cookie(
            response, token, settings, days=settings.guest_session_days
        )
        return response
    token, ctx = auth.start_guest_session(settings)
    response = RedirectResponse(target, status_code=302)
    auth.set_session_cookie(
        response, token, settings, days=settings.guest_session_days
    )
    auth.set_guest_cookie(
        response, ctx.username, settings, days=settings.guest_session_days
    )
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
    settings = get_settings()
    if not auth.auth_enabled():
        return auth.me_payload(None, settings)
    return auth.me_payload(auth.current_user(), settings)
