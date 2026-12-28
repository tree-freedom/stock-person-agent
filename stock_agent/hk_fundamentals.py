"""港股烟蒂股策略的数据底座（B1d）。

三张新表：
- hk_security_meta      证券/公司资料与风险分组（行业对齐 security_industries）
- hk_balance_snapshots  最新一期 + 最近年报的资产负债表与派生指标（港元口径）
- hk_market_snapshots   每日行情/市值/自算 PB/ADT20（保留最近 60 个交易日）

不改现有 hk_fundamentals / screener.HK_METRICS / 默认筛选条件 / valuation_*。
开关默认关闭、调度接入在 B1e；这个模块只提供同步函数与一次性 bootstrap 命令：

    python -m stock_agent.hk_fundamentals bootstrap

口径与冻结基准（研究文档第 4 节）一致：
- 只有报表币种 CNY 乘 HKD/CNY（fx_rate），其他币种东财已折成港元，乘 1.0
- NCAV = 流动资产 − 总负债；狭义/广义净现金、adj_ncav 见 database 模型注释
- 市值用东财 TOTAL_MARKET_CAP，cap_ratio 0.9–1.1 才算校验通过
- ADT20：本地 20 个交易日成交额均值；冷启动单独用腾讯日线 close×volume，不混算
"""

from __future__ import annotations

import argparse
import logging
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from stock_agent.database import (
    HKBalanceSnapshot,
    HKMarketSnapshot,
    HKSecurityMeta,
    SecurityIndustry,
    SecurityUniverse,
    SessionLocal,
    init_db,
    utcnow,
)
from stock_agent.sources import fundamentals, hk, tencent
from stock_agent.sources import hk_f10 as f10

logger = logging.getLogger(__name__)

MARKET_HK = "HK"
SOURCE_EASTMONEY = "eastmoney"
HK_TZ = ZoneInfo("Asia/Shanghai")
MARKET_ROW_DAYS = 60

# 东财港股资产负债表科目代码（与研究文档附录 A / 冻结基准一致）
ITEM_TOTAL_ASSETS = "004009999"
ITEM_TOTAL_LIABILITIES = "004025999"
ITEM_CURRENT_ASSETS = "004002999"
ITEM_CURRENT_LIABILITIES = "004011999"
ITEM_CASH_EQ = "004002010"
ITEM_ST_DEPOSITS = "004002011"
ITEM_RESTRICTED_CASH = "004002009"
ITEM_ST_INVESTMENTS = "004002008"
ITEM_FV_FIN_CURRENT = "004002013"
ITEM_TRADING_FIN_CURRENT = "004002014"
ITEM_OTHER_FIN_CURRENT = "004002022"
ITEM_INVENTORY = "004002001"
ITEM_DEV_PROPERTIES = "004002002"
ITEM_RECEIVABLES = "004002003"
ITEM_PREPAYMENTS = "004002005"
ITEM_RELATED_PARTY_RECEIVABLES = "004002006"
ITEM_RELATED_PARTY_RECEIVABLES_OLD = "003002006"
ITEM_CONTRACT_ASSETS = "004002023"
ITEM_EQUITY = "004030999"
ITEM_MINORITY_INTEREST = "004027999"
ITEM_DEPOSITS = "004011022"

# 顺序与冻结基准 analyze2.py 完全一致（求和顺序会影响浮点数末位）
BROAD_LIQUID_ITEMS = (
    ITEM_CASH_EQ,
    ITEM_ST_DEPOSITS,
    ITEM_ST_INVESTMENTS,
    ITEM_FV_FIN_CURRENT,
    ITEM_TRADING_FIN_CURRENT,
    ITEM_OTHER_FIN_CURRENT,
)
DEBT_ITEMS = (
    "004011010",
    "004011021",
    "004011006",
    "004020001",
    "004020018",
    "004020005",
    "004020007",
    "004020020",
    "004020009",
)

# 直接列存的原始科目：模型字段名 → 科目代码
BALANCE_ITEM_FIELDS: dict[str, str] = {
    "total_assets": ITEM_TOTAL_ASSETS,
    "total_liabilities": ITEM_TOTAL_LIABILITIES,
    "current_assets": ITEM_CURRENT_ASSETS,
    "current_liabilities": ITEM_CURRENT_LIABILITIES,
    "cash_eq": ITEM_CASH_EQ,
    "st_deposits": ITEM_ST_DEPOSITS,
    "restricted_cash": ITEM_RESTRICTED_CASH,
    "st_investments": ITEM_ST_INVESTMENTS,
    "fv_fin_current": ITEM_FV_FIN_CURRENT,
    "trading_fin_current": ITEM_TRADING_FIN_CURRENT,
    "other_fin_current": ITEM_OTHER_FIN_CURRENT,
    "inventory": ITEM_INVENTORY,
    "dev_properties": ITEM_DEV_PROPERTIES,
    "receivables": ITEM_RECEIVABLES,
    "prepayments": ITEM_PREPAYMENTS,
    "contract_assets": ITEM_CONTRACT_ASSETS,
    "equity": ITEM_EQUITY,
    "minority_interest": ITEM_MINORITY_INTEREST,
}

