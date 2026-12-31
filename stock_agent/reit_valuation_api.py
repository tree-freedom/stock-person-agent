"""公募 REIT「按假设算账」接口（批 2）：假设方案、试算、历史与手工登记。

定位：给用户填假设、按假设计算的估值计算器。所有结果统一叫「按假设算的现值区间」，
并注明不构成投资建议；不预测涨跌、不写目标价、不给买卖建议。

约束：
- 假设方案（reit_valuation_profiles）与每次计算快照（reit_valuation_runs）继承
  UserOwned，按账号严格隔离；跨账号按 id 访问一律 404；
- 只做已登记的公募 REIT（沪深公募 REIT 通用），普通股票、ETF 拒绝；
- 到期年可选：留空时只按情景年份校验，不要求「最后一年不晚于到期年」；
- 取不到数据不猜、不补：没有方案时 /calculate 返回还缺哪几项，不编现金流、
  到期年或买入价；不保存的试算也留一份计算快照，方便半年后回查「当时为什么算出 2.89」；
- 508001 示例的五档现金流只是「调研假设、非事实、可改」，存进用户自己的方案里，
  不写死进计算内核。
"""

from __future__ import annotations

import json
import math
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from stock_agent import auth
from stock_agent.database import (
    ReitValuationProfile,
    ReitValuationRun,
    Security,
    get_db,
    utcnow,
)
from stock_agent.reit_registry import (
    is_reit,
    normalize_reit_code,
    register_reit_security,
    registered_reit_security,
)
from stock_agent.reit_valuation import (
    DEFAULT_DISCOUNT_RANGE,
    DEFAULT_TARGET_RETURNS,
    CashflowScenario,
    ReitValuationError,
    summarize_scenarios,
)

router = APIRouter(prefix="/api/reit-valuations", tags=["reit-valuations"])

DbSession = Annotated[Session, Depends(get_db)]

ALGORITHM_VERSION = "reit-valuation-v2"
RESULT_NAME = "按假设算的现值区间"
DISCLAIMER = "按假设算的现值区间，不构成投资建议"
SUPPORTED_SOURCE_KINDS = ("manual", "announcement", "quote")
SOURCE_LABELS = {
    "manual": "手填",
    "announcement": "公告",
    "quote": "行情",
}
MAX_YEAR = 2200
MIN_YEAR = 1900

# 508001 五档每份现金流（元），逐年一串数字，不是分流比例套公式算的。
# 这些数字是调研假设、非事实、可改：只是给用户一键载入后可以改的初始值。
EXAMPLE_508001: dict[str, Any] = {
    "key": "508001",
    "name": "508001 示例假设",
    "notice": "调研假设、非事实、可改",
    "security": {
        "market": "A",
        "code": "508001",
        "symbol": "508001.SH",
        "name": "浙商沪杭甬REIT",
        "industry": "REIT",
    },
    "maturity_year": 2031,
    "discount_rate_low": 7.0,
    "discount_rate_high": 9.0,
    "default_buy_price": 3.65,
    "scenarios": [
        {"name": "基准", "years": [2027, 2028, 2029, 2030, 2031],
         "cashflows": [1.17, 0.82, 0.82, 0.656, 0.656], "terminal_value": 0.0},
        {"name": "乐观", "years": [2027, 2028, 2029, 2030, 2031],
         "cashflows": [1.117, 0.767, 0.767, 0.614, 0.614], "terminal_value": 0.0},
        {"name": "中性", "years": [2027, 2028, 2029, 2030, 2031],
         "cashflows": [1.08, 0.73, 0.73, 0.58, 0.58], "terminal_value": 0.0},
        {"name": "悲观", "years": [2027, 2028, 2029, 2030, 2031],
         "cashflows": [1.024, 0.674, 0.674, 0.539, 0.539], "terminal_value": 0.0},
        {"name": "极端", "years": [2027, 2028, 2029, 2030, 2031],
         "cashflows": [0.806, 0.456, 0.456, 0.365, 0.365], "terminal_value": 0.0},
    ],
    "sources": {
        "maturity_year": {"kind": "manual", "note": "手填示例，不是公告事实"},
        "scenarios": {"kind": "manual", "note": "调研假设、非事实、可改"},
        "discount_range": {"kind": "manual", "note": "默认折现率区间 7%–9%"},
        "default_buy_price": {"kind": "manual", "note": "示例买入价，不是行情或建议"},
    },
}


