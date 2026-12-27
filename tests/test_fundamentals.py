"""结构化财报源：口径换算、银行口径、降级兜底的单元测试。

全部打桩，不打网络：真数据靠实际重研验证，单元测试只盯口径——
币种换算、股本推导、债务求和、银行报表，这些错了不报错、只是数字悄悄不对。
"""

from __future__ import annotations

import json
import time
import types

import pandas as pd
import pytest

from stock_agent.models import SecurityCandidate
from stock_agent.sources import fundamentals

# ---------------------------------------------------------------- 打桩


def _fx_frame() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "日期": "2026-12-04",
                "美元": 670.50,
                "港元": 85.596,
                "欧元": 722.55,
                "日元": 4.16,
            },
            {
                "日期": "2026-12-07",
                "美元": 670.73,
                "港元": 85.616,
                "欧元": 723.64,
                "日元": 4.1609,
            },
        ]
    )


def _hk_indicator(symbol: str, indicator: str) -> pd.DataFrame:
    if indicator == "年度":
        return pd.DataFrame(
            [
                {
                    "REPORT_DATE": "2025-12-31",
                    "DATE_TYPE_CODE": "001",
                    "CURRENCY": "人民币",
                    "OPERATE_INCOME": 751_766_000_000.0,
                    "OPERATE_INCOME_YOY": 13.86,
                    "GROSS_PROFIT": 422_593_000_000.0,
                    "GROSS_PROFIT_RATIO": 56.21,
                    "HOLDER_PROFIT": 224_842_000_000.0,
                    "HOLDER_PROFIT_YOY": 15.85,
                    "NET_PROFIT_RATIO": 30.57,
                    "BASIC_EPS": 24.749,
                    "EPS_TTM": 24.653,
                    "BPS": 126.961,
                    "ROE_AVG": 21.13,
                    "ROIC_YEARLY": 15.25,
                    "PER_NETCASH_OPERATE": 33.228,
                    "DEBT_ASSET_RATIO": 40.31,
                    "CURRENT_RATIO": 1.442,
                    "TAX_EBT": 17.11,
                }
            ]
        )
    return pd.DataFrame(
        [
            {
                "REPORT_DATE": "2026-06-30",
                "DATE_TYPE_CODE": "002",
                "CURRENCY": "人民币",
                "OPERATE_INCOME": 401_243_000_000.0,
                "OPERATE_INCOME_YOY": 10.07,
                "GROSS_PROFIT": 230_000_000_000.0,
                "GROSS_PROFIT_RATIO": 57.32,
                "HOLDER_PROFIT": 114_115_000_000.0,
                "HOLDER_PROFIT_YOY": 10.3,
                "NET_PROFIT_RATIO": 28.44,
                "BASIC_EPS": 12.639,
                "EPS_TTM": 25.902,
                "BPS": 124.948,
                "ROE_AVG": 9.44,
                "ROIC_YEARLY": 7.1,
                "PER_NETCASH_OPERATE": 21.0,
                "DEBT_ASSET_RATIO": 41.0,
                "CURRENT_RATIO": 1.3,
                "TAX_EBT": 17.0,
            }
        ]
    )


def _hk_statement(symbol: str, indicator: str, period: str = "报告期") -> pd.DataFrame:
    if indicator == "资产负债表":
        rows = [
            ("现金及等价物", 270_646_841_711.0),
            ("存货", 849_140_347.0),
            ("短期贷款", 103_627_826_574.0),
            ("长期贷款", 340_332_414_501.0),
            ("总资产", 2_740_979_489_814.0),
            ("总负债", 1_224_973_135_862.0),
            ("少数股东权益", 100_872_500_467.0),
            ("股东权益", 1_415_133_853_485.0),
            ("股本", 352_791_000.0),
        ]
    elif indicator == "现金流量表":
        rows = [
            ("经营业务现金净额", 183_041_721_173.0),
            ("购建固定资产", -42_000_000_000.0),
            ("投资业务现金净额", -142_913_707_718.0),
            ("融资业务现金净额", 71_143_244_253.0),
            ("已付股息(融资)", -30_000_000_000.0),
        ]
    else:
        rows = [
            ("营业额", 710_823_911_418.0),
            ("营运收入", 710_823_911_418.0),
            ("销售成本", 300_000_000_000.0),
            ("毛利", 410_823_911_418.0),
            ("股东应占溢利", 207_586_198_841.0),
        ]
    return pd.DataFrame(
        [
            {"报告期": "2026-06-30", "项目名称": name, "金额": amount}
            for name, amount in rows
        ]
    )


def _fake_em_f10(params: dict) -> dict:
    """东财 F10 港股指标 / 报表币种列表替身（与 akshare 同接口同结构）。"""
    report_name = params.get("reportName")
    if report_name == "RPT_HKF10_FN_MAININDICATOR":
        rows = []
        for indicator in ("年度", "报告期"):
            rows.extend(_hk_indicator_detail("00700", indicator).to_dict("records"))
        return {"result": {"count": len(rows), "data": rows}}
    if report_name == "RPT_CUSTOM_HKSK_APPFN_CASHFLOW_SUMMARY":
        return {
            "result": {
                "data": [
                    {
                        "REPORT_LIST": [
                            {"REPORT_DATE": "2025-12-31 00:00:00", "CURRENCY": "人民币"},
                            {"REPORT_DATE": "2025-06-30 00:00:00", "CURRENCY": "人民币"},
                            {"REPORT_DATE": "2024-12-31 00:00:00", "CURRENCY": "人民币"},
                        ]
                    }
                ]
            }
        }
    return {"result": {"data": []}}


def _hk_bank_statement(symbol: str, indicator: str, period: str = "报告期") -> pd.DataFrame:
    """港股银行：科目名跟一般企业完全不是一套。"""
    if indicator != "资产负债表":
        return pd.DataFrame()
    rows = [
        ("库存现金及短期资金", 285_521_000_000.0),
        ("客户贷款及其他款项", 3_362_635_000_000.0),
        ("客户存款", 3_733_186_000_000.0),
        ("已发行债券", 734_020_000_000.0),
        ("总资产", 5_952_354_000_000.0),
        ("总负债", 5_395_653_000_000.0),
        ("股东权益合计", 556_701_000_000.0),
    ]
    return pd.DataFrame(
        [
            {"报告期": "2026-06-30", "项目名称": name, "金额": amount}
            for name, amount in rows
        ]
    )


def _a_indicator(symbol: str, indicator: str) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "REPORT_DATE": "2025-12-31",
                "REPORT_DATE_NAME": "2025年报",
                "CURRENCY": "CNY",
                "EPSJB": 1.83,
                "BPS": 8.640723,
                "TOTALOPERATEREVE": 115_931_105_774.99,
                "TOTALOPERATEREVETZ": 0.13,
                "PARENTNETPROFIT": 11_565_166_497.81,
                "PARENTNETPROFITTZ": 36.82,
                "KCFJCXSYJLR": 11_000_000_000.0,
                "XSJLL": 9.98,
                "XSMLL": 34.58,
                "ROEJQ": 20.87,
                "ROIC": 9.88,
                "MGJYXJJE": 2.2677,
                "ZCFZL": 61.51,
                "LD": 0.7289,
                "INTEREST_DEBT_RATIO": 30.0,
            },
            {
                "REPORT_DATE": "2026-09-30",
                "REPORT_DATE_NAME": "2026三季报",
                "CURRENCY": "CNY",
                "EPSJB": 1.39,
                "BPS": 8.986018,
                "TOTALOPERATEREVE": 93_813_317_667.45,
                "TOTALOPERATEREVETZ": -15.56,
                "PARENTNETPROFIT": 8_803_770_151.52,
                "PARENTNETPROFITTZ": -1.78,
                "KCFJCXSYJLR": 8_532_200_000.0,
                "XSJLL": 9.23,
                "XSMLL": 35.81,
                "ROEJQ": 15.52,
                "ROIC": 6.75,
                "MGJYXJJE": 1.6,
                "ZCFZL": 61.45,
                "LD": 0.5949,
                "INTEREST_DEBT_RATIO": 29.0,
            },
        ]
    )