FINANCIAL_INDUSTRIES = frozenset({"银行", "保险", "其他金融"})
PROPERTY_MGMT_NAME_KEYWORDS = ("物业", "商管", "商业", "服务", "生活", "到家")
PROPERTY_MGMT_BUSINESS_KEYWORDS = ("物业管理", "物业服务", "物业营运", "商用物业运营")
PROPERTY_DEV_BUSINESS_KEYWORDS = ("物业发展", "物业开发", "房地产开发", "地产发展")

# 名称/主营关键词识别不到、但主业确实是物业管理/商业运营的公司，人工覆盖清单。
# 人工覆盖 source 记 manual，其余按规则记 rule。
SECTOR_GROUP_OVERRIDES: dict[str, str] = {
    "00565": "property_mgmt",  # 锦艺集团控股：商业物业管理
    "01417": "property_mgmt",  # 浦江中国：城市公共服务 / 物业管理
    "02602": "property_mgmt",  # 万物云
    "03686": "property_mgmt",  # 祈福生活服务
}

SECTOR_GROUPS = ("financial", "property_dev", "construction", "property_mgmt", "other")


# ---------------------------------------------------------------- 币种与汇率


def resolve_currency(
    report_list: list[dict[str, Any]] | None,
    report_date: str,
) -> tuple[str | None, str]:
    """按报告列表定原始报表币种：精确匹配 → 之前最近一期 → 最早兜底 → none。"""
    parsed: list[tuple[str, str]] = []
    for item in report_list or []:
        if not isinstance(item, dict):
            continue
        day = str(item.get("report_date") or "").strip()[:10]
        raw_currency = item.get("currency")
        currency = (
            str(raw_currency).strip().upper()
            if raw_currency
            else f10.currency_code(item.get("currency_raw"))
        )
        if day and currency:
            parsed.append((day, currency))
    if not parsed:
        return None, "none"
    exact = [currency for day, currency in parsed if day == report_date]
    if exact:
        return exact[0], "exact"
    before = sorted((day, currency) for day, currency in parsed if day <= report_date)
    if before:
        return before[-1][1], "prior"
    return sorted(parsed)[-1][1], "fallback"


def cny_hkd_rate() -> tuple[float, str]:
    """人民币折港元的系数（HKD per CNY）与汇率日期。

    央行中间价返回「1 个币种值多少人民币」，因此 HKD per CNY = rates[CNY] / rates[HKD]。
    """
    rates, stamp = fundamentals.fx_rates()
    hkd = rates.get("HKD")
    cny = rates.get("CNY", 1.0)
    if not hkd:
        raise RuntimeError("汇率中间价缺少港元牌价，无法换算人民币报表")
    return cny / hkd, stamp


# ---------------------------------------------------------------- 纯计算


def _raw_amount(raw_items: dict[str, Any] | None, item_code: str) -> float | None:
    if not isinstance(raw_items, dict):
        return None
    entry = raw_items.get(item_code)
    if not isinstance(entry, dict):
        return None
    amount = entry.get("amount")
    if amount is None:
        return None
    try:
        number = float(amount)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _ratio(numerator: float | None, denominator: float | None) -> float | None:
    if numerator is None or denominator is None or denominator <= 0:
        return None
    return numerator / denominator


def build_balance_snapshot(
    code: str,
    report_date: str,
    report_type: str,
    raw_items: dict[str, Any],
    report_list: list[dict[str, Any]] | None,
    fx_rate: float,
    fx_date: str,
) -> dict[str, Any]:
    """资产负债表原始项 → hk_balance_snapshots 的一行（港元口径）。"""
    currency, currency_source = resolve_currency(report_list, report_date)
    rate = fx_rate if currency == "CNY" else 1.0

    def hkd(item_code: str) -> float | None:
        amount = _raw_amount(raw_items, item_code)
        return None if amount is None else amount * rate

    related = hkd(ITEM_RELATED_PARTY_RECEIVABLES)
    if related is None:
        related = hkd(ITEM_RELATED_PARTY_RECEIVABLES_OLD)

    values: dict[str, float | None] = {
        field: hkd(item_code) for field, item_code in BALANCE_ITEM_FIELDS.items()
    }
    values["related_party_receivables"] = related
    has_deposits = _raw_amount(raw_items, ITEM_DEPOSITS) is not None

    broad_liquid = float(
        sum(
            values[field]
            for field in (
                "cash_eq",
                "st_deposits",
                "st_investments",
                "fv_fin_current",
                "trading_fin_current",
                "other_fin_current",
            )
            if values[field] is not None
        )
    )
    debt_values = [value for value in (hkd(item) for item in DEBT_ITEMS) if value is not None]
    total_debt_like = sum(debt_values) if debt_values else None

    current_assets = values["current_assets"]
    total_liabilities = values["total_liabilities"]
    ncav = (
        current_assets - total_liabilities
        if current_assets is not None and total_liabilities is not None
        else None
    )
    cash_eq = values["cash_eq"]
    net_cash_strict = (
        cash_eq - total_debt_like
        if cash_eq is not None and total_debt_like is not None
        else None
    )
    net_cash_broad = (
        broad_liquid - total_debt_like if total_debt_like is not None else None
    )
    if total_liabilities is None:
        adj_ncav = None
    else:
        adj_ncav = (
            broad_liquid
            + 0.7
            * (
                (values["receivables"] or 0.0)
                + 0.5 * (values["contract_assets"] or 0.0)
            )
            + 0.5 * (values["inventory"] or 0.0)
            + 0.3 * (values["dev_properties"] or 0.0)
            - total_liabilities
        )

    inventory = values["inventory"]
    dev_properties = values["dev_properties"]
    # 与研究口径一致：存货/发展中物业缺失按 0 参与「存货+发展中物业/流动资产」
    inventory_property = (inventory or 0.0) + (dev_properties or 0.0)

    row: dict[str, Any] = {
        "code": code,
        "report_date": report_date,
        "report_type": report_type,
        "statement_currency": currency or "",
        "currency_source": currency_source,
        "fx_rate": rate,
        "fx_date": fx_date,
        "amount_currency": "HKD",
        **values,
        "total_debt_like": total_debt_like,
        "has_deposits": has_deposits,
        "ncav": ncav,
        "net_cash_strict": net_cash_strict,
        "broad_liquid": broad_liquid,
        "net_cash_broad": net_cash_broad,
        "adj_ncav": adj_ncav,
        "cash_to_ca": _ratio(cash_eq, current_assets),
        "broad_liquid_to_ca": _ratio(broad_liquid, current_assets),
        "receivables_to_ca": _ratio(values["receivables"], current_assets),
        "inventory_property_to_ca": _ratio(inventory_property, current_assets),
        "related_party_to_ca": _ratio(related, current_assets),
        "payload": {"items": raw_items},
    }
    return row


