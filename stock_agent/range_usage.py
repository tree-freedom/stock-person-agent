"""用量账本 `range_usage` 与月度预算闸门（第 3 批底座，不调模型）。

- 账本按「账号 / 天 / 层」一行，累计调用次数与 token（输入 / 输出 / 合计）；
- 层：L1 规则筛、L2 粗看硬伤、L3 独立核查、L4 成稿发信、valuation 估值员；
- 预算额度配置项是 `OPPORTUNITY_MONTHLY_TOKEN_BUDGET`（默认 0）：0 = 未配置，
  行为固定为「只出 L1 规则筛结果，不调用模型、不发机会邮件」；
- `check_budget` 先算再调：超限或未配置返回 allowed=False + 原因，调用方据此降级，
  降级事件另外记到机会检查运行留痕表与日志（opportunity_mail.py / logger）。

本批没有模型调用，表结构、写入函数、查询函数与 HTTP 查询接口先备好并可测；
第 4 批在每次模型调用前调用 `check_budget` / `enforce_budget`，调用后调用 `record_usage`。
"""

from __future__ import annotations

import logging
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
BUDGET_ENV_NAME = "OPPORTUNITY_MONTHLY_TOKEN_BUDGET"


def _aware(value: datetime | None) -> datetime:
    if value is None:
        return utcnow()
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _local_date(value: datetime | None, settings: Settings) -> date:
    stamp = _aware(value)
    return stamp.astimezone(ZoneInfo(settings.app_timezone)).date()


def current_month(settings: Settings | None = None, now: datetime | None = None) -> str:
    """当前账期（应用时区 YYYY-MM）。"""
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


def usage_json(row: RangeUsage) -> dict[str, Any]:
    return {
        "usage_date": row.usage_date,
        "layer": row.layer,
        "layer_label": LAYER_LABELS.get(row.layer, row.layer),
        "calls": int(row.calls or 0),
        "input_tokens": int(row.input_tokens or 0),
        "output_tokens": int(row.output_tokens or 0),
        "total_tokens": int(row.total_tokens or 0),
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
    usage_date: str | None = None,
    settings: Settings | None = None,
    now: datetime | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """记一次（或一批）模型调用用量：同账号同天同层累加。

    合计 token 缺省等于输入 + 输出；显式传入时必须不小于输入 + 输出。
    会话必须已绑定用户作用域（个人表统一隔离），没有作用域会直接报错。
    """
    settings = settings or get_settings()
    layer = _validate_layer(layer)
    calls_value = _non_negative_int("calls", calls)
    input_value = _non_negative_int("input_tokens", input_tokens)
    output_value = _non_negative_int("output_tokens", output_tokens)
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
        )
        db.add(row)
    row.calls = int(row.calls or 0) + calls_value
    row.input_tokens = int(row.input_tokens or 0) + input_value
    row.output_tokens = int(row.output_tokens or 0) + output_value
    row.total_tokens = int(row.total_tokens or 0) + total_value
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


