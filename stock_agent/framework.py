"""我的框架：把当前生效的标准编译成只读快照。

真源仍是 criteria / training_rules / style_profiles / preference_notes：
这里只做编译，不改任何阈值、权重或口径；内容摘要变化才在 framework_versions
里新增一个版本（v1 → v2 → …），重复打开不刷版本。
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from stock_agent.criteria import list_criteria
from stock_agent.database import (
    ACCOUNT_SIM,
    FrameworkVersion,
    PreferenceNote,
    StyleProfile,
    Trade,
)
from stock_agent.preferences import rule_lines
from stock_agent.style import load_profile
from stock_agent.thesis import KIND_LABELS
from stock_agent.training import JUDGED_SIDES, REASON_TAGS, adopted_preference_rules

SOURCE_CRITERIA = "你的口径"
SOURCE_ADOPTED = "已采纳"
SOURCE_LEARNED = "从交易学到"
SOURCE_DEFAULT = "系统默认"

LAYERS: tuple[tuple[str, str], ...] = (
    ("selection", "选股口径"),
    ("discipline", "交易纪律"),
    ("research", "研究标准"),
    ("boundaries", "边界与沟通"),
)
LAYER_TITLES = dict(LAYERS)

# 给助理的框架上下文上限：条数 / 字数 / 单条详情截断长度
MAX_CONTEXT_RULES = 40
MAX_CONTEXT_CHARS = 1200
MAX_CONTEXT_DETAIL = 180

RESEARCH_ITEMS: tuple[dict[str, str], ...] = (
    {
        "id": "research:base",
        "title": "证据与克制",
        "detail": (
            "只把材料与结构化行情中出现的内容写成事实；每个重要判断尽量给 evidence；"
            "严格区分事实、推断和待验证假设；不给买卖建议。"
        ),
    },
    {
        "id": "research:target",
        "title": "目标价必答项",
        "detail": (
            "target_price_status 为 resolved 时给出价格区间、推导依据与复核日期；"
            "证据不足填 unresolved，不猜数字；invalidation_condition 写明什么事实出现时作废。"
        ),
    },
    {
        "id": "research:regression",
        "title": "估值回归路径",
        "detail": (
            "目标价 resolved 时必须说清从现在走到目标价靠什么："
            "盈利增长、估值倍数修复、两者都有，或证据不足。"
        ),
    },
    {
        "id": "research:checkpoints",
        "title": "检查点六类",
        "detail": "每份研报最多抽 12 条检查点：" + "、".join(KIND_LABELS.values()) + "。",
    },
)


def _iso(value: datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


def _item(
    *,
    item_id: str,
    layer: str,
    title: str,
    detail: str,
    source: str,
    updated_at: datetime | None = None,
) -> dict[str, Any]:
    return {
        "id": item_id,
        "layer": LAYER_TITLES[layer],
        "layer_key": layer,
        "title": title,
        "detail": detail,
        "source": source,
        "updated_at": _iso(updated_at),
    }


def _parse_iso(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _latest_time(rows: list[Trade]) -> datetime | None:
    values: list[datetime] = []
    for row in rows:
        value = row.updated_at or row.created_at
        if value is None:
            continue
        # 同一会话里刚改过的行是 aware（onupdate=utcnow），从库里读出的旧行是 naive
        # （SQLite 不存时区）：统一补成 UTC 再比较，否则 max() 会抛 TypeError。
        values.append(value if value.tzinfo is not None else value.replace(tzinfo=UTC))
    return max(values) if values else None


def _selection_items(db: Session) -> list[dict[str, Any]]:
    """选股口径：启用的口径 + 最近一次风格画像摘要。"""
    rows = list_criteria(db, enabled_only=True)
    lines = {line["tag_key"]: line for line in rule_lines(db)}
    items: list[dict[str, Any]] = []
    for row in rows:
        line = lines.get(row.tag_key)
        text = str(line["text"]) if line else row.label
        detail = text[len(row.label) :].strip() if text.startswith(row.label) else text
        items.append(
            _item(
                item_id=f"criteria:{row.id}",
                layer="selection",
                title=row.label,
                detail=detail or text,
                source=SOURCE_CRITERIA,
                updated_at=row.updated_at,
            )
        )
    profile = load_profile(db)
    summary = profile.get("summary") if isinstance(profile, dict) else None
    parts = [str(part).strip() for part in summary] if isinstance(summary, list) else []
    parts = [part for part in parts if part]
    if parts:
        style_row = db.scalars(
            select(StyleProfile).order_by(StyleProfile.id.desc()).limit(1)
        ).first()
        items.append(
            _item(
                item_id="style:summary",
                layer="selection",
                title="风格画像",
                detail=" · ".join(parts),
                source=SOURCE_LEARNED,
                updated_at=style_row.created_at if style_row else None,
            )
        )
    return items


def _trade_stats_items(db: Session) -> list[dict[str, Any]]:
    """实盘 / 模拟基础统计：笔数、理由标签、计划持有与失效条件填写率。"""
    rows = list(db.scalars(select(Trade)).all())
    if not rows:
        return []
    sim_count = sum(1 for row in rows if (row.account or "") == ACCOUNT_SIM)
    real_count = len(rows) - sim_count
    latest = _latest_time(rows)
    items = [
        _item(
            item_id="stats:trades",
            layer="discipline",
            title="交易记录",
            detail=f"实盘 {real_count} 笔 · 模拟 {sim_count} 笔",
            source=SOURCE_LEARNED,
            updated_at=latest,
        )
    ]
    judged = [row for row in rows if (row.side or "") in JUDGED_SIDES]
    tagged = [row for row in judged if (row.reason_tag or "").strip()]
    counts: dict[str, int] = {}
    for row in tagged:
        tag = (row.reason_tag or "").strip()
        counts[tag] = counts.get(tag, 0) + 1
    if counts:
        ordered = sorted(
            counts.items(),
            key=lambda pair: (
                -pair[1],
                REASON_TAGS.index(pair[0]) if pair[0] in REASON_TAGS else len(REASON_TAGS),
            ),
        )
        reason_detail = " · ".join(f"{tag} {count}" for tag, count in ordered)
    else:
        reason_detail = "还没有带理由标签的记录"
    items.append(
        _item(
            item_id="stats:reasons",
            layer="discipline",
            title="理由标签",
            detail=reason_detail,
            source=SOURCE_LEARNED,
            updated_at=latest,
        )
    )
    total = len(tagged)
    if total:
        horizon = sum(1 for row in tagged if (row.horizon or "").strip())
        invalidation = sum(1 for row in tagged if (row.invalidation or "").strip())
        plan_detail = (
            f"计划持有填写率 {round(horizon / total * 100, 1):.1f}% · "
            f"失效条件填写率 {round(invalidation / total * 100, 1):.1f}%（带理由 {total} 笔）"
        )
    else:
        plan_detail = "还没有带理由标签的记录"
    items.append(
        _item(
            item_id="stats:plan",
            layer="discipline",
            title="计划持有与失效条件",
            detail=plan_detail,
            source=SOURCE_LEARNED,
            updated_at=latest,
        )
    )
    return items


def _discipline_items(db: Session) -> list[dict[str, Any]]:
    """交易纪律：训练场已采纳偏好规则 + 基础统计（口径已进选股口径，不重复列）。"""
    items: list[dict[str, Any]] = []
    for rule in adopted_preference_rules(db):
        text = str(rule.get("text") or "").strip()
        if not text:
            continue
        items.append(
            _item(
                item_id=f"training:{rule['id']}",
                layer="discipline",
                title="训练场规则",
                detail=text,
                source=SOURCE_ADOPTED,
                updated_at=_parse_iso(str(rule.get("decided_at") or "")),
            )
        )
    items.extend(_trade_stats_items(db))
    return items


def _research_items() -> list[dict[str, Any]]:
    """研究标准：平台默认的研报必答项与检查点要求。"""
    return [
        _item(
            item_id=entry["id"],
            layer="research",
            title=entry["title"],
            detail=entry["detail"],
            source=SOURCE_DEFAULT,
        )
        for entry in RESEARCH_ITEMS
    ]


def _boundary_items(db: Session) -> list[dict[str, Any]]:
    """边界与沟通：生效的 preference_notes 原话。"""
    rows = db.scalars(
        select(PreferenceNote)
        .where(PreferenceNote.active.is_(True))
        .order_by(PreferenceNote.id.desc())
    ).all()
    items: list[dict[str, Any]] = []
    for row in rows:
        text = (row.text or "").strip()
        if not text:
            continue
        items.append(
            _item(
                item_id=f"pref:{row.id}",
                layer="boundaries",
                title=(row.name or "").strip() or "我的表态",
                detail=text,
                source=SOURCE_CRITERIA,
                updated_at=row.created_at,
            )
        )
    return items


def compile_rules(db: Session) -> dict[str, Any]:
    """把四层内容编译成稳定的规则列表（顺序固定，供 digest 与页面共用）。"""
    layers: list[dict[str, Any]] = []
    for key, title in LAYERS:
        if key == "selection":
            items = _selection_items(db)
        elif key == "discipline":
            items = _discipline_items(db)
        elif key == "research":
            items = _research_items()
        else:
            items = _boundary_items(db)
        layers.append({"key": key, "title": title, "count": len(items), "items": items})
    return {"layers": layers}


def _digest(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _latest(db: Session) -> FrameworkVersion | None:
    return db.scalars(
        select(FrameworkVersion).order_by(FrameworkVersion.version.desc()).limit(1)
    ).first()


def ensure_framework(db: Session, *, commit: bool) -> tuple[FrameworkVersion, dict[str, Any]]:
    """取当前版本；内容 digest 变了就新增下一个版本，重复打开不刷版本。

    两个请求同时升版时 version 唯一约束会拦下后写的那一个：回滚后重读，
    同 digest 直接复用别人刚写好的版本，不同则重试一次（最多两轮）。
    """
    for _ in range(2):
        payload = compile_rules(db)
        digest = _digest(payload)
        latest = _latest(db)
        if latest is not None and latest.digest == digest:
            return latest, payload
        next_version = (latest.version if latest is not None else 0) + 1
        row = FrameworkVersion(
            version=next_version,
            digest=digest,
            payload_json=json.dumps(payload, ensure_ascii=False),
            trigger="init" if next_version == 1 else "change",
        )
        db.add(row)
        try:
            db.flush()
            if commit:
                db.commit()
                db.refresh(row)
            return row, payload
        except IntegrityError:
            db.rollback()
    latest = _latest(db)
    if latest is not None:
        payload = compile_rules(db)
        if latest.digest == _digest(payload):
            return latest, payload
    raise RuntimeError("框架版本写入冲突，请重试")


def current_version(db: Session) -> int:
    """当前框架版本号：复用 ensure_framework（内容 digest 变了才升版），不提交事务。"""
    row, _ = ensure_framework(db, commit=False)
    return row.version


def framework_json(db: Session) -> dict[str, Any]:
    """GET /api/framework：当前版本 + 四层只读规则 + 待确认候选（只读）。"""
    row, payload = ensure_framework(db, commit=True)
    layers = payload.get("layers") or []
    total = sum(len(layer.get("items") or []) for layer in layers)
    # 延迟导入：framework_events / framework_review / framework_insight 依赖本模块，避免循环导入
    from stock_agent.framework_events import list_candidates
    from stock_agent.framework_insight import rule_lookback
    from stock_agent.framework_review import list_suggestions

    return {
        "version": row.version,
        "digest": row.digest,
        "trigger": row.trigger,
        "created_at": _iso(row.created_at),
        "total": total,
        "layers": layers,
        "candidates": list_candidates(db),
        "suggestions": list_suggestions(db),
        # 只读回看：不进 payload / digest，不升版
        "lookback": rule_lookback(db),
    }


def _clip_text(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def context_pack(db: Session) -> dict[str, Any]:
    """给助理的框架上下文：{version, rules:[{id, layer, title, detail}]}。

    条数上限 40、总字数上限 1200；超了按层轮流取（每层都保留代表条目），
    截断时写「完整见我的·框架」。不提交事务：由调用方（prepare_chat）统一提交。
    """
    row, payload = ensure_framework(db, commit=False)
    layers = [layer for layer in (payload.get("layers") or []) if isinstance(layer, dict)]
    total_items = sum(len(layer.get("items") or []) for layer in layers)

    chosen: set[str] = set()
    used = 0
    clipped = False
    depth = 0
    while True:
        progressed = False
        for layer in layers:
            items = layer.get("items") or []
            if depth >= len(items):
                continue
            progressed = True
            item = items[depth]
            item_id = str(item.get("id") or "")
            if not item_id or item_id in chosen:
                continue
            title = str(item.get("title") or "")
            raw_detail = str(item.get("detail") or "")
            detail = _clip_text(raw_detail, MAX_CONTEXT_DETAIL)
            if detail != raw_detail:
                clipped = True
            cost = len(title) + len(detail)
            if len(chosen) >= MAX_CONTEXT_RULES or used + cost > MAX_CONTEXT_CHARS:
                continue
            chosen.add(item_id)
            used += cost
        if not progressed:
            break
        depth += 1

    rules: list[dict[str, str]] = []
    for layer in layers:
        for item in layer.get("items") or []:
            item_id = str(item.get("id") or "")
            if item_id not in chosen:
                continue
            rules.append(
                {
                    "id": item_id,
                    "layer": str(layer.get("title") or ""),
                    "title": str(item.get("title") or ""),
                    "detail": _clip_text(str(item.get("detail") or ""), MAX_CONTEXT_DETAIL),
                }
            )
    pack: dict[str, Any] = {"version": row.version, "rules": rules}
    if len(rules) < total_items or clipped:
        pack["note"] = "内容较多，已按层截断；完整见我的·框架"
    return pack
