"""口径打分的测试。

要点只有三个：命中几条标签就是几分；这个市场没有的指标不参与打分也不扣分；
重跑同一天不产生重复候选。
"""

from __future__ import annotations

from datetime import datetime

import pandas as pd
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent.criteria import (
    DEFAULT_CRITERIA,
    CriterionError,
    candidates_page,
    list_candidates,
    list_criteria,
    run_scan,
    score_panel,
    seed_defaults,
    update_criterion,
)
from stock_agent.database import Base, SentinelCandidate


def _factory() -> sessionmaker:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _panel() -> pd.DataFrame:
    """五只票：全中、半中、ST、没价、一条不中。"""
    return pd.DataFrame(
        [
            {
                "code": "600001",
                "name": "全中票",
                "industry": "银行",
                "price": 10.0,
                "pe_ttm": 6.0,
                "pb": 0.6,
                "pe_percentile_3y": 5.0,
                "pb_percentile_3y": 8.0,
                "debt_ratio": 55.0,
                "total_yield_pct": 6.0,
                "net_cash_to_cap_pct": 12.0,
                "ocf_per_share": 1.2,
                "roe_trend_3y": 1.5,
                "market_cap": 1e10,
                "amount": 1e8,
            },
            {
                "code": "600002",
                "name": "半中票",
                "industry": "食品饮料",
                "price": 20.0,
                "pe_ttm": 22.0,
                "pb": 3.5,
                "pe_percentile_3y": 25.0,
                "pb_percentile_3y": 40.0,
                "debt_ratio": 45.0,
                "total_yield_pct": 3.5,
                "net_cash_to_cap_pct": -5.0,
                "ocf_per_share": 0.8,
                "roe_trend_3y": -1.0,
                "market_cap": 2e10,
                "amount": 2e7,
            },
            {
                "code": "600003",
                "name": "ST退市票",
                "industry": "综合",
                "price": 5.0,
                "pe_ttm": 8.0,
                "pb": 1.0,
                "pe_percentile_3y": 10.0,
                "pb_percentile_3y": 10.0,
                "debt_ratio": 50.0,
                "total_yield_pct": 4.0,
                "net_cash_to_cap_pct": 5.0,
                "ocf_per_share": 0.5,
                "roe_trend_3y": 0.5,
                "market_cap": 5e9,
                "amount": 3e7,
            },
            {
                "code": "600004",
                "name": "停牌票",
                "industry": "综合",
                "price": 0.0,
                "pe_ttm": 8.0,
                "pb": 1.0,
                "pe_percentile_3y": 10.0,
                "pb_percentile_3y": 10.0,
                "debt_ratio": 50.0,
                "total_yield_pct": 4.0,
                "net_cash_to_cap_pct": 5.0,
                "ocf_per_share": 0.5,
                "roe_trend_3y": 0.5,
                "market_cap": 5e9,
                "amount": 1e6,
            },
            {
                "code": "600005",
                "name": "一条不中",
                "industry": "医药",
                "price": 30.0,
                "pe_ttm": 60.0,
                "pb": 9.0,
                "pe_percentile_3y": 95.0,
                "pb_percentile_3y": 95.0,
                "debt_ratio": 80.0,
                "total_yield_pct": 0.2,
                "net_cash_to_cap_pct": -30.0,
                "ocf_per_share": -0.5,
                "roe_trend_3y": -5.0,
                "market_cap": 3e10,
                "amount": 1e6,
            },
        ]
    )


def test_seed_defaults_is_idempotent():
    factory = _factory()
    with factory() as session:
        assert seed_defaults(session) == len(DEFAULT_CRITERIA)
        assert seed_defaults(session) == 0
        assert len(list_criteria(session)) == len(DEFAULT_CRITERIA)


def test_score_counts_hits_and_skips_missing_metrics():
    factory = _factory()
    with factory() as session:
        seed_defaults(session)
        criteria = list_criteria(session, enabled_only=True)
        scored = score_panel(_panel(), criteria)
        by_code = scored.set_index("code")
        assert by_code.loc["600001", "score"] == len(criteria)
        assert by_code.loc["600001", "total"] == len(criteria)
        assert "PE 三年分位低" in by_code.loc["600001", "hits"]
        # 半中票：PE 分位、负债率、股东回报、经营现金流，四条命中；成交额不够，流动性那条不中
        assert by_code.loc["600002", "score"] == 4
        assert by_code.loc["600005", "score"] == 0

        # 港股没有回购这一列：不参与打分，也不扣分
        hk = _panel().drop(columns=["total_yield_pct"])
        hk_scored = score_panel(hk, criteria).set_index("code")
        assert hk_scored.loc["600001", "total"] == len(criteria) - 1


def test_update_criterion_changes_threshold():
    factory = _factory()
    with factory() as session:
        seed_defaults(session)
        row = list_criteria(session)[0]
        payload = update_criterion(session, row.id, value=10.0, enabled=False)
        assert payload["value"] == 10.0
        assert payload["enabled"] is False
        assert len(list_criteria(session, enabled_only=True)) == len(DEFAULT_CRITERIA) - 1


