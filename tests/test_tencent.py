"""腾讯行情解析的离线单测。

重点不在"能不能取到"，而在单位：A 股成交额是万元、港股是元；市值是亿元。
这两处换算错了不会报错，只会让下游的估值分位和成交额筛选静默失真。
"""

from __future__ import annotations

import pandas as pd
import pytest

from stock_agent.sources import market, tencent


def _block(**fields: str) -> str:
    """按 qt.gtimg.cn 的 ~ 分隔顺序拼一条行情，未指定的位填空。"""
    row = [""] * 88
    for index, value in fields.items():
        row[int(index)] = value
    return 'v_sh600519="' + "~".join(row) + '";'


def test_a_share_amount_is_wan_yuan_and_cap_is_yi_yuan():
    payload = _block(
        **{
            "1": "贵州茅台",
            "2": "600519",
            "3": "1485.00",
            "4": "1481.78",
            "30": "20261203161433",
            "37": "440398",
            "38": "0.24",
            "39": "22.59",
            "45": "18563.71",
            "46": "6.84",
        }
    )
    quote = tencent._parse_quote_block(payload, "A")
    assert quote is not None
    assert quote["name"] == "贵州茅台"
    assert quote["last_price"] == 1485.0
    # 440398 万元 -> 44.04 亿元
    assert quote["amount"] == pytest.approx(4.40398e9, rel=1e-3)
    # 18563.71 亿元 -> 1.856 万亿元
    assert quote["market_cap"] == pytest.approx(1.856371e12, rel=1e-3)
    assert quote["pe_ttm"] == 22.59
    assert quote["pb"] == 6.84


def test_hk_amount_stays_yuan_and_pb_is_not_parsed():
    payload = _block(
        **{
            "1": "腾讯控股",
            "2": "00700",
            "3": "341.800",
            "37": "4625110465.372",
            "39": "12.48",
            "45": "31078.6600",
            # 港股这一位是英文名，不是市净率
            "46": "TENCENT",
        }
    )
    quote = tencent._parse_quote_block(payload, "HK")
    assert quote is not None
    assert quote["amount"] == pytest.approx(4.625110465372e9, rel=1e-6)
    assert quote["market_cap"] == pytest.approx(3.107866e12, rel=1e-3)
    assert quote["pb"] is None


def test_batch_quotes_recognizes_hk_with_v_prefix(monkeypatch):
    payload = _block(
        **{
            "1": "腾讯控股",
            "2": "00700",
            "3": "341.800",
            "37": "4625110465.372",
            "38": "0",
            "45": "31078.6600",
            "46": "TENCENT",
            "47": "1.54",
            "48": "633.70",
        }
    ).replace("v_sh600519", "v_hk00700")
    monkeypatch.setattr(tencent, "_get", lambda url, timeout=10: payload)
    batch = tencent.quotes(["hk00700"])
    quote = batch["v_hk00700"]
    # 港股成交额是元，不该再乘 1e4；涨停位不是港股口径，应为空
    assert quote["amount"] == pytest.approx(4.625110465372e9, rel=1e-6)
    assert quote["limit_up"] is None
    assert quote["limit_down"] is None
    assert quote["pb"] is None
    assert quote["turnover_pct"] is None


def test_a_share_extra_fields_volume_ratio_inner_outer_avg_price():
    payload = _block(
        **{
            "1": "海尔智家",
            "2": "600690",
            "3": "23.90",
            "4": "23.65",
            "7": "295367",
            "8": "225057",
            "44": "1466.15",
            "45": "2206.54",
            "49": "1.04",
            "50": "13",
            "51": "23.82",
        }
    )
    quote = tencent._parse_quote_block(payload, "A")
    assert quote is not None
    assert quote["volume_ratio"] == 1.04
    assert quote["avg_price"] == 23.82
    assert quote["outer_volume"] == 295367.0
    assert quote["inner_volume"] == 225057.0
    assert quote["float_cap"] == pytest.approx(1.46615e11, rel=1e-3)
    # A 股 48 / 49 是跌停价 / 量比，不是港股 52 周高低
    assert quote["week52_high"] is None
    assert quote["week52_low"] is None