def _a_balance(symbol: str) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "REPORT_DATE": "2026-09-30",
                "MONETARYFUNDS": 17_282_182_964.0,
                "TOTAL_ASSETS": 157_051_584_640.01,
                "TOTAL_LIABILITIES": 96_510_006_216.42,
                "TOTAL_PARENT_EQUITY": 56_839_805_025.77,
                "MINORITY_EQUITY": 3_701_773_397.82,
                "INVENTORY": 8_676_204_480.8,
                "ACCOUNTS_RECE": 3_696_369_989.01,
                "GOODWILL": 632_520_209.93,
                "TOTAL_CURRENT_ASSETS": 55_906_686_906.62,
                "TOTAL_CURRENT_LIAB": 93_979_529_452.37,
                "SHORT_LOAN": 59_876_820_716.12,
                "LONG_LOAN": 607_700_455.91,
                "NONCURRENT_LIAB_1YEAR": 181_472_214.76,
                "LEASE_LIAB": 279_412_713.36,
            }
        ]
    )


def _a_bank_balance(symbol: str) -> pd.DataFrame:
    """银行：没有"货币资金"，钱在"现金及存放中央银行款项"，还有吸收存款。"""
    return pd.DataFrame(
        [
            {
                "REPORT_DATE": "2026-09-30",
                "MONETARYFUNDS": None,
                "CASH_DEPOSIT_PBC": 285_521_000_000.0,
                "ACCEPT_DEPOSIT": 3_733_186_000_000.0,
                "LOAN_ADVANCE": 3_362_635_000_000.0,
                "DEPOSIT_INTERBANK": 130_440_000_000.0,
                "TOTAL_ASSETS": 5_952_354_000_000.0,
                "TOTAL_LIABILITIES": 5_395_653_000_000.0,
                "TOTAL_PARENT_EQUITY": 556_701_000_000.0,
                "MINORITY_EQUITY": None,
                "SHORT_LOAN": None,
                "LONG_LOAN": None,
                "NONCURRENT_LIAB_1YEAR": None,
                "LEASE_LIAB": None,
            }
        ]
    )


def _a_cash_flow(symbol: str) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "REPORT_DATE": "2026-09-30",
                "NETCASH_OPERATE": 15_441_464_454.51,
                "CONSTRUCT_LONG_ASSET": 2_118_420_324.67,
                "NETCASH_INVEST": -14_191_442_762.84,
                "NETCASH_FINANCE": -4_617_687_786.58,
                "ASSIGN_DIVIDEND_PORFIT": 6_503_766_266.54,
                "END_CASH_EQUIVALENTS": 17_282_182_964.0,
            }
        ]
    )


def _sina_abstract(symbol: str) -> pd.DataFrame:
    """新浪关键指标替身：平安银行给银行口径数字，其余给一般企业。"""
    bank = symbol == "000001"
    values: dict[str, tuple[float, float]] = {
        "营业总收入": (93_813_317_667.45, 115_931_105_774.99),
        "营业总收入增长率": (-15.56, 0.13),
        "归母净利润": (8_803_770_151.52, 11_565_166_497.81),
        "归属母公司净利润增长率": (-1.78, 36.82),
        "扣非净利润": (8_532_200_000.0, 11_000_000_000.0),
        "毛利率": (35.81, 34.58),
        "销售净利率": (9.23, 9.98),
        "基本每股收益": (1.39, 1.83),
        "每股净资产": (8.986018, 8.640723),
        "净资产收益率(ROE)": (15.52, 20.87),
        "投入资本回报率": (6.75, 9.88),
        "每股经营现金流": (1.6, 2.2677),
        "经营现金流量净额": (12_000_000_000.0, 15_441_464_454.51),
        "资产负债率": (93.42, 61.51) if bank else (61.45, 61.51),
        "流动比率": (1.02, 1.08) if bank else (0.5949, 0.7289),
        "权益乘数": (13.68, 14.18) if bank else (2.62, 2.76),
        "股东权益合计(净资产)": (43_530_000_000.0, 56_839_805_025.77),
        "商誉": (0.0, 632_520_209.93),
    }
    return pd.DataFrame(
        [
            {"指标": name, "20260930": pair[0], "20251231": pair[1]}
            for name, pair in values.items()
        ]
    )


def _sina_report(symbol: str, indicator: str) -> pd.DataFrame:
    """新浪 A 股三大报表宽表替身：带元信息列、全空分节列与全空科目。"""
    meta = {
        "数据源": "定期报告",
        "是否审计": "未审计",
        "公告日期": "20261031",
        "币种": "CNY",
        "类型": "合并期末",
        "更新日期": "2026-10-30T18:40:05",
    }
    if indicator == "利润表":
        return pd.DataFrame(
            [
                {"报告日": "20260930", "营业总收入": 1200.0, "基本每股收益": 1.5,
                 "少数股东损益": None, "银行专用科目": None, **meta},
                {"报告日": "20251231", "营业总收入": 1000.0, "基本每股收益": 1.2,
                 "少数股东损益": 0.0, "银行专用科目": None, **meta},
                {"报告日": "20241231", "营业总收入": 800.0, "基本每股收益": 0.9,
                 "少数股东损益": 5.0, "银行专用科目": None, **meta},
            ]
        )
    if indicator == "资产负债表":
        return pd.DataFrame(
            [
                {"报告日": "20251231", "流动资产": None, "货币资金": 500.0, "商誉": None,
                 "流动负债": None, "应付账款": 120.0, "所有者权益": None, **meta},
                {"报告日": "20241231", "流动资产": None, "货币资金": 420.0, "商誉": None,
                 "流动负债": None, "应付账款": 100.0, "所有者权益": None, **meta},
            ]
        )
    return pd.DataFrame(
        [
            {"报告日": "20251231", "经营活动产生的现金流量": None,
             "经营活动产生的现金流量净额": 90.0, "投资活动产生的现金流量": None,
             "购建固定资产、无形资产和其他长期资产所支付的现金": -30.0, **meta},
            {"报告日": "20241231", "经营活动产生的现金流量": None,
             "经营活动产生的现金流量净额": 70.0, "投资活动产生的现金流量": None,
             "购建固定资产、无形资产和其他长期资产所支付的现金": -20.0, **meta},
        ]
    )


def _fake_ak(**overrides):
    """构造 akshare 替身；overrides 里的键为 None 表示"这个接口不存在"（改名）。"""
    base = {
        "fx_central_parity_safe": lambda: _fx_frame(),
        "stock_financial_hk_analysis_indicator_em": _hk_indicator,
        "stock_financial_hk_report_em": _hk_statement,
        "stock_financial_analysis_indicator_em": _a_indicator,
        "stock_balance_sheet_by_report_em": _a_balance,
        "stock_cash_flow_sheet_by_report_em": _a_cash_flow,
        "stock_financial_abstract": _sina_abstract,
        "stock_financial_report_sina": _sina_report,
    }
    base.update(overrides)
    namespace = types.SimpleNamespace(__version__="1.20.74")
    for name, fn in base.items():
        if fn is not None:
            setattr(namespace, name, fn)
    return namespace


