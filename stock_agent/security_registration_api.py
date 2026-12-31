"""标的补登记接口：提议、列表、批准、忽略、撤销；全部只给主人。

路径统一挂在 /api/securities/registration-requests 下：
- 未登录 401；非主人 403（不只靠前端隐藏按钮）；
- 批准在服务端再查一次：主人角色（依赖）、记录仍 pending、未过期（24 小时），
  再在同一事务里写 securities / security_universe 并把记录改成 approved；
- 撤销只对「手工补登记、官方同步名单里没有」的标的有效，有引用时保留 securities 行。
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from stock_agent import auth, security_registration
from stock_agent.database import get_db

router = APIRouter(
    prefix="/api/securities/registration-requests",
    tags=["securities"],
)

DbSession = Annotated[Session, Depends(get_db)]
Owner = Annotated[auth.AuthContext | None, Depends(auth.require_owner)]


class RegistrationProposeIn(BaseModel):
    code: str = ""
    name: str = ""
    reason: str = ""
    market: str = "A"


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, security_registration.RegistrationNotFound):
        return HTTPException(404, str(exc))
    if isinstance(exc, security_registration.RegistrationConflict):
        return HTTPException(409, str(exc))
    if isinstance(exc, security_registration.RegistrationInvalid):
        return HTTPException(422, str(exc))
    return HTTPException(400, str(exc))


@router.get("")
def list_registration_requests(
    db: DbSession, owner: Owner, status: str | None = None
) -> dict[str, Any]:
    _ = owner
    return {"items": security_registration.list_requests(db, status=status)}


@router.post("", status_code=201)
def propose_registration(
    payload: RegistrationProposeIn, db: DbSession, owner: Owner
) -> dict[str, Any]:
    try:
        row, created = security_registration.create_request(
            db,
            code=payload.code,
            name=payload.name,
            reason=payload.reason,
            market=payload.market,
            ctx=owner,
        )
    except security_registration.RegistrationError as exc:
        raise _http_error(exc) from exc
    data = security_registration.request_json(db, row)
    data["created"] = created
    return data


@router.post("/{request_id}/approve")
def approve_registration(
    request_id: int, db: DbSession, owner: Owner
) -> dict[str, Any]:
    try:
        record, security = security_registration.approve_request(
            db, request_id, ctx=owner
        )
    except security_registration.RegistrationError as exc:
        raise _http_error(exc) from exc
    return {"ok": True, "record": record, "security": security}


@router.post("/{request_id}/reject")
def reject_registration(
    request_id: int, db: DbSession, owner: Owner
) -> dict[str, Any]:
    try:
        record = security_registration.reject_request(db, request_id, ctx=owner)
    except security_registration.RegistrationError as exc:
        raise _http_error(exc) from exc
    return {"ok": True, "record": record}


@router.post("/{request_id}/revoke")
def revoke_registration(
    request_id: int, db: DbSession, owner: Owner
) -> dict[str, Any]:
    try:
        record, result = security_registration.revoke_request(
            db, request_id, ctx=owner
        )
    except security_registration.RegistrationError as exc:
        raise _http_error(exc) from exc
    return {"ok": True, "record": record, "result": result}
