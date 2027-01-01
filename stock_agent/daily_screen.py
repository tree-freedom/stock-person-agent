"""每日规则筛（L1，0 模型）：每天 18:15 在 18:10 面板之后跑。

本批只产出候选、落表、给找股页「每日筛选」和今天页摘要用；不调任何模型、
不发邮件或外部消息、不自动加自选、不自动建研究项目。

规则（与「红利筛选每日自动跑」方案共用一张 daily_screen_hits 表）：
- 红利·条件一（A/港股）：0 < PE(TTM) < 15 且 股息率 > 4%（严格不等号）
- 红利·条件二（仅 A 股）：持续回购 且（股息率 + 回购收益率）> 5%
- 破净（A/港股）：PB < 1；港股兼看自算 PB(pb_self) < 1
- 低估值（A/港股）：PE 三年分位 ≤ 30
- 港股烟蒂（仅港股）：screener.py 的 4 套预置

共同排除：ST/退市（A 股名称）、停牌或无有效价格（无价或成交额为 0）、
上市不满一年（A 股用交易所名单上市日期每天现取，取不到就暂不排除并注明；
港股用已有上市日期）。「已在自选 / 已持仓 / 金融」只标注不排除。
"""

from __future__ import annotations

import json
import logging
import math
import threading
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from stock_agent import style
from stock_agent.config import Settings, get_settings
from stock_agent.database import (
    DailyScreenHit,
    JobRun,
    Security,
    SessionLocal,
    Watchlist,
    bind_owner_scope,
    utcnow,
)
from stock_agent.sources.akshare_gate import akshare_gate

logger = logging.getLogger(__name__)

BEIJING = ZoneInfo("Asia/Shanghai")
DEFAULT_LIMIT = 20
MAX_LIMIT = 2000

RULE_DEFS: tuple[dict[str, Any], ...] = (
    {
        "key": "dividend",
        "label": "红利·条件一",
        "short": "红利一",
        "markets": ("A", "HK"),
    },
    {
        "key": "dividend_buyback",
        "label": "红利·条件二",
        "short": "红利二",
        "markets": ("A",),
    },
    {
        "key": "undervalued",
        "label": "破净",
        "short": "破净",
        "markets": ("A", "HK"),
    },
    {
        "key": "low_valuation",
        "label": "低估值",
        "short": "低估值",
        "markets": ("A", "HK"),
    },
    {
        "key": "hk_cigar",
        "label": "港股烟蒂",
        "short": "港股烟蒂",
        "markets": ("HK",),
    },
)
RULE_KEYS = tuple(item["key"] for item in RULE_DEFS)
RULE_BY_KEY = {item["key"]: item for item in RULE_DEFS}
MARKET_LABELS = {"A": "A 股", "HK": "港股"}
SEPARATOR = "；"

STATIC_NOTES: dict[tuple[str, str], str] = {
    ("dividend", "A"): (
        "条件：0 < PE(TTM) < 15 且股息率 > 4%；已排除 ST/退市、停牌/无有效价格或成交额为 0、"
        "上市不满一年；金融股只标注不排除。"
    ),
    ("dividend", "HK"): (
        "条件：0 < PE(TTM) < 15 且股息率 > 4%；港股股息率覆盖不全（实测约四成），"
        "无股息率按不满足处理（不是 0）；港股无回购数据；已排除无有效价格或成交额为 0、"
        "上市不满一年；金融股只标注不排除。"
    ),
    ("dividend_buyback", "A"): (
        "条件：持续回购 且（股息率 + 回购收益率）> 5%；持续回购＝近 12 个月有已实施回购"
        "（实施中/完成实施且已回购金额 > 0），且近 24 个月有 ≥2 个已实施方案或当前仍有方案"
        "实施中；回购收益率按近 12 个月已实施方案已回购金额 ÷ 总市值；亏损股不排除。"
    ),
    ("dividend_buyback", "HK"): "港股暂缺回购数据，条件二暂不覆盖港股。",
    ("undervalued", "A"): (
        "条件：PB < 1；已排除 ST/退市、停牌/无有效价格或成交额为 0、上市不满一年；"
        "金融股只标注不排除。"
    ),
    ("undervalued", "HK"): (
        "条件：PB < 1；港股兼看自算 PB（pb_self < 1）；缺数据的按不满足处理（不是 0）；"
        "已排除无有效价格或成交额为 0、上市不满一年；金融股只标注不排除。"
    ),
    ("low_valuation", "A"): (
        "条件：PE 三年分位 ≤ 30；亏损股没有分位、不命中；已排除 ST/退市、停牌/无有效价格或"
        "成交额为 0、上市不满一年；金融股只标注不排除。"
    ),
    ("low_valuation", "HK"): (
        "条件：PE 三年分位 ≤ 30；亏损股没有分位、不命中；缺数据的按不满足处理（不是 0）；"
        "已排除无有效价格或成交额为 0、上市不满一年；金融股只标注不排除。"
    ),
    ("hk_cigar", "HK"): (
        "港股烟蒂 4 套预置：严格净净资产 / 净现金>市值 / 宽口径深价值 / 风险观察；"
        "同一只命中多套只列一行并标注命中预置；仅作研究筛选，不是买入建议。"
    ),
    ("hk_cigar", "A"): "港股烟蒂只覆盖港股。",
}