@pytest.fixture
def fake_ak(monkeypatch, tmp_path):
    monkeypatch.setattr(fundamentals, "_ak", lambda: _fake_ak())
    monkeypatch.setattr(fundamentals, "CACHE_DIR", tmp_path / "fundamentals")
    fundamentals._cache.clear()
    return tmp_path


def _hk_candidate(code: str = "00700", name: str = "腾讯控股") -> SecurityCandidate:
    return SecurityCandidate(market="HK", code=code, symbol=f"{code}.HK", name=name)


def _a_candidate(code: str = "600887", name: str = "伊利股份") -> SecurityCandidate:
    return SecurityCandidate(market="A", code=code, symbol=f"{code}.SH", name=name)


# ---------------------------------------------------------------- 口径


def test_currency_alias_maps_chinese_names() -> None:
    assert fundamentals._currency("人民币") == "CNY"
    assert fundamentals._currency("港元") == "HKD"
    assert fundamentals._currency("CNY") == "CNY"
    assert fundamentals._currency(None) == "CNY"


def test_hk_amounts_are_converted_to_trading_currency(fake_ak) -> None:
    data = fundamentals.fetch_financials(_hk_candidate(), last_price=600.0)
    assert data is not None
    annual = data["annual"][0]
    rate = 1 / 0.85616
    assert annual["revenue"] == pytest.approx(751_766_000_000.0 * rate, rel=1e-3)
    assert annual["eps"] == pytest.approx(24.749 * rate, rel=1e-3)
    assert annual["currency"] == "HKD"
    assert annual["reporting_currency"] == "CNY"
    assert data["trading_currency"] == "HKD"


@pytest.mark.parametrize(
    ("report_currency", "iso"),
    [("美元", "USD"), ("新加坡元", "SGD")],
)
def test_hk_non_cny_amounts_are_already_hkd_and_need_no_fx(
    monkeypatch, tmp_path, report_currency: str, iso: str
) -> None:
    """东财港股非人民币报表已折成港元：不能再乘报表币种汇率，也不依赖该币种汇率。"""

    def indicator(symbol: str, indicator: str) -> pd.DataFrame:
        frame = _hk_indicator(symbol, indicator)
        frame["CURRENCY"] = report_currency
        return frame

    def _boom(**kwargs):
        raise RuntimeError("中间价接口挂了")

    monkeypatch.setattr(
        fundamentals,
        "_ak",
        lambda: _fake_ak(
            stock_financial_hk_analysis_indicator_em=indicator,
            fx_central_parity_safe=_boom,
        ),
    )
    monkeypatch.setattr(fundamentals, "CACHE_DIR", tmp_path / "fundamentals")
    fundamentals._cache.clear()

    data = fundamentals.fetch_financials(_hk_candidate(), last_price=600.0)

    assert data is not None
    annual = data["annual"][0]
    assert annual["revenue"] == pytest.approx(751_766_000_000.0)
    assert annual["eps"] == pytest.approx(24.749)
    assert annual["reporting_currency"] == iso
    assert annual["currency"] == "HKD"
    assert data["reporting_currency"] == iso
    assert data["balance_sheet"]["cash_and_equivalents"] == pytest.approx(270_646_841_711.0)
    assert data["income_latest"]["revenue"] == pytest.approx(710_823_911_418.0)
    assert any("汇率" in note for note in data["warnings"])
    assert "非人民币" in data["currency_note"]
    assert f"1 {iso}" not in data["currency_note"]


@pytest.mark.parametrize(
    ("report_currency", "iso"),
    [("美元", "USD"), ("新加坡元", "SGD")],
)
def test_financial_detail_does_not_reconvert_non_cny_hk_report(
    monkeypatch, tmp_path, report_currency: str, iso: str
) -> None:
    """明细三表同样不能对非人民币港股报表重复换算，缺汇率也不应报未换算。"""

    def fake_f10(params: dict) -> dict:
        if params.get("reportName") == "RPT_HKF10_FN_MAININDICATOR":
            return {
                "result": {
                    "count": 2,
                    "data": [
                        {
                            "REPORT_DATE": "2025-12-31 00:00:00",
                            "DATE_TYPE_CODE": "001",
                            "CURRENCY": "HKD",
                            "OPERATE_INCOME": 720.0,
                            "HOLDER_PROFIT": 240.0,
                            "BASIC_EPS": 6.0,
                            "BPS": 30.0,
                        },
                        {
                            "REPORT_DATE": "2025-06-30 00:00:00",
                            "DATE_TYPE_CODE": "002",
                            "CURRENCY": "HKD",
                            "OPERATE_INCOME": 300.0,
                            "HOLDER_PROFIT": 100.0,
                            "BASIC_EPS": 2.5,
                            "BPS": 27.0,
                        },
                    ],
                }
            }
        return {
            "result": {
                "data": [
                    {
                        "REPORT_LIST": [
                            {"REPORT_DATE": "2025-12-31 00:00:00", "CURRENCY": report_currency},
                            {"REPORT_DATE": "2025-06-30 00:00:00", "CURRENCY": report_currency},
                        ]
                    }
                ]
            }
        }

    def _boom(**kwargs):
        raise RuntimeError("中间价接口挂了")

    monkeypatch.setattr(
        fundamentals,
        "_ak",
        lambda: _fake_ak(
            stock_financial_hk_analysis_indicator_em=_hk_indicator_detail,
            stock_financial_hk_report_em=_hk_statement_detail,
            fx_central_parity_safe=_boom,
        ),
    )
    monkeypatch.setattr(fundamentals, "_em_f10_json", fake_f10)
    monkeypatch.setattr(fundamentals, "CACHE_DIR", tmp_path / "fundamentals")
    fundamentals._cache.clear()

    detail = fundamentals.fetch_financial_detail(_hk_candidate())

    assert detail["warning"] == ""
    annual = detail["annual"]
    assert annual["metrics"][0]["reporting_currency"] == iso
    assert annual["metrics"][0]["revenue"] == pytest.approx(720.0)
    assert annual["indicator_groups"][0]["rows"][0]["values"][0] == pytest.approx(720.0, abs=0.01)
    income = annual["statements"]["income"]
    assert income[1]["values"][0] == pytest.approx(240_000_000.0, abs=0.01)
    assert income[2]["values"][0] == pytest.approx(6.0, abs=0.01)
    report = detail["report"]
    assert report["metrics"][1]["reporting_currency"] == iso
    assert report["statements"]["income"][0]["values"][1] == pytest.approx(
        360_000_000.0, abs=0.01
    )


def test_legacy_cache_without_schema_version_is_ignored(monkeypatch, tmp_path) -> None:
    """旧版缓存（无 schema_version）可能含重复换算的 USD/SGD 错数，必须自动失效。"""
    candidate = _hk_candidate()
    cache_dir = tmp_path / "fundamentals"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "HK_00700.json").write_text(
        json.dumps(
            {
                "fetched_at": "2026-12-01 00:00:00",
                "core": {"annual": [], "trading_currency": "HKD"},
            }
        ),
        encoding="utf-8",
    )

    def _boom(**kwargs):
        raise RuntimeError("东财挂了")

    monkeypatch.setattr(
        fundamentals,
        "_ak",
        lambda: _fake_ak(
            fx_central_parity_safe=_boom,
            stock_financial_hk_analysis_indicator_em=_boom,
        ),
    )
    monkeypatch.setattr(fundamentals, "CACHE_DIR", cache_dir)
    fundamentals._cache.clear()

    assert fundamentals._read_cache(candidate) is None
    assert fundamentals.fetch_financials(candidate, last_price=600.0) is None


