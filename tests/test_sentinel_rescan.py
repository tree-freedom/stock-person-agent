"""改完口径后重扫今天推荐的测试。

最容易写假的三处：
- 18:10 的扫描正在跑的时候我又改了口径：排队的那一遍得按我改完的来，不能把 A+HK 原样再跑一遍；
- 同一个值又提交一遍：不该换来一次全市场面板；
- 一个市场拉不到数：不能把另一个市场也带死。
"""

from __future__ import annotations

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import criteria, web
from stock_agent.criteria import markets_to_rescan, run_scan
from stock_agent.database import Base, get_db


@pytest.fixture(autouse=True)
def _reset_scan_state():
    """扫描状态是模块级的：每个用例前后都放干净，不然会串。"""
    def reset() -> None:
        with criteria._scan_lock:
            criteria._scan_state.update(running=False, pending=None)

    reset()
    yield
    reset()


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
                "code": f"60000{index}",
                "name": f"票{index}",
                "industry": "银行",
                "price": 10.0,
                "pe_ttm": 6.0,
                "pb": 0.6,
                "pe_percentile_3y": 5.0,
                "pb_percentile_3y": 8.0,
                "debt_ratio": 55.0,
                "total_yield_pct": 9.0 - index,
                "net_cash_to_cap_pct": 12.0,
                "ocf_per_share": 1.2,
                "roe_trend_3y": 1.5,
                "market_cap": 1e10,
                "amount": 1e8,
            }
            for index in (1, 2)
        ]
    )


def test_markets_to_rescan_always_covers_both_markets() -> None:
    """改口径后两个市场都要重扫。

    以前只扫「今天已经有候选的市场」，而港股一直没有候选——
    于是改一次口径，港股就掉队一天，你真正买卖的那个市场看不到新结果。
    港股面板实测 2.7 秒，不是负担。
    """
    factory = _factory()
    with factory() as session:
        assert markets_to_rescan(session, scan_date="2026-12-13") == ("A", "HK")

        # 今天只有 A 股候选：港股照样扫
        run_scan(session, "A", panel=_panel(), scan_date="2026-12-13")
        assert markets_to_rescan(session, scan_date="2026-12-13") == ("A", "HK")

        # 昨天有港股候选：今天也要扫
        run_scan(session, "HK", panel=_panel(), scan_date="2026-12-12")
        assert markets_to_rescan(session, scan_date="2026-12-13") == ("A", "HK")

        # 今天一个候选都没有：也照扫，不然改完口径今天页会一直空着
        assert markets_to_rescan(session, scan_date="2026-12-14") == ("A", "HK")


@pytest.fixture(autouse=True)
def _reset_scan_state():
    """扫描状态是模块级的共享状态：每个用例开始前复位，免得互相污染。"""
    with criteria._scan_lock:
        criteria._scan_state.update({"running": False, "pending": None, "error": ""})
    yield


def test_queued_rescan_runs_with_its_own_arguments(monkeypatch) -> None:
    """排队的那一遍用排队请求的市场和条数，不是接着跑第一遍的参数。"""
    calls: list[tuple] = []

    def fake_scan(markets, limit, scan_date=""):
        calls.append((tuple(markets), limit, scan_date))
        if len(calls) == 1:
            # 18:10 的 A+HK 正在跑的时候，我在设置页改了口径
            queued = criteria.request_rescan(("A",), limit=7)
            assert queued == {"started": False, "queued": True}
        return {"ok": True}

    monkeypatch.setattr(criteria, "_scan_markets", fake_scan)
    assert criteria.run_scheduled_scan(("A", "HK"), limit=50) == {"ok": True}

    assert [call[0] for call in calls] == [("A", "HK"), ("A",)]
    assert [call[1] for call in calls] == [50, 7]
    assert criteria.scan_status() == {"running": False, "pending": False, "error": ""}


def test_request_rescan_queues_instead_of_starting_a_second_scan() -> None:
    with criteria._scan_lock:
        criteria._scan_state["running"] = True
    assert criteria.request_rescan(("A",), limit=9) == {"started": False, "queued": True}
    assert criteria.scan_status() == {"running": True, "pending": True, "error": ""}
    with criteria._scan_lock:
        markets, limit, _ = criteria._scan_state["pending"]
    assert (markets, limit) == (("A",), 9)


