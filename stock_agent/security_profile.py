"""个股页的四块增量信息：周期表现 / 关键统计 / 财务趋势 / 同行比较。

全部只读聚合，不改库、不调模型、不新增数据源：
- 周期表现：腾讯日线（约 640 根）算 1 天 ~ 1 年，月线（全部历史）算 5 年 / 10 年 / 上市以来；
- 关键统计：腾讯实时快照 + ValuationMetric（三年分位 / ROE 趋势）+ 结构化财报最新报告期
  + 港股核心指标（股息率 / 派息率）；A 股股息率只在筛选面板在内存时读面板，不单独拉全市场；
- 财务趋势：结构化财报的年报（旧 → 新，最多 6 期）+ 最新报告期；
- 同行比较：SecurityIndustry 同市场同行业一级分类，按总市值取前 10（不含自己）。

口径沿用现有来源，取不到给 None，不猜、不补 0。每个入口带内存缓存，失败也缓存一小会儿，
避免页面反复刷新反复等超时。
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any

import pandas as pd
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from stock_agent.database import (
    HKFundamental,
    Security,
    SecurityIndustry,
    SecurityUniverse,
    ValuationMetric,
)
from stock_agent.models import SecurityCandidate
from stock_agent.reit_registry import is_reit, reit_codes
from stock_agent.screener import current_panel
from stock_agent.sources import fundamentals as fundamentals_source
from stock_agent.sources import tencent
from stock_agent.sources.fundamentals import fetch_financials
from stock_agent.sources.market import tencent_symbol

logger = logging.getLogger(__name__)

RETURNS_TTL_SECONDS = 300
STATS_TTL_SECONDS = 300
FINANCIALS_TTL_SECONDS = 6 * 3600
PEERS_TTL_SECONDS = 300
# 顺手放进缓存的失败结果：过一会儿再试，别每刷一次页面都等一次超时
FAIL_TTL_SECONDS = 60

PEER_LIMIT = 10
PEER_POOL = 15
MAX_ANNUAL = 6
# 本地财报缓存 24 小时内直接复用：财报到手后一天内不会变，不值得让页面等一次全量拉数
DISK_FRESH_HOURS = 24

# 缓存项：(写入时间, 值, 有效期)；有效期可随结果好坏不同，所以单独存一列
_CACHE: dict[str, tuple[float, Any, float]] = {}
_CACHE_LOCK = threading.Lock()
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def clear_cache() -> None:
    """测试用：清空模块内缓存。"""
    with _CACHE_LOCK:
        _CACHE.clear()


def _key_lock(key: str) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[key] = lock
        return lock


def _cached(key: str, ttl: float, builder: Any, ttl_of: Any = None) -> Any:
    now = time.time()
    hit = _CACHE.get(key)
    if hit is not None and now - hit[0] < hit[2]:
        return hit[1]
    with _key_lock(key):
        hit = _CACHE.get(key)
        if hit is not None and time.time() - hit[0] < hit[2]:
            return hit[1]
        value = builder()
        lifetime = ttl_of(value) if ttl_of is not None else ttl
        with _CACHE_LOCK:
            _CACHE[key] = (time.time(), value, lifetime)
        return value


def _ttl_by_warning(ok_ttl: float) -> Any:
    return lambda value: FAIL_TTL_SECONDS if value.get("warning") else ok_ttl


def _float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _round(value: Any, digits: int = 2) -> float | None:
    number = _float(value)
    return None if number is None else round(number, digits)


def _first_number(*values: Any) -> float | None:
    for value in values:
        number = _float(value)
        if number is not None:
            return number
    return None


def _first_positive(*values: Any) -> float | None:
    for value in values:
        number = _float(value)
        if number is not None and number > 0:
            return number
    return None


def _first_nonzero(*values: Any) -> float | None:
    for value in values:
        number = _float(value)
        if number is not None and number != 0:
            return number
    return None


def _pct(current: float | None, base: float | None) -> float | None:
    if current is None or base is None or base <= 0:
        return None
    return round((current / base - 1) * 100, 2)


def _security_ref(security: Security) -> dict[str, Any]:
    return {
        "id": security.id,
        "code": security.code,
        "name": security.name,
        "market": security.market,
        "industry": security.industry,
    }


def _symbol(market: str, code: str) -> str:
    return tencent_symbol(SecurityCandidate(market=market, code=code, symbol=code, name=code))


# ---------------------------------------------------------------- 行情序列


def _daily_bars(market: str, code: str) -> Any:
    key = f"bars:day:{market}:{code}"

    def build() -> Any:
        try:
            # 多要一些：腾讯日线大约回 640 根，够算 1 年（250 个交易日）和今年
            return tencent.daily_bars(_symbol(market, code), 1000)
        except Exception as exc:  # noqa: BLE001 - 取不到就按无数据处理
            logger.info("日线取不到 %s%s：%s", market, code, exc)
            return None

    return _cached(key, RETURNS_TTL_SECONDS, build)


def _monthly_bars(market: str, code: str) -> Any:
    key = f"bars:month:{market}:{code}"

    def build() -> Any:
        try:
            # 月线要全部历史：上市以来收益的分母是最早一根月线
            return tencent.period_bars(_symbol(market, code), "month", 1000)
        except Exception as exc:  # noqa: BLE001
            logger.info("月线取不到 %s%s：%s", market, code, exc)
            return None

    return _cached(key, RETURNS_TTL_SECONDS, build)


def _frame_values(frame: Any, column: str) -> list[Any]:
    if frame is None or getattr(frame, "empty", True):
        return []
    try:
        return list(frame[column])
    except Exception:  # noqa: BLE001 - 列名对不上就按空处理
        return []


def _pairs(frame: Any, column: str = "收盘") -> tuple[list[str], list[float]]:
    """日期与正数成对返回，任一边缺失就丢掉这一根，保证下标对齐。"""
    raw_dates = _frame_values(frame, "日期")
    raw_values = _frame_values(frame, column)
    dates: list[str] = []
    values: list[float] = []
    for day, raw in zip(raw_dates, raw_values, strict=False):
        number = _float(raw)
        if number is None or number <= 0:
            continue
        dates.append(str(day)[:10])
        values.append(number)
    return dates, values


def _numbers(frame: Any, column: str) -> list[float | None]:
    return [_float(raw) for raw in _frame_values(frame, column)]


# ---------------------------------------------------------------- 周期表现

_RETURNS_LAYOUT: tuple[tuple[str, str], ...] = (
    ("1d", "1天"),
    ("5d", "5天"),
    ("1m", "1个月"),
    ("3m", "3个月"),
    ("6m", "6个月"),
    ("ytd", "今年"),
    ("1y", "1年"),
    ("5y", "5年"),
    ("10y", "10年"),
    ("all", "全部"),
)
_DAILY_SESSIONS = {"1d": 1, "5d": 5, "1m": 21, "3m": 63, "6m": 126, "1y": 250}
_MONTHLY_SESSIONS = {"5y": 60, "10y": 120}


def _period_return(values: list[float], sessions: int) -> float | None:
    if len(values) <= sessions:
        return None
    return _pct(values[-1], values[-sessions - 1])


def _ytd_return(dates: list[str], values: list[float]) -> float | None:
    if not dates or len(dates) != len(values):
        return None
    year = dates[-1][:4]
    base: float | None = None
    for day, value in zip(dates, values, strict=False):
        if day[:4] < year:
            base = value
        elif day[:4] > year:
            break
    return _pct(values[-1], base)


def _since_start_return(values: list[float]) -> float | None:
    if len(values) < 2:
        return None
    return _pct(values[-1], values[0])


def _empty_returns(warning: str = "") -> tuple[list[dict[str, Any]], str, str]:
    items = [{"key": key, "label": label, "pct": None} for key, label in _RETURNS_LAYOUT]
    return items, "", warning


def _returns_items(daily: Any, monthly: Any) -> tuple[list[dict[str, Any]], str, str]:
    dates_d, closes_d = _pairs(daily)
    dates_m, closes_m = _pairs(monthly)
    pcts: dict[str, float | None] = {}
    for key, sessions in _DAILY_SESSIONS.items():
        pcts[key] = _period_return(closes_d, sessions)
    pcts["ytd"] = _ytd_return(dates_d, closes_d) if closes_d else _ytd_return(dates_m, closes_m)
    for key, sessions in _MONTHLY_SESSIONS.items():
        pcts[key] = _period_return(closes_m, sessions)
    pcts["all"] = _since_start_return(closes_m)
    items = [{"key": key, "label": label, "pct": pcts.get(key)} for key, label in _RETURNS_LAYOUT]
    as_of = dates_d[-1] if dates_d else (dates_m[-1] if dates_m else "")
    warning = "" if any(item["pct"] is not None for item in items) else "历史行情取不到"
    return items, as_of, warning


def security_returns(security: Security) -> dict[str, Any]:
    """周期表现：十个区间涨幅（%），取不到给 null。"""
    key = f"returns:{security.market}:{security.code}"

    def build() -> dict[str, Any]:
        try:
            daily = _daily_bars(security.market, security.code)
            monthly = _monthly_bars(security.market, security.code)
            items, as_of, warning = _returns_items(daily, monthly)
        except Exception as exc:  # noqa: BLE001 - 一块算挂了不该让接口 500
            logger.warning("周期表现失败 %s：%s", security.symbol, exc)
            items, as_of, warning = _empty_returns(f"周期表现取不到：{str(exc)[:80]}")
        return {
            "security": _security_ref(security),
            "as_of": as_of,
            "items": items,
            "warning": warning,
        }

    return _cached(
        key, RETURNS_TTL_SECONDS, build, _ttl_by_warning(RETURNS_TTL_SECONDS)
    )


# ---------------------------------------------------------------- 结构化财报


def _financials_bundle(
    candidate: SecurityCandidate,
    last_price: float | None = None,
    total_shares: float | None = None,
) -> dict[str, Any]:
    """取一次结构化财报（同一只票的统计卡和财务趋势共用，避免并发重复拉）。"""
    key = f"financials:{candidate.market}:{candidate.code}"

    def build() -> dict[str, Any]:
        payload = _fresh_disk_payload(candidate, last_price, total_shares)
        if payload is not None:
            return {"payload": payload, "warning": ""}
        try:
            payload = fetch_financials(
                candidate, last_price=last_price, total_shares=total_shares
            )
        except Exception as exc:  # noqa: BLE001 - 源挂了就少一块，不拖垮页面
            logger.warning("%s 结构化财报取不到：%s", candidate.symbol, exc)
            return {"payload": None, "warning": "财务数据取不到"}
        if payload is None:
            return {"payload": None, "warning": "财务数据取不到"}
        warning = "财报源暂时不可用，用的是缓存数据" if payload.get("stale") else ""
        return {"payload": payload, "warning": warning}

    return _cached(
        key,
        FINANCIALS_TTL_SECONDS,
        build,
        lambda value: FINANCIALS_TTL_SECONDS
        if value["payload"] is not None
        else FAIL_TTL_SECONDS,
    )


def _fresh_disk_payload(
    candidate: SecurityCandidate,
    last_price: float | None,
    total_shares: float | None,
) -> dict[str, Any] | None:
    """本地落盘的财报缓存还新鲜就直接组装，省掉一次十几秒的东财全量拉数。"""
    try:
        stored = fundamentals_source._read_cache(candidate)
        if stored is None:
            return None
        core, fetched_at = stored
        try:
            stamp = datetime.strptime(str(fetched_at), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
        if datetime.now() - stamp > timedelta(hours=DISK_FRESH_HOURS):
            return None
        return fundamentals_source._compose(core, last_price, "", total_shares)
    except Exception as exc:  # noqa: BLE001 - 缓存读不了就走正常取数
        logger.info("%s 本地财报缓存复用失败：%s", candidate.symbol, exc)
        return None


def _period_label(report_date: str, period: str) -> str:
    """港股报告期只写「三季报」，补上年份；A 股已经带年份就不动。"""
    text = str(period or "").strip()
    year = str(report_date or "")[:4]
    if text and year and year not in text:
        return f"{year}{text}"
    return text or str(report_date or "")


_FIN_FIELDS = (
    "revenue",
    "revenue_yoy_pct",
    "net_profit_parent",
    "net_profit_parent_yoy_pct",
    "gross_margin_pct",
    "net_margin_pct",
    "eps",
    "bps",
    "roe_pct",
    "roic_pct",
    "ocf_per_share",
    "debt_asset_ratio_pct",
    "current_ratio",
)


def _financial_row(row: dict[str, Any]) -> dict[str, Any]:
    report_date = str(row.get("report_date") or "")
    item: dict[str, Any] = {
        "report_date": report_date,
        "period": _period_label(report_date, str(row.get("period") or "")),
    }
    for field in _FIN_FIELDS:
        item[field] = _round(row.get(field), 4)
    return item


def _detail_bundle(candidate: SecurityCandidate) -> dict[str, Any]:
    """个股页财务摘要的明细（主要指标 + 三表），与核心财报分开缓存、分开失败。"""
    key = f"financials:detail:{candidate.market}:{candidate.code}"

    def build() -> dict[str, Any]:
        try:
            detail = fundamentals_source.fetch_financial_detail(candidate)
        except Exception as exc:  # noqa: BLE001 - 三表挂了只降级，不影响统计卡与核心财报
            logger.warning("%s 财务明细取不到：%s", candidate.symbol, exc)
            detail = None
        if not isinstance(detail, dict):
            return {"source": "", "annual": None, "report": None, "warning": "三表数据取不到"}
        return detail

    return _cached(
        key,
        FINANCIALS_TTL_SECONDS,
        build,
        lambda value: FAIL_TTL_SECONDS if value.get("warning") else FINANCIALS_TTL_SECONDS,
    )


_STATEMENT_KEYS = ("income", "balance", "cash")


def _detail_rows(raw_rows: Any) -> list[dict[str, Any]]:
    """表格行规整：label 非空、values 逐格保留 2 位小数（金额与每股都够了）。"""
    rows: list[dict[str, Any]] = []
    for row in raw_rows or []:
        if not isinstance(row, dict) or not row.get("label"):
            continue
        values = row.get("values")
        rows.append(
            {
                "label": str(row["label"]),
                "kind": "num2" if row.get("kind") == "num2" else "money",
                "section": bool(row.get("section")),
                "values": [_round(value, 2) for value in (values or [])],
            }
        )
    return rows


def _detail_groups(raw_groups: Any) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = []
    for group in raw_groups or []:
        if not isinstance(group, dict):
            continue
        items: list[dict[str, Any]] = []
        for row in group.get("rows") or []:
            if not isinstance(row, dict) or not row.get("label"):
                continue
            yoy = row.get("yoy")
            items.append(
                {
                    "key": str(row.get("key") or ""),
                    "label": str(row["label"]),
                    "kind": str(row.get("kind") or "money"),
                    "values": [_round(value, 4) for value in (row.get("values") or [])],
                    "yoy": [_round(value, 2) for value in yoy]
                    if isinstance(yoy, list)
                    else None,
                }
            )
        if items:
            groups.append({"title": str(group.get("title") or ""), "rows": items})
    return groups


def _detail_view(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    """把明细原始结构理成前端要的形状：年度 / 报告期 两视图，列都用 metrics 的顺序。"""
    if not isinstance(raw, dict):
        return None
    views: dict[str, Any] = {}
    for kind in ("annual", "report"):
        view = raw.get(kind)
        if not isinstance(view, dict):
            continue
        metrics: list[dict[str, Any]] = []
        for row in view.get("metrics") or []:
            if not isinstance(row, dict):
                continue
            item = _financial_row(row)
            if item["report_date"]:
                metrics.append(item)
        if not metrics:
            continue
        raw_statements = view.get("statements")
        statements = {
            key: _detail_rows(
                raw_statements.get(key) if isinstance(raw_statements, dict) else None
            )
            for key in _STATEMENT_KEYS
        }
        views[kind] = {
            "metrics": metrics,
            "indicator_groups": _detail_groups(view.get("indicator_groups")),
            "statements": statements,
        }
    return {
        "source": str(raw.get("source") or ""),
        "warning": str(raw.get("warning") or ""),
        "annual": views.get("annual"),
        "report": views.get("report"),
    }


def security_financials(security: Security) -> dict[str, Any]:
    """财务摘要：年报旧 → 新（最多 6 期）+ 最新报告期 + detail（指标 / 三表全历史）。"""
    key = f"financials:view:{security.market}:{security.code}"
    fallback_currency = "HKD" if security.market == "HK" else "CNY"

    def build() -> dict[str, Any]:
        candidate = None
        try:
            from stock_agent.services import as_candidate

            candidate = as_candidate(security)
            bundle = _financials_bundle(candidate)
        except Exception as exc:  # noqa: BLE001
            logger.warning("财务趋势失败 %s：%s", security.symbol, exc)
            bundle = {"payload": None, "warning": "财务数据取不到"}
        payload = bundle.get("payload")
        if payload is None:
            return {
                "security": _security_ref(security),
                "source": "",
                "currency": fallback_currency,
                "report_date": "",
                "report_period": "",
                "annual": [],
                "latest": None,
                "detail": None,
                "warning": bundle.get("warning") or "",
            }
        detail = _detail_view(_detail_bundle(candidate)) if candidate is not None else None
        unique: list[dict[str, Any]] = []
        seen: set[str] = set()
        # 源上是最新在前：先去重（同一报告期留最先出现的），再翻成旧 → 新给画图用
        for raw in payload.get("annual") or []:
            if not isinstance(raw, dict):
                continue
            item = _financial_row(raw)
            if not item["report_date"] or item["report_date"] in seen:
                continue
            seen.add(item["report_date"])
            unique.append(item)
        annual = list(reversed(unique))[-MAX_ANNUAL:]
        latest_raw = payload.get("latest_period")
        latest = (
            _financial_row(latest_raw)
            if isinstance(latest_raw, dict) and latest_raw
            else None
        )
        return {
            "security": _security_ref(security),
            "source": str(payload.get("source") or ""),
            "currency": str(payload.get("trading_currency") or fallback_currency),
            "report_date": latest["report_date"] if latest else "",
            "report_period": latest["period"] if latest else "",
            "annual": annual,
            "latest": latest,
            "detail": detail,
            "warning": bundle.get("warning") or "",
        }

    def ttl_of(value: dict[str, Any]) -> float:
        """核心财报或三表明细有 warning 都只缓存 60 秒，别把半份数据放 6 小时。"""
        if value.get("warning"):
            return FAIL_TTL_SECONDS
        detail = value.get("detail") or {}
        if detail.get("warning"):
            return FAIL_TTL_SECONDS
        if detail.get("annual") is None and detail.get("report") is None:
            return FAIL_TTL_SECONDS
        return FINANCIALS_TTL_SECONDS

    return _cached(key, FINANCIALS_TTL_SECONDS, build, ttl_of)


# ---------------------------------------------------------------- 关键统计

# 4 组 × 6 格；format 给前端选格式（num 1 位小数 / num2 两位 / pct / signed_pct / money 亿）
_STAT_GROUPS: tuple[tuple[str, tuple[tuple[str, str, str], ...]], ...] = (
    (
        "估值与回报",
        (
            ("pe_ttm", "PE(TTM)", "num"),
            ("pb", "PB", "num2"),
            ("pe_percentile_3y", "PE 三年分位", "pct"),
            ("pb_percentile_3y", "PB 三年分位", "pct"),
            ("dividend_yield_pct", "股息率", "pct"),
            ("payout_ratio_pct", "派息率", "pct"),
        ),
    ),
    (
        "盈利能力",
        (
            ("roe_pct", "ROE", "pct"),
            ("roe_trend_3y", "ROE 三年变化", "signed_pct"),
            ("roic_pct", "ROIC", "pct"),
            ("gross_margin_pct", "毛利率", "pct"),
            ("net_margin_pct", "净利率", "pct"),
            ("current_ratio", "流动比率", "num2"),
        ),
    ),
    (
        "成长与每股",
        (
            ("revenue", "营业收入", "money"),
            ("revenue_yoy_pct", "营收同比", "signed_pct"),
            ("net_profit_parent", "归母净利润", "money"),
            ("net_profit_parent_yoy_pct", "净利同比", "signed_pct"),
            ("eps", "每股收益", "num2"),
            ("bps", "每股净资产", "num2"),
        ),
    ),
    (
        "规模与区间",
        (
            ("market_cap", "总市值", "money"),
            ("float_cap", "流通市值", "money"),
            ("high_52w", "52 周最高", "num2"),
            ("low_52w", "52 周最低", "num2"),
            ("distance_from_52w_high_pct", "距 52 周高点", "signed_pct"),
            ("debt_asset_ratio_pct", "资产负债率", "pct"),
        ),
    ),
)
# 港股口径：流通市值那一格是 H 股部分市值
_HK_LABELS = {"float_cap": "港股市值"}


def _panel_row(market: str, code: str) -> dict[str, Any]:
    """筛选面板在内存里就顺手取一行（只读，不触发后台拉数）。"""
    try:
        panel = current_panel(market)
        if panel is None:
            return {}
        frame = panel[0]
        if frame is None or frame.empty or "code" not in frame.columns:
            return {}
        match = frame[frame["code"].astype(str) == str(code)]
        if match.empty:
            return {}
        return {str(key): value for key, value in match.iloc[0].to_dict().items()}
    except Exception as exc:  # noqa: BLE001 - 面板只是加分项，拿不到不影响
        logger.info("筛选面板行读取失败 %s%s：%s", market, code, exc)
        return {}


def _hk_fundamental(session: Session, code: str) -> dict[str, Any]:
    row = session.get(HKFundamental, code)
    if row is None or not isinstance(row.payload, dict):
        return {}
    return row.payload


def _as_of(daily: Any, quote: dict[str, Any]) -> str:
    dates, _ = _pairs(daily)
    if dates:
        return dates[-1]
    raw = str(quote.get("as_of") or "").strip()
    if len(raw) >= 8 and raw[:8].isdigit():
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
    return ""


def _stat_groups(
    market: str, values: dict[str, float | None]
) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = []
    for title, cells in _STAT_GROUPS:
        groups.append(
            {
                "title": title,
                "cells": [
                    {
                        "key": cell_key,
                        "label": _HK_LABELS.get(cell_key, label)
                        if market == "HK"
                        else label,
                        "value": values.get(cell_key),
                        "format": fmt,
                    }
                    for cell_key, label, fmt in cells
                ],
            }
        )
    return groups


def _empty_stats(security: Security, warning: str = "") -> dict[str, Any]:
    return {
        "security": _security_ref(security),
        "as_of": "",
        "report_date": "",
        "report_period": "",
        "currency": "HKD" if security.market == "HK" else "CNY",
        "groups": _stat_groups(security.market, {}),
        "warning": warning,
    }


def security_stats(session: Session, security: Security) -> dict[str, Any]:
    """关键统计：24 格分 4 组，缺数据为 null。"""
    key = f"stats:{security.market}:{security.code}"

    def build() -> dict[str, Any]:
        try:
            return _build_stats(session, security)
        except Exception as exc:  # noqa: BLE001 - 统计卡挂了返回空值，页面照常
            logger.warning("关键统计失败 %s：%s", security.symbol, exc)
            return _empty_stats(security, f"关键统计取不到：{str(exc)[:80]}")

    return _cached(
        key, STATS_TTL_SECONDS, build, _ttl_by_warning(STATS_TTL_SECONDS)
    )


def _build_stats(session: Session, security: Security) -> dict[str, Any]:
    from stock_agent.services import as_candidate

    market, code = security.market, security.code
    warnings: list[str] = []
    quote: dict[str, Any] = {}
    try:
        quote = tencent.quote(_symbol(market, code)) or {}
    except Exception as exc:  # noqa: BLE001 - 报价挂了后面还有日线和财报兜底
        logger.info("关键统计报价取不到 %s%s：%s", market, code, exc)
    # REIT 标的不进 PE/PB 分位口径
    metric = None if is_reit(security.industry) else session.get(
        ValuationMetric, (market, code)
    )
    panel_row = _panel_row(market, code)
    hk_row = _hk_fundamental(session, code) if market == "HK" else {}
    daily = _daily_bars(market, code)

    closes: list[float] = _pairs(daily)[1]
    last_price = _first_positive(quote.get("last_price"), closes[-1] if closes else None)
    market_cap = _first_positive(
        quote.get("market_cap"), panel_row.get("market_cap"), hk_row.get("market_cap")
    )
    float_cap = _first_positive(
        quote.get("float_cap"), panel_row.get("float_cap"), hk_row.get("float_cap")
    )
    total_shares = market_cap / last_price if market_cap and last_price else None
    bundle = _financials_bundle(as_candidate(security), last_price, total_shares)
    financials = bundle.get("payload") or {}
    latest_raw = financials.get("latest_period")
    latest: dict[str, Any] = latest_raw if isinstance(latest_raw, dict) else {}
    if bundle.get("warning"):
        warnings.append(str(bundle["warning"]))

    # 52 周区间：日线近 250 根的最高 / 最低；取不到再看港股快照自带字段
    highs = [v for v in _numbers(daily, "最高")[-250:] if v is not None and v > 0]
    lows = [v for v in _numbers(daily, "最低")[-250:] if v is not None and v > 0]
    high_52w = max(highs) if highs else _float(quote.get("week52_high"))
    low_52w = min(lows) if lows else _float(quote.get("week52_low"))
    distance = _pct(last_price, high_52w) if last_price and high_52w else None

    # 股息率 / 派息率：港股读东财核心指标，A 股读筛选面板（面板不在内存就空着）
    dividend_yield = _first_number(
        hk_row.get("dividend_yield_pct"), panel_row.get("dividend_yield_pct")
    )
    payout = _first_number(hk_row.get("payout_ratio_pct"), panel_row.get("payout_ratio_pct"))

    values: dict[str, float | None] = {
        "pe_ttm": _first_nonzero(
            quote.get("pe_ttm"),
            panel_row.get("pe_ttm"),
            metric.pe_now if metric else None,
        ),
        "pb": _first_nonzero(
            quote.get("pb"),
            panel_row.get("pb"),
            metric.pb_now if metric else None,
            hk_row.get("pb"),
        ),
        "pe_percentile_3y": _round(metric.pe_percentile_3y) if metric else None,
        "pb_percentile_3y": _round(metric.pb_percentile_3y) if metric else None,
        "dividend_yield_pct": _round(dividend_yield),
        "payout_ratio_pct": _round(payout),
        "roe_pct": _round(
            _first_number(latest.get("roe_pct"), metric.roe_now if metric else None)
        ),
        "roe_trend_3y": _round(metric.roe_trend_3y) if metric else None,
        "roic_pct": _round(latest.get("roic_pct")),
        "gross_margin_pct": _round(latest.get("gross_margin_pct")),
        "net_margin_pct": _round(latest.get("net_margin_pct")),
        "current_ratio": _round(latest.get("current_ratio")),
        "revenue": _round(latest.get("revenue"), 0),
        "revenue_yoy_pct": _round(latest.get("revenue_yoy_pct")),
        "net_profit_parent": _round(latest.get("net_profit_parent"), 0),
        "net_profit_parent_yoy_pct": _round(latest.get("net_profit_parent_yoy_pct")),
        "eps": _round(latest.get("eps"), 3),
        "bps": _round(latest.get("bps"), 3),
        "market_cap": _round(market_cap, 0),
        "float_cap": _round(float_cap, 0),
        "high_52w": _round(high_52w, 2),
        "low_52w": _round(low_52w, 2),
        "distance_from_52w_high_pct": _round(distance, 2),
        "debt_asset_ratio_pct": _round(latest.get("debt_asset_ratio_pct")),
    }
    report_date = str(latest.get("report_date") or "")
    report_period = _period_label(report_date, str(latest.get("period") or ""))
    currency = str(
        financials.get("trading_currency") or ("HKD" if market == "HK" else "CNY")
    )
    return {
        "security": _security_ref(security),
        "as_of": _as_of(daily, quote),
        "report_date": report_date,
        "report_period": report_period,
        "currency": currency,
        "groups": _stat_groups(market, values),
        "warning": "；".join(warnings),
    }


# ---------------------------------------------------------------- 同行比较


def _industry_of(session: Session, security: Security) -> str:
    row = session.scalar(
        select(SecurityIndustry.level1).where(
            SecurityIndustry.market == security.market,
            SecurityIndustry.code == security.code,
        )
    )
    return str(row or "").strip()


def _industry_codes(session: Session, market: str, industry: str) -> list[str]:
    """同市场同行业一级分类的在市代码。"""
    conditions: list[Any] = [
        SecurityIndustry.market == market,
        SecurityIndustry.level1 == industry,
        SecurityUniverse.is_active.is_(True),
    ]
    if market != "HK":
        conditions.append(~SecurityUniverse.industry.in_(("ETF", "B股", "REIT")))
    rows = session.execute(
        select(SecurityIndustry.code)
        .select_from(SecurityIndustry)
        .join(
            SecurityUniverse,
            and_(
                SecurityUniverse.code == SecurityIndustry.code,
                SecurityUniverse.market == SecurityIndustry.market,
            ),
        )
        .where(*conditions)
    ).all()
    return [str(code) for (code,) in rows if code]


def _quotes_for(market: str, codes: list[str]) -> dict[str, dict[str, Any]]:
    """批量报价：60 只一片，多片并发 4 路；坏掉的片直接跳过。"""
    if not codes:
        return {}
    symbol_of = {code: _symbol(market, code) for code in codes}
    batches = [codes[i : i + 60] for i in range(0, len(codes), 60)]

    def fetch(batch: list[str]) -> dict[str, dict[str, Any]]:
        try:
            return tencent.quotes([symbol_of[code] for code in batch]) or {}
        except Exception as exc:  # noqa: BLE001 - 一片挂了不影响其它片
            logger.info("同行批量报价失败（%d 只）：%s", len(batch), exc)
            return {}

    raw: dict[str, dict[str, Any]] = {}
    if len(batches) == 1:
        raw = fetch(batches[0])
    else:
        with ThreadPoolExecutor(max_workers=4) as pool:
            for part in pool.map(fetch, batches):
                raw.update(part or {})
    result: dict[str, dict[str, Any]] = {}
    for code, symbol in symbol_of.items():
        quote = raw.get("v_" + symbol) or raw.get(symbol)
        if isinstance(quote, dict) and quote:
            result[code] = quote
    return result


def _rank_from_panel(
    panel: Any, codes: list[str], limit: int
) -> dict[str, dict[str, Any]]:
    try:
        frame = panel[0]
    except Exception:  # noqa: BLE001
        return {}
    if frame is None or getattr(frame, "empty", True):
        return {}
    if "code" not in frame.columns or "market_cap" not in frame.columns:
        return {}
    wanted = set(codes)
    try:
        small = frame[frame["code"].astype(str).isin(wanted)].copy()
        if small.empty:
            return {}
        small["_cap"] = pd.to_numeric(small["market_cap"], errors="coerce")
        ranked = small.sort_values("_cap", ascending=False).head(limit)
    except Exception as exc:  # noqa: BLE001
        logger.info("同行池排序失败：%s", exc)
        return {}
    return {
        str(row["code"]): {str(key): value for key, value in row.to_dict().items()}
        for _, row in ranked.iterrows()
    }


def _rank_hk_fundamentals(
    session: Session, codes: list[str], limit: int
) -> dict[str, dict[str, Any]]:
    if not codes:
        return {}
    rows = session.execute(
        select(HKFundamental.code, HKFundamental.payload).where(
            HKFundamental.code.in_(codes)
        )
    ).all()
    pool: dict[str, dict[str, Any]] = {}
    for code, payload in rows:
        if isinstance(payload, dict) and (_float(payload.get("market_cap")) or 0) > 0:
            pool[str(code)] = payload
    ranked = sorted(
        pool, key=lambda code: _float(pool[code].get("market_cap")) or 0.0, reverse=True
    )[:limit]
    return {code: pool[code] for code in ranked}


def _peer_candidates(
    session: Session, market: str, industry: str, codes: list[str]
) -> tuple[list[str], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """挑同行候选池：面板在内存用面板；港股还能用已落库核心指标；A 股面板不在时拉报价。

    按行业缓存，同行业换着看不用每只票都重新排序 / 拉一遍报价；
    多取 1 只是给「去掉自己」留位。
    """
    key = f"peers:rank:{market}:{industry}"

    def build() -> tuple[list[str], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        excluded = reit_codes(session=session, market=market)
        pool = [code for code in codes if code not in excluded]
        panel = current_panel(market)
        if panel is not None:
            ranked = _rank_from_panel(panel, pool, PEER_POOL + 1)
            if ranked:
                return list(ranked), ranked, {}
        if market == "HK":
            ranked_hk = _rank_hk_fundamentals(session, pool, PEER_POOL + 1)
            if ranked_hk:
                return list(ranked_hk), ranked_hk, {}
        quotes = _quotes_for(market, pool)
        ordered = sorted(
            quotes,
            key=lambda code: _float(quotes[code].get("market_cap")) or 0.0,
            reverse=True,
        )
        return ordered[: PEER_POOL + 1], {}, quotes

    return _cached(key, PEERS_TTL_SECONDS, build)


def _universe_names(session: Session, market: str, codes: list[str]) -> dict[str, str]:
    if not codes:
        return {}
    rows = session.execute(
        select(SecurityUniverse.code, SecurityUniverse.name).where(
            SecurityUniverse.market == market,
            SecurityUniverse.code.in_(codes),
        )
    ).all()
    return {str(code): str(name or "") for code, name in rows}


def _roe_map(session: Session, market: str, codes: list[str]) -> dict[str, float | None]:
    if not codes:
        return {}
    rows = session.execute(
        select(ValuationMetric.code, ValuationMetric.roe_now).where(
            ValuationMetric.market == market,
            ValuationMetric.code.in_(codes),
        )
    ).all()
    return {str(code): roe for code, roe in rows}


def _peer_row(
    market: str,
    code: str,
    quote: dict[str, Any],
    fallback: dict[str, Any],
    roe_value: float | None,
    fallback_name: str,
) -> dict[str, Any]:
    price = _first_positive(quote.get("last_price"), fallback.get("price"))
    prev_close = _float(quote.get("prev_close"))
    change_pct = (
        _pct(price, prev_close)
        if price is not None and prev_close
        else _round(fallback.get("change_pct"))
    )
    return {
        "code": code,
        "name": str(
            quote.get("name") or fallback.get("name") or fallback_name or code
        ),
        "market": market,
        "price": _round(price, 2),
        "change_pct": _round(change_pct, 2),
        "market_cap": _round(
            _first_positive(quote.get("market_cap"), fallback.get("market_cap")), 0
        ),
        "pe_ttm": _round(_first_nonzero(quote.get("pe_ttm"), fallback.get("pe_ttm"))),
        "pb": _round(_first_nonzero(quote.get("pb"), fallback.get("pb"))),
        "roe_pct": _round(_first_number(roe_value, fallback.get("roe"))),
    }


def security_peers(session: Session, security: Security) -> dict[str, Any]:
    """同行比较：同市场同行业一级分类，按总市值取前 10（不含自己）。"""
    key = f"peers:{security.market}:{security.code}"

    def build() -> dict[str, Any]:
        try:
            return _build_peers(session, security)
        except Exception as exc:  # noqa: BLE001 - 同行卡挂了返回空列表，页面照常
            logger.warning("同行比较失败 %s：%s", security.symbol, exc)
            return {
                "security": _security_ref(security),
                "industry": "",
                "items": [],
                "warning": f"同行数据取不到：{str(exc)[:80]}",
            }

    return _cached(key, PEERS_TTL_SECONDS, build, _ttl_by_warning(PEERS_TTL_SECONDS))


def _build_peers(session: Session, security: Security) -> dict[str, Any]:
    market, code = security.market, security.code
    empty = {"security": _security_ref(security), "industry": "", "items": [], "warning": ""}
    if is_reit(security.industry):
        return {**empty, "warning": "REIT 标的按假设算账，不做股票同业比较"}
    industry = _industry_of(session, security)
    if not industry:
        return empty
    excluded = reit_codes(session=session, market=market)
    codes = [item for item in _industry_codes(session, market, industry) if item not in excluded]
    if not codes:
        return {**empty, "industry": industry}
    ranked_codes, context, quotes = _peer_candidates(session, market, industry, codes)
    pool_codes = [
        item for item in ranked_codes if item != code and item not in excluded
    ][:PEER_POOL]
    if not pool_codes:
        return {**empty, "industry": industry}
    if not quotes:
        quotes = _quotes_for(market, pool_codes)
    names = _universe_names(session, market, pool_codes)
    roes = _roe_map(session, market, pool_codes)
    rows: list[dict[str, Any]] = []
    for item in pool_codes:
        row = _peer_row(
            market,
            item,
            quotes.get(item, {}),
            context.get(item, {}),
            roes.get(item),
            names.get(item, ""),
        )
        if row["market_cap"] is None and row["price"] is None:
            continue
        rows.append(row)
    rows.sort(
        key=lambda row: row["market_cap"] if row["market_cap"] is not None else -1.0,
        reverse=True,
    )
    return {
        "security": _security_ref(security),
        "industry": industry,
        "items": rows[:PEER_LIMIT],
        "warning": "",
    }