def test_run_scan_ranks_and_drops_untradable():
    factory = _factory()
    with factory() as session:
        summary = run_scan(session, "A", panel=_panel(), scan_date="2026-12-13")
        assert summary["scanned"] == 5
        assert summary["kept"] == 2
        assert [row["code"] for row in summary["top"]] == ["600001", "600002"]
        assert summary["top"][0]["score"] == len(DEFAULT_CRITERIA)

        rows = list_candidates(session, scan_date="2026-12-13")
        assert [row["code"] for row in rows] == ["600001", "600002"]
        # 快照要带上卡片要用的数字
        assert rows[0]["snapshot"]["pe_percentile_3y"] == 5.0
        assert "pe_pct_low" in rows[0]["hits"]


def test_run_scan_twice_does_not_duplicate():
    factory = _factory()
    with factory() as session:
        run_scan(session, "A", panel=_panel(), scan_date="2026-12-13")
        run_scan(session, "A", panel=_panel(), scan_date="2026-12-13")
        assert session.scalar(select(func.count()).select_from(SentinelCandidate)) == 2


def test_ties_break_by_fallback_return_then_valuation():
    """同分不能按原始顺序排：兜底回报高的在前，再同就 PE 分位低的在前。"""
    factory = _factory()
    with factory() as session:
        seed_defaults(session)
        base = _panel().iloc[1].to_dict()
        rows = []
        for code, name, yield_pct, pe_pct in (
            ("600101", "回报低", 2.0, 5.0),
            ("600102", "回报高估值贵", 8.0, 25.0),
            ("600103", "回报高估值便宜", 8.0, 5.0),
        ):
            row = dict(base)
            row.update(
                {
                    "code": code,
                    "name": name,
                    "total_yield_pct": yield_pct,
                    "pe_percentile_3y": pe_pct,
                }
            )
            rows.append(row)
        summary = run_scan(session, "A", panel=pd.DataFrame(rows), scan_date="2026-12-13")
        assert [row["code"] for row in summary["top"]] == ["600103", "600102", "600101"]


def test_list_candidates_defaults_to_latest_scan_date():
    """不带日期只给最新一次：两天的 rank 会撞，混着返回会让今天的名单被挤掉。"""
    factory = _factory()
    with factory() as session:
        run_scan(session, "A", panel=_panel(), scan_date="2026-12-12")
        run_scan(session, "A", panel=_panel(), scan_date="2026-12-13")
        rows = list_candidates(session, market="A", limit=10)
        assert {row["scan_date"] for row in rows} == {"2026-12-13"}
        assert len(rows) == 2


def test_all_market_paging_keeps_both_boards_on_their_own_dates():
    """A 股和港股不是同一天扫的：合并分页两边都要在场，页码切出来的行也要对得上。"""
    factory = _factory()
    with factory() as session:
        for rank, (code, day) in enumerate(
            [("600001", "2026-12-13"), ("600002", "2026-12-13"), ("600003", "2026-12-13")],
            start=1,
        ):
            session.add(
                SentinelCandidate(
                    scan_date=day, market="A", code=code, name=f"A{code}", rank=rank, total=3
                )
            )
        for rank, code in enumerate(["00700", "00941"], start=1):
            session.add(
                SentinelCandidate(
                    scan_date="2026-12-12",
                    market="HK",
                    code=code,
                    name=f"H{code}",
                    rank=rank,
                    total=2,
                )
            )
        session.commit()

        first = candidates_page(session, market="ALL", limit=2, offset=0)
        # 合计 5 只：把港股的日期也带上，不然只剩 A 股那 3 只
        assert first["total"] == 5
        assert [row["code"] for row in first["items"]] == ["600001", "600002"]

        # A 股在前、港股在后；翻到第二页不能重复也不能漏
        second = candidates_page(session, market="ALL", limit=2, offset=2)
        assert [row["code"] for row in second["items"]] == ["600003", "00700"]
        tail = candidates_page(session, market="ALL", limit=2, offset=4)
        assert [row["code"] for row in tail["items"]] == ["00941"]


def test_scan_date_follows_app_timezone(monkeypatch):
    """容器是 UTC：扫描日期要按应用时区算，否则北京时间凌晨的扫描会被标成前一天。"""
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo

    import stock_agent.config as config
    from stock_agent.criteria import _today

    monkeypatch.setattr(
        config, "get_settings", lambda: SimpleNamespace(app_timezone="Pacific/Kiritimati")
    )
    assert _today() == datetime.now(ZoneInfo("Pacific/Kiritimati")).date().isoformat()


def test_update_criterion_rejects_bad_operator():
    factory = _factory()
    with factory() as session:
        seed_defaults(session)
        row = list_criteria(session)[0]
        try:
            update_criterion(session, row.id, op="between")
        except CriterionError as exc:
            assert "比较方式" in str(exc)
        else:  # pragma: no cover - 走到这里说明校验漏了
            raise AssertionError("非法比较方式应该被拒绝")
