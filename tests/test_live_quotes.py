"""统一行情缓存层：5 秒合并、单飞、预算封顶、失败退避、交易时段。"""

from __future__ import annotations

import threading
from datetime import datetime

import pytest

from stock_agent import live_quotes
from stock_agent.sources import tencent


def _quote(price: float, **extra):
    return {"name": "测试", "last_price": price, "prev_close": price - 1, **extra}


def test_quotes_are_merged_within_ttl_and_refreshed_after(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(live_quotes, "_now", lambda: now[0])
    calls: list[list[str]] = []

    def fake(symbols):
        calls.append(list(symbols))
        return {"v_" + symbol: _quote(10.0 + len(calls)) for symbol in symbols}

    monkeypatch.setattr(tencent, "quotes", fake)
    live_quotes.clear_cache()

    first = live_quotes.get_quotes(["sh600519"])
    second = live_quotes.get_quotes(["v_sh600519"])
    assert first == second
    assert calls == [["sh600519"]]
    assert first["v_sh600519"]["last_price"] == 11.0

    now[0] += live_quotes.CACHE_TTL_SECONDS
    third = live_quotes.get_quotes(["sh600519"])
    assert len(calls) == 2
    assert third["v_sh600519"]["last_price"] == 12.0


def test_concurrent_requests_share_one_upstream_call(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    guard = threading.Lock()
    gate = threading.Event()

    def slow(symbols):
        with guard:
            calls.append(list(symbols))
        gate.wait(0.05)
        return {"v_" + symbol: _quote(20.0) for symbol in symbols}

    monkeypatch.setattr(tencent, "quotes", slow)
    live_quotes.clear_cache()
    results: list[dict] = []

    def worker() -> None:
        results.append(live_quotes.get_quotes(["sh600519"]))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    gate.set()
    for thread in threads:
        thread.join()

    assert len(calls) == 1
    assert len(results) == 4
    assert all(row["v_sh600519"]["last_price"] == 20.0 for row in results)


def test_budget_caps_upstream_and_returns_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [2000.0]
    monkeypatch.setattr(live_quotes, "_now", lambda: now[0])
    monkeypatch.setattr(live_quotes, "BUDGET_PER_MINUTE", 2)
    calls: list[list[str]] = []

    def fake(symbols):
        calls.append(list(symbols))
        return {"v_" + symbol: _quote(30.0) for symbol in symbols}

    monkeypatch.setattr(tencent, "quotes", fake)
    live_quotes.clear_cache()

    live_quotes.get_quotes(["sh600001"])
    now[0] += 6
    live_quotes.get_quotes(["sh600002"])
    now[0] += 6
    assert live_quotes.get_quotes(["sh600003"]) == {}
    assert len(calls) == 2

    # 超预算时已缓存的旧值仍能取到（页面停在旧价 + 旧时间）
    now[0] += 6
    assert live_quotes.get_quotes(["sh600001"])["v_sh600001"]["last_price"] == 30.0
    assert len(calls) == 2

    # 窗口滑过 60 秒后预算恢复
    now[0] += 60
    assert live_quotes.get_quotes(["sh600003"])["v_sh600003"]["last_price"] == 30.0
    assert len(calls) == 3


def test_failure_backoff_keeps_stale_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [3000.0]
    monkeypatch.setattr(live_quotes, "_now", lambda: now[0])
    calls: list[list[str]] = []
    state = {"ok": True}

    def fake(symbols):
        calls.append(list(symbols))
        if not state["ok"]:
            return {}
        return {
            "v_" + symbol: _quote(40.0, as_of="20261219103205") for symbol in symbols
        }

    monkeypatch.setattr(tencent, "quotes", fake)
    live_quotes.clear_cache()
    live_quotes.get_quotes(["sh600519"])
    assert len(calls) == 1

    now[0] += 6
    state["ok"] = False
    stale = live_quotes.get_quotes(["sh600519"])
    assert stale["v_sh600519"]["last_price"] == 40.0
    assert len(calls) == 2

    # 退避期内不再打上游，仍返回上次快照
    now[0] += 6
    again = live_quotes.get_quotes(["sh600519"])
    assert len(calls) == 2
    assert again["v_sh600519"]["last_price"] == 40.0

    # 退避 30 秒后再试一次
    now[0] += 30
    live_quotes.get_quotes(["sh600519"])
    assert len(calls) == 3


@pytest.mark.parametrize(
    ("moment", "market", "expected"),
    [
        (datetime(2026, 12, 19, 10, 0), "A", False),  # 周六
        (datetime(2026, 12, 21, 10, 0), "A", True),
        (datetime(2026, 12, 21, 12, 0), "A", False),  # 午休
        (datetime(2026, 12, 21, 14, 30), "A", True),
        (datetime(2026, 12, 21, 15, 30), "A", False),  # A 股已收盘
        (datetime(2026, 12, 21, 15, 30), "HK", True),  # 港股还在交易
        (datetime(2026, 12, 21, 16, 30), "HK", False),
        (datetime(2026, 12, 21, 22, 0), None, False),
    ],
)
def test_market_open_windows(
    monkeypatch: pytest.MonkeyPatch, moment: datetime, market: str | None, expected: bool
) -> None:
    monkeypatch.setattr(live_quotes, "_a_trade_day", lambda _today: True)
    assert live_quotes.market_open(market, now=moment) is expected


def test_market_open_respects_a_share_holiday(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live_quotes, "_a_trade_day", lambda _today: False)
    assert live_quotes.market_open("A", now=datetime(2026, 12, 21, 10, 0)) is False
    # 港股没有节假日日历：A 股休市但港股时段内仍算开市
    assert live_quotes.market_open("HK", now=datetime(2026, 12, 21, 10, 0)) is True