SNAPSHOT_KEYS: tuple[str, ...] = (
    "price",
    "pe_ttm",
    "pb",
    "pb_self",
    "pe_percentile_3y",
    "pb_percentile_3y",
    "dividend_yield_pct",
    "buyback_yield_pct",
    "total_yield_pct",
    "market_cap",
    "amount",
    "listing_years",
    "mc_to_ncav",
    "adj_ncav_to_mc",
    "ncav",
    "net_cash_strict",
    "net_cash_strict_to_mc",
    "adt20",
    "stale_days",
    "market_cap_check",
    "sector_group",
    "board",
)

PLAN_KEY_COLUMNS = (
    "计划回购金额区间-下限",
    "计划回购金额区间-上限",
    "计划回购数量区间-下限",
    "计划回购数量区间-上限",
)

_LISTING_CACHE: dict[str, tuple[dict[str, date], tuple[str, ...]]] = {}
_write_lock = threading.Lock()


def beijing_today() -> date:
    return datetime.now(UTC).astimezone(BEIJING).date()


# ---------------------------------------------------------------- 取值与格式化


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def _num_series(panel: pd.DataFrame, key: str) -> pd.Series:
    if key not in panel.columns:
        return pd.Series(float("nan"), index=panel.index, dtype="float64")
    return pd.to_numeric(panel[key], errors="coerce")


def _jsonable(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, float):
        return None if (math.isnan(value) or math.isinf(value)) else value
    if type(value).__module__.startswith("numpy"):
        return _jsonable(value.item())
    if isinstance(value, (pd.Timestamp, datetime)):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (str, int, bool)):
        return value
    return str(value)


