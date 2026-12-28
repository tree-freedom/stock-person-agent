"""港股烟蒂股底座（B1d）：纯计算口径、东财解析、落库与同步编排。"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import Session, sessionmaker

from stock_agent import hk_fundamentals as hkf
from stock_agent.database import (
    Base,
    HKBalanceSnapshot,
    HKMarketSnapshot,
    HKSecurityMeta,
    SecurityIndustry,
    ensure_schema,
)
from stock_agent.sources import hk
from stock_agent.sources import hk_f10 as f10

FX_RATE = 1.1734747761596864


def _session(tmp_path: Path) -> Session:
    engine = create_engine(f"sqlite:///{tmp_path / 'hk.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    return factory()


def _raw_items(**overrides: float | None) -> dict[str, dict[str, Any]]:
    base: dict[str, dict[str, Any]] = {
        hkf.ITEM_TOTAL_ASSETS: {"name": "总资产", "amount": 900.0},
        hkf.ITEM_TOTAL_LIABILITIES: {"name": "总负债", "amount": 400.0},
        hkf.ITEM_CURRENT_ASSETS: {"name": "流动资产", "amount": 1000.0},
        hkf.ITEM_CURRENT_LIABILITIES: {"name": "流动负债", "amount": 300.0},
        hkf.ITEM_CASH_EQ: {"name": "现金及等价物", "amount": 100.0},
        hkf.ITEM_ST_DEPOSITS: {"name": "短期存款", "amount": 50.0},
        hkf.ITEM_ST_INVESTMENTS: {"name": "短期投资", "amount": 20.0},
        hkf.ITEM_RECEIVABLES: {"name": "应收", "amount": 200.0},
        hkf.ITEM_CONTRACT_ASSETS: {"name": "合同资产", "amount": 40.0},
        hkf.ITEM_INVENTORY: {"name": "存货", "amount": 60.0},
        hkf.ITEM_DEV_PROPERTIES: {"name": "发展中物业", "amount": 10.0},
        hkf.ITEM_EQUITY: {"name": "归母权益", "amount": 700.0},
        "004011010": {"name": "短期贷款", "amount": 100.0},
    }
    for key, value in overrides.items():
        base[key] = {"name": key, "amount": value}
    return base


def test_resolve_currency_exact_prior_fallback_and_none() -> None:
    report_list = [
        {"report_date": "2025-12-31", "currency": "CNY"},
        {"report_date": "2026-06-30", "currency": "HKD"},
    ]

    assert hkf.resolve_currency(report_list, "2026-06-30") == ("HKD", "exact")
    assert hkf.resolve_currency(report_list, "2026-09-30") == ("HKD", "prior")
    # 早于所有已知报告期：按冻结基准口径取已知最新一期币种兜底
    assert hkf.resolve_currency(report_list, "2024-12-31") == ("HKD", "fallback")
    assert hkf.resolve_currency([], "2026-06-30") == (None, "none")
    assert hkf.resolve_currency(
        [{"report_date": "2026-06-30", "currency_raw": "人民币"}], "2026-06-30"
    ) == ("CNY", "exact")


def test_build_balance_snapshot_converts_only_cny_and_keeps_other_currencies_hkd() -> None:
    raw = _raw_items()
    report_list = [{"report_date": "2026-06-30", "currency": "CNY"}]

    snap = hkf.build_balance_snapshot(
        "00700", "2026-06-30", "2026年中报", raw, report_list, FX_RATE, "2026-12-24"
    )

    assert snap["statement_currency"] == "CNY"
    assert snap["currency_source"] == "exact"
    assert snap["amount_currency"] == "HKD"
    assert snap["fx_rate"] == pytest.approx(FX_RATE)
    assert snap["cash_eq"] == pytest.approx(100.0 * FX_RATE)
    assert snap["ncav"] == pytest.approx(600.0 * FX_RATE)
    assert snap["broad_liquid"] == pytest.approx(170.0 * FX_RATE)
    assert snap["total_debt_like"] == pytest.approx(100.0 * FX_RATE)
    assert snap["net_cash_strict"] == pytest.approx(0.0)
    assert snap["net_cash_broad"] == pytest.approx(70.0 * FX_RATE)
    expected_adj = (170.0 + 0.7 * (200.0 + 0.5 * 40.0) + 0.5 * 60.0 + 0.3 * 10.0 - 400.0)
    assert snap["adj_ncav"] == pytest.approx(expected_adj * FX_RATE)
    assert snap["cash_to_ca"] == pytest.approx(0.1)
    assert snap["broad_liquid_to_ca"] == pytest.approx(0.17)
    assert snap["receivables_to_ca"] == pytest.approx(0.2)
    assert snap["inventory_property_to_ca"] == pytest.approx(0.07)
    assert snap["has_deposits"] is False
    assert snap["payload"]["items"] == raw

    # 非人民币报表（USD/SGD/MYR...）东财金额已经折成港元：乘 1.0，不重复换算
    for currency in ("USD", "SGD", "MYR", "HKD"):
        other = hkf.build_balance_snapshot(
            "00005",
            "2026-06-30",
            "2026年中报",
            raw,
            [{"report_date": "2026-06-30", "currency": currency}],
            FX_RATE,
            "2026-12-24",
        )
        assert other["statement_currency"] == currency
        assert other["fx_rate"] == pytest.approx(1.0)
        assert other["cash_eq"] == pytest.approx(100.0)
        assert other["ncav"] == pytest.approx(600.0)


def test_build_balance_snapshot_missing_values_and_ratios() -> None:
    raw = _raw_items()
    raw.pop(hkf.ITEM_CASH_EQ)
    raw.pop("004011010")
    raw[hkf.ITEM_INVENTORY] = {"name": "存货", "amount": None}
    raw[hkf.ITEM_DEV_PROPERTIES] = {"name": "发展中物业", "amount": None}
    report_list = [{"report_date": "2026-06-30", "currency": "HKD"}]

    snap = hkf.build_balance_snapshot(
        "00001", "2026-06-30", "2026年中报", raw, report_list, FX_RATE, "2026-12-24"
    )

    assert snap["cash_eq"] is None
    assert snap["broad_liquid"] == pytest.approx(70.0)
    assert snap["total_debt_like"] is None
    assert snap["net_cash_strict"] is None
    assert snap["net_cash_broad"] is None
    assert snap["ncav"] == pytest.approx(600.0)
    assert snap["cash_to_ca"] is None
    # 存货/发展中物业都缺省按 0 参与占比（与研究口径一致）
    assert snap["inventory_property_to_ca"] == pytest.approx(0.0)

    # 总负债缺失时 NCAV / adj_ncav 必须留空，不能当 0 处理
    raw_tl = _raw_items()
    raw_tl.pop(hkf.ITEM_TOTAL_LIABILITIES)
    snap_tl = hkf.build_balance_snapshot(
        "00002", "2026-06-30", "2026年中报", raw_tl, report_list, FX_RATE, "2026-12-24"
    )
    assert snap_tl["ncav"] is None
    assert snap_tl["adj_ncav"] is None
    # 净现金只看现金与有息债务，总负债缺失不影响：100 - 100 = 0
    assert snap_tl["net_cash_strict"] == pytest.approx(0.0)
    assert snap_tl["net_cash_broad"] == pytest.approx(70.0)

    # 应收关联方兼容旧科目代码 003002006
    raw_old = _raw_items()
    raw_old.pop(hkf.ITEM_RELATED_PARTY_RECEIVABLES, None)
    raw_old[hkf.ITEM_RELATED_PARTY_RECEIVABLES_OLD] = {"name": "应收关联方", "amount": 30.0}
    snap_old = hkf.build_balance_snapshot(
        "00003", "2026-06-30", "2026年中报", raw_old, report_list, FX_RATE, "2026-12-24"
    )
    assert snap_old["related_party_receivables"] == pytest.approx(30.0)
    assert snap_old["related_party_to_ca"] == pytest.approx(0.03)

    # 有吸收存款科目即标金融
    raw_dep = _raw_items()
    raw_dep[hkf.ITEM_DEPOSITS] = {"name": "吸收存款", "amount": 500.0}
    snap_dep = hkf.build_balance_snapshot(
        "00004", "2026-06-30", "2026年中报", raw_dep, report_list, FX_RATE, "2026-12-24"
    )
    assert snap_dep["has_deposits"] is True


def _indicator(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "code": "00001",
        "market_cap": 1_000_000_000.0,
        "issued_shares": 100_000_000.0,
        "pb_f10": 0.9,
        "report_date": "2026-06-30",
        "report_type": "2026年中报",
    }
    base.update(overrides)
    return base


def test_build_market_snapshot_checks_and_derived_fields() -> None:
    balance = {
        "report_date": "2025-12-31",
        "equity": 2_000_000_000.0,
        "ncav": 3_000_000_000.0,
        "currency_source": "exact",
    }
    adt = {
        "adt20": 123456.0,
        "adt20_days": 20,
        "adt20_as_of": "2026-12-24",
        "adt20_source": "tencent",
    }
    snap = hkf.build_market_snapshot(
        "00001", "2026-12-31", 10.0, 1000.0, 50000.0, _indicator(), balance, adt,
        as_of_date="2026-12-31",
    )

    assert snap["cap_ratio"] == pytest.approx(1.0)
    assert snap["market_cap_check"] == "ok"
    assert snap["pb_self"] == pytest.approx(0.5)
    assert snap["pb_f10"] == pytest.approx(0.9)
    assert snap["mc_to_ncav"] == pytest.approx(1.0 / 3.0)
    assert snap["stale_days"] == 365
    assert snap["is_fresh"] is True
    assert snap["quality_flags"] == []
    assert snap["adt20_source"] == "tencent"
    assert snap["report_date_used"] == "2025-12-31"

    next_year = hkf.build_market_snapshot(
        "00001", "2027-01-01", 10.0, 1000.0, 50000.0, _indicator(), balance, adt
    )
    assert next_year["stale_days"] == 366
    assert next_year["is_fresh"] is False
    assert next_year["quality_flags"] == ["stale_report"]

    mismatch = hkf.build_market_snapshot(
        "00770", "2026-06-30", 1.0, 0.0, 0.0,
        _indicator(market_cap=784_000_000.0), balance, adt, as_of_date="2026-06-30",
    )
    assert mismatch["market_cap_check"] == "fail"
    assert mismatch["quality_flags"] == ["market_cap_mismatch"]

    missing = hkf.build_market_snapshot(
        "04332", "2026-06-30", 0.0, 0.0, 0.0, None, None, {}, as_of_date="2026-06-30"
    )
    assert missing["market_cap_check"] == "missing"
    assert missing["pb_self"] is None
    assert missing["mc_to_ncav"] is None
    assert missing["stale_days"] is None
    assert missing["is_fresh"] is None
    assert missing["quality_flags"] == [
        "no_indicator",
        "missing_price",
        "missing_shares",
        "no_balance",
    ]

    negative_equity = {"report_date": "2026-06-30", "equity": -1.0, "ncav": -5.0}
    loss = hkf.build_market_snapshot(
        "00002", "2026-06-30", 10.0, 1000.0, 1.0, _indicator(), negative_equity, {}
    )
    assert loss["pb_self"] is None
    assert loss["mc_to_ncav"] is None
    assert loss["quality_flags"] == []


def test_adt20_from_points_uses_last_twenty() -> None:
    points = [(f"2026-11-{day:02d}", float(day)) for day in range(1, 26)]

    result = hkf.adt20_from_points(points, "tencent")

    assert result["adt20_days"] == 20
    assert result["adt20"] == pytest.approx(sum(range(6, 26)) / 20)
    assert result["adt20_as_of"] == "2026-11-25"
    assert result["adt20_source"] == "tencent"
    short = hkf.adt20_from_points([("2026-11-01", 10.0), ("2026-11-02", 20.0)], "local")
    assert short["adt20_days"] == 2
    assert short["adt20"] == pytest.approx(15.0)
    assert hkf.adt20_from_points([], "tencent") == {
        "adt20": None,
        "adt20_days": 0,
        "adt20_as_of": "",
        "adt20_source": "",
    }
    filtered = hkf.adt20_from_points(
        [("2026-11-01", None), ("2026-11-02", 10.0), ("2026-11-03", 20.0)], "local"
    )
    assert filtered["adt20"] == pytest.approx(15.0)
    assert filtered["adt20_days"] == 2


def test_ready_local_points_requires_twenty_complete_days() -> None:
    prior = [(f"2026-11-{day:02d}", 100.0) for day in range(1, 20)]
    ready = hkf._ready_local_points(prior, "2026-12-01", 50.0)
    assert ready is not None
    assert len(ready) == 20
    assert ready[-1] == ("2026-12-01", 50.0)
    assert hkf._ready_local_points(prior[:18], "2026-12-01", 50.0) is None
    with_hole = prior[:-1] + [("2026-11-19", None), ("2026-11-20", 100.0)]
    assert hkf._ready_local_points(with_hole, "2026-12-01", 50.0) is None
    assert hkf._ready_local_points(prior, "2026-12-01", None) is None


def test_classify_sector_group_rules_and_manual_overrides() -> None:
    assert hkf.classify_sector_group("银行") == ("financial", "rule")
    assert hkf.classify_sector_group("其他金融") == ("financial", "rule")
    assert hkf.classify_sector_group("地产", "保利置业集团", "主要从事物业发展业务") == (
        "property_dev",
        "rule",
    )
    assert hkf.classify_sector_group(
        "地产", "融创服务", "主要从事物业管理及运营服务"
    ) == ("property_mgmt", "rule")
    assert hkf.classify_sector_group(
        "地产", "兴业物联", "主要从事物业管理服务"
    ) == ("property_mgmt", "rule")
    assert hkf.classify_sector_group("建筑", "中国管业", "主要从事建筑业务") == (
        "construction",
        "rule",
    )
    assert hkf.classify_sector_group("软件服务", "明源云", "软件") == ("other", "rule")
    assert hkf.classify_sector_group("地产", "某控股", "主要从事物业管理", True) == (
        "financial",
        "rule",
    )
    assert hkf._classify_with_code("02602", "地产", "万物云", "主要从事提供物业管理服务") == (
        "property_mgmt",
        "manual",
    )
    assert hkf._classify_with_code("00565", "地产", "锦艺集团控股", "主要从事物业营运业务") == (
        "property_mgmt",
        "manual",
    )


def test_f10_params_and_indicator_parsing_with_future_filter() -> None:
    params = f10.indicator_params(["00001", "00002"], page=2)
    assert params["reportName"] == f10.INDICATOR_REPORT
    assert params["filter"] == '(SECUCODE in ("00001.HK","00002.HK"))'
    assert params["pageNumber"] == "2"
    assert params["pageSize"] == "1000"
    assert params["sortTypes"] == "-1"
    assert params["sortColumns"] == "REPORT_DATE"

    rows = [
        {
            "SECURITY_CODE": "00001",
            "REPORT_DATE": "2026-06-30 00:00:00",
            "REPORT_TYPE": "2026年中报",
            "TOTAL_MARKET_CAP": 100.0,
            "ISSUED_COMMON_SHARES": 10.0,
            "PB_TTM": 0.8,
            "ROE_AVG": 5.0,
        },
        {
            "SECURITY_CODE": "00001",
            "REPORT_DATE": "2025-12-31 00:00:00",
            "REPORT_TYPE": "2025年年报",
            "TOTAL_MARKET_CAP": 90.0,
        },
        {
            "SECURITY_CODE": "00001",
            "REPORT_DATE": "2027-03-31 00:00:00",
            "REPORT_TYPE": "2027年一季报",
            "TOTAL_MARKET_CAP": 999.0,
        },
    ]
    latest = f10.parse_indicator_rows(rows, today="2026-12-28")

    assert set(latest) == {"00001"}
    rec = latest["00001"]
    assert rec["report_date"] == "2026-06-30"
    assert rec["report_type"] == "2026年中报"
    assert rec["market_cap"] == pytest.approx(100.0)
    assert rec["issued_shares"] == pytest.approx(10.0)
    assert rec["pb_f10"] == pytest.approx(0.8)
    assert rec["roe"] == pytest.approx(5.0)
    assert rec["dividend_yield"] is None


def test_f10_fetch_indicators_paginates_until_all_codes_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pages: list[str] = []

    class FakeResponse:
        def __init__(self, payload: dict[str, Any]) -> None:
            self.payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self.payload

    class FakeSession:
        def get(self, url: str, **kwargs: Any) -> FakeResponse:
            assert url == f10.EM_F10_URL
            params = kwargs["params"]
            pages.append(params["pageNumber"])
            if params["pageNumber"] == "1":
                return FakeResponse(
                    {
                        "result": {
                            "pages": 3,
                            "data": [
                                {
                                    "SECURITY_CODE": "00001",
                                    "REPORT_DATE": "2026-06-30",
                                    "TOTAL_MARKET_CAP": 100.0,
                                }
                            ],
                        }
                    }
                )
            return FakeResponse(
                {
                    "result": {
                        "pages": 3,
                        "data": [
                            {
                                "SECURITY_CODE": "00002",
                                "REPORT_DATE": "2026-06-30",
                                "TOTAL_MARKET_CAP": 200.0,
                            }
                        ],
                    }
                }
            )

    monkeypatch.setattr(f10, "_session", lambda: FakeSession())

    result = f10.fetch_indicators(["00001", "00002"], today="2026-12-28", workers=1)

    assert pages == ["1", "2"]
    assert result["00001"]["market_cap"] == pytest.approx(100.0)
    assert result["00002"]["market_cap"] == pytest.approx(200.0)


def test_f10_balance_params_parse_and_group(monkeypatch: pytest.MonkeyPatch) -> None:
    params = f10.balance_params("2026-06-30", ["00001"], page=1)
    assert params["reportName"] == f10.BALANCE_REPORT
    assert params["filter"] == '(SECUCODE in ("00001.HK"))(REPORT_DATE=\'2026-06-30\')'
    assert params["pageSize"] == "2000"
    assert params["sortTypes"] == "1"

    rows = [
        {
            "SECURITY_CODE": "00001",
            "REPORT_DATE": "2026-06-30 00:00:00",
            "STD_ITEM_CODE": "004002010",
            "STD_ITEM_NAME": "现金及等价物",
            "AMOUNT": 12.5,
        },
        {
            "SECURITY_CODE": "00001",
            "REPORT_DATE": "2026-06-30 00:00:00",
            "STD_ITEM_CODE": "004002010",
            "STD_ITEM_NAME": "现金及等价物",
            "AMOUNT": None,
        },
        {
            "SECURITY_CODE": "00001",
            "REPORT_DATE": "2026-06-30 00:00:00",
            "STD_ITEM_CODE": "004002999",
            "STD_ITEM_NAME": "流动资产",
            "AMOUNT": None,
        },
    ]
    parsed = f10.parse_balance_rows(rows)
    assert parsed["00001"]["2026-06-30"]["004002010"]["amount"] == pytest.approx(12.5)
    assert parsed["00001"]["2026-06-30"]["004002999"]["amount"] is None

    captured: list[dict[str, str]] = []

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"result": {"pages": 1, "data": rows[:1]}}

    class FakeSession:
        def get(self, url: str, **kwargs: Any) -> FakeResponse:
            captured.append(dict(kwargs["params"]))
            return FakeResponse()

    monkeypatch.setattr(f10, "_session", lambda: FakeSession())
    grouped = f10.fetch_balances({"2026-06-30": ["00001"]}, workers=1)
    assert captured[0]["reportName"] == f10.BALANCE_REPORT
    assert captured[0]["filter"] == '(SECUCODE in ("00001.HK"))(REPORT_DATE=\'2026-06-30\')'
    assert grouped["00001"]["2026-06-30"]["004002010"]["amount"] == pytest.approx(12.5)


def test_fetch_balances_records_empty_and_failed_chunks_without_aborting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_get_json(session: Any, params: dict[str, str]) -> dict[str, Any]:
        filt = params["filter"]
        if "2026-06-30" in filt:
            return {"result": {"pages": 1, "data": []}}
        if "2026-09-30" in filt:
            raise RuntimeError("东财 F10 请求失败：返回数据为空")
        return {
            "result": {
                "pages": 1,
                "data": [
                    {
                        "SECURITY_CODE": "00003",
                        "REPORT_DATE": "2026-12-31 00:00:00",
                        "STD_ITEM_CODE": "004002010",
                        "STD_ITEM_NAME": "现金及等价物",
                        "AMOUNT": 5.0,
                    }
                ],
            }
        }

    monkeypatch.setattr(f10, "_get_json", fake_get_json)
    failures: list[dict[str, Any]] = []
    grouped = f10.fetch_balances(
        {
            "2026-06-30": ["00001"],
            "2026-09-30": ["00002"],
            "2026-12-31": ["00003"],
        },
        workers=1,
        failures=failures,
    )

    assert set(grouped) == {"00003"}
    assert grouped["00003"]["2026-12-31"]["004002010"]["amount"] == pytest.approx(5.0)
    by_date = {item["report_date"]: item for item in failures}
    assert set(by_date) == {"2026-06-30", "2026-09-30"}
    assert by_date["2026-06-30"]["codes"] == ["00001"]
    assert "空" in by_date["2026-06-30"]["reason"]
    assert by_date["2026-09-30"]["codes"] == ["00002"]
    assert "返回数据为空" in by_date["2026-09-30"]["reason"]


def test_f10_report_lists_and_profiles_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "result": {
            "data": [
                {
                    "REPORT_LIST": [
                        {
                            "REPORT_DATE": "2026-06-30 00:00:00",
                            "REPORT_TYPE": "中报",
                            "CURRENCY": "港元",
                        },
                        {
                            "REPORT_DATE": "2025-12-31 00:00:00",
                            "REPORT_TYPE": "年报",
                            "CURRENCY": "人民币",
                        },
                    ]
                }
            ]
        }
    }
    items = f10.parse_report_list_payload(payload)
    assert items[0] == {
        "report_date": "2026-06-30",
        "report_type": "中报",
        "currency": "HKD",
        "currency_raw": "港元",
        "fiscal_year": "",
        "start_date": "",
    }
    assert items[1]["currency"] == "CNY"
    assert f10.report_list_params("00700")["reportName"] == f10.REPORT_LIST_REPORT
    assert f10.report_list_params("00700")["filter"] == '(SECUCODE="00700.HK")'

    security = f10.parse_security_profiles(
        [
            {
                "SECURITY_CODE": "00909",
                "SECURITY_NAME_ABBR": "明源云",
                "SECURITY_TYPE": "非H股",
                "LISTING_DATE": "2020-09-25 00:00:00",
                "BOARD": "主板",
                "GANGGUTONGBIAODISHEN": "否",
                "GANGGUTONGBIAODIHU": "否",
            },
            {
                "SECURITY_CODE": "08341",
                "BOARD": "创业板",
                "GANGGUTONGBIAODISHEN": "是",
            },
        ]
    )
    assert security["00909"]["board"] == "主板"
    assert security["00909"]["connect"] is False
    assert security["08341"]["board"] == "GEM"
    assert security["08341"]["connect"] is True

    org = f10.parse_org_profiles(
        [
            {
                "SECURITY_CODE": "00909",
                "ORG_NAME": "明源云集团控股有限公司",
                "BELONG_INDUSTRY": "软件服务",
                "ACCOUNT_FIRM": "罗兵咸永道会计师事务所",
                "MAIN_BUSINESS": "软件服务",
                "YEAR_SETTLE_DAY": "12-31",
            }
        ]
    )
    assert org["00909"]["industry_l1"] == "软件服务"
    assert org["00909"]["auditor"] == "罗兵咸永道会计师事务所"
    assert org["00909"]["fiscal_year_end"] == "12-31"
    assert "ACCOUNT_FIRM" in f10.org_profile_params(["00909"])["columns"]
    assert "BOARD" in f10.security_info_params(["00909"])["columns"]


def _quote(code: str, name: str, price: float, volume: float, amount: float, day: str) -> Any:
    return {
        "code": code,
        "name": name,
        "price": price,
        "volume": volume,
        "amount": amount,
        "trade_date": day,
    }


def _fake_universe(rows: list[dict[str, Any]]) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "code": row["code"],
                "name": row["name"],
                "price": row["price"],
                "change_pct": 0.0,
                "volume": row["volume"],
                "amount": row["amount"],
                "trade_date": row["trade_date"],
            }
            for row in rows
        ]
    )


def test_sync_hk_fundamentals_end_to_end_and_reuse(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = _session(tmp_path)
    frame = _fake_universe(
        [
            _quote("00001", "甲物业", 10.0, 1000.0, 100000.0, "2026-12-28"),
            _quote("00002", "乙银行", 1.0, 500.0, 500.0, "2026-12-28"),
            _quote("00003", "丙优先股", 0.5, 0.0, 0.0, "2026-12-28"),
        ]
    )
    indicators = {
        "00001": _indicator(),
        "00002": _indicator(
            code="00002",
            market_cap=784_000_000.0,
            issued_shares=100_000_000.0,
            report_date="2025-12-31",
            report_type="2026年年报",
        ),
    }
    report_lists = {
        "00001": [
            {"report_date": "2026-06-30", "report_type": "中报", "currency": "HKD"},
            {"report_date": "2025-12-31", "report_type": "年报", "currency": "HKD"},
        ],
        "00002": [
            {"report_date": "2025-12-31", "report_type": "年报", "currency": "CNY"},
        ],
        "00003": [],
    }
    balances_data: dict[tuple[str, str], dict[str, Any]] = {
        ("00001", "2026-06-30"): _raw_items(
            **{
                hkf.ITEM_CURRENT_ASSETS: 600_000_000.0,
                hkf.ITEM_TOTAL_LIABILITIES: 200_000_000.0,
                hkf.ITEM_CASH_EQ: 100_000_000.0,
                hkf.ITEM_ST_DEPOSITS: 50_000_000.0,
                hkf.ITEM_ST_INVESTMENTS: 10_000_000.0,
                hkf.ITEM_RECEIVABLES: 80_000_000.0,
                hkf.ITEM_INVENTORY: 20_000_000.0,
                hkf.ITEM_DEV_PROPERTIES: 10_000_000.0,
                hkf.ITEM_EQUITY: 500_000_000.0,
                "004011010": 100_000_000.0,
            }
        ),
        ("00001", "2025-12-31"): _raw_items(
            **{
                hkf.ITEM_CURRENT_ASSETS: 550_000_000.0,
                hkf.ITEM_TOTAL_LIABILITIES: 180_000_000.0,
                hkf.ITEM_CASH_EQ: 90_000_000.0,
                hkf.ITEM_EQUITY: 480_000_000.0,
            }
        ),
        ("00001", "2026-09-30"): _raw_items(
            **{
                hkf.ITEM_CURRENT_ASSETS: 650_000_000.0,
                hkf.ITEM_TOTAL_LIABILITIES: 210_000_000.0,
                hkf.ITEM_CASH_EQ: 120_000_000.0,
                hkf.ITEM_EQUITY: 520_000_000.0,
            }
        ),
        ("00002", "2025-12-31"): {
            hkf.ITEM_CURRENT_ASSETS: {"name": "流动资产", "amount": 1000.0},
            hkf.ITEM_TOTAL_LIABILITIES: {"name": "总负债", "amount": 400.0},
            hkf.ITEM_CASH_EQ: {"name": "现金", "amount": 300.0},
            hkf.ITEM_EQUITY: {"name": "权益", "amount": 700.0},
            "004011010": {"name": "短期贷款", "amount": 100.0},
        },
    }
    balance_calls: list[dict[str, list[str]]] = []

    def fake_balances(
        date_groups: dict[str, list[str]],
        workers: int = 4,
        failures: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        balance_calls.append({key: sorted(value) for key, value in date_groups.items()})
        out: dict[str, Any] = {}
        for report_date, codes in date_groups.items():
            for code in codes:
                items = balances_data.get((code, report_date))
                if items is not None:
                    out.setdefault(code, {})[report_date] = items
        return out

    monkeypatch.setattr(f10, "fetch_indicators", lambda codes, today=None, workers=4: indicators)
    monkeypatch.setattr(f10, "fetch_report_lists", lambda codes, workers=8: report_lists)
    monkeypatch.setattr(f10, "fetch_balances", fake_balances)
    monkeypatch.setattr(
        f10,
        "fetch_security_profiles",
        lambda codes, workers=4: {
            "00001": {
                "name": "甲物业",
                "security_type": "非H股",
                "listing_date": "2001-01-16",
                "board": "主板",
                "connect": False,
                "trade_unit": 1000,
            },
            "00002": {
                "name": "乙银行",
                "security_type": "H股",
                "listing_date": "2005-01-16",
                "board": "GEM",
                "connect": True,
                "trade_unit": 1000,
            },
            "00003": {
                "name": "丙优先股",
                "security_type": "非H股",
                "listing_date": "2020-01-16",
                "board": "主板",
                "connect": False,
                "trade_unit": 1000,
            },
        },
    )
    monkeypatch.setattr(
        f10,
        "fetch_org_profiles",
        lambda codes, workers=4: {
            "00001": {
                "org_name": "甲物业集团",
                "industry_l1": "地产",
                "auditor": "安永",
                "main_business": "主要从事物业管理服务",
                "fiscal_year_end": "12-31",
            },
            "00002": {
                "org_name": "乙银行集团",
                "industry_l1": "银行",
                "auditor": "德勤",
                "main_business": "银行业务",
                "fiscal_year_end": "12-31",
            },
            "00003": {
                "org_name": "丙集团",
                "industry_l1": "软件服务",
                "auditor": "",
                "main_business": "软件",
                "fiscal_year_end": "12-31",
            },
        },
    )
    rate = {"value": FX_RATE, "date": "2026-12-24"}
    monkeypatch.setattr(hkf, "cny_hkd_rate", lambda: (rate["value"], rate["date"]))
    tencent_points = [
        (f"2026-11-{day:02d}", float(day) * 1000.0) for day in range(2, 27)
    ]
    monkeypatch.setattr(
        hkf,
        "_fetch_tencent_points",
        lambda codes, workers=5: {code: tencent_points for code in codes},
    )
    from stock_agent import screener

    panel_calls: list[tuple[list[str], bool]] = []

    def fake_panel_sync(
        codes: list[str], *, force: bool = False
    ) -> dict[str, dict[str, Any]]:
        panel_calls.append((list(codes), force))
        return {"00001": {}}

    monkeypatch.setattr(screener, "_sync_hk_fundamentals", fake_panel_sync)

    stats = hkf.sync_hk_fundamentals(
        db, frame=frame, today=date(2026, 12, 28), refresh_panel=True
    )

    assert stats["universe"] == 3
    assert stats["trade_date"] == "2026-12-28"
    assert stats["balance_rows"] == 3
    assert stats["market_rows"] == 3
    assert panel_calls == [(["00001", "00002", "00003"], True)]
    assert stats["panel_fundamentals"] == 1
    assert balance_calls == [
        {"2025-12-31": ["00001", "00002"], "2026-06-30": ["00001"]}
    ]

    metas = {row.code: row for row in db.scalars(select(HKSecurityMeta)).all()}
    assert set(metas) == {"00001", "00002", "00003"}
    assert metas["00001"].name == "甲物业"
    assert metas["00001"].sector_group == "property_mgmt"
    assert metas["00002"].sector_group == "financial"
    assert metas["00002"].board == "GEM"
    assert metas["00002"].connect is True
    assert metas["00003"].data_flags == ["no_indicator", "no_balance"]
    assert metas["00002"].data_flags == ["market_cap_mismatch"]
    assert metas["00001"].shares_issued == pytest.approx(100_000_000.0)
    assert metas["00001"].shares_asof == "2026-12-28"

    industries = {
        row.code: row for row in db.scalars(select(SecurityIndustry)).all()
    }
    assert {code: row.level1 for code, row in industries.items()} == {
        "00001": "地产",
        "00002": "银行",
        "00003": "软件服务",
    }

    balances = {
        (row.code, row.report_date): row
        for row in db.scalars(select(HKBalanceSnapshot)).all()
    }
    assert set(balances) == {
        ("00001", "2026-06-30"),
        ("00001", "2025-12-31"),
        ("00002", "2025-12-31"),
    }
    latest_01 = balances[("00001", "2026-06-30")]
    assert latest_01.report_type == "2026年中报"
    assert latest_01.statement_currency == "HKD"
    assert latest_01.fx_rate == pytest.approx(1.0)
    assert latest_01.ncav == pytest.approx(400_000_000.0)
    assert latest_01.cash_eq == pytest.approx(100_000_000.0)
    assert latest_01.total_debt_like == pytest.approx(100_000_000.0)
    assert latest_01.net_cash_strict == pytest.approx(0.0)
    assert latest_01.net_cash_broad == pytest.approx(60_000_000.0)
    expected_adj = (
        160_000_000
        + 0.7 * 80_000_000
        + 0.5 * 20_000_000
        + 0.3 * 10_000_000
        - 200_000_000
    )
    assert latest_01.adj_ncav == pytest.approx(expected_adj)
    assert balances[("00001", "2025-12-31")].report_type == "年报"
    cny = balances[("00002", "2025-12-31")]
    assert cny.statement_currency == "CNY"
    assert cny.fx_rate == pytest.approx(FX_RATE)
    assert cny.ncav == pytest.approx(600.0 * FX_RATE)
    assert cny.cash_eq == pytest.approx(300.0 * FX_RATE)

    markets = {
        (row.code, row.trade_date): row
        for row in db.scalars(select(HKMarketSnapshot)).all()
    }
    m1 = markets[("00001", "2026-12-28")]
    assert m1.market_cap_check == "ok"
    assert m1.cap_ratio == pytest.approx(1.0)
    assert m1.pb_self == pytest.approx(1_000_000_000.0 / 500_000_000.0)
    assert m1.mc_to_ncav == pytest.approx(2.5)
    assert m1.stale_days == 181
    assert m1.is_fresh is True
    assert m1.adt20_source == "tencent"
    assert m1.adt20_days == 20
    assert m1.adt20 == pytest.approx(sum(float(d) * 1000.0 for d in range(7, 27)) / 20)
    assert m1.report_date_used == "2026-06-30"
    assert m1.quality_flags == []
    m2 = markets[("00002", "2026-12-28")]
    assert m2.market_cap_check == "fail"
    assert "market_cap_mismatch" in m2.quality_flags
    assert m2.pb_self == pytest.approx(784_000_000.0 / (700.0 * FX_RATE))
    m3 = markets[("00003", "2026-12-28")]
    assert m3.market_cap_check == "missing"
    assert m3.quality_flags == ["no_indicator", "missing_shares", "no_balance"]

    # 第二次：新增最新期 2026-09-30；已有快照从 payload 重算不重拉；汇率变化要反映到 CNY 报表
    frame2 = _fake_universe(
        [
            _quote("00001", "甲物业", 10.5, 1000.0, 105000.0, "2026-12-29"),
            _quote("00002", "乙银行", 1.0, 500.0, 500.0, "2026-12-29"),
            _quote("00003", "丙优先股", 0.5, 0.0, 0.0, "2026-12-29"),
        ]
    )
    indicators["00001"] = _indicator(report_date="2026-09-30", report_type="2026年三季报")
    report_lists["00001"] = [
        {"report_date": "2026-09-30", "report_type": "三季报", "currency": "HKD"},
        {"report_date": "2026-06-30", "report_type": "中报", "currency": "HKD"},
        {"report_date": "2025-12-31", "report_type": "年报", "currency": "HKD"},
    ]
    rate["value"] = 1.2
    rate["date"] = "2026-12-29"
    balance_calls.clear()

    hkf.sync_hk_fundamentals(db, frame=frame2, today=date(2026, 12, 29))

    assert balance_calls == [{"2026-09-30": ["00001"]}]
    balances2 = {
        (row.code, row.report_date): row
        for row in db.scalars(select(HKBalanceSnapshot)).all()
    }
    assert set(balances2) == {
        ("00001", "2026-09-30"),
        ("00001", "2025-12-31"),
        ("00002", "2025-12-31"),
    }
    assert balances2[("00001", "2025-12-31")].ncav == pytest.approx(370_000_000.0)
    assert balances2[("00001", "2026-09-30")].fx_rate == pytest.approx(1.0)
    rebuilt_cny = balances2[("00002", "2025-12-31")]
    assert rebuilt_cny.fx_rate == pytest.approx(1.2)
    assert rebuilt_cny.fx_date == "2026-12-29"
    assert rebuilt_cny.ncav == pytest.approx(720.0)
    markets2 = {
        (row.code, row.trade_date): row
        for row in db.scalars(select(HKMarketSnapshot)).all()
    }
    assert ("00001", "2026-12-29") in markets2
    assert markets2[("00001", "2026-12-29")].pb_self == pytest.approx(
        1_000_000_000.0 / 520_000_000.0
    )
    assert markets2[("00001", "2026-12-29")].report_date_used == "2026-09-30"
    assert markets2[("00001", "2026-12-29")].stale_days == 90

    # 第三次：同一交易日/同一报告期重复执行应幂等，不重拉、不增删行、数值不变
    balance_calls.clear()
    stats3 = hkf.sync_hk_fundamentals(db, frame=frame2, today=date(2026, 12, 29))
    assert balance_calls == []
    assert stats3["balance_reused"] == 3
    assert stats3["balance_rows"] == 3
    assert stats3["market_rows"] == 3
    balances3 = {
        (row.code, row.report_date): row
        for row in db.scalars(select(HKBalanceSnapshot)).all()
    }
    assert set(balances3) == set(balances2)
    assert balances3[("00002", "2025-12-31")].fx_rate == pytest.approx(1.2)
    markets3 = {
        (row.code, row.trade_date): row
        for row in db.scalars(select(HKMarketSnapshot)).all()
    }
    assert set(markets3) == set(markets2)
    assert markets3[("00001", "2026-12-29")].pb_self == pytest.approx(
        markets2[("00001", "2026-12-29")].pb_self
    )
    db.close()


def test_sync_prunes_market_snapshots_to_sixty_days(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = _session(tmp_path)
    old_dates = [f"2026-09-{day:02d}" for day in range(1, 31)] + [
        f"2026-10-{day:02d}" for day in range(1, 31)
    ]
    for day in old_dates:
        db.add(
            HKMarketSnapshot(
                code="00001",
                trade_date=day,
                price=1.0,
                amount=10.0,
                quality_flags=[],
            )
        )
    db.commit()
    frame = _fake_universe(
        [_quote("00001", "甲", 1.0, 1.0, 10.0, "2026-12-28")]
    )
    monkeypatch.setattr(
        f10,
        "fetch_indicators",
        lambda codes, today=None, workers=4: {
            "00001": _indicator(code="00001", market_cap=100.0, issued_shares=100.0)
        },
    )
    monkeypatch.setattr(
        f10,
        "fetch_report_lists",
        lambda codes, workers=8: {"00001": []},
    )
    monkeypatch.setattr(
        f10, "fetch_balances", lambda date_groups, workers=4, failures=None: {}
    )
    monkeypatch.setattr(
        f10,
        "fetch_security_profiles",
        lambda codes, workers=4: {
            "00001": {
                "name": "甲",
                "security_type": "非H股",
                "listing_date": "2001-01-16",
                "board": "主板",
                "connect": False,
                "trade_unit": 100,
            }
        },
    )
    monkeypatch.setattr(
        f10,
        "fetch_org_profiles",
        lambda codes, workers=4: {
            "00001": {
                "org_name": "甲",
                "industry_l1": "软件服务",
                "auditor": "",
                "main_business": "",
                "fiscal_year_end": "12-31",
            }
        },
    )
    monkeypatch.setattr(hkf, "cny_hkd_rate", lambda: (1.0, "2026-12-28"))
    monkeypatch.setattr(
        hkf, "_fetch_tencent_points", lambda codes, workers=5: {code: [] for code in codes}
    )

    hkf.sync_hk_fundamentals(db, frame=frame, today=date(2026, 12, 28))

    dates = sorted(
        str(day)
        for day in db.scalars(select(HKMarketSnapshot.trade_date)).all()
    )
    assert len(dates) == 60
    assert dates[-1] == "2026-12-28"
    assert "2026-10-01" in dates
    # 预置 60 天 + 新增 12-28 共 61 个交易日：只裁掉最早 09-01，09-30 保留
    assert "2026-09-30" in dates
    assert "2026-09-01" not in dates
    db.close()


def test_sync_failure_keeps_old_snapshot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = _session(tmp_path)
    db.add(
        HKSecurityMeta(
            code="00001",
            name="旧名字",
            sector_group="other",
            sector_group_source="rule",
            data_flags=[],
        )
    )
    db.add(
        HKMarketSnapshot(
            code="00001",
            trade_date="2026-12-24",
            price=1.0,
            quality_flags=[],
        )
    )
    db.commit()
    frame = _fake_universe(
        [_quote("00001", "甲", 10.0, 1.0, 10.0, "2026-12-28")]
    )
    monkeypatch.setattr(
        f10,
        "fetch_indicators",
        lambda codes, today=None, workers=4: (_ for _ in ()).throw(RuntimeError("eastmoney down")),
    )

    with pytest.raises(RuntimeError, match="eastmoney down"):
        hkf.sync_hk_fundamentals(db, frame=frame, today=date(2026, 12, 28))

    meta = db.get(HKSecurityMeta, "00001")
    assert meta is not None and meta.name == "旧名字"
    market_rows = db.scalars(select(HKMarketSnapshot)).all()
    assert len(market_rows) == 1
    assert market_rows[0].trade_date == "2026-12-24"
    db.close()


def test_sync_partial_balance_failure_keeps_old_snapshot_and_other_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = _session(tmp_path)
    frame = _fake_universe(
        [
            _quote("00001", "甲", 10.0, 100.0, 1000.0, "2026-12-28"),
            _quote("00002", "乙", 2.0, 100.0, 200.0, "2026-12-28"),
        ]
    )
    old_snapshot = hkf.build_balance_snapshot(
        "00001",
        "2026-06-30",
        "2026年中报",
        _raw_items(),
        [{"report_date": "2026-06-30", "currency": "HKD"}],
        1.0,
        "2026-12-24",
    )
    db.add(HKBalanceSnapshot(**old_snapshot))
    db.commit()
    indicators = {
        "00001": _indicator(report_date="2026-09-30", report_type="2026年三季报"),
        "00002": _indicator(
            code="00002",
            market_cap=200_000_000.0,
            issued_shares=100_000_000.0,
            report_date="2026-06-30",
            report_type="2026年中报",
        ),
    }
    report_lists = {
        "00001": [
            {"report_date": "2026-09-30", "report_type": "三季报", "currency": "HKD"}
        ],
        "00002": [
            {"report_date": "2026-06-30", "report_type": "中报", "currency": "HKD"}
        ],
    }

    def fake_balances(
        date_groups: dict[str, list[str]],
        workers: int = 4,
        failures: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if "00002" in date_groups.get("2026-06-30", []):
            out["00002"] = {"2026-06-30": _raw_items()}
        return out

    monkeypatch.setattr(
        f10, "fetch_indicators", lambda codes, today=None, workers=4: indicators
    )
    monkeypatch.setattr(f10, "fetch_report_lists", lambda codes, workers=8: report_lists)
    monkeypatch.setattr(f10, "fetch_balances", fake_balances)
    monkeypatch.setattr(
        f10,
        "fetch_security_profiles",
        lambda codes, workers=4: {
            code: {
                "name": "甲" if code == "00001" else "乙",
                "security_type": "非H股",
                "listing_date": "2001-01-16",
                "board": "主板",
                "connect": False,
                "trade_unit": 100,
            }
            for code in codes
        },
    )
    monkeypatch.setattr(
        f10,
        "fetch_org_profiles",
        lambda codes, workers=4: {
            code: {
                "org_name": "甲集团" if code == "00001" else "乙集团",
                "industry_l1": "软件服务",
                "auditor": "",
                "main_business": "",
                "fiscal_year_end": "12-31",
            }
            for code in codes
        },
    )
    monkeypatch.setattr(hkf, "cny_hkd_rate", lambda: (1.0, "2026-12-28"))
    monkeypatch.setattr(
        hkf,
        "_fetch_tencent_points",
        lambda codes, workers=5: {code: [] for code in codes},
    )

    stats = hkf.sync_hk_fundamentals(db, frame=frame, today=date(2026, 12, 28))

    assert stats["balance_failed"] == 1
    assert stats["balance_failures"] == [
        {
            "code": "00001",
            "report_date": "2026-09-30",
            "reason": "未取到该期资产负债表",
        }
    ]
    assert stats["balance_rows"] == 1
    balances = {
        (row.code, row.report_date): row
        for row in db.scalars(select(HKBalanceSnapshot)).all()
    }
    assert set(balances) == {("00001", "2026-06-30"), ("00002", "2026-06-30")}
    assert balances[("00001", "2026-06-30")].ncav == pytest.approx(600.0)
    assert balances[("00002", "2026-06-30")].ncav == pytest.approx(600.0)
    markets = {
        (row.code, row.trade_date): row
        for row in db.scalars(select(HKMarketSnapshot)).all()
    }
    assert markets[("00001", "2026-12-28")].report_date_used == "2026-06-30"
    assert markets[("00001", "2026-12-28")].stale_days == 181
    assert markets[("00002", "2026-12-28")].report_date_used == "2026-06-30"
    db.close()


def test_sync_balance_period_failure_keeps_old_snapshot_and_records_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = _session(tmp_path)
    db.add(
        HKSecurityMeta(
            code="00001",
            name="甲",
            sector_group="other",
            sector_group_source="rule",
            data_flags=[],
        )
    )
    old_snapshot = hkf.build_balance_snapshot(
        "00001",
        "2025-12-31",
        "2025年年报",
        _raw_items(),
        [{"report_date": "2025-12-31", "currency": "HKD"}],
        1.0,
        "2025-12-31",
    )
    old_snapshot["ncav"] = 999.0
    old_snapshot["payload"] = {"items": None}
    db.add(HKBalanceSnapshot(**old_snapshot))
    db.commit()
    frame = _fake_universe(
        [_quote("00001", "甲", 10.0, 100.0, 1000.0, "2026-12-28")]
    )
    indicators = {
        "00001": _indicator(report_date="2026-09-30", report_type="2026年三季报")
    }
    report_lists = {
        "00001": [
            {"report_date": "2026-09-30", "report_type": "三季报", "currency": "HKD"},
            {"report_date": "2025-12-31", "report_type": "年报", "currency": "HKD"},
        ]
    }

    def fake_balances(
        date_groups: dict[str, list[str]],
        workers: int = 4,
        failures: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        assert set(date_groups) == {"2026-09-30", "2025-12-31"}
        if failures is not None:
            failures.append(
                {
                    "report_date": "2025-12-31",
                    "codes": ["00001"],
                    "reason": "东财 F10 请求失败：返回数据为空",
                }
            )
        return {
            "00001": {
                "2026-09-30": _raw_items(
                    **{
                        hkf.ITEM_CURRENT_ASSETS: 500.0,
                        hkf.ITEM_TOTAL_LIABILITIES: 100.0,
                        hkf.ITEM_CASH_EQ: 50.0,
                        hkf.ITEM_EQUITY: 400.0,
                    }
                )
            }
        }

    monkeypatch.setattr(
        f10, "fetch_indicators", lambda codes, today=None, workers=4: indicators
    )
    monkeypatch.setattr(f10, "fetch_report_lists", lambda codes, workers=8: report_lists)
    monkeypatch.setattr(f10, "fetch_balances", fake_balances)
    monkeypatch.setattr(hkf, "cny_hkd_rate", lambda: (1.0, "2026-12-28"))
    monkeypatch.setattr(
        hkf,
        "_fetch_tencent_points",
        lambda codes, workers=5: {code: [] for code in codes},
    )

    stats = hkf.sync_hk_fundamentals(db, frame=frame, today=date(2026, 12, 28))

    balances = {
        (row.code, row.report_date): row
        for row in db.scalars(select(HKBalanceSnapshot)).all()
    }
    assert set(balances) == {("00001", "2025-12-31"), ("00001", "2026-09-30")}
    assert balances[("00001", "2025-12-31")].ncav == pytest.approx(999.0)
    assert balances[("00001", "2026-09-30")].ncav == pytest.approx(400.0)
    assert stats["balance_failed"] == 1
    assert stats["balance_failures"] == [
        {
            "code": "00001",
            "report_date": "2025-12-31",
            "reason": "东财 F10 请求失败：返回数据为空",
        }
    ]
    db.close()


def test_sync_job_continues_and_keeps_old_snapshots_when_all_balances_fail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'job.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with factory() as seed:
        seed.add(
            HKSecurityMeta(
                code="00001",
                name="甲",
                sector_group="other",
                sector_group_source="rule",
                data_flags=[],
            )
        )
        old_snapshot = hkf.build_balance_snapshot(
            "00001",
            "2026-06-30",
            "2026年中报",
            _raw_items(),
            [{"report_date": "2026-06-30", "currency": "HKD"}],
            1.0,
            "2026-06-30",
        )
        old_snapshot["ncav"] = 888.0
        seed.add(HKBalanceSnapshot(**old_snapshot))
        seed.commit()
    frame = _fake_universe(
        [_quote("00001", "甲", 10.0, 100.0, 1000.0, "2026-12-28")]
    )
    indicators = {
        "00001": _indicator(report_date="2026-09-30", report_type="2026年三季报")
    }
    report_lists = {
        "00001": [
            {"report_date": "2026-09-30", "report_type": "三季报", "currency": "HKD"}
        ]
    }

    def fake_balances(
        date_groups: dict[str, list[str]],
        workers: int = 4,
        failures: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        assert set(date_groups) == {"2026-09-30"}
        if failures is not None:
            failures.append(
                {
                    "report_date": "2026-09-30",
                    "codes": ["00001"],
                    "reason": "东财 F10 请求失败：返回数据为空",
                }
            )
        return {}

    monkeypatch.setattr(hkf, "init_db", lambda: None)
    monkeypatch.setattr(hkf, "SessionLocal", factory)
    monkeypatch.setattr(hk, "hk_universe", lambda: frame)
    monkeypatch.setattr(
        f10, "fetch_indicators", lambda codes, today=None, workers=4: indicators
    )
    monkeypatch.setattr(f10, "fetch_report_lists", lambda codes, workers=8: report_lists)
    monkeypatch.setattr(f10, "fetch_balances", fake_balances)
    monkeypatch.setattr(hkf, "cny_hkd_rate", lambda: (1.0, "2026-12-28"))
    monkeypatch.setattr(
        hkf,
        "_fetch_tencent_points",
        lambda codes, workers=5: {code: [] for code in codes},
    )
    from stock_agent import screener

    panel_calls: list[tuple[list[str], bool]] = []

    def fake_panel_sync(
        codes: list[str], *, force: bool = False
    ) -> dict[str, dict[str, Any]]:
        panel_calls.append((list(codes), force))
        return {"00001": {}}

    monkeypatch.setattr(screener, "_sync_hk_fundamentals", fake_panel_sync)

    result = hkf.run_hk_fundamentals_sync_job()

    assert "error" not in result
    assert result["balance_rows"] == 0
    assert result["balance_failed"] == 1
    assert result["panel_fundamentals"] == 1
    assert panel_calls == [(["00001"], True)]
    assert result["balance_failures"] == [
        {
            "code": "00001",
            "report_date": "2026-09-30",
            "reason": "东财 F10 请求失败：返回数据为空",
        }
    ]
    with factory() as check:
        balances = {
            row.report_date: row
            for row in check.scalars(select(HKBalanceSnapshot)).all()
        }
        assert set(balances) == {"2026-06-30"}
        assert balances["2026-06-30"].ncav == pytest.approx(888.0)
        markets = list(check.scalars(select(HKMarketSnapshot)).all())
        assert len(markets) == 1
        assert markets[0].report_date_used == "2026-06-30"


def test_sync_job_wrappers_isolate_init_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(hkf, "init_db", boom)

    assert hkf.run_hk_meta_sync_job() == {"error": "同步失败"}
    assert hkf.run_hk_fundamentals_sync_job() == {"error": "同步失败"}


def test_sync_job_wrappers_isolate_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    closed: list[bool] = []

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(hkf, "init_db", lambda: None)
    monkeypatch.setattr(hkf, "SessionLocal", lambda: _dummy_factory(closed))
    monkeypatch.setattr(hkf, "sync_hk_meta", boom)
    monkeypatch.setattr(hkf, "sync_hk_fundamentals", boom)

    assert hkf.run_hk_meta_sync_job() == {"error": "同步失败"}
    assert hkf.run_hk_fundamentals_sync_job() == {"error": "同步失败"}
    assert closed == [True, True]


def test_sync_job_wrapper_refreshes_panel_fundamentals(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    closed: list[bool] = []

    def fake_sync(db: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"universe": 1}

    monkeypatch.setattr(hkf, "init_db", lambda: None)
    monkeypatch.setattr(hkf, "SessionLocal", lambda: _dummy_factory(closed))
    monkeypatch.setattr(hkf, "sync_hk_fundamentals", fake_sync)

    assert hkf.run_hk_fundamentals_sync_job() == {"universe": 1}
    assert calls == [{"refresh_panel": True}]
    assert closed == [True]


def _dummy_factory(closed: list[bool]) -> Any:
    class DummyDB:
        def close(self) -> None:
            closed.append(True)

    return DummyDB()


def test_ensure_schema_creates_hk_tables(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'schema.db'}")
    ensure_schema(engine)
    tables = set(inspect(engine).get_table_names())
    assert {"hk_security_meta", "hk_balance_snapshots", "hk_market_snapshots"} <= tables


def test_sina_universe_frame_exposes_trade_date() -> None:
    rows = [
        {
            "symbol": "00700",
            "name": "腾讯控股",
            "lasttrade": "349.4",
            "changepercent": "0.5",
            "volume": "1000",
            "amount": "349400",
            "ticktime": "2026/12/24 12:08:56",
        }
    ]
    frame = hk.sina_rows_to_frame(rows)
    assert frame.loc[0, "trade_date"] == "2026-12-24"
