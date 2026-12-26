"""证据层的测试：哪个维度该进排序，由我自己的判断算出来。

要卡住的三件事：
- 只有买入时点的证据能进排序，今天面板的整行永远只展示；
- 证据少于 3 只、或区间含 0.5，不进排序；
- A 股和港股分开算，同一列名不混在一份统计里。
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import evidence, snapshots, web
from stock_agent.database import (
    Base,
    FeatureCatalog,
    FeatureEvidence,
    get_db,
)


def _factory() -> sessionmaker:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _panel(count: int = 60, *, start: float = 1.0) -> pd.DataFrame:
    """全市场面板：pe_ttm 从 start 开始一路上升，pb 同理。"""
    return pd.DataFrame(
        [
            {
                "code": f"{index:06d}",
                "name": f"票{index}",
                "industry": "工业金属",
                "price": 10.0 + index,
                "pe_ttm": start + index,
                "pb": start + index / 10,
                "amount": 1e8,
            }
            for index in range(count)
        ]
    )


def _buy(
    session,
    code: str,
    *,
    market: str = "A",
    source: str = snapshots.BACKFILL_VALUATION,
    event_date: str = "2026-03-03",
    **features,
) -> None:
    snapshots.record_snapshot(
        session,
        market=market,
        code=code,
        name=f"票{code}",
        trigger="trade",
        action="buy",
        event_date=event_date,
        features=features or {"pe_ttm": 0.5},
        features_source=source,
    )


def _dismiss(
    session, code: str, *, market: str = "A", event_date: str = "2026-12-01", **features
) -> None:
    """我否掉一只票：和买入一样落一条快照，来源是「否决当时」的值。"""
    snapshots.record_snapshot(
        session,
        market=market,
        code=code,
        name=f"票{code}",
        trigger="candidate",
        action="dismiss",
        event_date=event_date,
        features=features or {"pe_ttm": 1000.0},
        features_source=snapshots.LIVE,
    )


def test_auc_is_one_when_perfectly_separated() -> None:
    # AUC = 随便挑一个我买的、一个市场上的，我买的更大 的概率
    assert evidence._auc([10.0, 20.0], [1.0, 2.0, 3.0]) == 1.0
    assert evidence._auc([1.0, 2.0], [10.0, 20.0, 30.0]) == 0.0


def test_auc_treats_ties_as_half() -> None:
    """数值一样就按 0.5 计：AUC 只看顺序。"""
    assert evidence._auc([5.0], [5.0, 5.0, 5.0, 5.0]) == 0.5


def test_compute_writes_one_row_per_market_source_and_dim() -> None:
    factory = _factory()
    with factory() as session:
        _buy(session, "000001", pe_ttm=0.5, pb=0.1)
        _buy(session, "000002", pe_ttm=0.6, pb=0.2)
        _buy(session, "000003", pe_ttm=0.7, pb=0.3)
        result = evidence.compute(session, panels={"A": _panel()})
        assert result["version"] == 1
        rows = session.scalars(
            select(FeatureEvidence).where(FeatureEvidence.source == evidence.SOURCE_BUY)
        ).all()
        assert {row.dim for row in rows} == {"pe_ttm", "pb"}
        assert all(row.market == "A" for row in rows)
        assert all(row.n_evidence == 3 for row in rows)


def test_only_buy_time_evidence_can_rank() -> None:
    """今天面板的整行也分得开，但那是今天的样子，不能进排序。"""
    factory = _factory()
    with factory() as session:
        for index, code in enumerate(("000001", "000002", "000003")):
            _buy(session, code, pe_ttm=0.5 + index / 10)
        for index, code in enumerate(("000011", "000012", "000013")):
            _buy(
                session,
                code,
                source=snapshots.BACKFILL_TODAY,
                pe_ttm=0.5 + index / 10,
            )
        evidence.compute(session, panels={"A": _panel()})
        rows = session.scalars(select(FeatureEvidence)).all()
        by_source = {row.source: row for row in rows}
        assert by_source[evidence.SOURCE_BUY].usable is True
        assert by_source[evidence.SOURCE_TODAY].usable is False


def test_two_stocks_are_not_enough() -> None:
    factory = _factory()
    with factory() as session:
        _buy(session, "000001", pe_ttm=0.5)
        _buy(session, "000002", pe_ttm=0.6)
        evidence.compute(session, panels={"A": _panel()})
        row = session.scalar(select(FeatureEvidence))
        assert row.n_evidence == 2
        assert row.usable is False


def test_single_stock_has_no_discrimination() -> None:
    """一只票的 AUC 不是 0 就是 1：不算区分度，只留中位数。"""
    factory = _factory()
    with factory() as session:
        _buy(session, "000001", pe_ttm=0.5)
        evidence.compute(session, panels={"A": _panel()})
        row = session.scalar(select(FeatureEvidence))
        assert row.n_evidence == 1
        assert row.discrimination is None
        assert row.ci_low is None
        assert row.usable is False


def test_overlapping_values_are_not_usable() -> None:
    """我买的落在市场中间：分不开，区间含 0.5，只展示。"""
    factory = _factory()
    with factory() as session:
        _buy(session, "000001", pe_ttm=30.0)
        _buy(session, "000002", pe_ttm=31.0)
        _buy(session, "000003", pe_ttm=32.0)
        evidence.compute(session, panels={"A": _panel()})
        row = session.scalar(select(FeatureEvidence))
        assert row.ci_low <= 0.5 <= row.ci_high
        assert row.usable is False


def test_markets_are_not_mixed() -> None:
    """A 股和港股同一列名的定义不同：分开算，各自拿自己的市场比。"""
    factory = _factory()
    with factory() as session:
        for index, code in enumerate(("000001", "000002", "000003")):
            _buy(session, code, pe_ttm=0.5 + index / 10)
        for index, code in enumerate(("00001", "00002", "00003")):
            _buy(session, code, market="HK", pe_ttm=500.0 + index)
        evidence.compute(
            session,
            panels={"A": _panel(), "HK": _panel(start=400.0)},
        )
        rows = session.scalars(
            select(FeatureEvidence).where(FeatureEvidence.dim == "pe_ttm")
        ).all()
        by_market = {row.market: row for row in rows}
        assert by_market["A"].my_median < 10
        assert by_market["HK"].my_median > 400


def test_trade_price_is_not_a_feature() -> None:
    """成交价是那笔交易的事实，不是这只票的特征。"""
    factory = _factory()
    with factory() as session:
        for index, code in enumerate(("000001", "000002", "000003")):
            _buy(session, code, pe_ttm=0.5 + index / 10, price=19.9)
        evidence.compute(session, panels={"A": _panel()})
        assert "price" not in {
            row.dim for row in session.scalars(select(FeatureEvidence)).all()
        }


def test_repeated_buys_count_as_one_stock() -> None:
    """同一只票买三次是一条证据，不是三条。"""
    factory = _factory()
    with factory() as session:
        for day in ("2026-03-03", "2026-04-03", "2026-05-03"):
            _buy(session, "000001", event_date=day, pe_ttm=0.5)
        _buy(session, "000002", pe_ttm=0.6)
        _buy(session, "000003", pe_ttm=0.7)
        evidence.compute(session, panels={"A": _panel()})
        row = session.scalar(select(FeatureEvidence))
        assert row.n_evidence == 3
        assert row.last_seen == "2026-05-03"


def test_sells_and_dismisses_are_not_positives() -> None:
    factory = _factory()
    with factory() as session:
        _buy(session, "000001", pe_ttm=0.5)
        snapshots.record_snapshot(
            session,
            market="A",
            code="000009",
            trigger="trade",
            action="sell",
            event_date="2026-03-03",
            features={"pe_ttm": 0.4},
            features_source=snapshots.BACKFILL_VALUATION,
        )
        evidence.compute(session, panels={"A": _panel()})
        row = session.scalar(select(FeatureEvidence))
        assert row.n_evidence == 1


def test_labels_come_from_the_catalog() -> None:
    factory = _factory()
    with factory() as session:
        session.add(
            FeatureCatalog(market="A", key="pe_ttm", label="市盈率(TTM)", unit="倍")
        )
        session.commit()
        _buy(session, "000001", pe_ttm=0.5)
        evidence.compute(session, panels={"A": _panel()})
        payload = evidence.latest(session)
        row = next(item for item in payload["rows"] if item["dim"] == "pe_ttm")
        assert row["label"] == "市盈率(TTM)"
        assert row["unit"] == "倍"


def test_latest_puts_usable_first_and_can_limit() -> None:
    factory = _factory()
    with factory() as session:
        _buy(session, "000001", pe_ttm=0.5, pb=1.0)
        _buy(session, "000002", pe_ttm=0.6, pb=1.1)
        _buy(session, "000003", pe_ttm=0.7, pb=1.2)
        evidence.compute(session, panels={"A": _panel()})
        payload = evidence.latest(session, limit=1)
        assert payload["total"] == 2
        assert len(payload["rows"]) == 1
        assert payload["rows"][0]["usable"] is True


def test_no_panel_means_no_new_version() -> None:
    """容器刚重启、面板还没建：今天先不算，别写一版空证据。"""
    factory = _factory()
    with factory() as session:
        assert evidence.compute(session, panels={}) == {"skipped": "no panel"}
        assert session.scalars(select(FeatureEvidence)).all() == []


@pytest.fixture()
def client(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'evidence.db'}",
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

    web.app.dependency_overrides[get_db] = override_db
    yield TestClient(web.app), factory
    web.app.dependency_overrides.clear()


def test_profile_api_carries_the_evidence(client) -> None:
    api, factory = client
    with factory() as session:
        _buy(session, "000001", pe_ttm=0.5)
        _buy(session, "000002", pe_ttm=0.6)
        _buy(session, "000003", pe_ttm=0.7)
        evidence.compute(session, panels={"A": _panel()})

    profile = api.get("/api/preferences/profile")
    assert profile.status_code == 200
    payload = profile.json()["evidence"]
    assert payload["version"] == 1
    assert payload["usable"] >= 1
    assert payload["rows"]

    full = api.get("/api/evidence")
    assert full.status_code == 200
    assert full.json()["total"] == payload["total"]


# --------------------------------------------------------------------------- #
# 时间衰减：越远的判断越轻，但不会因为旧就被当成不存在
# --------------------------------------------------------------------------- #


def test_decay_halves_after_one_year() -> None:
    today = date(2026, 12, 13)
    assert evidence._decay("2026-12-13", today) == 1.0
    assert evidence._decay("2025-12-13", today) == pytest.approx(0.5)
    assert evidence._decay("2024-12-13", today) == pytest.approx(0.25)
    # 日期读不出来给满权重：宁可当新的，也不因为一行坏数据抹掉判断
    assert evidence._decay("", today) == 1.0
    # 半衰期 0 = 不衰减
    assert evidence._decay("2025-12-13", today, 0) == 1.0


def test_equal_weights_match_the_plain_auc() -> None:
    """等权时必须和原来的算法一模一样，否则就是悄悄改了旧口径。"""
    positives = [1.0, 5.0, 9.0]
    negatives = [2.0, 4.0, 6.0, 8.0]
    assert evidence._auc(positives, negatives, [1.0, 1.0, 1.0]) == evidence._auc(
        positives, negatives
    )


def test_recent_buys_carry_more_weight() -> None:
    """三笔判断里最新那笔说「高 PE 像我」：它重，结论就该跟着它走。"""
    positives = [1.0, 1.0, 99.0]
    negatives = [50.0]
    recent = evidence._auc(positives, negatives, [0.1, 0.1, 1.0])
    old = evidence._auc(positives, negatives, [1.0, 1.0, 0.1])
    assert recent > old


def test_decay_reaches_the_evidence_number() -> None:
    """老的那笔说低 PE、新的那笔说高 PE：衰减后区分度必须被拉到一边。"""
    factory = _factory()
    with factory() as session:
        _buy(session, "000001", event_date="2025-01-01", pe_ttm=0.1)
        _buy(session, "000002", event_date="2026-12-01", pe_ttm=1000.0)
        evidence.compute(session, panels={"A": _panel()})
        row = session.scalar(select(FeatureEvidence))
        # 等权算出来正好是 0.5（一笔在下面一笔在上面），加权后不可能还是 0.5
        assert abs((row.discrimination or 0.5) - 0.5) > 0.1
        assert row.decay_half_life == evidence.HALF_LIFE_DAYS


# --------------------------------------------------------------------------- #
# 反例：我自己否掉的票，当否决票用，不当权重用
# --------------------------------------------------------------------------- #


def test_my_dismissals_are_counted_as_the_counterexample() -> None:
    factory = _factory()
    with factory() as session:
        for index, code in enumerate(("000001", "000002", "000003")):
            _buy(session, code, pe_ttm=0.1 + index / 10)
        for index in range(5):
            _dismiss(session, f"00010{index}", pe_ttm=1000.0 + index)
        evidence.compute(session, panels={"A": _panel()})
        row = session.scalar(select(FeatureEvidence))
        assert row.n_negative == 5
        # 我买的都在下面、我否掉的都在上面：反例和全市场同一个方向
        assert row.negative_discrimination == 0.0
        assert row.usable is True


def test_contrary_dismissals_block_ranking() -> None:
    """全市场说我买的高，我自己否掉的说我买的低——反例明确反对就不许进排序。"""
    factory = _factory()
    with factory() as session:
        for index, code in enumerate(("000001", "000002", "000003")):
            # 买在最低端：对全市场 AUC = 0（越小越像我）
            _buy(session, code, pe_ttm=1.0 + index / 10)
        for index in range(5):
            # 我否掉的比买的还低：对反例 AUC = 1（越大越像我）——方向正好相反
            _dismiss(session, f"00010{index}", pe_ttm=0.01 + index / 1000)
        evidence.compute(session, panels={"A": _panel()})
        row = session.scalar(select(FeatureEvidence))
        assert row.ci_high < 0.5
        assert row.negative_ci_low > 0.5
        assert row.usable is False


def test_too_few_dismissals_are_only_counted() -> None:
    """只否掉两只算不出反例证据：记下个数，但不拿它当结论。"""
    factory = _factory()
    with factory() as session:
        for index, code in enumerate(("000001", "000002", "000003")):
            _buy(session, code, pe_ttm=0.1 + index / 10)
        _dismiss(session, "000101", pe_ttm=1000.0)
        _dismiss(session, "000102", pe_ttm=1001.0)
        evidence.compute(session, panels={"A": _panel()})
        row = session.scalar(select(FeatureEvidence))
        assert row.n_negative == 2
        assert row.negative_discrimination is None
        assert row.usable is True


def test_dismissals_do_not_cross_markets() -> None:
    factory = _factory()
    with factory() as session:
        for index, code in enumerate(("000001", "000002", "000003")):
            _buy(session, code, pe_ttm=0.1 + index / 10)
        # 港股我买过三只：没有买入就没这条证据，反例也就无处可挂
        for index, code in enumerate(("00001", "00002", "00003")):
            _buy(session, code, market="HK", pe_ttm=0.1 + index / 10)
        for index in range(5):
            _dismiss(session, f"0000{index}1", market="HK", pe_ttm=1000.0 + index)
        evidence.compute(session, panels={"A": _panel(), "HK": _panel(start=400.0)})
        rows = session.scalars(
            select(FeatureEvidence).where(FeatureEvidence.dim == "pe_ttm")
        ).all()
        by_market = {row.market: row for row in rows}
        assert by_market["A"].n_negative == 0
        assert by_market["HK"].n_negative == 5
