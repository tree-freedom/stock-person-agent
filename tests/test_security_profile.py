"""个股页四块增量信息的测试。

要点：
- 周期表现只认日线 / 月线收盘价，区间不够给 None，不拿短历史冒充长周期；
- 关键统计缺数据给 None，不补 0；A 股股息率只在筛选面板在内存时读；
- 财务趋势年报旧 → 新、去重、港股报告期补年份；本地新鲜缓存直接复用；
- 同行取同市场同行业一级分类、按总市值降序、排除自己、最多 10 只；
- 四个接口源全挂也返回 200 + 空值 / warning，不让个股页挂掉。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import security_profile as sp
from stock_agent.database import (
    Base,
    HKFundamental,
    Security,
    SecurityIndustry,
    SecurityUniverse,
    ValuationMetric,
    get_db,
)
from stock_agent.sources import fundamentals as fundamentals_source
from stock_agent.sources import tencent


def _bars(
    rows: list[tuple[str, float]], high: float | None = None, low: float | None = None
) -> pd.DataFrame:
    closes = [row[1] for row in rows]
    return pd.DataFrame(
        {
            "日期": [row[0] for row in rows],
            "开盘": closes,
            "收盘": closes,
            "最高": [high if high is not None else c for c in closes],
            "最低": [low if low is not None else c for c in closes],
            "成交量": [1.0] * len(rows),
        }
    )


@pytest.fixture()
def factory(tmp_path, monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    maker = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(fundamentals_source, "CACHE_DIR", tmp_path / "fundamentals")
    monkeypatch.setattr(
        fundamentals_source,
        "fetch_financial_detail",
        lambda candidate: {"source": "", "annual": None, "report": None, "warning": ""},
    )
    sp.clear_cache()
    yield maker
    sp.clear_cache()


@pytest.fixture()
def http(factory):
    from fastapi.testclient import TestClient

    from stock_agent import web

    session = factory()
    web.app.dependency_overrides[get_db] = lambda: session
    try:
        yield TestClient(web.app), session
    finally:
        web.app.dependency_overrides.pop(get_db, None)
        session.close()


def _security(session, market: str = "A", code: str = "600519", name: str = "贵州茅台") -> Security:
    row = Security(
        market=market,
        code=code,
        symbol=f"{code}.{'HK' if market == 'HK' else 'SH'}",
        name=name,
        industry="未知",
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def _daily_for_returns() -> pd.DataFrame:
    days = pd.date_range(end="2026-12-15", periods=400, freq="D")
    rows = [(day.strftime("%Y-%m-%d"), 100.0) for day in days]
    rows[-1] = (rows[-1][0], 110.0)
    rows[-2] = (rows[-2][0], 100.0)
    rows[-6] = (rows[-6][0], 50.0)
    rows[-22] = (rows[-22][0], 55.0)
    rows[-64] = (rows[-64][0], 44.0)
    rows[-127] = (rows[-127][0], 22.0)
    rows[-251] = (rows[-251][0], 88.0)
    return _bars(rows)


def _monthly_for_returns() -> pd.DataFrame:
    days = pd.date_range(end="2026-12-15", periods=130, freq="ME")
    rows = [(day.strftime("%Y-%m-%d"), 10.0) for day in days]
    rows[-61] = (rows[-61][0], 8.0)
    rows[-121] = (rows[-121][0], 5.0)
    rows[0] = (rows[0][0], 2.0)
    return _bars(rows)


def _payload(currency: str = "CNY", period: str = "2026三季报") -> dict:
    return {
        "source": "东方财富 F10（akshare）",
        "trading_currency": currency,
        "reporting_currency": currency,
        "stale": False,
        "warnings": [],
        "latest_period": {
            "report_date": "2026-09-30",
            "period": period,
            "revenue": 1.33e11,
            "revenue_yoy_pct": 1.82,
            "net_profit_parent": 6.45e10,
            "net_profit_parent_yoy_pct": -0.25,
            "gross_margin_pct": 89.58,
            "net_margin_pct": 50.94,
            "eps": 51.53,
            "bps": 216.95,
            "roe_pct": 24.47,
            "roic_pct": 23.27,
            "ocf_per_share": 67.24,
            "debt_asset_ratio_pct": 11.9,
            "current_ratio": 7.19,
        },
        "annual": [
            {"report_date": "2025-12-31", "period": "年报", "revenue": 500.0, "roe_pct": 22.0},
            {"report_date": "2024-12-31", "period": "年报", "revenue": 400.0, "roe_pct": 20.0},
            {"report_date": "2024-12-31", "period": "年报", "revenue": 999.0, "roe_pct": 99.0},
            {"report_date": "2023-12-31", "period": "2023年报", "revenue": 300.0, "roe_pct": 18.0},
        ],
    }


def _detail(period: str = "三季报") -> dict:
    """财务明细替身：两期年报视图 + 两期报告期视图，含分组指标与三表。"""
    return {
        "source": "新浪财经 三大报表 + 东方财富 F10 主要指标（akshare）",
        "warning": "",
        "annual": {
            "metrics": [
                {"report_date": "2025-12-31", "period": "年报", "revenue": 500.0, "eps": 2.5},
                {"report_date": "2024-12-31", "period": "年报", "revenue": 400.0, "eps": 2.0},
            ],
            "indicator_groups": [
                {
                    "title": "成长能力",
                    "rows": [
                        {
                            "key": "revenue",
                            "label": "营业总收入",
                            "kind": "money",
                            "values": [500.0, 400.0],
                            "yoy": [25.0, None],
                        },
                        {
                            "key": "eps",
                            "label": "每股收益",
                            "kind": "num2",
                            "values": [2.5, 2.0],
                        },
                    ],
                }
            ],
            "statements": {
                "income": [
                    {
                        "label": "营业总收入",
                        "kind": "money",
                        "values": [500.0, 400.0],
                        "section": False,
                    },
                    {
                        "label": "基本每股收益",
                        "kind": "num2",
                        "values": [2.5, 2.0],
                        "section": False,
                    },
                ],
                "balance": [
                    {"label": "流动资产", "kind": "money", "values": [], "section": True},
                    {
                        "label": "货币资金",
                        "kind": "money",
                        "values": [88.0, 77.0],
                        "section": False,
                    },
                ],
                "cash": [],
            },
        },
        "report": {
            "metrics": [
                {"report_date": "2026-09-30", "period": period, "revenue": 130.0},
                {"report_date": "2026-06-30", "period": "中报", "revenue": 90.0},
            ],
            "indicator_groups": [],
            "statements": {"income": [], "balance": [], "cash": []},
        },
    }


def test_returns_use_daily_for_short_and_monthly_for_long(monkeypatch, factory) -> None:
    calls = {"day": 0, "month": 0}

    def fake_day(symbol: str, days: int = 320):
        calls["day"] += 1
        assert symbol == "sh600519"
        return _daily_for_returns()

    def fake_month(symbol: str, period: str = "week", days: int = 320):
        calls["month"] += 1
        assert symbol == "sh600519" and period == "month"
        return _monthly_for_returns()

    monkeypatch.setattr(tencent, "daily_bars", fake_day)
    monkeypatch.setattr(tencent, "period_bars", fake_month)
    with factory() as session:
        security = _security(session)
        body = sp.security_returns(security)
        again = sp.security_returns(security)
    assert body["as_of"] == "2026-12-15"
    assert body["warning"] == ""
    pcts = {item["key"]: item["pct"] for item in body["items"]}
    assert [item["key"] for item in body["items"]] == [
        "1d", "5d", "1m", "3m", "6m", "ytd", "1y", "5y", "10y", "all",
    ]
    assert pcts["1d"] == 10.0
    assert pcts["5d"] == 120.0
    assert pcts["1m"] == 100.0
    assert pcts["3m"] == 150.0
    assert pcts["6m"] == 400.0
    assert pcts["ytd"] == 10.0
    assert pcts["1y"] == 25.0
    assert pcts["5y"] == 25.0
    assert pcts["10y"] == 100.0
    assert pcts["all"] == 400.0
    assert again == body
    assert calls == {"day": 1, "month": 1}, "同一只票第二次应该走内存缓存"


def test_returns_leave_short_history_empty(monkeypatch, factory) -> None:
    short = _bars([(f"2026-12-{day:02d}", 10.0 + day) for day in range(1, 16)])
    monkeypatch.setattr(tencent, "daily_bars", lambda symbol, days=320: short)
    monkeypatch.setattr(
        tencent, "period_bars", lambda symbol, period="month", days=320: pd.DataFrame()
    )
    with factory() as session:
        body = sp.security_returns(_security(session))
    pcts = {item["key"]: item["pct"] for item in body["items"]}
    assert pcts["1d"] is not None
    assert pcts["1m"] is None
    assert pcts["1y"] is None
    assert pcts["5y"] is None and pcts["10y"] is None and pcts["all"] is None
    assert body["warning"] == ""


def test_returns_all_sources_down_gives_nulls_and_warning(monkeypatch, factory) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("行情源不可用")

    monkeypatch.setattr(tencent, "daily_bars", boom)
    monkeypatch.setattr(tencent, "period_bars", boom)
    with factory() as session:
        body = sp.security_returns(_security(session))
    assert all(item["pct"] is None for item in body["items"])
    assert body["warning"] == "历史行情取不到"


def _quote_fixture() -> dict:
    return {
        "code": "600519",
        "name": "贵州茅台",
        "last_price": 1500.0,
        "prev_close": 1485.0,
        "pe_ttm": 23.2,
        "pb": 7.03,
        "market_cap": 1.9e12,
        "float_cap": 1.8e12,
        "week52_high": None,
        "week52_low": None,
        "as_of": "20261215150000",
    }


def test_stats_aggregates_quote_metric_financials_and_panel(monkeypatch, factory) -> None:
    monkeypatch.setattr(tencent, "quote", lambda symbol: _quote_fixture())
    monkeypatch.setattr(tencent, "daily_bars", lambda symbol, days=320: _bars(
        [("2026-12-14", 1500.0), ("2026-12-15", 1500.0)], high=1600.0, low=1200.0
    ))
    monkeypatch.setattr(sp, "fetch_financials", lambda candidate, **kwargs: _payload())
    monkeypatch.setattr(sp, "current_panel", lambda market: (
        pd.DataFrame([{"code": "600519", "dividend_yield_pct": 3.2, "payout_ratio_pct": 50.0}]),
        {},
    ))
    with factory() as session:
        security = _security(session)
        session.add(
            ValuationMetric(
                market="A",
                code="600519",
                pe_now=20.0,
                pb_now=5.0,
                roe_now=15.5,
                pe_percentile_3y=12.3,
                pb_percentile_3y=20.0,
                roe_trend_3y=1.2,
                as_of="2026-12-15",
            )
        )
        session.commit()
        body = sp.security_stats(session, security)
    assert body["as_of"] == "2026-12-15"
    assert body["report_period"] == "2026三季报"
    assert body["report_date"] == "2026-09-30"
    assert body["currency"] == "CNY"
    assert [group["title"] for group in body["groups"]] == [
        "估值与回报", "盈利能力", "成长与每股", "规模与区间",
    ]
    assert all(len(group["cells"]) == 6 for group in body["groups"])
    values = {cell["key"]: cell["value"] for group in body["groups"] for cell in group["cells"]}
    assert values["pe_ttm"] == 23.2
    assert values["pb"] == 7.03
    assert values["pe_percentile_3y"] == 12.3
    assert values["pb_percentile_3y"] == 20.0
    assert values["dividend_yield_pct"] == 3.2
    assert values["payout_ratio_pct"] == 50.0
    assert values["roe_pct"] == 24.47
    assert values["roe_trend_3y"] == 1.2
    assert values["roic_pct"] == 23.27
    assert values["gross_margin_pct"] == 89.58
    assert values["net_margin_pct"] == 50.94
    assert values["current_ratio"] == 7.19
    assert values["revenue"] == 1.33e11
    assert values["revenue_yoy_pct"] == 1.82
    assert values["net_profit_parent"] == 6.45e10
    assert values["net_profit_parent_yoy_pct"] == -0.25
    assert values["eps"] == 51.53
    assert values["bps"] == 216.95
    assert values["market_cap"] == 1.9e12
    assert values["float_cap"] == 1.8e12
    assert values["high_52w"] == 1600.0
    assert values["low_52w"] == 1200.0
    assert values["distance_from_52w_high_pct"] == -6.25
    assert values["debt_asset_ratio_pct"] == 11.9
    assert body["warning"] == ""


def test_stats_without_panel_leaves_a_share_dividends_empty(monkeypatch, factory) -> None:
    monkeypatch.setattr(tencent, "quote", lambda symbol: _quote_fixture())
    monkeypatch.setattr(tencent, "daily_bars", lambda symbol, days=320: pd.DataFrame())
    monkeypatch.setattr(sp, "fetch_financials", lambda candidate, **kwargs: _payload())
    monkeypatch.setattr(sp, "current_panel", lambda market: None)
    with factory() as session:
        body = sp.security_stats(session, _security(session))
    values = {cell["key"]: cell["value"] for group in body["groups"] for cell in group["cells"]}
    assert values["dividend_yield_pct"] is None
    assert values["payout_ratio_pct"] is None
    assert values["pe_ttm"] == 23.2


def test_stats_hk_reads_dividends_and_pb_from_hk_fundamentals(monkeypatch, factory) -> None:
    quote = {
        "code": "00700",
        "name": "腾讯控股",
        "last_price": 382.0,
        "prev_close": 380.0,
        "pe_ttm": 12.61,
        "pb": None,
        "market_cap": None,
        "float_cap": None,
        "week52_high": 639.0,
        "week52_low": 333.0,
        "as_of": "2026/12/15 16:08:53",
    }
    monkeypatch.setattr(tencent, "quote", lambda symbol: quote)
    monkeypatch.setattr(tencent, "daily_bars", lambda symbol, days=320: pd.DataFrame())
    monkeypatch.setattr(
        sp, "fetch_financials", lambda candidate, **kwargs: _payload("HKD", "三季报")
    )
    monkeypatch.setattr(sp, "current_panel", lambda market: None)
    with factory() as session:
        security = _security(session, "HK", "00700", "腾讯控股")
        session.add(
            HKFundamental(
                code="00700",
                payload={
                    "pb": 2.24,
                    "dividend_yield_pct": 1.54,
                    "payout_ratio_pct": 18.04,
                    "roe": 15.03,
                    "market_cap": 3.14e12,
                    "float_cap": 3.13e12,
                    "pe_ttm": 12.6,
                    "report_date": "2026-09-30",
                },
            )
        )
        session.commit()
        body = sp.security_stats(session, security)
    values = {cell["key"]: cell["value"] for group in body["groups"] for cell in group["cells"]}
    labels = {cell["key"]: cell["label"] for group in body["groups"] for cell in group["cells"]}
    assert body["currency"] == "HKD"
    assert body["report_period"] == "2026三季报"
    assert labels["float_cap"] == "港股市值"
    assert values["dividend_yield_pct"] == 1.54
    assert values["payout_ratio_pct"] == 18.04
    assert values["pb"] == 2.24
    assert values["market_cap"] == 3.14e12
    assert values["high_52w"] == 639.0
    assert values["low_52w"] == 333.0
    assert values["distance_from_52w_high_pct"] == round((382.0 / 639.0 - 1) * 100, 2)
    assert body["warning"] == ""


def test_stats_survive_when_every_source_fails(monkeypatch, factory) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("源不可用")

    monkeypatch.setattr(tencent, "quote", boom)
    monkeypatch.setattr(tencent, "daily_bars", boom)
    monkeypatch.setattr(sp, "fetch_financials", boom)
    monkeypatch.setattr(sp, "current_panel", lambda market: None)
    with factory() as session:
        body = sp.security_stats(session, _security(session))
    assert len(body["groups"]) == 4
    assert all(cell["value"] is None for group in body["groups"] for cell in group["cells"])
    assert body["warning"] == "财务数据取不到"


def test_financials_reverses_dedupes_and_labels_periods(monkeypatch, factory) -> None:
    monkeypatch.setattr(
        sp, "fetch_financials", lambda candidate, **kwargs: _payload("HKD", "三季报")
    )
    with factory() as session:
        body = sp.security_financials(_security(session, "HK", "00700", "腾讯控股"))
    assert body["currency"] == "HKD"
    assert body["report_period"] == "2026三季报"
    assert [row["period"] for row in body["annual"]] == ["2023年报", "2024年报", "2025年报"]
    assert [row["revenue"] for row in body["annual"]] == [300.0, 400.0, 500.0]
    assert body["annual"][-1]["roe_pct"] == 22.0
    assert body["latest"] and body["latest"]["report_date"] == "2026-09-30"
    assert body["latest"]["revenue_yoy_pct"] == 1.82
    assert body["latest"]["ocf_per_share"] == 67.24
    assert body["warning"] == ""


def test_financials_returns_empty_when_source_fails(monkeypatch, factory) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("源不可用")

    monkeypatch.setattr(sp, "fetch_financials", boom)
    with factory() as session:
        body = sp.security_financials(_security(session))
    assert body["annual"] == [] and body["latest"] is None
    assert body["warning"] == "财务数据取不到"


def test_financials_prefer_fresh_disk_cache(monkeypatch, factory, tmp_path) -> None:
    core = {
        "source": "东方财富 F10（akshare）",
        "reporting_currency": "CNY",
        "trading_currency": "CNY",
        "fx_date": "2026-12-15",
        "fx_warnings": [],
        "rates": {"CNY": 1.0},
        "annual": [{"report_date": "2025-12-31", "period": "2025年报", "revenue": 888.0}],
        "latest_period": {"report_date": "2026-09-30", "period": "2026三季报", "revenue": 666.0},
        "balance_sheet": {},
        "cash_flow": {},
        "income_latest": {},
        "profile": "corporate",
        "warnings": [],
    }
    cache_dir = tmp_path / "fundamentals"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "A_600519.json").write_text(
        json.dumps(
            {
                "schema_version": fundamentals_source.CACHE_SCHEMA_VERSION,
                "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "core": core,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    def should_not_fetch(*args, **kwargs):
        raise AssertionError("本地缓存还新鲜时不该再拉一次财报")

    monkeypatch.setattr(sp, "fetch_financials", should_not_fetch)
    with factory() as session:
        body = sp.security_financials(_security(session))
    assert body["annual"][0]["revenue"] == 888.0
    assert body["latest"]["revenue"] == 666.0
    assert body["warning"] == ""


def test_financials_ignore_stale_disk_cache(monkeypatch, factory, tmp_path) -> None:
    core = {
        "source": "东方财富 F10（akshare）",
        "reporting_currency": "CNY",
        "trading_currency": "CNY",
        "fx_date": "2026-12-01",
        "fx_warnings": [],
        "rates": {"CNY": 1.0},
        "annual": [{"report_date": "2025-12-31", "period": "2025年报", "revenue": 1.0}],
        "latest_period": {},
        "balance_sheet": {},
        "cash_flow": {},
        "income_latest": {},
        "profile": "corporate",
        "warnings": [],
    }
    cache_dir = tmp_path / "fundamentals"
    cache_dir.mkdir(parents=True, exist_ok=True)
    old = datetime.now() - timedelta(hours=48)
    (cache_dir / "A_600519.json").write_text(
        json.dumps(
            {
                "schema_version": fundamentals_source.CACHE_SCHEMA_VERSION,
                "fetched_at": old.strftime("%Y-%m-%d %H:%M:%S"),
                "core": core,
            }
        ),
        encoding="utf-8",
    )
    called: list[str] = []

    def fake_fetch(candidate, **kwargs):
        called.append(candidate.code)
        return _payload()

    monkeypatch.setattr(sp, "fetch_financials", fake_fetch)
    with factory() as session:
        body = sp.security_financials(_security(session))
    assert called == ["600519"]
    assert body["annual"][-1]["revenue"] == 500.0


def test_financials_detail_views_are_shaped(monkeypatch, factory) -> None:
    monkeypatch.setattr(sp, "fetch_financials", lambda candidate, **kwargs: _payload())
    monkeypatch.setattr(fundamentals_source, "fetch_financial_detail", lambda candidate: _detail())
    with factory() as session:
        body = sp.security_financials(_security(session))
    detail = body["detail"]
    assert detail and detail["warning"] == ""
    annual = detail["annual"]
    assert [row["period"] for row in annual["metrics"]] == ["2025年报", "2024年报"]
    assert annual["metrics"][0]["revenue"] == 500.0
    group = annual["indicator_groups"][0]
    assert group["title"] == "成长能力"
    assert group["rows"][0]["yoy"] == [25.0, None]
    assert group["rows"][1]["kind"] == "num2"
    assert annual["statements"]["income"][1]["kind"] == "num2"
    assert annual["statements"]["income"][1]["values"] == [2.5, 2.0]
    assert annual["statements"]["balance"][0]["section"] is True
    assert detail["report"]["metrics"][0]["period"] == "2026三季报"
    # 旧字段与语义不变，统计卡与旧柱图照常吃
    assert [row["report_date"] for row in body["annual"]] == [
        "2023-12-31",
        "2024-12-31",
        "2025-12-31",
    ]
    assert body["latest"]["report_date"] == "2026-09-30"


def test_financials_detail_keeps_full_history_periods(monkeypatch, factory) -> None:
    """detail 不再截 6 期：接口层原样保留全部年度 / 报告期，旧 annual 仍最多 6 期。"""
    detail = _detail()
    years = list(range(2025, 2011, -1))
    annual = detail["annual"]
    annual["metrics"] = [
        {"report_date": f"{year}-12-31", "period": f"{year}年报", "revenue": 100.0 + year}
        for year in years
    ]
    annual["indicator_groups"][0]["rows"][0]["values"] = [float(year) for year in years]
    annual["statements"]["income"][0]["values"] = [float(year) for year in years]
    monkeypatch.setattr(sp, "fetch_financials", lambda candidate, **kwargs: _payload())
    monkeypatch.setattr(fundamentals_source, "fetch_financial_detail", lambda candidate: detail)
    with factory() as session:
        body = sp.security_financials(_security(session))
    view = body["detail"]["annual"]
    assert len(view["metrics"]) == 14
    assert view["metrics"][0]["report_date"] == "2025-12-31"
    assert len(view["indicator_groups"][0]["rows"][0]["values"]) == 14
    assert len(view["statements"]["income"][0]["values"]) == 14
    assert len(body["annual"]) <= 6


def test_financials_detail_failure_only_degrades(monkeypatch, factory) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("新浪挂了")

    monkeypatch.setattr(sp, "fetch_financials", lambda candidate, **kwargs: _payload())
    monkeypatch.setattr(fundamentals_source, "fetch_financial_detail", boom)
    with factory() as session:
        body = sp.security_financials(_security(session))
    assert body["detail"]["warning"] == "三表数据取不到"
    assert body["detail"]["annual"] is None and body["detail"]["report"] is None
    assert body["latest"]["report_date"] == "2026-09-30"
    assert body["annual"]


def test_financials_without_detail_keeps_legacy_fields(monkeypatch, factory) -> None:
    monkeypatch.setattr(sp, "fetch_financials", lambda candidate, **kwargs: _payload())
    with factory() as session:
        body = sp.security_financials(_security(session))
    assert body["detail"] == {"source": "", "warning": "", "annual": None, "report": None}


def _seed_universe(session, market: str, rows: list[tuple[str, str, str, bool]]) -> None:
    for code, name, industry, active in rows:
        session.add(
            SecurityUniverse(
                market=market,
                code=code,
                symbol=f"{code}.{market}",
                name=name,
                industry=industry,
                is_active=active,
            )
        )


def test_peers_filters_industry_excludes_self_and_sorts_by_cap(monkeypatch, factory) -> None:
    seen_symbols: list[list[str]] = []

    def fake_quotes(symbols):
        seen_symbols.append(list(symbols))
        return {
            "v_sz000858": {
                "code": "000858",
                "name": "五粮液",
                "last_price": 80.0,
                "prev_close": 79.0,
                "market_cap": 3.0e11,
                "pe_ttm": 24.8,
                "pb": 5.0,
            },
            "v_sh600887": {
                "code": "600887",
                "name": "伊利股份",
                "last_price": 34.0,
                "prev_close": 34.68,
                "market_cap": 2.2e11,
                "pe_ttm": 22.1,
                "pb": 3.8,
            },
            "v_sh600519": {
                "code": "600519",
                "name": "贵州茅台",
                "last_price": 1500.0,
                "prev_close": 1485.0,
                "market_cap": 1.9e12,
                "pe_ttm": 23.2,
                "pb": 7.03,
            },
        }

    monkeypatch.setattr(tencent, "quotes", fake_quotes)
    monkeypatch.setattr(sp, "current_panel", lambda market: None)
    with factory() as session:
        security = _security(session)
        _seed_universe(
            session,
            "A",
            [
                ("600519", "贵州茅台", "未知", True),
                ("000858", "五粮液", "未知", True),
                ("600887", "伊利股份", "未知", True),
                ("000001", "平安银行", "未知", True),
                ("000999", "已退市", "未知", False),
            ],
        )
        session.add_all(
            [
                SecurityIndustry(market="A", code="600519", level1="食品饮料", source="eastmoney"),
                SecurityIndustry(market="A", code="000858", level1="食品饮料", source="eastmoney"),
                SecurityIndustry(market="A", code="600887", level1="食品饮料", source="eastmoney"),
                SecurityIndustry(market="A", code="000001", level1="银行", source="eastmoney"),
                SecurityIndustry(market="A", code="000999", level1="食品饮料", source="eastmoney"),
            ]
        )
        session.add_all(
            [
                ValuationMetric(market="A", code="000858", roe_now=8.09),
                ValuationMetric(market="A", code="600887", roe_now=15.52),
            ]
        )
        session.commit()
        body = sp.security_peers(session, security)

    assert body["industry"] == "食品饮料"
    assert body["warning"] == ""
    assert [item["code"] for item in body["items"]] == ["000858", "600887"]
    first, second = body["items"]
    assert first["name"] == "五粮液"
    assert first["change_pct"] == round((80.0 / 79.0 - 1) * 100, 2)
    assert first["market_cap"] == 3.0e11
    assert first["pe_ttm"] == 24.8
    assert first["pb"] == 5.0
    assert first["roe_pct"] == 8.09
    assert second["change_pct"] == round((34.0 / 34.68 - 1) * 100, 2)
    assert second["roe_pct"] == 15.52
    asked = sorted(symbol for batch in seen_symbols for symbol in batch)
    assert asked == ["sh600519", "sh600887", "sz000858"], (
        "只该查同行业在市标的（含自己用于排序，不含已退市 / 其它行业）"
    )


def test_peers_uses_panel_ranking_and_falls_back_to_panel_numbers(monkeypatch, factory) -> None:
    seen: list[list[str]] = []

    def fake_quotes(symbols):
        seen.append(list(symbols))
        return {
            "v_sz000858": {
                "code": "000858",
                "name": "五粮液",
                "last_price": 80.0,
                "prev_close": 79.0,
                "market_cap": 3.0e11,
                "pe_ttm": 24.8,
            }
        }

    panel = pd.DataFrame(
        [
            {"code": "600519", "name": "贵州茅台", "market_cap": 1.9e12, "pb": 7.03,
             "roe": 24.47, "price": 1500.0},
            {"code": "000858", "name": "五粮液", "market_cap": 3.0e11, "pb": 4.99,
             "roe": 8.09, "price": 79.5},
            {"code": "600887", "name": "伊利股份", "market_cap": 2.2e11, "pb": 3.8,
             "roe": 15.52, "price": 34.0},
        ]
    )
    monkeypatch.setattr(tencent, "quotes", fake_quotes)
    monkeypatch.setattr(sp, "current_panel", lambda market: (panel, {}))
    with factory() as session:
        security = _security(session)
        _seed_universe(
            session,
            "A",
            [
                ("600519", "贵州茅台", "未知", True),
                ("000858", "五粮液", "未知", True),
                ("600887", "伊利股份", "未知", True),
            ],
        )
        session.add_all(
            [
                SecurityIndustry(market="A", code="600519", level1="食品饮料", source="eastmoney"),
                SecurityIndustry(market="A", code="000858", level1="食品饮料", source="eastmoney"),
                SecurityIndustry(market="A", code="600887", level1="食品饮料", source="eastmoney"),
            ]
        )
        session.commit()
        body = sp.security_peers(session, security)
    assert [item["code"] for item in body["items"]] == ["000858", "600887"]
    first = body["items"][0]
    assert first["pb"] == 4.99, "报价缺 PB 时用面板兜底"
    assert first["roe_pct"] == 8.09
    assert first["change_pct"] == round((80.0 / 79.0 - 1) * 100, 2)
    assert seen and all(len(batch) <= 2 for batch in seen), "面板排序后只该为候选池拉报价"


def test_peers_hk_ranks_with_hk_fundamentals_without_panel(monkeypatch, factory) -> None:
    seen: list[list[str]] = []

    def fake_quotes(symbols):
        seen.append(list(symbols))
        return {
            "v_hk09999": {
                "code": "09999",
                "name": "网易",
                "last_price": 172.4,
                "prev_close": 173.8,
                "market_cap": 5.5e11,
                "pe_ttm": 14.76,
            },
            "v_hk02513": {
                "code": "02513",
                "name": "智谱",
                "last_price": 430.0,
                "prev_close": 453.0,
                "market_cap": 2.1e11,
                "pe_ttm": -40.31,
            },
        }

    monkeypatch.setattr(tencent, "quotes", fake_quotes)
    monkeypatch.setattr(sp, "current_panel", lambda market: None)
    with factory() as session:
        security = _security(session, "HK", "00700", "腾讯控股")
        _seed_universe(
            session,
            "HK",
            [
                ("00700", "腾讯控股", "未知", True),
                ("09999", "网易", "未知", True),
                ("02513", "智谱", "未知", True),
            ],
        )
        session.add_all(
            [
                SecurityIndustry(market="HK", code="00700", level1="软件服务", source="eastmoney"),
                SecurityIndustry(market="HK", code="09999", level1="软件服务", source="eastmoney"),
                SecurityIndustry(market="HK", code="02513", level1="软件服务", source="eastmoney"),
            ]
        )
        session.add_all(
            [
                HKFundamental(
                    code="00700", payload={"market_cap": 3.14e12, "pb": 2.24, "roe": 15.03}
                ),
                HKFundamental(
                    code="09999", payload={"market_cap": 5.5e11, "pb": 2.73, "roe": 15.61}
                ),
                HKFundamental(
                    code="02513", payload={"market_cap": 2.1e11, "pb": 41.23, "roe": 77.98}
                ),
            ]
        )
        session.commit()
        body = sp.security_peers(session, security)
    assert [item["code"] for item in body["items"]] == ["09999", "02513"]
    assert body["items"][0]["pb"] == 2.73
    assert body["items"][0]["roe_pct"] == 15.61
    assert body["items"][1]["pe_ttm"] == -40.31
    asked = sorted(symbol for batch in seen for symbol in batch)
    assert asked == ["hk02513", "hk09999"], "港股有落库核心指标时不必给全行业拉报价"


def test_peers_without_industry_is_empty(monkeypatch, factory) -> None:
    monkeypatch.setattr(sp, "current_panel", lambda market: None)
    with factory() as session:
        body = sp.security_peers(session, _security(session))
    assert body["items"] == [] and body["industry"] == "" and body["warning"] == ""


def test_api_routes_and_404(http, monkeypatch) -> None:
    client, session = http
    security = _security(session)

    monkeypatch.setattr(tencent, "quote", lambda symbol: _quote_fixture())
    monkeypatch.setattr(tencent, "daily_bars", lambda symbol, days=320: _daily_for_returns())
    monkeypatch.setattr(
        tencent, "period_bars", lambda symbol, period="month", days=320: _monthly_for_returns()
    )
    monkeypatch.setattr(tencent, "quotes", lambda symbols: {})
    monkeypatch.setattr(sp, "fetch_financials", lambda candidate, **kwargs: _payload())
    monkeypatch.setattr(fundamentals_source, "fetch_financial_detail", lambda candidate: _detail())
    monkeypatch.setattr(sp, "current_panel", lambda market: None)
    sp.clear_cache()

    returns = client.get(f"/api/securities/{security.id}/returns")
    assert returns.status_code == 200
    assert len(returns.json()["items"]) == 10

    stats = client.get(f"/api/securities/{security.id}/stats")
    assert stats.status_code == 200
    assert len(stats.json()["groups"]) == 4

    financials = client.get(f"/api/securities/{security.id}/financials")
    assert financials.status_code == 200
    assert financials.json()["latest"]["report_date"] == "2026-09-30"
    assert financials.json()["detail"]["annual"]["statements"]["income"][0]["label"] == "营业总收入"
    assert financials.json()["detail"]["report"]["metrics"][0]["period"] == "2026三季报"

    peers = client.get(f"/api/securities/{security.id}/peers")
    assert peers.status_code == 200
    assert peers.json()["items"] == []

    assert client.get("/api/securities/99999/returns").status_code == 404
    assert client.get("/api/securities/99999/stats").status_code == 404
    assert client.get("/api/securities/99999/financials").status_code == 404
    assert client.get("/api/securities/99999/peers").status_code == 404


def test_api_routes_survive_all_sources_down(http, monkeypatch) -> None:
    client, session = http
    security = _security(session)

    def boom(*args, **kwargs):
        raise RuntimeError("源不可用")

    monkeypatch.setattr(tencent, "quote", boom)
    monkeypatch.setattr(tencent, "daily_bars", boom)
    monkeypatch.setattr(tencent, "period_bars", boom)
    monkeypatch.setattr(tencent, "quotes", boom)
    monkeypatch.setattr(sp, "fetch_financials", boom)
    monkeypatch.setattr(sp, "current_panel", lambda market: None)
    sp.clear_cache()

    for suffix in ("returns", "stats", "financials", "peers"):
        response = client.get(f"/api/securities/{security.id}/{suffix}")
        assert response.status_code == 200, suffix
    assert client.get(f"/api/securities/{security.id}/stats").json()["warning"] == "财务数据取不到"
    assert client.get(f"/api/securities/{security.id}/financials").json()["annual"] == []