def test_hk_revenue_does_not_double_count_alias_items(fake_ak) -> None:
    # 东财长表里"营业额"和"营运收入"指向同一个数，不能相加
    data = fundamentals.fetch_financials(_hk_candidate(), last_price=600.0)
    income = data["income_latest"]
    assert income["revenue"] == pytest.approx(710_823_911_418.0 * (1 / 0.85616), rel=1e-3)


def test_hk_debt_items_are_summed_and_net_debt_computed(fake_ak) -> None:
    data = fundamentals.fetch_financials(_hk_candidate(), last_price=600.0)
    balance = data["balance_sheet"]
    rate = 1 / 0.85616
    assert balance["total_debt"] == pytest.approx(
        (103_627_826_574.0 + 340_332_414_501.0) * rate, rel=1e-3
    )
    assert balance["net_debt"] == pytest.approx(
        balance["total_debt"] - balance["cash_and_equivalents"], rel=1e-6
    )


def test_shares_derived_from_profit_over_eps_not_paid_in_capital(fake_ak) -> None:
    data = fundamentals.fetch_financials(_hk_candidate(), last_price=600.0)
    annual = data["annual"][0]
    expected = 224_842_000_000.0 / 24.749
    assert annual["implied_shares"] == pytest.approx(expected, rel=1e-6)
    # 资产负债表里的"股本"是面值口径，跟股数不是一回事
    assert annual["implied_shares"] != pytest.approx(352_791_000.0, rel=1e-3)


def test_price_anchor_pe_and_pb_are_in_trading_currency(fake_ak) -> None:
    data = fundamentals.fetch_financials(_hk_candidate(), last_price=600.0)
    anchor = data["price_anchor"]
    annual = data["annual"][0]
    assert anchor["pe_on_latest_annual_eps"] == pytest.approx(600.0 / annual["eps"], rel=1e-3)
    assert anchor["pb_on_latest_bps"] == pytest.approx(600.0 / annual["bps"], rel=1e-3)


def test_annual_and_latest_period_are_separated(fake_ak) -> None:
    data = fundamentals.fetch_financials(_hk_candidate(), last_price=600.0)
    assert data["latest_period"]["report_date"] == "2026-06-30"
    assert data["latest_period"]["period"] == "中报"
    assert all(item["period"] == "年报" for item in data["annual"])


# ---------------------------------------------------------------- 银行口径


def test_a_share_bank_uses_bank_profile_without_net_debt(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        fundamentals,
        "_ak",
        lambda: _fake_ak(stock_balance_sheet_by_report_em=_a_bank_balance),
    )
    monkeypatch.setattr(fundamentals, "CACHE_DIR", tmp_path / "fundamentals")
    fundamentals._cache.clear()
    data = fundamentals.fetch_financials(
        _a_candidate("000001", "平安银行"), last_price=12.0
    )
    assert data is not None
    assert data["profile"] == "bank_like"
    balance = data["balance_sheet"]
    # 银行的现金在"现金及存放中央银行款项"，不是"货币资金"
    assert balance["cash_and_equivalents"] == pytest.approx(285_521_000_000.0)
    assert balance["accept_deposit"] == pytest.approx(3_733_186_000_000.0)
    # 存款是经营性负债，不能当成债去算净负债
    assert balance.get("total_debt") is None
    assert balance.get("net_debt") is None
    assert balance.get("net_debt_to_equity_pct") is None
    # EV 口径对银行不适用
    assert "ev" not in data["price_anchor"]
    assert any("银行" in note for note in data["warnings"])
    # 银行口径的提示要同时出现在 currency_note 里，模型才看得到
    assert "存款与同业负债" in data["currency_note"]


def test_a_share_normal_company_keeps_corporate_profile(fake_ak) -> None:
    data = fundamentals.fetch_financials(_a_candidate(), last_price=28.0)
    assert data["profile"] == "corporate"
    balance = data["balance_sheet"]
    assert balance["total_debt"] == pytest.approx(
        59_876_820_716.12 + 607_700_455.91 + 181_472_214.76 + 279_412_713.36, rel=1e-6
    )
    assert balance["net_debt"] == pytest.approx(
        balance["total_debt"] - 17_282_182_964.0, rel=1e-6
    )
    assert data["price_anchor"]["ev"] > 0


def test_hk_bank_uses_bank_profile(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        fundamentals,
        "_ak",
        lambda: _fake_ak(stock_financial_hk_report_em=_hk_bank_statement),
    )
    monkeypatch.setattr(fundamentals, "CACHE_DIR", tmp_path / "fundamentals")
    fundamentals._cache.clear()
    data = fundamentals.fetch_financials(
        _hk_candidate("00005", "汇丰控股"), last_price=80.0
    )
    assert data is not None
    assert data["profile"] == "bank_like"
    balance = data["balance_sheet"]
    # 替身里港股报表币种写的是人民币，所以这里要带上换算
    assert balance["cash_and_equivalents"] == pytest.approx(
        285_521_000_000.0 * (1 / 0.85616), rel=1e-6
    )
    assert balance.get("net_debt") is None


# ---------------------------------------------------------------- 降级兜底


def test_renamed_akshare_interface_raises_dedicated_error(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        fundamentals,
        "_ak",
        lambda: _fake_ak(stock_financial_hk_analysis_indicator_em=None),
    )
    monkeypatch.setattr(fundamentals, "CACHE_DIR", tmp_path / "fundamentals")
    fundamentals._cache.clear()
    with pytest.raises(fundamentals.AkshareInterfaceMissing) as excinfo:
        fundamentals.fetch_financials(_hk_candidate(), last_price=600.0)
    assert "接口改名" in str(excinfo.value)


def test_renamed_interface_is_not_swallowed_by_per_table_except(monkeypatch, tmp_path) -> None:
    """接口改名不能被"单张表取不到就跳过"的 except 吃掉。"""
    monkeypatch.setattr(
        fundamentals,
        "_ak",
        lambda: _fake_ak(stock_financial_hk_report_em=None),
    )
    monkeypatch.setattr(fundamentals, "CACHE_DIR", tmp_path / "fundamentals")
    fundamentals._cache.clear()
    with pytest.raises(fundamentals.AkshareInterfaceMissing):
        fundamentals.fetch_financials(_hk_candidate(), last_price=600.0)


def test_source_failure_falls_back_to_disk_cache(fake_ak) -> None:
    first = fundamentals.fetch_financials(_hk_candidate(), last_price=600.0)
    assert first is not None and first["stale"] is False
    assert fundamentals.CACHE_DIR.exists()

    # 源挂了：财报指标表取不到（不能打坏汇率——汇率有本地缓存，会被顶住）
    def _boom(**kwargs):
        raise RuntimeError("东财限流")

    fundamentals._cache.clear()
    monkeypatched = _fake_ak(stock_financial_hk_analysis_indicator_em=_boom)
    import stock_agent.sources.fundamentals as module

    original = module._ak
    module._ak = lambda: monkeypatched
    try:
        second = fundamentals.fetch_financials(_hk_candidate(), last_price=600.0)
    finally:
        module._ak = original
    assert second is not None
    assert second["stale"] is True
    assert any("缓存" in note for note in second["warnings"])
    assert "缓存" in second["currency_note"]
    # 缓存里的每股指标还是原来的口径
    assert second["annual"][0]["eps"] == pytest.approx(first["annual"][0]["eps"], rel=1e-9)


