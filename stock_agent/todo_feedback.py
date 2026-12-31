"""待办页的统一反馈：知道了 / 不用了，可选原因和一句原话。

- today_items / agent_blockers / alert_acks / trigger_event_acks 仍是各页面的当前状态；
- todo_feedback 留一份统一日志：target_type/id、action、reason、text、快照、来源；
- 「不用了」带原因或原话时追加一条 PreferenceNote（source=todo），进记忆与偏好档案，
  但不改选股口径、不做 30 天屏蔽——单次拒绝只影响当前待办，长期规则等以后确认；
- 撤销把日志置 active=false，恢复目标状态，并把关联的 PreferenceNote 停用（不删行）。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from stock_agent.criteria import FEEDBACK_REASONS
from stock_agent.database import (
    CHECKPOINT_ALERT_PREFIX,
    RESEARCH_ALERT_PREFIX,
    AgentBlocker,
    Alert,
    AlertAck,
    PreferenceNote,
    Security,
    TodayItem,
    TodoFeedback,
    TriggerEvent,
    TriggerEventAck,
    utcnow,
)

TARGET_TYPES = ("today_item", "blocker", "alert", "trigger_event")
ACTIONS = ("handled", "dismissed")
SOURCE = "todo"
MAX_TEXT = 200
MAX_NAME = 128


class TodoFeedbackError(ValueError):
    """待办反馈参数不对。"""


def _iso(stamp: datetime | None) -> str:
    if stamp is None:
        return ""
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return stamp.isoformat()


def _json_dict(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _clip(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _security_info(db: Session, security_id: int | None) -> dict[str, str] | None:
    if security_id is None:
        return None
    security = db.get(Security, security_id)
    if security is None:
        return None
    return {
        "market": security.market or "",
        "code": security.code or "",
        "name": security.name or "",
        "industry": security.industry or "",
    }


def _resolve_target(db: Session, target_type: str, target_id: int) -> dict[str, Any]:
    """读出目标行、证券信息和当时快照；找不到抛 LookupError。"""
    if target_type == "today_item":
        row = db.get(TodayItem, target_id)
        if row is None:
            raise LookupError("这条推荐不存在")
        payload = _json_dict(row.payload_json)
        security = _security_info(db, row.security_id) or {}
        title = row.title or ""
        snapshot = {
            "target_type": target_type,
            "target_id": row.id,
            "target_kind": row.kind,
            "title": title,
            "why": row.why or "",
            "date": row.date,
            "payload": payload,
        }
        return {
            "row": row,
            "target_kind": row.kind,
            "security_id": row.security_id,
            "market": str(payload.get("market") or security.get("market") or ""),
            "code": str(payload.get("code") or security.get("code") or ""),
            "name": str(
                payload.get("name") or security.get("name") or ""
            ),
            "industry": str(payload.get("industry") or security.get("industry") or ""),
            "title": title,
            "snapshot": snapshot,
        }
    if target_type == "blocker":
        row = db.get(AgentBlocker, target_id)
        if row is None:
            raise LookupError("这条阻碍不存在")
        security = _security_info(db, row.security_id) or {}
        title = row.title or ""
        snapshot = {
            "target_type": target_type,
            "target_id": row.id,
            "target_kind": row.kind,
            "title": title,
            "detail": row.detail or "",
            "action_hint": row.action_hint or "",
            "blocker_source": row.source or "",
            "plan_id": row.plan_id,
        }
        return {
            "row": row,
            "target_kind": row.kind,
            "security_id": row.security_id,
            "market": security.get("market", ""),
            "code": security.get("code", ""),
            "name": security.get("name", ""),
            "industry": security.get("industry", ""),
            "title": title,
            "snapshot": snapshot,
        }
    if target_type == "alert":
        row = db.get(Alert, target_id)
        if row is None:
            raise LookupError("这条告警不存在")
        fingerprint = row.fingerprint or ""
        if fingerprint.startswith(CHECKPOINT_ALERT_PREFIX):
            kind = "checkpoint"
        elif fingerprint.startswith(RESEARCH_ALERT_PREFIX):
            kind = "research"
        elif row.document_id is None:
            kind = "valuation"
        else:
            kind = "notice"
        security = _security_info(db, row.security_id) or {}
        title = row.title or ""
        snapshot = {
            "target_type": target_type,
            "target_id": row.id,
            "target_kind": kind,
            "title": title,
            "body": row.body or "",
            "level": row.level or "",
        }
        return {
            "row": row,
            "target_kind": kind,
            "security_id": row.security_id,
            "market": security.get("market", ""),
            "code": security.get("code", ""),
            "name": security.get("name", ""),
            "industry": security.get("industry", ""),
            "title": title,
            "snapshot": snapshot,
        }
    if target_type == "trigger_event":
        row = db.get(TriggerEvent, target_id)
        if row is None:
            raise LookupError("这条到价事件不存在")
        security = _security_info(db, row.security_id) or {}
        title = row.title or ""
        snapshot = {
            "target_type": target_type,
            "target_id": row.id,
            "target_kind": "trigger",
            "title": title,
            "body": row.body or "",
            "observed_price": row.observed_price,
            "target_price": row.target_price,
            "direction": row.direction,
        }
        return {
            "row": row,
            "target_kind": "trigger",
            "security_id": row.security_id,
            "market": security.get("market", ""),
            "code": security.get("code", ""),
            "name": security.get("name", ""),
            "industry": security.get("industry", ""),
            "title": title,
            "snapshot": snapshot,
        }
    raise TodoFeedbackError(f"target_type 只能是：{'、'.join(TARGET_TYPES)}")


def _normalize_reason(reason: str, text: str, action: str) -> tuple[str, str]:
    reason = (reason or "").strip()
    text = _clip(text, MAX_TEXT)
    if action != "dismissed":
        return "", ""
    if reason and reason not in FEEDBACK_REASONS:
        if not text:
            raise TodoFeedbackError("这个理由不可用，可以自己写一句话")
        reason = "other"
    elif not reason and text:
        reason = "other"
    return reason, text


def feedback_json(row: TodoFeedback) -> dict[str, Any]:
    return {
        "id": row.id,
        "target_type": row.target_type,
        "target_id": row.target_id,
        "target_kind": row.target_kind,
        "action": row.action,
        "reason": row.reason or "",
        "reason_label": FEEDBACK_REASONS.get(row.reason or "", ""),
        "text": row.text or "",
        "source": row.source,
        "active": bool(row.active),
        "note_id": row.note_id,
        "security_id": row.security_id,
        "market": row.market or "",
        "code": row.code or "",
        "name": row.name or "",
        "snapshot": _json_dict(row.snapshot_json),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def _apply_target(db: Session, target: dict[str, Any], action: str, now: datetime) -> None:
    row = target["row"]
    target_type = target["target_type"]
    if target_type == "today_item":
        row.status = "handled" if action == "handled" else "dismissed"
        row.handled_at = now
        row.updated_at = now
    elif target_type == "blocker":
        row.status = "done" if action == "handled" else "dismissed"
        row.resolved_at = now
        row.updated_at = now
    elif target_type == "alert":
        if db.get(AlertAck, row.id) is None:
            db.add(AlertAck(alert_id=row.id, handled_at=now))
    elif target_type == "trigger_event":
        if db.get(TriggerEventAck, row.id) is None:
            db.add(TriggerEventAck(event_id=row.id, handled_at=now))


def record_feedback(
    db: Session,
    *,
    target_type: str,
    target_id: int,
    action: str,
    reason: str = "",
    text: str = "",
) -> dict[str, Any]:
    """记下待办页的一次表态，并更新当前待办状态。"""
    if target_type not in TARGET_TYPES:
        raise TodoFeedbackError(f"target_type 只能是：{'、'.join(TARGET_TYPES)}")
    if action not in ACTIONS:
        raise TodoFeedbackError("action 只能是 handled 或 dismissed")
    reason, text = _normalize_reason(reason, text, action)
    target = _resolve_target(db, target_type, target_id)
    target["target_type"] = target_type
    now = utcnow()
    _apply_target(db, target, action, now)

    note_id: int | None = None
    if action == "dismissed" and (reason or text):
        name = target["name"] or target["title"]
        note = PreferenceNote(
            market=target["market"],
            code=target["code"],
            name=_clip(name, MAX_NAME),
            industry=target["industry"],
            reason=reason,
            text=text,
            snapshot_json=json.dumps(target["snapshot"], ensure_ascii=False),
            source=SOURCE,
            active=True,
            created_at=now,
        )
        db.add(note)
        db.flush()
        note_id = note.id

    row = TodoFeedback(
        target_type=target_type,
        target_id=target_id,
        target_kind=target["target_kind"],
        security_id=target["security_id"],
        market=target["market"],
        code=target["code"],
        name=_clip(target["name"], MAX_NAME),
        action=action,
        reason=reason,
        text=text,
        snapshot_json=json.dumps(target["snapshot"], ensure_ascii=False),
        source=SOURCE,
        active=True,
        note_id=note_id,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return feedback_json(row)


def _restore_target(db: Session, row: TodoFeedback, now: datetime) -> bool:
    if row.target_type == "today_item":
        item = db.get(TodayItem, row.target_id)
        expected = "handled" if row.action == "handled" else "dismissed"
        if item is not None and item.status == expected:
            item.status = "active"
            item.handled_at = None
            item.updated_at = now
            return True
    elif row.target_type == "blocker":
        blocker = db.get(AgentBlocker, row.target_id)
        expected = "done" if row.action == "handled" else "dismissed"
        if blocker is not None and blocker.status == expected:
            blocker.status = "open"
            blocker.resolved_at = None
            blocker.updated_at = now
            return True
    elif row.target_type == "alert":
        ack = db.get(AlertAck, row.target_id)
        if ack is not None:
            db.delete(ack)
            return True
    elif row.target_type == "trigger_event":
        ack = db.get(TriggerEventAck, row.target_id)
        if ack is not None:
            db.delete(ack)
            return True
    return False


def undo_feedback(db: Session, feedback_id: int) -> dict[str, Any]:
    """撤销一次表态：恢复目标状态，停用关联原话；重复撤销不报错。"""
    row = db.get(TodoFeedback, feedback_id)
    if row is None:
        raise LookupError("这条反馈不存在")
    if not row.active:
        return {"ok": True, "restored": False, "feedback": feedback_json(row)}
    now = utcnow()
    newer = db.scalar(
        select(TodoFeedback.id).where(
            TodoFeedback.target_type == row.target_type,
            TodoFeedback.target_id == row.target_id,
            TodoFeedback.active.is_(True),
            TodoFeedback.id > row.id,
        )
    )
    restored = False
    if newer is None:
        restored = _restore_target(db, row, now)
    row.active = False
    row.updated_at = now
    if row.note_id is not None:
        note = db.get(PreferenceNote, row.note_id)
        if note is not None and note.active:
            note.active = False
    db.commit()
    db.refresh(row)
    return {"ok": True, "restored": restored, "feedback": feedback_json(row)}
