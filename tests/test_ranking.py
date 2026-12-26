"""排序层的测试：灰度期间只算分、只回放，不动今天页的顺序。

要卡住的四件事：
- 权重只从证据来（|AUC-0.5|），没进排序的维度不给发言权；
- 缺的维度不记 0 分，全缺就是「不知道」而不是「0 分」；
- 留一法真的把被留出的那只排除在外，不是拿它自己的证据给它打分；
- 回放不写候选表——灰度期间今天页的顺序必须一模一样。
"""

from __future__ import annotations

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import evidence, ranking, snapshots, web
from stock_agent.database import (
    Base,
    FeatureEvidence,
    PositionSnapshot,
    RankingReplay,
    SentinelCandidate,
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


def _panel(count: int = 60, *, start: float = 1.0, amount: float = 1e8) -> pd.DataFrame:
    """全市场面板：pe_ttm 从 start 开始一路上升，pb 同理。"""
    return pd.DataFrame(
        [
            {
                "code": f"{index:06d}",
                "name": f"票{index}",
                "industry": "工业金属",
                "price": 10.0 + index,
                # 面板里 0 号票也能买：买的票要落在面板里才排得上名
                "pe_ttm": start + index,
                "pb": start + index / 10,
                "amount": 0.0 if index == 0 else amount,
            }
            for index in range(count)
        ]
    )


def _buy(session, code: str, *, market: str = "A", event_date: str = "2026-03-03", **features):
    snapshots.record_snapshot(
        session,
        market=market,
        code=code,
        name=f"票{code}",
        trigger="trade",
        action="buy",
        event_date=event_date,
        features=features or {"pe_ttm": 0.5},
        features_source=snapshots.BACKFILL_VALUATION,
    )
    # 旧打分从持仓/交易里取样本：不给它样本，旧分全是 0，名次没法比
    session.add(
        PositionSnapshot(
            market=market,
            code=code,
            name=f"票{code}",
            shares=100.0,
            as_of="2026-03-03",
            source="test",
        )
    )
    session.commit()


def _evidence_row(*, dim="pe_ttm", auc=0.7, usable=True, market="A") -> FeatureEvidence:
    return FeatureEvidence(
        version=1,
        dim=dim,
        market=market,
        source=evidence.SOURCE_BUY,
        direction="high",
        discrimination=auc,
        n_evidence=4,
        usable=usable,
    )


def test_weights_come_from_discrimination() -> None:
    """权重就是 |AUC-0.5|：没有手写的权重表。"""
    dims = ranking.dim_weights(
        [
            _evidence_row(dim="pe_ttm", auc=0.9),
            _evidence_row(dim="pb", auc=0.6),
            _evidence_row(dim="roe", auc=0.5),
        ]
    )
    assert [dim.dim for dim in dims] == ["pe_ttm", "pb", "roe"]
    assert dims[0].weight == 0.4
    assert dims[1].weight == 0.1
    assert dims[2].weight == 0.0
    assert all(dim.direction == 1 for dim in dims)


def test_direction_follows_the_auc_sign() -> None:
    dims = ranking.dim_weights([_evidence_row(auc=0.2)])
    assert dims[0].direction == -1
    assert dims[0].weight == 0.3


def test_unusable_evidence_has_no_say() -> None:
    assert ranking.dim_weights([_evidence_row(usable=False)]) == []
    assert ranking.dim_weights([_evidence_row(auc=None)]) == []


def test_score_uses_percentile_and_direction() -> None:
    frame = pd.DataFrame({"code": ["1", "2", "3"], "pe_ttm": [1.0, 2.0, 3.0]})
    high = ranking.score_frame(frame, [ranking.DimWeight("pe_ttm", 0.2, 1)])
    low = ranking.score_frame(frame, [ranking.DimWeight("pe_ttm", 0.2, -1)])
    assert high.iloc[2] > high.iloc[0]
    assert low.iloc[2] < low.iloc[0]
    # 分位数在 0~1 之间：大票不会被拉成一个巨大的数
    assert 0.0 <= high.min() and high.max() <= 1.0


def test_missing_dimension_is_not_a_zero() -> None:
    """缺一个维度，分只从算得出来的那部分来；全缺就是 NaN，不是 0。"""
    frame = pd.DataFrame(
        {"code": ["1", "2", "3"], "pe_ttm": [1.0, 2.0, 3.0], "pb": [None, None, None]}
    )
    dims = [
        ranking.DimWeight("pe_ttm", 0.2, 1),
        ranking.DimWeight("pb", 0.2, 1),
    ]
    score = ranking.score_frame(frame, dims)
    assert score.notna().all()
    assert score.iloc[2] > score.iloc[0]
    # 一个维度都没有 → 不知道，不是 0 分
    assert ranking.score_frame(frame, []).isna().all()
    assert ranking.score_frame(frame, [ranking.DimWeight("turnover_pct", 0.3, 1)]).isna().all()


def test_fold_evidence_needs_three_stocks() -> None:
    """门槛和 evidence.compute 一样：两只票建不出一版证据。"""
    panel = _panel()
    two = [("2026-03-03", {"pe_ttm": 0.1}), ("2026-03-03", {"pe_ttm": 0.2})]
    assert ranking._dims_from_features(two, panel, __import__("random").Random(1)) == []


def test_leave_one_out_really_leaves_the_stock_out() -> None:
    """把那只离群的票留出去，方向就反过来——说明它没参与自己的证据。"""
    factory = _factory()
    with factory() as session:
        # 三只贴着地板（低于全市场），一只在天上（高于全市场）
        _buy(session, "000001", pe_ttm=0.1)
        _buy(session, "000002", pe_ttm=0.2)
        _buy(session, "000003", pe_ttm=0.3)
        _buy(session, "000004", pe_ttm=1000.0)
        evidence.compute(session, panels={"A": _panel()})
        result = ranking.replay(session, panels={"A": _panel()})
        market = result["markets"][0]
        assert market["folds"] == 4
        by_code = {stock["code"]: stock for stock in market["stocks"]}
        # 留出天上那只：只剩三只贴地板的 → 越大越不像我买的
        outlier = by_code["000004"]["dims"]
        pe = next(item for item in outlier if item["dim"] == "pe_ttm")
        assert pe["direction"] == -1
        # 留出贴地板的那只：天上那只还在样本里，分不开，不进排序
        assert all(item["dim"] != "pe_ttm" for item in by_code["000001"]["dims"])


def test_replay_cannot_leave_one_out_with_too_few_buys() -> None:
    factory = _factory()
    with factory() as session:
        for code in ("000001", "000002", "000003"):
            _buy(session, code, pe_ttm=0.5)
        evidence.compute(session, panels={"A": _panel()})
        result = ranking.replay(session, panels={"A": _panel()})
        market = result["markets"][0]
        assert "skipped" in market
        assert "3 只" in market["skipped"]
        assert "stocks" not in market


def test_views_cover_what_production_would_push() -> None:
    """两套宇宙：买得动的那批装着生产实际会推的票，全市场那套票更全。"""
    factory = _factory()
    with factory() as session:
        for code in ("000001", "000002", "000003", "000004"):
            _buy(session, code, pe_ttm=0.5)
        evidence.compute(session, panels={"A": _panel()})
        result = ranking.replay(session, panels={"A": _panel()})
        views = {item["key"]: item for item in result["markets"][0]["views"]}
        assert views[ranking.VIEW_LIQUID]["size"] == 59  # 0 号票成交额是 0，买不动
        assert views[ranking.VIEW_ALL]["size"] == 60
        # 000000 不在任何一折的样本里：它只是面板上的票
        assert views[ranking.VIEW_LIQUID]["folds"] == 4


def test_medians_are_compared_on_the_same_stocks() -> None:
    """缺一套名次的那只整对都不算：中位名次必须同底，不能各算各的。"""
    stocks = [
        {"views": {"liquid": {"old_rank": 1.0, "new_rank": 15.0}}},
        {"views": {"liquid": {"old_rank": 3.0, "new_rank": 17.0}}},
        {"views": {"liquid": {"old_rank": 2.0, "new_rank": None}}},
        {"views": {"liquid": {"old_rank": None, "new_rank": 1.0}}},
    ]
    summary = ranking._view_summary(ranking.VIEW_LIQUID, 50, stocks, len(stocks))
    assert summary["folds"] == 4
    assert summary["ranked_old"] == 3
    assert summary["paired"] == 2
    assert summary["old_median_rank"] == 2.0
    assert summary["new_median_rank"] == 16.0
    assert summary["old_top10"] == 2
    assert summary["new_top10"] == 0


def test_replay_is_saved_and_latest_reads_it() -> None:
    factory = _factory()
    with factory() as session:
        for code in ("000001", "000002", "000003", "000004"):
            _buy(session, code, pe_ttm=0.5)
        evidence.compute(session, panels={"A": _panel()})
        first = ranking.run_replay(session, panels={"A": _panel()})
        assert ranking.latest_replay(session)["version"] == first["version"]
        evidence.compute(session, panels={"A": _panel(start=2.0)})
        second = ranking.run_replay(session, panels={"A": _panel()})
        assert second["version"] > first["version"]
        assert ranking.latest_replay(session)["version"] == second["version"]
        assert len(session.scalars(select(RankingReplay)).all()) == 2


def test_replay_without_evidence_is_skipped() -> None:
    factory = _factory()
    with factory() as session:
        assert ranking.replay(session, panels={"A": _panel()}) == {"skipped": "还没有证据"}
        assert ranking.replay(session, panels={}) == {"skipped": "没有可用面板"}


def test_replay_does_not_touch_todays_candidates() -> None:
    """灰度期间今天页的顺序必须一模一样：回放不写候选表。"""
    factory = _factory()
    with factory() as session:
        for code in ("000001", "000002", "000003", "000004"):
            _buy(session, code, pe_ttm=0.5)
        session.add(
            SentinelCandidate(
                scan_date="2026-03-03",
                market="A",
                code="000001",
                name="票000001",
                rank=1,
                score=5,
                total=9,
                hits_json="[]",
                snapshot_json="{}",
            )
        )
        session.commit()
        def _candidates() -> list[tuple[str, int, int]]:
            rows = session.scalars(
                select(SentinelCandidate).order_by(SentinelCandidate.rank)
            ).all()
            return [(row.code, row.rank, row.score) for row in rows]

        before = _candidates()
        evidence.compute(session, panels={"A": _panel()})
        ranking.run_replay(session, panels={"A": _panel()})
        session.expire_all()
        assert before == _candidates()


@pytest.fixture()
def client(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'ranking.db'}",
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


def test_profile_api_carries_the_replay(client) -> None:
    api, factory = client
    with factory() as session:
        for code in ("000001", "000002", "000003", "000004"):
            _buy(session, code, pe_ttm=0.5)
        evidence.compute(session, panels={"A": _panel()})
        ranking.run_replay(session, panels={"A": _panel()})

    profile = api.get("/api/preferences/profile")
    assert profile.status_code == 200
    replay = profile.json()["replay"]
    assert replay["version"] >= 1
    assert replay["markets"][0]["folds"] == 4