def test_health_check_mode_refuses_stale_data(fake_ak) -> None:
    fundamentals.fetch_financials(_hk_candidate(), last_price=600.0)
    fundamentals._cache.clear()

    def _boom(**kwargs):
        raise RuntimeError("东财限流")

    import stock_agent.sources.fundamentals as module

    original = module._ak
    module._ak = lambda: _fake_ak(stock_financial_hk_analysis_indicator_em=_boom)
    try:
        with pytest.raises(RuntimeError):
            fundamentals.fetch_financials(
                _hk_candidate(), last_price=600.0, use_cache=False, allow_stale=False
            )
    finally:
        module._ak = original


def test_fetch_returns_none_when_source_breaks_and_no_cache(monkeypatch, tmp_path) -> None:
    def _boom(**kwargs):
        raise RuntimeError("东财挂了")

    monkeypatch.setattr(
        fundamentals,
        "_ak",
        lambda: _fake_ak(
            fx_central_parity_safe=_boom,
            stock_financial_hk_analysis_indicator_em=_boom,
        ),
    )
    monkeypatch.setattr(fundamentals, "CACHE_DIR", tmp_path / "fundamentals")
    fundamentals._cache.clear()
    assert fundamentals.fetch_financials(_hk_candidate(), last_price=600.0) is None


# ---------------------------------------------------------------- 汇率兜底


def test_fx_failure_keeps_same_currency_report(monkeypatch, tmp_path) -> None:
    """汇率挂了不该拖垮人民币报表：A 股本来就不需要换算。"""

    def _boom(**kwargs):
        raise RuntimeError("中间价接口挂了")

    monkeypatch.setattr(fundamentals, "_ak", lambda: _fake_ak(fx_central_parity_safe=_boom))
    monkeypatch.setattr(fundamentals, "CACHE_DIR", tmp_path / "fundamentals")
    fundamentals._cache.clear()
    data = fundamentals.fetch_financials(_a_candidate(), last_price=28.0)
    assert data is not None
    assert data["stale"] is False
    # 数字照旧是人民币口径，一分没动
    assert data["annual"][0]["eps"] == pytest.approx(1.83, rel=1e-6)
    assert any("汇率" in note for note in data["warnings"])
    assert "未做汇率换算" in data["currency_note"]


def test_fx_failure_blocks_cross_currency_report(monkeypatch, tmp_path) -> None:
    """真要换算却没汇率，得拦下来，不能拿没换算的数字当港元用。"""

    def _boom(**kwargs):
        raise RuntimeError("中间价接口挂了")

    monkeypatch.setattr(fundamentals, "_ak", lambda: _fake_ak(fx_central_parity_safe=_boom))
    monkeypatch.setattr(fundamentals, "CACHE_DIR", tmp_path / "fundamentals")
    fundamentals._cache.clear()
    with pytest.raises(RuntimeError, match="汇率"):
        fundamentals.fetch_financials(
            _hk_candidate(), last_price=600.0, use_cache=False, allow_stale=False
        )


def test_renamed_fx_interface_is_reported_as_interface_rename(monkeypatch, tmp_path) -> None:
    """汇率接口改名也要能被体检页认出来（消息里带"接口改名"）。"""

    monkeypatch.setattr(
        fundamentals, "_ak", lambda: _fake_ak(fx_central_parity_safe=None)
    )
    monkeypatch.setattr(fundamentals, "CACHE_DIR", tmp_path / "fundamentals")
    fundamentals._cache.clear()
    with pytest.raises(RuntimeError) as excinfo:
        fundamentals.fetch_financials(
            _hk_candidate(), last_price=600.0, use_cache=False, allow_stale=False
        )
    assert "接口改名" in str(excinfo.value)


# ---------------------------------------------------------------- 新浪备源


def test_sina_backup_used_when_eastmoney_breaks(monkeypatch, tmp_path) -> None:
    """东财 A 股挂了要切新浪关键指标，并说明只能走 PE / PB。"""

    def _boom(**kwargs):
        raise RuntimeError("东财限流")

    monkeypatch.setattr(
        fundamentals, "_ak", lambda: _fake_ak(stock_financial_analysis_indicator_em=_boom)
    )
    monkeypatch.setattr(fundamentals, "CACHE_DIR", tmp_path / "fundamentals")
    fundamentals._cache.clear()
    data = fundamentals.fetch_financials(_a_candidate(), last_price=28.0)
    assert data is not None
    assert "新浪" in data["source"]
    # 新浪只有关键指标，没有三表
    assert data["balance_sheet"] == {}
    assert data["cash_flow"] == {}
    assert any("PE / PB" in note for note in data["warnings"])
    assert any("新浪" in note for note in data["warnings"])
    # 关键指标够算 PE / PB
    assert data["annual"][0]["eps"] == pytest.approx(1.83, rel=1e-6)
    assert data["price_anchor"]["pe_on_latest_annual_eps"] > 0


def test_sina_backup_marks_bank_profile(monkeypatch, tmp_path) -> None:
    """新浪降级时遇到银行，要按银行口径提示模型。"""

    def _boom(**kwargs):
        raise RuntimeError("东财限流")

    monkeypatch.setattr(
        fundamentals, "_ak", lambda: _fake_ak(stock_financial_analysis_indicator_em=_boom)
    )
    monkeypatch.setattr(fundamentals, "CACHE_DIR", tmp_path / "fundamentals")
    fundamentals._cache.clear()
    data = fundamentals.fetch_financials(_a_candidate("000001", "平安银行"), last_price=12.0)
    assert data is not None
    assert data["profile"] == "bank_like"
    assert any("银行" in note for note in data["warnings"])


# ---------------------------------------------------------------- 股本口径


def test_share_count_uses_market_cap_not_profit_over_eps(fake_ak) -> None:
    """股本按行情总市值倒推，不按归母净利÷每股收益。"""
    data = fundamentals.fetch_financials(
        _hk_candidate(), last_price=600.0, total_shares=8_500_000_000
    )
    anchor = data["price_anchor"]
    assert anchor["shares"] == pytest.approx(8_500_000_000, rel=1e-9)
    assert "总市值" in anchor["shares_source"]
    assert anchor["market_cap"] == pytest.approx(600.0 * 8_500_000_000, rel=1e-6)
    # 「亿」直接给模型，别让它自己除（换错一位就是十倍）
    assert anchor["market_cap_yi"] == pytest.approx(600.0 * 8_500_000_000 / 1e8, rel=1e-6)
    # 倒推股本只留作交叉校验：替身里归母净利÷每股收益 ≈ 90.86 亿股
    assert anchor["shares_from_profit_over_eps"] == pytest.approx(
        224_842_000_000 / 24.749, rel=1e-6
    )


def test_share_count_discrepancy_is_flagged(fake_ak) -> None:
    """两种口径差得多要在报告里说明，别让模型自己挑一个。"""
    data = fundamentals.fetch_financials(
        _hk_candidate(), last_price=600.0, total_shares=8_500_000_000
    )
    assert any("股本" in note for note in data["warnings"])
    assert "shares" in data["price_anchor"]["shares_note"]


