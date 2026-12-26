"""我的框架：关键动作事件日志与待确认候选。

只记已经发生的事实（记交易、改口径、采纳规则、判定判断点……），每条事件带当时
框架版本号；写事件失败不能拖垮原动作。候选只存起来待确认，不改任何口径 / 偏好 /
训练规则，也不升框架版本。
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from stock_agent import framework
from stock_agent.database import (
    AssistantMessage,
    FrameworkCandidate,
    FrameworkEvent,
    utcnow,
)

logger = logging.getLogger(__name__)

# 候选原文上限
MAX_CANDIDATE_CHARS = 300
# 给助理 / 研报的最近事件窗口与条数
RECENT_EVENT_DAYS = 90
RECENT_EVENT_LIMIT = 8
RECENT_EVENT_TITLE_CHARS = 60
# 研报只看该股相关事件时用的上限
RESEARCH_EVENT_LIMIT = 6
# 框架页候选列表条数
CANDIDATE_LIST_LIMIT = 5
# 动作摘要一行上限与中文符号映射
DETAIL_SUMMARY_CHARS = 80
SUMMARY_OP_SYMBOL = {"gt": ">", "gte": "≥", "lt": "<", "lte": "≤"}
ORDER_STATUS_LABELS = {
    "pending": "挂单中",
    "filled": "已成",
    "cancelled": "已撤",
    "expired": "已过期",
}

SIDE_LABELS = {
    "buy": "买入",
    "add": "加仓",
    "sell": "卖出",
    "reduce": "减仓",
    "hold": "持有",
    "note": "记录",
}

CHECKPOINT_STATUS_LABELS = {
    "open": "待验证",
    "confirmed": "已成立",
    "broken": "已推翻",
    "dropped": "已放弃",
}

BEIJING = timezone(timedelta(hours=8))


class CandidateError(ValueError):
    """候选原文不对（空或太长）。"""


def _clip(text: str, limit: int) -> str:
    value = (text or "").strip()
    if len(value) <= limit:
        return value
    return value[:limit].rstrip() + "…"


def _iso(value: datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


def _event_date(value: datetime | None) -> str:
    """事件日期按北京时间给（模型上下文里和「今天是北京时间」同一口径）。"""
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(BEIJING).date().isoformat()


def record_event(
    db: Session,
    kind: str,
    *,
    title: str,
    security_id: int | None = None,
    ref_type: str = "",
    ref_id: int | None = None,
    detail: dict[str, Any] | None = None,
) -> int:
    """记一条事件，带当时框架版本号；提交由这里完成（调用方主记录应已提交）。"""
    version = framework.current_version(db)
    row = FrameworkEvent(
        kind=kind,
        security_id=security_id,
        ref_type=ref_type,
        ref_id=ref_id,
        title=_clip(title, 160),
        detail_json=json.dumps(detail or {}, ensure_ascii=False),
        framework_version=version,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return int(row.id)


def candidate_json(row: FrameworkCandidate) -> dict[str, Any]:
    return {
        "id": row.id,
        "source": row.source,
        "kind": row.kind,
        "text": row.text,
        "status": row.status,
        "framework_version": row.framework_version,
        "created_at": _iso(row.created_at),
    }


def _candidate_of_message(db: Session, message_id: int) -> FrameworkCandidate | None:
    return db.scalars(
        select(FrameworkCandidate)
        .where(FrameworkCandidate.message_id == message_id)
        .order_by(FrameworkCandidate.id.desc())
        .limit(1)
    ).first()


def record_candidate(
    db: Session,
    *,
    message: AssistantMessage,
    text: str,
) -> tuple[dict[str, Any], bool]:
    """把一条助理回答下的「记进框架」存成待确认候选（不改任何真源、不升版）。

    同一条消息已有候选就返回原条（重复点不新增）；返回 (候选, 是否新建)。
    """
    clean = (text or "").strip()
    if not clean:
        raise CandidateError("写一句要记进框架的话")
    if len(clean) > MAX_CANDIDATE_CHARS:
        raise CandidateError(f"最多 {MAX_CANDIDATE_CHARS} 字，现在 {len(clean)} 字")
    existing = _candidate_of_message(db, int(message.id))
    if existing is not None:
        return candidate_json(existing), False
    version = framework.current_version(db)
    row = FrameworkCandidate(
        source="assistant",
        kind="note",
        text=clean,
        conversation_id=message.conversation_id,
        message_id=message.id,
        framework_version=version,
        status="pending",
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        # 同一条回答被并发点两次：后到的直接复用前一条
        db.rollback()
        existing = _candidate_of_message(db, int(message.id))
        if existing is None:
            raise
        return candidate_json(existing), False
    db.refresh(row)
    return candidate_json(row), True


def list_candidates(db: Session, limit: int = CANDIDATE_LIST_LIMIT) -> list[dict[str, Any]]:
    """待确认候选（最近的在前），只读。"""
    rows = db.scalars(
        select(FrameworkCandidate)
        .where(FrameworkCandidate.status == "pending")
        .order_by(FrameworkCandidate.id.desc())
        .limit(limit)
    ).all()
    return [candidate_json(row) for row in rows]


def _recent_event_rows(
    db: Session,
    *,
    security_id: int | None = None,
    days: int = RECENT_EVENT_DAYS,
    limit: int = RECENT_EVENT_LIMIT,
    include_global: bool = True,
) -> list[FrameworkEvent]:
    cutoff = utcnow() - timedelta(days=days)
    conditions = [FrameworkEvent.created_at >= cutoff]
    if security_id is not None:
        if include_global:
            conditions.append(
                or_(
                    FrameworkEvent.security_id.is_(None),
                    FrameworkEvent.security_id == security_id,
                )
            )
        else:
            conditions.append(FrameworkEvent.security_id == security_id)
    return list(
        db.scalars(
            select(FrameworkEvent)
            .where(*conditions)
            .order_by(FrameworkEvent.id.desc())
            .limit(limit)
        ).all()
    )


def recent_events(
    db: Session,
    *,
    security_id: int | None = None,
    days: int = RECENT_EVENT_DAYS,
    limit: int = RECENT_EVENT_LIMIT,
    include_global: bool = True,
) -> list[dict[str, Any]]:
    """最近的相关事件（90 天内，最近的在前）。

    传 security_id 时取「该股事件 + 全局事件」；不传就是全部全局事件。
    每条只给模型最少信息：{id, kind, title, date}。
    """
    rows = _recent_event_rows(
        db,
        security_id=security_id,
        days=days,
        limit=limit,
        include_global=include_global,
    )
    return [
        {
            "id": row.id,
            "kind": row.kind,
            "title": _clip(row.title, RECENT_EVENT_TITLE_CHARS),
            "date": _event_date(row.created_at),
        }
        for row in rows
    ]


def recent_actions(
    db: Session,
    *,
    security_id: int | None = None,
    days: int = RECENT_EVENT_DAYS,
    limit: int = RECENT_EVENT_LIMIT,
    include_global: bool = True,
) -> list[dict[str, Any]]:
    """最近动作（90 天内，最近的在前），在 recent_events 基础上多一行改动摘要。

    输出 {id, kind, title, date, detail}；recent_events 的形状保持不变。
    """
    rows = _recent_event_rows(
        db,
        security_id=security_id,
        days=days,
        limit=limit,
        include_global=include_global,
    )
    return [
        {
            "id": row.id,
            "kind": row.kind,
            "title": _clip(row.title, RECENT_EVENT_TITLE_CHARS),
            "date": _event_date(row.created_at),
            "detail": event_detail_summary(row.kind, row.detail_json),
        }
        for row in rows
    ]


def _detail_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _summary_clip(text: str) -> str:
    value = (text or "").strip()
    if len(value) <= DETAIL_SUMMARY_CHARS:
        return value
    return value[: DETAIL_SUMMARY_CHARS - 1].rstrip() + "…"


def _num_text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        number = float(value)
        if number.is_integer():
            return str(int(number))
        return f"{number:g}"
    return str(value).strip()


def _date_text(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text[:10] if len(text) >= 10 else ""
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return stamp.astimezone(BEIJING).date().isoformat()


def _account_label(value: Any) -> str:
    text = str(value or "").strip()
    if text in ("sim", "模拟"):
        return "模拟"
    if text in ("real", "实盘"):
        return "实盘"
    return text


def _criterion_part(op: Any, value: Any, metric: str) -> str:
    symbol = SUMMARY_OP_SYMBOL.get(str(op or ""), str(op or ""))
    number = _num_text(value)
    if not number:
        return symbol
    text = number
    if metric:
        try:
            from stock_agent.preferences import _value_text

            text = _value_text(metric, float(value))
        except Exception:  # noqa: BLE001 - 写法兜底用原值，不因格式化失败
            text = number
    return f"{symbol} {text}".strip()


def event_detail_summary(kind: str, detail_json: Any) -> str:
    """把事件 detail 压成一行事实摘要（≤80 字），只讲改了什么，不评价。"""
    detail = _detail_dict(detail_json)
    if not detail:
        return ""
    if kind == "criterion_change":
        before = detail.get("before")
        if isinstance(before, dict) and before:
            metric = str(before.get("metric") or "")
            before_text = _criterion_part(before.get("op"), before.get("value"), metric)
            after_text = _criterion_part(detail.get("op"), detail.get("value"), metric)
            if before_text and after_text and before_text != after_text:
                return _summary_clip(f"{before_text} → {after_text}")
            before_on = bool(before.get("enabled", True))
            after_on = bool(detail.get("enabled", True))
            if before_on != after_on:
                return "停用 → 启用" if after_on else "启用 → 停用"
            if after_text:
                return _summary_clip(f"设为 {after_text}")
            return ""
        after_text = _criterion_part(detail.get("op"), detail.get("value"), "")
        return _summary_clip(f"设为 {after_text}") if after_text else ""
    if kind in ("trade_add", "trade_update"):
        side = SIDE_LABELS.get(str(detail.get("side") or ""), str(detail.get("side") or ""))
        parts = [_account_label(detail.get("account")), side.strip()]
        shares = _num_text(detail.get("shares"))
        price = _num_text(detail.get("price"))
        if shares:
            parts.append(f"{shares} 股")
        if price:
            parts.append(f"@{price} 元")
        text = " ".join(part for part in parts if part)
        tag = str(detail.get("reason_tag") or "").strip()
        if tag:
            text = f"{text} · {tag}" if text else tag
        return _summary_clip(text)
    if kind == "trade_delete":
        subject = f"{detail.get('market') or ''}{detail.get('code') or ''}".strip()
        side = SIDE_LABELS.get(str(detail.get("side") or ""), str(detail.get("side") or ""))
        parts = ["删除交易", _account_label(detail.get("account")), side.strip(), subject]
        return _summary_clip(" ".join(part for part in parts if part))
    if kind == "preference_active":
        verb = "启用" if detail.get("active") else "停用"
        text = str(detail.get("text") or "").strip()
        return _summary_clip(f"{verb}：{text}" if text else verb)
    if kind == "preference_correction":
        reason = str(detail.get("reason_label") or detail.get("reason") or "").strip()
        text = str(detail.get("text") or "").strip()
        parts = [f"原因：{reason}"] if reason else []
        if text:
            parts.append(text)
        return _summary_clip(" · ".join(parts))
    if kind == "checkpoint_judge":
        status = str(detail.get("status") or "")
        label = CHECKPOINT_STATUS_LABELS.get(status, status)
        note = str(detail.get("note") or "").strip()
        text = f"判断点{label}" if label else "判断点判定"
        if note:
            text = f"{text} · {note}"
        return _summary_clip(text)
    if kind == "research_start":
        subject = f"{detail.get('market') or ''}{detail.get('code') or ''}".strip()
        return _summary_clip(f"发起研究 {subject}" if subject else "发起研究")
    if kind in ("order_create", "order_update"):
        side = SIDE_LABELS.get(str(detail.get("side") or ""), str(detail.get("side") or ""))
        parts = []
        if kind == "order_update":
            parts.append("改单")
        elif side:
            parts.append(side.strip())
        shares = _num_text(detail.get("shares"))
        price = _num_text(detail.get("price"))
        if shares:
            parts.append(f"{shares} 股")
        if price:
            parts.append(f"@{price} 元")
        status = str(detail.get("status") or "")
        if status:
            parts.append(ORDER_STATUS_LABELS.get(status, status))
        return _summary_clip(" ".join(part for part in parts if part))
    if kind == "order_cancel":
        status = str(detail.get("status") or "")
        return _summary_clip(ORDER_STATUS_LABELS.get(status, status) or "撤单")
    if kind == "rule_draft":
        generated = _num_text(detail.get("generated"))
        return _summary_clip(f"生成 {generated} 条草案" if generated else "生成规则草案")
    if kind == "rule_adopt":
        text = str(detail.get("text") or "").strip()
        prefix = "改口径阈值" if detail.get("target") == "criterion" else "采纳为偏好规则"
        return _summary_clip(f"{prefix}：{text}" if text else prefix)
    if kind == "rule_dismiss":
        verb = "停用已采纳规则" if detail.get("was_adopted") else "忽略规则草案"
        text = str(detail.get("text") or "").strip()
        return _summary_clip(f"{verb}：{text}" if text else verb)
    if kind == "candidate_adopt":
        text = str(detail.get("text") or "").strip()
        return _summary_clip(f"采纳候选：{text}" if text else "采纳候选")
    if kind == "candidate_dismiss":
        text = str(detail.get("text") or "").strip()
        return _summary_clip(f"不要候选：{text}" if text else "不要候选")
    if kind == "framework_candidate":
        parts = []
        if detail.get("conversation_id"):
            parts.append(f"会话 #{detail.get('conversation_id')}")
        if detail.get("message_id"):
            parts.append(f"消息 #{detail.get('message_id')}")
        return _summary_clip(" · ".join(parts))
    if kind == "suggestion_dismiss":
        title = str(detail.get("title") or "").strip()
        until = _date_text(detail.get("cooldown_until"))
        parts = [title] if title else []
        if until:
            parts.append(f"冷却到 {until}")
        return _summary_clip(" · ".join(parts))
    for key in ("text", "title", "note"):
        value = str(detail.get(key) or "").strip()
        if value:
            return _summary_clip(value)
    return ""
