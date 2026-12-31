"""标的补登记（提议 → 主人批准）：助手只能提议，主人点确认才写标的表。

约束：
- 提议只检查代码格式、市场（目前只支持 A 股公募 REIT）、是否已在标的池里或已登记，
  然后写一条 pending 记录并返回确认卡；绝不写 securities / security_universe；
  撤销后留下的状态（池子行停用且行业「未知」，有引用时 securities 行也退为「未知」）
  允许再次提议，批准时在原行上重新启用并写回 REIT；启用中、已登记或别的真实行业照旧拒绝；
- 批准 / 拒绝 / 撤销只看记录状态，接口层统一校验主人角色；
- 批准在同一个事务里调用 reit_registry.register_reit_security 写两张表，并把记录改成
  approved（记批准人与时间、security_id）；重复批准返回已有结果，不重复写；
- 过期（24 小时）自动标 expired，过期或已拒绝的记录不能再批；
- 撤销只对「手工补登记、官方同步名单里没有」的标的有效（标的池行行业 REIT 且拼音为空）；
  把池子里那一行停用（行业回退为「未知」，避免下次同步又当成手工 REIT 激活）；
  已建档标的被自选、持仓、研报、估值方案等任何表引用时保留该行（行业回退为「未知」），
  不删，避免历史数据断链；没有被引用才删掉 securities 行。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stock_agent import auth
from stock_agent.database import (
    AuthUser,
    Base,
    Security,
    SecurityRegistrationRequest,
    SecurityUniverse,
    local_owner_id,
    session_user_id,
    utcnow,
)
from stock_agent.reit_registry import (
    is_reit,
    normalize_reit_code,
    register_reit_security,
)
from stock_agent.reit_valuation import ReitValuationError

TTL_HOURS = 24
STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_EXPIRED = "expired"
STATUS_REVOKED = "revoked"
STATUSES = (
    STATUS_PENDING,
    STATUS_APPROVED,
    STATUS_REJECTED,
    STATUS_EXPIRED,
    STATUS_REVOKED,
)
MAX_NAME_CHARS = 128
MAX_REASON_CHARS = 240


class RegistrationError(ValueError):
    """补登记业务错误基类。"""


class RegistrationNotFound(RegistrationError):
    pass


class RegistrationInvalid(RegistrationError):
    pass


class RegistrationConflict(RegistrationError):
    pass


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _iso(value: datetime | None) -> str | None:
    value = _as_utc(value)
    return value.isoformat() if value is not None else None


def _actor(db: Session, ctx: auth.AuthContext | None = None) -> tuple[str, int | None]:
    """当前操作人（用户名, id）；未开启登录或没有账号行时退回本地主人。"""
    actor = ctx if ctx is not None else auth.current_user()
    if actor is not None:
        return actor.username, int(actor.id)
    uid = session_user_id(db)
    if uid is not None:
        user = db.get(AuthUser, int(uid))
        if user is not None:
            return user.username, int(user.id)
        return f"user#{uid}", int(uid)
    owner_id = local_owner_id(db)
    user = db.get(AuthUser, int(owner_id))
    if user is not None:
        return user.username, int(user.id)
    return "owner", int(owner_id)


def current_is_owner(db: Session) -> bool:
    """当前请求 / 会话是不是主人账号（未开启登录时按本地主人算）。"""
    if not auth.auth_enabled():
        return True
    ctx = auth.current_user()
    if ctx is not None:
        return ctx.role == "owner"
    uid = session_user_id(db)
    return uid is not None and int(uid) == int(local_owner_id(db))


def _universe_by_code(
    db: Session, *, market: str, code: str, symbol: str
) -> SecurityUniverse | None:
    row = db.scalar(select(SecurityUniverse).where(SecurityUniverse.symbol == symbol))
    if row is None:
        row = db.scalar(
            select(SecurityUniverse).where(
                SecurityUniverse.market == market, SecurityUniverse.code == code
            )
        )
    return row


def _security_by_code(
    db: Session, *, market: str, code: str, symbol: str
) -> Security | None:
    row = db.scalar(select(Security).where(Security.symbol == symbol))
    if row is None:
        row = db.scalar(
            select(Security).where(Security.market == market, Security.code == code)
        )
    return row


def _is_revoked_universe(row: SecurityUniverse | None) -> bool:
    """撤销补登记后留下的池子行：已停用，且行业已退回「未知」。"""
    return (
        row is not None
        and not row.is_active
        and (row.industry or "").strip() == "未知"
    )


def _is_manual_reit_universe(row: SecurityUniverse | None) -> bool:
    """人工补登记的 REIT 池子行：行业是 REIT 且拼音为空（同步行会写首字母）。"""
    return (
        row is not None
        and is_reit(row.industry)
        and not (row.pinyin or "").strip()
    )


def _refresh_expiry(db: Session, row: SecurityRegistrationRequest) -> bool:
    """待批准超时：标 expired 并落库。返回是否刚改成过期。"""
    if row.status != STATUS_PENDING:
        return False
    expires = _as_utc(row.expires_at)
    if expires is not None and utcnow() >= expires:
        row.status = STATUS_EXPIRED
        row.decided_by = ""
        row.decided_by_user_id = None
        row.decided_at = None
        db.commit()
        db.refresh(row)
        return True
    return False


def _label_industry(row: SecurityRegistrationRequest) -> str:
    return (row.proposed_industry or "REIT").strip().upper() or "REIT"


def request_json(
    db: Session, row: SecurityRegistrationRequest
) -> dict[str, Any]:
    """一条补登记记录的对外字段（设置页与确认卡共用）。"""
    can_revoke = False
    if row.status == STATUS_APPROVED:
        universe = _universe_by_code(
            db, market=row.market, code=row.code, symbol=row.symbol
        )
        can_revoke = _is_manual_reit_universe(universe)
    return {
        "id": int(row.id),
        "market": row.market,
        "code": row.code,
        "symbol": row.symbol,
        "name": row.name,
        "proposed_industry": _label_industry(row),
        "requester": row.requester or "",
        "requester_user_id": row.requester_user_id,
        "conversation_id": row.conversation_id,
        "message_id": row.message_id,
        "reason": row.reason or "",
        "status": row.status,
        "created_at": _iso(row.created_at),
        "expires_at": _iso(row.expires_at),
        "decided_by": row.decided_by or "",
        "decided_at": _iso(row.decided_at),
        "revoked_by": row.revoked_by or "",
        "revoked_at": _iso(row.revoked_at),
        "security_id": row.security_id,
        "can_revoke": can_revoke,
    }


def _normalize_proposal(
    db: Session, *, code: Any, name: Any, market: Any
) -> tuple[str, str, str, str]:
    clean_market = (str(market or "A")).strip().upper() or "A"
    if clean_market != "A":
        raise RegistrationInvalid("目前只支持沪深公募 REIT（市场填 A）")
    raw_code = str(code or "").strip()
    raw_name = " ".join(str(name or "").split())
    if not raw_name:
        raise RegistrationInvalid("标的名称不能为空")
    if len(raw_name) > MAX_NAME_CHARS:
        raise RegistrationInvalid(f"标的名称最多 {MAX_NAME_CHARS} 个字符")
    try:
        parsed_market, clean_code, symbol = normalize_reit_code(raw_code)
    except ReitValuationError as exc:
        raise RegistrationInvalid(str(exc)) from exc
    if parsed_market != "A":
        raise RegistrationInvalid("目前只支持沪深公募 REIT（市场填 A）")
    universe = _universe_by_code(
        db, market=parsed_market, code=clean_code, symbol=symbol
    )
    security = _security_by_code(
        db, market=parsed_market, code=clean_code, symbol=symbol
    )
    revoked_leftover = _is_revoked_universe(universe) and (
        security is None or (security.industry or "").strip() == "未知"
    )
    if not revoked_leftover and (universe is not None or security is not None):
        raise RegistrationInvalid(
            f"代码 {clean_code} 已在标的池里或已登记，不能重复提议补登记"
        )
    return parsed_market, clean_code, symbol, raw_name


def create_request(
    db: Session,
    *,
    code: Any,
    name: Any,
    reason: Any = "",
    market: Any = "A",
    proposed_industry: str = "REIT",
    conversation_id: int | None = None,
    message_id: int | None = None,
    ctx: auth.AuthContext | None = None,
) -> tuple[SecurityRegistrationRequest, bool]:
    """提议补登记：只写一条 pending 记录（同代码已有未过期 pending 时复用）。

    返回 (记录, 是否新建)。不写 securities / security_universe。
    """
    clean_market, clean_code, symbol, clean_name = _normalize_proposal(
        db, code=code, name=name, market=market
    )
    clean_reason = " ".join(str(reason or "").split())[:MAX_REASON_CHARS]
    industry = (str(proposed_industry or "REIT")).strip().upper() or "REIT"
    if industry != "REIT":
        raise RegistrationInvalid("目前只支持推测为 REIT 的补登记")
    requester, requester_id = _actor(db, ctx)
    now = utcnow()
    existing = db.scalars(
        select(SecurityRegistrationRequest)
        .where(
            SecurityRegistrationRequest.symbol == symbol,
            SecurityRegistrationRequest.status == STATUS_PENDING,
        )
        .order_by(SecurityRegistrationRequest.id.desc())
    ).first()
    if existing is not None:
        if not _refresh_expiry(db, existing):
            # 同一代码还在待批准：复用同一条记录，避免重复生成卡片
            if clean_reason and not existing.reason:
                existing.reason = clean_reason
                db.commit()
                db.refresh(existing)
            return existing, False
    row = SecurityRegistrationRequest(
        market=clean_market,
        code=clean_code,
        symbol=symbol,
        name=clean_name,
        proposed_industry=industry,
        requester=requester,
        requester_user_id=requester_id,
        conversation_id=conversation_id,
        message_id=message_id,
        reason=clean_reason,
        status=STATUS_PENDING,
        created_at=now,
        expires_at=now + timedelta(hours=TTL_HOURS),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row, True


def _get(db: Session, request_id: int) -> SecurityRegistrationRequest:
    row = db.get(SecurityRegistrationRequest, int(request_id))
    if row is None:
        raise RegistrationNotFound("补登记记录不存在")
    return row


def list_requests(
    db: Session, *, status: str | None = None, limit: int = 100
) -> list[dict[str, Any]]:
    rows = list(
        db.scalars(
            select(SecurityRegistrationRequest)
            .order_by(SecurityRegistrationRequest.id.desc())
            .limit(max(1, min(limit, 500)))
        ).all()
    )
    for row in rows:
        _refresh_expiry(db, row)
    if status:
        rows = [row for row in rows if row.status == status]
    return [request_json(db, row) for row in rows]


def approve_request(
    db: Session, request_id: int, *, ctx: auth.AuthContext | None = None
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """主人批准：同一事务写两张标的表 + 记录 approved；重复批准不重复写。"""
    row = _get(db, request_id)
    if row.status == STATUS_APPROVED:
        security = db.get(Security, row.security_id) if row.security_id else None
        brief = _brief(security) if security is not None else None
        return request_json(db, row), brief
    if _refresh_expiry(db, row):
        raise RegistrationConflict("补登记提议已过期（超过 24 小时），请重新提议")
    if row.status != STATUS_PENDING:
        raise RegistrationConflict(
            f"这条补登记记录当前是「{row.status}」，只有待批准的记录才能批准"
        )
    if _label_industry(row) != "REIT":
        raise RegistrationInvalid("目前只支持补登记为公募 REIT")
    try:
        security = register_reit_security(
            db,
            code=row.code,
            name=row.name,
            market=row.market or "A",
            commit=False,
        )
    except ReitValuationError as exc:
        db.rollback()
        raise RegistrationInvalid(str(exc)) from exc
    actor, actor_id = _actor(db, ctx)
    row.status = STATUS_APPROVED
    row.decided_by = actor
    row.decided_by_user_id = actor_id
    row.decided_at = utcnow()
    row.security_id = int(security.id)
    db.commit()
    db.refresh(row)
    db.refresh(security)
    return request_json(db, row), _brief(security)


def reject_request(
    db: Session, request_id: int, *, ctx: auth.AuthContext | None = None
) -> dict[str, Any]:
    """主人忽略（拒绝）一条待批准记录；不写标的表。"""
    row = _get(db, request_id)
    if row.status == STATUS_REJECTED:
        return request_json(db, row)
    if _refresh_expiry(db, row):
        raise RegistrationConflict("补登记提议已过期（超过 24 小时）")
    if row.status != STATUS_PENDING:
        raise RegistrationConflict(
            f"这条补登记记录当前是「{row.status}」，只有待批准的记录才能忽略"
        )
    actor, actor_id = _actor(db, ctx)
    row.status = STATUS_REJECTED
    row.decided_by = actor
    row.decided_by_user_id = actor_id
    row.decided_at = utcnow()
    db.commit()
    db.refresh(row)
    return request_json(db, row)


def references_for_security(db: Session, security_id: int) -> list[str]:
    """哪些表还引用着这只标的（自选、持仓、研报、估值方案等所有 security_id 表）。"""
    found: list[str] = []
    for table in Base.metadata.sorted_tables:
        if table.name in {"security_registration_requests", "securities"}:
            continue
        if "security_id" not in table.c:
            continue
        try:
            count = db.scalar(
                select(func.count())
                .select_from(table)
                .where(table.c.security_id == security_id)
            )
        except Exception:  # noqa: BLE001 - 老库可能还没有某张新表
            continue
        if count:
            found.append(table.name)
    return found


def revoke_request(
    db: Session, request_id: int, *, ctx: auth.AuthContext | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """撤销已批准的补登记（只对手工补登记、官方同步名单里没有的标的有效）。"""
    row = _get(db, request_id)
    if row.status == STATUS_REVOKED:
        return request_json(db, row), {
            "revoked": True,
            "already_revoked": True,
            "security_kept": row.security_id is not None,
            "references": [],
        }
    if row.status != STATUS_APPROVED:
        raise RegistrationConflict(
            f"这条补登记记录当前是「{row.status}」，只有已批准的记录才能撤销"
        )
    universe = _universe_by_code(
        db, market=row.market, code=row.code, symbol=row.symbol
    )
    if not _is_manual_reit_universe(universe):
        raise RegistrationInvalid(
            "该标的在官方同步名单里（或不是手工补登记），不能撤销补登记"
        )
    assert universe is not None
    security = db.get(Security, row.security_id) if row.security_id else None
    if security is None:
        security = _security_by_code(
            db, market=row.market, code=row.code, symbol=row.symbol
        )
    refs: list[str] = []
    security_kept = False
    if security is not None:
        refs = references_for_security(db, int(security.id))
        if refs:
            # 有引用：保留 securities 行，只把行业从 REIT 退回「未知」，历史即可继续打开
            security.industry = "未知"
            security_kept = True
        else:
            db.delete(security)
            row.security_id = None
    # 池子行停用；行业退回「未知」避免每日同步把人工 REIT 重新激活
    universe.is_active = False
    universe.industry = "未知"
    universe.updated_at = utcnow()
    actor, _actor_id = _actor(db, ctx)
    row.status = STATUS_REVOKED
    row.revoked_by = actor
    row.revoked_at = utcnow()
    db.commit()
    db.refresh(row)
    return request_json(db, row), {
        "revoked": True,
        "already_revoked": False,
        "security_kept": security_kept,
        "references": refs,
    }


def _brief(security: Security) -> dict[str, Any]:
    return {
        "id": int(security.id),
        "market": security.market,
        "code": security.code,
        "symbol": security.symbol,
        "name": security.name,
        "industry": security.industry,
    }