def test_share_count_falls_back_when_no_market_cap(fake_ak) -> None:
    """没有行情总市值时退回倒推，但要说明这是估算。"""
    data = fundamentals.fetch_financials(_hk_candidate(), last_price=600.0)
    anchor = data["price_anchor"]
    assert anchor["shares"] == pytest.approx(224_842_000_000 / 24.749, rel=1e-6)
    assert "估算" in anchor["shares_source"]
    assert "shares_from_profit_over_eps" not in anchor


# ---------------------------------------------------------------- 财务摘要（全量三表）

_A_DETAIL_DATES = (
    ("2026-09-30", "2026三季报"),
    ("2026-06-30", "2026中报"),
    ("2026-03-31", "2026一季报"),
    ("2025-12-31", "2025年报"),
    ("2025-09-30", "2025三季报"),
    ("2025-06-30", "2025中报"),
    ("2024-12-31", "2024年报"),
)


def _a_indicator_detail(symbol: str, indicator: str) -> pd.DataFrame:
    rows = []
    for index, (date, name) in enumerate(_A_DETAIL_DATES):
        rows.append(
            {
                "REPORT_DATE": date,
                "REPORT_DATE_NAME": name,
                "CURRENCY": "CNY",
                "TOTALOPERATEREVE": 1000.0 + index,
                "TOTALOPERATEREVETZ": 10.5,
                "PARENTNETPROFIT": 200.0 + index,
                "PARENTNETPROFITTZ": -2.5,
                "KCFJCXSYJLR": 190.0 + index,
                "KCFJCXSYJLRTZ": 3.0,
                "XSMLL": 55.0,
                "XSJLL": 20.0,
                "EPSJB": 2.0,
                "BPS": 10.0,
                "MGZBGJ": 1.0,
                "MGWFPLR": 4.0,
                "MGJYXJJE": 3.0,
                "ROEJQ": 18.0,
                "ROEKCJQ": 17.5,
                "ROIC": 12.0,
                "OPERATE_CYCLE": 300.0,
                "CHZZTS": 80.0,
                "CHZZL": 4.5,
                "YSZKZZTS": 40.0,
                "LD": 2.0,
                "SD": 1.5,
                "GUARD_SPEED_RATIO": 1.2,
                "CQBL": 0.8,
                "ZCFZL": 40.0,
            }
        )
    return pd.DataFrame(rows)


def _hk_indicator_detail(symbol: str, indicator: str) -> pd.DataFrame:
    if indicator == "年度":
        return pd.DataFrame(
            [
                {"REPORT_DATE": "2025-12-31", "DATE_TYPE_CODE": "001", "CURRENCY": "人民币",
                 "OPERATE_INCOME": 720.0, "OPERATE_INCOME_YOY": 8.0, "HOLDER_PROFIT": 240.0,
                 "HOLDER_PROFIT_YOY": 12.0, "GROSS_PROFIT": 400.0, "GROSS_PROFIT_RATIO": 55.0,
                 "NET_PROFIT_RATIO": 30.0, "BASIC_EPS": 6.0, "BPS": 30.0, "ROE_AVG": 20.0,
                 "ROIC_YEARLY": 15.0, "PER_NETCASH_OPERATE": 7.0, "DEBT_ASSET_RATIO": 40.0,
                 "CURRENT_RATIO": 1.3},
                {"REPORT_DATE": "2024-12-31", "DATE_TYPE_CODE": "001", "CURRENCY": "人民币",
                 "OPERATE_INCOME": 600.0, "OPERATE_INCOME_YOY": 5.0, "HOLDER_PROFIT": 200.0,
                 "HOLDER_PROFIT_YOY": 4.0, "GROSS_PROFIT": 320.0, "GROSS_PROFIT_RATIO": 53.0,
                 "NET_PROFIT_RATIO": 28.0, "BASIC_EPS": 5.0, "BPS": 28.0, "ROE_AVG": 18.0,
                 "ROIC_YEARLY": 13.0, "PER_NETCASH_OPERATE": 6.0, "DEBT_ASSET_RATIO": 41.0,
                 "CURRENT_RATIO": 1.2},
            ]
        )
    return pd.DataFrame(
        [
            {"REPORT_DATE": "2025-12-31", "DATE_TYPE_CODE": "001", "CURRENCY": "人民币",
             "OPERATE_INCOME": 720.0, "OPERATE_INCOME_YOY": 8.0, "HOLDER_PROFIT": 240.0,
             "HOLDER_PROFIT_YOY": 12.0, "GROSS_PROFIT": 400.0, "GROSS_PROFIT_RATIO": 55.0,
             "NET_PROFIT_RATIO": 30.0, "BASIC_EPS": 6.0, "BPS": 30.0, "ROE_AVG": 20.0,
             "ROIC_YEARLY": 15.0, "PER_NETCASH_OPERATE": 7.0, "DEBT_ASSET_RATIO": 40.0,
             "CURRENT_RATIO": 1.3},
            {"REPORT_DATE": "2025-06-30", "DATE_TYPE_CODE": "002", "CURRENCY": "人民币",
             "OPERATE_INCOME": 300.0, "OPERATE_INCOME_YOY": 7.0, "HOLDER_PROFIT": 100.0,
             "HOLDER_PROFIT_YOY": 6.0, "GROSS_PROFIT": 160.0, "GROSS_PROFIT_RATIO": 54.0,
             "NET_PROFIT_RATIO": 29.0, "BASIC_EPS": 2.5, "BPS": 27.0, "ROE_AVG": 9.0,
             "ROIC_YEARLY": 12.0, "PER_NETCASH_OPERATE": 3.0, "DEBT_ASSET_RATIO": 42.0,
             "CURRENT_RATIO": 1.25},
        ]
    )


def _hk_statement_detail(symbol: str, indicator: str, period: str = "报告期") -> pd.DataFrame:
    if indicator == "利润表":
        pairs = (("营业额", 720_000_000.0), ("股东应占溢利", 240_000_000.0), ("每股基本盈利", 6.0))
        dates = ("2025-12-31",) if period == "年度" else ("2025-12-31", "2025-06-30")
        scale = {"2025-12-31": 1.0, "2025-06-30": 0.5}
        rows = []
        for pos, (name, amount) in enumerate(pairs):
            for date in dates:
                rows.append(
                    {
                        "报告期": date,
                        "项目代码": f"00{pos}",
                        "项目名称": name,
                        "金额": amount * scale[date],
                    }
                )
        return pd.DataFrame(rows)
    if indicator == "资产负债表":
        return pd.DataFrame(
            [{"报告期": "2025-12-31", "项目代码": "1", "项目名称": "总资产",
              "金额": 2_000_000_000.0}]
        )
    return pd.DataFrame(
        [{"报告期": "2025-12-31", "项目代码": "1", "项目名称": "经营业务现金净额",
          "金额": 150_000_000.0}]
    )


