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
            "DIVIDEND_TTM": 5.3,
            "DIVI_RATIO": 50.2875029349,
            "TOTAL_MARKET_CAP": 3176241013767.0,
            "HKSK_MARKET_CAP": 3176241013767.0,
        }
    )

    assert payload["pe_ttm"] == pytest.approx(11.61)
    assert payload["roe"] == pytest.approx(15.03)
    assert payload["dividend_yield_pct"] == pytest.approx(1.52)
    assert payload["dividend_per_share"] == pytest.approx(5.3)
    # 旧 MAX 表的 DIVI_RATIO / DIVIDEND_RATE 已经是百分数，不能再乘 100
    assert payload["payout_ratio_pct"] == pytest.approx(50.2875029349)
    assert payload["market_cap"] == pytest.approx(3.176241013767e12)
    assert payload["revenue"] is None
    assert payload["report_date"] == "20251231"


def test_indicator_row_to_dict_takes_dividend_ttm_from_legacy_row_and_date_from_core() -> None:
    core = {
        "REPORT_DATE": "2026-06-30 00:00:00",
        "BASIC_EPS": 0.18,
        "BPS": 3.5,
        "DIVIDEND_RATE": 9.2,
    }
    dividend = {
        "REPORT_DATE": "2026-12-31 00:00:00",
        "DIVIDEND_TTM": 0.30,
        "DIVI_RATIO": 66.05,
        "DIVIDEND_RATE": 12.05,
    }

    payload = hk.indicator_row_to_dict(core, dividend)

    assert payload["report_date"] == "2026-06-30 00:00:00"
    assert payload["dividend_per_share"] == pytest.approx(0.30)
    assert payload["payout_ratio_pct"] == pytest.approx(66.05)
    assert payload["dividend_yield_pct"] == pytest.approx(12.05)


def test_indicator_row_to_dict_keeps_missing_dividend_fields_none() -> None:
    payload = hk.indicator_row_to_dict(
        {"REPORT_DATE": "20251231", "DIVIDEND_TTM": None, "DIVI_RATIO": ""}
    )

    assert payload["dividend_per_share"] is None
    assert payload["payout_ratio_pct"] is None
    assert payload["dividend_yield_pct"] is None


def test_hk_indicator_uses_core_non_max_and_legacy_max_dividend_reports() -> None:
    core_columns = hk.EM_HK_COLUMNS.split(",")
    dividend_columns = hk.EM_HK_DIVIDEND_COLUMNS.split(",")

    assert "DIVIDEND_TTM" not in core_columns
    assert "DPS_HKD" not in core_columns
    assert {"DIVIDEND_TTM", "DIVI_RATIO", "DIVIDEND_RATE"} <= set(dividend_columns)
    assert hk.EM_HK_INDICATOR_REPORT == "RPT_HKF10_FN_MAININDICATOR"
    assert hk.EM_HK_DIVIDEND_REPORT == "RPT_CUSTOM_HKF10_FN_MAININDICATORMAX"
    assert hk.DIVIDEND_FIELDS == {
        "DIVIDEND_TTM": "dividend_per_share",
        "DIVI_RATIO": "payout_ratio_pct",
        "DIVIDEND_RATE": "dividend_yield_pct",
    }


def test_hk_indicators_skips_the_ones_that_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    """单只取不到就跳过，不能让整批失败。"""

    def fake(code: str) -> dict[str, float] | None:
        if code == "00883":
            return None
        return {"pe_ttm": 1.0}

    monkeypatch.setattr(hk, "hk_indicator", fake)

    result = hk.hk_indicators(["00700", "00883", "09988"])

    assert set(result) == {"00700", "09988"}


@pytest.mark.parametrize(
    ("code", "report_date", "expected"),
    [
        ("00016", "2026-06-30 00:00:00", "2026-06-30 00:00:00"),
        ("00018", "2026-09-30 00:00:00", "2026-09-30 00:00:00"),
    ],
)
def test_hk_indicator_uses_main_indicator_and_returns_latest_report_date(
    monkeypatch: pytest.MonkeyPatch, code: str, report_date: str, expected: str
) -> None:
    """核心指标走非 MAX 接口：MAX 的 REPORT_DATE 对非 12 月财年公司会错位。"""
    calls: list[dict[str, str]] = []

    class FakeResponse:
        def __init__(self, payload: dict) -> None:
            self.payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return self.payload

    class FakeSession:
        def get(self, url: str, **kwargs) -> FakeResponse:
            assert url == hk.EM_HK_INDICATOR_URL
            params = dict(kwargs["params"])
            calls.append(params)
            if params["reportName"] == hk.EM_HK_DIVIDEND_REPORT:
                return FakeResponse(
                    {
                        "result": {
                            "data": [
                                {
                                    "SECURITY_CODE": code,
                                    "REPORT_DATE": "2099-12-31 00:00:00",
                                    "DIVIDEND_TTM": 1.25,
                                    "DIVI_RATIO": 40.0,
                                    "DIVIDEND_RATE": 5.5,
                                }
                            ]
                        }
                    }
                )
            return FakeResponse(
                {
                    "result": {
                        "data": [
                            {
                                "SECURITY_CODE": code,
                                "REPORT_DATE": report_date,
                                "PB_TTM": 0.5,
                                "TOTAL_MARKET_CAP": 100.0,
                            }
                        ]
                    }
                }
            )

    monkeypatch.setattr(hk, "_session", lambda: FakeSession())

    result = hk.hk_indicator(code)

    assert result is not None
    assert result["report_date"] == expected
    assert result["pb"] == pytest.approx(0.5)
    assert result["dividend_per_share"] == pytest.approx(1.25)
    assert result["payout_ratio_pct"] == pytest.approx(40.0)
    assert result["dividend_yield_pct"] == pytest.approx(5.5)
    assert len(calls) == 2
    by_report = {call["reportName"]: call for call in calls}
    assert set(by_report) == {hk.EM_HK_INDICATOR_REPORT, hk.EM_HK_DIVIDEND_REPORT}
    assert by_report[hk.EM_HK_INDICATOR_REPORT]["columns"] == hk.EM_HK_COLUMNS
    assert (
        by_report[hk.EM_HK_DIVIDEND_REPORT]["columns"] == hk.EM_HK_DIVIDEND_COLUMNS
    )
    for call in calls:
        assert call["filter"] == f'(SECUCODE="{code}.HK")'
        assert call["sortColumns"] == "REPORT_DATE"
        assert call["sortTypes"] == "-1"


def test_hk_indicator_returns_none_when_dividend_report_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧 MAX 表返回空时不能拿非 MAX 表股息顶上，交给调用方保留库里旧值。"""

    class FakeResponse:
        def __init__(self, payload: dict) -> None:
            self.payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return self.payload

    class FakeSession:
        def get(self, url: str, **kwargs) -> FakeResponse:
            params = kwargs["params"]
            if params["reportName"] == hk.EM_HK_DIVIDEND_REPORT:
                return FakeResponse({"result": {"data": []}})
            return FakeResponse(
                {
                    "result": {
                        "data": [
                            {"SECURITY_CODE": "00398", "REPORT_DATE": "2026-06-30"}
                        ]
                    }
                }
            )

    monkeypatch.setattr(hk, "_session", lambda: FakeSession())

    assert hk.hk_indicator("00398") is None
