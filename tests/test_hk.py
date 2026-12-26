"""港股数据源：新浪行情表和东财逐只指标的解析。"""

from __future__ import annotations

import pytest

from stock_agent.sources import hk


def test_sina_rows_to_frame_maps_and_drops_the_rmb_counter() -> None:
    """人民币柜台（代码 8xxxx）是同一家公司的另一个柜台，去掉只留港元柜台。"""
    rows = [
        {
            "symbol": "00700", "name": "腾讯控股", "lasttrade": "349.40000",
            "changepercent": "0.52", "volume": "14874352", "amount": "52113967455",
        },
        {
            "symbol": "80700", "name": "腾讯控股-R", "lasttrade": "349.50000",
            "changepercent": "0.50", "volume": "1000", "amount": "349500",
        },
    ]

    frame = hk.sina_rows_to_frame(rows)

    assert list(frame["code"]) == ["00700"]
    assert frame.loc[0, "name"] == "腾讯控股"
    assert frame.loc[0, "price"] == pytest.approx(349.4)
    assert frame.loc[0, "change_pct"] == pytest.approx(0.52)
    assert frame.loc[0, "amount"] == pytest.approx(5.2113967455e10)


def test_indicator_row_to_dict_maps_fields_and_keeps_missing_as_none() -> None:
    """取不到的字段留空，不填 0——填 0 会让「净利润 > 0」这种条件误判成没数据。"""
    payload = hk.indicator_row_to_dict(
        {
            "SECURITY_CODE": "00700",
            "REPORT_DATE": "20251231",
            "PE_TTM": 11.61,
            "PB_TTM": 2.25,
            "ROE_AVG": 15.03,
            "DIVIDEND_RATE": 1.52,
            "TOTAL_MARKET_CAP": 3176241013767.0,
            "HKSK_MARKET_CAP": 3176241013767.0,
        }
    )

    assert payload["pe_ttm"] == pytest.approx(11.61)
    assert payload["roe"] == pytest.approx(15.03)
    assert payload["dividend_yield_pct"] == pytest.approx(1.52)
    assert payload["market_cap"] == pytest.approx(3.176241013767e12)
    assert payload["revenue"] is None
    assert payload["report_date"] == "20251231"


def test_hk_indicators_skips_the_ones_that_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    """单只取不到就跳过，不能让整批失败。"""

    def fake(code: str) -> dict[str, float] | None:
        if code == "00883":
            return None
        return {"pe_ttm": 1.0}

    monkeypatch.setattr(hk, "hk_indicator", fake)

    result = hk.hk_indicators(["00700", "00883", "09988"])

    assert set(result) == {"00700", "09988"}