def usage_summary(
    db: Session,
    *,
    month: str | None = None,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """某月账本汇总：按层与合计。month 缺省取应用时区当前月。"""
    settings = settings or get_settings()
    target = _normalize_month(month, settings, now)
    rows = db.scalars(
        select(RangeUsage).where(RangeUsage.usage_date.like(f"{target}-%"))
    ).all()
    layers: dict[str, dict[str, int]] = {
        layer: {"calls": 0, "input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        for layer in USAGE_LAYERS
    }
    for row in rows:
        bucket = layers.setdefault(
            row.layer,
            {"calls": 0, "input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
        )
        bucket["calls"] += int(row.calls or 0)
        bucket["input_tokens"] += int(row.input_tokens or 0)
        bucket["output_tokens"] += int(row.output_tokens or 0)
        bucket["total_tokens"] += int(row.total_tokens or 0)
    total_calls = sum(item["calls"] for item in layers.values())
    total_input = sum(item["input_tokens"] for item in layers.values())
    total_output = sum(item["output_tokens"] for item in layers.values())
    total_tokens = sum(item["total_tokens"] for item in layers.values())
    return {
        "month": target,
        "layers": layers,
        "calls": total_calls,
        "input_tokens": total_input,
        "output_tokens": total_output,
        "total_tokens": total_tokens,
    }


@dataclass(frozen=True)
class BudgetDecision:
    """预算闸门结论：allowed=False 时必须降级（只出 L1 规则筛结果、不发机会邮件）。"""

    allowed: bool
    status: str
    reason: str
    budget_tokens: int
    used_tokens: int
    remaining_tokens: int
    estimated_tokens: int
    month: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "status": self.status,
            "reason": self.reason,
            "budget_tokens": self.budget_tokens,
            "used_tokens": self.used_tokens,
            "remaining_tokens": self.remaining_tokens,
            "estimated_tokens": self.estimated_tokens,
            "month": self.month,
            "env_name": BUDGET_ENV_NAME,
        }


def budget_status(
    db: Session,
    settings: Settings | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """当前月预算状态（给页面与闸门用）。"""
    settings = settings or get_settings()
    month = current_month(settings, now)
    summary = usage_summary(db, month=month, settings=settings, now=now)
    used = int(summary["total_tokens"])
    budget = max(0, int(settings.opportunity_monthly_token_budget or 0))
    configured = budget > 0
    remaining = max(0, budget - used) if configured else 0
    if not configured:
        status = "unconfigured"
        message = (
            f"未配置月度 token 预算（{BUDGET_ENV_NAME}=0）：只出 L1 规则筛结果，"
            "不调用模型、不发机会邮件"
        )
    elif used >= budget:
        status = "exceeded"
        message = (
            f"本月用量已用完或超过预算（{used}/{budget} token，{month}）："
            "已降级为只出规则筛结果、不发机会邮件"
        )
    else:
        status = "ok"
        message = f"预算内（本月已用 {used}/{budget} token，剩余 {remaining}）"
    return {
        "configured": configured,
        "status": status,
        "message": message,
        "budget_tokens": budget,
        "used_tokens": used,
        "remaining_tokens": remaining,
        "month": month,
        "env_name": BUDGET_ENV_NAME,
        "layers": summary["layers"],
        "calls": summary["calls"],
    }


def check_budget(
    db: Session,
    settings: Settings | None = None,
    *,
    estimated_tokens: int = 0,
    now: datetime | None = None,
) -> BudgetDecision:
    """先算再调：在模型调用前检查本月预算 + 本次预估 token 是否还够。

    未配置（0）或超限都返回 allowed=False，调用方应降级并留痕。
    """
    settings = settings or get_settings()
    estimate = _non_negative_int("estimated_tokens", estimated_tokens)
    status = budget_status(db, settings, now=now)
    budget = int(status["budget_tokens"])
    used = int(status["used_tokens"])
    month = str(status["month"])
    if status["status"] == "unconfigured":
        return BudgetDecision(
            allowed=False,
            status="unconfigured",
            reason=(
                f"未配置月度 token 预算（{BUDGET_ENV_NAME}=0），"
                "只出 L1 规则筛结果，不调用模型、不发机会邮件"
            ),
            budget_tokens=0,
            used_tokens=used,
            remaining_tokens=0,
            estimated_tokens=estimate,
            month=month,
        )
    exhausted = used >= budget or used + estimate > budget
    if exhausted:
        reason = (
            f"本月 token 预算不足（已用 {used} + 预估 {estimate} > 预算 {budget}，"
            f"账期 {month}），降级为只出 L1 规则筛结果、不发机会邮件"
        )
        return BudgetDecision(
            allowed=False,
            status="exceeded",
            reason=reason,
            budget_tokens=budget,
            used_tokens=used,
            remaining_tokens=max(0, budget - used),
            estimated_tokens=estimate,
            month=month,
        )
    return BudgetDecision(
        allowed=True,
        status="ok",
        reason=f"预算内（本月已用 {used}/{budget} token，本次预估 {estimate}）",
        budget_tokens=budget,
        used_tokens=used,
        remaining_tokens=budget - used,
        estimated_tokens=estimate,
        month=month,
    )


def enforce_budget(
    db: Session,
    settings: Settings | None = None,
    *,
    layer: str = "L4",
    estimated_tokens: int = 0,
    now: datetime | None = None,
) -> BudgetDecision:
    """预算闸门的降级入口：不通过就写 warning 日志（留痕）并返回结论。"""
    layer = _validate_layer(layer)
    decision = check_budget(
        db, settings, estimated_tokens=estimated_tokens, now=now
    )
    if not decision.allowed:
        logger.warning("预算闸门降级 layer=%s：%s", layer, decision.reason)
    return decision


def month_totals(db: Session, month: str, settings: Settings | None = None) -> int:
    """某月总 token（供其他模块按需查询）。"""
    settings = settings or get_settings()
    target = _normalize_month(month, settings, None)
    value = db.scalar(
        select(func.coalesce(func.sum(RangeUsage.total_tokens), 0)).where(
            RangeUsage.usage_date.like(f"{target}-%")
        )
    )
    return int(value or 0)
