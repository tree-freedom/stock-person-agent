"""我的框架：确定性建议引擎 + 确认闭环。

引擎只读地汇总三类待确认建议，不调模型、不自动改任何真源：
1. 口径阈值建议：近 30 天同因「太小不好动手」否掉候选 ≥3 次 → 建议把日成交额口径提到 1 亿；
2. 训练场规则草案：待确认的 training_rules（既有训练场模型草案产生，样本门槛沿用 ≥20 笔 / ≥8 只）；
3. 助理候选：助理回答下「记进框架」存下的 pending 候选。

只有用户点「采纳」才经既有机制改真源（update_criterion / training.adopt_rule / record_note），
下次 GET /api/framework 因 digest 变化升一版；点「不要」只记冷却或状态（口径建议 30 天冷却、
训练场草案与候选不再出现），不改任何真源。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from stock_agent import criteria as criteria_service
from stock_agent import framework_events, training
from stock_agent.criteria import (
    FEEDBACK_REASONS,
    FEEDBACK_WINDOW_DAYS,
    SUGGESTION_MIN_COUNT,
    CriterionError,
    CriterionNotFound,
    criterion_json,
    markets_to_rescan,
    request_rescan,
    update_criterion,
)
from stock_agent.database import (
    Criterion,
    FrameworkCandidate,
    FrameworkEvent,
    FrameworkSuggestionDismissal,
    SentinelFeedback,
    TrainingRule,
    utcnow,
)
from stock_agent.framework_events import BEIJING, CANDIDATE_LIST_LIMIT
from stock_agent.preferences import record_note
from stock_agent.training import (
    SAMPLE_STOCK_TARGET,
    SAMPLE_TRADE_TARGET,
    TrainingRuleError,
    TrainingRuleNotFound,
)

logger = logging.getLogger(__name__)

# 口径建议点「不要」后的冷却期（与反馈窗口一致，不新造数值）
SUGGESTION_COOLDOWN_DAYS = 30
# 引擎（口径 + 训练场草案）一次最多给几条
MAX_ENGINE_SUGGESTIONS = 3
# 并入统一列表的助理候选条数（沿用迭代 2 的候选列表上限）
CANDIDATE_SUGGESTION_LIMIT = CANDIDATE_LIST_LIMIT
# 证据里最多列几条
MAX_EVIDENCE_ITEMS = 5
SOURCE_CRITERIA = "criteria"
SOURCE_TRAINING = "training"
SOURCE_CANDIDATE = "candidate"
SOURCE_LABELS = {
    SOURCE_CRITERIA: "口径建议",
    SOURCE_TRAINING: "训练场草案",
    SOURCE_CANDIDATE: "助理候选",
}


class SuggestionError(ValueError):
    """建议处理不了（底层校验失败）。"""


class SuggestionNotFound(SuggestionError):
    """这条建议不存在、已处理或已失效。"""


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


def _beijing_date(value: datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(BEIJING).date().isoformat()


def _amount_text(value: float) -> str:
    if value >= 1e8:
        return f"{value / 1e8:g} 亿"
    return f"{value / 1e4:g} 万"


def _num_text(value: Any) -> str:
    """阈值写进文案：整数就写整数，避免 1e+08 这种科学计数法。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if number == int(number):
        return str(int(number))
    return f"{number:g}"