def test_scan_state_is_released_when_a_scan_explodes(monkeypatch) -> None:
    def boom(*_args, **_kwargs):
        raise RuntimeError("面板拉不到")

    monkeypatch.setattr(criteria, "_scan_markets", boom)
    with pytest.raises(RuntimeError):
        criteria.run_scheduled_scan(("A",))
    # 状态放不掉的话，之后每一次改口径都会被判成「正在跑」而永远排队
    assert criteria.scan_status()["running"] is False


def test_one_market_failing_does_not_poison_the_other(monkeypatch) -> None:
    class FakeSession:
        def __init__(self) -> None:
            self.rolled_back = False
            self.closed = False

        def rollback(self) -> None:
            self.rolled_back = True

        def close(self) -> None:
            self.closed = True

    sessions: list[FakeSession] = []

    def factory() -> FakeSession:
        session = FakeSession()
        sessions.append(session)
        return session

    def fake_run_scan(db, market, limit=50, scan_date=""):
        if market == "A":
            raise RuntimeError("A 股面板拉不到")
        return {"kept": 3, "scanned": 100}

    monkeypatch.setattr("stock_agent.database.SessionLocal", factory)
    monkeypatch.setattr(criteria, "run_scan", fake_run_scan)

    results = criteria._scan_markets(("A", "HK"), 50)
    assert "A 股面板拉不到" in results["A"]["error"]
    assert results["HK"] == {"kept": 3, "scanned": 100}
    # 失败的那个回滚掉，两个会话各自关掉
    assert [session.rolled_back for session in sessions] == [True, False]
    assert all(session.closed for session in sessions)


@pytest.fixture()
def client(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'rescan.db'}",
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


def test_patch_criteria_rescans_only_when_something_changed(client, monkeypatch) -> None:
    api, _ = client
    calls: list[tuple] = []

    def fake_rescan(markets, limit=50, scan_date=""):
        calls.append(tuple(markets))
        return {"started": True, "queued": False}

    # 必须 patch web 上的名字：web.py 是 from ... import 进来的
    monkeypatch.setattr(web, "request_rescan", fake_rescan)

    seed = api.get("/api/criteria").json()["items"][0]
    assert seed["tag_key"] == "pe_pct_low"

    changed = api.patch(f"/api/criteria/{seed['id']}", json={"value": 25})
    assert changed.status_code == 200
    assert changed.json()["value"] == 25
    assert changed.json()["rescan"] == {"started": True, "queued": False}
    # 两个市场都重扫：港股没有候选也照样扫，否则改一次口径它就掉队一天
    assert calls == [("A", "HK")]

    # 同一个值又提交一遍：不重扫
    same = api.patch(f"/api/criteria/{seed['id']}", json={"value": 25})
    assert same.json()["rescan"] == {"started": False, "queued": False}
    assert len(calls) == 1

    # 关掉一条也是真的变了
    off = api.patch(f"/api/criteria/{seed['id']}", json={"enabled": False})
    assert off.json()["enabled"] is False
    assert len(calls) == 2

    assert api.patch("/api/criteria/9999", json={"value": 1}).status_code == 404


def test_manual_scan_and_status_share_the_same_queue(client, monkeypatch) -> None:
    api, _ = client
    calls: list[tuple] = []

    def fake_rescan(markets, limit=50, scan_date=""):
        calls.append((tuple(markets), limit))
        return {"started": True, "queued": False}

    monkeypatch.setattr(web, "request_rescan", fake_rescan)
    body = api.post("/api/sentinel/scan?market=A&limit=20").json()
    assert body["ok"] is True
    assert body["started"] is True
    assert calls == [(("A",), 20)]

    assert api.get("/api/sentinel/scan/status").json() == {
        "running": False,
        "pending": False,
        "error": "",
    }
    with criteria._scan_lock:
        criteria._scan_state["running"] = True
    assert api.get("/api/sentinel/scan/status").json() == {
        "running": True,
        "pending": False,
        "error": "",
    }
