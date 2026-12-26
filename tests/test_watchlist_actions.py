"""自选股改理由 / 移出、告警标记已处理、详情页带出自选记录——前端按钮依赖的接口契约。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from stock_agent import web
from stock_agent.database import (
    Alert,
    AlertAck,
    Base,
    Document,
    PriceTrigger,
    Security,
    Watchlist,
    get_db,
)


@pytest.fixture()
def client(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'watch.db'}",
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
    with factory() as session:
        security = Security(market="A", code="600519", symbol="600519.SH", name="贵州茅台")
        session.add(security)
        session.commit()
        session.add(Watchlist(security_id=security.id, thesis_note="最初的关注理由"))
        session.add(
            PriceTrigger(
                security_id=security.id,
                direction="at_or_below",
                target_price=1500.0,
                note="目标价下沿",
                status="active",
            )
        )
        session.add(
            Alert(
                security_id=security.id,
                fingerprint="fp-1",
                level="critical",
                title="重大合同",
                body="正文",
            )
        )
        session.commit()
        security_id = security.id
    yield TestClient(web.app), factory, security_id
    web.app.dependency_overrides.clear()


def test_note_can_be_edited_and_detail_reports_watchlist(client) -> None:
    http, _, security_id = client

    detail = http.get(f"/api/securities/{security_id}").json()
    assert detail["watchlist"]["thesis_note"] == "最初的关注理由"

    patched = http.patch(f"/api/watchlist/{security_id}", json={"thesis_note": "改成新的理由"})
    assert patched.status_code == 200
    assert patched.json()["thesis_note"] == "改成新的理由"
    reloaded = http.get(f"/api/securities/{security_id}").json()["watchlist"]
    assert reloaded["thesis_note"] == "改成新的理由"


def test_removing_from_watchlist_pauses_triggers(client) -> None:
    http, factory, security_id = client

    assert http.delete(f"/api/watchlist/{security_id}").json() == {"ok": True}
    # 详情页不再认为它在自选里，前端才会把「移出自选」收起来
    assert http.get(f"/api/securities/{security_id}").json()["watchlist"] is None
    with factory() as session:
        trigger = session.scalar(
            select(PriceTrigger).where(PriceTrigger.security_id == security_id)
        )
        assert trigger is not None
        assert trigger.status != "active"


def test_alert_can_be_marked_handled_and_reverted(client) -> None:
    http, _, security_id = client
    alert_id = http.get(f"/api/securities/{security_id}").json()["alerts"][0]["id"]
    assert http.get(f"/api/securities/{security_id}").json()["alerts"][0]["handled"] is False

    marked = http.patch(f"/api/alerts/{alert_id}", json={"handled": True})
    assert marked.status_code == 200
    assert marked.json()["handled"] is True
    assert marked.json()["handled_at"]

    reverted = http.patch(f"/api/alerts/{alert_id}", json={"handled": False})
    assert reverted.json()["handled"] is False
    assert http.patch("/api/alerts/999999", json={"handled": True}).status_code == 404


def test_alert_kind_separates_valuation_from_notice(client) -> None:
    http, factory, security_id = client
    with factory() as session:
        doc = Document(
            security_id=security_id,
            doc_type="announcement",
            title="贵州茅台：年度报告",
            published_at="2026-04-01",
            source_name="测试公告源",
            source_url="https://static.example.test/600519-annual.pdf",
        )
        session.add(doc)
        session.flush()
        doc_id, doc_url = doc.id, doc.source_url
        session.add(
            Alert(
                security_id=security_id,
                document_id=doc_id,
                fingerprint="fp-notice",
                level="important",
                title="[IMPORTANT] 贵州茅台：年度报告",
                body="公告正文",
            )
        )
        session.commit()
    alerts = {row["title"]: row for row in http.get("/api/dashboard").json()["alerts"]}
    # 夹具里没挂公告 id 的那条算估值信号；挂了公告 id 的算公告告警
    assert alerts["重大合同"]["kind"] == "valuation"
    assert alerts["重大合同"]["document_id"] is None
    assert alerts["重大合同"]["source_url"] == ""
    notice = alerts["[IMPORTANT] 贵州茅台：年度报告"]
    assert notice["kind"] == "notice"
    assert notice["document_id"] == doc_id
    assert notice["source_url"] == doc_url


def test_watchlist_create_accepts_security_id_and_rejects_unknown(client) -> None:
    http, factory, _ = client
    with factory() as session:
        fresh = Security(market="A", code="000333", symbol="000333.SZ", name="美的集团")
        session.add(fresh)
        session.commit()
        fresh_id = fresh.id

    created = http.post("/api/watchlist", json={"security_id": fresh_id})
    assert created.status_code == 200
    assert created.json()["security"]["id"] == fresh_id
    assert http.post("/api/watchlist", json={"security_id": 999999}).status_code == 422


def test_watchlist_list_carries_quotes(client, monkeypatch) -> None:
    http, _, security_id = client
    from stock_agent import web as web_module

    quote = {
        "price": 1500.0,
        "pe_now": 20.0,
        "pb_now": 5.0,
        "roe_now": 15.5,
        "pe_percentile_3y": 12.3,
        "pb_percentile_3y": 20.0,
        "roe_trend_3y": 1.2,
        "as_of": "2026-12-14",
    }
    # 取价和空间都走网络：这里只验列表把 quote 合并进每只自选
    from stock_agent import live_quotes

    monkeypatch.setattr(web_module, "watchlist_quotes", lambda db: {security_id: quote})
    monkeypatch.setattr(web_module, "watchlist_spaces", lambda db: {})
    monkeypatch.setattr(live_quotes, "market_open", lambda market=None: True)
    body = http.get("/api/watchlist").json()
    items = body["items"]
    assert body["market_open"] is True
    assert len(items) == 1
    assert items[0]["quote"] == quote
    assert items[0]["security"]["code"] == "600519"


def test_watchlist_quotes_reads_batch_quotes_and_valuation_metrics(client, monkeypatch) -> None:
    _, factory, security_id = client
    from stock_agent import thesis
    from stock_agent.database import ValuationMetric
    from stock_agent.sources import tencent

    thesis._CACHE.clear()
    with factory() as session:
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
                as_of="2026-12-14",
            )
        )
        session.commit()

        seen: list[list[str]] = []

        def fake_quotes(symbols, timeout=15):
            seen.append(list(symbols))
            return {
                "v_sh600519": {
                    "code": "600519",
                    "last_price": 1500.0,
                    "prev_close": 1485.0,
                    "as_of": "20261215161436",
                }
            }

        monkeypatch.setattr(tencent, "quotes", fake_quotes)
        quotes = thesis.watchlist_quotes(session, ttl=0)

    assert seen == [["sh600519"]]
    row = quotes[security_id]
    assert row["price"] == 1500.0
    assert row["prev_close"] == 1485.0
    assert abs(row["change_pct"] - 1.01) < 0.01
    assert row["pe_percentile_3y"] == 12.3
    assert row["pb_percentile_3y"] == 20.0
    assert row["roe_now"] == 15.5
    assert row["quote_as_of"] == "20261215161436"


def test_brief_carries_valuation_percentiles(client, monkeypatch) -> None:
    http, factory, security_id = client
    from stock_agent import security_profile, thesis
    from stock_agent.database import ValuationMetric
    from stock_agent.sources import market as market_source
    from stock_agent.sources import tencent

    thesis._CACHE.clear()
    security_profile.clear_cache()
    with factory() as session:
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
                as_of="2026-12-14",
            )
        )
        session.commit()

    def boom(*args, **kwargs):
        raise RuntimeError("行情源不可用")

    monkeypatch.setattr(market_source, "fetch_market_snapshot", boom)
    monkeypatch.setattr(market_source, "fetch_market_snapshot_light", boom)
    # 关键统计的行情 / 财报源也断掉：走库里算好的估值指标兜底，不联网
    monkeypatch.setattr(tencent, "quote", boom)
    monkeypatch.setattr(security_profile, "_daily_bars", lambda market, code: None)
    monkeypatch.setattr(
        security_profile, "_financials_bundle", lambda *a, **k: {"payload": None, "warning": ""}
    )
    monkeypatch.setattr(security_profile, "current_panel", lambda market: None)
    body = http.get(f"/api/securities/{security_id}/brief").json()
    # 行情取不到也不挡估值分位：这几项来自库里算好的指标
    assert body["pe_percentile_3y"] == 12.3
    assert body["pb_percentile_3y"] == 20.0
    assert body["roe_now"] == 15.5
    assert body["roe_trend_3y"] == 1.2


def test_brief_and_stats_share_same_values_for_overlapping_metrics(client, monkeypatch) -> None:
    """同一页面「估值与回报」与「关键统计」的同名指标只能有一套数。"""
    http, factory, security_id = client
    from types import SimpleNamespace

    from stock_agent import security_profile, thesis
    from stock_agent.database import ValuationMetric
    from stock_agent.sources import market as market_source
    from stock_agent.sources import tencent

    thesis._CACHE.clear()
    security_profile.clear_cache()
    with factory() as session:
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
                as_of="2026-12-14",
            )
        )
        session.commit()

    # 统计链路：实时报价 + 最新报告期 ROE（18.06），应压过估值指标里的 15.5
    monkeypatch.setattr(
        tencent,
        "quote",
        lambda symbol: {
            "last_price": 1500.0,
            "pe_ttm": 23.2,
            "pb": 7.03,
            "market_cap": 1.9e12,
            "week52_high": 1600.0,
            "as_of": "20261218150000",
        },
    )
    monkeypatch.setattr(security_profile, "_daily_bars", lambda market, code: None)
    monkeypatch.setattr(
        security_profile,
        "_financials_bundle",
        lambda *a, **k: {
            "payload": {
                "latest_period": {
                    "roe_pct": 18.06,
                    "report_date": "2026-09-30",
                    "period": "三季报",
                },
                "trading_currency": "CNY",
            },
            "warning": "",
        },
    )
    monkeypatch.setattr(security_profile, "current_panel", lambda market: None)
    # 简报自己的快照故意给一套旧数，合并后应被关键统计口径覆盖
    old_snapshot = SimpleNamespace(
        as_of="2026-12-17",
        last_price=1499.0,
        market_cap=6e12,
        pe_ttm=99.0,
        pb=9.9,
        return_1y_pct=8.8,
        distance_from_52w_high_pct=-1.0,
    )
    monkeypatch.setattr(market_source, "fetch_market_snapshot", lambda candidate: old_snapshot)
    monkeypatch.setattr(
        market_source, "fetch_market_snapshot_light", lambda candidate: old_snapshot
    )

    stats = http.get(f"/api/securities/{security_id}/stats").json()
    values = {
        cell["key"]: cell["value"]
        for group in stats["groups"]
        for cell in group["cells"]
    }
    brief = http.get(f"/api/securities/{security_id}/brief").json()

    assert values["roe_pct"] == 18.06
    assert brief["roe_now"] == values["roe_pct"]
    assert brief["pe_ttm"] == values["pe_ttm"]
    assert brief["pb"] == values["pb"]
    assert brief["market_cap"] == values["market_cap"]
    assert brief["pe_percentile_3y"] == values["pe_percentile_3y"]
    assert brief["pb_percentile_3y"] == values["pb_percentile_3y"]
    assert brief["roe_trend_3y"] == values["roe_trend_3y"]
    assert brief["distance_from_52w_high_pct"] == values["distance_from_52w_high_pct"]
    assert brief["as_of"] == stats["as_of"] == "2026-12-18"
    # 统计卡没有的收益字段仍来自快照
    assert brief["return_1y_pct"] == 8.8


def test_opening_security_from_universe_keeps_known_industry(client) -> None:
    http, factory, security_id = client
    from stock_agent.database import SecurityUniverse

    with factory() as session:
        security = session.get(Security, security_id)
        security.industry = "白酒"
        session.add(
            SecurityUniverse(
                market="A",
                code="600519",
                symbol="600519.SH",
                name="贵州茅台",
                industry="未知",
            )
        )
        session.commit()

    opened = http.post("/api/securities/open", json={"market": "A", "code": "600519"})
    assert opened.status_code == 200
    detail = http.get(f"/api/securities/{opened.json()['id']}").json()
    # 标的池没归类，不能用「未知」覆盖已有的行业
    assert detail["security"]["industry"] == "白酒"


def test_checkpoint_alert_has_its_own_kind(client) -> None:
    http, factory, security_id = client
    with factory() as session:
        session.add(
            Alert(
                security_id=security_id,
                document_id=None,
                fingerprint="checkpoint:1:broken",
                level="important",
                title="[判断点] 贵州茅台：判断点被推翻",
                body="正文",
            )
        )
        session.commit()
    dashboard = http.get("/api/dashboard").json()
    alerts = {row["title"]: row for row in dashboard["alerts"]}
    # 判断点提醒 document_id 也是空，必须靠指纹前缀跟估值信号分开
    checkpoint = alerts["[判断点] 贵州茅台：判断点被推翻"]
    assert checkpoint["kind"] == "checkpoint"
    assert checkpoint["handled"] is False
    assert alerts["重大合同"]["kind"] == "valuation"


def test_unhandled_checkpoint_alert_is_not_crowded_out(client) -> None:
    """公告再多，未处理的判断点提醒也必须出现在 dashboard 里（进得了今天页）。"""
    http, factory, security_id = client
    with factory() as session:
        session.add(
            Alert(
                security_id=security_id,
                document_id=None,
                fingerprint="checkpoint:9:expired",
                level="important",
                title="[判断点] 贵州茅台：判断点到期未验证",
                body="正文",
            )
        )
        session.commit()
        for index in range(55):
            session.add(
                Alert(
                    security_id=security_id,
                    document_id=123,
                    fingerprint=f"fp-crowd-{index}",
                    level="important",
                    title=f"公告 {index}",
                    body="正文",
                )
            )
        session.commit()
    titles = {row["title"] for row in http.get("/api/dashboard").json()["alerts"]}
    assert "[判断点] 贵州茅台：判断点到期未验证" in titles


def test_trigger_event_can_be_marked_handled_and_clears_todo(client) -> None:
    http, factory, security_id = client
    from stock_agent.database import TriggerEvent

    with factory() as session:
        trigger = session.scalar(
            select(PriceTrigger).where(PriceTrigger.security_id == security_id)
        )
        event = TriggerEvent(
            trigger_id=trigger.id,
            security_id=security_id,
            fingerprint="ev-1",
            observed_price=1490.0,
            target_price=1500.0,
            direction="at_or_below",
            title="[到价] 贵州茅台：1490.00 触发 1500.00",
            body="正文",
        )
        session.add(event)
        session.commit()
        event_id = event.id

    dash = http.get("/api/dashboard").json()
    assert [row["id"] for row in dash["trigger_events"]] == [event_id]
    assert dash["trigger_events"][0]["handled"] is False
    # 手动提醒：理由就是设提醒时写的那句话，没有研报依据 / 失效条件
    assert dash["trigger_events"][0]["why"] == "你设提醒时写的依据是「目标价下沿」"
    assert dash["trigger_events"][0]["note_basis"] == ""
    assert dash["trigger_events"][0]["note_invalidation"] == ""
    trigger_row = next(
        row for row in dash["triggers"] if row["id"] == dash["trigger_events"][0]["trigger_id"]
    )
    assert trigger_row["why"] == "你设提醒时写的依据是「目标价下沿」"
    assert dash["metrics"]["trigger_event_count"] == 1

    marked = http.patch(f"/api/trigger-events/{event_id}", json={"handled": True})
    assert marked.status_code == 200
    assert marked.json()["handled"] is True
    assert marked.json()["handled_at"]

    # 处理过的不再挂在今天页待办里；「我的·提醒」仍查得到已处理状态
    dash = http.get("/api/dashboard").json()
    assert dash["trigger_events"] == []
    assert dash["metrics"]["trigger_event_count"] == 0
    events = http.get("/api/triggers").json()["events"]
    assert events[0]["id"] == event_id and events[0]["handled"] is True

    reverted = http.patch(f"/api/trigger-events/{event_id}", json={"handled": False})
    assert reverted.json()["handled"] is False
    assert [row["id"] for row in http.get("/api/dashboard").json()["trigger_events"]] == [
        event_id
    ]
    assert http.patch("/api/trigger-events/999999", json={"handled": True}).status_code == 404


def test_report_trigger_splits_note_into_why_and_basis(client) -> None:
    """研报自动提醒的长备注不铺在卡片上：拆成一句 why + 研报依据 / 失效条件，原 note 不改。"""
    http, factory, security_id = client
    from stock_agent.database import TriggerEvent

    with factory() as session:
        trigger = PriceTrigger(
            security_id=security_id,
            direction="at_or_below",
            target_price=1500.0,
            note="研报目标价区间 1500.00–1800.00；按 DCF 估值 1500 元；失效条件：营收增速低于 10%",
            source="report:auto",
            status="active",
        )
        session.add(trigger)
        session.commit()
        event = TriggerEvent(
            trigger_id=trigger.id,
            security_id=security_id,
            fingerprint="ev-report",
            observed_price=1490.0,
            target_price=1500.0,
            direction="at_or_below",
            title="[到价] 贵州茅台：1490.00 触发 1500.00",
            body="正文",
        )
        session.add(event)
        session.commit()
        event_id = event.id

    dash = http.get("/api/dashboard").json()
    row = next(item for item in dash["trigger_events"] if item["id"] == event_id)
    assert row["why"] == "研报给的目标价区间是 1500.00–1800.00，跌到区间下沿 1500.00 就提醒你。"
    assert row["note_basis"] == "按 DCF 估值 1500 元"
    assert row["note_invalidation"] == "营收增速低于 10%"
    # 「我的 · 提醒」仍用原文：note 没被改写，只是多给了展示字段
    triggers = http.get("/api/triggers").json()["triggers"]
    trigger_row = next(item for item in triggers if item["id"] == row["trigger_id"])
    assert trigger_row["note"].startswith("研报目标价区间 1500.00–1800.00；")
    assert trigger_row["why"] == row["why"]
    assert trigger_row["note_basis"] == row["note_basis"]
    assert trigger_row["note_invalidation"] == row["note_invalidation"]


def _add_notice(
    session,
    security_id: int,
    *,
    slug: str,
    level: str,
    created_at: datetime,
    handled: bool = False,
    title: str | None = None,
) -> tuple[int, int]:
    title = title or f"[{level.upper()}] 测试公告 {slug}"
    doc = Document(
        security_id=security_id,
        doc_type="announcement",
        title=title,
        published_at=created_at.date().isoformat(),
        source_name="测试公告源",
        source_url=f"https://static.example.test/{slug}.pdf",
    )
    session.add(doc)
    session.flush()
    alert = Alert(
        security_id=security_id,
        document_id=doc.id,
        fingerprint=f"fp-notice-{slug}",
        level=level,
        title=title,
        body="公告正文",
        created_at=created_at,
    )
    session.add(alert)
    session.flush()
    if handled:
        session.add(AlertAck(alert_id=alert.id))
    return alert.id, doc.id


def test_dashboard_keeps_pending_important_notices_beyond_latest_50(client) -> None:
    """最近 50 条全是 routine 公告时，未处理的 important 仍要进 dashboard alerts。"""
    http, factory, security_id = client
    now = datetime.now(UTC)
    with factory() as session:
        _add_notice(
            session,
            security_id,
            slug="old-important",
            level="important",
            created_at=now - timedelta(days=2),
            title="[IMPORTANT] 贵州茅台：很久以前的重要公告",
        )
        _add_notice(
            session,
            security_id,
            slug="old-handled",
            level="critical",
            created_at=now - timedelta(days=2, minutes=1),
            handled=True,
            title="[CRITICAL] 贵州茅台：已经处理过的旧公告",
        )
        for index in range(55):
            _add_notice(
                session,
                security_id,
                slug=f"routine-{index}",
                level="routine",
                created_at=now - timedelta(hours=1) + timedelta(seconds=index),
                title=f"[ROUTINE] 贵州茅台：常规公告 {index}",
            )
        session.commit()

    titles = [row["title"] for row in http.get("/api/dashboard").json()["alerts"]]
    assert "[IMPORTANT] 贵州茅台：很久以前的重要公告" in titles
    assert "[CRITICAL] 贵州茅台：已经处理过的旧公告" not in titles


def test_notices_list_paginates_filters_and_keeps_handled(client) -> None:
    http, factory, security_id = client
    now = datetime.now(UTC)
    with factory() as session:
        other = Security(market="A", code="000333", symbol="000333.SZ", name="美的集团")
        session.add(other)
        session.commit()
        other_id = other.id
        _add_notice(
            session,
            security_id,
            slug="mt-a",
            level="routine",
            created_at=now - timedelta(minutes=5),
            title="[ROUTINE] 贵州茅台：常规公告 A",
        )
        _add_notice(
            session,
            security_id,
            slug="mt-b",
            level="important",
            created_at=now - timedelta(minutes=4),
            handled=True,
            title="[IMPORTANT] 贵州茅台：已读的重要公告 B",
        )
        _add_notice(
            session,
            security_id,
            slug="mt-c",
            level="critical",
            created_at=now - timedelta(minutes=3),
            title="[CRITICAL] 贵州茅台：紧急公告 C",
        )
        _add_notice(
            session,
            other_id,
            slug="md-d",
            level="routine",
            created_at=now - timedelta(minutes=2),
            title="[ROUTINE] 美的集团：常规公告 D",
        )
        session.commit()

    first = http.get("/api/notices?page=1&page_size=2").json()
    assert first["total"] == 4
    assert first["important_total"] == 2
    assert first["security_count"] == 2
    # 估值信号没有 document_id，不是公告；只返回 4 条公告里最新的 2 条
    assert [row["title"] for row in first["items"]] == [
        "[ROUTINE] 美的集团：常规公告 D",
        "[CRITICAL] 贵州茅台：紧急公告 C",
    ]
    assert all(row["kind"] == "notice" and row["document_id"] is not None for row in first["items"])
    assert [row["security_name"] for row in first["securities"]] == ["美的集团", "贵州茅台"]
    assert [row["notice_count"] for row in first["securities"]] == [1, 3]

    second = http.get("/api/notices?page=2&page_size=2").json()
    assert [row["title"] for row in second["items"]] == [
        "[IMPORTANT] 贵州茅台：已读的重要公告 B",
        "[ROUTINE] 贵州茅台：常规公告 A",
    ]
    assert second["items"][0]["handled"] is True

    filtered = http.get(f"/api/notices?security_id={security_id}&page=1&page_size=20").json()
    assert filtered["total"] == 3
    assert filtered["important_total"] == 2
    assert filtered["security_count"] == 1
    assert {row["security_id"] for row in filtered["items"]} == {security_id}
    assert len(filtered["securities"]) == 2
    assert [row["source_url"] for row in filtered["items"]][0].endswith(".pdf")
