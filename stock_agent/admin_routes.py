"""主人管理接口：账号列表、建号、停用/启用、改角色与重置密码。

整个路由挂 require_owner：开启登录后只有 owner 可用，普通账号与测试账号返回 403；
未登录返回 401；本机未启用登录时按本地主人放行。不开放注册。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from stock_agent import accounts, auth
from stock_agent.database import get_db

router = APIRouter(
    prefix="/api/admin/users",
    tags=["admin"],
    dependencies=[Depends(auth.require_owner)],
)

DbSession = Annotated[Session, Depends(get_db)]


class UserCreateIn(BaseModel):
    username: str = ""
    password: str = ""
    role: str = "user"
    display_name: str = ""


class UserUpdateIn(BaseModel):
    disabled: bool | None = None
    role: str | None = None


class PasswordResetIn(BaseModel):
    password: str = ""


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, accounts.AccountNotFound):
        return HTTPException(404, str(exc))
    if isinstance(exc, accounts.AccountConflict):
        return HTTPException(409, str(exc))
    return HTTPException(400, str(exc))


@router.get("")
def list_admin_users(db: DbSession) -> dict:
    users = accounts.list_users(db)
    return {"items": [accounts.user_public(user) for user in users]}


@router.post("", status_code=201)
def create_admin_user(payload: UserCreateIn, db: DbSession) -> dict:
    try:
        user = accounts.create_user(
            db,
            username=payload.username,
            password=payload.password,
            role=payload.role,
            display_name=payload.display_name,
        )
    except (accounts.AccountError, accounts.AccountNotFound) as exc:
        raise _http_error(exc) from exc
    return accounts.user_public(user)


@router.patch("/{user_id}")
def update_admin_user(user_id: int, payload: UserUpdateIn, db: DbSession) -> dict:
    try:
        user = accounts.update_user(
            db, user_id, disabled=payload.disabled, role=payload.role
        )
    except (accounts.AccountError, accounts.AccountNotFound) as exc:
        raise _http_error(exc) from exc
    return accounts.user_public(user)


@router.post("/{user_id}/reset-password")
def reset_admin_user_password(user_id: int, payload: PasswordResetIn, db: DbSession) -> dict:
    try:
        user = accounts.reset_user_password(db, user_id, payload.password)
    except (accounts.AccountError, accounts.AccountNotFound) as exc:
        raise _http_error(exc) from exc
    return {"ok": True, "user": accounts.user_public(user)}
