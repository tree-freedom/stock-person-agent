"""只读、确定性的用户上下文：三处模型调用共用的同一份「我」。

AI 助理、深度研究、推荐卡一句话这三处拿到的用户信息都从这里取：
- 框架四层（framework.context_pack，按层截断的只读快照）；
- 近 90 天差距卡、熟悉度指标与待确认建议（framework_insight / framework_review 的只读结果）；
- 最近动作（事件日志 + 一行改动摘要）；
- 当前个股我说过做过的事实（自选理由、持仓、近 90 天该股交易）；
- 给研报用的我的规则（选股口径 / 偏好原话 / 训练规则）。

全部确定性、不调模型、不改任何真源、不升框架版本；任何一块取不到都只降级为空，
不拖垮问答或研报。写入真源仍必须用户确认，这里只读。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from stock_agent import framework, framework_events, framework_insight, framework_review
from stock_agent.database import (
    ACCOUNT_SIM,
    Security,
    Trade,
    Watchlist,
    utcnow,
)
from stock_agent.trades import positions

logger = logging.getLogger(__name__)

# 给模型的上限：差距结论最多 3 句、单只票最近交易最多 5 笔、待确认建议最多 3 条
MAX_FINDINGS = 3
FOCUS_TRADE_LIMIT = 5
PENDING_LIMIT = 3
PENDING_TITLE_CHARS = 80
# 单条文本截断：我的规则 / 自选理由 / 交易理由 / 失效条件 / 持仓说明
MY_RULE_CHARS = 160
FOCUS_NOTE_CHARS = 200
FOCUS_REASON_CHARS = 120
FOCUS_INVALIDATION_CHARS = 120
FOCUS_HORIZON_CHARS = 60
POSITION_NOTE_CHARS = 60
# 研报 my_rules 每类条数上限（超出截断并注明）
MAX_MY_CRITERIA = 20
MAX_MY_PREFERENCES = 10
MAX_MY_TRAINING = 10
# 记忆文档进研报上下文的上限：截断，避免把整份研究材料撑爆
MY_MEMORY_CHARS = 4000


def _clip(text: Any, limit: int) -> str:
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "…"


def _rollback(db: Session) -> None:
    try:
        db.rollback()
    except Exception:  # noqa: BLE001 - 回滚兜底，不掩盖原错误
        pass


def _focus(db: Session, security_id: int | None, now: datetime) -> dict[str, Any] | None:
    """当前这只票我知道什么：自选理由、持仓、近 90 天交易与原话。"""
    if security_id is None:
        return None
    security = db.get(Security, security_id)
    if security is None:
        return None
    watch = db.scalars(
        select(Watchlist).where(
            Watchlist.security_id == security_id,
            Watchlist.active.is_(True),
        )
    ).first()
    thesis_note = _clip(watch.thesis_note, FOCUS_NOTE_CHARS) if watch is not None else ""

    position: dict[str, Any] | None = None
    try:
        for row in positions(db):
            if row.get("market") != security.market or row.get("code") != security.code:
                continue
            position = {
                "shares": row.get("shares"),
                "avg_cost": row.get("avg_cost"),
                "first_buy_date": str(row.get("first_buy_date") or ""),
                "note": _clip(row.get("note"), POSITION_NOTE_CHARS),
            }
            break
    except Exception as exc:  # noqa: BLE001 - 持仓取不到不挡自选理由与交易
        _rollback(db)
        logger.warning("用户上下文取持仓失败：%s", exc)

    cutoff = framework_insight._cutoff_date(now)  # noqa: SLF001 - 与 90 天回看同一窗口
    rows = db.scalars(
        select(Trade)
        .where(
            Trade.market == security.market,
            Trade.code == security.code,
            Trade.trade_date >= cutoff,
        )
        .order_by(Trade.trade_date.desc(), Trade.id.desc())
        .limit(FOCUS_TRADE_LIMIT)
    ).all()
    recent_trades = [
        {
            "date": row.trade_date,
            "account": "模拟" if (row.account or "") == ACCOUNT_SIM else "实盘",
            "side": framework_events.SIDE_LABELS.get(row.side, row.side),
            "price": row.price,
            "shares": row.shares,
            "reason": _clip(row.reason, FOCUS_REASON_CHARS),
            "reason_tag": (row.reason_tag or "").strip(),
            "horizon": _clip(row.horizon, FOCUS_HORIZON_CHARS),
            "invalidation": _clip(row.invalidation, FOCUS_INVALIDATION_CHARS),
        }
        for row in rows
    ]
    if not thesis_note and position is None and not recent_trades:
        return None
    return {
        "security": {
            "id": security.id,
            "market": security.market,
            "code": security.code,
            "name": security.name,
        },
        "thesis_note": thesis_note,
        "position": position,
        "recent_trades": recent_trades,
    }


def _trim_gap(gap: Any) -> dict[str, Any] | None:
    if not isinstance(gap, dict):
        return None
    findings = [
        str(item).strip()
        for item in (gap.get("findings") or [])
        if str(item).strip()
    ][:MAX_FINDINGS]
    return {**gap, "findings": findings}


def _insight(db: Session, now: datetime) -> dict[str, Any]:
    """近 90 天差距与熟悉度 + 待确认建议；每块单独降级。"""
    gap: dict[str, Any] | None = None
    try:
        gap = _trim_gap(framework_insight.gap_card(db, now))
    except Exception as exc:  # noqa: BLE001
        _rollback(db)
        logger.warning("用户上下文取差距卡失败：%s", exc)
    familiarity: list[dict[str, Any]] = []
    try:
        familiarity = framework_insight.familiarity(db, now)
    except Exception as exc:  # noqa: BLE001
        _rollback(db)
        logger.warning("用户上下文取熟悉度失败：%s", exc)
    pending: list[dict[str, str]] = []
    try:
        items = framework_review.list_suggestions(db, now)
        pending = [
            {
                "id": str(item.get("id") or ""),
                "source_label": str(item.get("source_label") or ""),
                "title": _clip(item.get("title"), PENDING_TITLE_CHARS),
            }
            for item in items[:PENDING_LIMIT]
            if isinstance(item, dict)
        ]
    except Exception as exc:  # noqa: BLE001
        _rollback(db)
        logger.warning("用户上下文取待确认建议失败：%s", exc)
    return {"gap": gap, "familiarity": familiarity, "pending": pending}


def build_user_context(
    db: Session,
    *,
    security_id: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """拼一份用户上下文：{window_days, framework, insight, actions, focus}。

    先读动作 / 差距 / 个股（失败会 rollback），最后取框架上下文包——
    context_pack 会按需挂一条未提交的 FrameworkVersion，放最后才不会被前面的
    降级回滚冲掉，保持原助理「读上下文时顺带建版本、由会话提交」的语义。
    """
    current = now or utcnow()
    actions: list[dict[str, Any]] = []
    try:
        actions = framework_events.recent_actions(
            db, security_id=security_id, limit=framework_events.RECENT_EVENT_LIMIT
        )
    except Exception as exc:  # noqa: BLE001 - 事件取不到不挡其余上下文
        _rollback(db)
        logger.warning("用户上下文取最近动作失败：%s", exc)
    insight = _insight(db, current)
    focus: dict[str, Any] | None = None
    try:
        focus = _focus(db, security_id, current)
    except Exception as exc:  # noqa: BLE001
        _rollback(db)
        logger.warning("用户上下文取当前个股失败：%s", exc)
    pack: dict[str, Any] | None = None
    try:
        pack = framework.context_pack(db)
    except Exception as exc:  # noqa: BLE001
        _rollback(db)
        logger.warning("用户上下文取框架失败：%s", exc)
    return {
        "window_days": framework_insight.INSIGHT_WINDOW_DAYS,
        "framework": pack,
        "insight": insight,
        "actions": actions,
        "focus": focus,
    }


def my_rules(db: Session) -> dict[str, Any] | None:
    """给深度研究用的我的规则：选股口径 + 偏好原话 + 训练规则 + 记忆文档。

    规则只取 criteria: / pref: / training: 三类；风格画像、交易统计、研究标准与
    推荐卡其它块不进这里。记忆文档非空时放在 memory 键下。全空返回 None。
    """
    memory = ""
    try:
        from stock_agent.memory_document import effective_content

        memory = effective_content(db)
    except Exception as exc:  # noqa: BLE001 - 记忆读不出来不挡研报
        _rollback(db)
        logger.warning("用户上下文取记忆失败：%s", exc)
    if len(memory) > MY_MEMORY_CHARS:
        memory = memory[: MY_MEMORY_CHARS - 1].rstrip() + "…"
    compiled = framework.compile_rules(db)
    criteria: list[dict[str, str]] = []
    preferences: list[dict[str, str]] = []
    training_rules: list[dict[str, str]] = []
    for layer in compiled.get("layers") or []:
        if not isinstance(layer, dict):
            continue
        for item in layer.get("items") or []:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or "")
            title = str(item.get("title") or "").strip()
            detail = _clip(item.get("detail"), MY_RULE_CHARS)
            if item_id.startswith("criteria:"):
                criteria.append({"id": item_id, "label": title, "detail": detail})
            elif item_id.startswith("pref:"):
                preferences.append({"id": item_id, "text": detail or title})
            elif item_id.startswith("training:"):
                training_rules.append({"id": item_id, "text": detail or title})
    truncated = False
    if len(criteria) > MAX_MY_CRITERIA:
        criteria = criteria[:MAX_MY_CRITERIA]
        truncated = True
    if len(preferences) > MAX_MY_PREFERENCES:
        preferences = preferences[:MAX_MY_PREFERENCES]
        truncated = True
    if len(training_rules) > MAX_MY_TRAINING:
        training_rules = training_rules[:MAX_MY_TRAINING]
        truncated = True
    if not criteria and not preferences and not training_rules and not memory:
        return None
    payload: dict[str, Any] = {
        "criteria": criteria,
        "preferences": preferences,
        "training_rules": training_rules,
    }
    if memory:
        payload["memory"] = memory
    if truncated:
        payload["note"] = "规则较多，已截断；完整见我的·框架"
    return payload


def gap_findings(db: Session, now: datetime | None = None) -> list[str]:
    """近 90 天差距结论（最多 3 句），给推荐卡一句话用；取不到返回 []。"""
    current = now or utcnow()
    try:
        gap = _trim_gap(framework_insight.gap_card(db, current))
    except Exception as exc:  # noqa: BLE001
        _rollback(db)
        logger.warning("近 90 天差距取不到：%s", exc)
        return []
    if not gap:
        return []
    return list(gap.get("findings") or [])
