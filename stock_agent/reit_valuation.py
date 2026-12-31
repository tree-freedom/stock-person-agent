"""公募 REIT「按假设算账」的计算内核。

定位：给用户填假设、按假设计算的估值计算器。结果统一叫「按假设算的现值区间」，
不构成投资建议，不预测涨跌、不写目标价、不给买卖建议。

口径（写清楚是为了以后能查清楚为什么是这个数）：

- 所有沪深公募 REIT 通用：每档情景按用户填的逐年现金流折现，不写死收费公路、
  也不要求必须有到期日。每档可另填「最后一年额外回收（残值/退出价）」，
  默认 0，加到最后一年的现金流上一起折现；续期等情景作为用户自填情景，
  不在这里偷偷内置。
- 买入后持有、中途不卖，每年年末折现，不算手续费和税。
- 每档情景必须按「逐年一串数字」输入，不接受只存分流比例再套公式：
  508001 调研里的 0.82 / 0.767 / 0.73 / 0.674 不是同一个分流公式算出来的，
  套公式会算错。
- 利率参数用百分数（7.0 表示 7%，0.51 表示 0.51%）；金额中间不取整，
  最后保留两位、四舍五入。
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

MAX_HORIZON_YEARS = 50
DEFAULT_DISCOUNT_RANGE = (7.0, 9.0)
DEFAULT_TARGET_RETURNS = (8.0, 10.0)
# 实际年化（IRR）二分查找的利率区间，单位百分数；无解时明确报错。
IRR_SEARCH_LOW = -99.0
IRR_SEARCH_HIGH = 1000.0
_BISECTION_ITERATIONS = 200
_BISECTION_TOLERANCE = 1e-10
_MIN_RATE = 0.0
_MAX_RATE = 100.0


class ReitValuationError(ValueError):
    """输入或假设不合理时抛出；调用方不会拿到看起来能用的假数字。"""


@dataclass(frozen=True)
class CashflowScenario:
    """一档情景：名称 + 逐年年份 + 逐年现金流（每份金额）+ 可选最后一年额外回收。"""

    name: str
    years: Sequence[int]
    cashflows: Sequence[float]
    terminal_value: float = 0.0

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ReitValuationError("情景名称不能为空")
        terminal_value = _validate_terminal_value(self.terminal_value)
        years, cashflows = _validate_yearly_inputs(
            self.years, self.cashflows, terminal_value=terminal_value
        )
        object.__setattr__(self, "years", years)
        object.__setattr__(self, "cashflows", cashflows)
        object.__setattr__(self, "terminal_value", terminal_value)


@dataclass(frozen=True)
class PriceRange:
    """按假设算的现值区间：low 来自较高折现率，high 来自较低折现率。"""

    low: float
    high: float


@dataclass(frozen=True)
class TargetPrice:
    """目标年化对应的最高买入价（门槛价）。"""

    target_return: float
    max_price: float


@dataclass(frozen=True)
class SensitivityResult:
    """去掉某笔一次性收入后的门槛价变化（price_change = 调整后 - 原来）。"""

    base_price: float
    adjusted_price: float
    price_change: float


@dataclass(frozen=True)
class ScenarioSummary:
    """一档情景的汇总结果：现值区间、实际年化、各目标年化门槛价。"""

    name: str
    present_value_range: PriceRange
    irr_percent: float | None
    target_prices: tuple[TargetPrice, ...]


def round_money(value: float) -> float:
    """最后一步保留两位、四舍五入（half-up）；中间计算不调用它。"""
    rounded = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    result = float(rounded)
    return 0.0 if result == 0 else result


def _ensure_number(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ReitValuationError(f"{label}必须是数字")
    number = float(value)
    if not math.isfinite(number):
        raise ReitValuationError(f"{label}必须是有限数字")
    return number


def _validate_terminal_value(value: object) -> float:
    if value is None:
        return 0.0
    number = _ensure_number(value, "最后一年额外回收")
    if number < 0:
        raise ReitValuationError(f"最后一年额外回收不能小于 0：{value}")
    return number


def _validate_rate(rate: float, label: str) -> float:
    value = _ensure_number(rate, label)
    if not (_MIN_RATE < value < _MAX_RATE):
        raise ReitValuationError(f"{label}必须在 0% 到 100% 之间（不含两端）：{rate}")
    return value


def _validate_price(price: float) -> float:
    value = _ensure_number(price, "买入价")
    if value <= 0:
        raise ReitValuationError(f"买入价必须大于 0：{price}")
    return value


def _as_list(values: object, label: str) -> list[object]:
    if isinstance(values, (str, bytes, dict)) or not isinstance(values, Iterable):
        raise ReitValuationError(f"{label}必须是序列")
    return list(values)


def _validate_yearly_inputs(
    years: object, cashflows: object, *, terminal_value: float = 0.0
) -> tuple[tuple[int, ...], tuple[float, ...]]:
    year_list = _as_list(years, "年份")
    cashflow_list = _as_list(cashflows, "现金流")
    if not year_list or not cashflow_list:
        raise ReitValuationError("年份和现金流不能为空")
    if len(year_list) != len(cashflow_list):
        raise ReitValuationError(
            f"年份和现金流数量不一致：{len(year_list)} 个年份、{len(cashflow_list)} 笔现金流"
        )
    if len(year_list) > MAX_HORIZON_YEARS:
        raise ReitValuationError(f"最多支持 {MAX_HORIZON_YEARS} 年，收到 {len(year_list)} 年")

    parsed_years: list[int] = []
    for year in year_list:
        if isinstance(year, bool) or not isinstance(year, int):
            raise ReitValuationError(f"年份必须是整数：{year}")
        parsed_years.append(year)
    for previous, current in zip(parsed_years[:-1], parsed_years[1:], strict=True):
        if current <= previous:
            raise ReitValuationError(
                f"年份必须严格递增：{previous} 之后出现 {current}"
            )
    if parsed_years[-1] - parsed_years[0] + 1 > MAX_HORIZON_YEARS:
        raise ReitValuationError(
            f"年份跨度最多支持 {MAX_HORIZON_YEARS} 年：{parsed_years[0]}–{parsed_years[-1]}"
        )

    parsed_cashflows: list[float] = []
    for cashflow in cashflow_list:
        parsed_cashflows.append(_ensure_number(cashflow, "现金流"))
    if all(value <= 0 for value in parsed_cashflows) and terminal_value <= 0:
        raise ReitValuationError("现金流全为非正，算不出正的价值，请检查假设")
    return tuple(parsed_years), tuple(parsed_cashflows)


def _exponents(years: Sequence[int]) -> tuple[int, ...]:
    # 第一年现金流是 1 年后（年末）到手，按 1 次方折现；年份有跳空也按实际年数折现。
    first = years[0]
    return tuple(year - first + 1 for year in years)


def _effective_cashflows(
    cashflows: Sequence[float], terminal_value: float
) -> Sequence[float]:
    """把「最后一年额外回收」加到最后一年的现金流上，其余年份不动。"""
    if terminal_value == 0.0:
        return cashflows
    values = list(cashflows)
    values[-1] = values[-1] + terminal_value
    return values


def _raw_present_value(
    years: Sequence[int],
    cashflows: Sequence[float],
    rate: float,
    *,
    terminal_value: float = 0.0,
) -> float:
    base = 1.0 + rate / 100.0
    effective = _effective_cashflows(cashflows, terminal_value)
    return math.fsum(
        cashflow / (base**exponent)
        for exponent, cashflow in zip(_exponents(years), effective, strict=True)
    )


def present_value(
    years: Sequence[int],
    cashflows: Sequence[float],
    discount_rate: float,
    *,
    terminal_value: float = 0.0,
) -> float:
    """按折现率把逐年现金流折成现值（每年年末折现，可选最后一年额外回收）。"""
    terminal = _validate_terminal_value(terminal_value)
    parsed_years, parsed_cashflows = _validate_yearly_inputs(
        years, cashflows, terminal_value=terminal
    )
    rate = _validate_rate(discount_rate, "折现率")
    return round_money(
        _raw_present_value(
            parsed_years, parsed_cashflows, rate, terminal_value=terminal
        )
    )


def price_range(
    years: Sequence[int],
    cashflows: Sequence[float],
    rate_low: float = DEFAULT_DISCOUNT_RANGE[0],
    rate_high: float = DEFAULT_DISCOUNT_RANGE[1],
    *,
    terminal_value: float = 0.0,
) -> PriceRange:
    """算「按假设算的现值区间」：折现率区间默认 7%–9%。"""
    terminal = _validate_terminal_value(terminal_value)
    parsed_years, parsed_cashflows = _validate_yearly_inputs(
        years, cashflows, terminal_value=terminal
    )
    low_rate = _validate_rate(rate_low, "折现率区间下限")
    high_rate = _validate_rate(rate_high, "折现率区间上限")
    if low_rate > high_rate:
        raise ReitValuationError(
            f"折现率区间下限不能高于上限：{low_rate}% > {high_rate}%"
        )
    first_raw = _raw_present_value(
        parsed_years, parsed_cashflows, low_rate, terminal_value=terminal
    )
    second_raw = _raw_present_value(
        parsed_years, parsed_cashflows, high_rate, terminal_value=terminal
    )
    return PriceRange(
        low=round_money(min(first_raw, second_raw)),
        high=round_money(max(first_raw, second_raw)),
    )


def solve_irr(
    years: Sequence[int],
    cashflows: Sequence[float],
    buy_price: float,
    *,
    terminal_value: float = 0.0,
) -> float:
    """反向算实际年化：给买入价，求让未来现金流现值等于买入价的年利率（%）。

    二分法求解；在可搜索区间内找不到解时明确报错，不给假数字。
    """
    terminal = _validate_terminal_value(terminal_value)
    parsed_years, parsed_cashflows = _validate_yearly_inputs(
        years, cashflows, terminal_value=terminal
    )
    price = _validate_price(buy_price)

    low = IRR_SEARCH_LOW
    high = IRR_SEARCH_HIGH
    low_diff = (
        _raw_present_value(
            parsed_years, parsed_cashflows, low, terminal_value=terminal
        )
        - price
    )
    high_diff = (
        _raw_present_value(
            parsed_years, parsed_cashflows, high, terminal_value=terminal
        )
        - price
    )
    if low_diff == 0:
        return round_money(low)
    if high_diff == 0:
        return round_money(high)
    if (low_diff > 0 and high_diff > 0) or (low_diff < 0 and high_diff < 0):
        raise ReitValuationError(
            f"按这些现金流和买入价 {price} 元算不出实际年化（无解），请检查假设"
        )

    for _ in range(_BISECTION_ITERATIONS):
        middle = (low + high) / 2.0
        middle_diff = (
            _raw_present_value(
                parsed_years, parsed_cashflows, middle, terminal_value=terminal
            )
            - price
        )
        if middle_diff == 0 or high - low < _BISECTION_TOLERANCE:
            low = high = middle
            break
        if (middle_diff > 0) == (low_diff > 0):
            low = middle
            low_diff = middle_diff
        else:
            high = middle
            high_diff = middle_diff
    return round_money((low + high) / 2.0)


def max_price_for_target_return(
    years: Sequence[int],
    cashflows: Sequence[float],
    target_return: float,
    *,
    terminal_value: float = 0.0,
) -> float:
    """按目标年化反推买入价：要拿到这个年化，最多出多少钱。"""
    terminal = _validate_terminal_value(terminal_value)
    parsed_years, parsed_cashflows = _validate_yearly_inputs(
        years, cashflows, terminal_value=terminal
    )
    rate = _validate_rate(target_return, "目标年化")
    return round_money(
        _raw_present_value(
            parsed_years, parsed_cashflows, rate, terminal_value=terminal
        )
    )


def sensitivity_after_removing(
    years: Sequence[int],
    cashflows: Sequence[float],
    *,
    year: int,
    amount: float,
    target_return: float,
    terminal_value: float = 0.0,
) -> SensitivityResult:
    """去掉某一年的一笔一次性收入后，目标年化对应的门槛价变化多少。"""
    terminal = _validate_terminal_value(terminal_value)
    parsed_years, parsed_cashflows = _validate_yearly_inputs(
        years, cashflows, terminal_value=terminal
    )
    rate = _validate_rate(target_return, "目标年化")
    if isinstance(year, bool) or not isinstance(year, int):
        raise ReitValuationError(f"年份必须是整数：{year}")
    if year not in parsed_years:
        raise ReitValuationError(f"找不到年份 {year}，无法去掉这一年的现金流")
    removal = _ensure_number(amount, "要扣掉的金额")
    if removal <= 0:
        raise ReitValuationError(f"要扣掉的金额必须大于 0：{amount}")

    index = parsed_years.index(year)
    adjusted_cashflows = list(parsed_cashflows)
    adjusted_cashflows[index] -= removal
    if all(value <= 0 for value in adjusted_cashflows) and terminal <= 0:
        raise ReitValuationError("去掉这笔收入后现金流全为非正，算不出正的价值")

    base_raw = _raw_present_value(
        parsed_years, parsed_cashflows, rate, terminal_value=terminal
    )
    adjusted_raw = _raw_present_value(
        parsed_years, adjusted_cashflows, rate, terminal_value=terminal
    )
    return SensitivityResult(
        base_price=round_money(base_raw),
        adjusted_price=round_money(adjusted_raw),
        price_change=round_money(adjusted_raw - base_raw),
    )


def _validate_target_returns(target_returns: Sequence[float]) -> tuple[float, ...]:
    items = _as_list(target_returns, "目标年化列表")
    if not items:
        raise ReitValuationError("目标年化列表不能为空")
    return tuple(_validate_rate(rate, "目标年化") for rate in items)


def _unpack_discount_range(discount_range: Sequence[float]) -> tuple[float, float]:
    items = _as_list(discount_range, "折现率区间")
    if len(items) != 2:
        raise ReitValuationError(f"折现率区间必须是两个数，收到 {len(items)} 个")
    return items[0], items[1]  # type: ignore[return-value]


def summarize_scenario(
    scenario: CashflowScenario,
    *,
    buy_price: float | None = None,
    target_returns: Sequence[float] = DEFAULT_TARGET_RETURNS,
    discount_range: Sequence[float] = DEFAULT_DISCOUNT_RANGE,
) -> ScenarioSummary:
    """汇总一档情景：现值区间 + 可选实际年化 + 各目标年化门槛价。"""
    if not isinstance(scenario, CashflowScenario):
        raise ReitValuationError("情景必须是 CashflowScenario")
    rates = _validate_target_returns(target_returns)
    rate_low, rate_high = _unpack_discount_range(discount_range)
    value_range = price_range(
        scenario.years,
        scenario.cashflows,
        rate_low,
        rate_high,
        terminal_value=scenario.terminal_value,
    )
    irr_percent = (
        solve_irr(
            scenario.years,
            scenario.cashflows,
            buy_price,
            terminal_value=scenario.terminal_value,
        )
        if buy_price is not None
        else None
    )
    target_prices = tuple(
        TargetPrice(
            target_return=rate,
            max_price=max_price_for_target_return(
                scenario.years,
                scenario.cashflows,
                rate,
                terminal_value=scenario.terminal_value,
            ),
        )
        for rate in rates
    )
    return ScenarioSummary(
        name=scenario.name,
        present_value_range=value_range,
        irr_percent=irr_percent,
        target_prices=target_prices,
    )


def summarize_scenarios(
    scenarios: Sequence[CashflowScenario],
    *,
    buy_price: float | None = None,
    target_returns: Sequence[float] = DEFAULT_TARGET_RETURNS,
    discount_range: Sequence[float] = DEFAULT_DISCOUNT_RANGE,
) -> list[ScenarioSummary]:
    """多档情景汇总，按输入顺序返回；情景名称不能重名。"""
    items = _as_list(scenarios, "情景列表")
    if not items:
        raise ReitValuationError("情景列表不能为空")
    names: set[str] = set()
    for scenario in items:
        if not isinstance(scenario, CashflowScenario):
            raise ReitValuationError("情景必须是 CashflowScenario")
        if scenario.name in names:
            raise ReitValuationError(f"情景名称不能重名：{scenario.name}")
        names.add(scenario.name)
    return [
        summarize_scenario(
            scenario,
            buy_price=buy_price,
            target_returns=target_returns,
            discount_range=discount_range,
        )
        for scenario in items
    ]