def _snapshot(row: pd.Series, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    snap: dict[str, Any] = {}
    for key in SNAPSHOT_KEYS:
        if key in row:
            snap[key] = _jsonable(row.get(key))
    if extra:
        for key, value in extra.items():
            snap[key] = _jsonable(value)
    return snap


def _code(value: Any) -> str:
    return str(value or "").strip()


def _text(value: Any) -> str:
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    return str(value).strip()


def _row_industry(row: pd.Series, market: str) -> str:
    text = _text(row.get("industry"))
    if text:
        return text
    if market == "HK":
        return _text(row.get("sector_group"))
    return ""


def is_financial(market: str, industry: str, sector_group: str = "") -> bool:
    if market == "HK":
        return str(sector_group or "").strip() == "金融"
    text = f"{industry} {sector_group}"
    return any(
        keyword in text
        for keyword in ("银行", "证券", "保险", "多元金融", "金融", "信托", "期货")
    )


# ---------------------------------------------------------------- 上市日期（A 股交易所名单）


def clear_listing_cache() -> None:
    _LISTING_CACHE.clear()


def _normalize_date(value: Any) -> date | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = pd.to_datetime(text, errors="coerce")
    except (TypeError, ValueError):
        return None
    if parsed is None or pd.isna(parsed):
        return None
    return parsed.date()


def _fetch_a_listing_dates() -> tuple[dict[str, date], tuple[str, ...]]:
    """A 股上市日期：交易所名单每天现取（深市 / 沪市主板 / 科创板 / 北交所）。"""
    import akshare as ak

    dates: dict[str, date] = {}
    missing: list[str] = []

    def pull(label: str, fn: Any, code_col: str, date_col: str) -> None:
        try:
            clear = getattr(fn, "cache_clear", None)
            with akshare_gate():
                if callable(clear):
                    clear()
                frame = fn()
            if frame is None or len(frame) == 0:
                raise ValueError("空表")
            if code_col not in frame.columns or date_col not in frame.columns:
                raise ValueError(f"缺少列 {code_col}/{date_col}")
            for raw_code, raw_date in zip(frame[code_col], frame[date_col], strict=False):
                code = str(raw_code or "").strip().split(".")[0]
                if not code.isdigit():
                    continue
                code = code.zfill(6)
                listed = _normalize_date(raw_date)
                if listed is not None:
                    dates[code] = listed
        except Exception as exc:  # noqa: BLE001 - 单个交易所取不到就标注，不拦整轮
            logger.warning("A 股上市日期取不到（%s）：%s", label, exc)
            missing.append(label)

    pull("深交所", lambda: ak.stock_info_sz_name_code(symbol="A股列表"), "A股代码", "A股上市日期")
    pull("上交所主板", lambda: ak.stock_info_sh_name_code(symbol="主板A股"), "证券代码", "上市日期")
    pull(
        "上交所科创板",
        lambda: ak.stock_info_sh_name_code(symbol="科创板"),
        "证券代码",
        "上市日期",
    )
    pull("北交所", ak.stock_info_bj_name_code, "证券代码", "上市日期")
    return dates, tuple(missing)


def a_listing_dates(today: date | None = None) -> tuple[dict[str, date], tuple[str, ...]]:
    day = (today or beijing_today()).isoformat()
    if day not in _LISTING_CACHE:
        _LISTING_CACHE[day] = _fetch_a_listing_dates()
    return _LISTING_CACHE[day]


# ---------------------------------------------------------------- 回购方案与持续回购


def load_repurchase_frame() -> pd.DataFrame:
    import akshare as ak

    with akshare_gate():
        return ak.stock_repurchase_em().copy()


def _clean_plans(frame: pd.DataFrame | None) -> pd.DataFrame:
    if frame is None or frame.empty:
        return pd.DataFrame(
            columns=["code", "progress", "amount", "started", "latest", "plan_key"]
        )
    required = {"股票代码", "实施进度", "已回购金额", "回购起始时间"}
    missing = required - set(frame.columns)
    if missing:
        raise ValueError(f"回购方案数据缺列：{', '.join(sorted(missing))}")
    df = frame.copy()
    df["code"] = df["股票代码"].astype(str).str.strip().str.zfill(6)
    df["amount"] = pd.to_numeric(df["已回购金额"], errors="coerce")
    df["progress"] = df["实施进度"].fillna("").astype(str).str.strip()
    df["started"] = pd.to_datetime(df["回购起始时间"], errors="coerce")
    if "最新公告日期" in df.columns:
        df["latest"] = pd.to_datetime(df["最新公告日期"], errors="coerce")
    else:
        df["latest"] = pd.NaT
    key_parts = [df["code"], df["started"].dt.strftime("%Y-%m-%d").fillna("")]
    for col in PLAN_KEY_COLUMNS:
        if col in df.columns:
            part = pd.to_numeric(df[col], errors="coerce").round(4).astype(str)
        else:
            part = pd.Series("", index=df.index)
        key_parts.append(part)
    plan_key = key_parts[0].astype(str)
    for part in key_parts[1:]:
        plan_key = plan_key.str.cat(part.astype(str), sep="|")
    df["plan_key"] = plan_key
    # 同一方案可能有多条进展记录：按方案去重，取最新公告日期那一条
    df = df.sort_values("latest", na_position="first", kind="mergesort")
    df = df.drop_duplicates("plan_key", keep="last")
    return df[["code", "progress", "amount", "started", "latest", "plan_key"]]


def buyback_stats(
    frame: pd.DataFrame | None, panel: pd.DataFrame, today: date
) -> dict[str, dict[str, Any]]:
    """按 2026-12-30 清单定义算严格口径的持续回购与回购收益率。"""
    plans = _clean_plans(frame)
    codes = [_code(value) for value in panel.get("code", [])]
    caps = _num_series(panel, "market_cap")
    cap_by_code = {code: _num(cap) for code, cap in zip(codes, caps.tolist(), strict=False)}

    implemented = plans[
        plans["progress"].isin(["实施中", "完成实施"]) & (plans["amount"] > 0)
    ].copy()
    start12 = pd.Timestamp(today - timedelta(days=365))
    start24 = pd.Timestamp(today - timedelta(days=730))
    end = pd.Timestamp(today)
    recent12 = implemented[
        (implemented["started"] >= start12) & (implemented["started"] <= end)
    ]
    recent24 = implemented[
        (implemented["started"] >= start24) & (implemented["started"] <= end)
    ]
    sum12 = recent12.groupby("code")["amount"].sum()
    count12 = recent12.groupby("code")["amount"].size()
    count24 = recent24.groupby("code")["amount"].size()
    ongoing = set(plans.loc[plans["progress"] == "实施中", "code"].astype(str))

    stats: dict[str, dict[str, Any]] = {}
    for code in codes:
        amount12 = float(sum12.get(code, 0.0) or 0.0)
        cap = cap_by_code.get(code)
        yield_pct = (amount12 / cap * 100.0) if cap and cap > 0 else None
        n12 = int(count12.get(code, 0) or 0)
        n24 = int(count24.get(code, 0) or 0)
        has_ongoing = code in ongoing
        sustained = n12 > 0 and (n24 >= 2 or has_ongoing)
        stats[code] = {
            "yield_pct": yield_pct,
            "sustained": sustained,
            "plans_12m": n12,
            "plans_24m": n24,
            "ongoing": has_ongoing,
        }
    return stats


# ---------------------------------------------------------------- 共同排除与规则


def _base_mask(
    panel: pd.DataFrame,
    market: str,
    today: date,
    listing_dates: dict[str, date] | None,
    listing_sources_missing: tuple[str, ...],
) -> tuple[pd.Series, list[str]]:
    notes: list[str] = []
    mask = pd.Series(True, index=panel.index)
    price = _num_series(panel, "price")
    amount = _num_series(panel, "amount")
    mask &= price.notna() & (price > 0)
    mask &= amount.notna() & (amount > 0)

    if market == "A":
        names = (
            panel["name"].fillna("").astype(str)
            if "name" in panel.columns
            else pd.Series("", index=panel.index)
        )
        mask &= ~names.str.upper().str.contains("ST") & ~names.str.contains("退")
        if listing_dates:
            codes = panel["code"].astype(str).str.strip().str.zfill(6)
            listed = codes.map(lambda code: listing_dates.get(code))
            too_new = listed.map(
                lambda value: bool(value is not None and (today - value).days < 365)
            )
            mask &= ~too_new
            if listing_sources_missing:
                notes.append(
                    "A 股上市日期未取全（缺："
                    + "、".join(listing_sources_missing)
                    + "），对应股票暂未排除上市不满一年"
                )
        else:
            notes.append("A 股上市日期未取到，暂未排除上市不满一年的股票")
    else:
        years = _num_series(panel, "listing_years")
        missing_years = years.isna()
        if missing_years.any() and bool((mask & missing_years).any()):
            notes.append("部分港股缺上市日期，暂未排除上市不满一年（按已上市处理）")
        mask &= ~(years.notna() & (years < 1))
    return mask, notes


def _sort_rows(rows: list[pd.Series], key: Any) -> list[pd.Series]:
    return sorted(rows, key=lambda row: key(row))


def _make_hit(
    row: pd.Series,
    *,
    rule: str,
    market: str,
    rank: int,
    snapshot: dict[str, Any],
    notes: list[str],
) -> dict[str, Any]:
    code = _code(row.get("code"))
    return {
        "rule": rule,
        "market": market,
        "code": code,
        "name": _text(row.get("name")),
        "industry": _row_industry(row, market),
        "rank": rank,
        "snapshot": snapshot,
        "notes": notes,
    }


def compute_market_screen(
    panel: pd.DataFrame,
    market: str,
    *,
    today: date,
    listing_dates: dict[str, date] | None = None,
    listing_sources_missing: tuple[str, ...] = (),
    repurchase_frame: pd.DataFrame | None = None,
    repurchase_error: str = "",
) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    """纯计算：给定面板产出各规则的命中行（不写库、不联网）。"""
    result: dict[str, list[dict[str, Any]]] = {key: [] for key in RULE_KEYS}
    run_notes: list[str] = []
    if panel is None or panel.empty:
        run_notes.append(f"{MARKET_LABELS.get(market, market)} 面板为空，本市场未筛")
        return result, run_notes

    frame = panel.copy()
    if "code" not in frame.columns:
        raise ValueError("面板缺少 code 列")
    frame["code"] = frame["code"].astype(str).str.strip()
    mask, base_notes = _base_mask(
        frame, market, today, listing_dates, listing_sources_missing
    )
    run_notes.extend(base_notes)
    eligible = frame[mask].copy()
    if eligible.empty:
        return result, run_notes

    pe = _num_series(eligible, "pe_ttm")
    pb = _num_series(eligible, "pb")
    pb_self = _num_series(eligible, "pb_self")
    dy = _num_series(eligible, "dividend_yield_pct")
    pe_pct = _num_series(eligible, "pe_percentile_3y")

    # 严格口径回购（仅 A 股）：不回写现有面板口径
    stats: dict[str, dict[str, Any]] | None = None
    if market == "A":
        if repurchase_error:
            run_notes.append(
                f"回购方案数据未取到（{repurchase_error[:80]}）：条件二本次未计算，"
                "条件一的回购收益率留空"
            )
        elif repurchase_frame is not None:
            try:
                stats = buyback_stats(repurchase_frame, eligible, today)
            except Exception as exc:  # noqa: BLE001 - 回购口径失败不拦其他规则
                logger.exception("回购口径计算失败")
                run_notes.append(f"回购方案口径计算失败（{str(exc)[:80]}）：条件二本次未计算")
        elif repurchase_frame is None:
            run_notes.append("未提供回购方案数据：条件二本次未计算，条件一的回购收益率留空")
    else:
        with_div = int((eligible["code"].notna() & dy.notna()).sum())
        total = int(len(eligible))
        if total:
            coverage = with_div / total * 100
            run_notes.append(
                f"港股可筛池 {total} 只，有股息率数据 {with_div} 只（约 {coverage:.0f}%）；"
                "无股息率按不满足处理，不是 0；港股无回购数据"
            )

    def strict_buyback(row: pd.Series) -> dict[str, Any] | None:
        if stats is None:
            return None
        return stats.get(_code(row.get("code")))

    # ---- 红利·条件一：0 < PE < 15 且 股息率 > 4%
    hit_mask = (pe > 0) & (pe < 15) & (dy > 4)
    rows = [row for _, row in eligible[hit_mask].iterrows()]

    def key_div(row: pd.Series) -> tuple[float, float, str]:
        return (
            -(_num(row.get("dividend_yield_pct")) or 0.0),
            _num(row.get("pe_ttm")) if _num(row.get("pe_ttm")) is not None else 1e9,
            _code(row.get("code")),
        )

    for rank, row in enumerate(_sort_rows(rows, key_div), start=1):
        notes: list[str] = []
        if is_financial(market, _row_industry(row, market), _text(row.get("sector_group"))):
            notes.append("金融")
        extra: dict[str, Any] = {}
        if market == "HK":
            extra["dividend_coverage_note"] = "港股股息率覆盖不全、无回购数据"
        else:
            info = strict_buyback(row)
            if stats is not None:
                by = None if info is None else info["yield_pct"]
                dy_val = _num(row.get("dividend_yield_pct"))
                total_yield = (
                    dy_val + by if dy_val is not None and by is not None else None
                )
                extra["buyback_yield_pct"] = by
                extra["total_yield_pct"] = total_yield
                if info is not None:
                    extra["sustained_buyback"] = info["sustained"]
            else:
                extra["buyback_yield_pct"] = None
                extra["total_yield_pct"] = None
        snapshot = _snapshot(row, extra)
        result["dividend"].append(
            _make_hit(
                row, rule="dividend", market=market, rank=rank, snapshot=snapshot, notes=notes
            )
        )

    # ---- 红利·条件二（仅 A 股）：持续回购 且（股息率 + 回购收益率）> 5%
    if market == "A" and stats is not None:
        rows = []
        for _, row in eligible.iterrows():
            info = stats.get(_code(row.get("code")))
            if info is None or not info["sustained"]:
                continue
            dy_val = _num(row.get("dividend_yield_pct"))
            by = info["yield_pct"]
            if dy_val is None or by is None:
                continue
            total_yield = dy_val + by
            if total_yield > 5:
                rows.append((row, total_yield, by, info))

        def key_buyback(
            item: tuple[pd.Series, float, float | None, dict[str, Any]]
        ) -> tuple[float, str]:
            return (-item[1], _code(item[0].get("code")))

        for rank, (row, total_yield, by, info) in enumerate(sorted(rows, key=key_buyback), start=1):
            notes = []
            if is_financial(market, _row_industry(row, market), _text(row.get("sector_group"))):
                notes.append("金融")
            notes.append("持续回购")
            extra = {
                "buyback_yield_pct": by,
                "total_yield_pct": total_yield,
                "sustained_buyback": True,
                "buyback_plans_12m": info["plans_12m"],
                "buyback_plans_24m": info["plans_24m"],
                "buyback_ongoing": info["ongoing"],
            }
            result["dividend_buyback"].append(
                _make_hit(
                    row,
                    rule="dividend_buyback",
                    market="A",
                    rank=rank,
                    snapshot=_snapshot(row, extra),
                    notes=notes,
                )
            )

    # ---- 破净：PB < 1（港股兼看 pb_self < 1）
    if market == "HK":
        hit_mask = (pb < 1) | (pb_self < 1)
    else:
        hit_mask = pb < 1
    rows = [row for _, row in eligible[hit_mask].iterrows()]

    def key_pb(row: pd.Series) -> tuple[float, float, str]:
        pb_val = _num(row.get("pb"))
        pb_self_val = _num(row.get("pb_self"))
        if market == "HK" and (pb_val is None or pb_val >= 1):
            pb_eff = pb_self_val if pb_self_val is not None else 1e9
        else:
            pb_eff = pb_val if pb_val is not None else 1e9
        cap = _num(row.get("market_cap"))
        return (pb_eff, -(cap or 0.0), _code(row.get("code")))

    for rank, row in enumerate(_sort_rows(rows, key_pb), start=1):
        notes = []
        if is_financial(market, _row_industry(row, market), _text(row.get("sector_group"))):
            notes.append("金融")
        if market == "HK":
            pb_val = _num(row.get("pb"))
            pb_self_val = _num(row.get("pb_self"))
            if (pb_val is None or pb_val >= 1) and pb_self_val is not None and pb_self_val < 1:
                notes.append("自算PB<1")
        result["undervalued"].append(
            _make_hit(
                row,
                rule="undervalued",
                market=market,
                rank=rank,
                snapshot=_snapshot(row),
                notes=notes,
            )
        )

    # ---- 低估值：PE 三年分位 ≤ 30
    hit_mask = pe_pct.notna() & (pe_pct <= 30)
    rows = [row for _, row in eligible[hit_mask].iterrows()]

    def key_low_pe(row: pd.Series) -> tuple[float, float, str]:
        pct = _num(row.get("pe_percentile_3y"))
        pe_val = _num(row.get("pe_ttm"))
        return (
            pct if pct is not None else 1e9,
            pe_val if pe_val is not None else 1e9,
            _code(row.get("code")),
        )

    for rank, row in enumerate(_sort_rows(rows, key_low_pe), start=1):
        notes = []
        if is_financial(market, _row_industry(row, market), _text(row.get("sector_group"))):
            notes.append("金融")
        result["low_valuation"].append(
            _make_hit(
                row,
                rule="low_valuation",
                market=market,
                rank=rank,
                snapshot=_snapshot(row),
                notes=notes,
            )
        )

    # ---- 港股烟蒂：现有 4 套预置（仅港股）
    if market == "HK":
        from stock_agent.screener import apply_filters, research_presets

        presets = research_presets("HK")
        order: list[tuple[pd.Series, list[str]]] = []
        index_by_code: dict[str, int] = {}
        by_code = {_code(row.get("code")): row for _, row in eligible.iterrows()}
        for preset in presets:
            try:
                output = apply_filters(
                    eligible,
                    list(preset["conditions"]),
                    logic=preset["logic"],
                    sort=preset["sort"],
                    descending=bool(preset["descending"]),
                    limit=max(1, len(eligible)),
                    market="HK",
                )
            except Exception as exc:  # noqa: BLE001 - 一套预置失败不拦其他预置
                logger.exception("港股烟蒂预置失败：%s", preset.get("key"))
                run_notes.append(f"港股烟蒂预置「{preset.get('name')}」计算失败：{str(exc)[:80]}")
                continue
            for item in output.get("items") or []:
                code = _code(item.get("code"))
                row = by_code.get(code)
                if row is None:
                    continue
                label = str(preset.get("name") or preset.get("key"))
                if code in index_by_code:
                    order[index_by_code[code]][1].append(label)
                else:
                    index_by_code[code] = len(order)
                    order.append((row, [label]))
        for rank, (row, matched) in enumerate(order, start=1):
            notes = [f"命中：{name}" for name in matched]
            if is_financial(market, _row_industry(row, market), _text(row.get("sector_group"))):
                notes.append("金融")
            extra = {"matched_presets": matched}
            result["hk_cigar"].append(
                _make_hit(
                    row,
                    rule="hk_cigar",
                    market="HK",
                    rank=rank,
                    snapshot=_snapshot(row, extra),
                    notes=notes,
                )
            )

    return result, run_notes


# ---------------------------------------------------------------- 落表与查询


def run_daily_screen(
    db: Session,
    *,
    market: str,
    panel: pd.DataFrame,
    scan_date: str = "",
    today: date | None = None,
    listing_dates: dict[str, date] | None = None,
    listing_sources_missing: tuple[str, ...] = (),
    repurchase_frame: pd.DataFrame | None = None,
    repurchase_error: str = "",
) -> dict[str, Any]:
    """跑一个市场并替换当天该市场的命中行；返回各规则条数与运行提示。"""
    if market not in MARKET_LABELS:
        raise ValueError(f"没有「{market}」这个市场")
    today = today or beijing_today()
    scan_date = scan_date or today.isoformat()
    hits, notes = compute_market_screen(
        panel,
        market,
        today=today,
        listing_dates=listing_dates,
        listing_sources_missing=listing_sources_missing,
        repurchase_frame=repurchase_frame,
        repurchase_error=repurchase_error,
    )
    counts: dict[str, int] = {}
    with _write_lock:
        db.execute(
            delete(DailyScreenHit).where(
                DailyScreenHit.scan_date == scan_date,
                DailyScreenHit.market == market,
            )
        )
        for rule in RULE_KEYS:
            rows = hits.get(rule) or []
            counts[rule] = len(rows)
            for item in rows:
                db.add(
                    DailyScreenHit(
                        scan_date=scan_date,
                        rule=rule,
                        market=market,
                        code=item["code"],
                        name=item["name"],
                        industry=item["industry"],
                        rank=int(item["rank"]),
                        snapshot_json=json.dumps(item["snapshot"], ensure_ascii=False),
                        notes_json=json.dumps(item["notes"], ensure_ascii=False),
                    )
                )
        db.commit()
    return {
        "market": market,
        "scan_date": scan_date,
        "counts": counts,
        "notes": notes,
    }


def _latest_date(db: Session, rule: str, market: str) -> str:
    return (
        db.scalar(
            select(func.max(DailyScreenHit.scan_date)).where(
                DailyScreenHit.rule == rule, DailyScreenHit.market == market
            )
        )
        or ""
    )


def _latest_run(db: Session) -> dict[str, str]:
    row = db.scalar(
        select(JobRun)
        .where(JobRun.job_name == "daily_screen")
        .order_by(JobRun.started_at.desc(), JobRun.id.desc())
    )
    if row is None:
        return {"detail": "", "at": ""}
    stamp = row.finished_at or row.started_at
    return {
        "detail": row.detail or "",
        "at": stamp.isoformat() if stamp is not None else "",
    }


def overview(db: Session) -> dict[str, Any]:
    """规则清单与每个规则/市场最新一次命中的条数（今天页摘要与页面选择器用）。"""
    counts: dict[str, dict[str, int]] = {
        rule: {market: 0 for market in MARKET_LABELS} for rule in RULE_KEYS
    }
    latest_all = ""
    for rule in RULE_KEYS:
        for market in MARKET_LABELS:
            if market not in RULE_BY_KEY[rule]["markets"]:
                continue
            day = _latest_date(db, rule, market)
            if not day:
                continue
            latest_all = max(latest_all, day)
            total = db.scalar(
                select(func.count(DailyScreenHit.id)).where(
                    DailyScreenHit.rule == rule,
                    DailyScreenHit.market == market,
                    DailyScreenHit.scan_date == day,
                )
            )
            counts[rule][market] = int(total or 0)
    run = _latest_run(db)
    return {
        "scan_date": latest_all,
        "counts": counts,
        "rules": [
            {
                "key": item["key"],
                "label": item["label"],
                "short": item["short"],
                "markets": list(item["markets"]),
            }
            for item in RULE_DEFS
        ],
        "run_detail": run["detail"],
        "run_at": run["at"],
    }


def _watchlist_codes(db: Session) -> set[tuple[str, str]]:
    rows = db.execute(
        select(Security.market, Security.code)
        .join(Watchlist, Watchlist.security_id == Security.id)
        .where(Watchlist.active.is_(True))
    ).all()
    return {(str(market), str(code)) for market, code in rows}


def list_hits(
    db: Session,
    *,
    rule: str,
    market: str,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> dict[str, Any]:
    if rule not in RULE_BY_KEY:
        raise ValueError(f"没有「{rule}」这条规则")
    if market not in MARKET_LABELS:
        raise ValueError(f"没有「{market}」这个市场")
    meta = RULE_BY_KEY[rule]
    notes: list[str] = []
    static = STATIC_NOTES.get((rule, market), "")
    if static:
        notes.append(static)
    available = market in meta["markets"]
    run = _latest_run(db)
    response: dict[str, Any] = {
        "rule": rule,
        "rule_label": meta["label"],
        "market": market,
        "market_label": MARKET_LABELS[market],
        "available": available,
        "scan_date": "",
        "total": 0,
        "offset": max(0, int(offset)),
        "limit": max(1, min(int(limit), MAX_LIMIT)),
        "items": [],
        "notes": notes,
        "run_detail": run["detail"],
        "run_at": run["at"],
    }
    if not available:
        notes.append(f"{meta['label']}不覆盖{MARKET_LABELS[market]}")
        return response
    day = _latest_date(db, rule, market)
    if not day:
        return response
    total = int(
        db.scalar(
            select(func.count(DailyScreenHit.id)).where(
                DailyScreenHit.rule == rule,
                DailyScreenHit.market == market,
                DailyScreenHit.scan_date == day,
            )
        )
        or 0
    )
    rows = db.scalars(
        select(DailyScreenHit)
        .where(
            DailyScreenHit.rule == rule,
            DailyScreenHit.market == market,
            DailyScreenHit.scan_date == day,
        )
        .order_by(DailyScreenHit.rank.asc(), DailyScreenHit.id.asc())
        .offset(response["offset"])
        .limit(response["limit"])
    ).all()
    watch = _watchlist_codes(db)
    held = style.held_codes(db)
    items: list[dict[str, Any]] = []
    for row in rows:
        try:
            snapshot = json.loads(row.snapshot_json or "{}")
        except json.JSONDecodeError:
            snapshot = {}
        try:
            row_notes = json.loads(row.notes_json or "[]")
        except json.JSONDecodeError:
            row_notes = []
        if (market, row.code) in watch and "已在自选" not in row_notes:
            row_notes.append("已在自选")
        if (market, row.code) in held and "已持仓" not in row_notes:
            row_notes.append("已持仓")
        items.append(
            {
                "id": row.id,
                "rank": row.rank,
                "market": row.market,
                "code": row.code,
                "name": row.name,
                "industry": row.industry,
                "scan_date": row.scan_date,
                "snapshot": snapshot,
                "notes": row_notes,
            }
        )
    response.update(scan_date=day, total=total, items=items)
    return response


# ---------------------------------------------------------------- 调度入口


def _panel_for(market: str) -> tuple[pd.DataFrame, dict[str, Any]]:
    """18:10 扫描刚把面板放进缓存：优先复用；没有就现建一次。"""
    from stock_agent import screener

    cached = screener.current_panel(market)
    if cached is not None:
        return cached
    panel, meta = (
        screener.build_hk_panel() if market == "HK" else screener.build_panel()
    )
    screener.cache_panel(market, panel, meta)
    return panel, meta


def run_scheduled_daily_screen(settings: Settings | None = None) -> dict[str, Any]:
    """18:15 定时入口：只做规则筛，不调模型、不发消息；失败记 job_runs。"""
    settings = settings or get_settings()
    today = datetime.now(ZoneInfo(settings.app_timezone)).date()
    scan_date = today.isoformat()
    db = SessionLocal()
    bind_owner_scope(db)
    run = JobRun(job_name="daily_screen")
    db.add(run)
    db.commit()
    run_id = run.id
    status = "success"
    detail = ""
    summaries: dict[str, Any] = {}
    try:
        listing_dates: dict[str, date] | None = None
        listing_missing: tuple[str, ...] = ()
        listing_notes: list[str] = []
        try:
            listing_dates, listing_missing = a_listing_dates(today)
        except Exception as exc:  # noqa: BLE001 - 取不到就暂不排除
            logger.warning("A 股上市日期取不到：%s", exc)
            listing_missing = ("交易所名单",)
            listing_notes.append(f"A 股上市日期未取到（{str(exc)[:80]}），暂未排除上市不满一年")

        repurchase_frame: pd.DataFrame | None = None
        repurchase_error = ""
        try:
            repurchase_frame = load_repurchase_frame()
        except Exception as exc:  # noqa: BLE001 - 回购取不到不拦其他规则
            logger.warning("回购方案数据未取到：%s", exc)
            repurchase_error = str(exc)[:120]

        all_notes: list[str] = list(listing_notes)
        parts: list[str] = []
        for market in ("A", "HK"):
            try:
                panel, _meta = _panel_for(market)
                summary = run_daily_screen(
                    db,
                    market=market,
                    panel=panel,
                    scan_date=scan_date,
                    today=today,
                    listing_dates=listing_dates,
                    listing_sources_missing=listing_missing,
                    repurchase_frame=repurchase_frame if market == "A" else None,
                    repurchase_error=repurchase_error if market == "A" else "",
                )
            except Exception as exc:  # noqa: BLE001 - 一个市场失败不拦另一个
                logger.exception("每日筛选失败 market=%s", market)
                db.rollback()
                summaries[market] = {"error": str(exc)[:300]}
                parts.append(f"{MARKET_LABELS[market]}失败：{str(exc)[:120]}")
                continue
            summaries[market] = summary
            counts = summary["counts"]
            parts.append(
                f"{MARKET_LABELS[market]}：" + " / ".join(
                    f"{RULE_BY_KEY[rule]['short']} {counts.get(rule, 0)}" for rule in RULE_KEYS
                )
            )
            for note in summary["notes"]:
                if note not in all_notes:
                    all_notes.append(note)
        detail = "；".join(parts)
        if all_notes:
            detail += "；提示：" + SEPARATOR.join(all_notes)
        errors = [m for m, item in summaries.items() if isinstance(item, dict) and "error" in item]
        if errors:
            status = "failed"
        return {"scan_date": scan_date, "markets": summaries, "notes": all_notes}
    except Exception as exc:  # noqa: BLE001 - 定时任务失败只记录，下一轮再试
        logger.exception("每日筛选任务失败")
        status = "failed"
        detail = str(exc)[:500]
        db.rollback()
        return {"scan_date": scan_date, "error": str(exc), "markets": {}, "notes": []}
    finally:
        try:
            row = db.get(JobRun, run_id)
            if row is not None:
                row.status = status
                row.detail = detail[:2000]
                row.finished_at = utcnow()
                db.commit()
        except Exception:  # noqa: BLE001 - 记录失败不掩盖结果
            logger.exception("记录每日筛选任务失败")
            db.rollback()
        db.close()
