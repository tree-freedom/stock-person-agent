"""判断快照的测试：判断那一刻到底冻结了什么。

最容易写假的三处：
- 存全量列（旧的固定 14 个字段漏了成交额，而打分正在用成交额）；
- 来源不能混：买入时点的 PE/PB 和今天面板的整行必须分成两条；
- 快照是附加记录：它写失败不能把已经成功的表态或交易弄挂。
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import criteria, screener, snapshots, web
from stock_agent.database import (
    Base,
    FeatureCatalog,
    JudgmentSnapshot,
    SentinelCandidate,
    SentinelFeedback,
    Trade,
    ValuationSample,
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


def _panel() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "code": "000807",
                "name": "云铝股份",
                "industry": "工业金属",
                "price": 10.0,
                "pe_ttm": 6.0,
                "pb": 0.6,
                "amount": 1.2e8,
                "turnover_pct": 2.4,
                "total_yield_pct": -999.0,
            },
            {
                "code": "000612",
                "name": "焦作万方",
                "industry": "工业金属",
                "price": 8.0,
                "pe_ttm": 9.0,
                "pb": 0.9,
                "amount": 8.0e7,
                "turnover_pct": 1.8,
                "total_yield_pct": 4.0,
            },
        ]
    )


def _row(code: str = "000807", **extra) -> dict:
    row = _panel().iloc[0].to_dict()
    row["code"] = code
    row.update(extra)
    return row


def _features(row: JudgmentSnapshot) -> dict:
    return json.loads(row.features_json or "{}")


def test_freeze_keeps_every_column_and_drops_sentinels() -> None:
    """整行都存，缺的别补：-999 是「没算出来」，不能当 -999% 存下来。"""
    features = snapshots.freeze_features(pd.Series(_row()))
    assert features["pe_ttm"] == 6.0
    assert features["amount"] == 1.2e8
    assert features["turnover_pct"] == 2.4
    assert features["industry"] == "工业金属"
    assert "total_yield_pct" not in features
    # 标识已经在列里了，不重复进 features
    assert "code" not in features and "name" not in features


def test_percentile_placeholder_is_not_stored() -> None:
    """999 是口径排序给「没有分位」的票填的占位值，不是真的 999%。"""
    features = snapshots.freeze_features(
        pd.Series(_row(pe_percentile_3y=999.0, pb_percentile_3y=12.5))
    )
    assert "pe_percentile_3y" not in features
    assert features["pb_percentile_3y"] == 12.5


def test_candidate_snapshot_now_carries_the_columns_the_old_list_missed() -> None:
    """候选卡的快照以前漏了成交额和换手率，现在补上了。"""
    snapshot = criteria._snapshot(pd.Series(_row()))
    assert snapshot["amount"] == 1.2e8
    assert snapshot["turnover_pct"] == 2.4


def test_record_snapshot_is_idempotent() -> None:
    factory = _factory()
    with factory() as session:
        first = snapshots.record_snapshot(
            session,
            market="A",
            code="000807",
            trigger="candidate",
            action="dismiss",
            features={"pe_ttm": 6.0},
        )
        again = snapshots.record_snapshot(
            session,
            market="A",
            code="000807",
            trigger="candidate",
            action="dismiss",
            features={"pe_ttm": 6.0},
        )
        assert first is not None and again is None
        assert len(session.scalars(select(JudgmentSnapshot)).all()) == 1


def test_record_snapshot_skips_rows_without_features() -> None:
    """没有特征就没什么可冻结的：记一条空行只会污染统计。"""
    factory = _factory()
    with factory() as session:
        assert (
            snapshots.record_snapshot(
                session,
                market="A",
                code="000807",
                trigger="candidate",
                action="dismiss",
                features={},
            )
            is None
        )
        assert session.scalars(select(JudgmentSnapshot)).all() == []


def _seed_valuation(session, market: str, code: str, day: str) -> None:
    session.add(ValuationSample(market=market, code=code, date=day, pe=7.5, pb=0.8))
    session.commit()


def test_valuation_features_take_the_nearest_week() -> None:
    """估值样本是周频：买入日 ±3 天内取最近的那一个。"""
    factory = _factory()
    with factory() as session:
        _seed_valuation(session, "A", "000807", "2026-03-02")
        _seed_valuation(session, "A", "000807", "2026-03-09")
        near = snapshots.valuation_features(session, "A", "000807", "2026-03-08")
        assert near == {"pe_ttm": 7.5, "pb": 0.8}
        # 离所有样本都超过 3 天：补不回来就空着，不拿远的冒充
        assert snapshots.valuation_features(session, "A", "000807", "2026-04-20") == {}


def test_past_trade_only_gets_valuation_and_price() -> None:
    """过去的交易只有 PE/PB 补得回来；其余列不拿今天的值冒充当时。"""
    factory = _factory()
    with factory() as session:
        _seed_valuation(session, "A", "000807", "2026-03-02")
        result = snapshots.record_trade_judgment(
            session,
            market="A",
            code="000807",
            side="buy",
            trade_date="2026-03-03",
            price=10.5,
        )
        assert result is not None
        assert result["features_source"] == snapshots.BACKFILL_VALUATION
        row = session.scalar(select(JudgmentSnapshot))
        assert _features(row) == {"price": 10.5, "pe_ttm": 7.5, "pb": 0.8}
        assert row.profile_version is None


def test_today_trade_uses_the_live_panel(monkeypatch) -> None:
    factory = _factory()
    with factory() as session:
        monkeypatch.setattr(
            screener, "current_panel", lambda market: (_panel(), {})
        )
        today = snapshots._today()
        result = snapshots.record_trade_judgment(
            session, market="A", code="000807", side="buy", trade_date=today
        )
        assert result is not None
        assert result["features_source"] == snapshots.LIVE
        assert _features(session.scalar(select(JudgmentSnapshot)))["amount"] == 1.2e8


def test_dividend_is_not_a_judgment() -> None:
    factory = _factory()
    with factory() as session:
        assert (
            snapshots.record_trade_judgment(
                session,
                market="A",
                code="000807",
                side="dividend",
                trade_date=date.today().isoformat(),
            )
            is None
        )


def test_backfill_splits_a_past_buy_into_two_rows_and_is_idempotent(
    monkeypatch,
) -> None:
    """买入时点的 PE/PB 和今天面板的整行必须分成两条：一条只带一个来源。"""
    factory = _factory()
    monkeypatch.setattr(screener, "current_panel", lambda market: (_panel(), {}))
    with factory() as session:
        _seed_valuation(session, "A", "000807", "2026-03-02")
        session.add(
            Trade(
                market="A",
                code="000807",
                name="云铝股份",
                side="buy",
                trade_date="2026-03-03",
                price=10.5,
                reason="估值在低位",
            )
        )
        session.commit()

        counts = snapshots.backfill(session)
        assert counts == {
            snapshots.BACKFILL_VALUATION: 1,
            snapshots.BACKFILL_TODAY: 1,
        }
        rows = session.scalars(
            select(JudgmentSnapshot).order_by(JudgmentSnapshot.features_source)
        ).all()
        assert [row.features_source for row in rows] == [
            snapshots.BACKFILL_TODAY,
            snapshots.BACKFILL_VALUATION,
        ]
        assert _features(rows[0])["amount"] == 1.2e8  # 今天的面板
        assert _features(rows[1]) == {"price": 10.5, "pe_ttm": 7.5, "pb": 0.8}

        # 再跑一次不多一行
        assert snapshots.backfill(session) == {}
        assert len(session.scalars(select(JudgmentSnapshot)).all()) == 2


def test_backfill_falls_back_to_the_last_candidate_before_the_dismiss() -> None:
    """表态记的日期可能比候选晚一天：取之前最近的一次，别拿今天的面板冒充。"""
    factory = _factory()
    with factory() as session:
        session.add(
            SentinelCandidate(
                scan_date="2026-12-12",
                market="A",
                code="000807",
                name="云铝股份",
                snapshot_json=json.dumps({"pe_ttm": 6.0}),
            )
        )
        session.add(
            SentinelFeedback(
                market="A",
                code="000807",
                name="云铝股份",
                action="dismiss",
                reason="sector",
                scan_date="2026-12-13",
            )
        )
        session.commit()
        assert snapshots.backfill(session) == {snapshots.BACKFILL_CANDIDATE: 1}
        assert _features(session.scalar(select(JudgmentSnapshot))) == {"pe_ttm": 6.0}


def test_backfill_uses_the_candidate_snapshot_for_a_dismiss() -> None:
    factory = _factory()
    with factory() as session:
        session.add(
            SentinelCandidate(
                scan_date="2026-12-12",
                market="A",
                code="000807",
                name="云铝股份",
                snapshot_json=json.dumps({"pe_ttm": 6.0, "pb": 0.6}),
            )
        )
        session.add(
            SentinelFeedback(
                market="A",
                code="000807",
                name="云铝股份",
                action="dismiss",
                reason="sector",
                scan_date="2026-12-12",
            )
        )
        session.commit()
        counts = snapshots.backfill(session)
        assert counts == {snapshots.BACKFILL_CANDIDATE: 1}
        row = session.scalar(select(JudgmentSnapshot))
        assert _features(row) == {"pe_ttm": 6.0, "pb": 0.6}
        assert row.event_date == "2026-12-12"


def test_sync_catalog_reports_coverage_and_labels() -> None:
    factory = _factory()
    with factory() as session:
        written = snapshots.sync_catalog(session, "A", _panel())
        assert written == len(_panel().columns)
        pe = session.scalar(
            select(FeatureCatalog).where(FeatureCatalog.key == "pe_ttm")
        )
        assert pe.label == "市盈率(TTM)"
        assert pe.unit == "倍"
        assert pe.coverage == 1.0
        # 港股没有的列在这里直接看得见：两只票只有一只有值
        yield_row = session.scalar(
            select(FeatureCatalog).where(FeatureCatalog.key == "total_yield_pct")
        )
        assert yield_row.coverage == 0.5
        name = session.scalar(select(FeatureCatalog).where(FeatureCatalog.key == "name"))
        assert name.kind == "text"

        # 面板加一列，字典自己长出来
        panel = _panel()
        panel["roe"] = 12.0
        snapshots.sync_catalog(session, "A", panel)
        assert session.scalar(
            select(FeatureCatalog).where(FeatureCatalog.key == "roe")
        )


@pytest.fixture()
def client(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'snapshots.db'}",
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


def test_feedback_api_writes_a_snapshot(client) -> None:
    api, factory = client
    response = api.post(
        "/api/sentinel/feedback",
        json={
            "market": "A",
            "code": "000807",
            "name": "云铝股份",
            "action": "dismiss",
            "reason": "sector",
            "text": "这个行业不想碰",
            "scan_date": "2026-12-13",
            "snapshot": {"pe_ttm": 6.0, "pb": 0.6},
        },
    )
    assert response.status_code == 200
    with factory() as session:
        row = session.scalar(select(JudgmentSnapshot))
        assert row.trigger == "candidate"
        assert row.action == "dismiss"
        assert row.reason == "sector"
        assert row.text == "这个行业不想碰"
        assert _features(row)["pe_ttm"] == 6.0


def test_trade_api_writes_a_snapshot(client) -> None:
    api, factory = client
    with factory() as session:
        _seed_valuation(session, "A", "000807", "2026-03-02")
    response = api.post(
        "/api/trades",
        json={
            "market": "A",
            "code": "000807",
            "side": "buy",
            "trade_date": "2026-03-03",
            "price": 10.5,
            "shares": 1000,
            "reason": "估值在低位",
        },
    )
    assert response.status_code == 200
    with factory() as session:
        row = session.scalar(select(JudgmentSnapshot))
        assert row.trigger == "trade"
        assert row.action == "buy"
        assert row.features_source == snapshots.BACKFILL_VALUATION
        assert _features(row)["pe_ttm"] == 7.5


def test_snapshot_failure_does_not_break_the_request(client, monkeypatch) -> None:
    """快照是附加记录：它写失败，表态照样成功。"""
    api, factory = client

    def boom(*args, **kwargs):
        raise RuntimeError("磁盘满了")

    monkeypatch.setattr(web, "record_judgment", boom)
    response = api.post(
        "/api/sentinel/feedback",
        json={"market": "A", "code": "000807", "action": "dismiss", "reason": "sector"},
    )
    assert response.status_code == 200
    with factory() as session:
        assert session.scalar(select(SentinelFeedback)).code == "000807"


def test_import_and_position_sync_write_snapshots() -> None:
    """导入流水和同步持仓也要落快照：这两条路以前只记事实，看不见当时长什么样。"""
    from stock_agent.trades import import_mcp_positions, import_mcp_trades

    factory = _factory()
    with factory() as session:
        _seed_valuation(session, "A", "000807", "2026-03-02")
        import_mcp_trades(
            session,
            [
                {
                    "accountType": "1",
                    "stockCode": "000807",
                    "stockName": "云铝股份",
                    "opName": "买入",
                    "entryDate": "2026-03-03",
                    "entryPrice": "10.5000",
                    "entryCount": "1000",
                    "entryMoney": "10500.0000",
                    "remark": "估值在低位",
                }
            ],
        )
        trade_rows = session.scalars(
            select(JudgmentSnapshot).where(JudgmentSnapshot.trigger == "trade")
        ).all()
        assert [row.features_source for row in trade_rows] == [
            snapshots.BACKFILL_VALUATION
        ]
        assert _features(trade_rows[0])["pe_ttm"] == 7.5

        import_mcp_positions(
            session,
            [{"stockCode": "000807", "stockName": "云铝股份", "holdQuantity": 1000}],
            as_of="2026-12-13",
        )
        # 面板没建时没有特征可冻结：不写空行，也不报错
        assert (
            session.scalars(
                select(JudgmentSnapshot).where(JudgmentSnapshot.trigger == "position")
            ).all()
            == []
        )


def test_snapshot_stats_counts_by_source_and_trigger() -> None:
    factory = _factory()
    with factory() as session:
        snapshots.record_snapshot(
            session,
            market="A",
            code="000807",
            trigger="candidate",
            action="dismiss",
            features={"pe_ttm": 6.0},
        )
        snapshots.record_snapshot(
            session,
            market="A",
            code="000612",
            trigger="trade",
            action="buy",
            event_date="2026-03-03",
            features={"pe_ttm": 9.0},
            features_source=snapshots.BACKFILL_VALUATION,
        )
        stats = snapshots.snapshot_stats(session)
        assert stats["total"] == 2
        assert stats["by_source"] == {"live": 1, "backfill_valuation": 1}
        assert stats["by_trigger"] == {"candidate": 1, "trade": 1}


def test_valuation_window_is_three_days_each_side() -> None:
    """边界：正好差 3 天算「当时」，差 4 天不算。"""
    factory = _factory()
    with factory() as session:
        day = date(2026, 3, 2)
        _seed_valuation(session, "A", "000807", day.isoformat())
        for offset in (3, 4):
            target = (day + timedelta(days=offset)).isoformat()
            found = snapshots.valuation_features(session, "A", "000807", target)
            assert bool(found) is (offset == 3)
