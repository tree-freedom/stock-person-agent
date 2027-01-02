"""关注股票池与更新触发（机会邮件第二板块，每天 08:00/17:00）。

统一关注池（全部只读）：
- 主人当前账号的自选（`watchlist` 里 active=1，来源标签「自选」）；
- 主人当前账号最新持仓（`position_snapshots` 每只取最新 as_of，来源标签「持仓」；
  只取市场 / 代码 / 名称，不读不写股数 / 成本 / 金额等敏感字段，也不对外输出）；
- 股票分析员关注清单 JSON（默认 `/data/opportunity_watchlist.json`，可用
  `OPPORTUNITY_WATCHLIST_FILE` 覆盖；来源标签取 tier，如 首选 / 次选 / 观察池 /
  同花顺自选 / 同花顺持仓）。文件缺失或格式错只降级为空清单，不影响发信。

触发条件（只列真正触发且未处于冷却的，不群发整个关注池）：
1. 新命中规则：关注池股票出现在最新 `daily_screen_hits`，且同股同规则 30 天内未作为
   机会邮件/关注更新发过；这类条目交回 `opportunity_mail` 走现有 L2→L3→估值员→L4
   模型流水线（预算 / 缓存 / 账本同一套）后才允许发信。
2. 进入关注区间：分析员清单若给出结构化 trigger（价格上下限 / PE / PB / 三年分位），
   满足全部条件即触发；未给 trigger 时用固定规则「PE 三年分位或 PB 三年分位从 >20% 降到
   ≤20%」（需要上一次基线，首次建池不触发）。同股同类事件 7 天冷却。
3. 新变化：与基线相比出现新公告（documents 最新 id 大于基线记录）、估值分位变动
   ≥10 个百分点、价格相对上次检查变动 ≥10%，或基线建立后新增自选 / 持仓；均 7 天冷却。

首次基线：`user_settings.opportunity_watch_baseline_at` 不存在时视为首次生效，只记录
基线与「真正成立」的规则命中 / 显式关注区间，不把公告 / 估值 / 价格 / 新增关注等
「新变化」整池群发。已通知事件与基线持久化在 `opportunity_watch_events`（按账号隔离）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from stock_agent.config import Settings, get_settings
from stock_agent.daily_screen import MARKET_LABELS, RULE_BY_KEY, RULE_KEYS
from stock_agent.database import (
    DailyScreenHit,
    Document,
    HKMarketSnapshot,
    OpportunityMailItem,
    OpportunityWatchEvent,
    PositionSnapshot,
    Security,
    ValuationMetric,
    Watchlist,
    get_user_setting,
    set_user_setting,
    utcnow,
)

logger = logging.getLogger(__name__)

BASELINE_KEY = "opportunity_watch_baseline_at"
BASELINE_EVENT_KEY = "baseline"
WATCH_EVENT_COOLDOWN_DAYS = 7
RULE_HIT_COOLDOWN_DAYS = 30
PRICE_MOVE_PCT = 10.0
VALUATION_PERCENTILE_POINTS = 10.0
DEFAULT_PE_PERCENTILE = 20.0
DEFAULT_PB_PERCENTILE = 20.0

SOURCE_ORDER: tuple[str, ...] = (
    "持仓",
    "自选",
    "首选",
    "次选",
    "观察池",
    "同花顺自选",
    "同花顺持仓",
    "分析员",
)
TIER_ALIASES: dict[str, str] = {
    "首选": "首选",
    "first": "首选",
    "preferred": "首选",
    "核心": "首选",
    "次选": "次选",
    "second": "次选",
    "secondary": "次选",
    "观察池": "观察池",
    "观察": "观察池",
    "watch_pool": "观察池",
    "watchpool": "观察池",
    "watch": "观察池",
    "同花顺自选": "同花顺自选",
    "自选": "同花顺自选",
    "watchlist": "同花顺自选",
    "ths_watch": "同花顺自选",
    "同花顺持仓": "同花顺持仓",
    "持仓": "同花顺持仓",
    "holding": "同花顺持仓",
    "holdings": "同花顺持仓",
    "ths_hold": "同花顺持仓",
    "ths_position": "同花顺持仓",
}
ANALYST_TIERS = frozenset({"首选", "次选", "观察池", "同花顺自选", "同花顺持仓"})
DOC_TYPE_LABELS: dict[str, str] = {
    "announcement": "公告",
    "annual_report": "年度报告",
    "interim_report": "中期报告",
    "quarterly_report": "季度报告",
}
WATCH_DOC_TYPES = frozenset(DOC_TYPE_LABELS)
EVENT_TYPE_PRIORITY: dict[str, tuple[int, str, str]] = {
    "watch_range": (0, "watch_range", "进入关注区间"),
    "announcement": (1, "watch_announcement", "新公告"),
    "valuation_move": (2, "watch_change", "关注股票新变化"),
    "price_move": (2, "watch_change", "关注股票新变化"),
    "pool_added": (3, "watch_pool", "新增关注"),
}

TRIGGER_ALIASES: dict[str, tuple[str, ...]] = {
    "price_max": (
        "price_max",
        "max_price",
        "price_lte",
        "price_below",
        "buy_below",
        "trigger_price_10pct_hkd",
        "trigger_price_hkd",
    ),
    "price_min": ("price_min", "min_price", "price_gte", "price_above"),
    "pe_max": ("pe_max", "pe_lte", "pe_below"),
    "pe_min": ("pe_min", "pe_gte", "pe_above"),
    "pb_max": ("pb_max", "pb_lte", "pb_below"),
    "pb_min": ("pb_min", "pb_gte", "pb_above"),
    "pe_percentile_max": (
        "pe_percentile_max",
        "pe_pct_max",
        "pe_percentile_lte",
        "pe_pct_lte",
    ),
    "pe_percentile_min": (
        "pe_percentile_min",
        "pe_pct_min",
        "pe_percentile_gte",
        "pe_pct_gte",
    ),
    "pb_percentile_max": (
        "pb_percentile_max",
        "pb_pct_max",
        "pb_percentile_lte",
        "pb_pct_lte",
    ),
    "pb_percentile_min": (
        "pb_percentile_min",
        "pb_pct_min",
        "pb_percentile_gte",
        "pb_pct_gte",
    ),
}
TRIGGER_CONDITION_TEXT: dict[str, tuple[str, str, str]] = {
    "price_min": ("价格≥", " 元", "{:.2f}"),
    "price_max": ("价格≤", " 元", "{:.2f}"),
    "pe_min": ("PE≥", "", "{:.2f}"),
    "pe_max": ("PE≤", "", "{:.2f}"),
    "pb_min": ("PB≥", "", "{:.2f}"),
    "pb_max": ("PB≤", "", "{:.2f}"),
    "pe_percentile_min": ("PE 三年分位≥", "%", "{:.1f}"),
    "pe_percentile_max": ("PE 三年分位≤", "%", "{:.1f}"),
    "pb_percentile_min": ("PB 三年分位≥", "%", "{:.1f}"),
    "pb_percentile_max": ("PB 三年分位≤", "%", "{:.1f}"),
}
TRIGGER_FIELD_MAP: dict[str, tuple[str, str]] = {
    "price_min": ("price", "价格"),
    "price_max": ("price", "价格"),
    "pe_min": ("pe", "PE"),
    "pe_max": ("pe", "PE"),
    "pb_min": ("pb", "PB"),
    "pb_max": ("pb", "PB"),
    "pe_percentile_min": ("pe_pct", "PE 三年分位"),
    "pe_percentile_max": ("pe_pct", "PE 三年分位"),
    "pb_percentile_min": ("pb_pct", "PB 三年分位"),
    "pb_percentile_max": ("pb_pct", "PB 三年分位"),
}


def _aware(value: datetime | None) -> datetime:
    if value is None:
        return utcnow()
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _iso(stamp: datetime | None) -> str:
    if stamp is None:
        return ""
    return _aware(stamp).isoformat()


def _json_dict(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _json_list(raw: str | None) -> list[Any]:
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _first_number(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _num(value)
    if isinstance(value, str):
        match = re.search(r"-?\d+(?:\.\d+)?", value.replace(",", ""))
        if match:
            return _num(match.group(0))
    return None


def normalize_market(raw: Any, code: str = "") -> str:
    text = re.sub(r"\s+", "", str(raw or "")).upper()
    if text in {"A", "SH", "SZ", "CN", "A股", "沪市", "深市"}:
        return "A"
    if text in {"HK", "HKG", "HKEX", "港股"}:
        return "HK"
    upper_code = str(code or "").strip().upper()
    if upper_code.endswith(".HK"):
        return "HK"
    if upper_code.endswith((".SH", ".SZ")):
        return "A"
    if text:
        return ""
    digits = re.sub(r"\D", "", upper_code)
    if digits and len(digits) <= 5:
        return "HK"
    if digits:
        return "A"
    return ""


def normalize_code(raw: Any, market: str = "") -> str:
    text = str(raw or "").strip().upper()
    text = re.sub(r"\.(SH|SZ|HK|HKG)$", "", text)
    text = re.sub(r"\s+", "", text)
    if not text:
        return ""
    if text.isdigit():
        if market == "A" and len(text) <= 6:
            return text.zfill(6)
        if market == "HK" and len(text) <= 5:
            return text.zfill(5)
    return text


def canonical_tier(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return "分析员"
    lowered = text.lower()
    if text in TIER_ALIASES:
        return TIER_ALIASES[text]
    if lowered in TIER_ALIASES:
        return TIER_ALIASES[lowered]
    for key, label in TIER_ALIASES.items():
        if key in text:
            return label
    return text[:24]


def normalize_trigger(raw: Any) -> dict[str, float]:
    """把分析员清单里的 trigger / watch_range 归一成可计算的条件字典。"""
    if isinstance(raw, dict):
        normalized: dict[str, float] = {}
        nested_price = raw.get("price")
        if isinstance(nested_price, dict):
            if (value := _first_number(nested_price.get("max"))) is not None:
                normalized["price_max"] = value
            if (value := _first_number(nested_price.get("min"))) is not None:
                normalized["price_min"] = value
        range_value = raw.get("price_range") or raw.get("range")
        if isinstance(range_value, (list, tuple)) and len(range_value) == 2:
            low = _first_number(range_value[0])
            high = _first_number(range_value[1])
            if low is not None:
                normalized["price_min"] = low
            if high is not None:
                normalized["price_max"] = high
        elif isinstance(range_value, dict):
            low = _first_number(range_value.get("min") or range_value.get("low"))
            high = _first_number(range_value.get("max") or range_value.get("high"))
            if low is not None:
                normalized["price_min"] = low
            if high is not None:
                normalized["price_max"] = high
        for canonical, aliases in TRIGGER_ALIASES.items():
            if canonical in normalized:
                continue
            for alias in aliases:
                if alias in raw:
                    value = _first_number(raw.get(alias))
                    if value is not None:
                        normalized[canonical] = value
                        break
        return normalized
    if isinstance(raw, str):
        return parse_trigger_text(raw)
    return {}


def parse_trigger_text(text: str) -> dict[str, float]:
    """从常见短句里解析关注区间，例如「价格≤12.5 元」「PE 三年分位≤20%」。"""
    source = str(text or "").replace("＜", "<").replace("＞", ">").strip()
    if not source:
        return {}
    normalized: dict[str, float] = {}
    number = r"(\d+(?:\.\d+)?)"
    price_range = re.search(
        rf"(?:价格|现价|股价|关注区间)[^\d]{{0,8}}{number}\s*[-~–至]\s*{number}\s*元?",
        source,
    )
    if price_range:
        low = float(price_range.group(1))
        high = float(price_range.group(2))
        normalized["price_min"] = min(low, high)
        normalized["price_max"] = max(low, high)
    for key, keywords in (
        ("price_max", ("价格", "现价", "股价", "price")),
        ("price_min", ("价格", "现价", "股价", "price")),
    ):
        op = r"(?:≤|<=|低于|不超过|以下)" if key == "price_max" else r"(?:≥|>=|高于|不低于|以上)"
        match = re.search(rf"(?:{'|'.join(keywords)})\s*{op}\s*{number}", source, re.I)
        if match:
            normalized[key] = float(match.group(1))
    for key, token in (("pe_max", r"PE(?:\(TTM\))?|市盈率"), ("pe_min", r"PE(?:\(TTM\))?|市盈率")):
        op = r"(?:≤|<=|低于|不超过)" if key == "pe_max" else r"(?:≥|>=|高于|不低于)"
        match = re.search(rf"(?:{token})\s*{op}\s*{number}", source, re.I)
        if match:
            normalized[key] = float(match.group(1))
    for key, token in (("pb_max", r"PB|市净率"), ("pb_min", r"PB|市净率")):
        op = r"(?:≤|<=|低于|不超过)" if key == "pb_max" else r"(?:≥|>=|高于|不低于)"
        match = re.search(rf"(?:{token})\s*{op}\s*{number}", source, re.I)
        if match:
            normalized[key] = float(match.group(1))
    pct = re.search(
        rf"(?:(PE|PB)\s*)?(?:三年)?\s*分位\s*(?:≤|<=)\s*{number}\s*%?",
        source,
        re.I,
    )
    if pct:
        value = float(pct.group(2))
        target = (pct.group(1) or "").upper()
        if target == "PE":
            normalized["pe_percentile_max"] = value
        elif target == "PB":
            normalized["pb_percentile_max"] = value
        else:
            normalized["pe_percentile_max"] = value
            normalized["pb_percentile_max"] = value
    return normalized


def trigger_description(trigger: dict[str, float]) -> str:
    parts: list[str] = []
    for key in (
        "price_min",
        "price_max",
        "pe_min",
        "pe_max",
        "pb_min",
        "pb_max",
        "pe_percentile_min",
        "pe_percentile_max",
        "pb_percentile_min",
        "pb_percentile_max",
    ):
        if key not in trigger:
            continue
        prefix, suffix, template = TRIGGER_CONDITION_TEXT[key]
        parts.append(f"{prefix}{template.format(trigger[key])}{suffix}")
    return " 且 ".join(parts)


def trigger_event_key(trigger: dict[str, float]) -> str:
    raw = json.dumps(trigger, ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
    return f"range:{digest}"


def load_analyst_items(settings: Settings) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """读取分析员关注清单 JSON；缺失 / 格式错只返回空清单和原因，不抛异常。"""
    path = settings.opportunity_watchlist_file
    info: dict[str, Any] = {
        "path": str(path),
        "exists": False,
        "loaded": False,
        "count": 0,
        "skipped": 0,
        "error": "",
    }
    if not str(path or "").strip():
        info["error"] = "未配置 OPPORTUNITY_WATCHLIST_FILE"
        return [], info
    if not path.is_file():
        info["error"] = "文件不存在（仅用自选 / 持仓，降级继续）"
        return [], info
    info["exists"] = True
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - 文件格式问题不能拖垮发信
        info["error"] = f"JSON 解析失败（{type(exc).__name__}），已降级为空清单"
        logger.warning("分析员关注清单解析失败：%s（%s）", path, type(exc).__name__)
        return [], info
    raw_items: Any
    if isinstance(data, list):
        raw_items = data
    elif isinstance(data, dict):
        raw_items = (
            data.get("items")
            or data.get("watchlist")
            or data.get("stocks")
            or data.get("list")
        )
        if raw_items is None and (data.get("code") or data.get("symbol")):
            raw_items = [data]
    else:
        raw_items = None
    if not isinstance(raw_items, list):
        info["error"] = "格式无效：需要 JSON 数组或含 items / watchlist 的对象，已降级为空清单"
        logger.warning("分析员关注清单格式无效：%s", path)
        return [], info
    entries: list[dict[str, Any]] = []
    skipped = 0
    for raw in raw_items:
        if not isinstance(raw, dict):
            skipped += 1
            continue
        raw_code = raw.get("code") or raw.get("symbol") or ""
        market = normalize_market(raw.get("market"), str(raw_code))
        code = normalize_code(raw_code, market)
        if not market or not code:
            skipped += 1
            continue
        tier = canonical_tier(raw.get("tier") or raw.get("source") or "分析员")
        note = " ".join(str(raw.get("watch_note") or raw.get("note") or "").split())
        raw_trigger = (
            raw.get("trigger")
            or raw.get("watch_range")
            or raw.get("trigger_condition")
            or raw.get("condition")
        )
        trigger = normalize_trigger(raw_trigger)
        # 分析员清单用 trigger_price_10pct_hkd 给出 10% 要求回报关注价（价格≤该价即进入关注区间）；
        # trigger_price_12pct_hkd 是更严格的参考价，主触发阈值取 10% 档，避免双阈值重复触发。
        if raw.get("trigger_price_10pct_hkd") is not None and "price_max" not in trigger:
            numeric_trigger = normalize_trigger(
                {"trigger_price_10pct_hkd": raw["trigger_price_10pct_hkd"]}
            )
            for cond_key, value in numeric_trigger.items():
                trigger.setdefault(cond_key, value)
        entries.append(
            {
                "market": market,
                "code": code,
                "name": str(raw.get("name") or code).strip(),
                "tier": tier,
                "source": str(raw.get("source") or "").strip(),
                "watch_note": note,
                "trigger": trigger,
                "raw_trigger": raw_trigger if raw_trigger is not None else "",
            }
        )
    info["loaded"] = True
    info["count"] = len(entries)
    info["skipped"] = skipped
    if skipped and not entries:
        info["error"] = f"清单 {len(raw_items)} 条均缺 market / code，已降级为空清单"
    return entries, info


def _source_rank(sources: list[str]) -> int:
    ranks = [SOURCE_ORDER.index(src) for src in sources if src in SOURCE_ORDER]
    return min(ranks) if ranks else len(SOURCE_ORDER) + 1


def _add_member(
    members: dict[tuple[str, str], dict[str, Any]],
    *,
    market: str,
    code: str,
    name: str,
    industry: str,
    security_id: int | None,
    source: str,
    origin: str,
    note: str = "",
    trigger: dict[str, float] | None = None,
    added_at: str = "",
) -> None:
    key = (market, code)
    member = members.get(key)
    if member is None:
        member = {
            "market": market,
            "code": code,
            "name": name or code,
            "industry": industry or "",
            "security_id": security_id,
            "sources": [],
            "origins": [],
            "notes": [],
            "trigger": {},
            "added_at": added_at or "",
        }
        members[key] = member
    else:
        if not member.get("security_id") and security_id:
            member["security_id"] = security_id
        if (not member.get("name") or member["name"] == code) and name:
            member["name"] = name
        if not member.get("industry") and industry:
            member["industry"] = industry
        current_added = str(member.get("added_at") or "")
        if added_at and (not current_added or added_at > current_added):
            member["added_at"] = added_at
    if source and source not in member["sources"]:
        member["sources"].append(source)
    if origin and origin not in member["origins"]:
        member["origins"].append(origin)
    if note and note not in member["notes"]:
        member["notes"].append(note)
    if trigger:
        for cond_key, value in trigger.items():
            member["trigger"].setdefault(cond_key, value)


def build_watch_pool(db: Session, settings: Settings | None = None) -> dict[str, Any]:
    """合并自选 + 最新持仓 + 分析员关注清单，按 market+code 去重并记录来源标签。"""
    settings = settings or get_settings()
    members: dict[tuple[str, str], dict[str, Any]] = {}

    watch_rows = db.execute(
        select(Watchlist, Security)
        .join(Security, Watchlist.security_id == Security.id)
        .where(Watchlist.active.is_(True))
        .order_by(Watchlist.id)
    ).all()
    for watch, security in watch_rows:
        market = normalize_market(security.market, security.code)
        code = normalize_code(security.code, market)
        if not market or not code:
            continue
        _add_member(
            members,
            market=market,
            code=code,
            name=security.name,
            industry=security.industry,
            security_id=security.id,
            source="自选",
            origin="watchlist",
            added_at=_iso(watch.added_at)[:10],
        )

    position_rows = db.scalars(
        select(PositionSnapshot).order_by(
            PositionSnapshot.as_of.desc(), PositionSnapshot.id.desc()
        )
    ).all()
    seen_positions: set[tuple[str, str]] = set()
    security_lookup: dict[tuple[str, str], Security] = {}
    for row in db.scalars(select(Security)).all():
        market = normalize_market(row.market, row.code)
        code = normalize_code(row.code, market)
        if market and code:
            security_lookup[(market, code)] = row
    for position in position_rows:
        market = normalize_market(position.market, position.code)
        code = normalize_code(position.code, market)
        key = (market, code)
        if not market or not code or key in seen_positions:
            continue
        seen_positions.add(key)
        security = security_lookup.get(key)
        _add_member(
            members,
            market=market,
            code=code,
            name=position.name or (security.name if security else code),
            industry=security.industry if security else "",
            security_id=security.id if security else None,
            source="持仓",
            origin="positions",
            added_at=str(position.as_of or ""),
        )

    analyst_items, analyst_info = load_analyst_items(settings)
    if analyst_items:
        codes = {item["code"] for item in analyst_items}
        sec_rows = db.scalars(select(Security).where(Security.code.in_(codes))).all()
        analyst_security = {}
        for row in sec_rows:
            row_market = normalize_market(row.market, row.code)
            row_code = normalize_code(row.code, row_market)
            analyst_security[(row_market, row_code)] = row
        for item in analyst_items:
            key = (item["market"], item["code"])
            security = analyst_security.get(key)
            _add_member(
                members,
                market=item["market"],
                code=item["code"],
                name=(security.name if security else item["name"]),
                industry=security.industry if security else "",
                security_id=security.id if security else None,
                source=item["tier"],
                origin="analyst",
                note=item.get("watch_note") or "",
                trigger=item.get("trigger") or None,
            )

    ordered = sorted(
        members.values(),
        key=lambda m: (_source_rank(m["sources"]), m["market"], m["code"]),
    )
    source_counts: dict[str, int] = {}
    for member in ordered:
        for source in member["sources"]:
            source_counts[source] = source_counts.get(source, 0) + 1
    summary = {
        "total": len(ordered),
        "sources": source_counts,
        "from_watchlist": sum(1 for m in ordered if "watchlist" in m["origins"]),
        "from_positions": sum(1 for m in ordered if "positions" in m["origins"]),
        "from_analyst": sum(1 for m in ordered if "analyst" in m["origins"]),
        "analyst_file": analyst_info,
    }
    return {"members": ordered, "summary": summary}


def _load_market_data(
    db: Session, members: list[dict[str, Any]]
) -> dict[tuple[str, str], dict[str, Any]]:
    keys = [(m["market"], m["code"]) for m in members]
    if not keys:
        return {}
    metric_conditions = [
        and_(ValuationMetric.market == market, ValuationMetric.code == code)
        for market, code in keys
    ]
    metrics = {
        (str(row.market).upper(), str(row.code)): row
        for row in db.scalars(select(ValuationMetric).where(or_(*metric_conditions))).all()
    }
    hit_conditions = [
        and_(DailyScreenHit.market == market, DailyScreenHit.code == code)
        for market, code in keys
    ]
    hit_rows = db.scalars(
        select(DailyScreenHit)
        .where(or_(*hit_conditions))
        .order_by(DailyScreenHit.scan_date.desc(), DailyScreenHit.id.desc())
    ).all()
    hit_prices: dict[tuple[str, str], tuple[float, str]] = {}
    for row in hit_rows:
        key = (str(row.market).upper(), str(row.code))
        if key in hit_prices:
            continue
        snapshot = _json_dict(row.snapshot_json)
        price = _num(snapshot.get("price"))
        if price is not None and price > 0:
            hit_prices[key] = (price, str(row.scan_date or ""))

    hk_codes = [code for market, code in keys if market == "HK"]
    hk_prices: dict[str, tuple[float, str]] = {}
    if hk_codes:
        hk_rows = db.scalars(
            select(HKMarketSnapshot)
            .where(HKMarketSnapshot.code.in_(hk_codes))
            .order_by(HKMarketSnapshot.trade_date.desc())
        ).all()
        for row in hk_rows:
            code = str(row.code)
            if code in hk_prices:
                continue
            price = _num(row.price)
            if price is not None and price > 0:
                hk_prices[code] = (price, str(row.trade_date or ""))

    security_ids = [m["security_id"] for m in members if m.get("security_id")]
    docs_by_security: dict[int, Document] = {}
    if security_ids:
        latest_docs = (
            select(
                Document.security_id.label("security_id"),
                func.max(Document.id).label("max_id"),
            )
            .where(Document.security_id.in_(security_ids))
            .group_by(Document.security_id)
            .subquery()
        )
        for doc in db.scalars(
            select(Document).join(latest_docs, Document.id == latest_docs.c.max_id)
        ).all():
            docs_by_security[int(doc.security_id)] = doc

    snapshots: dict[tuple[str, str], dict[str, Any]] = {}
    for member in members:
        key = (member["market"], member["code"])
        metric = metrics.get(key)
        price_info: tuple[float, str, str] | None = None
        hit_price = hit_prices.get(key)
        hk_price = hk_prices.get(member["code"]) if member["market"] == "HK" else None
        if hit_price and hk_price:
            if hit_price[1] >= hk_price[1]:
                price_info = (hit_price[0], hit_price[1], "每日规则筛行情快照")
            else:
                price_info = (hk_price[0], hk_price[1], "港股行情快照")
        elif hit_price:
            price_info = (hit_price[0], hit_price[1], "每日规则筛行情快照")
        elif hk_price:
            price_info = (hk_price[0], hk_price[1], "港股行情快照")
        doc = docs_by_security.get(int(member["security_id"] or 0))
        latest_doc = (
            {
                "id": int(doc.id),
                "title": str(doc.title or ""),
                "published_at": str(doc.published_at or ""),
                "doc_type": str(doc.doc_type or ""),
                "source_name": str(doc.source_name or ""),
                "source_url": str(doc.source_url or ""),
            }
            if doc is not None
            else None
        )
        snapshots[key] = {
            "price": price_info[0] if price_info else None,
            "price_as_of": price_info[1] if price_info else "",
            "price_source": price_info[2] if price_info else "",
            "pe": _num(metric.pe_now) if metric else None,
            "pb": _num(metric.pb_now) if metric else None,
            "pe_pct": _num(metric.pe_percentile_3y) if metric else None,
            "pb_pct": _num(metric.pb_percentile_3y) if metric else None,
            "valuation_as_of": str(metric.as_of or "") if metric else "",
            "latest_doc": latest_doc,
        }
    return snapshots


def _latest_rule_hits(
    db: Session, members: list[dict[str, Any]]
) -> dict[tuple[str, str], list[DailyScreenHit]]:
    pool_keys = {(m["market"], m["code"]) for m in members}
    result: dict[tuple[str, str], list[DailyScreenHit]] = {}
    if not pool_keys:
        return result
    for rule in RULE_KEYS:
        meta = RULE_BY_KEY.get(rule, {})
        for market in ("A", "HK"):
            if market not in (meta.get("markets") or ()):
                continue
            day = db.scalar(
                select(func.max(DailyScreenHit.scan_date)).where(
                    DailyScreenHit.rule == rule,
                    DailyScreenHit.market == market,
                )
            )
            if not day:
                continue
            hits = db.scalars(
                select(DailyScreenHit)
                .where(
                    DailyScreenHit.rule == rule,
                    DailyScreenHit.market == market,
                    DailyScreenHit.scan_date == day,
                )
                .order_by(DailyScreenHit.rank, DailyScreenHit.code)
            ).all()
            for hit in hits:
                key = (str(hit.market).upper(), str(hit.code))
                if key in pool_keys:
                    result.setdefault(key, []).append(hit)
    return result


def _baseline_payload(member: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
    doc = snapshot.get("latest_doc") or {}
    return {
        "price": snapshot.get("price"),
        "price_as_of": snapshot.get("price_as_of") or "",
        "price_source": snapshot.get("price_source") or "",
        "pe": snapshot.get("pe"),
        "pb": snapshot.get("pb"),
        "pe_pct": snapshot.get("pe_pct"),
        "pb_pct": snapshot.get("pb_pct"),
        "valuation_as_of": snapshot.get("valuation_as_of") or "",
        "last_doc_id": doc.get("id"),
        "last_doc_published_at": doc.get("published_at") or "",
        "sources": list(member.get("sources") or []),
    }


def _snapshot_numbers(snapshot: dict[str, Any]) -> list[str]:
    parts: list[str] = []
    price = snapshot.get("price")
    if price is not None:
        as_of = snapshot.get("price_as_of") or ""
        parts.append(f"现价 {price:.2f}" + (f"（{as_of}）" if as_of else ""))
    pe = snapshot.get("pe")
    pe_pct = snapshot.get("pe_pct")
    if pe is not None:
        parts.append(f"PE(TTM) {pe:.2f}")
    if pe_pct is not None:
        parts.append(f"PE 三年分位 {pe_pct:.1f}%")
    pb = snapshot.get("pb")
    pb_pct = snapshot.get("pb_pct")
    if pb is not None:
        parts.append(f"PB {pb:.2f}")
    if pb_pct is not None:
        parts.append(f"PB 三年分位 {pb_pct:.1f}%")
    if not parts and snapshot.get("valuation_as_of"):
        parts.append(f"估值数据日期 {snapshot['valuation_as_of']}")
    return parts or ["缺数据"]


def _trigger_satisfied(
    trigger: dict[str, float], snapshot: dict[str, Any]
) -> tuple[bool, list[str]]:
    if not trigger:
        return False, []
    details: list[str] = []
    satisfied = True
    for key, limit in trigger.items():
        field_name, _label = TRIGGER_FIELD_MAP[key]
        current = _num(snapshot.get(field_name))
        prefix, suffix, template = TRIGGER_CONDITION_TEXT[key]
        if current is None:
            satisfied = False
            continue
        good = current >= limit if key.endswith("_min") else current <= limit
        if not good:
            satisfied = False
        details.append(
            f"{prefix}{template.format(limit)}{suffix}（当前 {template.format(current)}{suffix}）"
        )
    return satisfied and len(details) == len(trigger), details


def _cooldown_active(
    row: OpportunityWatchEvent | None, stamp: datetime, days: int
) -> bool:
    if row is None or row.status != "notified" or row.notified_at is None:
        return False
    return _aware(row.notified_at) > stamp - timedelta(days=days)


def _event(
    *,
    event_key: str,
    event_type: str,
    reason: str,
    rule: str,
    rule_label: str,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "event_key": event_key,
        "event_type": event_type,
        "reason": reason,
        "rule": rule,
        "rule_label": rule_label,
        "detail": detail or {},
    }


def _merge_events(
    member: dict[str, Any], events: list[dict[str, Any]], snapshot: dict[str, Any]
) -> dict[str, Any]:
    ordered = sorted(
        events, key=lambda e: EVENT_TYPE_PRIORITY.get(e["event_type"], (9, "", ""))[0]
    )
    primary_type = ordered[0]["event_type"]
    _priority, rule, rule_label = EVENT_TYPE_PRIORITY.get(
        primary_type, (9, "watch_change", "关注股票新变化")
    )
    reasons = [str(event["reason"]) for event in ordered]
    notes = member.get("notes") or []
    basis_parts = [
        "关注股票更新（0 模型规则触发）；关注来源："
        + "、".join(member.get("sources") or ["关注池"])
        + "；只读使用主人自选 / 持仓与股票分析员关注清单"
    ]
    if notes:
        basis_parts.append(
            "关注备注："
            + "；".join(str(note)[:200] for note in notes[:2])
        )
    if snapshot.get("price") is not None:
        price_source = snapshot.get("price_source") or "行情快照"
        price_as_of = snapshot.get("price_as_of") or "日期未知"
        basis_parts.append(
            f"行情：{price_source} {price_as_of} 现价 {snapshot['price']:.2f}"
        )
    if snapshot.get("valuation_as_of"):
        basis_parts.append(
            f"估值分位来自 valuation_metrics（as_of {snapshot['valuation_as_of']}）"
        )
    if snapshot.get("latest_doc"):
        doc = snapshot["latest_doc"]
        doc_url = str(doc.get("source_url") or "").strip()
        doc_type_label = DOC_TYPE_LABELS.get(
            str(doc.get("doc_type") or ""), str(doc.get("doc_type") or "公告")
        )
        doc_title = " ".join(str(doc.get("title") or "").split())
        doc_source = " ".join(str(doc.get("source_name") or "").split())
        doc_text = (
            f"公告来源：{doc_source or '公开披露'}《{doc_title}》"
            f"（{doc.get('published_at') or '日期未知'}，{doc_type_label}）"
        )
        if doc_url:
            doc_text += f" {doc_url}"
        basis_parts.append(doc_text)
    basis_parts.append("触发依据：" + "；".join(reasons))
    risks = [
        "关注股票更新由规则自动触发（价格 / 估值 / 公告 / 自选与持仓变动），"
        "未经模型独立核查；仅作研究提醒，不构成投资建议",
        "公开行情 / 估值 / 公告数据可能缺失、延迟或口径变化；缺数据不按 0 计",
    ]
    event_types = {event["event_type"] for event in ordered}
    if "watch_range" in event_types:
        risks.append(
            "关注区间 / 触发阈值来自股票分析员关注清单或固定规则，"
            "阈值不是目标价或买卖建议"
        )
    if "announcement" in event_types:
        risks.append("公告正文未在本次更新中做独立核查，请以公告原文为准")
    return {
        "member": member,
        "event_keys": [event["event_key"] for event in ordered],
        "event_types": [event["event_type"] for event in ordered],
        "events": [
            {
                "event_key": event["event_key"],
                "event_type": event["event_type"],
                "reason": event["reason"],
            }
            for event in ordered
        ],
        "reasons": reasons,
        "rule": rule,
        "rule_label": rule_label,
        "key_numbers": _snapshot_numbers(snapshot),
        "basis": "；".join(basis_parts),
        "risks": risks,
        "detail": {event["event_key"]: event.get("detail") or {} for event in ordered},
    }


def evaluate_watch_pool(
    db: Session,
    settings: Settings | None = None,
    *,
    now: datetime | None = None,
    pool: dict[str, Any] | None = None,
    recent_sent: set[tuple[str, str, str]] | None = None,
    dismissed: set[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """评估关注池触发（只读评估，不写事件 / 基线；调用方发送成功后再落状态）。"""
    settings = settings or get_settings()
    stamp = _aware(now)
    pool = pool or build_watch_pool(db, settings)
    members: list[dict[str, Any]] = list(pool["members"])
    baseline_row_key = get_user_setting(db, BASELINE_KEY)
    baseline_mode = baseline_row_key is None
    baseline_at = str(baseline_row_key.value or "") if baseline_row_key else ""
    if recent_sent is None:
        since = stamp - timedelta(days=RULE_HIT_COOLDOWN_DAYS)
        items = db.scalars(
            select(OpportunityMailItem).where(OpportunityMailItem.sent_at >= since)
        ).all()
        recent_sent = {
            (str(item.market).upper(), str(item.code), str(item.rule)) for item in items
        }
    dismissed = dismissed or set()

    baseline_rows = db.scalars(
        select(OpportunityWatchEvent).where(
            OpportunityWatchEvent.event_key == BASELINE_EVENT_KEY
        )
    ).all()
    baselines = {
        (str(row.market).upper(), str(row.code)): _json_dict(row.detail_json)
        for row in baseline_rows
        if row.status == "baseline"
    }
    notified_rows = db.scalars(
        select(OpportunityWatchEvent).where(
            OpportunityWatchEvent.event_key != BASELINE_EVENT_KEY
        )
    ).all()
    notified = {
        (str(row.market).upper(), str(row.code), str(row.event_key)): row
        for row in notified_rows
    }

    snapshots = _load_market_data(db, members)
    hits_by_member = _latest_rule_hits(db, members)
    baseline_frames: dict[tuple[str, str], dict[str, Any]] = {}
    active_event_keys: dict[tuple[str, str], list[str]] = {}
    rule_triggers: list[dict[str, Any]] = []
    updates: list[dict[str, Any]] = []
    suppressed = 0

    for member in members:
        key = (member["market"], member["code"])
        if key in dismissed:
            continue
        snapshot = snapshots.get(key) or {}
        baseline = baselines.get(key)
        baseline_frames[key] = _baseline_payload(member, snapshot)
        events: list[dict[str, Any]] = []

        for hit in hits_by_member.get(key, []):
            rule = str(hit.rule or "")
            if not rule:
                continue
            if (key[0], key[1], rule) in recent_sent:
                continue
            event_key = f"rule:{rule}"
            if _cooldown_active(
                notified.get((key[0], key[1], event_key)),
                stamp,
                RULE_HIT_COOLDOWN_DAYS,
            ):
                suppressed += 1
                continue
            rule_label = str(RULE_BY_KEY.get(rule, {}).get("label") or rule)
            rule_triggers.append(
                {
                    "member": member,
                    "hit": hit,
                    "rule": rule,
                    "rule_label": rule_label,
                    "event_key": event_key,
                    "event_type": "rule_hit",
                    "reason": f"新命中{rule_label}",
                    "sources": list(member.get("sources") or []),
                }
            )

        def add_event(
            candidate: dict[str, Any],
            cooldown_days: int = WATCH_EVENT_COOLDOWN_DAYS,
            *,
            _key: tuple[str, str] = key,
            _events: list[dict[str, Any]] = events,
            _notified: dict[tuple[str, str, str], OpportunityWatchEvent] = notified,
            _stamp: datetime = stamp,
        ) -> None:
            nonlocal suppressed
            if _cooldown_active(
                _notified.get((_key[0], _key[1], candidate["event_key"])),
                _stamp,
                cooldown_days,
            ):
                suppressed += 1
                return
            _events.append(candidate)

        trigger = member.get("trigger") or {}
        if trigger:
            ok, condition_details = _trigger_satisfied(trigger, snapshot)
            if ok:
                add_event(
                    _event(
                        event_key=trigger_event_key(trigger),
                        event_type="watch_range",
                        reason="进入关注区间：" + "；".join(condition_details),
                        rule="watch_range",
                        rule_label="进入关注区间",
                        detail={"trigger": trigger, "conditions": condition_details},
                    )
                )
        elif baseline is not None and not baseline_mode:
            old_pe_pct = _num(baseline.get("pe_pct"))
            old_pb_pct = _num(baseline.get("pb_pct"))
            new_pe_pct = _num(snapshot.get("pe_pct"))
            new_pb_pct = _num(snapshot.get("pb_pct"))
            range_reasons: list[str] = []
            if (
                old_pe_pct is not None
                and new_pe_pct is not None
                and old_pe_pct > DEFAULT_PE_PERCENTILE
                and new_pe_pct <= DEFAULT_PE_PERCENTILE
            ):
                range_reasons.append(
                    f"PE 三年分位 {old_pe_pct:.1f}%→{new_pe_pct:.1f}%"
                    f"（≤{DEFAULT_PE_PERCENTILE:.0f}%）"
                )
            if (
                old_pb_pct is not None
                and new_pb_pct is not None
                and old_pb_pct > DEFAULT_PB_PERCENTILE
                and new_pb_pct <= DEFAULT_PB_PERCENTILE
            ):
                range_reasons.append(
                    f"PB 三年分位 {old_pb_pct:.1f}%→{new_pb_pct:.1f}%"
                    f"（≤{DEFAULT_PB_PERCENTILE:.0f}%）"
                )
            if range_reasons:
                add_event(
                    _event(
                        event_key="range:default",
                        event_type="watch_range",
                        reason="进入关注区间：" + "；".join(range_reasons),
                        rule="watch_range",
                        rule_label="进入关注区间",
                        detail={
                            "rule": "pe_pb_percentile_le_20",
                            "pe_pct": [old_pe_pct, new_pe_pct],
                            "pb_pct": [old_pb_pct, new_pb_pct],
                        },
                    )
                )

        if baseline is None:
            if not baseline_mode:
                add_event(
                    _event(
                        event_key="pool_added",
                        event_type="pool_added",
                        reason="新增关注/持仓：" + "、".join(member.get("sources") or ["关注池"]),
                        rule="watch_pool",
                        rule_label="新增关注",
                        detail={
                            "sources": member.get("sources") or [],
                            "added_at": member.get("added_at") or "",
                        },
                    )
                )
        else:
            old_pe_pct = _num(baseline.get("pe_pct"))
            old_pb_pct = _num(baseline.get("pb_pct"))
            new_pe_pct = _num(snapshot.get("pe_pct"))
            new_pb_pct = _num(snapshot.get("pb_pct"))
            move_reasons: list[str] = []
            if (
                old_pe_pct is not None
                and new_pe_pct is not None
                and abs(new_pe_pct - old_pe_pct) >= VALUATION_PERCENTILE_POINTS
            ):
                move_reasons.append(
                    f"PE 三年分位 {old_pe_pct:.1f}%→{new_pe_pct:.1f}%"
                    f"（{new_pe_pct - old_pe_pct:+.1f} 个百分点）"
                )
            if (
                old_pb_pct is not None
                and new_pb_pct is not None
                and abs(new_pb_pct - old_pb_pct) >= VALUATION_PERCENTILE_POINTS
            ):
                move_reasons.append(
                    f"PB 三年分位 {old_pb_pct:.1f}%→{new_pb_pct:.1f}%"
                    f"（{new_pb_pct - old_pb_pct:+.1f} 个百分点）"
                )
            if move_reasons:
                add_event(
                    _event(
                        event_key="valuation_move",
                        event_type="valuation_move",
                        reason="估值分位明显变动：" + "；".join(move_reasons),
                        rule="watch_change",
                        rule_label="关注股票新变化",
                        detail={
                            "pe_pct": [old_pe_pct, new_pe_pct],
                            "pb_pct": [old_pb_pct, new_pb_pct],
                            "threshold_points": VALUATION_PERCENTILE_POINTS,
                        },
                    )
                )
            old_price = _num(baseline.get("price"))
            new_price = _num(snapshot.get("price"))
            if (
                old_price is not None
                and old_price > 0
                and new_price is not None
                and new_price > 0
            ):
                change_pct = (new_price - old_price) / old_price * 100
                if abs(change_pct) >= PRICE_MOVE_PCT:
                    add_event(
                        _event(
                            event_key="price_move",
                            event_type="price_move",
                            reason=(
                                f"价格较上次检查变动 {change_pct:+.1f}%："
                                f"{old_price:.2f}→{new_price:.2f}"
                            ),
                            rule="watch_change",
                            rule_label="关注股票新变化",
                            detail={
                                "price": [old_price, new_price],
                                "change_pct": round(change_pct, 2),
                                "threshold_pct": PRICE_MOVE_PCT,
                            },
                        )
                    )
            latest_doc = snapshot.get("latest_doc") or {}
            old_doc_id = baseline.get("last_doc_id")
            new_doc_id = latest_doc.get("id")
            doc_type = str(latest_doc.get("doc_type") or "")
            if (
                new_doc_id is not None
                and (old_doc_id is None or int(new_doc_id) > int(old_doc_id))
                and doc_type in WATCH_DOC_TYPES
            ):
                add_event(
                    _event(
                        event_key="announcement",
                        event_type="announcement",
                        reason=(
                            f"新公告：《{latest_doc.get('title') or '未命名公告'}》"
                            f"（{latest_doc.get('published_at') or '日期未知'}，"
                            f"{DOC_TYPE_LABELS.get(doc_type, doc_type)}）"
                        ),
                        rule="watch_announcement",
                        rule_label="新公告",
                        detail={"document": latest_doc},
                    )
                )

        if events:
            merged = _merge_events(member, events, snapshot)
            updates.append(merged)
            active_event_keys[key] = list(merged["event_keys"])

    rule_triggers.sort(
        key=lambda t: (
            _source_rank(t["member"].get("sources") or []),
            RULE_KEYS.index(t["rule"]) if t["rule"] in RULE_KEYS else len(RULE_KEYS),
            0 if (t["hit"].market or "").upper() == "A" else 1,
            int(t["hit"].rank or 0),
            str(t["hit"].code or ""),
        )
    )
    updates.sort(
        key=lambda u: (
            _source_rank(u["member"].get("sources") or []),
            u["member"]["market"],
            u["member"]["code"],
        )
    )
    return {
        "pool": pool["summary"],
        "members": members,
        "baseline_mode": baseline_mode,
        "baseline_at": baseline_at,
        "rule_triggers": rule_triggers,
        "updates": updates,
        "suppressed": suppressed,
        "snapshots": baseline_frames,
        "active_event_keys": active_event_keys,
    }


def notify_events(
    db: Session,
    items: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    subject: str = "",
) -> int:
    """把已发送邮件里的关注更新事件写成 notified（冷却 / 去重依据，不 commit）。"""
    stamp = _aware(now)
    marked = 0
    for item in items:
        if item.get("section") != "watch":
            continue
        market = str(item.get("market") or "A").upper()
        code = str(item.get("code") or "")
        name = str(item.get("name") or "")
        events = item.get("watch_events")
        if not isinstance(events, list) or not events:
            events = [
                {
                    "event_key": key,
                    "event_type": str((item.get("watch_event_types") or ["watch_change"])[0]),
                    "reason": "；".join(item.get("watch_reasons") or []),
                }
                for key in (item.get("watch_event_keys") or [])
            ]
        for event in events:
            if not isinstance(event, dict):
                continue
            event_key = str(event.get("event_key") or "").strip()
            if not event_key:
                continue
            row = db.scalar(
                select(OpportunityWatchEvent).where(
                    OpportunityWatchEvent.market == market,
                    OpportunityWatchEvent.code == code,
                    OpportunityWatchEvent.event_key == event_key,
                )
            )
            if row is None:
                row = OpportunityWatchEvent(
                    market=market,
                    code=code,
                    name=name,
                    event_key=event_key,
                    event_type=str(event.get("event_type") or "watch_change"),
                    status="notified",
                    reason=str(event.get("reason") or ""),
                    sources_json=json.dumps(
                        item.get("watch_sources") or [], ensure_ascii=False
                    ),
                    detail_json=json.dumps(
                        (item.get("watch_detail") or {}).get(event_key, {}),
                        ensure_ascii=False,
                    ),
                    notified_at=stamp,
                    email_subject=subject[:300],
                )
                db.add(row)
            else:
                row.name = name or row.name
                row.event_type = str(event.get("event_type") or row.event_type)
                row.status = "notified"
                row.reason = str(event.get("reason") or "")
                row.sources_json = json.dumps(
                    item.get("watch_sources") or [], ensure_ascii=False
                )
                row.detail_json = json.dumps(
                    (item.get("watch_detail") or {}).get(event_key, {}),
                    ensure_ascii=False,
                )
                row.notified_at = stamp
                row.email_subject = subject[:300]
                row.updated_at = stamp
            marked += 1
    db.flush()
    return marked


def update_baselines(
    db: Session,
    evaluation: dict[str, Any],
    sent_event_keys: set[str] | None = None,
    *,
    now: datetime | None = None,
    commit: bool = True,
) -> int:
    """更新关注股基线快照；有未发送的确定性事件时保留旧基线以便下一轮续发。"""
    stamp = _aware(now)
    sent = set(sent_event_keys or set())
    members: list[dict[str, Any]] = list(evaluation.get("members") or [])
    if not members:
        if commit:
            db.commit()
        return 0
    snapshots = evaluation.get("snapshots") or {}
    active_keys = evaluation.get("active_event_keys") or {}
    baseline_mode = bool(evaluation.get("baseline_mode"))
    rows = db.scalars(
        select(OpportunityWatchEvent).where(
            OpportunityWatchEvent.event_key == BASELINE_EVENT_KEY
        )
    ).all()
    existing = {(str(row.market).upper(), str(row.code)): row for row in rows}
    updated = 0
    for member in members:
        key = (member["market"], member["code"])
        snapshot = snapshots.get(key)
        if not snapshot:
            continue
        active = set(active_keys.get(key) or [])
        row = existing.get(key)
        if row is None:
            if not baseline_mode and not active.issubset(sent):
                continue
            row = OpportunityWatchEvent(
                market=key[0],
                code=key[1],
                name=str(member.get("name") or ""),
                event_key=BASELINE_EVENT_KEY,
                event_type="baseline",
                status="baseline",
                reason="",
                sources_json=json.dumps(member.get("sources") or [], ensure_ascii=False),
                detail_json=json.dumps(snapshot, ensure_ascii=False),
                notified_at=None,
                email_subject="",
            )
            db.add(row)
            updated += 1
            continue
        if not baseline_mode and active and not active.issubset(sent):
            continue
        row.name = str(member.get("name") or row.name)
        row.sources_json = json.dumps(member.get("sources") or [], ensure_ascii=False)
        row.detail_json = json.dumps(snapshot, ensure_ascii=False)
        row.updated_at = stamp
        updated += 1
    if baseline_mode and updated > 0:
        set_user_setting(db, BASELINE_KEY, stamp.isoformat())
    if commit:
        db.commit()
    else:
        db.flush()
    return updated


def status(
    db: Session,
    settings: Settings | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """设置页关注池摘要（只读）。"""
    settings = settings or get_settings()
    stamp = _aware(now)
    pool = build_watch_pool(db, settings)
    baseline_row = get_user_setting(db, BASELINE_KEY)
    notified_rows = db.scalars(
        select(OpportunityWatchEvent).where(
            OpportunityWatchEvent.event_key != BASELINE_EVENT_KEY,
            OpportunityWatchEvent.status == "notified",
        )
    ).all()
    timestamps = [
        _aware(row.notified_at) for row in notified_rows if row.notified_at is not None
    ]
    last_notified = max(timestamps) if timestamps else None
    return {
        "total": pool["summary"]["total"],
        "sources": pool["summary"]["sources"],
        "from_watchlist": pool["summary"]["from_watchlist"],
        "from_positions": pool["summary"]["from_positions"],
        "from_analyst": pool["summary"]["from_analyst"],
        "analyst_file": pool["summary"]["analyst_file"],
        "baseline_at": str(baseline_row.value or "") if baseline_row else "",
        "last_notified_at": _iso(last_notified),
        "notified_events": len(notified_rows),
        "cooldown_days": WATCH_EVENT_COOLDOWN_DAYS,
        "rule_dedup_days": RULE_HIT_COOLDOWN_DAYS,
        "price_move_pct": PRICE_MOVE_PCT,
        "valuation_percentile_points": VALUATION_PERCENTILE_POINTS,
        "default_percentile_threshold": DEFAULT_PE_PERCENTILE,
        "now": _iso(stamp),
    }


def pool_market_labels(member: dict[str, Any]) -> str:
    return MARKET_LABELS.get(str(member.get("market") or "A").upper(), "A 股")
