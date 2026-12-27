"""akshare 串行闸：同一进程里同一时刻只允许一个 akshare 调用。

交易页取新浪日线时，py_mini_racer(V8) 可能撞上另一路 akshare 抓取，
进程 FATAL 重启，在途的日K请求跟着失败。这里钉住两件事：闸本身互斥 / 可重入 /
等不到会超时；market / screener / fundamentals / health 四条 akshare 入口都走这个闸。
"""

from __future__ import annotations

import sys
import threading
import time
import types

import pandas as pd
import pytest

from stock_agent import screener
from stock_agent.sources import fundamentals, health, market
from stock_agent.sources.akshare_gate import akshare_gate


def _assert_gated(action, entered: threading.Event) -> None:
    """主线程持闸时 action 必须被挡住，放闸后要能进去——证明它先拿闸再调 akshare。"""
    started = threading.Event()
    errors: list[BaseException] = []

    def run() -> None:
        started.set()
        try:
            action()
        except BaseException as exc:  # noqa: BLE001 - 测试把子线程异常带回主线程断言
            errors.append(exc)

    with akshare_gate():
        worker = threading.Thread(target=run)
        worker.start()
        assert started.wait(2)
        assert not entered.wait(0.3), "akshare 调用没等闸，并发时会同时进 akshare"
    worker.join(timeout=3)
    assert not worker.is_alive()
    assert not errors, errors
    assert entered.is_set(), "放闸后调用没走到 akshare"


def test_akshare_gate_serializes_threads_and_is_reentrant() -> None:
    with akshare_gate():
        with akshare_gate():
            pass
    active = 0
    peak = 0
    guard = threading.Lock()

    def worker() -> None:
        nonlocal active, peak
        with akshare_gate():
            with guard:
                active += 1
                peak = max(peak, active)
            time.sleep(0.02)
            with guard:
                active -= 1

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert peak == 1


def test_akshare_gate_times_out_when_held() -> None:
    holding = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with akshare_gate():
            holding.set()
            release.wait(2)

    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert holding.wait(2)
        with pytest.raises(TimeoutError):
            with akshare_gate(timeout=0.05):
                pass
    finally:
        release.set()
        thread.join(timeout=2)


def test_market_sina_history_bars_waits_for_gate(monkeypatch) -> None:
    entered = threading.Event()

    class FakeAk:
        def stock_zh_a_hist_sina(self, **kwargs) -> pd.DataFrame:
            entered.set()
            return pd.DataFrame(
                {
                    "date": [pd.Timestamp("2026-12-15").date()],
                    "open": [10.0],
                    "high": [10.5],
                    "low": [9.8],
                    "close": [10.2],
                    "volume": [1000.0],
                }
            )

    monkeypatch.setattr(market, "_ak", lambda: FakeAk())
    _assert_gated(lambda: market.sina_history_bars("sh600519", "day"), entered)


def test_market_spot_listing_calls_wait_for_gate(monkeypatch) -> None:
    entered = threading.Event()

    class FakeAk:
        def stock_zh_a_spot_sina(self) -> pd.DataFrame:
            entered.set()
            return pd.DataFrame({"代码": ["sh600519"], "名称": ["贵州茅台"]})

        stock_zh_a_spot = stock_zh_a_spot_sina

    monkeypatch.setattr(market, "_ak", lambda: FakeAk())
    _assert_gated(market._sina_spot, entered)


def test_screener_akshare_call_waits_for_gate(monkeypatch) -> None:
    entered = threading.Event()

    class FakeAk:
        def stock_zcfz_em(self, date: str) -> pd.DataFrame:  # noqa: A002 - 对齐上游参数名
            entered.set()
            return pd.DataFrame(
                [
                    {
                        "股票代码": "000001",
                        "股票简称": "平安银行",
                        "资产-货币资金": 1.0,
                        "资产-应收账款": 1.0,
                        "资产-存货": 1.0,
                        "资产-总资产": 1.0,
                        "负债-总负债": 1.0,
                        "股东权益合计": 1.0,
                        "资产负债率": 1.0,
                    }
                ]
            )

    monkeypatch.setattr(screener, "_ak", lambda: FakeAk())
    _assert_gated(lambda: screener._balance_frame("20260930"), entered)


def test_fundamentals_ak_call_waits_for_gate(monkeypatch) -> None:
    entered = threading.Event()

    class FakeAk:
        def fx_central_parity_safe(self) -> pd.DataFrame:
            entered.set()
            return pd.DataFrame()

    monkeypatch.setattr(fundamentals, "_ak", lambda: FakeAk())
    _assert_gated(lambda: fundamentals._ak_call("fx_central_parity_safe"), entered)


def test_health_sina_spot_probes_wait_for_gate(monkeypatch) -> None:
    entered = threading.Event()

    def fake_spot() -> pd.DataFrame:
        entered.set()
        return pd.DataFrame({"代码": ["sh600519"] * 4000})

    def fake_hk_spot() -> pd.DataFrame:
        entered.set()
        return pd.DataFrame({"代码": ["hk00700"] * 2000})

    def fake_code_name() -> pd.DataFrame:
        entered.set()
        return pd.DataFrame(
            {"code": [f"{600000 + index:06d}" for index in range(4000)], "name": ["样例"] * 4000}
        )

    fake_module = types.SimpleNamespace(
        stock_zh_a_spot_sina=fake_spot,
        stock_hk_spot_sina=fake_hk_spot,
        stock_info_a_code_name=fake_code_name,
    )
    monkeypatch.setitem(sys.modules, "akshare", fake_module)
    monkeypatch.setattr(health, "_hk_preopen", lambda: False)
    _assert_gated(health._sina_spot, entered)
    entered.clear()
    _assert_gated(health._hk_sina_spot, entered)
    entered.clear()
    _assert_gated(health._exchange_spot, entered)
