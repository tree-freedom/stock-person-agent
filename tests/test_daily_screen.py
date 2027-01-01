"""每日规则筛（L1，0 模型）的回归：规则边界、标注与不补 0、落表去重、页面接口。

覆盖任务要求里点名的边界：
- PE=15、股息率=4%、pb=1 不命中（严格不等号）；PE<=0 的亏损股不进条件一；
- 缺股息率按缺数据处理（不命中、快照是 None 不是 0）；
- 持续回购按清单定义（实施中/完成实施且已回购金额>0、方案去重取最新公告、
  近 12 个月有已实施、且近 24 个月 >=2 个或当前仍实施中）；
- ST/退市、停牌/无有效价格、上市不满一年排除；上市日期取不到时暂不排除并注明；
- 港股破净兼看 pb_self、港股烟蒂 4 套预置、港股股息率覆盖标注；
- 已在自选/已持仓/金融只标注不排除；
- 重复跑同一天不产生重复行；接口默认 20 条、可展开全部。
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import web
from stock_agent.daily_screen import (
    buyback_stats,
    compute_market_screen,
    list_hits,
    overview,
    run_daily_screen,
)
from stock_agent.database import (
    Base,
    DailyScreenHit,
    PositionSnapshot,
    Security,
    Watchlist,
    get_db,
)

TODAY = date(2027, 1, 1)


def _factory() -> sessionmaker:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _a_panel() -> pd.DataFrame:
    rows = [
        # 红利条件一 + 条件二（持续回购：实施中 + 24 个月内有第二个已实施方案）
        {
            "code": "000001",
            "name": "红利回购票",
            "industry": "食品饮料",
            "price": 20.0,
            "amount": 2e8,
            "pe_ttm": 10.0,
            "pb": 1.5,
            "pe_percentile_3y": 50.0,
            "dividend_yield_pct": 4.5,
            "market_cap": 1e9,
        },
        # PE=15 边界：不命中红利条件一
        {
            "code": "000002",
            "name": "PE十五",
            "industry": "制造业",
            "price": 10.0,
            "amount": 1e7,
            "pe_ttm": 15.0,
            "pb": 1.5,
            "pe_percentile_3y": 50.0,
            "dividend_yield_pct": 6.0,
            "market_cap": 2e9,
        },
        # 股息率=4% 边界：不命中红利条件一
        {
            "code": "000003",
            "name": "股息四",
            "industry": "制造业",
            "price": 10.0,
            "amount": 1e7,
            "pe_ttm": 10.0,
            "pb": 1.5,
            "pe_percentile_3y": 50.0,
            "dividend_yield_pct": 4.0,
            "market_cap": 2e9,
        },
        # pb=1 边界：不命中破净
        {
            "code": "000004",
            "name": "PB一",
            "industry": "制造业",
            "price": 10.0,
            "amount": 1e7,
            "pe_ttm": 20.0,
            "pb": 1.0,
            "pe_percentile_3y": 50.0,
            "dividend_yield_pct": 0.0,
            "market_cap": 2e9,
        },
        # 缺股息率：不命中红利，破净 + 低估值命中，快照股息率应为 None（不是 0）
        {
            "code": "000005",
            "name": "缺股息率",
            "industry": "制造业",
            "price": 10.0,
            "amount": 1e7,
            "pe_ttm": 10.0,
            "pb": 0.8,
            "pe_percentile_3y": 10.0,
            "dividend_yield_pct": float("nan"),
            "market_cap": 3e9,
        },
        # ST：排除
        {
            "code": "000006",
            "name": "ST退市票",
            "industry": "综合",
            "price": 5.0,
            "amount": 1e7,
            "pe_ttm": 8.0,
            "pb": 0.5,
            "pe_percentile_3y": 5.0,
            "dividend_yield_pct": 6.0,
            "market_cap": 1e9,
        },
        # 无价：排除
        {
            "code": "000007",
            "name": "停牌票",
            "industry": "综合",
            "price": 0.0,
            "amount": 0.0,
            "pe_ttm": 8.0,
            "pb": 0.5,
            "pe_percentile_3y": 5.0,
            "dividend_yield_pct": 6.0,
            "market_cap": 1e9,
        },
        # 成交额为 0：排除
        {
            "code": "000008",
            "name": "无成交票",
            "industry": "综合",
            "price": 5.0,
            "amount": 0.0,
            "pe_ttm": 8.0,
            "pb": 0.5,
            "pe_percentile_3y": 5.0,
            "dividend_yield_pct": 6.0,
            "market_cap": 1e9,
        },
        # 上市不满一年：有上市日期时排除；取不到时暂不排除
        {
            "code": "000009",
            "name": "新股",
            "industry": "综合",
            "price": 5.0,
            "amount": 1e7,
            "pe_ttm": 8.0,
            "pb": 0.5,
            "pe_percentile_3y": 5.0,
            "dividend_yield_pct": 6.0,
            "market_cap": 1e9,
        },
        # 破净 + 金融（只标注不排除）
        {
            "code": "000010",
            "name": "某银行",
            "industry": "银行",
            "price": 5.0,
            "amount": 2e7,
            "pe_ttm": 30.0,
            "pb": 0.6,
            "pe_percentile_3y": 50.0,
            "dividend_yield_pct": 1.0,
            "market_cap": 5e9,
        },
        # 低估值边界：PE 分位=30 命中
        {
            "code": "000011",
            "name": "分位三十",
            "industry": "制造业",
            "price": 10.0,
            "amount": 1e7,
            "pe_ttm": 12.0,
            "pb": 1.2,
            "pe_percentile_3y": 30.0,
            "dividend_yield_pct": 1.0,
            "market_cap": 2e9,
        },
        # 低估值 PE 分位=31 不命中
        {
            "code": "000012",
            "name": "分位三一",
            "industry": "制造业",
            "price": 10.0,
            "amount": 1e7,
            "pe_ttm": 12.0,
            "pb": 1.2,
            "pe_percentile_3y": 31.0,
            "dividend_yield_pct": 1.0,
            "market_cap": 2e9,
        },
        # 条件二：亏损股 PE=-5 也能命中（条件二不排除亏损股）
        {
            "code": "000013",
            "name": "亏损回购票",
            "industry": "制造业",
            "price": 10.0,
            "amount": 1e7,
            "pe_ttm": -5.0,
            "pb": 1.2,
            "pe_percentile_3y": float("nan"),
            "dividend_yield_pct": 3.0,
            "market_cap": 1e9,
        },
        # 条件二：合计回报率=5% 边界，不命中
        {
            "code": "000014",
            "name": "合计五",
            "industry": "制造业",
            "price": 10.0,
            "amount": 1e7,
            "pe_ttm": 20.0,
            "pb": 1.2,
            "pe_percentile_3y": 50.0,
            "dividend_yield_pct": 4.0,
            "market_cap": 1e9,
        },
        # 条件二：只有近 12 个月一个完成实施，不满足持续回购（不命中）
        {
            "code": "000015",
            "name": "单次回购",
            "industry": "制造业",
            "price": 10.0,
            "amount": 1e7,
            "pe_ttm": 20.0,
            "pb": 1.2,
            "pe_percentile_3y": 50.0,
            "dividend_yield_pct": 3.0,
            "market_cap": 1e9,
        },
        # 条件一 + 条件二：同一方案多条进展，去重后取最新（完成实施）
        {
            "code": "000016",
            "name": "方案去重",
            "industry": "制造业",
            "price": 10.0,
            "amount": 1e7,
            "pe_ttm": 10.0,
            "pb": 1.5,
            "pe_percentile_3y": 50.0,
            "dividend_yield_pct": 4.5,
            "market_cap": 1e9,
        },
        # 只有预案 / 停止实施：不满足持续回购
        {
            "code": "000017",
            "name": "只有预案",
            "industry": "制造业",
            "price": 10.0,
            "amount": 1e7,
            "pe_ttm": 20.0,
            "pb": 1.5,
            "pe_percentile_3y": 50.0,
            "dividend_yield_pct": 4.5,
            "market_cap": 1e9,
        },
    ]
    return pd.DataFrame(rows)


def _listing_dates() -> dict[str, date]:
    dates = {f"{i:06d}": date(2020, 1, 1) for i in range(1, 18)}
    dates["000009"] = date(2026, 6, 1)
    return dates


def _plans() -> pd.DataFrame:
    def plan(
        code: str,
        progress: str,
        amount: float,
        start: str,
        latest: str,
        low: float = 10000000.0,
        high: float = 20000000.0,
    ) -> dict:
        return {
            "股票代码": code,
            "实施进度": progress,
            "已回购金额": amount,
            "回购起始时间": start,
            "最新公告日期": latest,
            "计划回购金额区间-下限": low,
            "计划回购金额区间-上限": high,
            "计划回购数量区间-下限": 100.0,
            "计划回购数量区间-上限": 200.0,
        }

    rows = [
        plan("000001", "实施中", 10000000.0, "2026-06-01", "2026-12-01"),
        plan("000001", "完成实施", 20000000.0, "2025-06-01", "2025-12-01"),
        plan("000013", "实施中", 30000000.0, "2026-08-01", "2026-12-01"),
        plan("000014", "实施中", 10000000.0, "2026-06-01", "2026-12-01"),
        plan("000015", "完成实施", 30000000.0, "2026-05-01", "2026-12-01"),
        # 同一个方案：先预案（金额 0），后完成实施（金额 1e7），按最新公告去重
        plan("000016", "董事会预案", 0.0, "2026-03-01", "2026-01-01"),
        plan("000016", "完成实施", 10000000.0, "2026-03-01", "2026-06-01"),
        plan("000016", "完成实施", 50000000.0, "2025-06-01", "2025-12-01"),
        plan("000017", "董事会预案", 100000000.0, "2026-04-01", "2026-04-10"),
        plan("000017", "停止实施", 100000000.0, "2026-02-01", "2026-05-01"),
    ]
    return pd.DataFrame(rows)


def _hk_panel() -> pd.DataFrame:
    return pd.DataFrame(
        [
            # 红利条件一（港股缺回购，快照 buyback 留空）+ 低估值
            {
                "code": "00700",
                "name": "腾讯控股",
                "industry": "资讯科技业",
                "sector_group": "其他",
                "board": "主板",
                "price": 300.0,
                "amount": 1e10,
                "pe_ttm": 10.0,
                "pb": 1.5,
                "pb_self": 1.4,
                "pe_percentile_3y": 20.0,
                "dividend_yield_pct": 5.0,
                "market_cap": 3e12,
                "listing_years": 10.0,
                "mc_to_ncav": 2.0,
                "adj_ncav_to_mc": 0.5,
                "net_cash_strict": -10.0,
                "net_cash_strict_to_mc": 0.5,
                "adt20": 5e6,
                "stale_days": 100.0,
                "market_cap_check": "ok",
            },
            # 港股破净只看 pb_self < 1（pb 不低）；金融标注
            {
                "code": "00939",
                "name": "建设银行",
                "industry": "金融业",
                "sector_group": "金融",
                "board": "主板",
                "price": 5.0,
                "amount": 1e9,
                "pe_ttm": 5.0,
                "pb": 1.2,
                "pb_self": 0.8,
                "pe_percentile_3y": 60.0,
                "dividend_yield_pct": 7.0,
                "market_cap": 1e12,
                "listing_years": 20.0,
                "mc_to_ncav": 2.0,
                "adj_ncav_to_mc": 0.5,
                "net_cash_strict": -10.0,
                "net_cash_strict_to_mc": 0.5,
                "adt20": 5e6,
                "stale_days": 100.0,
                "market_cap_check": "ok",
            },
            # 港股烟蒂：命中「净现金>市值」预置
            {
                "code": "00001",
                "name": "净现金股",
                "industry": "工业",
                "sector_group": "其他",
                "board": "GEM",
                "price": 2.0,
                "amount": 1e7,
                "pe_ttm": 50.0,
                "pb": 2.0,
                "pb_self": 0.8,
                "pe_percentile_3y": 80.0,
                "dividend_yield_pct": 1.0,
                "market_cap": 5e8,
                "listing_years": 2.0,
                "mc_to_ncav": 2.0,
                "adj_ncav_to_mc": 0.5,
                "net_cash_strict": 6e8,
                "net_cash_strict_to_mc": 1.2,
                "adt20": 1e5,
                "stale_days": 100.0,
                "market_cap_check": "ok",
            },
            # 港股烟蒂：命中「宽口径深价值」预置
            {
                "code": "00002",
                "name": "宽价值股",
                "industry": "工业",
                "sector_group": "其他",
                "board": "主板",
                "price": 2.0,
                "amount": 1e7,
                "pe_ttm": 50.0,
                "pb": 2.0,
                "pb_self": 0.4,
                "pe_percentile_3y": 80.0,
                "dividend_yield_pct": 5.0,
                "market_cap": 2e9,
                "listing_years": 5.0,
                "mc_to_ncav": 2.0,
                "adj_ncav_to_mc": 0.5,
                "net_cash_strict": 1e8,
                "net_cash_strict_to_mc": 0.05,
                "adt20": 3e6,
                "stale_days": 100.0,
                "market_cap_check": "ok",
            },
            # 港股烟蒂：命中「严格净净资产」预置
            {
                "code": "00003",
                "name": "严格净净",
                "industry": "工业",
                "sector_group": "其他",
                "board": "主板",
                "price": 2.0,
                "amount": 1e7,
                "pe_ttm": 50.0,
                "pb": 2.0,
                "pb_self": 0.8,
                "pe_percentile_3y": 80.0,
                "dividend_yield_pct": 1.0,
                "market_cap": 2e8,
                "listing_years": 5.0,
                "mc_to_ncav": 0.5,
                "adj_ncav_to_mc": 1.2,
                "net_cash_strict": -10.0,
                "net_cash_strict_to_mc": 0.5,
                "adt20": 2e6,
                "stale_days": 100.0,
                "market_cap_check": "ok",
            },
            # 港股烟蒂：命中「风险观察」预置
            {
                "code": "00004",
                "name": "风险观察股",
                "industry": "工业",
                "sector_group": "其他",
                "board": "主板",
                "price": 2.0,
                "amount": 1e7,
                "pe_ttm": 50.0,
                "pb": 2.0,
                "pb_self": 0.8,
                "pe_percentile_3y": 80.0,
                "dividend_yield_pct": 1.0,
                "market_cap": 2e8,
                "listing_years": 5.0,
                "mc_to_ncav": 0.5,
                "adj_ncav_to_mc": 0.8,
                "net_cash_strict": -10.0,
                "net_cash_strict_to_mc": 0.5,
                "adt20": 2e6,
                "stale_days": 100.0,
                "market_cap_check": "ok",
            },
            # 缺股息率：不进红利（不是 0）；破净命中时快照股息率是 None
            {
                "code": "00005",
                "name": "缺股息港股",
                "industry": "工业",
                "sector_group": "其他",
                "board": "主板",
                "price": 2.0,
                "amount": 1e7,
                "pe_ttm": 8.0,
                "pb": 0.6,
                "pb_self": 0.7,
                "pe_percentile_3y": 80.0,
                "dividend_yield_pct": float("nan"),
                "market_cap": 1e9,
                "listing_years": 5.0,
                "mc_to_ncav": 2.0,
                "adj_ncav_to_mc": 0.5,
                "net_cash_strict": -10.0,
                "net_cash_strict_to_mc": 0.5,
                "adt20": 1e5,
                "stale_days": 100.0,
                "market_cap_check": "ok",
            },
            # 上市不满一年：排除
            {
                "code": "00006",
                "name": "港股新股",
                "industry": "工业",
                "sector_group": "其他",
                "board": "主板",
                "price": 2.0,
                "amount": 1e7,
                "pe_ttm": 8.0,
                "pb": 0.6,
                "pb_self": 0.6,
                "pe_percentile_3y": 10.0,
                "dividend_yield_pct": 6.0,
                "market_cap": 1e9,
                "listing_years": 0.5,
                "mc_to_ncav": 2.0,
                "adj_ncav_to_mc": 0.5,
                "net_cash_strict": -10.0,
                "net_cash_strict_to_mc": 0.5,
                "adt20": 1e5,
                "stale_days": 100.0,
                "market_cap_check": "ok",
            },
        ]
    )


def _compute(panel: pd.DataFrame, market: str = "A", **kwargs):
    params = {
        "today": TODAY,
        "listing_dates": _listing_dates(),
        "repurchase_frame": _plans() if market == "A" else None,
    }
    params.update(kwargs)
    return compute_market_screen(panel, market, **params)


def test_a_rule_boundaries_and_exclusions():
    hits, notes = _compute(_a_panel(), "A")
    dividend = [row["code"] for row in hits["dividend"]]
    # PE=15 / 股息率=4% / PE<=0 / 缺股息率 / ST / 停牌 / 无成交 / 新股 都不进
    assert "000002" not in dividend
    assert "000003" not in dividend
    assert "000005" not in dividend
    assert "000006" not in dividend
    assert "000007" not in dividend
    assert "000008" not in dividend
    assert "000009" not in dividend
    assert dividend[:3] == ["000001", "000016", "000010"] or set(dividend) >= {
        "000001",
        "000016",
    }
    # 排序：股息率从高到低
    yields = [row["snapshot"]["dividend_yield_pct"] for row in hits["dividend"]]
    assert yields == sorted(yields, reverse=True)

    undervalued = [row["code"] for row in hits["undervalued"]]
    assert "000004" not in undervalued  # pb=1 不命中
    assert "000005" in undervalued and "000010" in undervalued
    assert "000009" not in undervalued  # 新股排除
    financial = next(row for row in hits["undervalued"] if row["code"] == "000010")
    assert "金融" in financial["notes"]
    # 缺股息率：快照里是 None（不是 0）
    missing_row = next(row for row in hits["undervalued"] if row["code"] == "000005")
    assert missing_row["snapshot"]["dividend_yield_pct"] is None
    assert missing_row["snapshot"]["dividend_yield_pct"] != 0

    low = [row["code"] for row in hits["low_valuation"]]
    assert "000011" in low  # PE 分位=30 命中
    assert "000012" not in low  # 31 不命中
    assert "000013" not in low  # 亏损股没有分位


def test_dividend_buyback_rules():
    hits, _notes = _compute(_a_panel(), "A")
    codes = [row["code"] for row in hits["dividend_buyback"]]
    assert "000001" in codes
    assert "000013" in codes  # 亏损股也能命中条件二
    assert "000016" in codes  # 同一方案多条进展去重取最新
    assert "000014" not in codes  # 合计回报率=5% 边界不命中
    assert "000015" not in codes  # 只有近 12 个月一个完成实施，不满足持续回购
    assert "000017" not in codes  # 只有预案/停止实施
    assert "000002" not in codes

    by_code = {row["code"]: row for row in hits["dividend_buyback"]}
    assert by_code["000001"]["snapshot"]["buyback_yield_pct"] == pytest.approx(1.0)
    assert by_code["000001"]["snapshot"]["total_yield_pct"] == pytest.approx(5.5)
    assert "持续回购" in by_code["000001"]["notes"]
    # 排序：合计回报率从高到低
    totals = [row["snapshot"]["total_yield_pct"] for row in hits["dividend_buyback"]]
    assert totals == sorted(totals, reverse=True)


def test_plan_dedupe_keeps_latest_progress_and_stops_are_excluded():
    plan_frame = _plans()
    stats = buyback_stats(plan_frame, _a_panel(), TODAY)
    # 000016：同一方案先预案后完成实施，按最新公告取 1e7（不是 0，也不是停/预案）
    assert stats["000016"]["plans_12m"] == 1
    assert stats["000016"]["yield_pct"] == pytest.approx(1.0)
    assert stats["000016"]["sustained"] is True
    # 000017：预案 + 停止实施，没有已实施
    assert stats["000017"]["plans_12m"] == 0
    assert stats["000017"]["sustained"] is False
    assert stats["000017"]["yield_pct"] == pytest.approx(0.0)


def test_listing_dates_unavailable_does_not_exclude_but_notes():
    hits, notes = _compute(_a_panel(), "A", listing_dates=None)
    assert "000009" in [row["code"] for row in hits["dividend"]]
    assert any("上市日期未取到" in note for note in notes)
    # 部分交易所缺失时注明哪几家
    hits2, notes2 = _compute(
        _a_panel(), "A", listing_dates=_listing_dates(), listing_sources_missing=("北交所",)
    )
    assert "000009" not in [row["code"] for row in hits2["dividend"]]
    assert any("北交所" in note for note in notes2)


def test_hk_rules_and_pb_self_and_cigar_presets():
    hits, notes = _compute(_hk_panel(), "HK")
    dividend = {row["code"]: row for row in hits["dividend"]}
    assert "00700" in dividend and "00939" in dividend
    assert "00005" not in dividend  # 缺股息率不命中（按缺数据，不是 0）
    assert "00006" not in dividend  # 港股新股排除
    assert dividend["00700"]["snapshot"]["dividend_yield_pct"] == pytest.approx(5.0)
    assert "金融" in dividend["00939"]["notes"]
    # 港股条件二不覆盖：没有该规则命中，页面说明由静态注记给出
    assert hits["dividend_buyback"] == []
    # 港股股息率覆盖标注（动态计算，来自真实面板）
    assert any("有股息率数据" in note and "不是 0" in note for note in notes)

    undervalued = {row["code"]: row for row in hits["undervalued"]}
    assert "00939" in undervalued  # pb=1.2 但 pb_self=0.8 -> 港股兼看
    assert "自算PB<1" in undervalued["00939"]["notes"]
    assert "00005" in undervalued
    assert undervalued["00005"]["snapshot"]["dividend_yield_pct"] is None

    low = {row["code"] for row in hits["low_valuation"]}
    assert "00700" in low

    cigar = {row["code"]: row for row in hits["hk_cigar"]}
    assert set(cigar) == {"00001", "00002", "00003", "00004"}
    assert "命中：净现金>市值" in cigar["00001"]["notes"]
    assert "命中：宽口径深价值" in cigar["00002"]["notes"]
    assert "命中：严格净净资产" in cigar["00003"]["notes"]
    assert "命中：风险观察" in cigar["00004"]["notes"]


def test_run_daily_screen_writes_and_replaces_and_lists():
    factory = _factory()
    with factory() as session:
        first = run_daily_screen(
            session,
            market="A",
            panel=_a_panel(),
            scan_date="2027-01-01",
            today=TODAY,
            listing_dates=_listing_dates(),
            repurchase_frame=_plans(),
        )
        assert first["counts"]["dividend"] >= 2
        assert first["counts"]["dividend_buyback"] >= 2
        assert first["counts"]["undervalued"] >= 2
        assert first["counts"]["low_valuation"] >= 2
        count_first = session.scalar(select(func.count()).select_from(DailyScreenHit))
        second = run_daily_screen(
            session,
            market="A",
            panel=_a_panel(),
            scan_date="2027-01-01",
            today=TODAY,
            listing_dates=_listing_dates(),
            repurchase_frame=_plans(),
        )
        assert second["counts"] == first["counts"]
        assert session.scalar(select(func.count()).select_from(DailyScreenHit)) == count_first

        # 已自选 / 已持仓只标注不排除
        security = Security(
            market="A", code="000010", symbol="000010.SZ", name="某银行", industry="银行"
        )
        session.add(security)
        session.flush()
        session.add(Watchlist(security_id=security.id))
        session.add(
            PositionSnapshot(
                market="A", code="000010", name="某银行", shares=100.0, as_of="2026-12-31"
            )
        )
        session.commit()

        page = list_hits(session, rule="undervalued", market="A", limit=20)
        assert page["scan_date"] == "2027-01-01"
        assert page["total"] == first["counts"]["undervalued"]
        row = next(item for item in page["items"] if item["code"] == "000010")
        assert "金融" in row["notes"]
        assert "已在自选" in row["notes"]
        assert "已持仓" in row["notes"]

        # 默认前 20、展开全部能拿到全部
        full = list_hits(session, rule="dividend", market="A", limit=2000)
        assert full["total"] == first["counts"]["dividend"]
        assert len(full["items"]) == full["total"]
        missing = next(item for item in page["items"] if item["code"] == "000005")
        assert missing["snapshot"]["dividend_yield_pct"] is None

        # 不覆盖市场给说明
        hk_cond2 = list_hits(session, rule="dividend_buyback", market="HK")
        assert hk_cond2["available"] is False
        assert any("暂不覆盖港股" in note for note in hk_cond2["notes"])
        overview_data = overview(session)
        assert overview_data["scan_date"] == "2027-01-01"
        assert overview_data["counts"]["dividend"]["A"] == first["counts"]["dividend"]
        assert overview_data["counts"]["dividend_buyback"]["HK"] == 0


@pytest.fixture()
def client(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'daily_screen.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    def override_db():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    previous = web.app.dependency_overrides.get(get_db)
    web.app.dependency_overrides[get_db] = override_db
    from dataclasses import replace

    from stock_agent.config import Settings

    previous_settings = web.settings
    web.settings = replace(Settings(), auth_enabled=False)
    try:
        yield TestClient(web.app), factory
    finally:
        web.settings = previous_settings
        if previous is None:
            web.app.dependency_overrides.pop(get_db, None)
        else:
            web.app.dependency_overrides[get_db] = previous


def test_daily_screen_api_default_and_expand(client):
    http, factory = client
    with factory() as session:
        run_daily_screen(
            session,
            market="A",
            panel=_a_panel(),
            scan_date="2027-01-01",
            today=TODAY,
            listing_dates=_listing_dates(),
            repurchase_frame=_plans(),
        )
        total = session.scalar(select(func.count()).select_from(DailyScreenHit)) or 0
    overview_resp = http.get("/api/daily-screen/overview")
    assert overview_resp.status_code == 200
    body = overview_resp.json()
    assert body["scan_date"] == "2027-01-01"
    assert [item["key"] for item in body["rules"]] == [
        "dividend",
        "dividend_buyback",
        "undervalued",
        "low_valuation",
        "hk_cigar",
    ]

    first = http.get("/api/daily-screen?rule=undervalued&market=A")
    assert first.status_code == 200
    payload = first.json()
    assert payload["limit"] == 20
    assert payload["total"] > 0
    assert all("notes" in item and "snapshot" in item for item in payload["items"])

    hk_cond2 = http.get("/api/daily-screen?rule=dividend_buyback&market=HK")
    assert hk_cond2.status_code == 200
    assert hk_cond2.json()["available"] is False
    assert any("暂不覆盖港股" in note for note in hk_cond2.json()["notes"])

    bad = http.get("/api/daily-screen?rule=nope&market=A")
    assert bad.status_code == 400

    dash = http.get("/api/dashboard")
    assert dash.status_code == 200
    daily = dash.json()["daily_screen"]
    assert daily["scan_date"] == "2027-01-01"
    assert daily["counts"]["dividend"]["A"] >= 1
    assert total > 0
