"""「像你买过的」这一层的测试。

要点：
- 像我买过的排前面，不像的排后面；
- 缺指标不当成 0（港股没有负债率，不能因此判它不像）；
- 我否过的票当负样本：像它的直接砍半；
- 两条通道并存：智能体按风格排，用户自己筛的按口径命中排。
"""

from __future__ import annotations

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import criteria, style
from stock_agent.criteria import list_candidates, run_scan, seed_defaults
from stock_agent.database import (
    Base,
    PositionSnapshot,
    PreferenceNote,
    StyleProfile,
    Trade,
)


def _factory() -> sessionmaker:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _row(
    code: str,
    *,
    pe: float = 6.0,
    pb: float = 0.6,
    dividend: float = 5.0,
    pe_pct: float = 5.0,
    pb_pct: float = 8.0,
    roe_trend: float = 1.5,
    cap: float = 1e10,
    amount: float = 1e8,
    debt: float = 55.0,
    total_yield: float = 5.0,
    net_cash: float = 12.0,
    ocf: float = 1.2,
) -> dict:
    return {
        "code": code,
        "name": f"票{code}",
        "industry": "工业金属",
        "price": 10.0,
        "pe_ttm": pe,
        "pb": pb,
        "dividend_yield_pct": dividend,
        "pe_percentile_3y": pe_pct,
        "pb_percentile_3y": pb_pct,
        "roe_trend_3y": roe_trend,
        "market_cap": cap,
        "amount": amount,
        "debt_ratio": debt,
        "total_yield_pct": total_yield,
        "net_cash_to_cap_pct": net_cash,
        "ocf_per_share": ocf,
    }


def _panel() -> pd.DataFrame:
    return pd.DataFrame(
        [
            # 我买过的两只
            _row("600001"),
            _row("600005", pe=8.0, pb=0.8, dividend=4.0, pe_pct=12.0, pb_pct=15.0,
                 roe_trend=0.5, cap=2e10, amount=3e8, debt=50.0, total_yield=4.5,
                 net_cash=8.0, ocf=1.0),
            # 口径全中，但长得不像我买的：市值大了一个量级
            _row("600002", pe=12.0, pb=2.5, dividend=4.5, pe_pct=20.0, pb_pct=25.0,
                 roe_trend=1.0, cap=5e11, amount=1e9, total_yield=4.5, net_cash=8.0),
            # 长得像，但口径只中一半
            _row("600003", pe=7.0, pb=0.7, dividend=5.5, pe_pct=8.0, pb_pct=10.0,
                 roe_trend=1.2, cap=1.2e10, amount=1.2e8, debt=90.0, total_yield=0.5,
                 net_cash=-50.0, ocf=-1.0),
        ]
    )


def _scores(
    panel: pd.DataFrame,
    samples: list[dict],
    negatives: list[dict] | None = None,
    market: str = "A",
) -> dict[str, float]:
    """按代码取值：面板的索引是位置，测试里按代码找更清楚。"""
    frame = style.score_panel(panel, samples, negatives or [], market)
    return {
        str(code): float(value)
        for code, value in zip(panel["code"], frame["style_score"], strict=False)
    }


def _buy(session, code: str) -> None:
    session.add(
        Trade(
            market="A",
            code=code,
            name=f"票{code}",
            side="buy",
            trade_date="2025-11-01",
            price=10.0,
            shares=1000.0,
            amount=10000.0,
            source="manual",
        )
    )
    session.commit()


def test_similarity_prefers_stocks_like_my_buys() -> None:
    panel = _panel()
    samples = [
        style.samples_from_panel(panel, {("A", "600001"), ("A", "600005")}, "A")[0],
        style.samples_from_panel(panel, {("A", "600001"), ("A", "600005")}, "A")[1],
    ]
    scores = _scores(panel, samples)
    # 长得像的那只排在前，口径全中但市值大一个量级的垫底
    assert scores["600003"] > scores["600002"]
    # 我自己买过的票不和自己比：比出来的只能是「像另一笔买过的」
    frame = style.score_panel(panel, samples, [], "A")
    matches = dict(zip(panel["code"], frame["style_match"], strict=False))
    assert matches["600001"] == "票600005"
    assert scores["600001"] < 100


