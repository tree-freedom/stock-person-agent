"""百度估值源的口径锁：响应解析、自然日去重、PB 不按值去重。"""

from __future__ import annotations

import pytest

from stock_agent.sources import baidu


def _payload(body: list) -> dict:
    return {
        "Result": [
            {
                "DisplayData": {
                    "resultData": {
                        "tplData": {
                            "result": {"chartInfo": [{"body": body}]}
                        }
                    }
                }
            }
        ]
    }


def test_points_reads_the_nested_shape() -> None:
    body = [["2026-12-11", 9.7], ["2026-12-12", 9.7]]
    assert baidu._points(_payload(body)) == body


def test_points_raises_on_unknown_shape() -> None:
    with pytest.raises(RuntimeError):
        baidu._points({"Result": []})


def test_dedupe_drops_carried_forward_days() -> None:
    """周末和假期是抄前一天的值，压掉才不会把分位分母撑大。"""
    rows = [
        ("2026-01-01", 1.0),
        ("2026-01-02", 1.0),
        ("2026-01-03", 2.0),
        ("2026-01-04", 2.0),
        ("2026-01-05", 3.0),
    ]
    assert baidu._dedupe(rows) == [
        ("2026-01-01", 1.0),
        ("2026-01-03", 2.0),
        ("2026-01-05", 3.0),
    ]


def test_hk_series_keeps_pb_on_every_trading_day(monkeypatch: pytest.MonkeyPatch) -> None:
    """PB 只有两位小数，按值去重会把大半个序列压没 —— 它只能跟着 PE 的日期走。"""
    pe_rows = [
        ("2026-01-01", 10.0),
        ("2026-01-02", 10.0),   # 抄前一天的
        ("2026-01-03", 10.5),
        ("2026-01-04", 10.5),   # 抄前一天的
    ]
    pb_rows = [
        ("2026-01-01", 1.2),
        ("2026-01-02", 1.2),
        ("2026-01-03", 1.2),    # 值没变，但这是真的交易日
        ("2026-01-04", 1.3),
    ]

    def fake_raw(code: str, indicator: str, period: str):
        return pe_rows if indicator == baidu.PE_INDICATOR else pb_rows

    monkeypatch.setattr(baidu, "_raw", fake_raw)
    series = baidu.hk_series("00696")
    assert [row[0] for row in series] == ["2026-01-01", "2026-01-03"]
    # 两个交易日都有 PB，1.2 那次没被当成重复丢掉
    assert [row[2] for row in series] == [1.2, 1.2]


def test_hk_series_leaves_missing_pb_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_raw(code: str, indicator: str, period: str):
        if indicator == baidu.PE_INDICATOR:
            return [("2026-01-01", 10.0)]
        return []

    monkeypatch.setattr(baidu, "_raw", fake_raw)
    assert baidu.hk_series("00696") == [("2026-01-01", 10.0, None)]