def test_financial_detail_for_a_share_builds_two_views(monkeypatch, fake_ak) -> None:
    """A 股：主要指标 5 组 + 三表全量；年度拣 12-31，报告期全量保留；空科目 / 元信息列不出现。"""
    monkeypatch.setattr(
        fundamentals,
        "_ak",
        lambda: _fake_ak(
            stock_financial_analysis_indicator_em=_a_indicator_detail,
            stock_financial_report_sina=_sina_report,
        ),
    )
    detail = fundamentals.fetch_financial_detail(_a_candidate())
    assert detail["warning"] == ""
    annual = detail["annual"]
    assert [row["report_date"] for row in annual["metrics"]] == ["2025-12-31", "2024-12-31"]
    assert [row["period"] for row in annual["metrics"]] == ["2025年报", "2024年报"]
    titles = [group["title"] for group in annual["indicator_groups"]]
    assert titles == ["成长能力", "每股指标", "盈利能力", "运营能力", "偿债能力"]
    growth = annual["indicator_groups"][0]["rows"][0]
    assert growth["label"] == "营业总收入"
    assert growth["values"] == [1003.0, 1006.0]
    assert growth["yoy"] == [10.5, 10.5]
    per_share = annual["indicator_groups"][1]["rows"]
    assert [row["label"] for row in per_share] == [
        "每股收益", "每股净资产", "每股资本公积金", "每股未分配利润", "每股经营现金流",
    ]
    assert per_share[0]["kind"] == "num2"

    income = annual["statements"]["income"]
    labels = [row["label"] for row in income]
    assert "营业总收入" in labels and "银行专用科目" not in labels
    assert "数据源" not in labels and "公告日期" not in labels
    assert income[0]["values"] == [1000.0, 800.0]
    sparse = next(row for row in income if row["label"] == "少数股东损益")
    assert sparse["values"] == [0.0, 5.0]
    eps_row = next(row for row in income if row["label"] == "基本每股收益")
    assert eps_row["kind"] == "num2" and eps_row["values"] == [1.2, 0.9]

    balance = annual["statements"]["balance"]
    assert [row["label"] for row in balance] == [
        "流动资产", "货币资金", "流动负债", "应付账款",
    ]
    assert balance[0]["section"] is True and balance[0]["values"] == []
    assert balance[1]["values"] == [500.0, 420.0]
    assert balance[2]["section"] is True
    cash = annual["statements"]["cash"]
    assert [row["label"] for row in cash] == [
        "经营活动产生的现金流量",
        "经营活动产生的现金流量净额",
        "投资活动产生的现金流量",
        "购建固定资产、无形资产和其他长期资产所支付的现金",
    ]
    assert cash[1]["values"] == [90.0, 70.0]

    report = detail["report"]
    assert [row["report_date"] for row in report["metrics"]] == [
        date for date, _ in _A_DETAIL_DATES
    ]
    report_income = report["statements"]["income"]
    top = next(row for row in report_income if row["label"] == "营业总收入")
    # 全量 7 期列：2026-09-30 有值，2026-06-30 无（假数据没给），2025-12-31 / 2024-12-31 有值
    assert top["values"] == [1200.0, None, None, 1000.0, None, None, 800.0]


def test_financial_detail_drops_all_null_metric_rows(monkeypatch, fake_ak) -> None:
    """全期为空的指标行整行不出现（银行的毛利率、流动比率等）。"""

    def bank_indicator(symbol: str, indicator: str) -> pd.DataFrame:
        frame = _a_indicator_detail(symbol, indicator)
        frame["XSMLL"] = None
        frame["LD"] = None
        return frame

    monkeypatch.setattr(
        fundamentals,
        "_ak",
        lambda: _fake_ak(
            stock_financial_analysis_indicator_em=bank_indicator,
            stock_financial_report_sina=_sina_report,
        ),
    )
    detail = fundamentals.fetch_financial_detail(_a_candidate())
    groups = detail["annual"]["indicator_groups"]
    labels = [row["label"] for group in groups for row in group["rows"]]
    assert "销售毛利率" not in labels and "流动比率" not in labels
    assert "销售净利率" in labels


def test_financial_detail_for_hk_converts_currency_and_labels_annual(monkeypatch, fake_ak) -> None:
    """港股：按 年报 / 报告期 分视图，金额从人民币报表换算成港元，行序按科目代码。"""
    monkeypatch.setattr(
        fundamentals,
        "_ak",
        lambda: _fake_ak(
            stock_financial_hk_analysis_indicator_em=_hk_indicator_detail,
            stock_financial_hk_report_em=_hk_statement_detail,
        ),
    )
    monkeypatch.setattr(fundamentals, "_em_f10_json", _fake_em_f10)
    hkd = 0.85616  # _fx_frame 最后一行的港元中间价 85.616 / 100
    detail = fundamentals.fetch_financial_detail(_hk_candidate())
    assert detail["warning"] == ""
    annual = detail["annual"]
    assert [row["report_date"] for row in annual["metrics"]] == ["2025-12-31", "2024-12-31"]
    assert [row["period"] for row in annual["metrics"]] == ["年报", "年报"]
    titles = [group["title"] for group in annual["indicator_groups"]]
    assert titles == ["成长能力", "每股指标", "盈利能力", "偿债能力"]
    growth = annual["indicator_groups"][0]["rows"][0]
    assert growth["label"] == "营业总收入"
    assert growth["values"][0] == pytest.approx(720.0 / hkd, abs=0.01)
    assert growth["yoy"] == [8.0, 5.0]
    income = annual["statements"]["income"]
    assert [row["label"] for row in income] == ["营业额", "股东应占溢利", "每股基本盈利"]
    assert income[1]["values"][0] == pytest.approx(240_000_000.0 / hkd, abs=0.01)
    assert income[1]["values"][1] is None  # 年度假数据只给了 2025 一年
    assert income[2]["kind"] == "num2"
    assert income[2]["values"][0] == pytest.approx(6.0 / hkd, abs=0.01)

    report = detail["report"]
    assert [row["report_date"] for row in report["metrics"]] == [
        "2025-12-31",
        "2025-06-30",
        "2024-12-31",
    ]
    assert report["metrics"][1]["period"] == "中报"
    report_income = report["statements"]["income"]
    assert report_income[0]["values"][0] == pytest.approx(720_000_000.0 / hkd, abs=0.01)
    assert report_income[0]["values"][1] == pytest.approx(360_000_000.0 / hkd, abs=0.01)


def test_financial_detail_keeps_other_tables_when_one_statement_fails(monkeypatch, fake_ak) -> None:
    def flaky(symbol: str, indicator: str) -> pd.DataFrame:
        if indicator == "现金流量表":
            raise RuntimeError("新浪超时")
        return _sina_report(symbol, indicator)

    monkeypatch.setattr(
        fundamentals,
        "_ak",
        lambda: _fake_ak(
            stock_financial_analysis_indicator_em=_a_indicator_detail,
            stock_financial_report_sina=flaky,
        ),
    )
    detail = fundamentals.fetch_financial_detail(_a_candidate())
    assert "现金流量表取不到" in detail["warning"]
    annual = detail["annual"]
    assert annual["statements"]["income"] and annual["statements"]["balance"]
    assert annual["statements"]["cash"] == []

