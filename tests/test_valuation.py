"""估值分位的口径锁：样本怎么取、分位怎么算、ROE 怎么比。

这里不联网：数据源那层用构造好的行替掉，只测算法和落库。
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from stock_agent import screener
from stock_agent.database import Base, ValuationMetric
from stock_agent.sources import valuation as valuation_source
from stock_agent.valuation import (
    A_PERIOD_LOOKBACK,
    MIN_SAMPLES,
    _percentile,
    _recompute,
    _refresh_a_periods,
    _roe_trend,
    _set_current,
    _store_periods,
    _store_samples,
    _weekly,
)


def _session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()


def _history(count: int = MIN_SAMPLES, base: float = 10.0) -> list[float]:
    return [base + index for index in range(count)]


def test_weekly_keeps_first_of_each_week() -> None:
    # 2026-11-30 是周一，和 12-01、12-02 同属一个 ISO 周，只留第一个
    dates = ["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-07", "2026-12-08"]
    assert date(2026, 11, 30).isoweekday() == 1
    assert _weekly(dates) == ["2026-11-30", "2026-12-07"]


def test_percentile_ranks_current_against_history() -> None:
    history = _history(60, base=10.0)
    # 当前值正好落在第 30 个样本上：31 个（含自己）不大于它
    assert _percentile(history, 40.0) == pytest.approx(31 / 60 * 100, abs=0.01)


def test_percentile_drops_negative_pe() -> None:
    history = _history(60, base=10.0) + [-8.0]
    # 负 PE 不算「便宜」，剔掉后分母还是 60
    assert _percentile(history, 40.0) == pytest.approx(31 / 60 * 100, abs=0.01)


def test_percentile_empty_for_loss_making_or_thin_history() -> None:
    assert _percentile(_history(60), -1.0) is None
    assert _percentile(_history(10), 12.0) is None


def test_roe_trend_compares_same_quarter() -> None:
    rows = [("2023-09-30", 10.0), ("2026-09-30", 13.5)]
    assert _roe_trend(rows) == 3.5


def test_roe_trend_refuses_other_quarters() -> None:
    # 只有中报和三季报：拿中报顶替三年前的同期会变成口径差
    assert _roe_trend([("2023-06-30", 10.0), ("2026-09-30", 13.5)]) is None


def test_roe_trend_needs_two_periods() -> None:
    assert _roe_trend([("2026-09-30", 13.5)]) is None

def test_samples_and_metrics_round_trip() -> None:
    session = _session()
    start = date(2026, 1, 5)
    rows = []
    for index in range(60):
        day = (start + timedelta(days=index * 7)).isoformat()
        rows.append({"code": "600519", "date": day, "pe": 10.0 + index, "pb": 2.0 + index / 10})
    assert _store_samples(session, "A", rows) == 60
    _set_current(session, "A", [{"code": "600519", "pe": 40.0, "pb": 3.0}], "2026-03-02")
    assert _recompute(session, "A") == 1
    session.commit()
    metric = session.get(ValuationMetric, ("A", "600519"))
    assert metric is not None
    assert metric.pe_percentile_3y == pytest.approx(31 / 60 * 100, abs=0.01)
    # PB 历史是 2.0 ~ 7.9，当前 3.0：不大于它的有 11 个
    assert metric.pb_percentile_3y == pytest.approx(11 / 60 * 100, abs=0.01)
    assert metric.sample_count == 60
    assert metric.as_of == "2026-03-02"


def test_store_periods_touches_updated_at() -> None:
    """_refresh_hk_periods 的 24 小时 TTL 读 updated_at。

    _upsert 走 core 语句，ORM 的 onupdate 不会生效，所以这一列必须显式写。
    漏写的后果不报错：TTL 永远判过期，每天白打一百多个请求，而数字看着都对。
    """
    from datetime import UTC, datetime

    from sqlalchemy import update

    from stock_agent.database import ValuationPeriod

    session = _session()
    rows = {"00700": [{"report_date": "2026-09-30", "roe": 20.0}]}
    _store_periods(session, "HK", rows)
    session.commit()
    session.execute(
        update(ValuationPeriod).values(updated_at=datetime(2020, 1, 1, tzinfo=UTC))
    )
    session.commit()
    session.expire_all()

    _store_periods(session, "HK", rows)
    session.commit()
    session.expire_all()
    touched = session.get(ValuationPeriod, ("HK", "00700", "2026-09-30")).updated_at
    assert touched is not None
    assert touched.year > 2020


def test_a_periods_refresh_skips_within_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 股财报期数也是 24 小时 TTL：一天只打一次外网。"""
    session = _session()
    calls: list[list[str]] = []

    def fake(dates):
        calls.append(list(dates))
        return [{"code": "600519", "report_date": "2026-09-30", "roe": 33.0}]

    monkeypatch.setattr(valuation_source, "fetch_a_roe_rows", fake)
    assert _refresh_a_periods(session, date(2026, 12, 14)) == 1
    session.commit()
    assert _refresh_a_periods(session, date(2026, 12, 14)) == 0
    assert len(calls) == 1


