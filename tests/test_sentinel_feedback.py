"""哨兵闭环的测试：看 → 表态 → 学 → 验。

四步里最容易写假的是「学」和「验」：
- 学：被否的票和行业在窗口内真的不再出现，窗口到了又回来；
- 验：回音只算我实际看过的那些票，否掉的票和推过的票不重复计数。
"""

from __future__ import annotations

from datetime import timedelta

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import web
from stock_agent.criteria import (
    PUSH_LIMIT,
    FeedbackError,
    criteria_suggestions,
    list_candidates,
    list_criteria,
    list_echo,
    record_feedback,
    run_scan,
    seed_defaults,
    update_criterion,
)
from stock_agent.database import (
    Base,
    SentinelEcho,
    SentinelFeedback,
    get_db,
    utcnow,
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
    code: str, *, price: float = 10.0, yield_pct: float = 5.0, industry: str = "工业金属"
) -> dict:
    """一只 10 条标签全中的票；yield_pct 用来把排序定死。"""
    return {
        "code": code,
        "name": f"票{code}",
        "industry": industry,
        "price": price,
        "pe_ttm": 6.0,
        "pb": 0.6,
        "pe_percentile_3y": 5.0,
        "pb_percentile_3y": 8.0,
        "debt_ratio": 55.0,
        "total_yield_pct": yield_pct,
        "net_cash_to_cap_pct": 12.0,
        "ocf_per_share": 1.2,
        "roe_trend_3y": 1.5,
        "market_cap": 1e10,
        "amount": 1e8,
    }


def _panel(count: int = 3, *, price: float = 10.0) -> pd.DataFrame:
    """count 只票，回报率递减：第 1 只排最前。"""
    return pd.DataFrame(
        [
            _row(f"6000{index:02d}", price=price, yield_pct=9.0 - index)
            for index in range(1, count + 1)
        ]
    )


def test_record_feedback_upserts_and_validates() -> None:
    factory = _factory()
    with factory() as session:
        first = record_feedback(
            session, market="A", code="600001", action="dismiss", reason="small", price=10.0
        )
        assert first["reason_label"] == "太小不好动手"
        # 同一只票再表态：只有一条，窗口从这次重新数
        again = record_feedback(
            session, market="A", code="600001", action="dismiss", reason="seen", price=10.0
        )
        assert again["reason"] == "seen"
        assert len(session.scalars(select(SentinelFeedback)).all()) == 1

        # 不感兴趣必须给一个事实理由；深研不需要理由
        with pytest.raises(FeedbackError):
            record_feedback(session, market="A", code="600002", action="dismiss")
        with pytest.raises(FeedbackError):
            record_feedback(session, market="A", code="600002", action="dismiss", reason="看空")
        with pytest.raises(FeedbackError):
            record_feedback(session, market="A", code="600002", action="buy")
        research = record_feedback(
            session, market="A", code="600002", action="research", reason="small"
        )
        assert research["reason"] == ""


def test_dismissed_stock_disappears_then_comes_back() -> None:
    factory = _factory()
    with factory() as session:
        run_scan(session, "A", panel=_panel(3), scan_date="2026-12-10")
        record_feedback(session, market="A", code="600001", action="dismiss", reason="seen")

        # 今天页立刻少一张：不用等明天重扫
        assert [row["code"] for row in list_candidates(session, market="A")] == ["600002", "600003"]
        # 下一次扫描也不会再把它排进来
        summary = run_scan(session, "A", panel=_panel(3), scan_date="2026-12-11")
        assert "600001" not in [row["code"] for row in summary["top"]]

        # 窗口过了：它可以回来
        feedback = session.scalar(
            select(SentinelFeedback).where(SentinelFeedback.code == "600001")
        )
        feedback.updated_at = utcnow() - timedelta(days=31)
        session.commit()
        summary = run_scan(session, "A", panel=_panel(3), scan_date="2026-12-12")
        assert "600001" in [row["code"] for row in summary["top"]]


def test_renewing_feedback_restarts_the_window() -> None:
    """同理由再否一次也要重新数：onupdate 在值没变时不一定触发，所以显式写时间。"""
    factory = _factory()
    with factory() as session:
        record_feedback(session, market="A", code="600001", action="dismiss", reason="seen")
        row = session.scalar(select(SentinelFeedback))
        row.updated_at = utcnow() - timedelta(days=20)
        session.commit()
        stale = row.updated_at.replace(tzinfo=None)
        record_feedback(session, market="A", code="600001", action="dismiss", reason="seen")
        session.refresh(row)
        # SQLite 取回来是 naive datetime：和 aware 的 utcnow() 不能直接相减
        assert row.updated_at > stale
        assert utcnow().replace(tzinfo=None) - row.updated_at < timedelta(days=1)