def test_financial_detail_does_not_truncate_full_history(monkeypatch, fake_ak) -> None:
    """全历史：年度 10 期、报告期 16 期全部保留（不再截近 6 期），三表列按日期对齐。"""
    annual_dates = [f"{year}-12-31" for year in range(2025, 2015, -1)]
    quarter_dates = [
        "2026-09-30", "2026-06-30", "2026-03-31",
        "2025-09-30", "2025-06-30", "2025-03-31",
    ]
    all_dates = sorted({*annual_dates, *quarter_dates}, reverse=True)

    def indicator(symbol: str, indicator: str) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "REPORT_DATE": day,
                    "REPORT_DATE_NAME": (
                        f"{day[:4]}年报" if day.endswith("12-31") else f"{day[:4]}报告期"
                    ),
                    "CURRENCY": "CNY",
                    "TOTALOPERATEREVE": 100.0 + index,
                }
                for index, day in enumerate(all_dates)
            ]
        )

    def sina(symbol: str, indicator: str) -> pd.DataFrame:
        column = "营业总收入" if indicator == "利润表" else "货币资金"
        return pd.DataFrame(
            [
                {"报告日": day.replace("-", ""), column: 10.0 + index}
                for index, day in enumerate(all_dates)
            ]
        )

    monkeypatch.setattr(
        fundamentals,
        "_ak",
        lambda: _fake_ak(
            stock_financial_analysis_indicator_em=indicator,
            stock_financial_report_sina=sina,
        ),
    )
    detail = fundamentals.fetch_financial_detail(_a_candidate())
    assert detail["warning"] == ""
    assert len(detail["annual"]["metrics"]) == len(annual_dates) == 10
    assert len(detail["report"]["metrics"]) == len(all_dates) == 16
    income_annual = detail["annual"]["statements"]["income"][0]
    income_report = detail["report"]["statements"]["income"][0]
    assert income_annual["values"] == [10.0 + all_dates.index(day) for day in annual_dates]
    assert income_report["values"] == [10.0 + index for index in range(len(all_dates))]


def test_hk_indicator_rows_all_reads_all_pages_and_maps_currency(monkeypatch) -> None:
    """港股指标全量：东财 F10 翻页取全，币种按报告列表逐期映射（行内 CURRENCY 不可靠）。"""
    calls: list[dict] = []

    def fake_f10(params: dict) -> dict:
        calls.append(dict(params))
        if params["reportName"] == "RPT_HKF10_FN_MAININDICATOR":
            if params["pageNumber"] == "1":
                return {
                    "result": {
                        "count": 3,
                        "data": [
                            {"REPORT_DATE": "2025-12-31 00:00:00", "DATE_TYPE_CODE": "001",
                             "CURRENCY": "HKD", "OPERATE_INCOME": 720.0, "HOLDER_PROFIT": 240.0},
                            {"REPORT_DATE": "2025-06-30 00:00:00", "DATE_TYPE_CODE": "002",
                             "CURRENCY": "HKD", "OPERATE_INCOME": 300.0, "HOLDER_PROFIT": 100.0},
                        ],
                    }
                }
            return {
                "result": {
                    "count": 3,
                    "data": [
                        {"REPORT_DATE": "2001-12-31 00:00:00", "DATE_TYPE_CODE": "001",
                         "CURRENCY": "HKD", "OPERATE_INCOME": 50.0, "HOLDER_PROFIT": 10.0},
                    ],
                }
            }
        return {
            "result": {
                "data": [
                    {
                        "REPORT_LIST": [
                            {"REPORT_DATE": "2025-12-31 00:00:00", "CURRENCY": "人民币"},
                            {"REPORT_DATE": "2025-06-30 00:00:00", "CURRENCY": "人民币"},
                            {"REPORT_DATE": "2001-12-31 00:00:00", "CURRENCY": "港元"},
                        ]
                    }
                ]
            }
        }

    monkeypatch.setattr(fundamentals, "_em_f10_json", fake_f10)
    rows, warning = fundamentals._hk_indicator_rows_all("00700")
    assert warning == ""
    assert [row["report_date"] for row in rows] == ["2025-12-31", "2025-06-30", "2001-12-31"]
    assert [row["period"] for row in rows] == ["年报", "中报", "年报"]
    assert [row["currency"] for row in rows] == ["CNY", "CNY", "HKD"]
    pages = [
        call["pageNumber"]
        for call in calls
        if call["reportName"] == "RPT_HKF10_FN_MAININDICATOR"
    ]
    assert pages == ["1", "2"]


def test_hk_indicator_rows_all_uses_prior_currency_when_day_missing(monkeypatch) -> None:
    """报告列表缺最新期日期时，币种回退到之前最近一期，不能拿行内 HKD 硬算。"""
    monkeypatch.setattr(
        fundamentals,
        "_hk_currency_map",
        lambda _code: {"2026-06-30": "USD", "2025-12-31": "USD"},
    )

    def fake_f10(params: dict) -> dict:
        return {
            "result": {
                "count": 1,
                "data": [
                    {
                        "REPORT_DATE": "2026-09-30 00:00:00",
                        "DATE_TYPE_CODE": "004",
                        "CURRENCY": "HKD",
                        "OPERATE_INCOME": 100.0,
                    }
                ],
            }
        }

    monkeypatch.setattr(fundamentals, "_em_f10_json", fake_f10)
    rows, warning = fundamentals._hk_indicator_rows_all("00005")
    assert warning == ""
    assert rows[0]["report_date"] == "2026-09-30"
    assert rows[0]["currency"] == "USD"


def test_hk_indicator_rows_all_falls_back_to_akshare_with_warning(monkeypatch, fake_ak) -> None:
    """F10 直连失败：港股指标退回 akshare 近 9 期，并在 detail.warning 里说明。"""

    def boom(params: dict) -> dict:
        raise RuntimeError("东财 F10 超时")

    monkeypatch.setattr(
        fundamentals,
        "_ak",
        lambda: _fake_ak(
            stock_financial_hk_analysis_indicator_em=_hk_indicator_detail,
            stock_financial_hk_report_em=_hk_statement_detail,
        ),
    )
    monkeypatch.setattr(fundamentals, "_em_f10_json", boom)
    detail = fundamentals.fetch_financial_detail(_hk_candidate())
    assert "仅显示近 9 期" in detail["warning"]
    assert [row["report_date"] for row in detail["annual"]["metrics"]] == [
        "2025-12-31",
        "2024-12-31",
    ]


def test_hk_indicator_rows_all_falls_back_when_currency_map_empty(
    monkeypatch, fake_ak
) -> None:
    """币种列表为空时不能拿行内 CURRENCY 硬算（全是 HKD），退回 akshare 9 期 + warning。"""

    def boom(params: dict) -> dict:
        raise AssertionError("币种为空时不应再翻指标页")

    monkeypatch.setattr(fundamentals, "_hk_currency_map", lambda _code: {})
    monkeypatch.setattr(fundamentals, "_em_f10_json", boom)
    monkeypatch.setattr(
        fundamentals,
        "_ak",
        lambda: _fake_ak(
            stock_financial_hk_analysis_indicator_em=_hk_indicator_detail,
            stock_financial_hk_report_em=_hk_statement_detail,
        ),
    )
    rows, warning = fundamentals._hk_indicator_rows_all("00700")
    assert "仅显示近 9 期" in warning
    assert [row["report_date"] for row in rows][:2] == ["2025-12-31", "2025-06-30"]


def test_financial_detail_times_out_when_source_hangs(monkeypatch) -> None:
    """三表源卡住时按预算抛 TimeoutError，由 security_profile 兜底回退旧柱图。"""

    def slow(_code: str) -> dict:
        time.sleep(0.3)
        return {}

    monkeypatch.setattr(fundamentals, "_a_detail", slow)
    monkeypatch.setattr(fundamentals, "FETCH_BUDGET_SECONDS", 0.05)
    with pytest.raises(TimeoutError) as excinfo:
        fundamentals.fetch_financial_detail(_a_candidate())
    assert "财务明细取数超过" in str(excinfo.value)

