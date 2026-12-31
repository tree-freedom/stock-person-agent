"""今日推荐信息流：从候选池里按记忆挑选，写清「为什么推给你」。

候选池来自确定性数据：当前计划、待处理阻碍、未处理的重要公告 / 估值信号 /
判断点提醒 / 到价事件、找股最新候选。模型只做挑选与解释，不改任何业务数据，
也不排名个股；没有变化（摘要相同）不调模型。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from stock_agent import repository
from stock_agent.config import Settings, get_settings
from stock_agent.database import (
    CHECKPOINT_ALERT_PREFIX,
    RESEARCH_ALERT_PREFIX,
    AgentBlocker,
    AgentPlan,
    Alert,
    AlertAck,
    Document,
    JobRun,
    Security,
    SessionLocal,
    TodayItem,
    TriggerEvent,
    TriggerEventAck,
    UserSetting,
    bind_owner_scope,
    get_user_setting,
)
from stock_agent.memory_document import effective_content

logger = logging.getLogger(__name__)

KIND_LABELS = {
    "plan": "计划",
    "blocker": "阻碍",
    "notice": "公告",
    "valuation": "估值信号",
    "checkpoint": "判断点",
    "trigger": "到价",
    "opportunity": "机会",
}
MAX_ITEMS = 10
MAX_TITLE = 300
MAX_WHY = 180
MAX_DETAIL = 220
MAX_MEMORY_CHARS = 4000
MAX_NOTICES = 12
MAX_SIGNALS = 5
MAX_CHECKPOINTS = 5
MAX_TRIGGERS = 5
MAX_BLOCKERS = 8
MAX_PLANS = 8
DIGEST_KEY = "today_feed_digest"

_lock = threading.Lock()


class TodayFeedError(RuntimeError):
    """生成今日推荐失败（模型调用/输出异常）。"""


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
    return datetime.now(UTC).astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()


def current_date() -> str:
    return _today()


def _plain(text: Any, limit: int) -> str:
    value = " ".join(str(text or "").replace("**", "").split())
    return _clip(value, limit)


def _strip_level(title: str) -> str:
    value = (title or "").strip()
    if value.startswith("[") and "]" in value:
        head, _, rest = value.partition("]")
        if head[1:].replace("_", "").isalnum():
            value = rest.strip()
    return value


def _security_dict(db: Session, security_id: int | None) -> dict[str, Any] | None:
    if security_id is None:
        return None
    security = db.get(Security, security_id)
    if security is None:
        return None
    return {
        "id": security.id,
        "security_id": security.id,
        "market": security.market,
        "code": security.code,
        "symbol": security.symbol,
        "name": security.name,
        "industry": security.industry,
    }


def _stored_digest(db: Session) -> str:
    row = get_user_setting(db, DIGEST_KEY)
    return (row.value or "").strip() if row is not None else ""


def _set_digest(db: Session, digest: str) -> None:
    row = get_user_setting(db, DIGEST_KEY)
    if row is None:
        db.add(UserSetting(key=DIGEST_KEY, value=digest))
    else:
        row.value = digest


# ---------------------------------------------------------------- 候选池


def _pool_item(
    *,
    key: str,
    kind: str,
    kind_label: str,
    title: str,
    detail: str,
    security: dict[str, Any] | None = None,
    ref_type: str = "",
    ref_id: int | None = None,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    data = payload or {}
    if security:
        data.setdefault("market", security.get("market", ""))
        data.setdefault("code", security.get("code", ""))
        data.setdefault("name", security.get("name", ""))
    return {
        "key": key,
        "kind": kind,
        "kind_label": kind_label,
        "title": _clip(_strip_level(title), MAX_TITLE),
        "detail": _plain(detail, MAX_DETAIL),
        "security_id": security.get("security_id") if security else None,
        "security": (
            {
                "market": security.get("market", ""),
                "code": security.get("code", ""),
                "name": security.get("name", ""),
            }
            if security
            else None
        ),
        "ref_type": ref_type,
        "ref_id": ref_id,
        "payload": data,
    }


def collect_pool(db: Session, settings: Settings | None = None) -> dict[str, Any]:
    """按确定性数据拼出今天的候选池与摘要；不调模型。"""
    settings = settings or get_settings()
    memory_full = ""
    try:
        memory_full = effective_content(db)
    except Exception as exc:  # noqa: BLE001 - 记忆读不出来不挡候选池
        logger.warning("今日推荐读取记忆失败：%s", exc)
    items: list[dict[str, Any]] = []

    # 1) 当前计划
    plans = db.scalars(
        select(AgentPlan)
        .where(AgentPlan.status == "active")
        .order_by(AgentPlan.updated_at.desc(), AgentPlan.id.desc())
        .limit(MAX_PLANS)
    ).all()
    from stock_agent.plans import BLOCKER_KIND_LABELS, latest_candidates

    for row in plans:
        security = _security_dict(db, row.security_id)
        detail = " ".join(part for part in (row.detail, row.reason) if part)
        items.append(
            _pool_item(
                key=f"plan:{row.id}",
                kind="plan",
                kind_label=KIND_LABELS["plan"],
                title=row.title or "当前计划",
                detail=detail or row.title or "",
                security=security,
                ref_type="plan",
                ref_id=row.id,
            )
        )

    # 2) 待处理阻碍
    blockers = db.scalars(
        select(AgentBlocker)
        .where(AgentBlocker.status == "open")
        .order_by(AgentBlocker.id.desc())
        .limit(MAX_BLOCKERS)
    ).all()
    for row in blockers:
        security = _security_dict(db, row.security_id)
        label = BLOCKER_KIND_LABELS.get(row.kind, KIND_LABELS["blocker"])
        detail = " ".join(part for part in (row.detail, row.action_hint) if part)
        items.append(
            _pool_item(
                key=f"blocker:{row.id}",
                kind="blocker",
                kind_label=label,
                title=row.title or label,
                detail=detail or row.title or "",
                security=security,
                ref_type="blocker",
                ref_id=row.id,
                payload={"blocker_kind": row.kind, "blocker_kind_label": label},
            )
        )

    # 3) 未处理的告警：重要公告 / 估值信号 / 判断点提醒
    alerts = db.scalars(
        select(Alert)
        .where(
            ~select(AlertAck.alert_id).where(AlertAck.alert_id == Alert.id).exists()
        )
        .order_by(Alert.created_at.desc(), Alert.id.desc())
        .limit(60)
    ).all()
    notice_count = valuation_count = checkpoint_count = 0
    for row in alerts:
        security = _security_dict(db, row.security_id)
        fingerprint = row.fingerprint or ""
        if fingerprint.startswith(RESEARCH_ALERT_PREFIX):
            # 研究复核提醒只在今天/待办卡出现，不进今日推荐候选池，避免同一条提醒出现两次
            continue
        if fingerprint.startswith(CHECKPOINT_ALERT_PREFIX):
            if checkpoint_count >= MAX_CHECKPOINTS:
                continue
            checkpoint_count += 1
            kind, label = "checkpoint", KIND_LABELS["checkpoint"]
            payload: dict[str, Any] = {"level": row.level}
        elif row.document_id is None:
            if valuation_count >= MAX_SIGNALS:
                continue
            valuation_count += 1
            kind, label = "valuation", KIND_LABELS["valuation"]
            payload = {"level": row.level}
        else:
            if row.level not in ("critical", "important"):
                continue
            if notice_count >= MAX_NOTICES:
                continue
            notice_count += 1
            document = db.get(Document, row.document_id)
            kind, label = "notice", KIND_LABELS["notice"]
            payload = {
                "level": row.level,
                "source_url": document.source_url if document else "",
                "document_id": row.document_id,
            }
        items.append(
            _pool_item(
                key=f"alert:{row.id}",
                kind=kind,
                kind_label=label,
                title=row.title or "",
                detail=row.body or row.title or "",
                security=security,
                ref_type="alert",
                ref_id=row.id,
                payload=payload,
            )
        )

    # 4) 未处理的到价事件
    events = db.scalars(
        select(TriggerEvent)
        .where(
            ~select(TriggerEventAck.event_id)
            .where(TriggerEventAck.event_id == TriggerEvent.id)
            .exists()
        )
        .order_by(TriggerEvent.created_at.desc(), TriggerEvent.id.desc())
        .limit(MAX_TRIGGERS)
    ).all()
    for row in events:
        security = _security_dict(db, row.security_id)
        direction = "≤" if row.direction == "at_or_below" else "≥"
        detail = f"现价 {row.observed_price:.2f} 触发 {direction} {row.target_price:.2f}"
        items.append(
            _pool_item(
                key=f"trigger:{row.id}",
                kind="trigger",
                kind_label=KIND_LABELS["trigger"],
                title=row.title or "到价提醒",
                detail=detail,
                security=security,
                ref_type="trigger_event",
                ref_id=row.id,
                payload={
                    "observed_price": row.observed_price,
                    "target_price": row.target_price,
                    "direction": row.direction,
                },
            )
        )

    # 5) 找股最新候选
    for row in latest_candidates(db, per_market=4):
        market = row.get("market", "")
        code = row.get("code", "")
        # 找股候选也要有 Security 档案：点「问助理」时才拼得到行情 / 估值 / 财务 / 研报
        security = repository.ensure_security(db, market=market, code=code)
        sec_dict = (
            {
                "security_id": security.id,
                "market": security.market,
                "code": security.code,
                "name": security.name,
                "symbol": security.symbol,
                "industry": security.industry,
            }
            if security is not None
            else {
                "security_id": None,
                "market": market,
                "code": code,
                "name": row.get("name", ""),
                "symbol": "",
                "industry": row.get("industry", ""),
            }
        )
        detail = row.get("brief") or (
            f"命中 {row.get('score', 0)}/{row.get('total', 0)} 条口径"
            + (f" · {row.get('industry')}" if row.get("industry") else "")
        )
        items.append(
            _pool_item(
                key=f"opportunity:{market}:{code}",
                kind="opportunity",
                kind_label=KIND_LABELS["opportunity"],
                title=row.get("name") or code,
                detail=detail,
                security=sec_dict,
                ref_type="candidate",
                ref_id=None,
                payload={
                    "market": market,
                    "code": code,
                    "name": row.get("name", ""),
                    "industry": row.get("industry", ""),
                    "brief": row.get("brief", ""),
                    "score": row.get("score"),
                    "total": row.get("total"),
                },
            )
        )

    return {
        "date": _today(),
        "memory": memory_full[:MAX_MEMORY_CHARS],
        "memory_digest": hashlib.sha256(memory_full.encode("utf-8")).hexdigest(),
        "items": items,
    }


def pool_digest(pool: dict[str, Any]) -> str:
    raw = json.dumps(
        {
            "date": pool.get("date"),
            "memory_digest": pool.get("memory_digest"),
            "items": pool.get("items"),
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 落库与读取


def _item_json(db: Session, row: TodayItem) -> dict[str, Any]:
    try:
        payload = json.loads(row.payload_json or "{}")
    except (TypeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    security = _security_dict(db, row.security_id)
    if row.kind == "blocker":
        label = str(payload.get("blocker_kind_label") or KIND_LABELS["blocker"])
    elif row.kind == "opportunity":
        label = KIND_LABELS["opportunity"]
    else:
        label = KIND_LABELS.get(row.kind, "推荐")
    return {
        "id": row.id,
        "date": row.date,
        "kind": row.kind,
        "kind_label": label,
        "security_id": row.security_id,
        "security_name": security["name"] if security else str(payload.get("name") or ""),
        "security_symbol": security["symbol"] if security else "",
        "ref_type": row.ref_type or "",
        "ref_id": row.ref_id,
        "title": row.title or "",
        "why": row.why or "",
        "priority": row.priority,
        "payload": payload,
        "status": row.status,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "handled_at": _iso(row.handled_at),
    }


def get_today_item(db: Session, item_id: int) -> dict[str, Any] | None:
    row = db.get(TodayItem, item_id)
    if row is None:
        return None
    return _item_json(db, row)


def list_today_items(db: Session, date: str | None = None) -> list[dict[str, Any]]:
    day = date or _today()
    rows = db.scalars(
        select(TodayItem)
        .where(TodayItem.date == day, TodayItem.status == "active")
        .order_by(TodayItem.priority.desc(), TodayItem.id.asc())
    ).all()
    return [_item_json(db, row) for row in rows]


def _apply_selection(
    db: Session,
    pool: dict[str, Any],
    picks: list[tuple[dict[str, Any], str, int]],
    now: datetime,
) -> None:
    date = pool["date"]
    rows = db.scalars(select(TodayItem).where(TodayItem.date == date)).all()
    existing = {row.fingerprint: row for row in rows}
    selected_keys = {item["key"] for item, _why, _priority in picks}
    for row in rows:
        if row.status == "active" and row.fingerprint not in selected_keys:
            row.status = "expired"
            row.updated_at = now
    for item, why, priority in picks:
        key = item["key"]
        payload_json = json.dumps(item.get("payload") or {}, ensure_ascii=False)
        row = existing.get(key)
        if row is None:
            db.add(
                TodayItem(
                    date=date,
                    fingerprint=key,
                    kind=item["kind"],
                    security_id=item.get("security_id"),
                    ref_type=item.get("ref_type", ""),
                    ref_id=item.get("ref_id"),
                    title=item["title"],
                    why=why,
                    priority=priority,
                    payload_json=payload_json,
                    status="active",
                    created_at=now,
                    updated_at=now,
                )
            )
            continue
        if row.status in ("handled", "dismissed"):
            continue
        row.kind = item["kind"]
        row.security_id = item.get("security_id")
        row.ref_type = item.get("ref_type", "")
        row.ref_id = item.get("ref_id")
        row.title = item["title"]
        row.why = why
        row.priority = priority
        row.payload_json = payload_json
        row.status = "active"
        row.updated_at = now


def refresh_today_feed(
    db: Session,
    *,
    settings: Settings | None = None,
    client: Any = None,
    force: bool = False,
) -> dict[str, Any]:
    """按今天的候选池生成 / 刷新今日推荐；没有变化不调模型。"""
    settings = settings or get_settings()
    if not _lock.acquire(blocking=False):
        return {
            "updated": False,
            "skipped": "busy",
            "items": list_today_items(db),
        }
    try:
        resolved = None
        if client is None:
            from stock_agent.app_settings import resolve_llm

            resolved = resolve_llm(db, "background", settings)
        if client is None and not resolved.configured:
            return {
                "updated": False,
                "skipped": "no-key",
                "items": list_today_items(db),
            }
        pool = collect_pool(db, settings)
        if not pool["items"]:
            return {
                "updated": False,
                "skipped": "no-candidates",
                "items": list_today_items(db),
            }
        digest = pool_digest(pool)
        if not force and _stored_digest(db) == digest:
            return {
                "updated": False,
                "skipped": "unchanged",
                "items": list_today_items(db),
            }
        payload = {
            "date": pool["date"],
            "memory": pool["memory"],
            "candidates": [
                {
                    "key": item["key"],
                    "kind": item["kind"],
                    "kind_label": item["kind_label"],
                    "title": item["title"],
                    "detail": item["detail"],
                    "security": item["security"],
                }
                for item in pool["items"]
            ],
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
            selection = client.select_today_items(payload)
        except (ValueError, RuntimeError) as exc:
            raise TodayFeedError(f"生成今日推荐失败：{exc}") from exc

        by_key = {item["key"]: item for item in pool["items"]}
        cleaned: list[tuple[dict[str, Any], str, int]] = []
        seen: set[str] = set()
        raw_picks = list(getattr(selection, "items", []) or [])
        for pick in raw_picks:
            key = str(getattr(pick, "key", "") or "").strip()
            if not key or key not in by_key or key in seen:
                continue
            why = _clip(getattr(pick, "why", ""), MAX_WHY)
            if not why:
                continue
            try:
                priority = int(getattr(pick, "priority", 3) or 3)
            except (TypeError, ValueError):
                priority = 3
            priority = min(5, max(1, priority))
            cleaned.append((by_key[key], why, priority))
            seen.add(key)
            if len(cleaned) >= MAX_ITEMS:
                break
        if raw_picks and not cleaned:
            raise TodayFeedError("模型返回的推荐条目都不在候选池里")
        now = datetime.now(UTC)
        _apply_selection(db, pool, cleaned, now)
        _set_digest(db, digest)
        db.commit()
        return {
            "updated": True,
            "skipped": "",
            "selected": len(cleaned),
            "items": list_today_items(db),
        }
    finally:
        _lock.release()


def update_today_item(db: Session, item_id: int, status: str) -> dict[str, Any]:
    """用户对今日推荐表态：handled（知道了）/ dismissed（不用了）。"""
    if status not in ("handled", "dismissed"):
        raise ValueError("状态只能是 handled 或 dismissed")
    row = db.get(TodayItem, item_id)
    if row is None:
        raise LookupError("这条推荐不存在")
    now = datetime.now(UTC)
    row.status = status
    row.handled_at = now
    row.updated_at = now
    db.commit()
    db.refresh(row)
    return _item_json(db, row)


def run_scheduled_today_feed(settings: Settings | None = None) -> dict[str, Any]:
    """调度器入口：独立会话跑一次并记一条 job_runs，不抛异常。"""
    settings = settings or get_settings()
    db = SessionLocal()
    bind_owner_scope(db)
    run = JobRun(job_name="today_feed")
    db.add(run)
    db.commit()
    run_id = run.id
    status = "success"
    detail = ""
    try:
        result = refresh_today_feed(db, settings=settings)
        skipped = str(result.get("skipped") or "")
        if result.get("updated"):
            detail = f"已选出 {result.get('selected', 0)} 条今日推荐"
        elif skipped == "unchanged":
            detail = "候选没有变化，已跳过"
        elif skipped == "no-candidates":
            detail = "候选池为空，没有可推荐的"
        elif skipped == "no-key":
            detail = "未配置模型密钥，跳过今日推荐"
        elif skipped == "busy":
            detail = "已有今日推荐任务在进行，本轮跳过"
        else:
            detail = skipped or "已跳过"
        return result
    except Exception as exc:  # noqa: BLE001 - 定时任务失败只记录，下一轮再试
        logger.exception("定时生成今日推荐失败")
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
            logger.exception("记录今日推荐任务失败")
            db.rollback()
        db.close()