def test_hk_extra_fields_volume_ratio_and_week52_range():
    payload = _block(
        **{
            "1": "腾讯控股",
            "2": "00700",
            "3": "341.800",
            "4": "339.000",
            "7": "0",
            "8": "0",
            "44": "31398.7878",
            "45": "31398.7878",
            "46": "TENCENT",
            "48": "633.700",
            "49": "333.000",
            "50": "0.75",
            "51": "29.64",
        }
    )
    quote = tencent._parse_quote_block(payload, "HK")
    assert quote is not None
    assert quote["volume_ratio"] == 0.75
    assert quote["week52_high"] == 633.7
    assert quote["week52_low"] == 333.0
    # 港股没有 A 股的内外盘 / 均价（51 是别的口径）
    assert quote["outer_volume"] is None
    assert quote["inner_volume"] is None
    assert quote["avg_price"] is None


def test_extra_quote_fields_missing_or_zero_are_none():
    payload = _block(
        **{"1": "停牌前", "2": "600001", "3": "5.00", "4": "5.00", "49": "0.00", "51": ""}
    )
    quote = tencent._parse_quote_block(payload, "A")
    assert quote is not None
    assert quote["volume_ratio"] is None
    assert quote["avg_price"] is None
    hk = tencent._parse_quote_block(
        _block(
            **{
                "1": "新股",
                "2": "09999",
                "3": "10.000",
                "48": "0.000",
                "49": "0.000",
                "50": "0",
            }
        ),
        "HK",
    )
    assert hk is not None
    assert hk["week52_high"] is None
    assert hk["week52_low"] is None
    assert hk["volume_ratio"] is None


def test_suspended_stock_without_price_is_rejected():
    payload = _block(**{"1": "停牌股", "2": "600001", "3": "0.00", "37": "0", "45": "0"})
    assert tencent._parse_quote_block(payload, "A") is None


class _FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class _FakeSession:
    def __init__(self, payload: dict, calls: list[str] | None = None):
        self._payload = payload
        self.calls = calls if calls is not None else []

    def get(self, url: str, timeout: float | None = None) -> _FakeResponse:
        self.calls.append(url)
        return _FakeResponse(self._payload)

    @property
    def trust_env(self) -> bool:
        return False

    @trust_env.setter
    def trust_env(self, value: bool) -> None:
        pass


@pytest.fixture
def patch_session(monkeypatch):
    def install(payload: dict) -> _FakeSession:
        session = _FakeSession(payload)
        monkeypatch.setattr(tencent, "_session", lambda: session)
        return session

    return install


def test_daily_bars_reads_qfqday(patch_session):
    session = patch_session(
        {
            "data": {
                "sh600519": {
                    "qfqday": [
                        ["2026-12-02", "1480.0", "1481.8", "1485.0", "1470.0", "20000"],
                        ["2026-12-03", "1477.0", "1485.0", "1485.0", "1466.0", "29834"],
                    ]
                }
            }
        }
    )
    frame = tencent.daily_bars("sh600519", days=320)
    assert list(frame.columns) == ["日期", "开盘", "收盘", "最高", "最低", "成交量"]
    assert len(frame) == 2
    assert frame.iloc[-1]["收盘"] == 1485.0
    assert frame["收盘"].dtype.kind == "f"
    assert "sh600519,day,,,320,qfq" in session.calls[0]


def test_daily_bars_reads_hk_day_key(patch_session):
    patch_session(
        {
            "data": {
                "hk00700": {
                    "day": [["2026-12-03", "347.8", "341.8", "347.8", "339.6", "13525378"]]
                }
            }
        }
    )
    frame = tencent.daily_bars("hk00700", days=320)
    assert len(frame) == 1
    assert frame.iloc[0]["收盘"] == 341.8


