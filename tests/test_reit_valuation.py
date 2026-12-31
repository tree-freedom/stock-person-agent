"""公募 REIT 按假设算账内核（reit_valuation）的回归测试。

口径（与模块文档一致）：买入后持有、中途不卖、每年年末折现，最后一年可额外填入
残值/退出价（默认 0），不算手续费和税。利率参数用百分数（7.0 表示 7%，
0.51 表示 0.51%）；金额中间不取整，最后保留两位、四舍五入。
"""

from __future__ import annotations

import math

import pytest

from stock_agent.reit_valuation import (
    MAX_HORIZON_YEARS,
    CashflowScenario,
    PriceRange,
    ReitValuationError,
    max_price_for_target_return,
    present_value,
    price_range,
    round_money,
    sensitivity_after_removing,
    solve_irr,
    summarize_scenario,
    summarize_scenarios,
)


def test_normalize_reit_code_recognizes_shenzhen_180_181() -> None:
    from stock_agent.reit_registry import normalize_reit_code

    assert normalize_reit_code("508001") == ("A", "508001", "508001.SH")
    assert normalize_reit_code("180201") == ("A", "180201", "180201.SZ")
    assert normalize_reit_code("sz181002") == ("A", "181002", "181002.SZ")


YEARS = (2027, 2028, 2029, 2030, 2031)

# 508001 五档每份现金流（元），逐年一串数字，不是分流比例套公式算的
SCENARIO_CASHFLOWS = {
    "基准": (1.17, 0.82, 0.82, 0.656, 0.656),
    "乐观": (1.117, 0.767, 0.767, 0.614, 0.614),
    "中性": (1.08, 0.73, 0.73, 0.58, 0.58),
    "悲观": (1.024, 0.674, 0.674, 0.539, 0.539),
    "极端": (0.806, 0.456, 0.456, 0.365, 0.365),
}


def _scenarios() -> list[CashflowScenario]:
    return [
        CashflowScenario(name, YEARS, cashflows)
        for name, cashflows in SCENARIO_CASHFLOWS.items()
    ]


def test_scenario_keeps_explicit_yearly_series() -> None:
    scenario = CashflowScenario("中性", list(YEARS), list(SCENARIO_CASHFLOWS["中性"]))
    assert scenario.years == YEARS
    assert scenario.cashflows == SCENARIO_CASHFLOWS["中性"]
    assert scenario.terminal_value == 0.0


def test_terminal_value_is_added_to_last_year_and_discounted() -> None:
    # 1 元、1 元年末各一笔 + 最后一年额外回收 2 元，按 10% 折现：
    # 1/1.1 + 3/1.21 = 0.9090909 + 2.4793388 = 3.3884 → 3.39
    assert present_value(
        (2027, 2028), (1.0, 1.0), 10.0, terminal_value=2.0
    ) == 3.39
    # 等价于把 2 元加到最后一年的现金流上
    assert present_value((2027, 2028), (1.0, 3.0), 10.0) == 3.39
    assert present_value((2027, 2028), (1.0, 1.0), 10.0) == 1.74


def test_summarize_scenario_with_terminal_value_matches_merged_cashflow() -> None:
    with_terminal = CashflowScenario("退出", (2027, 2028), (1.0, 1.0), 2.0)
    merged = CashflowScenario("退出", (2027, 2028), (1.0, 3.0))
    for target_returns in ((10.0,), (8.0, 10.0)):
        a = summarize_scenario(
            with_terminal,
            buy_price=2.0,
            target_returns=target_returns,
            discount_range=(7.0, 9.0),
        )
        b = summarize_scenario(
            merged,
            buy_price=2.0,
            target_returns=target_returns,
            discount_range=(7.0, 9.0),
        )
        assert a.present_value_range == b.present_value_range
        assert a.irr_percent == b.irr_percent
        assert a.target_prices == b.target_prices
        assert a.present_value_range.low == price_range(
            (2027, 2028), (1.0, 3.0), 7.0, 9.0
        ).low
        assert a.target_prices[0].max_price == max_price_for_target_return(
            (2027, 2028), (1.0, 3.0), target_returns[0]
        )
        assert a.irr_percent == solve_irr((2027, 2028), (1.0, 3.0), 2.0)


def test_negative_or_non_finite_terminal_value_is_rejected() -> None:
    with pytest.raises(ReitValuationError, match="最后一年额外回收"):
        present_value(YEARS, SCENARIO_CASHFLOWS["中性"], 8.0, terminal_value=-0.1)
    with pytest.raises(ReitValuationError, match="最后一年额外回收"):
        CashflowScenario("中性", YEARS, SCENARIO_CASHFLOWS["中性"], math.nan)
    with pytest.raises(ReitValuationError, match="最后一年额外回收"):
        CashflowScenario("中性", YEARS, SCENARIO_CASHFLOWS["中性"], math.inf)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("基准", 3.21),
        ("乐观", 3.03),
        ("中性", 2.89),
        ("悲观", 2.70),
        ("极端", 1.93),
    ],
)
def test_max_price_for_10pct_target_return(name: str, expected: float) -> None:
    price = max_price_for_target_return(YEARS, SCENARIO_CASHFLOWS[name], 10.0)
    assert price == expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("基准", 3.37),
        ("乐观", 3.17),
        ("中性", 3.03),
        ("悲观", 2.82),
        ("极端", 2.02),
    ],
)
def test_max_price_for_8pct_target_return(name: str, expected: float) -> None:
    price = max_price_for_target_return(YEARS, SCENARIO_CASHFLOWS[name], 8.0)
    assert price == expected