def classify_sector_group(
    industry_l1: str,
    name: str = "",
    main_business: str = "",
    has_deposits: bool = False,
) -> tuple[str, str]:
    """按行业/名称/主营/吸收存款归入风险分组，返回 (分组, 来源 rule)。"""
    industry = (industry_l1 or "").strip()
    if industry in FINANCIAL_INDUSTRIES or has_deposits:
        return "financial", "rule"
    text = (name or "").strip()
    business = (main_business or "").strip()
    first = business[:40]
    if (
        industry == "地产" and any(keyword in text for keyword in PROPERTY_MGMT_NAME_KEYWORDS)
    ) or (
        any(keyword in first for keyword in PROPERTY_MGMT_BUSINESS_KEYWORDS)
        and not any(keyword in first for keyword in PROPERTY_DEV_BUSINESS_KEYWORDS)
    ):
        return "property_mgmt", "rule"
    if industry == "地产":
        return "property_dev", "rule"
    if industry == "建筑":
        return "construction", "rule"
    return "other", "rule"


def _classify_with_code(
    code: str,
    industry_l1: str,
    name: str = "",
    main_business: str = "",
    has_deposits: bool = False,
) -> tuple[str, str]:
    override = SECTOR_GROUP_OVERRIDES.get(code)
    if override:
        return override, "manual"
    return classify_sector_group(industry_l1, name, main_business, has_deposits)


