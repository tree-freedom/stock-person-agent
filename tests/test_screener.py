"""自定义筛选的口径锁：条件真的生效、坏条件进不来、面板只拉一次。

这里不联网：拉数那层用假数据源替掉，筛选那层直接喂构造好的面板。
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, date, datetime, timedelta

import pandas as pd
import pytest

from stock_agent import screener

_ZCFZ = [
    "股票代码", "股票简称", "资产-货币资金", "资产-应收账款", "资产-存货",
    "资产-总资产", "负债-总负债", "股东权益合计", "资产负债率",
]
_YJBB = [
    "股票代码", "净利润-净利润", "营业总收入-营业总收入", "营业总收入-同比增长",
    "净利润-同比增长", "每股收益", "每股净资产", "净资产收益率", "销售毛利率",
    "每股经营现金流量", "所处行业",
]
_XJLL = [
    "股票代码", "经营性现金流-现金流量净额", "投资性现金流-现金流量净额",
    "融资性现金流-现金流量净额",
]
_FHPS = ["代码", "现金分红-现金分红比例", "总股本", "除权除息日", "预案公告日"]
_REPURCHASE = ["股票代码", "已回购金额", "回购起始时间"]


class _FakeAk:
    """假 akshare：只实现 build_panel 会用到的那几个接口，按报告期给表。"""

    def __init__(self, frames: dict[str, pd.DataFrame]) -> None:
        self.frames = frames

    def _get(self, key: str, columns: list[str]) -> pd.DataFrame:
        return self.frames.get(key, pd.DataFrame(columns=columns))

    def stock_zcfz_em(self, date: str) -> pd.DataFrame:  # noqa: A002 - 对齐上游参数名
        return self._get(f"zcfz:{date}", _ZCFZ)

    def stock_yjbb_em(self, date: str) -> pd.DataFrame:  # noqa: A002 - 对齐上游参数名
        return self._get(f"yjbb:{date}", _YJBB)

    def stock_xjll_em(self, date: str) -> pd.DataFrame:  # noqa: A002 - 对齐上游参数名
        return self._get(f"xjll:{date}", _XJLL)

    def stock_fhps_em(self, date: str) -> pd.DataFrame:  # noqa: A002 - 对齐上游参数名
        return self._get(f"fhps:{date}", _FHPS)

    def stock_repurchase_em(self) -> pd.DataFrame:
        return self._get("repurchase", _REPURCHASE)


def _row(columns: list[str], *values: object) -> list[object]:
    assert len(values) == len(columns)
    return list(values)


# 三只票：000001 全中；000002 负债重、估值贵；000003 财务和 000001 一样但取不到行情
_FAKE_FRAMES = {
    "zcfz:20260930": pd.DataFrame(
        [
            _row(_ZCFZ, "000001", "全中", 200.0, 30.0, 20.0, 500.0, 100.0, 400.0, 20.0),
            _row(_ZCFZ, "000002", "负债重", 100.0, 10.0, 40.0, 500.0, 300.0, 200.0, 60.0),
            _row(_ZCFZ, "000003", "没行情", 200.0, 30.0, 20.0, 500.0, 100.0, 400.0, 20.0),
        ],
        columns=_ZCFZ,
    ),
    "yjbb:20260930": pd.DataFrame(
        [
            _row(_YJBB, "000001", 116.0, 1000.0, 10.0, 20.0, 1.16, 4.0, 15.0, 30.0, 1.5, "半导体"),
            _row(_YJBB, "000002", 50.0, 800.0, 5.0, -10.0, 0.5, 2.0, 8.0, 20.0, 0.8, "银行"),
            _row(_YJBB, "000003", 116.0, 1000.0, 10.0, 20.0, 1.16, 4.0, 15.0, 30.0, 1.5, "半导体"),
        ],
        columns=_YJBB,
    ),
    "yjbb:20251231": pd.DataFrame(
        [_row(_YJBB, "000001", 60.0, 900.0, 0.0, 0.0, 0.6, 3.8, 12.0, 28.0, 1.2, "半导体")],
        columns=_YJBB,
    ),
    "yjbb:20250930": pd.DataFrame(
        [_row(_YJBB, "000001", 44.0, 700.0, 0.0, 0.0, 0.44, 3.7, 11.0, 27.0, 1.1, "半导体")],
        columns=_YJBB,
    ),
    "xjll:20260930": pd.DataFrame(
        [
            _row(_XJLL, "000001", 200.0, -50.0, -20.0),
            _row(_XJLL, "000002", 100.0, -30.0, -10.0),
        ],
        columns=_XJLL,
    ),
    "fhps:20260630": pd.DataFrame(
        [
            _row(_FHPS, "000001", 3.0, 200.0, "2026-06-10", "2026-03-28"),
            _row(_FHPS, "000002", 1.0, 200.0, "2026-06-10", "2026-03-28"),
        ],
        columns=_FHPS,
    ),
    "repurchase": pd.DataFrame(
        [_row(_REPURCHASE, "000002", 80.0, "2026-03-01")],
        columns=_REPURCHASE,
    ),
}
_FAKE_QUOTES = {
    "000001": {
        "code": "000001", "name": "全中", "last_price": 10.0, "prev_close": 9.5,
        "pe_ttm": 5.0, "pb": 1.2,
        "market_cap": 1000.0, "float_cap": 800.0, "turnover_pct": 1.5, "amount": 5e7,
    },
    "000002": {
        "code": "000002", "name": "负债重", "last_price": 8.0, "prev_close": 10.0,
        "pe_ttm": 20.0, "pb": 2.0,
        "market_cap": 2000.0, "float_cap": 1500.0, "turnover_pct": 0.8, "amount": 3e7,
    },
}


def _fake_panel(monkeypatch: pytest.MonkeyPatch) -> pd.DataFrame:
    monkeypatch.setattr(screener, "MIN_PERIOD_ROWS", 1)
    monkeypatch.setattr(screener, "_ak", lambda: _FakeAk(_FAKE_FRAMES))
    monkeypatch.setattr(
        screener, "_quotes", lambda codes: {c: _FAKE_QUOTES[c] for c in codes if c in _FAKE_QUOTES}
    )
    panel, meta = screener.build_panel(date(2026, 12, 10))
    assert meta["period"] == "20260930"
    assert meta["quoted"] == 2
    return panel


def test_recent_periods_are_newest_first_and_skip_the_future() -> None:
    """报告期还没到的不能进列表：12-10 那天 2026 年报根本不存在。"""
    assert screener.recent_periods(date(2026, 12, 10), 6) == [
        "20260930",
        "20260630",
        "20260331",
        "20251231",
        "20250930",
        "20250630",
    ]


def test_panel_has_every_metric_the_catalog_promises(monkeypatch: pytest.MonkeyPatch) -> None:
    """目录里列的指标必须真的在面板里，否则 AI 翻译出来的条件会落空。"""
    panel = _fake_panel(monkeypatch)
    assert [m.key for m in screener.METRICS if m.key not in panel.columns] == []
    assert len(panel) == 3


def test_panel_derives_the_ratio_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    """派生指标按定义算：净现金、回报率、派息率、净利率。"""
    panel = _fake_panel(monkeypatch).set_index("code")
    row = panel.loc["000001"]
    assert row["net_cash"] == 100.0
    assert row["net_cash_to_cap_pct"] == pytest.approx(10.0)
    assert row["dividend"] == pytest.approx(60.0)
    assert row["dividend_yield_pct"] == pytest.approx(6.0)
    assert row["total_yield_pct"] == pytest.approx(6.0)
    assert row["net_profit_ttm"] == pytest.approx(132.0)  # 60 + 116 − 44
    assert row["payout_ratio_pct"] == pytest.approx(60 / 132 * 100)
    assert row["net_margin_pct"] == pytest.approx(11.6)
    # 回购只算窗口内起始的方案：000002 的 80 元在窗口里
    assert panel.loc["000002", "buyback"] == pytest.approx(80.0)
    assert panel.loc["000002", "total_yield_pct"] == pytest.approx(5.0)
    # 涨跌幅用现价和昨收算：正涨、负跌，没行情的票留空
    assert row["change_pct"] == pytest.approx((10.0 - 9.5) / 9.5 * 100)
    assert panel.loc["000002", "change_pct"] == pytest.approx(-20.0)
    assert pd.isna(panel.loc["000003", "change_pct"])


def test_change_pct_leaves_missing_or_nonpositive_prev_close_empty() -> None:
    """昨收缺失或为 0 时不给涨跌幅，不能把空值当 0%。"""
    result = screener._change_pct(
        pd.Series([10.0, 8.0, 5.0, 7.0]),
        pd.Series([9.5, 10.0, None, 0.0]),
    )
    assert result.iloc[0] == pytest.approx((10.0 - 9.5) / 9.5 * 100)
    assert result.iloc[1] == pytest.approx(-20.0)
    assert pd.isna(result.iloc[2])
    assert pd.isna(result.iloc[3])


def _mover_panel() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "code": ["000001", "000002", "000003", "000004"],
            "name": ["甲", "乙", "丙", "丁"],
            "industry": ["半导体", "银行", "白酒", "地产"],
            "price": [10.0, 8.0, 6.0, 5.0],
            "change_pct": [2.0, -3.0, None, 5.0],
            "amount": [100.0, 500.0, 300.0, None],
            "turnover_pct": [1.0, 3.0, 2.0, None],
            "market_cap": [1000.0, 2000.0, 3000.0, None],
            "pe_ttm": [10.0, 20.0, 30.0, None],
            "dividend_yield_pct": [1.0, 4.0, 3.0, None],
        }
    )


def test_rank_panel_maps_six_lists_and_puts_nulls_last() -> None:
    """六个榜单按各自字段排序；涨跌榜单空值排最后。"""
    panel = _mover_panel()
    expected = {
        "gainers": ["000004", "000001", "000002", "000003"],
        "losers": ["000002", "000001", "000004", "000003"],
        "turnover": ["000002", "000003", "000001", "000004"],
        "turnover_rate": ["000002", "000003", "000001", "000004"],
        "mega_cap": ["000003", "000002", "000001", "000004"],
        "dividend": ["000002", "000003", "000001", "000004"],
    }
    for list_key, codes in expected.items():
        result = screener.rank_panel(panel, list_key, market="A", limit=100)
        assert result["list"] == list_key
        assert [item["code"] for item in result["items"]] == codes
        assert result["counts"] == {"universe": 4, "returned": 4}
        assert all(item["market"] == "A" for item in result["items"])
    # 跌幅榜也是空值排最后：000003 没涨跌幅不能排第一
    losers = screener.rank_panel(panel, "losers", market="HK", limit=2)
    assert [item["code"] for item in losers["items"]] == ["000002", "000001"]
    assert losers["counts"] == {"universe": 4, "returned": 2}
    assert all(item["market"] == "HK" for item in losers["items"])
    assert "change_pct" in losers["items"][0]
    with pytest.raises(ValueError, match="榜单"):
        screener.rank_panel(panel, "unknown")
    with pytest.raises(ValueError, match="市场"):
        screener.rank_panel(panel, "gainers", market="US")


def test_default_conditions_need_every_step(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认口径四条是「且」，少中一条都进不来，漏斗每一步的剩余只数要对得上。"""
    panel = _fake_panel(monkeypatch)
    result = screener.apply_filters(panel, screener.DEFAULT_CONDITIONS)

    assert result["counts"] == {"universe": 3, "passed": 1, "returned": 1}
    assert [step["remaining"] for step in result["steps"]] == [2, 1, 1, 1]
    assert [item["code"] for item in result["items"]] == ["000001"]


