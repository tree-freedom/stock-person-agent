"""用量账本 `range_usage` 与每日预算闸门（第 3 批底座，不调模型）。

- 账本按「账号 / 天 / 层」一行，累计调用次数、token（输入 / 输出 / 合计）与
  Agent 燃料值（fuel_units）；
- 层：L1 规则筛、L2 粗看硬伤、L3 独立核查、L4 成稿发信、valuation 估值员；
- 预算配置项 `OPPORTUNITY_DAILY_FUEL_BUDGET` 的单位是 **Agent 燃料值 / 天，不是 token**：
  200 档（Medium）官方活动页写明每月 100,000 Agent 燃料值（Small 20,000 × 5），
  按主人规则 ÷7 取整数 14285（向下取整，7 天合计 99,995 不超月额度），
  即默认 14285；0 = 未配置 / 关闭，行为固定为「只出 L1 规则筛结果，不调用模型、
  不发机会邮件」；
- 官方公开页面只列出各档 Agent 燃料值额度，未给「燃料值 ↔ token」换算；实测网关
  `/v1/chat/completions` 响应 usage 也只有 prompt / completion / total tokens，
  没有燃料值字段。第 4 批不编造官方口径：换算做成显式可配置项
  `OPPORTUNITY_FUEL_PER_1K_TOKENS`（默认 1.0，即按 1 燃料值 / 1,000 total tokens
  估算，向上取整、总量 > 0 时至少 1；若服务商 usage 带 fuel 字段则优先用返回值），
  token 仍照常写入 `range_usage`；该默认值需主人确认后可改；
- `check_budget` 先算再调：按自然日累计 `fuel_units`，超限或未配置返回 allowed=False
  + 原因，调用方据此降级；降级事件另记 `opportunity_mail_runs` 与 logger 留痕。
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stock_agent.config import Settings, get_settings
from stock_agent.database import RangeUsage, utcnow

logger = logging.getLogger(__name__)

USAGE_LAYERS: tuple[str, ...] = ("L1", "L2", "L3", "L4", "valuation")
LAYER_LABELS: dict[str, str] = {
    "L1": "L1 规则筛",
    "L2": "L2 粗看硬伤",
    "L3": "L3 独立核查",
    "L4": "L4 成稿发信",
    "valuation": "估值员",
}
BUDGET_ENV_NAME = "OPPORTUNITY_DAILY_FUEL_BUDGET"
FUEL_UNIT = "Agent 燃料值"
MONTHLY_REFERENCE_FUEL = 100000  # 200 档（Medium）官方活动页月额度 = 20,000 × 5
DEFAULT_DAILY_FUEL_BUDGET = MONTHLY_REFERENCE_FUEL // 7  # 14285（向下取整）
FUEL_CONVERSION_ENV_NAME = "OPPORTUNITY_FUEL_PER_1K_TOKENS"
DEFAULT_FUEL_PER_1K_TOKENS = 1.0
FUEL_CONVERSION_NOTE = (
    "火山方舟 Agent Plan 官方活动页只列出各档每月 Agent 燃料值额度；公开文档未给出"
    "「Agent 燃料值 ↔ token」换算，实测网关 /v1/chat/completions 响应 usage 也只有"
    " prompt / completion / total tokens，没有燃料值字段。当前按显式可配置系数估算："
    "fuel_units = ceil(total_tokens × OPPORTUNITY_FUEL_PER_1K_TOKENS / 1000)，"
    "总量 > 0 时至少记 1（默认 1.0 燃料值 / 1,000 tokens）。这是暂定占位、不是官方"
    "口径，需主人确认后可改；若服务商返回 fuel_units / fuel 等字段则优先按返回值记。"
)


def _aware(value: datetime | None) -> datetime:
    if value is None:
        return utcnow()
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _local_date(value: datetime | None, settings: Settings) -> date:
    stamp = _aware(value)
    return stamp.astimezone(ZoneInfo(settings.app_timezone)).date()


def current_day(settings: Settings | None = None, now: datetime | None = None) -> str:
    """当前账期日（应用时区 YYYY-MM-DD）。"""
    settings = settings or get_settings()
    return _local_date(now, settings).isoformat()


def current_month(settings: Settings | None = None, now: datetime | None = None) -> str:
    """当前账期月（应用时区 YYYY-MM），供用量汇总查询用。"""
    settings = settings or get_settings()
    return _local_date(now, settings).strftime("%Y-%m")


def _non_negative_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须是非负整数")
    if value < 0:
        raise ValueError(f"{name} 不能小于 0")
    return value


def _normalize_date(raw: str | None, settings: Settings, now: datetime | None) -> str:
    if raw is None or str(raw).strip() == "":
        return _local_date(now, settings).isoformat()
    text = str(raw).strip()
    try:
        parsed = date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("日期格式必须是 YYYY-MM-DD") from exc
    return parsed.isoformat()


def _normalize_month(raw: str | None, settings: Settings, now: datetime | None) -> str:
    if raw is None or str(raw).strip() == "":
        return current_month(settings, now)
    text = str(raw).strip()
    if len(text) != 7 or text[4] != "-":
        raise ValueError("月份格式必须是 YYYY-MM")
    try:
        date.fromisoformat(f"{text}-01")
    except ValueError as exc:
        raise ValueError("月份格式必须是 YYYY-MM") from exc
    return text


def _validate_layer(layer: str) -> str:
    value = (layer or "").strip()
    if value not in USAGE_LAYERS:
        raise ValueError(f"未知的用量层：{value}（可选：{'、'.join(USAGE_LAYERS)}）")
    return value


def fuel_per_1k_tokens(settings: Settings | None = None) -> float:
    """当前燃料值换算系数（燃料值 / 1,000 tokens）；非法配置回退默认 1.0，不让预算失效。"""
    settings = settings or get_settings()
    try:
        value = float(
            getattr(settings, "opportunity_fuel_per_1k_tokens", DEFAULT_FUEL_PER_1K_TOKENS)
        )
    except (TypeError, ValueError):
        return DEFAULT_FUEL_PER_1K_TOKENS
    if math.isnan(value) or math.isinf(value) or value <= 0:
        return DEFAULT_FUEL_PER_1K_TOKENS
    return value


def fuel_from_tokens(total_tokens: int, settings: Settings | None = None) -> int:
    """按可配置系数把 token 估算成 Agent 燃料值（向上取整、总量 > 0 时至少 1）。"""
    tokens = max(0, int(total_tokens or 0))
    if tokens <= 0:
        return 0
    factor = fuel_per_1k_tokens(settings)
    return max(1, math.ceil(tokens * factor / 1000.0))


def fuel_conversion_info(settings: Settings | None = None) -> dict[str, Any]:
    """给设置页与报告看的换算说明（明确不是官方换算）。"""
    settings = settings or get_settings()
    return {
        "env_name": FUEL_CONVERSION_ENV_NAME,
        "factor_per_1k_tokens": fuel_per_1k_tokens(settings),
        "unit": f"{FUEL_UNIT} / 1,000 tokens（可配置估算）",
        "source": "configured_estimate",
        "provider_field_supported": False,
        "note": FUEL_CONVERSION_NOTE,
    }


def usage_tokens(usage: Any) -> tuple[int, int, int]:
    """从服务商 usage 提取输入 / 输出 / 合计 token（兼容 prompt_tokens 与 input_tokens）。"""
    if not isinstance(usage, dict):
        return 0, 0, 0

    def _value(*keys: str) -> int:
        for key in keys:
            raw = usage.get(key)
            if isinstance(raw, bool) or raw is None:
                continue
            try:
                number = int(raw)
            except (TypeError, ValueError):
                continue
            if number >= 0:
                return number
        return 0

    prompt = _value("prompt_tokens", "input_tokens")
    completion = _value("completion_tokens", "output_tokens")
    total = _value("total_tokens")
    if total < prompt + completion:
        total = prompt + completion
    return prompt, completion, total


def extract_fuel_units(
    usage: Any,
    *,
    total_tokens: int,
    settings: Settings | None = None,
) -> tuple[int, str]:
    """服务商 usage 带燃料值字段时优先用返回值；否则按可配置系数从 total token 估算。"""
    if isinstance(usage, dict):
        for key in ("fuel_units", "fuel", "agent_fuel_units", "agent_fuel", "fuel_value"):
            raw = usage.get(key)
            if isinstance(raw, bool) or raw is None:
                continue
            try:
                number = float(raw)
            except (TypeError, ValueError):
                continue
            if math.isnan(number) or math.isinf(number) or number < 0:
                continue
            return int(round(number)), f"provider:{key}"
    return fuel_from_tokens(total_tokens, settings), "configured_estimate"


def usage_json(row: RangeUsage) -> dict[str, Any]:
    return {
        "usage_date": row.usage_date,
        "layer": row.layer,
        "layer_label": LAYER_LABELS.get(row.layer, row.layer),
        "calls": int(row.calls or 0),
        "input_tokens": int(row.input_tokens or 0),
        "output_tokens": int(row.output_tokens or 0),
        "total_tokens": int(row.total_tokens or 0),
        "fuel_units": int(row.fuel_units or 0),
        "updated_at": row.updated_at.isoformat() if row.updated_at else "",
    }


def record_usage(
    db: Session,
    layer: str,
    *,
    calls: int = 1,
    input_tokens: int = 0,
    output_tokens: int = 0,
    total_tokens: int | None = None,
    fuel_units: int = 0,
    usage_date: str | None = None,
    settings: Settings | None = None,
    now: datetime | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """记一次（或一批）模型调用用量：同账号同天同层累加。

    - token：合计缺省等于输入 + 输出；显式传入时必须不小于输入 + 输出；
    - fuel_units：本次消耗的 Agent 燃料值（不是 token；预算闸门按它算）；暂无换算时
      第 4 批必须由调用方按服务商返回值或确认后的换算显式传入。
    会话必须已绑定用户作用域（个人表统一隔离），没有作用域会直接报错。
    """
    settings = settings or get_settings()
    layer = _validate_layer(layer)
    calls_value = _non_negative_int("calls", calls)
    input_value = _non_negative_int("input_tokens", input_tokens)
    output_value = _non_negative_int("output_tokens", output_tokens)
    fuel_value = _non_negative_int("fuel_units", fuel_units)
    if total_tokens is None:
        total_value = input_value + output_value
    else:
        total_value = _non_negative_int("total_tokens", total_tokens)
        if total_value < input_value + output_value:
            raise ValueError("total_tokens 不能小于 input_tokens + output_tokens")
    day = _normalize_date(usage_date, settings, now)

    row = db.scalar(
        select(RangeUsage).where(
            RangeUsage.usage_date == day,
            RangeUsage.layer == layer,
        )
    )
    if row is None:
        row = RangeUsage(
            usage_date=day,
            layer=layer,
            calls=0,
            input_tokens=0,
            output_tokens=0,
            total_tokens=0,
            fuel_units=0,
        )
        db.add(row)
    row.calls = int(row.calls or 0) + calls_value
    row.input_tokens = int(row.input_tokens or 0) + input_value
    row.output_tokens = int(row.output_tokens or 0) + output_value
    row.total_tokens = int(row.total_tokens or 0) + total_value
    row.fuel_units = int(row.fuel_units or 0) + fuel_value
    row.updated_at = utcnow()
    if commit:
        db.commit()
        db.refresh(row)
    else:
        db.flush()
    return usage_json(row)


def query_usage(
    db: Session,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    layer: str | None = None,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """按日期范围 / 层查账本明细，按日期与层排序。"""
    settings = settings or get_settings()
    statement = select(RangeUsage)
    if start_date is not None and str(start_date).strip():
        statement = statement.where(
            RangeUsage.usage_date >= _normalize_date(start_date, settings, now)
        )
    if end_date is not None and str(end_date).strip():
        statement = statement.where(
            RangeUsage.usage_date <= _normalize_date(end_date, settings, now)
        )
    if layer is not None and str(layer).strip():
        statement = statement.where(RangeUsage.layer == _validate_layer(layer))
    rows = db.scalars(
        statement.order_by(RangeUsage.usage_date, RangeUsage.layer)
    ).all()
    return [usage_json(row) for row in rows]


def _empty_bucket() -> dict[str, int]:
    return {
        "calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "fuel_units": 0,
    }


def usage_summary(
    db: Session,
    *,
    month: str | None = None,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """某月账本汇总：按层与合计（token 与 Agent 燃料值分开记）。month 缺省取应用时区当前月。"""
    settings = settings or get_settings()
    target = _normalize_month(month, settings, now)
    rows = db.scalars(
        select(RangeUsage).where(RangeUsage.usage_date.like(f"{target}-%"))
    ).all()
    layers: dict[str, dict[str, int]] = {layer: _empty_bucket() for layer in USAGE_LAYERS}
    for row in rows:
        bucket = layers.setdefault(row.layer, _empty_bucket())
        bucket["calls"] += int(row.calls or 0)
        bucket["input_tokens"] += int(row.input_tokens or 0)
        bucket["output_tokens"] += int(row.output_tokens or 0)
        bucket["total_tokens"] += int(row.total_tokens or 0)
        bucket["fuel_units"] += int(row.fuel_units or 0)
    return {
        "month": target,
        "layers": layers,
        "calls": sum(item["calls"] for item in layers.values()),
        "input_tokens": sum(item["input_tokens"] for item in layers.values()),
        "output_tokens": sum(item["output_tokens"] for item in layers.values()),
        "total_tokens": sum(item["total_tokens"] for item in layers.values()),
        "fuel_units": sum(item["fuel_units"] for item in layers.values()),
    }


@dataclass(frozen=True)
class BudgetDecision:
    """预算闸门结论（单位：Agent 燃料值，不是 token）。

    allowed=False 时必须降级（只出 L1 规则筛结果、不发机会邮件）。
    """

    allowed: bool
    status: str
    reason: str
    daily_fuel_budget: int
    used_fuel: int
    remaining_fuel: int
    estimated_fuel: int
    day: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "status": self.status,
            "reason": self.reason,
            "daily_fuel_budget": self.daily_fuel_budget,
            "used_fuel": self.used_fuel,
            "remaining_fuel": self.remaining_fuel,
            "estimated_fuel": self.estimated_fuel,
            "day": self.day,
            "unit": FUEL_UNIT,
            "monthly_reference_fuel": MONTHLY_REFERENCE_FUEL,
            "env_name": BUDGET_ENV_NAME,
        }


def budget_status(
    db: Session,
    settings: Settings | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """当前自然日预算状态（给页面与闸门用；单位 Agent 燃料值，不是 token）。"""
    settings = settings or get_settings()
    day = current_day(settings, now)
    rows = db.scalars(select(RangeUsage).where(RangeUsage.usage_date == day)).all()
    used_fuel = sum(int(row.fuel_units or 0) for row in rows)
    used_tokens = sum(int(row.total_tokens or 0) for row in rows)
    calls = sum(int(row.calls or 0) for row in rows)
    budget = max(0, int(settings.opportunity_daily_fuel_budget or 0))
    configured = budget > 0
    remaining = max(0, budget - used_fuel) if configured else 0
    if not configured:
        status = "unconfigured"
        message = (
            f"未配置每日 Agent 燃料值预算（{BUDGET_ENV_NAME}=0，单位：Agent 燃料值，"
            "不是 token）：只出 L1 规则筛结果，不调用模型、不发机会邮件"
        )
    elif used_fuel >= budget:
        status = "exceeded"
        message = (
            f"今日 Agent 燃料值已用完或超过预算（{used_fuel}/{budget}，{day}；"
            "单位：Agent 燃料值，不是 token）：已降级为只出规则筛结果、不发机会邮件"
        )
    else:
        status = "ok"
        message = (
            f"预算内（今日已用 {used_fuel}/{budget} Agent 燃料值，剩余 {remaining}；"
            "单位：Agent 燃料值，不是 token）"
        )
    return {
        "configured": configured,
        "status": status,
        "message": message,
        "daily_fuel_budget": budget,
        "used_fuel": used_fuel,
        "remaining_fuel": remaining,
        "day": day,
        "unit": FUEL_UNIT,
        "monthly_reference_fuel": MONTHLY_REFERENCE_FUEL,
        "env_name": BUDGET_ENV_NAME,
        "used_tokens": used_tokens,
        "calls": calls,
        "fuel_per_1k_tokens": fuel_per_1k_tokens(settings),
        "fuel_conversion_env": FUEL_CONVERSION_ENV_NAME,
    }


def check_budget(
    db: Session,
    settings: Settings | None = None,
    *,
    estimated_fuel: int = 0,
    now: datetime | None = None,
) -> BudgetDecision:
    """先算再调：按当日 Agent 燃料值预算 + 本次预估燃料值判断是否还能调模型。

    未配置（0）或超限都返回 allowed=False，调用方应降级并留痕。
    注意估值单位是 Agent 燃料值，不是 token；estimated_fuel 由调用方按官方口径或
    服务商返回值传入（暂无公开换算时不得自行把 token 当燃料值）。
    """
    settings = settings or get_settings()
    estimate = _non_negative_int("estimated_fuel", estimated_fuel)
    status = budget_status(db, settings, now=now)
    budget = int(status["daily_fuel_budget"])
    used = int(status["used_fuel"])
    day = str(status["day"])
    if status["status"] == "unconfigured":
        return BudgetDecision(
            allowed=False,
            status="unconfigured",
            reason=(
                f"未配置每日 Agent 燃料值预算（{BUDGET_ENV_NAME}=0，单位：Agent 燃料值，"
                "不是 token），只出 L1 规则筛结果，不调用模型、不发机会邮件"
            ),
            daily_fuel_budget=0,
            used_fuel=used,
            remaining_fuel=0,
            estimated_fuel=estimate,
            day=day,
        )
    exhausted = used >= budget or used + estimate > budget
    if exhausted:
        reason = (
            f"今日 Agent 燃料值预算不足（已用 {used} + 预估 {estimate} > 预算 {budget}，"
            f"日期 {day}；单位：Agent 燃料值，不是 token），降级为只出 L1 规则筛结果、"
            "不发机会邮件"
        )
        return BudgetDecision(
            allowed=False,
            status="exceeded",
            reason=reason,
            daily_fuel_budget=budget,
            used_fuel=used,
            remaining_fuel=max(0, budget - used),
            estimated_fuel=estimate,
            day=day,
        )
    return BudgetDecision(
        allowed=True,
        status="ok",
        reason=(
            f"预算内（今日已用 {used}/{budget} Agent 燃料值，本次预估 {estimate}；"
            "单位：Agent 燃料值，不是 token）"
        ),
        daily_fuel_budget=budget,
        used_fuel=used,
        remaining_fuel=budget - used,
        estimated_fuel=estimate,
        day=day,
    )


def enforce_budget(
    db: Session,
    settings: Settings | None = None,
    *,
    layer: str = "L4",
    estimated_fuel: int = 0,
    now: datetime | None = None,
) -> BudgetDecision:
    """预算闸门的降级入口：不通过就写 warning 日志（留痕）并返回结论。"""
    layer = _validate_layer(layer)
    decision = check_budget(db, settings, estimated_fuel=estimated_fuel, now=now)
    if not decision.allowed:
        logger.warning("预算闸门降级 layer=%s：%s", layer, decision.reason)
    return decision


def month_totals(db: Session, month: str, settings: Settings | None = None) -> int:
    """某月总 token（供其他模块按需查询；预算闸门看的是每日 Agent 燃料值）。"""
    settings = settings or get_settings()
    target = _normalize_month(month, settings, None)
    value = db.scalar(
        select(func.coalesce(func.sum(RangeUsage.total_tokens), 0)).where(
            RangeUsage.usage_date.like(f"{target}-%")
        )
    )
    return int(value or 0)