def test_irr_at_3_65_for_neutral_is_about_half_percent() -> None:
    rate = solve_irr(YEARS, SCENARIO_CASHFLOWS["中性"], 3.65)
    assert rate == pytest.approx(0.51, abs=0.005)


@pytest.mark.parametrize(
    ("name", "low", "high"),
    [
        # 调研稿写中性 2.95–3.09，差 0.01 属取整口径；这里以复算值
        # （7% 现值 3.09886 → 3.10，9% 现值 2.95679 → 2.96）为准。
        ("中性", 2.96, 3.10),
        ("极端", 1.97, 2.06),
    ],
)
def test_present_value_range_7_to_9_percent(name: str, low: float, high: float) -> None:
    result = price_range(YEARS, SCENARIO_CASHFLOWS[name])
    assert result == PriceRange(low=low, high=high)


def test_default_discount_range_is_7_to_9_percent() -> None:
    assert price_range(YEARS, SCENARIO_CASHFLOWS["中性"]) == price_range(
        YEARS, SCENARIO_CASHFLOWS["中性"], 7.0, 9.0
    )


def test_sensitivity_removing_2027_recovery_drops_threshold_by_about_0_32() -> None:
    result = sensitivity_after_removing(
        YEARS,
        SCENARIO_CASHFLOWS["中性"],
        year=2027,
        amount=0.35,
        target_return=10.0,
    )
    assert result.base_price == 2.89
    assert result.adjusted_price == 2.57
    # 去掉的 0.35 元按 10% 折现约 0.318 元，所以门槛价降约 0.32 元
    assert result.price_change == pytest.approx(-0.32, abs=0.005)
    assert result.base_price - result.adjusted_price == pytest.approx(0.32, abs=0.005)


def test_summarize_scenario_collects_range_irr_and_target_prices() -> None:
    scenario = CashflowScenario("中性", YEARS, SCENARIO_CASHFLOWS["中性"])
    summary = summarize_scenario(
        scenario,
        buy_price=3.65,
        target_returns=(8.0, 10.0),
        discount_range=(7.0, 9.0),
    )
    assert summary.name == "中性"
    assert summary.present_value_range == PriceRange(low=2.96, high=3.10)
    assert summary.irr_percent == pytest.approx(0.51, abs=0.005)
    assert [(item.target_return, item.max_price) for item in summary.target_prices] == [
        (8.0, 3.03),
        (10.0, 2.89),
    ]


def test_summarize_scenario_without_buy_price_has_no_irr() -> None:
    scenario = CashflowScenario("中性", YEARS, SCENARIO_CASHFLOWS["中性"])
    summary = summarize_scenario(scenario, target_returns=(10.0,))
    assert summary.irr_percent is None
    assert [(item.target_return, item.max_price) for item in summary.target_prices] == [
        (10.0, 2.89)
    ]


def test_summarize_scenarios_five_tiers_in_order() -> None:
    summaries = summarize_scenarios(
        _scenarios(),
        target_returns=(10.0,),
        discount_range=(7.0, 9.0),
    )
    assert [item.name for item in summaries] == ["基准", "乐观", "中性", "悲观", "极端"]
    assert [
        item.target_prices[0].max_price for item in summaries
    ] == [3.21, 3.03, 2.89, 2.70, 1.93]
    assert summaries[2].present_value_range == PriceRange(low=2.96, high=3.10)
    assert all(item.irr_percent is None for item in summaries)


def test_summarize_scenario_accepts_buy_price_for_each_tier() -> None:
    summaries = summarize_scenarios(
        _scenarios(),
        buy_price=3.65,
        target_returns=(10.0,),
    )
    neutral = next(item for item in summaries if item.name == "中性")
    assert neutral.irr_percent == pytest.approx(0.51, abs=0.005)
    # 其他档位在同一买入价下也算得出年化，不返回假数字
    assert all(item.irr_percent is not None for item in summaries)


def test_round_money_uses_half_up_and_keeps_intermediate_precision() -> None:
    assert round_money(2.675) == 2.68
    assert round_money(2.674) == 2.67
    assert round_money(-0.315) == -0.32


def test_present_value_discounts_year_end_from_first_year() -> None:
    # 100 元一年后到手，按 10% 折现是 90.909... → 90.91；中间不取整
    assert present_value((2027,), (100.0,), 10.0) == 90.91


def test_horizon_allows_50_years() -> None:
    years = list(range(2027, 2027 + MAX_HORIZON_YEARS))
    value = present_value(years, [1.0] * MAX_HORIZON_YEARS, 8.0)
    assert value > 0


