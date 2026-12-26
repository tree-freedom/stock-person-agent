"""偏好档案：系统当前按什么在挑，加上我说过的每一句。

这一层是 harness 里的「状态」：它得能被读、被改、被版本化。
否则交互产生的信号落不下来——点过的票、写的理由，都停在一次点击里，
下一轮还是老样子，系统也就学不到任何东西。

三块拼起来：
- 规则：当前生效的口径（存在 criteria 表），这里把它翻译成人话；
- 记忆：我说过的每一句，原话留着，停用而不是删除；
- 统计：纠正率——我否掉的次数占实际给我看过的卡数。
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stock_agent import style
from stock_agent.criteria import (
    FEEDBACK_REASONS,
    PUSH_LIMIT,
    _aware,
    _today,
    active_feedback,
    list_criteria,
)
from stock_agent.database import PreferenceNote, SentinelEcho, utcnow

# 每个理由实际会发生什么：界面上照实说，不吹「都生效」。
# sector 真的会改排序（整个行业挪出前 10），seen 真的会屏蔽这只，
# small/unclear 现在只是记下来，攒够才给一条改口径的建议。
REASON_EFFECT: dict[str, str] = {
    "sector": "这个行业我往后排了，这只 30 天不再出现",
    "small": "这只 30 天不再出现，攒够 3 次会建议改流动性那条",
    "seen": "这只 30 天不再出现",
    "unclear": "这只 30 天不再出现，还没变成规则",
    "other": "这只 30 天不再出现，你那句话我记着",
}

# 信号上的纠正只进档案，不动今天的名单：效果不能照抄候选卡那套。
SIGNAL_EFFECT = "我记下了，没动今天的名单"


def _note_effect(source: str, reason: str) -> str:
    """这条纠正实际发生了什么：候选卡和信号上的纠正后果不一样，不能混着说。"""
    if source != "candidate":
        return SIGNAL_EFFECT
    return REASON_EFFECT.get(reason, "这只 30 天不再出现，还没变成规则")

OP_SYMBOL: dict[str, str] = {"gt": ">", "gte": "≥", "lt": "<", "lte": "≤"}


def _value_text(metric: str, value: float) -> str:
    """把阈值写成人话：成交额是元、市盈率是倍、分位是百分比。"""
    if metric == "amount":
        if abs(value) >= 1e8:
            return f"{value / 1e8:g} 亿"
        return f"{value / 1e4:g} 万"
    if metric in {"pe_percentile_3y", "pb_percentile_3y"}:
        return f"{value:g}%"
    if metric in {"total_yield_pct", "net_cash_to_cap_pct", "debt_ratio"}:
        return f"{value:g}%"
    if metric == "roe_trend_3y":
        return f"{value:g} 个百分点"
    if metric in {"pe_ttm", "pb"}:
        return f"{value:g} 倍"
    if metric == "ocf_per_share":
        return f"{value:g} 元"
    return f"{value:g}"


def rule_lines(db: Session) -> list[dict[str, Any]]:
    """当前生效的口径，逐条写成一句中文：这是我真的在用的挑选规则。"""
    lines: list[dict[str, Any]] = []
    for row in list_criteria(db, enabled_only=True):
        symbol = OP_SYMBOL.get(row.op, row.op)
        lines.append(
            {
                "tag_key": row.tag_key,
                "label": row.label,
                "dimension": row.dimension,
                "text": f"{row.label} {symbol} {_value_text(row.metric, row.value)}",
                # 复盘页要拿「最近改过的那条口径」兜底：没有时间就分不出哪条是新的
                # 带 UTC 时区：前端按本地时间显示，裸时间会被当成本地时间差 8 小时
                "updated_at": _aware(row.updated_at).isoformat() if row.updated_at else "",
            }
        )
    return lines


def note_json(row: PreferenceNote) -> dict[str, Any]:
    """一条我说过的话。"""
    try:
        snapshot = json.loads(row.snapshot_json or "{}")
    except json.JSONDecodeError:
        snapshot = {}
    return {
        "id": row.id,
        "market": row.market,
        "code": row.code,
        "name": row.name,
        "industry": row.industry,
        "reason": row.reason,
        "reason_label": FEEDBACK_REASONS.get(row.reason, ""),
        "effect": _note_effect(row.source, row.reason),
        "text": row.text,
        "snapshot": snapshot,
        "source": row.source,
        "active": row.active,
        "created_at": _aware(row.created_at).isoformat() if row.created_at else "",
    }


def record_note(
    db: Session,
    *,
    market: str = "",
    code: str = "",
    name: str = "",
    industry: str = "",
    reason: str = "",
    text: str = "",
    snapshot: dict[str, Any] | None = None,
    source: str = "candidate",
) -> dict[str, Any]:
    """记下我的一次纠正。每次都留一条：改一次口就有一条历史。"""
    note = PreferenceNote(
        market=market,
        code=code,
        name=name,
        industry=industry,
        reason=reason,
        text=text.strip(),
        snapshot_json=json.dumps(snapshot or {}, ensure_ascii=False),
        source=source,
    )
    db.add(note)
    db.commit()
    db.refresh(note)
    return note_json(note)


def list_notes(db: Session, limit: int = 50) -> list[dict[str, Any]]:
    """我说过的每一句，最近的在前。"""
    rows = db.scalars(
        select(PreferenceNote).order_by(PreferenceNote.id.desc()).limit(limit)
    ).all()
    return [note_json(row) for row in rows]


def set_note_active(db: Session, note_id: int, active: bool) -> dict[str, Any]:
    """停用或恢复一条：留着，只是不再采用。"""
    note = db.get(PreferenceNote, note_id)
    if note is None:
        raise LookupError("没有这一条")
    note.active = bool(active)
    db.commit()
    db.refresh(note)
    return note_json(note)


def _window_start(days: int) -> str:
    """窗口的起始日：按应用时区算，和扫描日期同一套。"""
    return (date.fromisoformat(_today()) - timedelta(days=days)).isoformat()


def correction_stats(db: Session, days: int = 7) -> dict[str, Any]:
    """纠正率：我否掉的次数 ÷ 实际给我看过的卡数。

    分母用实际展示过的（sentinel_echo 里 pushed 的行），不是库里存的 50 条——
    没给我看过的也算进去就是自欺，这条规矩和回音的口径一致。
    """
    since = utcnow() - timedelta(days=days)
    cutoff = _window_start(days)
    pushed = db.scalar(
        select(func.count())
        .select_from(SentinelEcho)
        .where(SentinelEcho.kind == "pushed", SentinelEcho.scan_date >= cutoff)
    ) or 0
    # 只算候选卡的纠正：分母是给我看过的卡数，信号上的纠正没有对应的卡，不能混进来
    corrections = db.scalar(
        select(func.count())
        .select_from(PreferenceNote)
        .where(
            PreferenceNote.source == "candidate",
            PreferenceNote.created_at >= since,
        )
    ) or 0
    rate = round(corrections / pushed * 100, 1) if pushed else None
    return {
        "days": days,
        "corrections": corrections,
        "cards_shown": pushed,
        "correction_rate": rate,
        "cards_per_day": PUSH_LIMIT,
    }


def preference_profile(db: Session, days: int = 7) -> dict[str, Any]:
    """档案：规则 + 我说过的 + 纠正率。界面上就是「我以为你想要的」。"""
    window = active_feedback(db)
    cached = style.load_profile(db)
    from stock_agent.training import adopted_preference_rules

    training_rules = [
        {
            "id": row["id"],
            "text": row["text"],
            "basis": row["basis"],
            "created_at": row["created_at"],
        }
        for row in adopted_preference_rules(db)
    ]
    return {
        "rules": rule_lines(db),
        "training_rules": training_rules,
        "blocked_industries": sorted(window["industries"]),
        "memories": list_notes(db, limit=50),
        "stats": correction_stats(db, days=days),
        # 智能体现在按什么在挑：我的画像（从交易和纠正里学出来的）
        "style": {
            "summary": cached.get("summary", []),
            "sample_count": len(cached.get("samples", [])),
            "negatives": len(cached.get("negatives", [])),
        },
    }


def weekly_review_text(db: Session, days: int = 7) -> str:
    """这一周我挑错在哪：只讲事实，不包装成模型的自我反思。"""
    stats = correction_stats(db, days=days)
    since = utcnow() - timedelta(days=days)
    recent: list[dict[str, Any]] = []
    for note in list_notes(db, limit=100):
        try:
            stamp = date.fromisoformat(note["created_at"][:10])
        except (ValueError, TypeError):
            continue
        if stamp >= since.date():
            recent.append(note)
    if not recent:
        return ""
    # 候选卡的纠正和信号上的纠正分开算：后果不同，混在一句里会说不清
    cards = [note for note in recent if note["source"] == "candidate"]
    signals = [note for note in recent if note["source"] != "candidate"]
    by_reason: dict[str, int] = {}
    for note in cards:
        label = note["reason_label"] or "没说理由"
        by_reason[label] = by_reason.get(label, 0) + 1
    lines: list[str] = []
    if cards:
        parts = [f"{label} {count} 只" for label, count in by_reason.items()]
        lines.append(f"这一周你否了 {len(cards)} 只：" + "、".join(parts) + "。")
        industries = sorted({note["industry"] for note in cards if note["industry"]})
        if industries:
            lines.append(
                "你不碰的行业：" + "、".join(industries) + "（这些我已经往后排了）。"
            )
        words = [note["text"] for note in cards if note["text"]]
        if words:
            lines.append("你说过：" + "；".join(words[:3]))
    if signals:
        lines.append(f"信号上你还纠正过 {len(signals)} 次（没动今天的名单）。")
        words = [note["text"] for note in signals if note["text"]]
        if words:
            lines.append("你说过：" + "；".join(words[:3]))
    if stats["correction_rate"] is not None:
        lines.append(
            f"纠正率 {stats['correction_rate']}%（{stats['corrections']} 次 ÷ "
            f"{stats['cards_shown']} 张）。"
        )
    return "\n".join(lines)