class ScenarioIn(BaseModel):
    name: str = ""
    years: list[int] | None = None
    cashflows: list[float] | None = None
    terminal_value: float | None = None


class ReitProfileIn(BaseModel):
    name: str = ""
    security_id: int | None = None
    market: str | None = None
    code: str | None = None
    maturity_year: int | None = None
    scenarios: list[ScenarioIn] | None = None
    discount_rate_low: float | None = None
    discount_rate_high: float | None = None
    discount_range: list[float] | None = None
    default_buy_price: float | None = None
    sources: dict[str, Any] | None = None


class ReitCalculateIn(ReitProfileIn):
    profile_id: int | None = None
    target_returns: list[float] | None = None
    source: Literal["page", "assistant"] = "page"


class RegisterReitIn(BaseModel):
    code: str = ""
    name: str = ""
    market: str = "A"


class ExampleLoadIn(BaseModel):
    name: str = ""


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if getattr(value, "tzinfo", None) is None:
        value = value.replace(tzinfo=utcnow().tzinfo)
    return value.isoformat()


def _security_brief(security: Security) -> dict[str, Any]:
    return {
        "id": int(security.id),
        "market": security.market,
        "code": security.code,
        "symbol": security.symbol,
        "name": security.name,
        "industry": security.industry,
    }


def _resolve_security(
    db: Session,
    *,
    security_id: int | None = None,
    market: str | None = None,
    code: str | None = None,
    allow_missing: bool = False,
) -> Security | None:
    if security_id is not None:
        security = db.get(Security, int(security_id))
        if security is None:
            raise HTTPException(404, "标的不存在")
        if not registered_reit_security(db, security):
            if is_reit(security.industry):
                raise ReitValuationError("这个标的还没登记为公募 REIT，请先手工登记")
            raise ReitValuationError("只支持公募 REIT，股票、ETF 等非 REIT 标的没有这个功能")
        return security
    if code is not None and str(code).strip():
        clean_market = (market or "A").strip().upper()
        if clean_market != "A":
            raise ReitValuationError("目前只支持沪深公募 REIT")
        _, clean_code, symbol = normalize_reit_code(str(code))
        security = db.scalar(select(Security).where(Security.symbol == symbol))
        if security is None:
            security = db.scalar(
                select(Security).where(
                    Security.market == "A", Security.code == clean_code
                )
            )
        if security is None:
            raise ReitValuationError("这个标的还没登记为公募 REIT，请先手工登记")
        if not registered_reit_security(db, security):
            if is_reit(security.industry):
                raise ReitValuationError("这个标的还没登记为公募 REIT，请先手工登记")
            raise ReitValuationError("只支持公募 REIT，股票、ETF 等非 REIT 标的没有这个功能")
        return security
    if allow_missing:
        return None
    raise ReitValuationError("还缺标的")


def _raw_scenarios(scenarios: Any) -> list[dict[str, Any]] | None:
    if scenarios is None:
        return None
    if not isinstance(scenarios, list):
        raise ReitValuationError("现金流情景必须是列表")
    result: list[dict[str, Any]] = []
    for item in scenarios:
        data = item.model_dump() if hasattr(item, "model_dump") else item
        if not isinstance(data, dict):
            raise ReitValuationError("每档情景必须是对象")
        result.append(data)
    return result