def test_a_periods_refresh_looks_back_a_year(monkeypatch: pytest.MonkeyPatch) -> None:
    """只回看最近几期：历史季度不会变，不必每天重拉整个三年。"""
    session = _session()
    seen: dict[str, list[str]] = {}

    def fake(dates):
        seen["dates"] = list(dates)
        return []

    monkeypatch.setattr(valuation_source, "fetch_a_roe_rows", fake)
    _refresh_a_periods(session, date(2026, 12, 14))
    assert A_PERIOD_LOOKBACK == 4
    # 2026-12-14 往前数：当季三季报 → 中报 → 一季报 → 上年年报
    assert seen["dates"] == ["20260930", "20260630", "20260331", "20251231"]


def test_recompute_keeps_roe_trend_from_periods() -> None:
    session = _session()
    _store_periods(
        session,
        "A",
        {
            "600519": [
                {"report_date": "2023-09-30", "roe": 30.0},
                {"report_date": "2026-09-30", "roe": 33.0},
            ]
        },
    )
    _recompute(session, "A")
    session.commit()
    metric = session.get(ValuationMetric, ("A", "600519"))
    assert metric is not None
    assert metric.roe_trend_3y == 3.0

def test_recompute_for_hk_reads_the_daily_table_only() -> None:
    """港股分位只能来自 valuation_daily（百度口径日频）。

    换源之后 valuation_samples 里还躺着旧口径的港股行，如果 _recompute 读错表，
    分位会安静地继续用旧口径算 —— 数字看着合法，但口径是错的。
    """
    from stock_agent.database import ValuationDaily

    session = _session()
    start = date(2026, 1, 5)
    daily = [
        {
            "market": "HK",
            "code": "00696",
            "date": (start + timedelta(days=index)).isoformat(),
            "pe": 10.0 + index,
            "pb": 1.0,
        }
        for index in range(60)
    ]
    session.add_all([ValuationDaily(**row) for row in daily])
    # 测试会话是 autoflush=False，_recompute 走的是原生 SQL，不 flush 就查不到
    session.flush()
    # 旧表里放一组完全不同的数，用来证明它不是数据来源
    _store_samples(
        session,
        "HK",
        [
            {"code": "00696", "date": (start + timedelta(days=index * 7)).isoformat(),
             "pe": 900.0 + index, "pb": 50.0}
            for index in range(60)
        ],
    )
    _set_current(session, "HK", [{"code": "00696", "pe": 40.0, "pb": 1.0}], "2026-03-05")
    _recompute(session, "HK")
    session.commit()
    metric = session.get(ValuationMetric, ("HK", "00696"))
    assert metric is not None
    assert metric.sample_count == 60
    assert metric.pe_percentile_3y == pytest.approx(31 / 60 * 100, abs=0.01)


def test_sync_hk_current_takes_the_last_point() -> None:
    from stock_agent.valuation import sync_hk_current

    session = _session()
    latest = sync_hk_current(
        session,
        {"00696": [("2026-12-10", 9.0, 0.9), ("2026-12-11", 9.7, 0.94)]},
    )
    session.commit()
    assert latest == "2026-12-11"
    metric = session.get(ValuationMetric, ("HK", "00696"))
    assert metric is not None
    assert metric.pe_now == pytest.approx(9.7)
    assert metric.pb_now == pytest.approx(0.94)
    assert metric.as_of == "2026-12-11"


