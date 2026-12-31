"""确定性触发路由器：事件命中规则后直接建任务，不调模型。

- kernel.check() 每分钟在暂停判定之后、取到期任务之前调一次 scan()；
- 规则注册在 RULES：首版估值信号 / 到价触发都映射成 deep_research 任务；
- 去重：事件指纹写进 agent_task_triggers（唯一），同一事件只处理一次；
- 冷却：同目标（kind + payload）最近 cooldown_days 天内已有已完成任务就不再建；
- 基线：首次扫描只写 app_settings.agent_task_router_state={"since": ...}，
  不补跑历史事件；
- 台账结果：created / duplicate / cooldown / invalid；队列满 deferred 不记指纹，
  未知异常 error 不记指纹，两种情况下一分钟都会重试。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stock_agent import kernel, signals
from stock_agent.config import Settings
from stock_agent.database import (
    CHECKPOINT_ALERT_PREFIX,
    RESEARCH_ALERT_PREFIX,
    AgentTask,
    AgentTaskTrigger,
    Alert,
    AlertAck,
    AppSetting,
    Security,
    TriggerEvent,
    TriggerEventAck,
    bind_owner_scope,
)

logger = logging.getLogger(__name__)

STATE_KEY = "agent_task_router_state"
SCAN_LIMIT = 20
MAX_EVENT_REF = 64
MAX_FINGERPRINT = 128


@dataclass(frozen=True)
class RouteRule:
    """一条确定性规则：哪类事件 → 哪种任务、什么优先级、冷却多少天。"""

    name: str
    kind: str
    priority: int
    cooldown_days: int


@dataclass(frozen=True)
class RouteEvent:
    """从事件表里取出的一条待路由事件。"""

    rule: str
    event_ref: str
    fingerprint: str
    security_id: int
    title: str
    reason: str
    error: str = ""


RULES: tuple[RouteRule, ...] = (
    RouteRule(
        name="valuation_signal",
        kind="deep_research",
        priority=60,
        cooldown_days=7,
    ),
    RouteRule(
        name="price_trigger",
        kind="deep_research",
        priority=50,
        cooldown_days=7,
    ),
)


def _now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------- 基线状态


def _load_since(db: Session) -> datetime | None:
    row = db.get(AppSetting, STATE_KEY)
    if row is None or not row.value:
        return None
    return kernel._parse_iso(kernel._loads(row.value).get("since"))


def _save_since(db: Session, moment: datetime) -> None:
    value = json.dumps({"since": kernel._iso(moment)}, ensure_ascii=False)
    row = db.get(AppSetting, STATE_KEY)
    if row is None:
        db.add(AppSetting(key=STATE_KEY, value=value))
    else:
        row.value = value
    db.commit()


# ---------------------------------------------------------------- 事件收集


def _valuation_events(db: Session, since: datetime) -> list[RouteEvent]:
    """未处理的估值信号（alerts 里 document_id 为空、非判断点/研究复核、未 ack）。"""
    ack_exists = select(AlertAck.alert_id).where(AlertAck.alert_id == Alert.id).exists()
    rows = db.scalars(
        select(Alert)
        .where(
            Alert.document_id.is_(None),
            ~Alert.fingerprint.like(f"{CHECKPOINT_ALERT_PREFIX}%"),
            ~Alert.fingerprint.like(f"{RESEARCH_ALERT_PREFIX}%"),
            Alert.created_at >= since,
            ~ack_exists,
        )
        .order_by(Alert.created_at.asc(), Alert.id.asc())
        .limit(SCAN_LIMIT)
    ).all()
    events: list[RouteEvent] = []
    for alert in rows:
        fingerprint = f"valuation_signal:{alert.fingerprint}"[:MAX_FINGERPRINT]
        security = db.get(Security, alert.security_id)
        if security is None:
            events.append(
                RouteEvent(
                    rule="valuation_signal",
                    event_ref=f"alert:{alert.id}"[:MAX_EVENT_REF],
                    fingerprint=fingerprint,
                    security_id=alert.security_id,
                    title="",
                    reason="",
                    error=f"标的不存在：security_id={alert.security_id}",
                )
            )
            continue
        why = signals.signal_why(alert.body or "")
        reason = f"估值信号触发：{alert.title}" + (f"；{why}" if why else "")
        events.append(
            RouteEvent(
                rule="valuation_signal",
                event_ref=f"alert:{alert.id}"[:MAX_EVENT_REF],
                fingerprint=fingerprint,
                security_id=security.id,
                title=f"深度研究：{security.name}（估值信号触发）",
                reason=reason,
            )
        )
    return events


def _price_trigger_events(db: Session, since: datetime) -> list[RouteEvent]:
    """未处理的到价事件（trigger_events 里未 ack 的）。"""
    ack_exists = (
        select(TriggerEventAck.event_id)
        .where(TriggerEventAck.event_id == TriggerEvent.id)
        .exists()
    )
    rows = db.scalars(
        select(TriggerEvent)
        .where(TriggerEvent.created_at >= since, ~ack_exists)
        .order_by(TriggerEvent.created_at.asc(), TriggerEvent.id.asc())
        .limit(SCAN_LIMIT)
    ).all()
    events: list[RouteEvent] = []
    for row in rows:
        fingerprint = f"price_trigger:{row.trigger_id}:{row.fingerprint}"[:MAX_FINGERPRINT]
        security = db.get(Security, row.security_id)
        if security is None:
            events.append(
                RouteEvent(
                    rule="price_trigger",
                    event_ref=f"trigger_event:{row.id}"[:MAX_EVENT_REF],
                    fingerprint=fingerprint,
                    security_id=row.security_id,
                    title="",
                    reason="",
                    error=f"标的不存在：security_id={row.security_id}",
                )
            )
            continue
        events.append(
            RouteEvent(
                rule="price_trigger",
                event_ref=f"trigger_event:{row.id}"[:MAX_EVENT_REF],
                fingerprint=fingerprint,
                security_id=security.id,
                title=f"深度研究：{security.name}（到价触发）",
                reason=f"到价事件触发：{row.title}",
            )
        )
    return events


def _collect(db: Session, rule: RouteRule, since: datetime) -> list[RouteEvent]:
    if rule.name == "valuation_signal":
        return _valuation_events(db, since)
    if rule.name == "price_trigger":
        return _price_trigger_events(db, since)
    return []


# ---------------------------------------------------------------- 路由与台账


def _record(
    db: Session,
    rule: RouteRule,
    event: RouteEvent,
    outcome: str,
    task_id: int | None = None,
    detail: str = "",
) -> None:
    db.add(
        AgentTaskTrigger(
            rule=rule.name,
            event_ref=event.event_ref[:MAX_EVENT_REF],
            fingerprint=event.fingerprint[:MAX_FINGERPRINT],
            target=f"{rule.kind}:{event.security_id}"[:64],
            outcome=outcome,
            task_id=task_id,
            detail=(detail or "")[:500],
        )
    )
    db.commit()


def _handle(
    db: Session,
    settings: Settings,
    rule: RouteRule,
    event: RouteEvent,
    now: datetime,
) -> str:
    """处理一条事件，返回结果名；需要重试的情况不写指纹。"""
    seen = db.scalar(
        select(AgentTaskTrigger.id).where(AgentTaskTrigger.fingerprint == event.fingerprint)
    )
    if seen is not None:
        return "seen"
    if event.error:
        _record(db, rule, event, "invalid", None, event.error)
        return "invalid"
    payload = {"security_id": int(event.security_id)}
    payload_text = kernel.payload_json(payload)
    active = db.scalars(
        select(AgentTask)
        .where(
            AgentTask.kind == rule.kind,
            AgentTask.status.in_(kernel.ACTIVE_STATUSES),
            AgentTask.payload == payload_text,
        )
        .order_by(AgentTask.id)
        .limit(1)
    ).first()
    if active is not None:
        _record(db, rule, event, "duplicate", active.id, f"已有相同任务在排队：#{active.id}")
        return "duplicate"
    recent = db.scalars(
        select(AgentTask)
        .where(
            AgentTask.kind == rule.kind,
            AgentTask.status == "done",
            AgentTask.payload == payload_text,
            AgentTask.created_at >= now - timedelta(days=rule.cooldown_days),
        )
        .order_by(AgentTask.id.desc())
        .limit(1)
    ).first()
    if recent is not None:
        detail = f"同标的 {rule.cooldown_days} 天内已有已完成任务 #{recent.id}"
        _record(db, rule, event, "cooldown", recent.id, detail)
        return "cooldown"
    active_count = db.scalar(
        select(func.count())
        .select_from(AgentTask)
        .where(AgentTask.status.in_(kernel.ACTIVE_STATUSES))
    )
    if int(active_count or 0) >= settings.kernel_max_queued_tasks:
        return "deferred"
    try:
        task = kernel.create_task(
            db,
            title=event.title,
            kind=rule.kind,
            reason=event.reason,
            payload=payload,
            due_at=None,
            priority=rule.priority,
            created_by="router",
            source=rule.name,
            fingerprint=event.fingerprint,
            settings=settings,
        )
    except ValueError as exc:
        message = str(exc)
        if "已有相同任务" in message:
            _record(db, rule, event, "duplicate", None, message[:300])
            return "duplicate"
        _record(db, rule, event, "invalid", None, message[:300])
        return "invalid"
    except Exception as exc:  # noqa: BLE001 - 路由失败不写指纹，下一分钟重试
        db.rollback()
        logger.warning("触发路由建任务失败（%s）：%s", rule.name, exc)
        return "error"
    _record(db, rule, event, "created", task.id)
    return "created"


def scan(settings: Settings | None = None, now: datetime | None = None) -> dict[str, Any]:
    """扫一遍事件并路由：首次只记基线；返回本次各结果计数。"""
    settings = settings or kernel.get_settings()
    moment = kernel._aware(now) or _now()
    summary: dict[str, Any] = {
        "since": "",
        "baseline": False,
        "created": 0,
        "duplicate": 0,
        "cooldown": 0,
        "invalid": 0,
        "deferred": 0,
        "error": 0,
        "seen": 0,
    }
    db = bind_owner_scope(kernel.SessionLocal())
    try:
        since = _load_since(db)
        if since is None:
            _save_since(db, moment)
            summary["since"] = kernel._iso(moment)
            summary["baseline"] = True
            return summary
        summary["since"] = kernel._iso(since)
        for rule in RULES:
            for event in _collect(db, rule, since):
                outcome = _handle(db, settings, rule, event, moment)
                summary[outcome] += 1
                if outcome == "deferred":
                    return summary
        return summary
    finally:
        db.close()