def _missing_required(
    *,
    has_security: bool,
    scenarios: list[dict[str, Any]] | None,
) -> list[str]:
    missing: list[str] = []
    if not has_security:
        missing.append("标的")
    if not scenarios:
        missing.append("现金流情景")
    else:
        for item in scenarios:
            years = item.get("years")
            cashflows = item.get("cashflows")
            if not years and "现金流年份" not in missing:
                missing.append("现金流年份")
            if not cashflows and "现金流" not in missing:
                missing.append("现金流")
    return missing


def _validate_sources(sources: Any) -> dict[str, Any]:
    if sources is None:
        return {}
    if not isinstance(sources, dict):
        raise ReitValuationError("来源必须是对象")
    cleaned: dict[str, Any] = {}
    for key, value in sources.items():
        if not isinstance(key, str) or not key.strip():
            raise ReitValuationError("来源的键不能为空")
        if isinstance(value, str):
            cleaned[key] = value
            continue
        if not isinstance(value, dict):
            raise ReitValuationError(f"来源 {key} 必须是对象或文字")
        kind = value.get("kind")
        if kind is not None and kind not in SUPPORTED_SOURCE_KINDS:
            raise ReitValuationError(
                f"来源类型只支持 manual / announcement / quote：{kind}"
            )
        if kind == "announcement":
            if not str(value.get("title") or "").strip() or not str(
                value.get("url") or ""
            ).strip():
                raise ReitValuationError("公告来源必须同时填标题和链接")
        if kind == "quote" and not str(value.get("as_of") or "").strip():
            raise ReitValuationError("行情来源必须填行情时间（as_of）")
        cleaned[key] = value
    try:
        json.dumps(cleaned, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ReitValuationError("来源不是可保存的 JSON") from exc
    return cleaned


def _validate_discount_range(low: Any, high: Any) -> tuple[float, float]:
    if low is None:
        low = DEFAULT_DISCOUNT_RANGE[0]
    if high is None:
        high = DEFAULT_DISCOUNT_RANGE[1]
    values: list[float] = []
    for label, value in (("折现率区间下限", low), ("折现率区间上限", high)):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ReitValuationError(f"{label}必须是数字")
        number = float(value)
        if not math.isfinite(number):
            raise ReitValuationError(f"{label}必须是有限数字")
        values.append(number)
    return values[0], values[1]


def _validate_buy_price(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ReitValuationError("默认买入价必须是数字")
    number = float(value)
    if not math.isfinite(number):
        raise ReitValuationError("默认买入价必须是有限数字")
    if number <= 0:
        raise ReitValuationError(f"默认买入价必须大于 0：{value}")
    return number


def _validate_year(maturity_year: Any) -> int | None:
    if maturity_year is None:
        return None
    if isinstance(maturity_year, bool) or not isinstance(maturity_year, int):
        raise ReitValuationError("到期年必须是整数")
    if not (MIN_YEAR <= maturity_year <= MAX_YEAR):
        raise ReitValuationError(f"到期年必须在 {MIN_YEAR} 到 {MAX_YEAR} 之间")
    return maturity_year


def _build_scenarios(
    raw_scenarios: list[dict[str, Any]], maturity_year: int | None
) -> list[CashflowScenario]:
    if not raw_scenarios:
        raise ReitValuationError("还缺：现金流情景")
    names: set[str] = set()
    models: list[CashflowScenario] = []
    for item in raw_scenarios:
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ReitValuationError("情景名称不能为空")
        clean_name = name.strip()
        if clean_name in names:
            raise ReitValuationError(f"情景名称不能重名：{clean_name}")
        names.add(clean_name)
        scenario = CashflowScenario(
            clean_name,
            item.get("years"),
            item.get("cashflows"),
            item.get("terminal_value") if item.get("terminal_value") is not None else 0.0,
        )
        last_year = scenario.years[-1]
        if maturity_year is not None and last_year > maturity_year:
            raise ReitValuationError(
                f"情景「{clean_name}」的现金流年份 {last_year} 晚于到期年 {maturity_year}"
            )
        models.append(scenario)
    return models


def _scenario_dicts(models: list[CashflowScenario]) -> list[dict[str, Any]]:
    return [
        {
            "name": scenario.name,
            "years": list(scenario.years),
            "cashflows": [float(value) for value in scenario.cashflows],
            "terminal_value": float(scenario.terminal_value),
        }
        for scenario in models
    ]


def _row_maturity_year(row: ReitValuationProfile) -> int | None:
    """读方案到期年：新列优先；老库行只有旧列，旧值原样读回。"""
    optional = getattr(row, "maturity_year_optional", None)
    if optional is not None:
        return int(optional)
    legacy = row.maturity_year
    if legacy is None or int(legacy) <= 0:
        return None
    return int(legacy)


def _profile_maturity_values(maturity_year: int | None) -> tuple[int, int | None]:
    """同时写旧列（必填，留空存 0）与新可选列，不改老库已有数据。"""
    if maturity_year is None:
        return 0, None
    return int(maturity_year), int(maturity_year)


def _profile_state_from_row(row: ReitValuationProfile) -> dict[str, Any]:
    try:
        scenarios = json.loads(row.scenarios_json or "[]")
    except ValueError:
        scenarios = []
    try:
        sources = json.loads(row.sources_json or "{}")
    except ValueError:
        sources = {}
    return {
        "name": row.name or "",
        "security_id": row.security_id,
        "maturity_year": _row_maturity_year(row),
        "scenarios": scenarios if isinstance(scenarios, list) else [],
        "discount_rate_low": row.discount_rate_low,
        "discount_rate_high": row.discount_rate_high,
        "default_buy_price": row.default_buy_price,
        "sources": sources if isinstance(sources, dict) else {},
    }


def _apply_discount_range(state: dict[str, Any], payload: ReitProfileIn) -> None:
    fields = payload.model_fields_set
    if "discount_rate_low" in fields:
        state["discount_rate_low"] = payload.discount_rate_low
    if "discount_rate_high" in fields:
        state["discount_rate_high"] = payload.discount_rate_high
    # 显式传了区间 [低, 高] 时以区间为准，避免和单独两个字段同时出现时口径不清
    if "discount_range" in fields and payload.discount_range is not None:
        values = payload.discount_range
        if len(values) != 2:
            raise ReitValuationError(f"折现率区间必须是两个数，收到 {len(values)} 个")
        state["discount_rate_low"] = values[0]
        state["discount_rate_high"] = values[1]


def _new_state_from_payload(payload: ReitProfileIn) -> dict[str, Any]:
    state: dict[str, Any] = {
        "name": (payload.name or "").strip(),
        "security_id": payload.security_id,
        "market": payload.market,
        "code": payload.code,
        "maturity_year": payload.maturity_year,
        "scenarios": _raw_scenarios(payload.scenarios),
        "discount_rate_low": DEFAULT_DISCOUNT_RANGE[0],
        "discount_rate_high": DEFAULT_DISCOUNT_RANGE[1],
        "default_buy_price": payload.default_buy_price,
        "sources": payload.sources or {},
    }
    _apply_discount_range(state, payload)
    return state


def _apply_payload_to_state(state: dict[str, Any], payload: ReitProfileIn) -> None:
    fields = payload.model_fields_set
    if "name" in fields:
        state["name"] = (payload.name or "").strip()
    if "security_id" in fields:
        state["security_id"] = payload.security_id
        state.pop("market", None)
        state.pop("code", None)
    if ("market" in fields or "code" in fields) and "security_id" not in fields:
        state["security_id"] = None
        if "market" in fields:
            state["market"] = payload.market
        if "code" in fields:
            state["code"] = payload.code
    if "maturity_year" in fields:
        state["maturity_year"] = payload.maturity_year
    if "scenarios" in fields:
        state["scenarios"] = _raw_scenarios(payload.scenarios)
    if "default_buy_price" in fields:
        state["default_buy_price"] = payload.default_buy_price
    if "sources" in fields:
        state["sources"] = payload.sources or {}
    _apply_discount_range(state, payload)


def _validate_profile_state(
    db: Session, state: dict[str, Any]
) -> tuple[Security, list[CashflowScenario], float, float, float | None, dict[str, Any]]:
    has_security = state.get("security_id") is not None or bool(
        str(state.get("code") or "").strip()
    )
    missing = _missing_required(
        has_security=has_security,
        scenarios=state.get("scenarios"),
    )
    if missing:
        raise ReitValuationError("还缺：" + "、".join(missing))
    security = _resolve_security(
        db,
        security_id=state.get("security_id"),
        market=state.get("market"),
        code=state.get("code"),
        allow_missing=False,
    )
    assert security is not None
    name = state.get("name") or ""
    if len(name) > 128:
        raise ReitValuationError("方案名称最多 128 个字符")
    maturity_year = _validate_year(state.get("maturity_year"))
    models = _build_scenarios(state.get("scenarios") or [], maturity_year)
    low, high = _validate_discount_range(
        state.get("discount_rate_low"), state.get("discount_rate_high")
    )
    buy_price = _validate_buy_price(state.get("default_buy_price"))
    sources = _validate_sources(state.get("sources"))
    # 借内核顺带校验折现率区间与情景；保存时不因为 IRR 无解而拒绝合法假设
    summarize_scenarios(
        models,
        buy_price=None,
        target_returns=DEFAULT_TARGET_RETURNS,
        discount_range=(low, high),
    )
    return security, models, low, high, buy_price, sources


def _profile_json(row: ReitValuationProfile, security: Security | None) -> dict[str, Any]:
    try:
        scenarios = json.loads(row.scenarios_json or "[]")
    except ValueError:
        scenarios = []
    try:
        sources = json.loads(row.sources_json or "{}")
    except ValueError:
        sources = {}
    return {
        "id": int(row.id),
        "name": row.name or "",
        "security": _security_brief(security) if security is not None else None,
        "maturity_year": _row_maturity_year(row),
        "scenarios": scenarios,
        "discount_rate_low": row.discount_rate_low,
        "discount_rate_high": row.discount_rate_high,
        "discount_range": [row.discount_rate_low, row.discount_rate_high],
        "default_buy_price": row.default_buy_price,
        "sources": sources,
        "version": row.version,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def _get_profile(db: Session, profile_id: int) -> ReitValuationProfile:
    row = db.get(ReitValuationProfile, int(profile_id))
    if row is None:
        raise HTTPException(404, "假设方案不存在")
    return row


def _run_json(row: ReitValuationRun) -> dict[str, Any]:
    try:
        inputs = json.loads(row.inputs_json or "{}")
    except ValueError:
        inputs = {}
    try:
        results = json.loads(row.results_json or "{}")
    except ValueError:
        results = {}
    return {
        "id": int(row.id),
        "profile_id": row.profile_id,
        "security_id": row.security_id,
        "symbol": row.symbol,
        "security_name": row.security_name,
        "inputs": inputs,
        "results": results,
        "algorithm_version": row.algorithm_version,
        "source": row.source,
        "result_name": RESULT_NAME,
        "disclaimer": DISCLAIMER,
        "created_at": _iso(row.created_at),
    }


# ---------------------------------------------------------------- 示例模板


def example_payload() -> dict[str, Any]:
    payload = json.loads(json.dumps(EXAMPLE_508001, ensure_ascii=False))
    payload["discount_range"] = [
        payload["discount_rate_low"],
        payload["discount_rate_high"],
    ]
    payload["result_name"] = RESULT_NAME
    payload["disclaimer"] = DISCLAIMER
    return payload


@router.get("/example")
def get_example() -> dict[str, Any]:
    """508001 示例假设：调研假设、非事实、可改（不落库、不算结果）。"""
    return example_payload()


def _registered_reit_security(
    db: Session, *, market: str, code: str, symbol: str
) -> Security | None:
    """当前库里已登记为公募 REIT 的标的（与 _resolve_security 同口径：两张表都是 REIT）。"""
    security = db.scalar(select(Security).where(Security.symbol == symbol))
    if security is None:
        security = db.scalar(
            select(Security).where(Security.market == market, Security.code == code)
        )
    if security is None or not registered_reit_security(db, security):
        return None
    return security


@router.post("/example/load", status_code=201)
def load_example(payload: ExampleLoadIn, db: DbSession) -> dict[str, Any]:
    """一键载入 508001 示例：只把示例数字存进当前账号的方案里，不顺手登记标的。

    508001 由标的池同步进来（或主人手工登记）；没登记时明确拒绝，不绕过登记口径。
    """
    template = example_payload()
    info = template["security"]
    security = _registered_reit_security(
        db,
        market=info["market"],
        code=info["code"],
        symbol=info["symbol"],
    )
    if security is None:
        db.rollback()
        raise HTTPException(
            422,
            f"{info['code']} 还没登记为公募 REIT，"
            "请先同步标的池或手工登记，登记完成后再载入示例",
        )
    try:
        state = {
            "name": (payload.name or template["name"]).strip(),
            "security_id": security.id,
            "maturity_year": template["maturity_year"],
            "scenarios": template["scenarios"],
            "discount_rate_low": template["discount_rate_low"],
            "discount_rate_high": template["discount_rate_high"],
            "default_buy_price": template["default_buy_price"],
            "sources": template["sources"],
        }
        (
            security,
            models,
            low,
            high,
            buy_price,
            sources,
        ) = _validate_profile_state(db, state)
        legacy_year, optional_year = _profile_maturity_values(state["maturity_year"])
        row = ReitValuationProfile(
            security_id=security.id,
            name=state["name"],
            maturity_year=legacy_year,
            maturity_year_optional=optional_year,
            scenarios_json=json.dumps(_scenario_dicts(models), ensure_ascii=False),
            discount_rate_low=low,
            discount_rate_high=high,
            default_buy_price=buy_price,
            sources_json=json.dumps(sources, ensure_ascii=False),
            version=1,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return _profile_json(row, security)
    except ReitValuationError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from exc


# ---------------------------------------------------------------- 手工登记 REIT


@router.post("/securities", dependencies=[Depends(auth.require_owner)])
def register_security(payload: RegisterReitIn, db: DbSession) -> dict[str, Any]:
    """手工登记 REIT：填代码和名称，系统补成 508001.SH 并把行业标成 REIT。"""
    try:
        security = register_reit_security(
            db,
            code=payload.code,
            name=payload.name,
            market=payload.market or "A",
        )
    except ReitValuationError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from exc
    return {"ok": True, "security": _security_brief(security)}


# ---------------------------------------------------------------- 假设方案


@router.get("/profiles")
def list_profiles(db: DbSession, security_id: int | None = None) -> dict[str, Any]:
    stmt = select(ReitValuationProfile).order_by(
        ReitValuationProfile.updated_at.desc(), ReitValuationProfile.id.desc()
    )
    if security_id is not None:
        stmt = stmt.where(ReitValuationProfile.security_id == security_id)
    rows = list(db.scalars(stmt).all())
    items = []
    for row in rows:
        security = db.get(Security, row.security_id)
        items.append(_profile_json(row, security))
    return {"items": items, "total": len(items)}


@router.post("/profiles", status_code=201)
def create_profile(payload: ReitProfileIn, db: DbSession) -> dict[str, Any]:
    try:
        state = _new_state_from_payload(payload)
        security, models, low, high, buy_price, sources = _validate_profile_state(
            db, state
        )
        legacy_year, optional_year = _profile_maturity_values(state["maturity_year"])
        row = ReitValuationProfile(
            security_id=security.id,
            name=state["name"],
            maturity_year=legacy_year,
            maturity_year_optional=optional_year,
            scenarios_json=json.dumps(_scenario_dicts(models), ensure_ascii=False),
            discount_rate_low=low,
            discount_rate_high=high,
            default_buy_price=buy_price,
            sources_json=json.dumps(sources, ensure_ascii=False),
            version=1,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return _profile_json(row, security)
    except ReitValuationError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from exc


@router.get("/profiles/{profile_id}")
def get_profile(profile_id: int, db: DbSession) -> dict[str, Any]:
    row = _get_profile(db, profile_id)
    return _profile_json(row, db.get(Security, row.security_id))


@router.put("/profiles/{profile_id}")
def update_profile(
    profile_id: int, payload: ReitProfileIn, db: DbSession
) -> dict[str, Any]:
    row = _get_profile(db, profile_id)
    try:
        state = _profile_state_from_row(row)
        _apply_payload_to_state(state, payload)
        security, models, low, high, buy_price, sources = _validate_profile_state(
            db, state
        )
        row.security_id = security.id
        row.name = state["name"]
        legacy_year, optional_year = _profile_maturity_values(state["maturity_year"])
        row.maturity_year = legacy_year
        row.maturity_year_optional = optional_year
        row.scenarios_json = json.dumps(_scenario_dicts(models), ensure_ascii=False)
        row.discount_rate_low = low
        row.discount_rate_high = high
        row.default_buy_price = buy_price
        row.sources_json = json.dumps(sources, ensure_ascii=False)
        row.version = int(row.version or 0) + 1
        row.updated_at = utcnow()
        db.commit()
        db.refresh(row)
        return _profile_json(row, security)
    except ReitValuationError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from exc


@router.delete("/profiles/{profile_id}")
def delete_profile(profile_id: int, db: DbSession) -> dict[str, Any]:
    row = _get_profile(db, profile_id)
    # 历史计算快照保留，只把指向被删方案的关联置空
    db.execute(
        update(ReitValuationRun)
        .where(ReitValuationRun.profile_id == profile_id)
        .values(profile_id=None)
    )
    db.delete(row)
    db.commit()
    return {"ok": True, "deleted_id": profile_id}


# ---------------------------------------------------------------- 试算与历史


@router.post("/calculate")
def calculate(payload: ReitCalculateIn, db: DbSession) -> dict[str, Any]:
    """按假设算账（不保存方案，但留一份计算快照）；缺项时返回还缺哪几项。"""
    profile: ReitValuationProfile | None = None
    if payload.profile_id is not None:
        profile = _get_profile(db, payload.profile_id)
        state = _profile_state_from_row(profile)
    else:
        state = {
            "name": "",
            "security_id": None,
            "maturity_year": None,
            "scenarios": None,
            "discount_rate_low": DEFAULT_DISCOUNT_RANGE[0],
            "discount_rate_high": DEFAULT_DISCOUNT_RANGE[1],
            "default_buy_price": None,
            "sources": {},
        }
    try:
        _apply_payload_to_state(state, payload)
        has_security_ref = state.get("security_id") is not None or bool(
            str(state.get("code") or "").strip()
        )
        # 先判断标的是否已登记，再报缺项：未登记就直接说未登记，别让用户白填参数
        security: Security | None = None
        if has_security_ref:
            security = _resolve_security(
                db,
                security_id=state.get("security_id"),
                market=state.get("market"),
                code=state.get("code"),
                allow_missing=False,
            )
        elif profile is not None:
            security = db.get(Security, profile.security_id)
            if security is not None and not registered_reit_security(db, security):
                if is_reit(security.industry):
                    raise ReitValuationError("这个标的还没登记为公募 REIT，请先手工登记")
                raise ReitValuationError(
                    "只支持公募 REIT，股票、ETF 等非 REIT 标的没有这个功能"
                )
        missing = _missing_required(
            has_security=security is not None,
            scenarios=state.get("scenarios"),
        )
        if missing:
            return {
                "ready": False,
                "missing": missing,
                "message": "还缺：" + "、".join(missing),
                "result_name": RESULT_NAME,
                "disclaimer": DISCLAIMER,
            }
        assert security is not None

        maturity_year = _validate_year(state.get("maturity_year"))
        models = _build_scenarios(state.get("scenarios") or [], maturity_year)
        low, high = _validate_discount_range(
            state.get("discount_rate_low"), state.get("discount_rate_high")
        )
        buy_price = _validate_buy_price(state.get("default_buy_price"))
        sources = _validate_sources(state.get("sources"))
        target_returns = (
            tuple(payload.target_returns)
            if payload.target_returns is not None
            else DEFAULT_TARGET_RETURNS
        )
        summaries = summarize_scenarios(
            models,
            buy_price=buy_price,
            target_returns=target_returns,
            discount_range=(low, high),
        )
    except ReitValuationError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from exc

    warnings: list[str] = []
    if buy_price is None:
        warnings.append("没填默认买入价：不算实际年化，避免编一个买入价")
    scenarios_out: list[dict[str, Any]] = []
    for scenario, summary in zip(models, summaries, strict=True):
        scenarios_out.append(
            {
                "name": scenario.name,
                "years": list(scenario.years),
                "cashflows": [float(value) for value in scenario.cashflows],
                "terminal_value": float(scenario.terminal_value),
                "present_value_range": {
                    "low": summary.present_value_range.low,
                    "high": summary.present_value_range.high,
                },
                "irr_percent": summary.irr_percent,
                "target_prices": [
                    {
                        "target_return": item.target_return,
                        "max_price": item.max_price,
                    }
                    for item in summary.target_prices
                ],
            }
        )

    inputs_snapshot = {
        "profile_id": int(profile.id) if profile is not None else None,
        "name": state.get("name") or "",
        "security": _security_brief(security),
        "maturity_year": maturity_year,
        "scenarios": _scenario_dicts(models),
        "discount_rate_low": low,
        "discount_rate_high": high,
        "discount_range": [low, high],
        "default_buy_price": buy_price,
        "sources": sources,
        "target_returns": [float(value) for value in target_returns],
    }
    result_core: dict[str, Any] = {
        "ready": True,
        "result_name": RESULT_NAME,
        "disclaimer": DISCLAIMER,
        "algorithm_version": ALGORITHM_VERSION,
        "inputs": inputs_snapshot,
        "missing": [],
        "warnings": warnings,
        "scenarios": scenarios_out,
    }
    run = ReitValuationRun(
        profile_id=int(profile.id) if profile is not None else None,
        security_id=int(security.id),
        symbol=security.symbol,
        security_name=security.name,
        inputs_json=json.dumps(inputs_snapshot, ensure_ascii=False),
        results_json=json.dumps(result_core, ensure_ascii=False),
        algorithm_version=ALGORITHM_VERSION,
        source=payload.source,
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    return {
        **result_core,
        "run_id": int(run.id),
        "profile_id": int(profile.id) if profile is not None else None,
        "source": run.source,
        "created_at": _iso(run.created_at),
    }


@router.get("/runs")
def list_runs(
    db: DbSession,
    security_id: int | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    take = min(max(int(limit), 1), 200)
    stmt = (
        select(ReitValuationRun)
        .order_by(ReitValuationRun.created_at.desc(), ReitValuationRun.id.desc())
        .limit(take)
    )
    if security_id is not None:
        stmt = stmt.where(ReitValuationRun.security_id == security_id)
    rows = list(db.scalars(stmt).all())
    return {"items": [_run_json(row) for row in rows], "total": len(rows)}


@router.get("/runs/{run_id}")
def get_run(run_id: int, db: DbSession) -> dict[str, Any]:
    row = db.get(ReitValuationRun, int(run_id))
    if row is None:
        raise HTTPException(404, "计算历史不存在")
    return _run_json(row)