def test_a_stock_is_not_compared_with_itself() -> None:
    """我买过的票不能「最像我自己」。

    自比的话距离是 0、满分 100，榜首永远是我已经买过的那只——
    那是身份，不是相似度，卡片上写出来等于没说。
    """
    panel = _panel()
    samples = style.samples_from_panel(panel, {("A", "600001"), ("A", "600005")}, "A")
    frame = style.score_panel(panel, samples, [], "A")
    matches = dict(zip(panel["code"], frame["style_match"], strict=False))
    scores = dict(zip(panel["code"], frame["style_score"], strict=False))
    assert matches["600001"] == "票600005"
    assert matches["600005"] == "票600001"
    assert scores["600001"] < 100
    assert scores["600005"] < 100


def test_missing_metrics_do_not_count_as_zero() -> None:
    """港股没有负债率：不能因为缺这一项就判它不像我买的。"""
    samples = [
        {"market": "A", "code": "1", "pe_ttm": 6.0, "pb": 0.6},
        {"market": "A", "code": "2", "pe_ttm": 8.0, "pb": 0.8},
    ]
    stats = style._scale(samples)
    full = {"market": "A", "code": "3", "pe_ttm": 7.0, "pb": 0.7, "debt_ratio": 90.0}
    partial = {"market": "A", "code": "4", "pe_ttm": 7.0, "pb": 0.7}
    assert style._distance(full, samples[0], stats) == style._distance(
        partial, samples[0], stats
    )


def test_rejected_stock_is_pushed_down() -> None:
    """我否过的票当负样本：像它的直接砍半。"""
    panel = _panel()
    samples = style.samples_from_panel(panel, {("A", "600001"), ("A", "600005")}, "A")
    negative = [{"market": "A", "code": "600003", "pe_ttm": 7.0, "pb": 0.7,
                 "dividend_yield_pct": 5.5, "pe_percentile_3y": 8.0,
                 "pb_percentile_3y": 10.0, "roe_trend_3y": 1.2,
                 "market_cap": 1.2e10, "amount": 1.2e8}]
    plain = _scores(panel, samples)
    with_negative = _scores(panel, samples, negative)
    assert with_negative["600003"] < plain["600003"]
    assert with_negative["600003"] == pytest.approx(plain["600003"] / 2, rel=0.01)


def test_profile_summary_reads_like_a_person() -> None:
    panel = _panel()
    samples = style.samples_from_panel(panel, {("A", "600001"), ("A", "600005")}, "A")
    summary = style.profile_summary(samples, {"港股": 20, "A 股": 1})
    joined = " ".join(summary)
    assert "PB" in joined
    assert "股息率" in joined
    assert "市值" in joined
    assert "港股 20 笔" in joined


def test_two_channels_order_differently() -> None:
    """智能体按像不像我买过的排；用户自己筛的那条路按口径命中排。"""
    factory = _factory()
    with factory() as session:
        seed_defaults(session)
        _buy(session, "600001")
        _buy(session, "600005")
        run_scan(session, "A", panel=_panel(), scan_date="2026-12-13", limit=10)

        agent = list_candidates(session, market="A", limit=10, mode="agent")
        criteria = list_candidates(session, market="A", limit=10, mode="criteria")
        assert agent and criteria
        agent_codes = [item["code"] for item in agent]
        criteria_codes = [item["code"] for item in criteria]
        # 口径全中的那只在智能体这一路垫底，在口径那一路排前面
        assert agent_codes.index("600002") > criteria_codes.index("600002")
        # 风格分要真的落在数据里，页面才显示得出来
        assert any(item["style_score"] > 0 for item in agent)