def build_market_snapshot(
    code: str,
    trade_date: str,
    price: float | None,
    volume: float | None,
    amount: float | None,
    indicator: dict[str, Any] | None,
    balance: dict[str, Any] | None,
    adt: dict[str, Any],
    *,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    """一条行情 + 最新指标 + 最新资产负债表 → hk_market_snapshots 的一行。"""
    reference = as_of_date or trade_date
    market_cap = (indicator or {}).get("market_cap")
    shares = (indicator or {}).get("issued_shares")
    pb_f10 = (indicator or {}).get("pb_f10")

    cap_ratio: float | None = None
    if (
        market_cap is not None
        and price is not None
        and price > 0
        and shares is not None
        and shares > 0
    ):
        cap_ratio = market_cap / (price * shares)
    if market_cap is None or price is None or shares is None or price <= 0 or shares <= 0:
        market_cap_check = "missing"
    elif cap_ratio is not None and 0.9 <= cap_ratio <= 1.1:
        market_cap_check = "ok"
    else:
        market_cap_check = "fail"

    report_date_used = str((balance or {}).get("report_date") or "")
    equity = (balance or {}).get("equity")
    ncav = (balance or {}).get("ncav")
    pb_self = (
        market_cap / equity
        if market_cap is not None and equity is not None and equity > 0
        else None
    )
    mc_to_ncav = (
        market_cap / ncav
        if market_cap is not None and market_cap > 0 and ncav is not None and ncav > 0
        else None
    )

    stale_days: int | None = None
    if report_date_used:
        try:
            stale_days = (
                date.fromisoformat(reference[:10]) - date.fromisoformat(report_date_used[:10])
            ).days
        except ValueError:
            stale_days = None
    is_fresh = None if stale_days is None else stale_days <= 365

    flags: list[str] = []
    if indicator is None:
        flags.append("no_indicator")
    if price is None or price <= 0:
        flags.append("missing_price")
    if indicator is not None and market_cap is None:
        flags.append("market_cap_missing")
    if shares is None or shares <= 0:
        flags.append("missing_shares")
    if market_cap_check == "fail":
        flags.append("market_cap_mismatch")
    if balance is None:
        flags.append("no_balance")
    elif balance.get("currency_source") == "none":
        flags.append("missing_currency")
    if stale_days is not None and stale_days > 365:
        flags.append("stale_report")

    return {
        "code": code,
        "trade_date": trade_date,
        "price": price,
        "volume": volume,
        "amount": amount,
        "market_cap_f10": market_cap,
        "issued_shares": shares,
        "cap_ratio": cap_ratio,
        "market_cap_check": market_cap_check,
        "pb_self": pb_self,
        "pb_f10": pb_f10,
        "mc_to_ncav": mc_to_ncav,
        "adt20": adt.get("adt20"),
        "adt20_days": int(adt.get("adt20_days") or 0),
        "adt20_as_of": str(adt.get("adt20_as_of") or ""),
        "adt20_source": str(adt.get("adt20_source") or ""),
        "report_date_used": report_date_used,
        "stale_days": stale_days,
        "is_fresh": is_fresh,
        "quality_flags": flags,
    }


def adt20_from_points(
    points: Iterable[Iterable[Any]] | None,
    source: str,
) -> dict[str, Any]:
    """最近 20 个点的均值（点: (日期, 成交额)）；不足 20 个点按实际个数取均值。"""
    valid: list[tuple[str, float]] = []
    for point in points or []:
        pair = list(point)
        if len(pair) < 2 or pair[0] is None or pair[1] is None:
            continue
        try:
            value = float(pair[1])
        except (TypeError, ValueError):
            continue
        day = str(pair[0])[:10]
        if day and value == value and value >= 0:
            valid.append((day, value))
    if not valid:
        return {"adt20": None, "adt20_days": 0, "adt20_as_of": "", "adt20_source": ""}
    last = valid[-20:]
    return {
        "adt20": sum(value for _, value in last) / len(last),
        "adt20_days": len(last),
        "adt20_as_of": last[-1][0],
        "adt20_source": source,
    }


# ---------------------------------------------------------------- 落库


def _upsert_rows(
    db: Session,
    model: Any,
    rows: list[dict[str, Any]],
    key_columns: list[str],
    chunk_size: int = 200,
) -> None:
    if not rows:
        return
    columns = list(rows[0].keys())
    now = utcnow()
    for row in rows:
        row.setdefault("updated_at", now)
    for start in range(0, len(rows), chunk_size):
        chunk = rows[start : start + chunk_size]
        stmt = sqlite_insert(model).values(chunk)
        update = {
            column: getattr(stmt.excluded, column)
            for column in columns
            if column not in key_columns
        }
        db.execute(
            stmt.on_conflict_do_update(index_elements=key_columns, set_=update)
        )


def _upsert_industries(db: Session, profiles: dict[str, dict[str, str]]) -> None:
    rows = [
        {
            "market": MARKET_HK,
            "code": code,
            "level1": (info.get("industry_l1") or None),
            "level2": None,
            "level3": None,
            "source": SOURCE_EASTMONEY,
        }
        for code, info in profiles.items()
    ]
    if not rows:
        return
    stmt = sqlite_insert(SecurityIndustry).values(rows)
    db.execute(
        stmt.on_conflict_do_update(
            index_elements=["market", "code"],
            set_={
                "level1": stmt.excluded.level1,
                "source": stmt.excluded.source,
                "updated_at": utcnow(),
            },
        )
    )


def _today_hk() -> date:
    return datetime.now(HK_TZ).date()


def _as_date(value: date | str | None, default: date | None = None) -> date:
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value.strip():
        return date.fromisoformat(value.strip()[:10])
    return default or _today_hk()


def _frame_codes(frame: pd.DataFrame) -> list[str]:
    if frame is None or frame.empty or "code" not in frame.columns:
        return []
    return sorted(
        {
            str(code).strip().zfill(5)
            for code in frame["code"].tolist()
            if code is not None and str(code).strip()
        }
    )


def _security_universe_names(db: Session) -> dict[str, str]:
    return {
        str(code): str(name or "")
        for code, name in db.execute(
            select(SecurityUniverse.code, SecurityUniverse.name).where(
                SecurityUniverse.market == MARKET_HK,
                SecurityUniverse.is_active.is_(True),
            )
        ).all()
    }


def _latest_balance_map(db: Session) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    rows = db.scalars(select(HKBalanceSnapshot)).all()
    for row in rows:
        current = latest.get(row.code)
        if current is None or row.report_date > current["report_date"]:
            latest[row.code] = {
                "report_date": row.report_date,
                "ncav": row.ncav,
                "equity": row.equity,
                "currency_source": row.currency_source,
                "has_deposits": bool(row.has_deposits),
            }
    return latest


# ---------------------------------------------------------------- 元数据同步


def sync_hk_meta(
    db: Session,
    codes: list[str] | None = None,
    *,
    names: dict[str, str] | None = None,
    workers: int = 4,
) -> dict[str, Any]:
    """同步港股证券资料与公司资料，落 hk_security_meta 并对齐 security_industries。"""
    if codes is None:
        codes = sorted(
            {
                str(code)
                for (code,) in db.execute(
                    select(SecurityUniverse.code).where(
                        SecurityUniverse.market == MARKET_HK,
                        SecurityUniverse.is_active.is_(True),
                    )
                ).all()
                if code
            }
        )
    codes = sorted({str(code).strip().zfill(5) for code in codes if str(code).strip()})
    if not codes:
        return {"codes": 0, "security_profiles": 0, "org_profiles": 0, "rows": 0}

    security = f10.fetch_security_profiles(codes, workers=workers)
    org = f10.fetch_org_profiles(codes, workers=workers)
    name_map = names if names is not None else _security_universe_names(db)
    existing = {row.code: row for row in db.scalars(select(HKSecurityMeta)).all()}
    latest_balance = _latest_balance_map(db)

    rows: list[dict[str, Any]] = []
    for code in codes:
        sec = security.get(code) or {}
        prof = org.get(code) or {}
        old = existing.get(code)
        name = (
            str(name_map.get(code) or "").strip()
            or str(sec.get("name") or "").strip()
            or (str(old.name) if old else "")
            or str(prof.get("org_name") or "").strip()
        )
        industry = (
            prof.get("industry_l1")
            if code in org
            else (str(old.industry_l1) if old else "")
        ) or ""
        has_deposits = bool(
            (latest_balance.get(code) or {}).get("has_deposits", False)
        )
        sector_group, sector_source = _classify_with_code(
            code,
            industry,
            name,
            prof.get("main_business") or (str(old.main_business) if old else ""),
            has_deposits,
        )
        rows.append(
            {
                "code": code,
                "name": name,
                "security_type": (
                    str(sec.get("security_type") or "").strip()
                    if code in security
                    else (str(old.security_type) if old else "")
                ),
                "board": (
                    str(sec.get("board") or "").strip()
                    if code in security
                    else (str(old.board) if old else "")
                ),
                "listing_date": (
                    str(sec.get("listing_date") or prof.get("listing_date") or "").strip()
                    if (code in security or code in org)
                    else (str(old.listing_date) if old else "")
                ),
                "connect": bool(sec.get("connect", False))
                if code in security
                else bool(old.connect) if old else False,
                "industry_l1": industry,
                "auditor": (
                    str(prof.get("auditor") or "").strip()
                    if code in org
                    else (str(old.auditor) if old else "")
                ),
                "main_business": (
                    str(prof.get("main_business") or "").strip()
                    if code in org
                    else (str(old.main_business) if old else "")
                ),
                "fiscal_year_end": (
                    str(prof.get("fiscal_year_end") or "").strip()
                    if code in org
                    else (str(old.fiscal_year_end) if old else "")
                ),
                "sector_group": sector_group,
                "sector_group_source": sector_source,
                "shares_issued": old.shares_issued if old else None,
                "shares_asof": str(old.shares_asof) if old else "",
                "data_flags": list(old.data_flags or []) if old else [],
                "source": SOURCE_EASTMONEY,
            }
        )

    _upsert_rows(db, HKSecurityMeta, rows, ["code"])
    _upsert_industries(db, org)
    db.commit()
    # Core upsert 不更新身份映射里的旧 ORM 对象，提交后过期避免同会话读到旧值
    db.expire_all()
    return {
        "codes": len(codes),
        "security_profiles": len(security),
        "org_profiles": len(org),
        "rows": len(rows),
    }


# ---------------------------------------------------------------- ADT20


def _tencent_points(code: str) -> list[tuple[str, float]]:
    """腾讯前复权日线最近 60 日 close×volume（冷启动补 ADT20 用）。"""
    frame: pd.DataFrame | None = None
    for attempt in range(2):
        try:
            frame = tencent.daily_bars(f"hk{code}", days=60)
            break
        except Exception as exc:  # noqa: BLE001 - 单只失败留空
            if attempt == 0:
                time.sleep(0.3)
                continue
            logger.warning("腾讯港股日线 %s 取不到：%s", code, exc)
            return []
    if frame is None or getattr(frame, "empty", True):
        return []
    points: list[tuple[str, float]] = []
    for _, row in frame.iterrows():
        day = str(row.get("日期") or "").strip()[:10]
        close = f10._num(row.get("收盘"))
        volume = f10._num(row.get("成交量"))
        if not day or close is None or volume is None:
            continue
        if close > 0 and volume >= 0:
            points.append((day, close * volume))
    return points[-60:]


def _fetch_tencent_points(
    codes: list[str], workers: int = 5
) -> dict[str, list[tuple[str, float]]]:
    if not codes:
        return {}
    out: dict[str, list[tuple[str, float]]] = {}
    with ThreadPoolExecutor(max_workers=max(workers, 1)) as pool:
        for code, points in zip(codes, pool.map(_tencent_points, codes), strict=False):
            if points:
                out[code] = points
    return out


def _local_amount_points(
    db: Session, trade_date: str
) -> dict[str, list[tuple[str, float | None]]]:
    cutoff = (date.fromisoformat(trade_date) - timedelta(days=120)).isoformat()
    rows = db.execute(
        select(
            HKMarketSnapshot.code,
            HKMarketSnapshot.trade_date,
            HKMarketSnapshot.amount,
        )
        .where(
            HKMarketSnapshot.trade_date < trade_date,
            HKMarketSnapshot.trade_date >= cutoff,
        )
        .order_by(HKMarketSnapshot.code, HKMarketSnapshot.trade_date)
    ).all()
    out: dict[str, list[tuple[str, float | None]]] = {}
    for code, day, amount in rows:
        out.setdefault(str(code), []).append((str(day), amount))
    return out


def _ready_local_points(
    points: list[tuple[str, float | None]], trade_date: str, current_amount: float | None
) -> list[tuple[str, float]] | None:
    candidate: list[tuple[str, float | None]] = list(points)
    if current_amount is not None:
        candidate.append((trade_date, current_amount))
    if len(candidate) < 20:
        return None
    last = candidate[-20:]
    if any(amount is None for _, amount in last):
        return None
    return [(day, float(amount)) for day, amount in last if amount is not None]


# ---------------------------------------------------------------- 同步主流程


def sync_hk_fundamentals(
    db: Session,
    *,
    frame: pd.DataFrame | None = None,
    today: date | str | None = None,
    trade_date: date | str | None = None,
    refresh: bool = False,
    workers: int = 4,
    refresh_panel: bool = False,
) -> dict[str, Any]:
    """日常同步：指标、报表币种、最新期+最近年报、行情/市值/ADT20、元数据标记。

    refresh=True（bootstrap）会重取所有资产负债表；默认复用库里已存的最新期/年报，
    只在出现新报告期或报表币种变化时重算（用 payload 原始项 + 最新汇率，不重拉）。
    refresh_panel=True 时同步完底座后强制刷新面板用的 HKFundamental（定时任务用），
    走 screener._sync_hk_fundamentals，单只失败仍保留库里旧值。
    """
    today_date = _as_date(today)
    today_iso = today_date.isoformat()
    if frame is None:
        frame = hk.hk_universe()
    codes = _frame_codes(frame)
    if not codes:
        raise RuntimeError("港股全市场行情为空，无法同步基本面底座")

    frame_by_code: dict[str, dict[str, Any]] = {}
    for _, row in frame.iterrows():
        code = str(row.get("code") or "").strip().zfill(5)
        if code:
            frame_by_code[code] = {
                "name": str(row.get("name") or "").strip(),
                "price": f10._num(row.get("price")),
                "volume": f10._num(row.get("volume")),
                "amount": f10._num(row.get("amount")),
                "trade_date": str(row.get("trade_date") or "").strip()[:10],
            }
    if trade_date is None:
        tick_dates = sorted(
            {info["trade_date"] for info in frame_by_code.values() if info["trade_date"]}
        )
        trade_iso = tick_dates[-1] if tick_dates else today_iso
    else:
        trade_iso = _as_date(trade_date).isoformat()

    # 元数据是分组与标记的基础：缺失的代码先补元数据
    existing_meta = {row.code: row for row in db.scalars(select(HKSecurityMeta)).all()}
    missing_meta = [code for code in codes if code not in existing_meta]
    if missing_meta:
        names = {
            code: frame_by_code.get(code, {}).get("name", "") for code in missing_meta
        }
        sync_hk_meta(db, codes=missing_meta, names=names, workers=workers)
        existing_meta = {row.code: row for row in db.scalars(select(HKSecurityMeta)).all()}

    indicators = f10.fetch_indicators(codes, today=today_iso, workers=workers)
    report_lists = f10.fetch_report_lists(codes, workers=max(workers, 8))
    fx_rate, fx_date = cny_hkd_rate()

    existing_balances = {
        (row.code, row.report_date): row
        for row in db.scalars(select(HKBalanceSnapshot)).all()
    }
    targets: dict[str, dict[str, str]] = {}
    for code in codes:
        indicator = indicators.get(code)
        if indicator is None:
            continue
        if code not in report_lists:
            # 报告列表单只请求失败：这轮不覆盖它的资产负债表，保留旧快照
            continue
        report_list = report_lists.get(code) or []
        latest_dt = str(indicator.get("report_date") or "")[:10]
        if not latest_dt:
            continue
        latest_type = str(indicator.get("report_type") or "")
        if not latest_type:
            latest_type = next(
                (
                    str(item.get("report_type") or "")
                    for item in report_list
                    if item.get("report_date") == latest_dt
                ),
                "",
            )
        plan = {latest_dt: latest_type}
        annual_dates = sorted(
            str(item.get("report_date") or "")
            for item in report_list
            if str(item.get("report_type") or "") == "年报"
            and str(item.get("report_date") or "") <= latest_dt
        )
        if annual_dates:
            annual_dt = annual_dates[-1]
            if annual_dt != latest_dt:
                plan[annual_dt] = "年报"
        targets[code] = plan

    date_groups: dict[str, list[str]] = {}
    reused_pairs = 0
    for code, plan in targets.items():
        for report_date in plan:
            existing = existing_balances.get((code, report_date))
            payload = existing.payload if existing is not None else None
            raw_items = payload.get("items") if isinstance(payload, dict) else None
            if not refresh and isinstance(raw_items, dict):
                reused_pairs += 1
                continue
            date_groups.setdefault(report_date, []).append(code)

    balance_fetch_failures: list[dict[str, Any]] = []
    fetched_balances = (
        f10.fetch_balances(
            date_groups, workers=workers, failures=balance_fetch_failures
        )
        if date_groups
        else {}
    )
    failure_reasons: dict[tuple[str, str], str] = {}
    for item in balance_fetch_failures:
        if not isinstance(item, dict):
            continue
        failure_date = str(item.get("report_date") or "")
        failure_reason = str(item.get("reason") or "未取到该期资产负债表")
        for failure_code in item.get("codes") or []:
            failure_reasons.setdefault(
                (str(failure_code), failure_date), failure_reason
            )

    balance_rows: list[dict[str, Any]] = []
    balance_failed = 0
    balance_failures: list[dict[str, Any]] = []
    failed_codes: set[str] = set()
    for code, plan in targets.items():
        report_list = report_lists.get(code) or []
        for report_date, report_type in plan.items():
            existing = existing_balances.get((code, report_date))
            payload = existing.payload if existing is not None else None
            stored_items = payload.get("items") if isinstance(payload, dict) else None
            raw_items = None
            if not refresh and isinstance(stored_items, dict):
                raw_items = stored_items
            else:
                raw_items = (fetched_balances.get(code) or {}).get(report_date)
            if not isinstance(raw_items, dict):
                balance_failed += 1
                failed_codes.add(code)
                balance_failures.append(
                    {
                        "code": code,
                        "report_date": report_date,
                        "reason": failure_reasons.get((code, report_date))
                        or "未取到该期资产负债表",
                    }
                )
                continue
            balance_rows.append(
                build_balance_snapshot(
                    code,
                    report_date,
                    report_type,
                    raw_items,
                    report_list,
                    fx_rate,
                    fx_date,
                )
            )

    _upsert_rows(
        db,
        HKBalanceSnapshot,
        balance_rows,
        ["code", "report_date"],
    )
    keep_by_code: dict[str, set[str]] = {}
    for row in balance_rows:
        keep_by_code.setdefault(row["code"], set()).add(row["report_date"])
    for code, keep_dates in keep_by_code.items():
        # 有报告期没取到就保留旧快照，避免半成品把上一版最新期删掉
        if code in failed_codes:
            continue
        db.execute(
            delete(HKBalanceSnapshot).where(
                HKBalanceSnapshot.code == code,
                HKBalanceSnapshot.report_date.notin_(sorted(keep_dates)),
            )
        )
    db.commit()
    # Core upsert / delete 后必须让身份映射过期，否则同会话会读到旧的余额快照
    db.expire_all()

    latest_balance = _latest_balance_map(db)
    local_points = _local_amount_points(db, trade_iso)
    need_tencent: list[str] = []
    ready_local: dict[str, list[tuple[str, float]]] = {}
    for code in codes:
        current_amount = frame_by_code.get(code, {}).get("amount")
        ready = _ready_local_points(local_points.get(code, []), trade_iso, current_amount)
        if ready is not None:
            ready_local[code] = ready
        else:
            need_tencent.append(code)
    tencent_points = _fetch_tencent_points(need_tencent, workers=5)

    market_rows: list[dict[str, Any]] = []
    meta_updates: list[dict[str, Any]] = []
    for code in codes:
        info = frame_by_code.get(code, {})
        indicator = indicators.get(code)
        balance = latest_balance.get(code)
        if code in ready_local:
            adt = adt20_from_points(ready_local[code], "local")
        else:
            adt = adt20_from_points(tencent_points.get(code) or [], "tencent")
        row = build_market_snapshot(
            code,
            trade_iso,
            info.get("price"),
            info.get("volume"),
            info.get("amount"),
            indicator,
            balance,
            adt,
            as_of_date=today_iso,
        )
        market_rows.append(row)

        old_meta = existing_meta.get(code)
        meta_name = info.get("name") or (str(old_meta.name) if old_meta else "")
        industry = str(old_meta.industry_l1) if old_meta else ""
        main_business = str(old_meta.main_business) if old_meta else ""
        has_deposits = bool((balance or {}).get("has_deposits", False))
        sector_group, sector_source = _classify_with_code(
            code, industry, meta_name, main_business, has_deposits
        )
        flags = [
            flag
            for flag in (
                "no_indicator",
                "market_cap_mismatch",
                "no_balance",
                "missing_currency",
                "stale_report",
            )
            if flag in (row.get("quality_flags") or [])
        ]
        shares = (indicator or {}).get("issued_shares")
        meta_updates.append(
            {
                "code": code,
                "name": meta_name
                or (str(old_meta.name) if old_meta else ""),
                "security_type": str(old_meta.security_type) if old_meta else "",
                "board": str(old_meta.board) if old_meta else "",
                "listing_date": str(old_meta.listing_date) if old_meta else "",
                "connect": bool(old_meta.connect) if old_meta else False,
                "industry_l1": industry,
                "auditor": str(old_meta.auditor) if old_meta else "",
                "main_business": main_business,
                "fiscal_year_end": str(old_meta.fiscal_year_end) if old_meta else "",
                "sector_group": sector_group,
                "sector_group_source": sector_source,
                "shares_issued": shares
                if shares is not None
                else (old_meta.shares_issued if old_meta else None),
                "shares_asof": trade_iso
                if shares is not None
                else (str(old_meta.shares_asof) if old_meta else ""),
                "data_flags": flags,
                "source": str(old_meta.source) if old_meta else SOURCE_EASTMONEY,
            }
        )

    _upsert_rows(db, HKMarketSnapshot, market_rows, ["code", "trade_date"])
    keep_dates = [
        str(day)
        for day in db.scalars(
            select(HKMarketSnapshot.trade_date)
            .distinct()
            .order_by(HKMarketSnapshot.trade_date.desc())
            .limit(MARKET_ROW_DAYS)
        ).all()
    ]
    if len(keep_dates) >= MARKET_ROW_DAYS:
        cutoff = min(keep_dates)
        db.execute(
            delete(HKMarketSnapshot).where(HKMarketSnapshot.trade_date < cutoff)
        )
    _upsert_rows(db, HKSecurityMeta, meta_updates, ["code"])
    db.commit()
    db.expire_all()

    stats: dict[str, Any] = {
        "universe": len(codes),
        "trade_date": trade_iso,
        "indicators": len(indicators),
        "report_lists": len(report_lists),
        "balance_targets": len(targets),
        "balance_rows": len(balance_rows),
        "balance_reused": reused_pairs,
        "balance_fetched": len(date_groups),
        "balance_failed": balance_failed,
        "balance_failures": balance_failures,
        "market_rows": len(market_rows),
        "tencent_lookups": len(need_tencent),
        "fx_rate": fx_rate,
        "fx_date": fx_date,
    }
    if refresh_panel:
        from stock_agent import screener

        panel_fundamentals = screener._sync_hk_fundamentals(codes, force=True)
        stats["panel_fundamentals"] = len(panel_fundamentals)
    return stats


def bootstrap_hk_fundamentals(
    db: Session,
    *,
    today: date | str | None = None,
    workers: int = 4,
    limit: int = 0,
) -> dict[str, Any]:
    """一次性建库：元数据全量 + 最新期/最近年报 + 当日行情快照。"""
    frame = hk.hk_universe()
    if limit > 0:
        codes = _frame_codes(frame)[:limit]
        frame = frame[frame["code"].astype(str).str.zfill(5).isin(codes)].copy()
    codes = _frame_codes(frame)
    if not codes:
        raise RuntimeError("港股全市场行情为空，无法 bootstrap")
    names = {
        str(row["code"]).strip().zfill(5): str(row.get("name") or "").strip()
        for _, row in frame.iterrows()
    }
    meta_stats = sync_hk_meta(db, codes=codes, names=names, workers=workers)
    fundamentals_stats = sync_hk_fundamentals(
        db,
        frame=frame,
        today=today,
        refresh=True,
        workers=workers,
    )
    return {"meta": meta_stats, "fundamentals": fundamentals_stats}


# ---------------------------------------------------------------- 调度入口（B1e 接线）


def run_hk_meta_sync_job() -> dict[str, object]:
    """给调度器用：定时刷新证券/公司元数据；异常不外抛，保留旧数据。"""
    db = None
    try:
        init_db()
        db = SessionLocal()
        return sync_hk_meta(db)
    except Exception:  # noqa: BLE001 - 定时任务不该把调度器带崩
        logger.warning("港股元数据同步失败", exc_info=True)
        return {"error": "同步失败"}
    finally:
        if db is not None:
            db.close()


def run_hk_fundamentals_sync_job() -> dict[str, object]:
    """给调度器用：每日收盘后同步财报底座、行情快照与面板基本面；失败保留旧值。"""
    db = None
    try:
        init_db()
        db = SessionLocal()
        return sync_hk_fundamentals(db, refresh_panel=True)
    except Exception:  # noqa: BLE001 - 定时任务不该把调度器带崩
        logger.warning("港股财报底座同步失败", exc_info=True)
        return {"error": "同步失败"}
    finally:
        if db is not None:
            db.close()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="港股烟蒂股数据底座（B1）")
    sub = parser.add_subparsers(dest="command", required=True)
    boot = sub.add_parser("bootstrap", help="一次性建库：元数据 + 财报快照 + 行情快照")
    boot.add_argument("--limit", type=int, default=0, help="只处理前 N 只（调试用）")
    boot.add_argument("--workers", type=int, default=4)
    args = parser.parse_args(argv)
    if args.command == "bootstrap":
        init_db()
        db = SessionLocal()
        try:
            stats = bootstrap_hk_fundamentals(
                db, workers=args.workers, limit=args.limit
            )
            logging.basicConfig(level=logging.INFO)
            print(stats)
        finally:
            db.close()


if __name__ == "__main__":
    main()