def _value_key(value: Any) -> str:
    """阈值写进指纹：整数就写整数（1e8 → 100000000），避免科学计数法。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if number == int(number):
        return str(int(number))
    return f"{number:g}"


def _criteria_fingerprint(suggestion: dict[str, Any]) -> str:
    return (
        f"criteria:{suggestion['tag_key']}:"
        f"{_value_key(suggestion.get('suggested_value'))}"
    )


def _dismissed_fingerprints(db: Session, now: datetime) -> set[str]:
    rows = db.scalars(select(FrameworkSuggestionDismissal)).all()
    return {row.fingerprint for row in rows if _aware(row.cooldown_until) > now}


def visible_criteria_suggestions(
    db: Session, now: datetime | None = None
) -> list[dict[str, Any]]:
    """口径阈值建议：冷却期内不返回；每条补稳定的 id 供前端 / 确认接口使用。"""
    now = now or utcnow()
    dismissed = _dismissed_fingerprints(db, now)
    items: list[dict[str, Any]] = []
    for raw in criteria_service.criteria_suggestions(db, now):
        fingerprint = _criteria_fingerprint(raw)
        if fingerprint in dismissed:
            continue
        items.append({**raw, "id": fingerprint})
    return items


def _feedback_evidence(db: Session, now: datetime) -> list[str]:
    rows = db.scalars(
        select(SentinelFeedback).order_by(SentinelFeedback.id.desc())
    ).all()
    lines = [
        f"{row.name or row.code} · {FEEDBACK_REASONS.get(row.reason, row.reason)}"
        f" · {_beijing_date(row.updated_at)}"
        for row in rows
        if row.action == "dismiss"
        and row.reason == "small"
        and now - _aware(row.updated_at) < timedelta(days=FEEDBACK_WINDOW_DAYS)
    ]
    return lines[:MAX_EVIDENCE_ITEMS]


def _criteria_item(
    suggestion: dict[str, Any], db: Session, now: datetime
) -> dict[str, Any]:
    fingerprint = str(suggestion["id"])
    label = str(suggestion.get("label") or "")
    count = int(suggestion.get("count") or 0)
    current = float(suggestion.get("current_value") or 0.0)
    suggested = float(suggestion.get("suggested_value") or 0.0)
    reason_label = str(
        suggestion.get("reason_label") or FEEDBACK_REASONS.get("small", "")
    )
    return {
        "id": fingerprint,
        "source": SOURCE_CRITERIA,
        "source_label": SOURCE_LABELS[SOURCE_CRITERIA],
        "title": f"把「{label}」从 {_amount_text(current)} 提到 {_amount_text(suggested)}",
        "detail": f"你 {count} 次因为「{reason_label}」否掉小票",
        "sample": (
            f"近 {FEEDBACK_WINDOW_DAYS} 天同因否决 {count} 次"
            f"（门槛 ≥{SUGGESTION_MIN_COUNT} 次）"
        ),
        "effect": (
            f"采纳后「{label}」从 {_amount_text(current)} 改为 {_amount_text(suggested)}，"
            "并重扫今天的候选"
        ),
        "evidence": _feedback_evidence(db, now),
        "event_ids": [],
        "created_at": "",
    }


def _criterion_value_text(
    rule: dict[str, Any], criterion: Criterion | None, key: str
) -> str:
    value = rule.get(key)
    if criterion is not None and criterion.metric == "amount" and isinstance(
        value, (int, float)
    ):
        return _amount_text(float(value))
    return _num_text(value)


def _training_item(
    rule: dict[str, Any], sample: dict[str, Any], db: Session
) -> dict[str, Any]:
    rule_id = int(rule["id"])
    criterion_label = str(rule.get("criterion_label") or "")
    if rule.get("target") == "criterion":
        criterion_id = rule.get("criterion_id")
        criterion = db.get(Criterion, criterion_id) if criterion_id else None
        detail = (
            f"改口径「{criterion_label or '口径'}」："
            f"{_criterion_value_text(rule, criterion, 'criterion_value')} → "
            f"{_criterion_value_text(rule, criterion, 'suggested_value')}"
        )
        effect = "采纳后改这条口径并重扫今天的候选，框架升一版"
    else:
        detail = "记进记忆（偏好规则）"
        effect = "采纳后写进记忆与「交易纪律」，框架升一版"
    evidence: list[str] = []
    basis = str(rule.get("basis") or "").strip()
    if basis:
        evidence.append(f"依据：{basis}")
    for line in rule.get("evidence") or []:
        text = str(line).strip()
        if text and text not in evidence:
            evidence.append(text)
    trades = int(sample.get("trades") or 0)
    stocks = int(sample.get("stocks") or 0)
    is_real = str(rule.get("source") or training.SOURCE_SIM) == training.SOURCE_REAL
    return {
        "id": f"training:{rule_id}",
        "source": SOURCE_TRAINING,
        "source_label": SOURCE_LABELS[SOURCE_TRAINING],
        "title": str(rule.get("text") or "").strip()
        or ("实盘规则草案" if is_real else "训练场规则草案"),
        "detail": detail,
        "sample": (
            f"实盘样本 {trades}/{SAMPLE_TRADE_TARGET} 笔"
            f" · {stocks}/{SAMPLE_STOCK_TARGET} 只"
            if is_real
            else f"模拟样本 {trades}/{SAMPLE_TRADE_TARGET} 笔"
            f" · {stocks}/{SAMPLE_STOCK_TARGET} 只"
        ),
        "effect": effect,
        "evidence": evidence[:MAX_EVIDENCE_ITEMS],
        "event_ids": [],
        "created_at": str(rule.get("created_at") or ""),
    }


def _candidate_event_ids(db: Session, candidate_id: int) -> list[int]:
    rows = db.scalars(
        select(FrameworkEvent.id)
        .where(
            FrameworkEvent.kind == "framework_candidate",
            FrameworkEvent.ref_type == "framework_candidate",
            FrameworkEvent.ref_id == candidate_id,
        )
        .order_by(FrameworkEvent.id)
    ).all()
    return [int(row) for row in rows]


def _candidate_item(db: Session, row: FrameworkCandidate) -> dict[str, Any]:
    evidence: list[str] = []
    parts: list[str] = []
    if row.conversation_id:
        parts.append(f"会话 #{row.conversation_id}")
    if row.message_id:
        parts.append(f"消息 #{row.message_id}")
    if parts:
        evidence.append("来自助理回答 · " + " · ".join(parts))
    return {
        "id": f"candidate:{row.id}",
        "source": SOURCE_CANDIDATE,
        "source_label": SOURCE_LABELS[SOURCE_CANDIDATE],
        "title": str(row.text or "").strip(),
        "detail": "来自助理回答下的「记进框架」",
        "sample": "不设样本门槛（你主动记下）",
        "effect": "采纳后写进「边界与沟通」偏好原话，框架升一版",
        "evidence": evidence,
        "event_ids": _candidate_event_ids(db, int(row.id)),
        "created_at": _iso(row.created_at),
    }


def list_suggestions(db: Session, now: datetime | None = None) -> list[dict[str, Any]]:
    """统一待确认建议：引擎（口径 + 训练场草案，最多 3 条）+ 助理候选（最多 5 条）。只读。"""
    now = now or utcnow()
    items: list[dict[str, Any]] = []
    for raw in visible_criteria_suggestions(db, now):
        if len(items) >= MAX_ENGINE_SUGGESTIONS:
            break
        items.append(_criteria_item(raw, db, now))
    if len(items) < MAX_ENGINE_SUGGESTIONS:
        pending = training.list_rules(db).get("pending", [])
        if pending:
            samples: dict[str, dict[str, Any]] = {}
            for rule in pending:
                if len(items) >= MAX_ENGINE_SUGGESTIONS:
                    break
                source = str(rule.get("source") or training.SOURCE_SIM)
                if source not in samples:
                    if source == training.SOURCE_REAL:
                        sample = training.sample_progress(db, training.SOURCE_REAL)
                    else:
                        summary = training.training_summary(db)
                        sample = summary.get("sample") if isinstance(summary, dict) else {}
                    samples[source] = sample if isinstance(sample, dict) else {}
                items.append(_training_item(rule, samples[source], db))
    candidates = db.scalars(
        select(FrameworkCandidate)
        .where(FrameworkCandidate.status == "pending")
        .order_by(FrameworkCandidate.id.desc())
        .limit(CANDIDATE_SUGGESTION_LIMIT)
    ).all()
    for row in candidates:
        items.append(_candidate_item(db, row))
    return items


def _find_item(db: Session, suggestion_id: str, now: datetime) -> dict[str, Any]:
    for item in list_suggestions(db, now):
        if item["id"] == suggestion_id:
            return item
    raise SuggestionNotFound("这条建议已经失效了")


def _safe_event(db: Session, kind: str, **kwargs: Any) -> None:
    """事件是附加记录：写失败只 warning + rollback，不拖垮已经成功的动作。"""
    try:
        framework_events.record_event(db, kind, **kwargs)
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.warning("框架事件没写上：%s", kind, exc_info=True)


def _rescan_quietly(db: Session) -> None:
    try:
        request_rescan(markets_to_rescan(db))
    except Exception as exc:  # noqa: BLE001
        logger.warning("框架建议采纳后重扫没排上：%s", exc)


def _adopt_criteria(db: Session, suggestion_id: str, now: datetime) -> None:
    raw = next(
        (item for item in visible_criteria_suggestions(db, now) if item["id"] == suggestion_id),
        None,
    )
    if raw is None:
        raise SuggestionNotFound("这条建议已经失效了")
    criterion_id = int(raw["criterion_id"])
    row = db.get(Criterion, criterion_id)
    before = criterion_json(row) if row is not None else None
    try:
        updated = update_criterion(
            db, criterion_id, value=float(raw["suggested_value"])
        )
    except CriterionNotFound as exc:
        raise SuggestionNotFound(str(exc)) from exc
    except CriterionError as exc:
        raise SuggestionError(str(exc)) from exc
    _rescan_quietly(db)
    _safe_event(
        db,
        "criterion_change",
        title=f"改口径：{updated['label']}",
        ref_type="criterion",
        ref_id=criterion_id,
        detail={
            "label": updated["label"],
            "value": updated["value"],
            "op": updated["op"],
            "enabled": updated["enabled"],
            "before": before,
        },
    )


def _adopt_training(db: Session, rule_id: int) -> None:
    row = db.get(TrainingRule, rule_id)
    if row is None or row.status != "pending":
        raise SuggestionNotFound("这条建议已经失效了")
    try:
        result = training.adopt_rule(db, rule_id)
    except TrainingRuleNotFound as exc:
        raise SuggestionNotFound(str(exc)) from exc
    except TrainingRuleError as exc:
        raise SuggestionError(str(exc)) from exc
    if result.get("rescan_needed"):
        _rescan_quietly(db)
    rule = result.get("rule") or {}
    _safe_event(
        db,
        "rule_adopt",
        title=f"采纳规则：{(rule.get('text') or '').strip()}",
        ref_type="training_rule",
        ref_id=rule_id,
        detail={
            "target": rule.get("target"),
            "criterion_id": rule.get("criterion_id"),
            "suggested_value": rule.get("suggested_value"),
            "text": (rule.get("text") or "")[:200],
        },
    )


def _adopt_candidate(db: Session, candidate_id: int) -> None:
    row = db.get(FrameworkCandidate, candidate_id)
    if row is None or row.status != "pending":
        raise SuggestionNotFound("这条建议已经失效了")
    note = record_note(
        db,
        text=row.text,
        source="assistant",
        snapshot={
            "candidate_id": row.id,
            "message_id": row.message_id,
            "conversation_id": row.conversation_id,
        },
    )
    row.status = "adopted"
    row.decided_at = utcnow()
    db.commit()
    _safe_event(
        db,
        "candidate_adopt",
        title=f"采纳候选：{(row.text or '').strip()}",
        ref_type="framework_candidate",
        ref_id=row.id,
        detail={
            "note_id": note.get("id"),
            "conversation_id": row.conversation_id,
            "message_id": row.message_id,
            "text": (row.text or "")[:200],
        },
    )


def _dismiss_criteria(
    db: Session, suggestion_id: str, title: str, now: datetime
) -> None:
    row = db.scalar(
        select(FrameworkSuggestionDismissal).where(
            FrameworkSuggestionDismissal.fingerprint == suggestion_id
        )
    )
    cooldown_until = now + timedelta(days=SUGGESTION_COOLDOWN_DAYS)
    if row is None:
        row = FrameworkSuggestionDismissal(
            fingerprint=suggestion_id,
            source=SOURCE_CRITERIA,
            dismissed_at=now,
            cooldown_until=cooldown_until,
        )
        db.add(row)
    else:
        row.source = SOURCE_CRITERIA
        row.dismissed_at = now
        row.cooldown_until = cooldown_until
    db.commit()
    _safe_event(
        db,
        "suggestion_dismiss",
        title=f"不要建议：{title}",
        ref_type="framework_suggestion",
        detail={
            "fingerprint": suggestion_id,
            "source": SOURCE_CRITERIA,
            "title": (title or "")[:200],
            "cooldown_until": _iso(cooldown_until),
        },
    )


def _dismiss_training(db: Session, rule_id: int) -> None:
    row = db.get(TrainingRule, rule_id)
    if row is None or row.status not in ("pending", "adopted"):
        raise SuggestionNotFound("这条建议已经失效了")
    was_adopted = row.status == "adopted"
    try:
        result = training.dismiss_rule(db, rule_id)
    except TrainingRuleNotFound as exc:
        raise SuggestionNotFound(str(exc)) from exc
    except TrainingRuleError as exc:
        raise SuggestionError(str(exc)) from exc
    verb = "停用已采纳规则" if was_adopted else "忽略规则"
    _safe_event(
        db,
        "rule_dismiss",
        title=f"{verb}：{(result.get('text') or '').strip()}",
        ref_type="training_rule",
        ref_id=rule_id,
        detail={
            "was_adopted": was_adopted,
            "target": result.get("target"),
            "status": result.get("status"),
            "text": (result.get("text") or "")[:200],
        },
    )


def _dismiss_candidate(db: Session, candidate_id: int) -> None:
    row = db.get(FrameworkCandidate, candidate_id)
    if row is None or row.status != "pending":
        raise SuggestionNotFound("这条建议已经失效了")
    row.status = "dismissed"
    row.decided_at = utcnow()
    db.commit()
    _safe_event(
        db,
        "candidate_dismiss",
        title=f"不要候选：{(row.text or '').strip()}",
        ref_type="framework_candidate",
        ref_id=row.id,
        detail={
            "conversation_id": row.conversation_id,
            "message_id": row.message_id,
            "text": (row.text or "")[:200],
        },
    )


def _split_id(suggestion_id: str) -> tuple[str, str]:
    source, _, rest = (suggestion_id or "").partition(":")
    if source not in SOURCE_LABELS or not rest:
        raise SuggestionNotFound("这条建议已经失效了")
    return source, rest


def adopt_suggestion(db: Session, suggestion_id: str) -> None:
    """采纳一条建议：经既有机制改真源（口径 / 训练规则 / 偏好原话）。"""
    now = utcnow()
    item = _find_item(db, suggestion_id, now)
    source, rest = _split_id(suggestion_id)
    if source == SOURCE_CRITERIA:
        _adopt_criteria(db, suggestion_id, now)
    elif source == SOURCE_TRAINING:
        try:
            rule_id = int(rest)
        except ValueError as exc:
            raise SuggestionNotFound("这条建议已经失效了") from exc
        _adopt_training(db, rule_id)
    else:
        try:
            candidate_id = int(rest)
        except ValueError as exc:
            raise SuggestionNotFound("这条建议已经失效了") from exc
        _adopt_candidate(db, candidate_id)
    logger.info("采纳框架建议：%s（%s）", suggestion_id, item.get("source"))


def dismiss_suggestion(db: Session, suggestion_id: str) -> None:
    """不要一条建议：口径建议冷却 30 天；训练场草案 / 助理候选记住不再出现。"""
    now = utcnow()
    item = _find_item(db, suggestion_id, now)
    source, rest = _split_id(suggestion_id)
    if source == SOURCE_CRITERIA:
        _dismiss_criteria(db, suggestion_id, str(item.get("title") or ""), now)
    elif source == SOURCE_TRAINING:
        try:
            rule_id = int(rest)
        except ValueError as exc:
            raise SuggestionNotFound("这条建议已经失效了") from exc
        _dismiss_training(db, rule_id)
    else:
        try:
            candidate_id = int(rest)
        except ValueError as exc:
            raise SuggestionNotFound("这条建议已经失效了") from exc
        _dismiss_candidate(db, candidate_id)
    logger.info("不要框架建议：%s（%s）", suggestion_id, item.get("source"))