def test_roe_fetch_asks_one_period_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """上游的 REPORTDATE in (...) 会把同一只票重复十几遍且全标成同一个报告期，
    所以必须一个报告期一个请求。"""
    from stock_agent.sources import valuation as valuation_source

    calls: list[str] = []

    def fake_rows(report, columns, filt, **kwargs):
        calls.append(filt)
        return [
            {
                "SECURITY_CODE": "600519",
                "REPORTDATE": "2023-09-30 00:00:00",
                "WEIGHTAVG_ROE": 24.8,
            }
        ]

    monkeypatch.setattr(valuation_source, "_em_rows", fake_rows)
    rows = valuation_source.fetch_a_roe_rows(["20230930", "20231231"])
    assert len(calls) == 2
    assert calls == ["(REPORTDATE='2023-09-30')", "(REPORTDATE='2023-12-31')"]
    assert rows[0]["roe"] == pytest.approx(24.8)


def test_both_markets_expose_percentile_metrics() -> None:
    keys = {"pe_percentile_3y", "pb_percentile_3y", "roe_trend_3y"}
    assert keys <= set(screener.METRIC_BY_KEY)
    assert keys <= set(screener.HK_METRIC_BY_KEY)


def _file_session(tmp_path):
    from stock_agent.database import Base

    path = tmp_path / "lock.db"
    engine = create_engine(
        f"sqlite:///{path}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    return path, sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()


def _try_other_writer(path) -> None:
    """用独立连接试写一笔：主事务没提交时会撞 database is locked。"""
    import sqlite3

    con = sqlite3.connect(path, timeout=0.2, isolation_level=None)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute(
            "INSERT OR REPLACE INTO app_settings(key, value, updated_at) "
            "VALUES('__lock_probe__', '1', datetime('now'))"
        )
        con.execute("COMMIT")
    finally:
        con.close()


def test_refresh_hk_does_not_hold_write_lock_across_fetch(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """港股财报期数写完要立刻提交：后面是几分钟的百度拉取，不能带着写锁。"""
    import pandas as pd

    from stock_agent import valuation

    path, session = _file_session(tmp_path)
    probes: list[str] = []

    monkeypatch.setattr(
        valuation.hk_source, "hk_universe", lambda: pd.DataFrame({"code": ["00700"]})
    )
    monkeypatch.setattr(
        valuation_source,
        "fetch_hk_periods",
        lambda codes: {"00700": [{"report_date": "2026-09-30", "roe": 20.0}]},
    )

    def fake_fetch_many(codes, workers=None, progress=None):
        _try_other_writer(path)
        probes.append("fetch")
        return {}, {}

    monkeypatch.setattr(valuation.baidu_source, "fetch_many", fake_fetch_many)
    original_recompute = valuation._recompute

    def checked_recompute(db, market):
        _try_other_writer(path)
        probes.append("recompute")
        return original_recompute(db, market)

    monkeypatch.setattr(valuation, "_recompute", checked_recompute)
    valuation.refresh_hk(session, date(2026, 12, 30))
    session.close()
    assert probes == ["fetch", "recompute"]


def test_refresh_a_does_not_hold_write_lock_across_fetch(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 股财报期数/当前值写事务也不能跨网络请求与重算一直占着。"""
    from stock_agent import valuation

    path, session = _file_session(tmp_path)
    probes: list[str] = []

    monkeypatch.setattr(
        valuation_source, "fetch_a_trade_dates", lambda code="600519": ["2026-12-30"]
    )
    monkeypatch.setattr(
        valuation_source,
        "fetch_a_roe_rows",
        lambda dates: [{"code": "600519", "report_date": "2026-09-30", "roe": 30.0}],
    )

    def fake_valuation_rows(dates):
        _try_other_writer(path)
        probes.append("fetch")
        return [{"code": "600519", "date": "2026-12-30", "pe": 10.0, "pb": 1.0}]

    monkeypatch.setattr(valuation_source, "fetch_a_valuation_rows", fake_valuation_rows)
    original_recompute = valuation._recompute

    def checked_recompute(db, market):
        _try_other_writer(path)
        probes.append("recompute")
        return original_recompute(db, market)

    monkeypatch.setattr(valuation, "_recompute", checked_recompute)
    valuation.refresh_a(session, date(2026, 12, 30))
    session.close()
    assert probes == ["fetch", "recompute"]