def test_a_stock_without_a_quote_never_passes_a_market_condition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缺行情的票在 PE / 市值这类条件上必须落空，不能拿 NaN 当通过。"""
    panel = _fake_panel(monkeypatch)
    only_net_cash = screener.apply_filters(panel, [{"metric": "net_cash", "op": "gt", "value": 0}])
    assert {item["code"] for item in only_net_cash["items"]} == {"000001", "000003"}

    with_pe = screener.apply_filters(
        panel,
        [
            {"metric": "net_cash", "op": "gt", "value": 0},
            {"metric": "pe_ttm", "op": "gt", "value": 0},
        ],
    )
    assert [item["code"] for item in with_pe["items"]] == ["000001"]


def _mini(**columns: object) -> pd.DataFrame:
    return pd.DataFrame(columns)


def test_between_and_in_operators() -> None:
    """区间和枚举都要真的生效，且边界是闭的。"""
    panel = _mini(
        code=["000001", "000002", "000003", "000004"],
        name=["甲", "乙", "丙", "丁"],
        pe_ttm=[5.0, 10.0, 15.0, 20.0],
        industry=["半导体", "银行", "白酒", "半导体"],
    )
    between = screener.apply_filters(
        panel,
        [{"metric": "pe_ttm", "op": "between", "value": [10, 15]}],
        sort="pe_ttm",
        descending=False,
    )
    assert [item["code"] for item in between["items"]] == ["000002", "000003"]

    within = screener.apply_filters(
        panel, [{"metric": "industry", "op": "in", "value": ["半导体", "白酒"]}]
    )
    assert {item["code"] for item in within["items"]} == {"000001", "000003", "000004"}


def test_or_logic_unions_the_conditions() -> None:
    """「任一满足」是并集：漏斗第二段的剩余只会变多。"""
    panel = _mini(
        code=["000001", "000002", "000003"],
        name=["甲", "乙", "丙"],
        pe_ttm=[5.0, 20.0, 30.0],
        industry=["半导体", "银行", "白酒"],
    )
    result = screener.apply_filters(
        panel,
        [
            {"metric": "pe_ttm", "op": "lt", "value": 10},
            {"metric": "industry", "op": "eq", "value": "银行"},
        ],
        logic="or",
    )
    assert [step["remaining"] for step in result["steps"]] == [1, 2]
    assert {item["code"] for item in result["items"]} == {"000001", "000002"}


def test_text_metric_rejects_numeric_operators() -> None:
    """行业是文字，> < 这种比大小必须直接报错，不能悄悄转成 0。"""
    panel = _mini(code=["000001"], name=["甲"], industry=["半导体"])
    with pytest.raises(ValueError, match="文字"):
        screener.apply_filters(panel, [{"metric": "industry", "op": "gt", "value": 1}])


def test_unknown_metric_is_rejected_with_its_position() -> None:
    """目录里没有的指标要报错并指出是第几条，不能拿近似指标顶替。"""
    panel = _mini(code=["000001"], name=["甲"], pe_ttm=[5.0])
    with pytest.raises(ValueError, match="第 2 条：没有「股息率连续三年」这个指标"):
        screener.apply_filters(
            panel,
            [
                {"metric": "pe_ttm", "op": "lt", "value": 10},
                {"metric": "股息率连续三年", "op": "gt", "value": 3},
            ],
        )


def test_between_needs_two_numbers_in_order() -> None:
    panel = _mini(code=["000001"], name=["甲"], pe_ttm=[5.0])
    with pytest.raises(ValueError, match="两个数"):
        screener.apply_filters(panel, [{"metric": "pe_ttm", "op": "between", "value": [10]}])
    with pytest.raises(ValueError, match="下限不能大于上限"):
        screener.apply_filters(panel, [{"metric": "pe_ttm", "op": "between", "value": [10, 1]}])


def test_sort_and_limit_keep_missing_values_last() -> None:
    """排序缺值放最后，limit 只截返回行、不改命中总数；NaN 进 JSON 前要变 None。"""
    panel = _mini(
        code=["000001", "000002", "000003"],
        name=["甲", "乙", "丙"],
        industry=["半导体", "半导体", "半导体"],
        total_yield_pct=[1.0, float("nan"), 3.0],
    )
    # 条件用文字指标，这样缺值那行也能进结果（数字比较遇到 NaN 一律不命中）
    hit_all = [{"metric": "industry", "op": "eq", "value": "半导体"}]
    result = screener.apply_filters(
        panel, hit_all, sort="total_yield_pct", descending=True, limit=2
    )
    assert result["counts"] == {"universe": 3, "passed": 3, "returned": 2}
    assert [item["code"] for item in result["items"]] == ["000003", "000001"]

    everything = screener.apply_filters(panel, hit_all, sort="total_yield_pct")
    assert everything["items"][-1]["code"] == "000002"
    assert everything["items"][-1]["total_yield_pct"] is None


def test_records_are_json_safe() -> None:
    """整列恰好是整数时是 numpy int64，json 编不了；缺值要变 None。"""
    import json

    panel = _mini(
        code=["000001", "000002"],
        name=["甲", "乙"],
        industry=["半导体", "半导体"],
        market_cap=pd.Series([100, 200], dtype="int64"),
        pe_ttm=[5.0, float("nan")],
    )
    result = screener.apply_filters(
        panel, [{"metric": "industry", "op": "eq", "value": "半导体"}], sort="pe_ttm"
    )

    json.dumps(result["items"])
    assert result["items"][0]["market_cap"] == 100
    assert isinstance(result["items"][0]["market_cap"], int)
    assert result["items"][1]["pe_ttm"] is None


def test_sanitize_conditions_drops_bad_ones_and_explains() -> None:
    """AI 翻译出来的坏条件要剔除并说明，不能让整次解析失败，也不能混进筛选。"""
    cleaned, rejected = screener.sanitize_conditions(
        [
            {"metric": "pe_ttm", "op": "lt", "value": 10},
            {"metric": "股息率连续三年", "op": "gt", "value": 3},
            {"metric": "industry", "op": "gt", "value": 1},
        ]
    )
    assert cleaned == [{"metric": "pe_ttm", "op": "lt", "value": 10.0}]
    assert len(rejected) == 2
    assert "没有「股息率连续三年」这个指标" in rejected[0]
    assert "文字" in rejected[1]


def test_ttm_profit_needs_all_three_legs(monkeypatch: pytest.MonkeyPatch) -> None:
    """缺一条腿就是 NaN，不拿 0 补：补出来的 TTM 会把亏损票算成盈利。"""
    frames = {
        "20251231": pd.DataFrame({"net_profit": [60.0, 60.0]}, index=["000001", "000002"]),
        "20250930": pd.DataFrame({"net_profit": [44.0]}, index=["000001"]),
    }
    monkeypatch.setattr(screener, "_yjbb_frame", lambda period: frames[period])
    current = pd.DataFrame({"net_profit": [116.0, 116.0]}, index=["000001", "000002"])

    ttm = screener._ttm_profit("20260930", current)

    assert ttm["000001"] == pytest.approx(132.0)
    assert pd.isna(ttm["000002"])


def test_dividend_frame_uses_per_10_shares_and_the_window() -> None:
    """分红总额 = 每 10 股派息 ÷ 10 × 总股本；窗口外的不算，还没除权的按预案日算。"""
    frames = {
        "fhps:20251231": pd.DataFrame(
            [
                ["000001", 3.79, 1_000_000_000, "2026-06-10", "2026-03-28"],
                ["000002", 1.00, 1_000_000_000, "2025-06-10", "2025-04-01"],
                ["000003", 2.00, 1_000_000_000, None, "2026-03-01"],
            ],
            columns=_FHPS,
        ),
        "fhps:20260630": pd.DataFrame(
            [["000001", 8.87, 1_000_000_000, "2026-10-30", "2026-08-28"]],
            columns=_FHPS,
        ),
    }
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(screener, "_ak", lambda: _FakeAk(frames))
    try:
        totals = screener._dividend_frame(
            date(2026, 12, 10), date(2025, 12, 10), date(2026, 12, 10)
        )
    finally:
        monkeypatch.undo()

    assert totals["000001"] == pytest.approx(1_266_000_000.0)
    assert totals["000003"] == pytest.approx(200_000_000.0)
    assert "000002" not in totals


def test_get_panel_reuses_the_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """半小时内重复筛选不该重拉全市场：一次要打一百多个上游请求。"""
    calls: list[int] = []
    panel = _mini(code=["000001"], name=["甲"])
    meta = {"period": "20260930", "window_start": "2025-12-10", "window_end": "2026-12-10"}

    def fake_build() -> tuple[pd.DataFrame, dict[str, str]]:
        calls.append(1)
        return panel, meta

    monkeypatch.setattr(screener, "build_panel", fake_build)
    monkeypatch.setattr(screener, "_PANEL_CACHE", {})

    first = screener.get_panel()
    second = screener.get_panel()
    screener.get_panel(refresh=True)

    assert len(calls) == 2
    assert second is first


def _wait_for(status: str, timeout: float = 5.0) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    state = screener.panel_state()
    while state["status"] != status and time.monotonic() < deadline:
        time.sleep(0.02)
        state = screener.panel_state()
    return state


def _reset_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(screener, "_PANEL_CACHE", {})
    monkeypatch.setattr(
        screener,
        "_BUILD",
        {
            market: {"status": "idle", "error": "", "started_at": 0.0}
            for market in screener.MARKETS
        },
    )


def test_start_panel_build_runs_once_and_reports_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """拉数在后台跑：重复点不重复起线程，拉完状态变 ready 且带上报告期。"""
    _reset_state(monkeypatch)
    entered = threading.Event()
    release = threading.Event()
    calls: list[int] = []

    def slow_build() -> tuple[pd.DataFrame, dict[str, str]]:
        calls.append(1)
        entered.set()
        release.wait(5)
        return _mini(code=["000001"], name=["甲"]), {"period": "20260930"}

    monkeypatch.setattr(screener, "build_panel", slow_build)

    assert screener.start_panel_build()["status"] == "building"
    assert screener.start_panel_build()["status"] == "building"
    assert entered.wait(5)
    assert screener.current_panel() is None
    release.set()

    state = _wait_for("ready")
    assert state["status"] == "ready"
    assert state["period"] == "20260930"
    assert len(calls) == 1
    assert screener.current_panel() is not None


def test_refresh_rebuilds_even_when_the_cache_is_fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """「重新拉数」要真的重拉：缓存没过期也照样起线程，否则按钮等于没反应。"""
    _reset_state(monkeypatch)
    panel = _mini(code=["000001"], name=["甲"])
    meta = {"period": "20260930"}
    entered = threading.Event()
    release = threading.Event()
    calls: list[int] = []

    def slow_build() -> tuple[pd.DataFrame, dict[str, str]]:
        calls.append(1)
        entered.set()
        release.wait(5)
        return panel, meta

    monkeypatch.setattr(screener, "build_panel", slow_build)
    monkeypatch.setattr(screener, "_PANEL_CACHE", {"A": (time.monotonic(), (panel, meta))})

    assert screener.start_panel_build()["status"] == "ready"
    assert calls == []
    assert screener.start_panel_build(refresh=True)["status"] == "building"
    assert entered.wait(5)
    release.set()

    assert _wait_for("ready")["status"] == "ready"
    assert len(calls) == 1


def test_panel_build_failure_is_reported_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """上游挂了要留在状态里给用户看，不能让页面一直转圈。"""
    _reset_state(monkeypatch)

    def boom() -> tuple[pd.DataFrame, dict[str, str]]:
        raise RuntimeError("东财限流了")

    monkeypatch.setattr(screener, "build_panel", boom)
    screener.start_panel_build()

    state = _wait_for("failed")
    assert state["status"] == "failed"
    assert "东财限流了" in str(state["error"])
    assert screener.current_panel() is None


def test_stale_panel_is_still_usable_but_marked(monkeypatch: pytest.MonkeyPatch) -> None:
    """超过半小时的面板还能筛，但要标成 stale，不能假装是新的。"""
    _reset_state(monkeypatch)
    panel = _mini(code=["000001"], name=["甲"])
    monkeypatch.setattr(
        screener,
        "_PANEL_CACHE",
        {"A": (time.monotonic() - screener.CACHE_TTL_SECONDS - 1, (panel, {}))},
    )

    state = screener.panel_state()
    assert state["status"] == "stale"
    assert screener.current_panel() is not None


# ---------- 港股面板 ----------

def _fake_hk_universe() -> pd.DataFrame:
    """新浪港股全市场表的行情部分：现价、涨跌幅、成交量、成交额。"""
    return pd.DataFrame(
        {
            "code": ["00700", "00883", "09988"],
            "name": ["腾讯控股", "中国海洋石油", "阿里巴巴-W"],
            "price": [349.4, 22.5, 72.85],
            "change_pct": [0.52, -1.2, 1.1],
            "volume": [1.4e7, 2.0e8, 3.0e7],
            "amount": [5.2e10, 4.5e9, 2.2e9],
        }
    )


def _fake_hk_fundamentals() -> dict[str, dict[str, object]]:
    """东财逐只取的财务指标。09988 这只没取到，面板里要留着，只是那几列空着。"""
    return {
        "00700": {
            "pe_ttm": 11.61, "pb": 2.25, "roe": 15.03, "roa": 6.4,
            "market_cap": 3.17e12, "float_cap": 3.17e12, "dividend_yield_pct": 1.52,
            "payout_ratio_pct": 20.1, "revenue": 751.8e9, "net_profit": 224.8e9,
            "net_margin_pct": 29.9, "eps": 24.15, "bps": 120.0,
            "ocf_per_share": 30.5, "dividend_per_share": 5.3,
        },
        "00883": {
            "pe_ttm": 6.29, "pb": 1.1, "roe": 14.44, "roa": 8.2,
            "market_cap": 1.02e12, "float_cap": 1.02e12, "dividend_yield_pct": 4.2,
            "payout_ratio_pct": 45.0, "revenue": 380.0e9, "net_profit": 65.0e9,
            "net_margin_pct": 17.1, "eps": 1.4, "bps": 9.7,
            "ocf_per_share": 2.1, "dividend_per_share": 0.9,
        },
    }


def test_sync_hk_fundamentals_keeps_stale_store_when_refresh_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """上游刷新失败时保留库里旧指标，别把全市场基本面清空成 0 只。"""
    from stock_agent import database

    stale_at = datetime.now(UTC) - timedelta(days=3)
    old_payload = {"pe_ttm": 8.0, "dividend_yield_pct": 4.0}
    new_payload = {"pe_ttm": 9.0, "dividend_yield_pct": 3.5}
    added: list[object] = []

    class _Row:
        def __init__(self, code: str, payload: dict[str, float]) -> None:
            self.code = code
            self.payload = payload
            self.updated_at = stale_at

    class _Query:
        def all(self) -> list[_Row]:
            return [_Row("00005", old_payload), _Row("00700", old_payload)]

    class _Session:
        def query(self, _model: object) -> _Query:
            return _Query()

        def get(self, _model: object, _code: str) -> None:
            return None

        def add(self, row: object) -> None:
            added.append(row)

        def commit(self) -> None:
            return None

        def close(self) -> None:
            return None

    monkeypatch.setattr(database, "SessionLocal", _Session)
    monkeypatch.setattr(
        screener.hk, "hk_indicators", lambda codes, progress=None: {"00005": new_payload}
    )

    result = screener._sync_hk_fundamentals(["00005", "00700"])

    assert result["00005"] == new_payload
    assert result["00700"] == old_payload
    assert [getattr(row, "code", None) for row in added] == ["00005"]


def test_sync_hk_fundamentals_force_refresh_bypasses_ttl_and_keeps_old_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """定时任务 force=True 时即使库里还新鲜也要重拉；拉不到的单只保留旧值。"""
    from stock_agent import database

    fresh_at = datetime.now(UTC)
    old_payload = {"pe_ttm": 8.0, "dividend_yield_pct": 4.0, "payout_ratio_pct": 50.0}
    new_payload = {"pe_ttm": 9.0, "dividend_yield_pct": 3.5, "payout_ratio_pct": 45.0}
    added: list[object] = []
    calls: list[list[str]] = []

    class _Row:
        def __init__(self, code: str, payload: dict[str, float]) -> None:
            self.code = code
            self.payload = payload
            self.updated_at = fresh_at

    rows = {
        "00005": _Row("00005", old_payload),
        "00700": _Row("00700", old_payload),
    }

    class _Query:
        def all(self) -> list[_Row]:
            return list(rows.values())

    class _Session:
        def query(self, _model: object) -> _Query:
            return _Query()

        def get(self, _model: object, code: str) -> _Row | None:
            return rows.get(code)

        def add(self, row: object) -> None:
            added.append(row)

        def commit(self) -> None:
            return None

        def close(self) -> None:
            return None

    def fake_indicators(
        codes: list[str], progress: object = None
    ) -> dict[str, dict[str, float]]:
        calls.append(list(codes))
        return {"00005": new_payload}

    monkeypatch.setattr(database, "SessionLocal", _Session)
    monkeypatch.setattr(screener.hk, "hk_indicators", fake_indicators)

    fresh_result = screener._sync_hk_fundamentals(["00005", "00700"])

    assert fresh_result == {"00005": old_payload, "00700": old_payload}
    assert calls == []

    result = screener._sync_hk_fundamentals(["00005", "00700"], force=True)

    assert calls == [["00005", "00700"]]
    assert result["00005"] == new_payload
    assert result["00700"] == old_payload
    assert added == []


def test_hk_catalog_is_exactly_what_the_sources_give() -> None:
    """港股目录：行情/财务 22 项 + B2 烟蒂研究口径 22 项。

    三个分位指标不是港股行情源给的，是估值分位模块算出来后并进来的，
    口径见 stock_agent/valuation.py。
    """
    assert [metric.key for metric in screener.HK_METRICS] == [
        "pe_ttm", "pb", "pe_percentile_3y", "pb_percentile_3y", "roe_trend_3y",
        "market_cap", "float_cap",
        "roe", "roa", "net_margin_pct", "revenue", "net_profit", "eps", "bps",
        "dividend_yield_pct", "payout_ratio_pct", "dividend_per_share",
        "ocf_per_share",
        "price", "change_pct", "amount", "turnover_pct",
        "pb_self", "mc_to_ncav", "adj_ncav_to_mc",
        "ncav", "adj_ncav",
        "net_cash_strict", "net_cash_broad",
        "net_cash_strict_to_mc", "net_cash_broad_to_mc",
        "broad_liquid_to_ca", "cash_to_ca", "receivables_to_ca",
        "inventory_property_to_ca", "related_party_to_ca",
        "adt20", "stale_days", "listing_years", "market_cap_check",
        "report_date", "currency", "board", "sector_group",
    ]
    assert screener.default_sort("HK") == "dividend_yield_pct"


def test_hk_panel_merges_percentile_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    """估值分位三列要真的合进港股面板。

    面板会先把目录里每个指标补成空列，列名和分位表撞上时
    pandas 会把合并结果改名成 xxx_x / xxx_y，原名就一直是空的。
    """
    from stock_agent import valuation

    monkeypatch.setattr(screener.hk, "hk_universe", _fake_hk_universe)
    monkeypatch.setattr(screener, "_sync_hk_fundamentals", lambda codes: _fake_hk_fundamentals())
    monkeypatch.setattr(screener, "_load_hk_snapshot_frames", screener._empty_hk_snapshot_frames)
    frame = pd.DataFrame(
        {
            "pe_percentile_3y": [12.5, 30.0, 5.0],
            "pb_percentile_3y": [8.0, 20.0, 1.0],
            "roe_trend_3y": [1.5, -2.0, 0.5],
        },
        index=pd.Index(["00700", "00883", "09988"], name="code"),
    )
    monkeypatch.setattr(valuation, "metric_frame", lambda market: frame)

    panel, _ = screener.build_hk_panel()

    assert [c for c in panel.columns if c.endswith("_x") or c.endswith("_y")] == []
    row = panel.set_index("code").loc["00700"]
    assert row["pe_percentile_3y"] == 12.5
    assert row["pb_percentile_3y"] == 8.0
    assert row["roe_trend_3y"] == 1.5


def test_hk_panel_merges_quotes_with_fundamentals(monkeypatch: pytest.MonkeyPatch) -> None:
    """行情来自新浪、财务指标来自逐只拉的两边要合成一张表；换手率自己算。"""
    monkeypatch.setattr(screener.hk, "hk_universe", _fake_hk_universe)
    monkeypatch.setattr(screener, "_sync_hk_fundamentals", lambda codes: _fake_hk_fundamentals())
    monkeypatch.setattr(screener, "_load_hk_snapshot_frames", screener._empty_hk_snapshot_frames)

    panel, meta = screener.build_hk_panel()

    assert list(panel["code"]) == ["00700", "00883", "09988"]
    assert [m.key for m in screener.HK_METRICS if m.key not in panel.columns] == []
    row = panel.set_index("code").loc["00700"]
    assert row["price"] == pytest.approx(349.4)
    assert row["roe"] == pytest.approx(15.03)
    assert row["dividend_yield_pct"] == pytest.approx(1.52)
    # 换手率 = 成交额 ÷ 港股市值
    assert row["turnover_pct"] == pytest.approx(5.2e10 / 3.17e12 * 100)
    # 没取到财务指标的票留在面板里，只是那几列空着
    assert pd.isna(panel.set_index("code").loc["09988", "roe"])
    assert meta["market"] == "HK"
    assert meta["period"] == ""
    assert meta["fundamentals"] == 2


def test_hk_default_conditions_run_on_the_hk_panel(monkeypatch: pytest.MonkeyPatch) -> None:
    """港股默认口径 = PE 在 0 到 10 之间、ROE > 10、股息率 > 3；A 股指标进不来。"""
    monkeypatch.setattr(screener.hk, "hk_universe", _fake_hk_universe)
    monkeypatch.setattr(screener, "_sync_hk_fundamentals", lambda codes: _fake_hk_fundamentals())
    monkeypatch.setattr(screener, "_load_hk_snapshot_frames", screener._empty_hk_snapshot_frames)
    panel, _ = screener.build_hk_panel()

    result = screener.apply_filters(
        panel, screener.HK_DEFAULT_CONDITIONS, market="HK", sort="dividend_yield_pct"
    )

    assert [item["code"] for item in result["items"]] == ["00883"]
    assert [step["remaining"] for step in result["steps"]] == [2, 1, 1, 1]

    with pytest.raises(ValueError, match="港股没有「net_cash」这个指标"):
        screener.apply_filters(
            panel, [{"metric": "net_cash", "op": "gt", "value": 0}], market="HK"
        )
    with pytest.raises(ValueError, match="没有「股息率连续三年」这个指标"):
        screener.apply_filters(
            panel, [{"metric": "股息率连续三年", "op": "gt", "value": 3}], market="HK"
        )

# ---------- 港股烟蒂研究口径 B2 ----------

def _b2_snapshot_frames() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    balances = pd.DataFrame(
        [
            {
                "code": "00700",
                "report_date": "2026-06-30",
                "statement_currency": "CNY",
                "ncav": 1000.0,
                "adj_ncav": 800.0,
                "net_cash_strict": 500.0,
                "net_cash_broad": 600.0,
                "broad_liquid_to_ca": 0.6,
                "cash_to_ca": 0.25,
                "receivables_to_ca": 0.2,
                "inventory_property_to_ca": 0.1,
                "related_party_to_ca": 0.02,
            },
            {
                "code": "00883",
                "report_date": "2026-03-31",
                "statement_currency": "HKD",
                "ncav": 200.0,
                "adj_ncav": 150.0,
                "net_cash_strict": 80.0,
                "net_cash_broad": 90.0,
                "broad_liquid_to_ca": 0.5,
                "cash_to_ca": 0.2,
                "receivables_to_ca": 0.1,
                "inventory_property_to_ca": 0.05,
                "related_party_to_ca": 0.01,
            },
        ]
    )
    markets = pd.DataFrame(
        [
            {
                "code": "00700",
                "trade_date": "2026-12-28",
                "market_cap_f10": 1000.0,
                "market_cap_check": "ok",
                "pb_self": 0.4,
                "mc_to_ncav": 0.5,
                "adt20": 2e6,
                "adt20_days": 20,
                "report_date_used": "2026-06-30",
                "stale_days": 181,
            },
            {
                "code": "00883",
                "trade_date": "2026-12-28",
                "market_cap_f10": 500.0,
                "market_cap_check": "fail",
                "pb_self": 0.8,
                "mc_to_ncav": 0.9,
                "adt20": 1e6,
                "adt20_days": 20,
                "report_date_used": "",
                "stale_days": None,
            },
        ]
    )
    metas = pd.DataFrame(
        [
            {
                "code": "00700",
                "board": "主板",
                "listing_date": "2020-01-01",
                "sector_group": "other",
            },
            {
                "code": "00883",
                "board": "主板",
                "listing_date": "2001-01-01",
                "sector_group": "financial",
            },
        ]
    )
    return balances, markets, metas


def test_hk_snapshot_merge_computes_b2_metrics() -> None:
    """B1 三张快照表合进港股面板：百分比、交叉比值、上市年数和缺失回退都要对。"""
    panel = pd.DataFrame(
        {
            "code": ["00700", "00883", "09988"],
            "name": ["腾讯控股", "中国海洋石油", "阿里巴巴-W"],
            "market_cap": [1000.0, float("nan"), float("nan")],
            "report_date": ["2026-05-31", "", "2026-05-31"],
            "price": [10.0, 20.0, 30.0],
        }
    )
    balances, markets, metas = _b2_snapshot_frames()

    merged = screener._merge_hk_snapshot_frames(
        panel, balances, markets, metas, as_of=date(2026, 12, 28)
    )

    row = merged.set_index("code").loc["00700"]
    assert row["report_date"] == "2026-06-30"
    assert row["currency"] == "CNY"
    assert row["board"] == "主板"
    assert row["sector_group"] == "其他"
    assert row["pb_self"] == pytest.approx(0.4)
    assert row["mc_to_ncav"] == pytest.approx(0.5)
    assert row["adj_ncav_to_mc"] == pytest.approx(0.8)
    assert row["net_cash_strict_to_mc"] == pytest.approx(0.5)
    assert row["net_cash_broad_to_mc"] == pytest.approx(0.6)
    assert row["broad_liquid_to_ca"] == pytest.approx(60.0)
    assert row["cash_to_ca"] == pytest.approx(25.0)
    assert row["receivables_to_ca"] == pytest.approx(20.0)
    assert row["inventory_property_to_ca"] == pytest.approx(10.0)
    assert row["related_party_to_ca"] == pytest.approx(2.0)
    assert row["adt20"] == pytest.approx(2e6)
    assert row["stale_days"] == pytest.approx(181)
    assert row["listing_years"] == pytest.approx(
        (date(2026, 12, 28) - date(2020, 1, 1)).days / 365.25
    )

    # 没有行情/报价市值的票用东财 F10 市值补上；报告期和 stale 回退到报表快照
    second = merged.set_index("code").loc["00883"]
    assert second["market_cap"] == pytest.approx(500.0)
    assert second["report_date"] == "2026-03-31"
    assert second["currency"] == "HKD"
    assert second["sector_group"] == "金融"
    assert second["stale_days"] == pytest.approx(
        (date(2026, 12, 28) - date(2026, 3, 31)).days
    )

    # 三张表都没有的票保留，新指标是缺失而不是 0；旧 report_date 回退算 stale
    missing = merged.set_index("code").loc["09988"]
    assert missing["sector_group"] == ""
    assert missing["board"] == ""
    assert missing["market_cap_check"] == ""
    assert pd.isna(missing["ncav"])
    assert pd.isna(missing["mc_to_ncav"])
    assert pd.isna(missing["adj_ncav_to_mc"])
    assert missing["report_date"] == "2026-05-31"
    assert missing["stale_days"] == pytest.approx(
        (date(2026, 12, 28) - date(2026, 5, 31)).days
    )


def test_hk_snapshot_merge_with_empty_frames_keeps_old_panel() -> None:
    """B1 表还没数据时，旧指标照常可用，新指标是空列，不伪造 0。"""
    panel = pd.DataFrame(
        {
            "code": ["00700"],
            "name": ["腾讯控股"],
            "market_cap": [3.17e12],
            "pe_ttm": [11.61],
            "dividend_yield_pct": [1.52],
        }
    )
    balances, markets, metas = screener._empty_hk_snapshot_frames()

    merged = screener._merge_hk_snapshot_frames(panel, balances, markets, metas)

    assert merged.loc[0, "pe_ttm"] == pytest.approx(11.61)
    assert merged.loc[0, "market_cap"] == pytest.approx(3.17e12)
    assert pd.isna(merged.loc[0, "ncav"])
    assert pd.isna(merged.loc[0, "mc_to_ncav"])
    assert merged.loc[0, "sector_group"] == ""
    assert merged.loc[0, "report_date"] == ""


def test_hk_research_presets_are_editable_and_keep_defaults() -> None:
    """4 个研究预置只读下发、可编辑副本；不改旧港股默认条件和默认排序。"""
    presets = screener.research_presets("HK")

    assert [item["name"] for item in presets] == [
        "严格净净资产",
        "净现金>市值",
        "宽口径深价值",
        "风险观察",
    ]
    assert [item["key"] for item in presets] == [
        "strict_net_net",
        "net_cash_over_cap",
        "wide_deep_value",
        "risk_watch",
    ]
    _, by_key = screener.catalog_of("HK")
    for item in presets:
        assert item["logic"] == "and"
        assert item["conditions"]
        assert item["sort"] in by_key
        assert isinstance(item["descending"], bool)
        assert screener.validate_conditions(item["conditions"], "HK") == item["conditions"]

    # 严格预置必须带回可编辑的文字条件和派生比值条件
    strict_metrics = [item["metric"] for item in presets[0]["conditions"]]
    assert "sector_group" in strict_metrics
    assert "board" in strict_metrics
    assert "market_cap_check" in strict_metrics
    assert "adj_ncav_to_mc" in strict_metrics

    # 旧默认条件和默认排序保持原样
    assert screener.HK_DEFAULT_CONDITIONS == [
        {"metric": "pe_ttm", "op": "gt", "value": 0},
        {"metric": "pe_ttm", "op": "lt", "value": 10},
        {"metric": "roe", "op": "gt", "value": 10},
        {"metric": "dividend_yield_pct", "op": "gt", "value": 3},
    ]
    assert screener.default_sort("HK") == "dividend_yield_pct"

    # 返回的是副本，改它不影响下一次下发
    presets[0]["conditions"][0]["value"] = "被改掉"
    presets[0]["conditions"].clear()
    again = screener.research_presets("HK")
    assert again[0]["conditions"][0] == {
        "metric": "sector_group",
        "op": "eq",
        "value": "其他",
    }
    assert len(again[0]["conditions"]) == 9

    assert screener.research_presets("A") == []
    with pytest.raises(ValueError, match="没有「US」这个市场"):
        screener.research_presets("US")


def test_hk_text_conditions_validate_like_the_catalog() -> None:
    """文字指标只接受 = / ≠（和 in 列表），数字操作符和空列表都要报错。"""
    assert screener.validate_conditions(
        [{"metric": "board", "op": "eq", "value": " 主板 "}], "HK"
    ) == [{"metric": "board", "op": "eq", "value": "主板"}]
    assert screener.validate_conditions(
        [{"metric": "sector_group", "op": "in", "value": ["其他", "物业管理"]}], "HK"
    ) == [{"metric": "sector_group", "op": "in", "value": ["其他", "物业管理"]}]

    with pytest.raises(ValueError, match="是文字，只能用 = 或 ≠"):
        screener.validate_conditions([{"metric": "board", "op": "gt", "value": 1}], "HK")
    with pytest.raises(ValueError, match="需要给一个非空列表"):
        screener.validate_conditions([{"metric": "sector_group", "op": "in", "value": []}], "HK")
    with pytest.raises(ValueError, match="取值必须是数字"):
        screener.validate_conditions([{"metric": "ncav", "op": "gt", "value": "很多"}], "HK")


def _b2_row(code: str, name: str, **overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "code": code,
        "name": name,
        "sector_group": "其他",
        "board": "主板",
        "listing_years": 10.0,
        "market_cap_check": "ok",
        "stale_days": 100.0,
        "market_cap": 2e9,
        "adt20": 3e6,
        "mc_to_ncav": 0.9,
        "adj_ncav_to_mc": 0.8,
        "net_cash_strict": 1e8,
        "net_cash_strict_to_mc": 0.05,
        "pb_self": 0.8,
        "dividend_yield_pct": 1.0,
    }
    row.update(overrides)
    return row


def _b2_filter_panel() -> pd.DataFrame:
    strict = {
        "sector_group": "其他",
        "board": "主板",
        "listing_years": 10.0,
        "market_cap_check": "ok",
        "stale_days": 100.0,
        "market_cap": 2e9,
        "adt20": 3e6,
        "adj_ncav_to_mc": 1.5,
        "net_cash_strict": 5e8,
        "net_cash_strict_to_mc": 2.5,
        "pb_self": 0.3,
        "dividend_yield_pct": 5.0,
    }
    rows = [
        _b2_row("00001", "严格A", **{**strict, "mc_to_ncav": 0.5}),
        _b2_row(
            "00002",
            "严格B",
            **{
                **strict,
                "mc_to_ncav": 0.6,
                "adj_ncav_to_mc": 1.2,
                "net_cash_strict_to_mc": 1.5,
                "market_cap": 5e9,
                "pb_self": 0.4,
                "dividend_yield_pct": 4.5,
            },
        ),
        _b2_row("00003", "风险A", mc_to_ncav=0.5, adj_ncav_to_mc=0.9, market_cap=2e8),
        _b2_row(
            "00004", "物业排除", sector_group="物业管理", mc_to_ncav=0.5, adj_ncav_to_mc=1.5
        ),
        _b2_row(
            "00005",
            "金融排除",
            sector_group="金融",
            mc_to_ncav=0.5,
            adj_ncav_to_mc=2.0,
            net_cash_strict_to_mc=3.0,
            pb_self=0.2,
            dividend_yield_pct=6.0,
        ),
        _b2_row(
            "00006",
            "宽口径",
            pb_self=0.45,
            net_cash_strict=1e8,
            net_cash_strict_to_mc=0.05,
            dividend_yield_pct=6.0,
        ),
        _b2_row(
            "00007",
            "数据缺失",
            listing_years=float("nan"),
            market_cap_check="",
            stale_days=float("nan"),
            market_cap=float("nan"),
            adt20=float("nan"),
            mc_to_ncav=float("nan"),
            adj_ncav_to_mc=float("nan"),
            net_cash_strict=float("nan"),
            net_cash_strict_to_mc=float("nan"),
            pb_self=float("nan"),
            dividend_yield_pct=float("nan"),
        ),
        _b2_row("00008", "GEM排除", board="GEM", mc_to_ncav=0.5, adj_ncav_to_mc=1.5),
        _b2_row("00009", "滞后期排除", stale_days=400.0, mc_to_ncav=0.5, adj_ncav_to_mc=1.5),
        _b2_row("00010", "风险B", mc_to_ncav=0.6, adj_ncav_to_mc=0.7, market_cap=2e8),
        _b2_row("00011", "缺ADT", adt20=float("nan"), mc_to_ncav=0.5, adj_ncav_to_mc=1.5),
        _b2_row("00012", "小市值", market_cap=5e7, mc_to_ncav=0.5, adj_ncav_to_mc=1.5),
        _b2_row("00013", "宽口径ADT小", adt20=1.5e6, pb_self=0.4, dividend_yield_pct=6.0),
        _b2_row("00014", "宽口径股息低", dividend_yield_pct=3.9, pb_self=0.4),
        _b2_row(
            "00015",
            "宽口径净现金负",
            net_cash_strict=-1.0,
            pb_self=0.4,
            dividend_yield_pct=6.0,
        ),
    ]
    return pd.DataFrame(rows)


def test_hk_research_presets_filter_and_sort() -> None:
    """4 个预置各自只留下符合口径的票，并按预置排序方向排列；缺失值不默认安全。"""
    panel = _b2_filter_panel()
    presets = {item["key"]: item for item in screener.research_presets("HK")}

    expected = {
        "strict_net_net": ["00001", "00002"],
        "net_cash_over_cap": ["00001", "00002"],
        "wide_deep_value": ["00001", "00002", "00006"],
        "risk_watch": ["00003", "00010"],
    }
    for key, codes in expected.items():
        preset = presets[key]
        result = screener.apply_filters(
            panel,
            preset["conditions"],
            logic=preset["logic"],
            sort=preset["sort"],
            descending=preset["descending"],
            market="HK",
        )
        assert [item["code"] for item in result["items"]] == codes
        assert result["counts"]["passed"] == len(codes)
        assert len(result["steps"]) == len(preset["conditions"])
        assert result["steps"][-1]["remaining"] == len(codes)

    strict_steps = screener.apply_filters(
        panel,
        presets["strict_net_net"]["conditions"],
        sort=presets["strict_net_net"]["sort"],
        descending=presets["strict_net_net"]["descending"],
        market="HK",
    )["steps"]
    assert strict_steps[0] == {
        "metric": "sector_group",
        "label": "行业分组",
        "op": "eq",
        "op_label": "=",
        "value": "其他",
        "remaining": 13,
    }

    # 空面板：4 个预置都返回 0 而不是报错
    empty = panel.iloc[0:0]
    for preset in presets.values():
        result = screener.apply_filters(
            empty,
            preset["conditions"],
            logic=preset["logic"],
            sort=preset["sort"],
            descending=preset["descending"],
            market="HK",
        )
        assert result["counts"] == {"universe": 0, "passed": 0, "returned": 0}
        assert result["items"] == []
        assert [step["remaining"] for step in result["steps"]] == [
            0
        ] * len(preset["conditions"])


def test_hk_build_panel_merges_b1_snapshot_into_research_preset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """端到端：build_hk_panel 读三张快照表后，严格净净资产预置能筛出目标票。"""
    from stock_agent import valuation

    monkeypatch.setattr(screener.hk, "hk_universe", _fake_hk_universe)
    monkeypatch.setattr(screener, "_sync_hk_fundamentals", lambda codes: _fake_hk_fundamentals())
    monkeypatch.setattr(screener, "_today", lambda: date(2026, 12, 28))
    monkeypatch.setattr(
        valuation,
        "metric_frame",
        lambda market: pd.DataFrame(
            columns=["pe_percentile_3y", "pb_percentile_3y", "roe_trend_3y"],
            index=pd.Index([], name="code"),
        ),
    )
    balances = pd.DataFrame(
        [
            {
                "code": "00700",
                "report_date": "2026-06-30",
                "statement_currency": "CNY",
                "ncav": 5e12,
                "adj_ncav": 4e12,
                "net_cash_strict": 2e12,
                "net_cash_broad": 2.5e12,
                "broad_liquid_to_ca": 0.85,
                "cash_to_ca": 0.4,
                "receivables_to_ca": 0.15,
                "inventory_property_to_ca": 0.1,
                "related_party_to_ca": 0.02,
            },
            {
                "code": "00883",
                "report_date": "2026-06-30",
                "statement_currency": "HKD",
                "ncav": 5e12,
                "adj_ncav": 1e12,
                "net_cash_strict": 1e12,
                "net_cash_broad": 1.2e12,
                "broad_liquid_to_ca": 0.5,
                "cash_to_ca": 0.2,
                "receivables_to_ca": 0.2,
                "inventory_property_to_ca": 0.1,
                "related_party_to_ca": 0.01,
            },
        ]
    )
    markets = pd.DataFrame(
        [
            {
                "code": "00700",
                "trade_date": "2026-12-28",
                "market_cap_f10": 3.17e12,
                "market_cap_check": "ok",
                "pb_self": 0.4,
                "mc_to_ncav": 0.5,
                "adt20": 2e6,
                "adt20_days": 20,
                "report_date_used": "2026-06-30",
                "stale_days": 181,
            },
            {
                "code": "00883",
                "trade_date": "2026-12-28",
                "market_cap_f10": 1.02e12,
                "market_cap_check": "ok",
                "pb_self": 0.8,
                "mc_to_ncav": 0.9,
                "adt20": 3e6,
                "adt20_days": 20,
                "report_date_used": "2026-06-30",
                "stale_days": 181,
            },
        ]
    )
    metas = pd.DataFrame(
        [
            {
                "code": "00700",
                "board": "主板",
                "listing_date": "2004-06-16",
                "sector_group": "other",
            },
            {
                "code": "00883",
                "board": "主板",
                "listing_date": "2001-02-28",
                "sector_group": "other",
            },
        ]
    )
    monkeypatch.setattr(
        screener, "_load_hk_snapshot_frames", lambda: (balances, markets, metas)
    )

    panel, _ = screener.build_hk_panel()
    preset = next(
        item for item in screener.research_presets("HK") if item["key"] == "strict_net_net"
    )

    assert [metric.key for metric in screener.HK_METRICS if metric.key not in panel.columns] == []
    row = panel.set_index("code").loc["00700"]
    assert row["sector_group"] == "其他"
    assert row["report_date"] == "2026-06-30"
    assert row["currency"] == "CNY"
    assert row["market_cap_check"] == "ok"
    assert row["pb_self"] == pytest.approx(0.4)
    assert row["adj_ncav_to_mc"] == pytest.approx(4e12 / 3.17e12)
    assert row["broad_liquid_to_ca"] == pytest.approx(85.0)
    assert row["listing_years"] == pytest.approx(
        (date(2026, 12, 28) - date(2004, 6, 16)).days / 365.25
    )
    missing = panel.set_index("code").loc["09988"]
    assert missing["sector_group"] == ""
    assert pd.isna(missing["mc_to_ncav"])

    result = screener.apply_filters(
        panel,
        preset["conditions"],
        logic=preset["logic"],
        sort=preset["sort"],
        descending=preset["descending"],
        market="HK",
    )
    assert [item["code"] for item in result["items"]] == ["00700"]
    assert result["counts"] == {"universe": 3, "passed": 1, "returned": 1}
    assert result["steps"][-1]["remaining"] == 1
