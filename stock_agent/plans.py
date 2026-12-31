"""按记忆维护「当前计划」与「阻碍」。

计划引擎按半小时跑一次（事实摘要没变就不调模型）：
- 系统确定性检查授权/数据源问题（缺模型密钥、数据源整组挂了、iFinD 额度用完/凭据读不到）；
- 模型按「个人记忆 + 持仓/自选/判断点/公告/找股候选」更新当前计划，并给出需要用户确认的
  「操作意见」或「待补充」阻碍。
阻碍只进今天页待办，不自动下单，也不替用户改任何业务数据。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stock_agent import connections
from stock_agent.app_settings import resolve_llm
from stock_agent.config import Settings, get_settings
from stock_agent.connections import llm_configured
from stock_agent.database import (
    ACCOUNT_REAL,
    CHECKPOINT_ALERT_PREFIX,
    RESEARCH_ALERT_PREFIX,
    AgentBlocker,
    AgentPlan,
    Alert,
    AlertAck,
    AppSetting,
    CandidateBrief,
    Checkpoint,
    JobRun,
    Security,
    SentinelCandidate,
    SessionLocal,
    Trade,
    TriggerEvent,
    TriggerEventAck,
    UserSetting,
    ValuationMetric,
    bind_owner_scope,
    get_user_setting,
)
from stock_agent.memory_document import effective_content
from stock_agent.repository import list_watchlist
from stock_agent.trades import positions

logger = logging.getLogger(__name__)

PLAN_STATUSES = ("active", "done", "dropped")
BLOCKER_KINDS = ("authorization", "operation", "info")
BLOCKER_KIND_LABELS = {
    "authorization": "授权",
    "operation": "操作意见",
    "info": "待补充",
}
MAX_ACTIVE_PLANS = 8
MAX_PLAN_DRAFTS = 12
MAX_BLOCKER_DRAFTS = 6
MAX_TITLE = 200
MAX_DETAIL = 1200
MAX_REASON = 600
MAX_ACTION_HINT = 200
MAX_MEMORY_CHARS = 6000
# 用户处理过（知道了 / 不用了）的模型阻碍，抖动期内不立刻重建
BLOCKER_COOLDOWN_HOURS = 24
# 系统类阻碍被用户点掉后，仍是问题的话隔一天再提醒
SYSTEM_REMIND_HOURS = 24
# iFinD 凭据探测走知识库会留审计记录，最多 6 小时探一次
IFIND_CRED_PROBE_KEY = "ifind_cred_probe_at"
IFIND_CRED_PROBE_SECONDS = 6 * 3600
IFIND_CRED_FP = "system:auth:ifind-credential"
# 模型未配置的系统阻碍指纹；配置好模型服务后读取列表时不再展示这条旧卡
MODEL_AUTH_FP = "system:auth:ark"
DIGEST_KEY = "agent_plan_digest"

_lock = threading.Lock()


class PlanError(RuntimeError):
    """生成计划失败（模型调用/输出异常）。"""


def _aware(stamp: datetime | None) -> datetime | None:
    if stamp is not None and stamp.tzinfo is None:
        return stamp.replace(tzinfo=UTC)
    return stamp


def _iso(stamp: datetime | None) -> str:
    aware = _aware(stamp)
    return aware.isoformat() if aware is not None else ""


def _clip(text: Any, limit: int) -> str:
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "…"


def _today() -> str:
    from zoneinfo import ZoneInfo

    return datetime.now(UTC).astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()


def _security_of(db: Session, security_id: int | None) -> Security | None:
    return db.get(Security, security_id) if security_id is not None else None


def plan_json(row: AgentPlan, security: Security | None = None) -> dict[str, Any]:
    if security is None:
        security = getattr(row, "security", None)
    return {
        "id": row.id,
        "security_id": row.security_id,
        "security_name": security.name if security else "",
        "security_symbol": security.symbol if security else "",
        "title": row.title or "",
        "detail": row.detail or "",
        "reason": row.reason or "",
        "status": row.status,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def blocker_json(row: AgentBlocker, security: Security | None = None) -> dict[str, Any]:
    if security is None:
        security = getattr(row, "security", None)
    return {
        "id": row.id,
        "plan_id": row.plan_id,
        "security_id": row.security_id,
        "security_name": security.name if security else "",
        "security_symbol": security.symbol if security else "",
        "kind": row.kind,
        "kind_label": BLOCKER_KIND_LABELS.get(row.kind, "阻碍"),
        "source": row.source,
        "title": row.title or "",
        "detail": row.detail or "",
        "action_hint": row.action_hint or "",
        "status": row.status,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "resolved_at": _iso(row.resolved_at),
    }


def list_plans(db: Session, status: str = "active") -> list[dict[str, Any]]:
    rows = db.scalars(
        select(AgentPlan)
        .where(AgentPlan.status == status)
        .order_by(AgentPlan.updated_at.desc(), AgentPlan.id.desc())
    ).all()
    return [plan_json(row, _security_of(db, row.security_id)) for row in rows]


def get_plan(db: Session, plan_id: int) -> dict[str, Any] | None:
    row = db.get(AgentPlan, plan_id)
    if row is None:
        return None
    return plan_json(row, _security_of(db, row.security_id))


def get_blocker(db: Session, blocker_id: int) -> dict[str, Any] | None:
    row = db.get(AgentBlocker, blocker_id)
    if row is None:
        return None
    return blocker_json(row, _security_of(db, row.security_id))


def list_open_blockers(
    db: Session, settings: Settings | None = None
) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(AgentBlocker)
        .where(AgentBlocker.status == "open")
        .order_by(AgentBlocker.id.desc())
    ).all()
    # 配置成功后库里旧的「还没有配置研究模型授权」可能还没被同步关闭；
    # 读列表时按当前配置过滤掉，避免新用户配好了还看到旧阻碍卡。
    if settings is not None and llm_configured(settings):
        rows = [row for row in rows if row.fingerprint != MODEL_AUTH_FP]
    # 授权/系统阻碍排前面，其余按时间倒序
    order = {"authorization": 0, "operation": 1, "info": 2}
    rows = sorted(rows, key=lambda row: (order.get(row.kind, 9), -row.id))
    return [blocker_json(row, _security_of(db, row.security_id)) for row in rows]


def _stored_digest(db: Session) -> str:
    row = get_user_setting(db, DIGEST_KEY)
    return (row.value or "").strip() if row is not None else ""


def _set_digest(db: Session, digest: str) -> None:
    row = get_user_setting(db, DIGEST_KEY)
    if row is None:
        db.add(UserSetting(key=DIGEST_KEY, value=digest))
    else:
        row.value = digest


# ---------------------------------------------------------------- 确定性系统阻碍


def _ifind_credential_error(db: Session, settings: Settings) -> tuple[str, str]:
    """探一次 iFinD 凭据：返回 (错误信息, 探测状态 skip/throttled/probed)。

    没有配置知识库令牌文件/环境变量时跳过；走知识库读取本身会留审计记录，
    所以最多 6 小时探一次（成功会进进程缓存，失败也不会每半小时打一次网络）。
    """
    if connections.ifind_token(settings):
        return "", "skip"
    path = settings.kb_mcp_token_file
    has_token_file = bool(path and path.exists())
    if not has_token_file and not os.getenv("KB_MCP_TOKEN"):
        return "", "skip"
    now = datetime.now(UTC)
    row = db.get(AppSetting, IFIND_CRED_PROBE_KEY)
    if row is not None and row.value:
        try:
            last = datetime.fromisoformat(row.value)
        except ValueError:
            last = None
        if last is not None:
            last = _aware(last)
            if last is not None and (now - last).total_seconds() < IFIND_CRED_PROBE_SECONDS:
                return "", "throttled"
    error = ""
    try:
        from stock_agent.sources import kb

        status = kb.secret_status(settings.kb_secret_name)
        error = str(status.get("error") or "").strip()
        if not error and not status.get("has_value"):
            error = "密钥库里没有可用的 iFinD 凭据"
    except Exception as exc:  # noqa: BLE001 - 读取失败本身就是一种授权阻碍
        error = f"读取 iFinD 授权凭据失败：{type(exc).__name__}"
    if row is None:
        db.add(AppSetting(key=IFIND_CRED_PROBE_KEY, value=now.isoformat()))
    else:
        row.value = now.isoformat()
    return error, "probed"


def collect_system_blockers(db: Session, settings: Settings) -> tuple[list[dict[str, Any]], bool]:
    """系统能确定性判断的阻碍：模型密钥、数据源、iFinD 凭据/额度。

    返回 (阻碍列表, 凭据探测是否被节流)。被节流时调用方不能顺手把旧的凭据阻碍关掉。
    """
    drafts: list[dict[str, Any]] = []
    if not llm_configured(settings):
        drafts.append(
            {
                "fingerprint": MODEL_AUTH_FP,
                "kind": "authorization",
                "title": "还没有配置研究模型授权",
                "detail": (
                    "未配置模型服务（在设置 → 连接里配置，或设置 ARK_API_KEY），"
                    "智能体无法整理记忆、生成计划和今日推荐，这些功能已暂停。"
                ),
                "action_hint": "去设置检查模型配置",
            }
        )
    try:
        from stock_agent import datasource

        report = datasource.status(db)
        if report.get("status") == "down":
            groups = "、".join(report.get("down_groups") or []) or "数据源"
            fingerprint = "system:info:datasource:" + hashlib.sha256(
                groups.encode("utf-8")
            ).hexdigest()[:16]
            drafts.append(
                {
                    "fingerprint": fingerprint,
                    "kind": "info",
                    "title": f"数据源不可用：{groups}",
                    "detail": str(
                        report.get("message") or "数据源体检整组失败，相关数据暂时取不到。"
                    ),
                    "action_hint": "去设置检查数据源",
                }
            )
    except Exception as exc:  # noqa: BLE001 - 体检读不到不该挡住计划引擎
        logger.warning("读取数据源状态失败：%s", exc)

    try:
        from stock_agent.sources import ifind

        if ifind.daily_remaining() <= 0:
            drafts.append(
                {
                    "fingerprint": "system:auth:ifind-quota",
                    "kind": "authorization",
                    "title": "iFinD 今日调用额度已用完",
                    "detail": "依赖 iFinD 的数据（行业分类等）今天不再更新，次日自动恢复。",
                    "action_hint": "等次日恢复，或检查调用上限",
                }
            )
    except Exception as exc:  # noqa: BLE001
        logger.debug("读取 iFinD 额度失败：%s", exc)

    error, probe_state = _ifind_credential_error(db, settings)
    if error:
        drafts.append(
            {
                "fingerprint": IFIND_CRED_FP,
                "kind": "authorization",
                "title": "iFinD 授权凭据读取失败",
                "detail": _clip(error, MAX_DETAIL),
                "action_hint": "到密钥库重新授权 ifind-auth-token 并更新令牌",
            }
        )
    return drafts, probe_state == "throttled"


def _sync_system_blockers(db: Session, settings: Settings) -> None:
    """把系统类阻碍同步成库里的 open 行；已有且仍成立就更新，不再成立就关闭。"""
    now = datetime.now(UTC)
    drafts, throttled = collect_system_blockers(db, settings)
    current_fps = {draft["fingerprint"] for draft in drafts}
    rows = db.scalars(select(AgentBlocker).where(AgentBlocker.source == "system")).all()
    existing = {row.fingerprint: row for row in rows}
    for draft in drafts:
        fingerprint = draft["fingerprint"]
        row = existing.get(fingerprint)
        if row is None:
            db.add(
                AgentBlocker(
                    source="system",
                    kind=draft["kind"],
                    title=draft["title"][:MAX_TITLE],
                    detail=draft["detail"][:MAX_DETAIL],
                    action_hint=draft["action_hint"][:MAX_ACTION_HINT],
                    fingerprint=fingerprint,
                    status="open",
                    created_at=now,
                    updated_at=now,
                )
            )
            continue
        row.kind = draft["kind"]
        row.title = draft["title"][:MAX_TITLE]
        row.detail = draft["detail"][:MAX_DETAIL]
        row.action_hint = draft["action_hint"][:MAX_ACTION_HINT]
        row.updated_at = now
        if row.status != "open":
            resolved = _aware(row.resolved_at)
            if resolved is None or now - resolved >= timedelta(hours=SYSTEM_REMIND_HOURS):
                row.status = "open"
                row.resolved_at = None
    for fingerprint, row in existing.items():
        if row.status != "open" or fingerprint in current_fps:
            continue
        if throttled and fingerprint == IFIND_CRED_FP:
            # 本轮没重新探测凭据，不因为「这轮没结论」就把提示关掉
            continue
        row.status = "done"
        row.resolved_at = now
        row.updated_at = now
    db.commit()


# ---------------------------------------------------------------- 事实与摘要


def _recent_trades(db: Session, limit: int = 10) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(Trade)
        .where(Trade.account == ACCOUNT_REAL)
        .order_by(Trade.trade_date.desc(), Trade.id.desc())
        .limit(limit)
    ).all()
    return [
        {
            "date": row.trade_date,
            "side": row.side,
            "name": row.name,
            "market": row.market,
            "code": row.code,
            "price": row.price,
            "shares": row.shares,
            "reason": _clip(row.reason, 80),
        }
        for row in rows
    ]


def _watchlist_facts(db: Session, limit: int = 30) -> list[dict[str, Any]]:
    items = list_watchlist(db)
    with_note = [item for item in items if (item.thesis_note or "").strip()]
    without_note = [item for item in items if not (item.thesis_note or "").strip()]
    without_note.sort(key=lambda item: item.id or 0, reverse=True)
    selected = [*with_note[:20], *without_note[: max(0, limit - 20)]][:limit]
    result: list[dict[str, Any]] = []
    for item in selected:
        security = item.security
        result.append(
            {
                "market": security.market,
                "code": security.code,
                "name": security.name,
                "industry": security.industry,
                "note": _clip(item.thesis_note, 120),
            }
        )
    return result


def _open_checkpoints(db: Session, limit: int = 20) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(Checkpoint)
        .where(Checkpoint.status == "open")
        .order_by(Checkpoint.needs_review.desc(), Checkpoint.id.desc())
        .limit(limit)
    ).all()
    result: list[dict[str, Any]] = []
    for row in rows:
        security = db.get(Security, row.security_id)
        result.append(
            {
                "market": security.market if security else "",
                "code": security.code if security else "",
                "name": security.name if security else "",
                "kind": row.kind,
                "text": _clip(row.text, 100),
                "needs_review": bool(row.needs_review),
                "due_at": _iso(row.due_at),
            }
        )
    return result


def _unhandled_alerts(db: Session, limit: int = 10) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(Alert)
        .where(
            ~select(AlertAck.alert_id).where(AlertAck.alert_id == Alert.id).exists()
        )
        .order_by(Alert.created_at.desc(), Alert.id.desc())
        .limit(limit)
    ).all()
    result: list[dict[str, Any]] = []
    for row in rows:
        security = db.get(Security, row.security_id)
        if (row.fingerprint or "").startswith(CHECKPOINT_ALERT_PREFIX):
            kind = "checkpoint"
        elif (row.fingerprint or "").startswith(RESEARCH_ALERT_PREFIX):
            kind = "research"
        elif row.document_id is None:
            kind = "valuation"
        else:
            kind = "notice"
        result.append(
            {
                "kind": kind,
                "level": row.level,
                "market": security.market if security else "",
                "code": security.code if security else "",
                "name": security.name if security else "",
                "title": _clip(row.title, 100),
                "created_at": _iso(row.created_at),
            }
        )
    return result


def _pending_trigger_events(db: Session, limit: int = 5) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(TriggerEvent)
        .where(
            ~select(TriggerEventAck.event_id)
            .where(TriggerEventAck.event_id == TriggerEvent.id)
            .exists()
        )
        .order_by(TriggerEvent.created_at.desc(), TriggerEvent.id.desc())
        .limit(limit)
    ).all()
    result: list[dict[str, Any]] = []
    for row in rows:
        security = db.get(Security, row.security_id)
        result.append(
            {
                "market": security.market if security else "",
                "code": security.code if security else "",
                "name": security.name if security else "",
                "title": _clip(row.title, 100),
                "observed_price": row.observed_price,
                "target_price": row.target_price,
                "direction": row.direction,
                "created_at": _iso(row.created_at),
            }
        )
    return result


def latest_candidates(db: Session, per_market: int = 4) -> list[dict[str, Any]]:
    """找股最新一次扫描的前几名（A / HK），带一句话。"""
    briefs = {
        (row.market, row.code): row.sentence
        for row in db.scalars(select(CandidateBrief)).all()
    }
    items: list[dict[str, Any]] = []
    for market in ("A", "HK"):
        scan_date = db.scalar(
            select(func.max(SentinelCandidate.scan_date)).where(
                SentinelCandidate.market == market
            )
        )
        if not scan_date:
            continue
        rows = db.scalars(
            select(SentinelCandidate)
            .where(
                SentinelCandidate.market == market,
                SentinelCandidate.scan_date == scan_date,
            )
            .order_by(SentinelCandidate.rank.asc(), SentinelCandidate.id.asc())
            .limit(per_market)
        ).all()
        for row in rows:
            items.append(
                {
                    "market": row.market,
                    "code": row.code,
                    "name": row.name,
                    "industry": row.industry,
                    "score": row.score,
                    "total": row.total,
                    "brief": _clip(briefs.get((row.market, row.code)), 80),
                    "scan_date": scan_date,
                }
            )
    return items


def _research_project_facts(db: Session, limit: int = 10) -> list[dict[str, Any]]:
    """当前账号的研究项目摘要：计划引擎据此知道哪些票正在研究、什么时候复核。"""
    from stock_agent import research

    try:
        projects = research.list_projects(db)
    except Exception as exc:  # noqa: BLE001 - 研究项目读不到不挡计划
        logger.warning("计划读取研究项目失败：%s", exc)
        return []
    items: list[dict[str, Any]] = []
    for row in projects[:limit]:
        security = row.get("security") or {}
        counts = row.get("counts") or {}
        items.append(
            {
                "market": security.get("market", ""),
                "code": security.get("code", ""),
                "name": security.get("name", ""),
                "status": row.get("status", ""),
                "status_label": row.get("status_label", ""),
                "next_review_date": row.get("next_review_date"),
                "last_researched_at": row.get("last_researched_at"),
                "materials": counts.get("materials", 0),
                "steps_done": counts.get("steps_done", 0),
                "steps_total": counts.get("steps_total", 0),
                "watch_items": counts.get("watch_items", 0),
                "note_chars": counts.get("note_chars", 0),
            }
        )
    return items


def collect_plan_facts(db: Session, settings: Settings | None = None) -> dict[str, Any]:
    """给计划引擎的事实快照：只读、确定性，不调模型。"""
    settings = settings or get_settings()
    memory_full = ""
    try:
        memory_full = effective_content(db)
    except Exception as exc:  # noqa: BLE001 - 记忆读不出来不挡计划
        logger.warning("计划读取记忆失败：%s", exc)
    holding_rows: list[dict[str, Any]] = []
    try:
        for row in positions(db):
            if (row.get("shares") or 0) <= 0:
                continue
            holding_rows.append(
                {
                    "market": row.get("market", ""),
                    "code": row.get("code", ""),
                    "name": row.get("name", ""),
                    "shares": row.get("shares"),
                    "avg_cost": row.get("avg_cost"),
                    "first_buy_date": row.get("first_buy_date", ""),
                    "note": _clip(row.get("note"), 60),
                }
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("计划读取持仓失败：%s", exc)
    try:
        valuation_as_of = db.scalar(select(func.max(ValuationMetric.as_of))) or ""
    except Exception:  # noqa: BLE001
        valuation_as_of = ""
    scan_dates: dict[str, str] = {}
    for market in ("A", "HK"):
        try:
            scan_date = db.scalar(
                select(func.max(SentinelCandidate.scan_date)).where(
                    SentinelCandidate.market == market
                )
            )
            if scan_date:
                scan_dates[market] = scan_date
        except Exception:  # noqa: BLE001
            pass
    facts: dict[str, Any] = {
        "memory": memory_full[:MAX_MEMORY_CHARS],
        "memory_digest": hashlib.sha256(memory_full.encode("utf-8")).hexdigest(),
        "positions": holding_rows,
        "watchlist": _watchlist_facts(db),
        "open_checkpoints": _open_checkpoints(db),
        "unhandled_alerts": _unhandled_alerts(db),
        "trigger_events": _pending_trigger_events(db),
        "candidates": latest_candidates(db),
        "recent_trades": _recent_trades(db),
        "research_projects": _research_project_facts(db),
        "data_as_of": {
            "valuation": valuation_as_of,
            "candidate_scan": scan_dates,
        },
    }
    return facts


def facts_digest(facts: dict[str, Any]) -> str:
    raw = json.dumps(facts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 应用模型输出


def _resolve_security(
    sec_map: dict[tuple[str, str], Security], market: str, code: str
) -> Security | None:
    return sec_map.get(((market or "").strip().upper(), (code or "").strip()))


def known_stocks_of(facts: dict[str, Any]) -> set[tuple[str, str]]:
    """事实快照里出现过的股票（含找股候选，不一定已建档为 Security）。"""
    known: set[tuple[str, str]] = set()
    for key in (
        "positions",
        "watchlist",
        "open_checkpoints",
        "unhandled_alerts",
        "trigger_events",
        "candidates",
        "recent_trades",
    ):
        for row in facts.get(key) or []:
            market = str(row.get("market") or "").strip().upper()
            code = str(row.get("code") or "").strip()
            if market and code:
                known.add((market, code))
    return known


def _apply_plan_update(
    db: Session,
    result: Any,
    *,
    now: datetime,
    known_stocks: set[tuple[str, str]] | None = None,
) -> dict[str, int]:
    """把模型给的完整 plans / blockers 落库；返回创建/更新/关闭计数。"""
    sec_map = {
        (row.market, row.code): row for row in db.scalars(select(Security)).all()
    }
    existing_plans = {row.id: row for row in db.scalars(select(AgentPlan)).all()}
    active_before = [row for row in existing_plans.values() if row.status == "active"]
    stats = {"plans_created": 0, "plans_updated": 0, "plans_dropped": 0, "blockers_open": 0}

    drafts = list(getattr(result, "plans", []) or [])
    touched_plan_ids: set[int] = set()
    active_kept = 0
    if drafts:
        for draft in drafts[:MAX_PLAN_DRAFTS]:
            title = _clip(getattr(draft, "title", ""), MAX_TITLE)
            if not title:
                continue
            status = getattr(draft, "status", "active") or "active"
            if status not in PLAN_STATUSES:
                status = "active"
            row = existing_plans.get(getattr(draft, "id", None))
            security: Security | None = None
            if row is not None and row.security_id is not None:
                security = db.get(Security, row.security_id)
            if security is None:
                security = _resolve_security(
                    sec_map,
                    getattr(draft, "market", ""),
                    getattr(draft, "code", ""),
                )
            if row is None:
                if getattr(draft, "id", None) is not None:
                    continue  # 指向不存在的旧计划：不凭空造
                known = known_stocks or set()
                draft_market = str(getattr(draft, "market", "") or "").strip().upper()
                draft_code = str(getattr(draft, "code", "") or "").strip()
                if security is None and (draft_market, draft_code) not in known:
                    continue  # 既没建档也不在事实快照里：不凭空造
                if status != "active":
                    continue
                if active_kept >= MAX_ACTIVE_PLANS:
                    continue
                row = AgentPlan(
                    security_id=security.id if security is not None else None,
                    title=title,
                    detail=_clip(getattr(draft, "detail", ""), MAX_DETAIL),
                    reason=_clip(getattr(draft, "reason", ""), MAX_REASON),
                    status="active",
                    created_at=now,
                    updated_at=now,
                )
                db.add(row)
                db.flush()
                existing_plans[row.id] = row
                stats["plans_created"] += 1
                active_kept += 1
                touched_plan_ids.add(row.id)
                continue
            if status == "active":
                if active_kept >= MAX_ACTIVE_PLANS and row.status != "active":
                    continue
                active_kept += 1
            row.title = title
            row.detail = _clip(getattr(draft, "detail", ""), MAX_DETAIL)
            row.reason = _clip(getattr(draft, "reason", ""), MAX_REASON)
            if status != "active" or row.status == "active":
                row.status = status
            row.updated_at = now
            stats["plans_updated"] += 1
            touched_plan_ids.add(row.id)
        # 模型给了完整列表：没有被返回的旧生效计划归档为 dropped
        for row in active_before:
            if row.id not in touched_plan_ids and row.status == "active":
                row.status = "dropped"
                row.updated_at = now
                stats["plans_dropped"] += 1

    # ---- 阻碍：只处理模型给出的 operation / info，系统授权类不碰
    existing_blockers = list(db.scalars(select(AgentBlocker)).all())
    by_id = {row.id: row for row in existing_blockers}
    by_fp = {row.fingerprint: row for row in existing_blockers}
    open_agent = [
        row
        for row in existing_blockers
        if row.source == "agent" and row.status == "open"
    ]
    blocker_drafts = list(getattr(result, "blockers", []) or [])
    if blocker_drafts or drafts:
        kept_ids: set[int] = set()
        for draft in blocker_drafts[:MAX_BLOCKER_DRAFTS]:
            title = _clip(getattr(draft, "title", ""), MAX_TITLE)
            kind = getattr(draft, "kind", "operation") or "operation"
            if not title or kind not in ("operation", "info"):
                continue
            security = _resolve_security(
                sec_map,
                getattr(draft, "market", ""),
                getattr(draft, "code", ""),
            )
            market = (getattr(draft, "market", "") or "").strip()
            code = (getattr(draft, "code", "") or "").strip()
            if (market or code) and security is None:
                if (market.upper(), code) not in (known_stocks or set()):
                    continue  # 指向不存在的票：不凭空造
            plan_id = None
            if security is not None:
                plan_row = db.scalar(
                    select(AgentPlan)
                    .where(
                        AgentPlan.security_id == security.id,
                        AgentPlan.status == "active",
                    )
                    .order_by(AgentPlan.updated_at.desc())
                )
                plan_id = plan_row.id if plan_row is not None else None
            fingerprint = hashlib.sha256(
                f"agent:{kind}|{security.id if security else 0}|{title}".encode()
            ).hexdigest()
            row = by_id.get(getattr(draft, "id", None))
            if row is not None and row.source != "agent":
                row = None
            if row is None:
                row = by_fp.get(fingerprint)
            detail = _clip(getattr(draft, "detail", ""), MAX_DETAIL)
            action_hint = _clip(getattr(draft, "action_hint", ""), MAX_ACTION_HINT)
            if row is not None:
                if row.status in ("done", "dismissed"):
                    resolved = _aware(row.resolved_at)
                    if resolved is not None and now - resolved < timedelta(
                        hours=BLOCKER_COOLDOWN_HOURS
                    ):
                        continue  # 用户刚处理过，先不重复打扰
                    row.status = "open"
                    row.resolved_at = None
                row.kind = kind
                row.plan_id = plan_id if plan_id is not None else row.plan_id
                row.security_id = security.id if security else row.security_id
                row.title = title
                row.detail = detail
                row.action_hint = action_hint
                row.updated_at = now
                kept_ids.add(row.id)
                continue
            row = AgentBlocker(
                source="agent",
                kind=kind,
                plan_id=plan_id,
                security_id=security.id if security else None,
                title=title,
                detail=detail,
                action_hint=action_hint,
                fingerprint=fingerprint,
                status="open",
                created_at=now,
                updated_at=now,
            )
            db.add(row)
            db.flush()
            by_id[row.id] = row
            by_fp[fingerprint] = row
            kept_ids.add(row.id)
        # 模型不再返回的旧操作意见自动关闭（条件已不成立）
        for row in open_agent:
            if row.id not in kept_ids:
                row.status = "done"
                row.resolved_at = now
                row.updated_at = now

    stats["blockers_open"] = len(
        [row for row in by_id.values() if row.source == "agent" and row.status == "open"]
    )
    return stats


def refresh_plans(
    db: Session,
    *,
    settings: Settings | None = None,
    client: Any = None,
    force: bool = False,
) -> dict[str, Any]:
    """刷新系统类阻碍并按事实/记忆更新计划与操作意见。"""
    settings = settings or get_settings()
    if not _lock.acquire(blocking=False):
        return {
            "updated": False,
            "skipped": "busy",
            "plans": list_plans(db),
            "blockers": list_open_blockers(db, settings),
        }
    try:
        _sync_system_blockers(db, settings)
        resolved = resolve_llm(db, "background", settings) if client is None else None
        if client is None and not resolved.configured:
            return {
                "updated": False,
                "skipped": "no-key",
                "plans": list_plans(db),
                "blockers": list_open_blockers(db, settings),
            }
        facts = collect_plan_facts(db, settings)
        digest = facts_digest(facts)
        if not force and _stored_digest(db) == digest:
            return {
                "updated": False,
                "skipped": "unchanged",
                "plans": list_plans(db),
                "blockers": list_open_blockers(db, settings),
            }
        current_plans = list_plans(db, status="active")
        open_agent = [
            blocker_json(row, _security_of(db, row.security_id))
            for row in db.scalars(
                select(AgentBlocker).where(
                    AgentBlocker.source == "agent",
                    AgentBlocker.status == "open",
                )
            ).all()
        ]
        payload = {
            "memory": facts["memory"],
            "facts": {key: value for key, value in facts.items() if key != "memory"},
            "current_plans": current_plans,
            "open_blockers": open_agent,
            "today": _today(),
        }
        if client is None:
            from stock_agent.agent import ArkResearchClient

            client = ArkResearchClient(
                settings,
                model=resolved.model,
                effort=resolved.effort,
                llm=resolved,
            )
        try:
            result = client.update_plans(payload)
        except (ValueError, RuntimeError) as exc:
            raise PlanError(f"生成计划失败：{exc}") from exc
        plans_out = list(getattr(result, "plans", []) or [])
        blockers_out = list(getattr(result, "blockers", []) or [])
        if not plans_out and not blockers_out:
            # 模型什么都没给：不把已有计划清空，记为无需改动，避免反复白跑
            _set_digest(db, digest)
            db.commit()
            return {
                "updated": False,
                "skipped": "no-change",
                "plans": list_plans(db),
                "blockers": list_open_blockers(db, settings),
            }
        now = datetime.now(UTC)
        stats = _apply_plan_update(
            db, result, now=now, known_stocks=known_stocks_of(facts)
        )
        summary = _clip(getattr(result, "change_summary", ""), 200)
        _set_digest(db, digest)
        db.commit()
        return {
            "updated": True,
            "skipped": "",
            "change_summary": summary,
            "stats": stats,
            "plans": list_plans(db),
            "blockers": list_open_blockers(db, settings),
        }
    finally:
        _lock.release()


def run_scheduled_plans(settings: Settings | None = None) -> dict[str, Any]:
    """调度器入口：独立会话跑一次并记一条 job_runs，不抛异常。"""
    settings = settings or get_settings()
    db = SessionLocal()
    bind_owner_scope(db)
    run = JobRun(job_name="agent_plan")
    db.add(run)
    db.commit()
    run_id = run.id
    status = "success"
    detail = ""
    try:
        result = refresh_plans(db, settings=settings)
        skipped = str(result.get("skipped") or "")
        if result.get("updated"):
            stats = result.get("stats") or {}
            summary = str(result.get("change_summary") or "").strip()
            base = (
                f"已更新计划：新 {stats.get('plans_created', 0)} / 改 "
                f"{stats.get('plans_updated', 0)} / 归档 {stats.get('plans_dropped', 0)}"
            )
            detail = f"{base}。{summary}" if summary else base
        elif skipped == "unchanged":
            detail = "事实没有变化，已跳过"
        elif skipped == "no-change":
            detail = "模型判断无需修改"
        elif skipped == "busy":
            detail = "已有计划任务在进行，本轮跳过"
        elif skipped == "no-key":
            detail = "未配置模型密钥，跳过生成计划（已记录授权阻碍）"
        else:
            detail = skipped or "已跳过"
        return result
    except Exception as exc:  # noqa: BLE001 - 定时任务失败只记录，下一轮再试
        logger.exception("定时生成计划失败")
        status = "failed"
        detail = str(exc)[:500]
        db.rollback()
        return {"updated": False, "skipped": "error"}
    finally:
        try:
            row = db.get(JobRun, run_id)
            if row is not None:
                row.status = status
                row.detail = detail[:500]
                row.finished_at = datetime.now(UTC)
                db.commit()
        except Exception:  # noqa: BLE001 - 记录失败不掩盖结果
            logger.exception("记录计划任务失败")
            db.rollback()
        db.close()


def resolve_blocker(db: Session, blocker_id: int, status: str) -> dict[str, Any]:
    """用户处理阻碍：done=知道了，dismissed=不用了。"""
    if status not in ("done", "dismissed"):
        raise ValueError("状态只能是 done 或 dismissed")
    row = db.get(AgentBlocker, blocker_id)
    if row is None:
        raise LookupError("这条阻碍不存在")
    now = datetime.now(UTC)
    row.status = status
    row.resolved_at = now
    row.updated_at = now
    db.commit()
    db.refresh(row)
    return blocker_json(row, _security_of(db, row.security_id))