def test_empty_input_is_rejected() -> None:
    with pytest.raises(ReitValuationError, match="不能为空"):
        present_value((), (), 8.0)
    with pytest.raises(ReitValuationError, match="不能为空"):
        CashflowScenario("中性", (), ())


def test_mismatched_years_and_cashflows_are_rejected() -> None:
    with pytest.raises(ReitValuationError, match="数量不一致"):
        present_value((2027, 2028), (1.0,), 8.0)


def test_years_must_be_strictly_increasing() -> None:
    with pytest.raises(ReitValuationError, match="严格递增"):
        present_value((2027, 2027, 2028), (1.0, 1.0, 1.0), 8.0)
    with pytest.raises(ReitValuationError, match="严格递增"):
        present_value((2028, 2027), (1.0, 1.0), 8.0)


def test_more_than_50_years_is_rejected() -> None:
    years = list(range(2027, 2027 + MAX_HORIZON_YEARS + 1))
    with pytest.raises(ReitValuationError, match="最多"):
        present_value(years, [1.0] * len(years), 8.0)


def test_yearly_non_integer_or_boolean_is_rejected() -> None:
    with pytest.raises(ReitValuationError, match="年份"):
        present_value((2027, 2028.5), (1.0, 1.0), 8.0)
    with pytest.raises(ReitValuationError, match="年份"):
        present_value((True, 2028), (1.0, 1.0), 8.0)


def test_all_non_positive_cashflows_are_rejected() -> None:
    with pytest.raises(ReitValuationError, match="全为非正"):
        present_value(YEARS, (0.0, 0.0, -1.0, 0.0, 0.0), 8.0)
    with pytest.raises(ReitValuationError, match="全为非正"):
        max_price_for_target_return(YEARS, (0.0, 0.0, 0.0, 0.0, 0.0), 10.0)


def test_non_finite_cashflow_is_rejected() -> None:
    with pytest.raises(ReitValuationError, match="有限数字"):
        present_value(YEARS, (math.nan, 0.73, 0.73, 0.58, 0.58), 8.0)
    with pytest.raises(ReitValuationError, match="有限数字"):
        present_value(YEARS, (math.inf, 0.73, 0.73, 0.58, 0.58), 8.0)


@pytest.mark.parametrize("rate", [-1.0, 0.0, 100.0, 150.0, math.nan, math.inf])
def test_unreasonable_discount_rate_is_rejected(rate: float) -> None:
    with pytest.raises(ReitValuationError, match="折现率"):
        present_value(YEARS, SCENARIO_CASHFLOWS["中性"], rate)


@pytest.mark.parametrize("rate", [-1.0, 0.0, 100.0, 150.0])
def test_unreasonable_target_return_is_rejected(rate: float) -> None:
    with pytest.raises(ReitValuationError, match="目标年化"):
        max_price_for_target_return(YEARS, SCENARIO_CASHFLOWS["中性"], rate)
    with pytest.raises(ReitValuationError, match="目标年化"):
        sensitivity_after_removing(
            YEARS, SCENARIO_CASHFLOWS["中性"], year=2027, amount=0.35, target_return=rate
        )


def test_invalid_discount_range_is_rejected() -> None:
    with pytest.raises(ReitValuationError, match="折现率区间"):
        price_range(YEARS, SCENARIO_CASHFLOWS["中性"], 9.0, 7.0)
    with pytest.raises(ReitValuationError, match="折现率"):
        price_range(YEARS, SCENARIO_CASHFLOWS["中性"], -1.0, 9.0)


@pytest.mark.parametrize("price", [0.0, -1.0, math.nan, math.inf])
def test_buy_price_must_be_positive(price: float) -> None:
    with pytest.raises(ReitValuationError, match="买入价"):
        solve_irr(YEARS, SCENARIO_CASHFLOWS["中性"], price)


def test_irr_without_solution_raises_clear_error() -> None:
    # 第一年为正、后面为负，现值始终到不了 10 元，二分法找不到解
    with pytest.raises(ReitValuationError, match="算不出实际年化"):
        solve_irr((2027, 2028), (5.0, -10.0), 10.0)


def test_sensitivity_rejects_unknown_year_and_bad_amount() -> None:
    with pytest.raises(ReitValuationError, match="2026"):
        sensitivity_after_removing(
            YEARS, SCENARIO_CASHFLOWS["中性"], year=2026, amount=0.35, target_return=10.0
        )
    with pytest.raises(ReitValuationError, match="金额"):
        sensitivity_after_removing(
            YEARS, SCENARIO_CASHFLOWS["中性"], year=2027, amount=-0.1, target_return=10.0
        )


def test_duplicate_scenario_names_are_rejected() -> None:
    duplicate = [
        CashflowScenario("中性", YEARS, SCENARIO_CASHFLOWS["中性"]),
        CashflowScenario("中性", YEARS, SCENARIO_CASHFLOWS["中性"]),
    ]
    with pytest.raises(ReitValuationError, match="重名"):
        summarize_scenarios(duplicate, target_returns=(10.0,))