def test_profile_completes_the_missing_market(monkeypatch) -> None:
    """另一个市场的样本没缓存时要现建那个市场的面板补上。

    不补的话尺度算不出来，全部 0 分——扫一遍等于白扫。
    """
    factory = _factory()
    with factory() as session:
        seed_defaults(session)
        _buy(session, "600001")
        _buy(session, "600005")
        session.add(
            Trade(
                market="HK",
                code="00700",
                name="腾讯",
                side="buy",
                trade_date="2025-11-01",
                price=100.0,
                shares=100.0,
                amount=10000.0,
                source="manual",
            )
        )
        session.commit()

        hk_panel = pd.DataFrame([_row("00700")])

        def fake_hk_panel():
            return hk_panel, {}

        monkeypatch.setattr("stock_agent.criteria.build_hk_panel", fake_hk_panel)
        profile = criteria._style_profile(session, _panel(), "A")
        assert any(sample["market"] == "HK" for sample in profile["samples"])


def test_held_stocks_are_not_recommended_again() -> None:
    """已经在手里的票不进推荐：推荐是新主意。"""
    factory = _factory()
    with factory() as session:
        seed_defaults(session)
        _buy(session, "600001")
        _buy(session, "600005")
        session.add(
            PositionSnapshot(
                market="A",
                code="600001",
                name="票600001",
                shares=1000.0,
                cost_price=10.0,
                market_value=10000.0,
                as_of="2026-12-13",
                source="tzzb",
            )
        )
        session.commit()
        run_scan(session, "A", panel=_panel(), scan_date="2026-12-13", limit=10)
        codes = [item["code"] for item in list_candidates(session, market="A", limit=10)]
        assert "600001" not in codes
        assert "600005" in codes


def test_snapshot_does_not_keep_missing_value_sentinels() -> None:
    """-999 是「没算出来」，不能当 -999% 显示给用户。"""
    row = pd.Series({"pe_ttm": 6.0, "total_yield_pct": -999.0, "price": 10.0})
    snapshot = criteria._snapshot(row)
    assert "total_yield_pct" not in snapshot
    assert snapshot["pe_ttm"] == 6.0


def test_loaded_profile_summary_is_always_a_list() -> None:
    """摘要必须是数组：前端按数组用，返回字符串会让整页白掉。"""
    factory = _factory()
    with factory() as session:
        seed_defaults(session)
        _buy(session, "600001")
        _buy(session, "600005")
        run_scan(session, "A", panel=_panel(), scan_date="2026-12-13", limit=10)
        cached = style.load_profile(session)
        assert isinstance(cached["summary"], list)
        assert cached["summary"]

        # 老行只有拼好的文本，也要能拆回数组
        session.query(StyleProfile).delete()
        session.add(StyleProfile(samples_count=1, summary="一 · 二", payload_json="{}"))
        session.commit()
        legacy = style.load_profile(session)
        assert legacy["summary"] == ["一", "二"]


def test_profile_is_saved_after_scan() -> None:
    """画像算完要存下来：页面要秒开，不能每次现建面板。"""
    factory = _factory()
    with factory() as session:
        seed_defaults(session)
        _buy(session, "600001")
        _buy(session, "600005")
        run_scan(session, "A", panel=_panel(), scan_date="2026-12-13", limit=10)
        cached = style.load_profile(session)
        assert cached["samples"]
        assert cached["summary"]


def test_negative_samples_come_from_my_corrections() -> None:
    factory = _factory()
    with factory() as session:
        session.add(
            PreferenceNote(
                market="A",
                code="600003",
                name="票600003",
                industry="工业金属",
                reason="other",
                text="这类我不要",
                snapshot_json='{"pe_ttm": 7.0, "pb": 0.7, "market_cap": 12000000000}',
                source="candidate",
            )
        )
        session.commit()
        negatives = style.negative_samples(session)
        assert len(negatives) == 1
        assert negatives[0]["code"] == "600003"
        assert negatives[0]["pb"] == 0.7