def test_blocked_industry_stays_out_of_the_front_but_not_excluded() -> None:
    """「行业不想碰」不是硬排除：这些票不进今天给我看的位置，但仍可能排在后面。"""
    factory = _factory()
    with factory() as session:
        rows = [
            _row(f"6000{index:02d}", yield_pct=9.0 - index, industry="银行")
            for index in range(1, 4)
        ]
        rows.append(_row("600099", yield_pct=1.0, industry="医药"))
        panel = pd.DataFrame(rows)
        record_feedback(
            session, market="A", code="600001", action="dismiss", reason="sector", industry="银行"
        )
        summary = run_scan(session, "A", panel=panel, scan_date="2026-12-10")
        codes = [row["code"] for row in summary["top"]]
        # 600001 我亲手否掉了：彻底不出现。同行业的另两只只是被行业挡住，不占前排但仍在
        assert codes == ["600099", "600002", "600003"]


def test_echo_counts_only_what_was_shown() -> None:
    factory = _factory()
    with factory() as session:
        run_scan(session, "A", panel=_panel(12, price=10.0), scan_date="2026-12-10")
        # 第二天全部涨 10%
        run_scan(session, "A", panel=_panel(12, price=11.0), scan_date="2026-12-11")
        echo = list_echo(session)
        assert echo["scan_date"] == "2026-12-11"
        # 库里存着 12 只，我实际只看过前 PUSH_LIMIT 只
        assert echo["pushed"]["count"] == PUSH_LIMIT
        assert echo["pushed"]["up"] == PUSH_LIMIT
        assert echo["pushed"]["avg_change_pct"] == 10.0
        assert echo["dismissed"]["count"] == 0


def test_echo_reports_researched_and_dismissed() -> None:
    factory = _factory()
    with factory() as session:
        run_scan(session, "A", panel=_panel(3, price=10.0), scan_date="2026-12-10")
        record_feedback(session, market="A", code="600001", action="research")
        record_feedback(
            session,
            market="A",
            code="600002",
            action="dismiss",
            reason="seen",
            price=10.0,
            scan_date="2026-12-10",
        )
        run_scan(session, "A", panel=_panel(3, price=11.0), scan_date="2026-12-11")
        echo = list_echo(session)
        assert echo["pushed"]["count"] == 2  # 600001 推过、600002 被否掉后不再算「推的」
        assert echo["pushed"]["researched"] == 1
        assert echo["dismissed"]["count"] == 1
        assert echo["dismissed"]["avg_change_pct"] == 10.0

        # 既推过又否掉：同一只票在回音里只有一条
        rows = session.scalars(
            select(SentinelEcho).where(SentinelEcho.code == "600002")
        ).all()
        assert [row.kind for row in rows] == ["dismissed"]


def test_echo_reports_median_and_dismissal_detail() -> None:
    """复盘页要的两个数：中位数（防一只票带偏）和否掉那只的名字 + 理由。"""
    factory = _factory()
    with factory() as session:
        day_one = pd.DataFrame(
            [
                _row("600001", price=10.0, yield_pct=9.0),
                _row("600002", price=20.0, yield_pct=8.0),
                _row("600003", price=10.0, yield_pct=7.0),
                _row("600004", price=10.0, yield_pct=6.0),
            ]
        )
        run_scan(session, "A", panel=day_one, scan_date="2026-12-10")
        record_feedback(
            session,
            market="A",
            code="600002",
            action="dismiss",
            reason="seen",
            name="票600002",
            price=20.0,
            scan_date="2026-12-10",
        )
        day_two = pd.DataFrame(
            [
                _row("600001", price=11.0, yield_pct=9.0),  # +10%
                _row("600002", price=20.0, yield_pct=8.0),  # 0%，且已被否掉
                _row("600003", price=13.0, yield_pct=7.0),  # +30%
                _row("600004", price=20.0, yield_pct=6.0),  # +100%
            ]
        )
        run_scan(session, "A", panel=day_two, scan_date="2026-12-11")
        echo = list_echo(session)
        # 推的那组是 +10/+30/+100：中位数 30，均值 46.67——中位数不会被那只翻倍的带跑
        assert echo["pushed"]["count"] == 3
        assert echo["pushed"]["median_change_pct"] == 30.0
        assert echo["pushed"]["avg_change_pct"] == 46.67
        assert echo["pushed"]["entry_date"] == "2026-12-10"
        assert echo["dismissed"]["count"] == 1
        assert echo["dismissed"]["items"][0]["name"] == "票600002"
        assert echo["dismissed"]["items"][0]["reason_label"] == "已经看过"
        assert echo["dismissed"]["items"][0]["change_pct"] == 0.0
        assert echo["dismissed"]["entry_date"] == "2026-12-10"