def test_daily_bars_returns_empty_frame_instead_of_raising(patch_session):
    patch_session({"data": {"sh600519": {}}})
    frame = tencent.daily_bars("sh600519")
    assert frame.empty
    # 空表而不是异常，调用方才能干净地退到 akshare
    assert list(frame.columns) == ["日期", "开盘", "收盘", "最高", "最低", "成交量"]


def test_fill_valuation_keeps_listing_amount_and_fills_gaps(monkeypatch):
    frame = pd.DataFrame(
        {
            "代码": ["600000", "600010"],
            "名称": ["浦发银行", "包钢股份"],
            "成交额": [547112969.0, 609828372.0],
        }
    )
    quotes = {
        "sh600000": {
            "code": "600000",
            "name": "浦发银行",
            "last_price": 10.35,
            "market_cap": 3.44715e11,
            "pe_ttm": 6.66,
            "pb": 0.45,
            "turnover_pct": 0.16,
            "amount": 547112969.0,
        },
        "sh600010": {
            "code": "600010",
            "name": "包钢股份",
            "last_price": 1.93,
            "market_cap": 8.7286e10,
            "pe_ttm": 147.26,
            "pb": 1.66,
            "turnover_pct": 1.01,
            "amount": 609828372.0,
        },
    }
    monkeypatch.setattr(tencent, "quotes", lambda symbols: quotes)

    filled = market._fill_valuation(frame)
    assert filled["总市值"].tolist() == [3.44715e11, 8.7286e10]
    # 代码表自带的成交额不能被腾讯的盘中值覆盖
    assert filled["成交额"].tolist() == [547112969.0, 609828372.0]
    assert filled["名称"].tolist() == ["浦发银行", "包钢股份"]
    assert filled["市盈率-动态"].tolist() == [6.66, 147.26]


def test_needs_valuation_detects_missing_column():
    assert market._needs_valuation(pd.DataFrame({"代码": ["600000"]}))
    assert not market._needs_valuation(pd.DataFrame({"总市值": [1.0, None]}))
    assert market._needs_valuation(pd.DataFrame({"总市值": [None, None]}))


def test_board_suffix_covers_beijing_exchange():
    # 920 段是北交所，首位 9 但绝不能当沪市（900 段才是沪 B）
    assert market.board_suffix("920985") == "BJ"
    assert market.board_suffix("430047") == "BJ"
    assert market.board_suffix("830799") == "BJ"
    assert market.board_suffix("600519") == "SH"
    assert market.board_suffix("900901") == "SH"
    assert market.board_suffix("000001") == "SZ"
    assert market.board_suffix("300750") == "SZ"
    assert market.board_suffix("200001") is None  # 深 B，不入池
    # 深市公募 REIT 在 180 / 181 号段
    assert market.board_suffix("180201") == "SZ"
    assert market.board_suffix("181002") == "SZ"


def test_tencent_symbol_keeps_beijing_prefix():
    from stock_agent.models import SecurityCandidate

    security = SecurityCandidate(market="A", code="920985", symbol="920985.BJ", name="海泰新能")

    assert market.tencent_symbol(security) == "bj920985"


def test_a_share_quote_parses_depth_limits_and_amplitude():
    payload = _block(
        **{
            "1": "贵州茅台",
            "2": "600519",
            "3": "1525.00",
            "4": "1539.80",
            "5": "1535.80",
            "9": "1525.00",
            "10": "22",
            "11": "1524.99",
            "12": "1",
            "13": "1524.88",
            "14": "1",
            "15": "1524.83",
            "16": "1",
            "17": "1524.82",
            "18": "1",
            "19": "1525.20",
            "20": "2",
            "21": "1525.50",
            "22": "3",
            "23": "1525.80",
            "24": "1",
            "25": "1526.00",
            "26": "4",
            "27": "1526.10",
            "28": "1",
            "30": "20261215161444",
            "33": "1558.73",
            "34": "1520.90",
            "36": "36887",
            "37": "566720",
            "38": "0.30",
            "43": "2.46",
            "45": "19063.74",
            "46": "7.03",
            "47": "1693.78",
            "48": "1385.82",
        }
    )
    quote = tencent._parse_quote_block(payload, "A")
    assert quote is not None
    assert quote["amplitude"] == 2.46
    assert quote["limit_up"] == 1693.78
    assert quote["limit_down"] == 1385.82
    assert len(quote["bids"]) == 5
    assert quote["bids"][0] == {"price": 1525.0, "volume": 22.0}
    assert quote["bids"][-1] == {"price": 1524.82, "volume": 1.0}
    assert quote["asks"][0] == {"price": 1525.2, "volume": 2.0}
    assert quote["asks"][-1] == {"price": 1526.1, "volume": 1.0}