def test_echo_survives_missing_entry_price() -> None:
    """否掉时没带上价格：回音照样落库，只是算不出涨跌。"""
    factory = _factory()
    with factory() as session:
        record_feedback(session, market="A", code="600001", action="dismiss", reason="unclear")
        run_scan(session, "A", panel=_panel(3, price=11.0), scan_date="2026-12-11")
        echo = list_echo(session)
        assert echo["dismissed"]["count"] == 1
        assert echo["dismissed"]["priced"] == 0
        assert echo["dismissed"]["avg_change_pct"] is None


def test_suggestion_needs_three_small_dismissals() -> None:
    factory = _factory()
    with factory() as session:
        seed_defaults(session)
        for code in ("600001", "600002"):
            record_feedback(session, market="A", code=code, action="dismiss", reason="small")
        assert criteria_suggestions(session) == []

        record_feedback(session, market="A", code="600003", action="dismiss", reason="small")
        suggestions = criteria_suggestions(session)
        assert len(suggestions) == 1
        assert suggestions[0]["tag_key"] == "liquid"
        assert suggestions[0]["suggested_value"] == 1e8
        assert "1 亿" in suggestions[0]["message"]

        # 我自己已经提到 1 亿了：不该再建议
        liquid = next(row for row in list_criteria(session) if row.tag_key == "liquid")
        update_criterion(session, liquid.id, value=1e8)
        assert criteria_suggestions(session) == []


def test_suggestion_ignores_other_reasons_and_expired_rows() -> None:
    factory = _factory()
    with factory() as session:
        seed_defaults(session)
        for code in ("600001", "600002", "600003"):
            record_feedback(session, market="A", code=code, action="dismiss", reason="seen")
        assert criteria_suggestions(session) == []

        for code in ("600004", "600005", "600006"):
            record_feedback(session, market="A", code=code, action="dismiss", reason="small")
        for row in session.scalars(select(SentinelFeedback)).all():
            if row.reason == "small":
                row.updated_at = utcnow() - timedelta(days=31)
        session.commit()
        assert criteria_suggestions(session) == []


@pytest.fixture()
def client(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'loop.db'}",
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


def test_feedback_api(client) -> None:
    api, factory = client
    response = api.post(
        "/api/sentinel/feedback",
        json={"market": "A", "code": "000807", "action": "dismiss", "reason": "sector"},
    )
    assert response.status_code == 200
    assert response.json()["reason_label"] == "行业不想碰"

    assert api.post(
        "/api/sentinel/feedback",
        json={"market": "A", "code": "000807", "action": "dismiss", "reason": "太贵"},
    ).status_code == 400
    assert api.post(
        "/api/sentinel/feedback",
        json={"market": "A", "code": "000807", "action": "sell"},
    ).status_code == 400

    with factory() as session:
        assert session.scalar(select(SentinelFeedback)).code == "000807"


def test_echo_api_and_criteria_suggestions(client) -> None:
    api, _ = client
    echo = api.get("/api/sentinel/echo")
    assert echo.status_code == 200
    assert echo.json() == {
        "scan_date": "",
        "pushed": {
            "count": 0,
            "priced": 0,
            "up": 0,
            "down": 0,
            "flat": 0,
            "avg_change_pct": None,
            "median_change_pct": None,
            "entry_date": "",
            "researched": 0,
        },
        "dismissed": {
            "count": 0,
            "priced": 0,
            "up": 0,
            "down": 0,
            "flat": 0,
            "avg_change_pct": None,
            "median_change_pct": None,
            "entry_date": "",
            "items": [],
        },
    }

    assert api.get("/api/criteria").json()["suggestions"] == []
    for code in ("000001", "000002", "000003"):
        api.post(
            "/api/sentinel/feedback",
            json={"market": "A", "code": code, "action": "dismiss", "reason": "small"},
        )
    body = api.get("/api/criteria").json()
    assert len(body["suggestions"]) == 1
    assert body["suggestions"][0]["criterion_id"] > 0