def test_hk_quote_has_no_depth_or_limit_prices():
    payload = _block(
        **{
            "1": "腾讯控股",
            "2": "00700",
            "3": "345.400",
            "4": "351.200",
            "9": "345.400",
            "10": "0",
            "19": "345.400",
            "20": "0",
            "30": "2026/12/15 16:08:53",
            "33": "347.800",
            "34": "343.400",
            "37": "4851526653.568",
            "43": "1.25",
            "47": "1.54",
            "48": "633.700",
        }
    )
    quote = tencent._parse_quote_block(payload, "HK")
    assert quote is not None
    assert quote["bids"] == []
    assert quote["asks"] == []
    assert quote["amplitude"] is None
    assert quote["limit_up"] is None
    assert quote["limit_down"] is None


def test_period_bars_reads_week_and_month(patch_session):
    session = patch_session(
        {
            "data": {
                "sh600519": {
                    "qfqweek": [
                        ["2026-12-11", "1535.0", "1525.0", "1558.73", "1520.9", "64496"]
                    ],
                    "qfqmonth": [
                        ["2026-12-15", "1464.33", "1525.0", "1558.73", "1450.1", "423853"]
                    ],
                }
            }
        }
    )
    week = tencent.period_bars("sh600519", "week", days=60)
    assert len(week) == 1
    assert week.iloc[0]["收盘"] == 1525.0
    assert "sh600519,week,,,60,qfq" in session.calls[0]
    month = tencent.period_bars("sh600519", "month", days=120)
    assert month.iloc[0]["成交量"] == 423853.0
    assert "sh600519,month,,,120,qfq" in session.calls[1]


def test_minute_data_splits_cumulative_volume_and_drops_after_hours(patch_session):
    payload = {
        "data": {
            "sh600519": {
                "data": {
                    "date": "20261215",
                    "data": [
                        "0930 1535.80 200 30716000.00",
                        "0931 1542.00 920 141411214.00",
                        "1500 1525.00 36887 5667197701.00",
                        "1501 1525.00 36887 5667197701.00",
                    ],
                },
                "qt": {"sh600519": ["1", "贵州茅台", "600519", "1525.00", "1539.80"]},
            }
        }
    }
    patch_session(payload)
    data = tencent.minute_data("sh600519", "A")
    assert data["date"] == "2026-12-15"
    assert data["prev_close"] == 1539.8
    assert data["name"] == "贵州茅台"
    assert [row["time"] for row in data["points"]] == ["09:30", "09:31", "15:00"]
    first, second = data["points"][0], data["points"][1]
    assert first["price"] == 1535.8
    assert first["volume"] == 200.0
    assert first["avg"] == pytest.approx(1535.8, abs=0.01)
    assert second["volume"] == 720.0
    assert second["avg"] == pytest.approx(141411214.0 / 92000, abs=0.01)


def test_minute_data_hk_uses_shares_for_average(patch_session):
    payload = {
        "data": {
            "hk00700": {
                "data": {
                    "date": "20261215",
                    "data": [
                        "0930 345.000 837700 289146680.700",
                        "1601 345.400 14056181 4851526653.568",
                    ],
                },
                "qt": {"hk00700": ["100", "腾讯控股", "00700", "345.400", "351.200"]},
            }
        }
    }
    patch_session(payload)
    data = tencent.minute_data("hk00700", "HK")
    assert [row["time"] for row in data["points"]] == ["09:30"]
    assert data["points"][0]["avg"] == pytest.approx(289146680.7 / 837700, abs=0.01)
