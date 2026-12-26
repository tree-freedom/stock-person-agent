"""训练场：模拟账户、下单校验、训练小结与规则草案。

边界（用户定的）：
- 模拟账户和实盘共用 trades 表，靠 account 列分开；旧读点一律过滤 real。
- 只按真实 A 股规则做轻校验：A 股 100 股整数倍、T+1、自动算手续费；港股 1 股起、T+0。
- 只记事实，不给买卖建议；口径阈值只有用户点「采纳」才改。
- 规则草案发给模型的数据不含代码、股价、金额、资金和初始资金。
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections import defaultdict
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from stock_agent import live_quotes
from stock_agent.app_settings import research_effort, research_model
from stock_agent.config import get_settings
from stock_agent.connections import llm_configured
from stock_agent.criteria import (
    CriterionError,
    CriterionNotFound,
    list_criteria,
    update_criterion,
)
from stock_agent.database import (
    ACCOUNT_REAL,
    ACCOUNT_SIM,
    Analysis,
    Criterion,
    JudgmentSnapshot,
    PriceTrigger,
    ScanCandidate,
    Security,
    SecurityIndustry,
    SecurityUniverse,
    SentinelCandidate,
    SimAccount,
    SimOrder,
    Trade,
    TrainingRule,
    Watchlist,
    utcnow,
)
from stock_agent.sources import tencent
from stock_agent.trades import (
    TradeImportError,
    TradeNotFound,
    TradeNotManual,
    _market_code,
    _trade_date,
    real_review_facts,
    trade_json,
    valuation_percentile,
)

logger = logging.getLogger(__name__)

DEFAULT_INITIAL_CASH = 1_000_000.0
DEFAULT_BUY_FEE_RATE = 0.00025
DEFAULT_SELL_FEE_RATE = 0.00075
SAMPLE_TRADE_TARGET = 20
SAMPLE_STOCK_TARGET = 8
MIN_TAG_SAMPLE = 3
MAX_DRAFT_RULES = 3
MAX_DRAFT_RECORDS = 300
# 规则草案来源：sim 模拟训练场 / real 实盘复盘；两路草案互不覆盖
SOURCE_SIM = "sim"
SOURCE_REAL = "real"
RULE_SOURCES = (SOURCE_SIM, SOURCE_REAL)

ACTIVE_SIDES = {"buy", "add", "sell", "reduce"}
ALLOWED_SIDES = ("buy", "add", "sell", "reduce", "hold", "note")
JUDGED_SIDES = {"buy", "add", "sell", "reduce", "hold"}

ORDER_PENDING = "pending"
ORDER_FILLED = "filled"
ORDER_CANCELLED = "cancelled"
ORDER_EXPIRED = "expired"
ORDER_SIDES = ("buy", "sell")
# 委托撮合与冻结校验串行跑（同进程多请求）；可重入，撮合内层会再次获取
_ORDER_LOCK = threading.RLock()

REASON_TAGS: tuple[str, ...] = (
    "估值便宜",
    "估值贵了",
    "看懂了业务",
    "基本面变好",
    "有催化事件",
    "逻辑变了",
    "止损",
    "止盈",
    "摊低成本",
    "减仓控风险",
    "换仓",
    "拿着等验证",
    "手痒试试",
    "其他",
)

SIDE_LABELS = {
    "buy": "买入",
    "add": "加仓",
    "sell": "卖出",
    "reduce": "减仓",
    "hold": "只记持有",
    "note": "备注",
}

BJ_PREFIXES = ("4", "8", "92")


class TrainingError(ValueError):
    """训练场参数 / 状态不对。"""


class TrainingAccountExists(TrainingError):
    """模拟账户已存在。"""


class TrainingNotEnough(TrainingError):
    """样本还不够门槛。"""


class TrainingNoModel(TrainingError):
    """没配置研究模型。"""


class TrainingRuleNotFound(TrainingError):
    """规则草案不存在。"""


class TrainingRuleError(TrainingError):
    """规则草案状态不对，或没法采纳。"""


class TrainingOrderNotFound(TrainingError):
    """模拟委托不存在。"""


# ---------------------------------------------------------------------------
# 模拟账户与流水
# ---------------------------------------------------------------------------


def get_sim_account(db: Session) -> SimAccount | None:
    return db.scalar(select(SimAccount).order_by(SimAccount.id).limit(1))


def create_sim_account(db: Session, initial_cash: float | None = None) -> dict[str, Any]:
    """建模拟账户：只建一次，初始资金建户时定，之后不可改。"""
    if get_sim_account(db) is not None:
        raise TrainingAccountExists("模拟账户已经建好了，初始资金不能再改")
    cash = DEFAULT_INITIAL_CASH if initial_cash is None else float(initial_cash)
    if cash != cash or cash <= 0 or cash > 1e12:  # NaN 也挡掉
        raise TrainingError("初始资金要是大于 0 的数字")
    row = SimAccount(
        initial_cash=round(cash, 2),
        buy_fee_rate=DEFAULT_BUY_FEE_RATE,
        sell_fee_rate=DEFAULT_SELL_FEE_RATE,
    )
    db.add(row)
    db.commit()
    return account_summary(db)


def _sim_rows(db: Session) -> list[Trade]:
    return list(
        db.scalars(
            select(Trade)
            .where(Trade.account == ACCOUNT_SIM)
            .order_by(Trade.trade_date, Trade.id)
        ).all()
    )


def _real_rows(db: Session) -> list[Trade]:
    return list(
        db.scalars(
            select(Trade)
            .where(Trade.account == ACCOUNT_REAL)
            .order_by(Trade.trade_date, Trade.id)
        ).all()
    )


def _check_source(source: str) -> str:
    if source not in RULE_SOURCES:
        raise TrainingError(f"没有「{source}」这个来源")
    return source


def _spec_of(row: Trade) -> dict[str, Any]:
    price = float(row.price or 0.0)
    shares = abs(float(row.shares or 0.0))
    amount = row.amount if row.amount is not None else price * shares
    return {
        "id": row.id,
        "market": row.market,
        "code": row.code,
        "name": row.name or row.code,
        "side": row.side,
        "trade_date": row.trade_date,
        "price": price,
        "shares": shares,
        "amount": float(amount or 0.0),
        "fee": float(row.fee or 0.0),
    }


def _replay(account: SimAccount, specs: list[dict[str, Any]]) -> dict[str, Any]:
    """按日期重放模拟流水：算资金 / 持仓 / 校验资金、100 股、T+1。

    任何一笔违规都抛 TradeImportError，并说清卡在哪一天哪一笔。
    """
    cash = float(account.initial_cash)
    book: dict[tuple[str, str], dict[str, Any]] = {}
    day_buys: dict[tuple[str, str], float] = defaultdict(float)
    current_day = ""
    ordered = sorted(
        specs,
        key=lambda spec: (
            spec["trade_date"],
            spec["id"] if spec["id"] is not None else 10**12,
        ),
    )
    for spec in ordered:
        if spec["trade_date"] != current_day:
            current_day = spec["trade_date"]
            day_buys = defaultdict(float)
        side = spec["side"]
        if side not in ACTIVE_SIDES:
            continue
        key = (spec["market"], spec["code"])
        label = spec["name"] or spec["code"]
        qty = float(spec["shares"])
        if side in ("buy", "add"):
            cost = float(spec["amount"]) + float(spec["fee"])
            if cost > cash + 0.005:
                raise TradeImportError(
                    f"{spec['trade_date']} 买入 {label} 资金不足：需要 ¥{cost:,.2f}，"
                    f"可用 ¥{max(cash, 0.0):,.2f}"
                )
            entry = book.setdefault(
                key,
                {
                    "market": spec["market"],
                    "code": spec["code"],
                    "name": spec["name"] or spec["code"],
                    "shares": 0.0,
                    "cost": 0.0,
                    "last_date": spec["trade_date"],
                },
            )
            if spec["name"]:
                entry["name"] = spec["name"]
            entry["shares"] += qty
            entry["cost"] += float(spec["price"]) * qty
            entry["last_date"] = max(entry["last_date"], spec["trade_date"])
            cash -= cost
            if spec["market"] == "A":
                day_buys[key] += qty
        else:  # sell / reduce
            entry = book.get(key)
            held = float(entry["shares"]) if entry else 0.0
            sellable = held if spec["market"] == "HK" else held - day_buys.get(key, 0.0)
            sellable = max(0.0, sellable)
            if qty > sellable + 1e-6:
                reason = (
                    "当日买入 T+1 不可卖"
                    if spec["market"] == "A" and sellable < held
                    else "持仓不足"
                )
                raise TradeImportError(
                    f"{spec['trade_date']} 卖出 {label} {qty:g} 股"
                    f"超过可卖 {sellable:g} 股（{reason}）"
                )
            proceeds = float(spec["amount"]) - float(spec["fee"])
            cash += proceeds
            average = float(entry["cost"]) / held if held > 1e-9 else 0.0
            entry["shares"] = max(0.0, held - qty)
            entry["cost"] = max(0.0, float(entry["cost"]) - average * qty)
            if entry["shares"] <= 1e-6:
                entry["shares"] = 0.0
                entry["cost"] = 0.0
    positions = {
        key: value for key, value in book.items() if float(value["shares"]) > 1e-6
    }
    return {"cash": round(cash, 2), "book": positions}


def _validated(
    account: SimAccount,
    *,
    market: str,
    code: str,
    side: str,
    trade_date: str,
    price: float | None,
    shares: float | None,
    reason_tag: str | None,
    resolved: tuple[str, str] | None = None,
    require_reason: bool = True,
) -> dict[str, Any]:
    """校验并算好金额与手续费（后端同一公式重算，不信前端传来的费用）。"""
    if side not in ALLOWED_SIDES:
        raise TradeImportError(f"动作只能是：{'、'.join(ALLOWED_SIDES)}")
    if not str(code or "").strip():
        raise TradeImportError("代码不能为空")
    day = _trade_date(trade_date)
    if not day:
        raise TradeImportError("日期认不出来，要 YYYY-MM-DD")
    if day > date.today().isoformat():
        raise TradeImportError("模拟交易日期不能晚于今天")
    if resolved is not None:
        resolved_market, resolved_code = resolved
    else:
        market_code = _market_code(code)
        resolved_market = market_code[0] or str(market or "").strip()
        resolved_code = market_code[1] or str(code).strip()
    resolved_market = (resolved_market or "").upper()
    if resolved_market not in ("A", "HK"):
        raise TradeImportError("市场只能是 A 或 HK")
    tag = (reason_tag or "").strip()
    if require_reason:
        if tag not in REASON_TAGS:
            raise TradeImportError("理由标签要选一个：" + " / ".join(REASON_TAGS))
    elif tag and tag not in REASON_TAGS:
        raise TradeImportError("理由标签不在可选范围：" + " / ".join(REASON_TAGS))
    if price is not None and price < 0:
        raise TradeImportError("价格不能是负数")
    if side in ACTIVE_SIDES:
        if price is None or price <= 0:
            raise TradeImportError("价格要大于 0")
        if shares is None or shares <= 0:
            raise TradeImportError("股数要大于 0")
        qty = abs(float(shares))
        if resolved_market == "A":
            if abs(qty / 100 - round(qty / 100)) > 1e-6:
                raise TradeImportError("A 股数量要 100 股的整数倍")
        elif abs(qty - round(qty)) > 1e-6:
            raise TradeImportError("股数要整数")
        unit_price = float(price)
        amount = round(unit_price * qty, 2)
        rate = account.buy_fee_rate if side in ("buy", "add") else account.sell_fee_rate
        fee = round(unit_price * qty * rate, 2)
        clean_price: float | None = unit_price
        clean_shares: float | None = qty
    else:
        clean_price = float(price) if price is not None else None
        clean_shares = abs(float(shares)) if shares is not None else None
        amount = (
            round(clean_price * clean_shares, 2)
            if clean_price is not None and clean_shares is not None
            else None
        )
        fee = None
    return {
        "market": resolved_market,
        "code": resolved_code,
        "trade_date": day,
        "price": clean_price,
        "shares": clean_shares,
        "amount": amount,
        "fee": fee,
        "reason_tag": tag,
    }


def _sim_manual_trade(db: Session, trade_id: int, verb: str) -> Trade:
    row = db.get(Trade, trade_id)
    if row is None or row.account != ACCOUNT_SIM:
        raise TradeNotFound("这笔模拟交易不存在")
    if not (row.source or "").startswith("manual"):
        if (row.source or "") == "sim_order":
            raise TradeNotManual(f"委托成交不能{verb}，只能{verb}手动记录的交易")
        raise TradeNotManual(f"导入的流水不能{verb}，只能{verb}手动记录的交易")
    return row


def record_sim_trade(
    db: Session,
    *,
    market: str,
    code: str,
    side: str,
    trade_date: str,
    price: float | None = None,
    shares: float | None = None,
    reason: str = "",
    name: str = "",
    reason_tag: str = "",
    horizon: str = "",
    invalidation: str = "",
) -> dict[str, Any]:
    """记一笔模拟成交：按真实 A 股轻规则校验，自动算费用，抓当时快照。"""
    account = get_sim_account(db)
    if account is None:
        raise TrainingError("先创建模拟账户")
    clean = _validated(
        account,
        market=market,
        code=code,
        side=side,
        trade_date=trade_date,
        price=price,
        shares=shares,
        reason_tag=reason_tag,
    )
    context = _build_context(db, clean["market"], clean["code"], clean["trade_date"])
    if not name and context and context.get("name"):
        name = str(context["name"])[:128]
    row = Trade(
        market=clean["market"],
        code=clean["code"],
        name=name,
        side=side,
        trade_date=clean["trade_date"],
        price=clean["price"],
        shares=clean["shares"],
        amount=clean["amount"],
        fee=clean["fee"],
        reason=reason,
        source="manual",
        fingerprint="",
        account=ACCOUNT_SIM,
        reason_tag=clean["reason_tag"],
        horizon=(horizon or "").strip(),
        invalidation=(invalidation or "").strip(),
        context_json=json.dumps(context, ensure_ascii=False) if context else "",
    )
    specs = [_spec_of(item) for item in _sim_rows(db)]
    trial_specs = [*specs, _spec_of(row)]
    _replay(account, trial_specs)
    _check_reservations(account, trial_specs, _active_pending_orders(db))
    db.add(row)
    db.commit()
    return trade_json(row)


def update_sim_trade(
    db: Session,
    trade_id: int,
    *,
    side: str,
    trade_date: str,
    price: float | None = None,
    shares: float | None = None,
    reason: str = "",
    reason_tag: str | None = None,
    horizon: str | None = None,
    invalidation: str | None = None,
) -> dict[str, Any]:
    """改一笔模拟记录：股票不变，改完按日期重放校验（资金 / T+1 / 100 股）。"""
    row = _sim_manual_trade(db, trade_id, "改")
    account = get_sim_account(db)
    if account is None:
        raise TrainingError("先创建模拟账户")
    tag = row.reason_tag if reason_tag is None else reason_tag
    clean = _validated(
        account,
        market=row.market,
        code=row.code,
        side=side,
        trade_date=trade_date,
        price=price,
        shares=shares,
        reason_tag=tag,
        resolved=(row.market, row.code),
    )
    specs = [_spec_of(item) for item in _sim_rows(db) if item.id != trade_id]
    new_spec = {
        "id": row.id,
        "market": row.market,
        "code": row.code,
        "name": row.name or row.code,
        "side": side,
        "trade_date": clean["trade_date"],
        "price": clean["price"] or 0.0,
        "shares": clean["shares"] or 0.0,
        "amount": clean["amount"] or 0.0,
        "fee": clean["fee"] or 0.0,
    }
    trial_specs = [*specs, new_spec]
    _replay(account, trial_specs)
    _check_reservations(account, trial_specs, _active_pending_orders(db))
    row.side = side
    row.trade_date = clean["trade_date"]
    row.price = clean["price"]
    row.shares = clean["shares"]
    row.amount = clean["amount"]
    row.fee = clean["fee"]
    row.reason = reason
    row.reason_tag = clean["reason_tag"]
    if horizon is not None:
        row.horizon = horizon.strip()
    if invalidation is not None:
        row.invalidation = invalidation.strip()
    db.commit()
    return trade_json(row)


def delete_sim_trade(db: Session, trade_id: int) -> dict[str, Any]:
    """删一笔模拟记录：删完重放剩余流水，后面的卖出因此违规就拒绝。"""
    row = _sim_manual_trade(db, trade_id, "删")
    account = get_sim_account(db)
    if account is None:
        raise TrainingError("先创建模拟账户")
    specs = [_spec_of(item) for item in _sim_rows(db) if item.id != trade_id]
    _replay(account, specs)
    _check_reservations(account, specs, _active_pending_orders(db))
    db.delete(row)
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# 模拟委托单：限价挂单、冻结、改单 / 撤单、按现价撮合
# ---------------------------------------------------------------------------


def _order_iso(value: datetime | None) -> str:
    """SQLite 读回来的时间是 naive UTC，补上时区再输出，前端才能换成本地时间。"""
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


def order_json(row: SimOrder) -> dict[str, Any]:
    return {
        "id": row.id,
        "market": row.market,
        "code": row.code,
        "name": row.name or row.code,
        "side": row.side,
        "order_type": row.order_type or "limit",
        "price": row.price,
        "shares": row.shares,
        "status": row.status,
        "order_date": row.order_date,
        "filled_price": row.filled_price,
        "filled_at": _order_iso(row.filled_at),
        "trade_id": row.trade_id,
        "reason_tag": row.reason_tag or "",
        "horizon": row.horizon or "",
        "invalidation": row.invalidation or "",
        "created_at": _order_iso(row.created_at),
    }


def _expire_stale_orders(db: Session) -> int:
    """当日有效：过了委托日还挂着的单子标成已过期（冻结随之释放）。"""
    today = date.today().isoformat()
    rows = list(
        db.scalars(
            select(SimOrder).where(
                SimOrder.account == ACCOUNT_SIM,
                SimOrder.status == ORDER_PENDING,
                SimOrder.order_date < today,
            )
        ).all()
    )
    for row in rows:
        row.status = ORDER_EXPIRED
        row.updated_at = utcnow()
    if rows:
        db.commit()
    return len(rows)


def _active_pending_orders(db: Session) -> list[SimOrder]:
    """今天还挂着的委托（顺手把过期的落库成 expired）。"""
    _expire_stale_orders(db)
    rows = db.scalars(
        select(SimOrder)
        .where(
            SimOrder.account == ACCOUNT_SIM,
            SimOrder.status == ORDER_PENDING,
            SimOrder.order_date == date.today().isoformat(),
        )
        .order_by(SimOrder.id)
    ).all()
    return list(rows)


def _frozen_of(
    account: SimAccount, orders: list[SimOrder]
) -> tuple[float, dict[tuple[str, str], float]]:
    """挂单冻结：买冻结「限价 × 数量 + 费用」，卖冻结可卖股数。"""
    cash = 0.0
    sells: dict[tuple[str, str], float] = defaultdict(float)
    for order in orders:
        if order.status != ORDER_PENDING:
            continue
        qty = float(order.shares or 0.0)
        price = float(order.price or 0.0)
        if order.side == "buy":
            cash += round(price * qty, 2) + round(price * qty * account.buy_fee_rate, 2)
        elif order.side == "sell":
            sells[(order.market, order.code)] += qty
    return round(cash, 2), dict(sells)


def _check_reservations(
    account: SimAccount,
    specs: list[dict[str, Any]],
    orders: list[SimOrder],
    *,
    exclude_order_id: int | None = None,
) -> None:
    """校验挂单冻结：成交流水之后，仍要留够挂单冻结的资金与可卖。"""
    pending = [
        order
        for order in orders
        if order.status == ORDER_PENDING
        and (exclude_order_id is None or order.id != exclude_order_id)
    ]
    if not pending:
        return
    state = _replay(account, specs)
    frozen_cash, frozen_sells = _frozen_of(account, pending)
    cash = float(state["cash"])
    if frozen_cash > cash + 0.005:
        raise TradeImportError(
            f"挂单冻结资金不够：挂单冻结 ¥{frozen_cash:,.2f}，"
            f"成交后只剩 ¥{max(cash, 0.0):,.2f}"
        )
    today = date.today().isoformat()
    today_buys: dict[tuple[str, str], float] = defaultdict(float)
    for spec in specs:
        if spec["trade_date"] == today and spec["side"] in ("buy", "add"):
            today_buys[(spec["market"], spec["code"])] += float(spec["shares"])
    for key, qty in frozen_sells.items():
        entry = state["book"].get(key)
        held = float(entry["shares"]) if entry else 0.0
        available = held if key[0] == "HK" else max(0.0, held - today_buys.get(key, 0.0))
        if qty > available + 1e-6:
            label = (entry or {}).get("name") or key[1]
            raise TradeImportError(
                f"挂单卖出 {label} 冻结可卖不足：可卖 {available:g} 股，挂单 {qty:g} 股"
            )


def _order_fields(
    account: SimAccount,
    *,
    market: str,
    code: str,
    side: str,
    price: float | None,
    shares: float | None,
    reason_tag: str,
) -> dict[str, Any]:
    if side not in ORDER_SIDES:
        raise TradeImportError("委托方向只能是买入或卖出")
    return _validated(
        account,
        market=market,
        code=code,
        side=side,
        trade_date=date.today().isoformat(),
        price=price,
        shares=shares,
        reason_tag=reason_tag,
        require_reason=False,
    )


def create_order(
    db: Session,
    *,
    market: str,
    code: str,
    side: str,
    price: float | None,
    shares: float | None,
    name: str = "",
    reason_tag: str = "",
    horizon: str = "",
    invalidation: str = "",
) -> dict[str, Any]:
    """下一笔限价委托：买现价 ≤ 限价、卖现价 ≥ 限价成交（成交价按当时现价）。

    挂单期间买冻结「限价 × 数量 + 费用」、卖冻结可卖；当日有效，撤单即释放。
    """
    with _ORDER_LOCK:
        account = get_sim_account(db)
        if account is None:
            raise TrainingError("先创建模拟账户")
        clean = _order_fields(
            account,
            market=market,
            code=code,
            side=side,
            price=price,
            shares=shares,
            reason_tag=reason_tag,
        )
        if not name:
            try:
                name, _ = _lookup_profile(db, clean["market"], clean["code"])
            except Exception:  # noqa: BLE001 - 名称拿不到不影响委托
                name = ""
        row = SimOrder(
            account=ACCOUNT_SIM,
            market=clean["market"],
            code=clean["code"],
            name=name[:128],
            side=side,
            order_type="limit",
            price=clean["price"],
            shares=clean["shares"],
            status=ORDER_PENDING,
            order_date=date.today().isoformat(),
            reason_tag=clean["reason_tag"],
            horizon=(horizon or "").strip(),
            invalidation=(invalidation or "").strip(),
        )
        specs = [_spec_of(item) for item in _sim_rows(db)]
        pending = _active_pending_orders(db)
        _check_reservations(account, specs, [*pending, row])
        db.add(row)
        db.commit()
        db.refresh(row)
        try:
            match_pending_orders(db, market=row.market, code=row.code)
        except Exception:  # noqa: BLE001 - 行情挂了就先留着挂单
            logger.info("新建委托后撮合没跑成，先留挂单", exc_info=True)
        db.refresh(row)
        return order_json(row)


def update_order(
    db: Session, order_id: int, *, price: float | None = None, shares: float | None = None
) -> dict[str, Any]:
    """改单：只改挂单中的价格 / 数量；重算冻结并校验资金 / 可卖。"""
    with _ORDER_LOCK:
        _expire_stale_orders(db)
        row = db.get(SimOrder, order_id)
        if row is None or row.account != ACCOUNT_SIM:
            raise TrainingOrderNotFound("这笔委托不存在")
        if row.status != ORDER_PENDING:
            raise TrainingError("只有挂单中的委托能改")
        account = get_sim_account(db)
        if account is None:
            raise TrainingError("先创建模拟账户")
        clean = _validated(
            account,
            market=row.market,
            code=row.code,
            side=row.side,
            trade_date=date.today().isoformat(),
            price=row.price if price is None else price,
            shares=row.shares if shares is None else shares,
            reason_tag=row.reason_tag,
            resolved=(row.market, row.code),
            require_reason=False,
        )
        trial = SimOrder(
            account=ACCOUNT_SIM,
            market=row.market,
            code=row.code,
            name=row.name,
            side=row.side,
            order_type="limit",
            price=clean["price"],
            shares=clean["shares"],
            status=ORDER_PENDING,
            order_date=row.order_date,
            reason_tag=row.reason_tag,
        )
        pending = [item for item in _active_pending_orders(db) if item.id != row.id]
        specs = [_spec_of(item) for item in _sim_rows(db)]
        _check_reservations(account, specs, [*pending, trial])
        row.price = clean["price"]
        row.shares = clean["shares"]
        row.updated_at = utcnow()
        db.commit()
        try:
            match_pending_orders(db, market=row.market, code=row.code)
        except Exception:  # noqa: BLE001 - 行情挂了就先留挂单
            logger.info("改单后撮合没跑成，先留挂单", exc_info=True)
        db.refresh(row)
        return order_json(row)


def cancel_order(db: Session, order_id: int) -> dict[str, Any]:
    """撤单：只有挂单中的能撤；撤完冻结自然释放。"""
    with _ORDER_LOCK:
        _expire_stale_orders(db)
        row = db.get(SimOrder, order_id)
        if row is None or row.account != ACCOUNT_SIM:
            raise TrainingOrderNotFound("这笔委托不存在")
        if row.status == ORDER_FILLED:
            raise TrainingError("这笔委托已成交，不能撤单")
        if row.status != ORDER_PENDING:
            raise TrainingError("这笔委托已结束，不能撤单")
        row.status = ORDER_CANCELLED
        row.updated_at = utcnow()
        db.commit()
        db.refresh(row)
        return order_json(row)


def _fill_order(db: Session, order: SimOrder, current_price: float) -> bool:
    """按现价把一笔挂单落成成交：写 trades（source=sim_order）并关单。"""
    if order.status != ORDER_PENDING:
        return False
    account = get_sim_account(db)
    if account is None:
        raise TrainingError("先创建模拟账户")
    fill_price = round(float(current_price), 2)
    if fill_price <= 0:
        raise TradeImportError("现价无效，暂不能成交")
    rows = _sim_rows(db)
    specs = [_spec_of(item) for item in rows]
    state = _replay(account, specs)
    held = float((state["book"].get((order.market, order.code)) or {}).get("shares", 0.0))
    qty = float(order.shares or 0.0)
    if order.side == "buy":
        side = "add" if held > 1e-6 else "buy"
    else:
        side = "reduce" if held > qty + 1e-6 else "sell"
    today = date.today().isoformat()
    clean = _validated(
        account,
        market=order.market,
        code=order.code,
        side=side,
        trade_date=today,
        price=fill_price,
        shares=qty,
        reason_tag=order.reason_tag,
        resolved=(order.market, order.code),
        require_reason=False,
    )
    context = _build_context(db, order.market, order.code, today)
    name = order.name or (str(context.get("name") or "") if context else "")
    trade = Trade(
        market=order.market,
        code=order.code,
        name=name[:128],
        side=side,
        trade_date=clean["trade_date"],
        price=clean["price"],
        shares=clean["shares"],
        amount=clean["amount"],
        fee=clean["fee"],
        reason="",
        source="sim_order",
        fingerprint="",
        account=ACCOUNT_SIM,
        reason_tag=clean["reason_tag"],
        horizon=order.horizon or "",
        invalidation=order.invalidation or "",
        context_json=json.dumps(context, ensure_ascii=False) if context else "",
    )
    trial_specs = [*specs, _spec_of(trade)]
    _replay(account, trial_specs)
    pending = _active_pending_orders(db)
    _check_reservations(account, trial_specs, pending, exclude_order_id=order.id)
    db.add(trade)
    db.flush()
    order.status = ORDER_FILLED
    order.filled_price = clean["price"]
    order.filled_at = utcnow()
    order.trade_id = trade.id
    order.updated_at = utcnow()
    db.commit()
    return True


def match_pending_orders(
    db: Session,
    *,
    market: str | None = None,
    code: str | None = None,
    price_map: dict[tuple[str, str], float] | None = None,
) -> int:
    """按现价撮合挂单：买现价 ≤ 限价、卖现价 ≥ 限价时成交（成交价按现价）。

    行情取不到就跳过，挂单保持不变；返回本次成交笔数。
    """
    with _ORDER_LOCK:
        _expire_stale_orders(db)
        stmt = select(SimOrder).where(
            SimOrder.account == ACCOUNT_SIM,
            SimOrder.status == ORDER_PENDING,
        )
        if market and code:
            stmt = stmt.where(SimOrder.market == market, SimOrder.code == code)
        rows = list(db.scalars(stmt.order_by(SimOrder.id)).all())
        if not rows:
            return 0
        prices: dict[tuple[str, str], float] = dict(price_map or {})
        keys = {(row.market, row.code) for row in rows}
        missing = [key for key in keys if key not in prices]
        if missing:
            symbols = {_symbol(key[0], key[1]): key for key in missing}
            try:
                raw = live_quotes.get_quotes(list(symbols))
            except Exception:  # noqa: BLE001 - 行情挂了就留着挂单
                raw = {}
            for symbol, key in symbols.items():
                quote = _quote_from(raw, symbol)
                raw_price = quote.get("last_price")
                if isinstance(raw_price, (int, float)) and raw_price > 0:
                    prices[key] = float(raw_price)
        filled = 0
        for row in rows:
            current = prices.get((row.market, row.code))
            if current is None:
                continue
            limit = float(row.price)
            hit = current <= limit + 1e-9 if row.side == "buy" else current >= limit - 1e-9
            if not hit:
                continue
            try:
                if _fill_order(db, row, current):
                    filled += 1
            except (TradeImportError, TrainingError) as exc:
                logger.info("委托 #%s 成交失败：%s", row.id, exc)
        return filled


def list_orders(db: Session, limit: int = 100) -> list[dict[str, Any]]:
    """委托列表：先按现价撮合（过期自动标记），再按时间倒序返回。"""
    match_pending_orders(db)
    size = max(1, min(500, int(limit or 100)))
    rows = db.scalars(
        select(SimOrder)
        .where(SimOrder.account == ACCOUNT_SIM)
        .order_by(SimOrder.created_at.desc(), SimOrder.id.desc())
        .limit(size)
    ).all()
    return [order_json(row) for row in rows]


# ---------------------------------------------------------------------------
# 保存时的快照（抓不到就 null，不挡保存）
# ---------------------------------------------------------------------------


def _symbol(market: str, code: str) -> str:
    if market == "HK":
        return f"hk{code}"
    if code.startswith(BJ_PREFIXES):
        return f"bj{code}"
    prefix = "sh" if code.startswith(("5", "6", "9")) else "sz"
    return f"{prefix}{code}"


def _normalize_target(market: str, code: str) -> tuple[str, str]:
    resolved_market = (market or "").strip().upper()
    raw = str(code or "").strip().upper()
    if resolved_market not in ("A", "HK"):
        parsed = _market_code(raw)
        return (parsed[0] or "A"), (parsed[1] or raw)
    if raw.startswith(("SH", "SZ", "BJ", "HK")):
        raw = raw[2:]
    if "." in raw:
        raw = raw.split(".")[0]
    if resolved_market == "HK" and raw.isdigit():
        raw = raw.zfill(5)
    return resolved_market, raw


def _quote_from(raw: dict[str, dict[str, Any]], symbol: str) -> dict[str, Any]:
    """tencent.quotes 返回的键带 v_ 前缀（如 v_sh600519）；兼容不带前缀的测试桩。"""
    return raw.get("v_" + symbol) or raw.get(symbol) or {}


def _quote_number(value: Any) -> float | None:
    """行情字段转数字：非数字 / NaN / 负数都按取不到处理。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number) or number < 0:
        return None
    return number


def _quote_levels(value: Any) -> list[dict[str, float]]:
    if not isinstance(value, list):
        return []
    levels: list[dict[str, float]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        price = _quote_number(item.get("price"))
        volume = _quote_number(item.get("volume"))
        if price is None or price <= 0 or volume is None:
            continue
        levels.append({"price": round(price, 3), "volume": round(volume, 2)})
    return levels


def lookup_quote(db: Session, market: str, code: str) -> dict[str, Any]:
    """交易页行情：现价 / 昨收 / 涨跌 + 开高低 / 量额 / 换手振幅 / 涨跌停 / 五档盘口。

    行情取不到返回空价格与空盘口，不报错、不挡下单。
    """
    resolved_market, resolved_code = _normalize_target(market, code)
    symbol = _symbol(resolved_market, resolved_code)
    quote: dict[str, Any] = {}
    try:
        quote = _quote_from(live_quotes.get_quotes([symbol]), symbol)
    except Exception:  # noqa: BLE001 - 行情挂了就只给名称
        quote = {}
    raw_price = quote.get("last_price")
    raw_prev = quote.get("prev_close")
    price = float(raw_price) if isinstance(raw_price, (int, float)) and raw_price > 0 else None
    prev_close = float(raw_prev) if isinstance(raw_prev, (int, float)) and raw_prev > 0 else None
    change_pct = (
        round((price - prev_close) / prev_close * 100, 2)
        if price is not None and prev_close is not None
        else None
    )
    open_price = _quote_number(quote.get("open"))
    high = _quote_number(quote.get("high"))
    low = _quote_number(quote.get("low"))
    volume = _quote_number(quote.get("volume"))
    amount = _quote_number(quote.get("amount"))
    turnover_pct = _quote_number(quote.get("turnover_pct"))
    amplitude = _quote_number(quote.get("amplitude"))
    if amplitude is None and high and low and prev_close:
        amplitude = round((high - low) / prev_close * 100, 2)
    limit_up = _quote_number(quote.get("limit_up"))
    limit_down = _quote_number(quote.get("limit_down"))
    volume_ratio = _quote_number(quote.get("volume_ratio"))
    avg_price = _quote_number(quote.get("avg_price"))
    outer_volume = _quote_number(quote.get("outer_volume"))
    inner_volume = _quote_number(quote.get("inner_volume"))
    float_cap = _quote_number(quote.get("float_cap"))
    week52_high = _quote_number(quote.get("week52_high"))
    week52_low = _quote_number(quote.get("week52_low"))
    name = str(quote.get("name") or "")
    if not name:
        try:
            name, _ = _lookup_profile(db, resolved_market, resolved_code)
        except Exception:  # noqa: BLE001
            name = ""
    return {
        "market": resolved_market,
        "code": resolved_code,
        "name": name,
        "price": price,
        "prev_close": prev_close,
        "change_pct": change_pct,
        "open": open_price if open_price and open_price > 0 else None,
        "high": high if high and high > 0 else None,
        "low": low if low and low > 0 else None,
        "volume": volume,
        "amount": amount,
        "turnover_pct": turnover_pct,
        "amplitude": round(amplitude, 2) if amplitude is not None else None,
        "limit_up": limit_up if limit_up and limit_up > 0 else None,
        "limit_down": limit_down if limit_down and limit_down > 0 else None,
        "volume_ratio": volume_ratio,
        "avg_price": avg_price,
        "outer_volume": outer_volume,
        "inner_volume": inner_volume,
        "float_cap": float_cap,
        "week52_high": week52_high,
        "week52_low": week52_low,
        "bids": _quote_levels(quote.get("bids")),
        "asks": _quote_levels(quote.get("asks")),
        "as_of": str(quote.get("as_of") or ""),
        "market_open": live_quotes.market_open(resolved_market),
    }


def _lookup_profile(db: Session, market: str, code: str) -> tuple[str, str]:
    row = db.execute(
        select(Security.name, Security.industry)
        .where(Security.market == market, Security.code == code)
        .limit(1)
    ).first()
    if row is None:
        row = db.execute(
            select(SecurityUniverse.name, SecurityUniverse.industry)
            .where(SecurityUniverse.market == market, SecurityUniverse.code == code)
            .limit(1)
        ).first()
    if row is None:
        return "", ""
    return (row[0] or ""), (row[1] or "")


# ---------------------------------------------------------------------------
# 日 K：交易页看图与模拟下单参考（前复权，腾讯优先、新浪兜底）
# ---------------------------------------------------------------------------

KLINE_MIN_DAYS = 20
KLINE_MAX_DAYS = 320
KLINE_TTL = 600.0
KLINE_EMPTY_TTL = 60.0  # 源正常但空表的短缓存；取数异常（error=True）不缓存
KLINE_PERIODS = ("day", "week", "month")
_KLINE_LOCK = threading.Lock()
_KLINE_CACHE: dict[tuple[str, str, int, str], tuple[float, dict[str, Any]]] = {}
MINUTE_TTL = 60.0
MINUTE_EMPTY_TTL = 30.0  # 源正常但空表的短缓存；取数异常（error=True）不缓存
_MINUTE_LOCK = threading.Lock()
_MINUTE_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}


def _kline_number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def _kline_bars(frame: Any) -> list[dict[str, Any]]:
    if frame is None or frame.empty:
        return []
    bars: list[dict[str, Any]] = []
    for row in frame.to_dict("records"):
        close = _kline_number(row.get("收盘"))
        day = str(row.get("日期") or "")
        if close is None or not day:
            continue
        open_ = _kline_number(row.get("开盘"))
        high = _kline_number(row.get("最高"))
        low = _kline_number(row.get("最低"))
        open_ = close if open_ is None else open_
        high = max(close, open_) if high is None else max(high, close, open_)
        low = min(close, open_) if low is None else min(low, close, open_)
        bars.append(
            {
                "date": day,
                "open": round(open_, 3),
                "close": round(close, 3),
                "high": round(high, 3),
                "low": round(low, 3),
                "volume": round(_kline_number(row.get("成交量")) or 0.0, 2),
            }
        )
    return bars


def lookup_kline(
    db: Session, market: str, code: str, days: int = 250, period: str = "day"
) -> dict[str, Any]:
    """交易页 K 线：前复权日 / 周 / 月线。取不到返回空 bars，不报错、不挡下单。

    `error` 区分两种情况：源异常（挂了 / 超时）`error=True`，源正常但没数据
    `error=False`；前端只看 `error` 决定显示「加载失败 + 重试」还是「还没有数据」。

    ``days <= 0`` 取上市以来全部（前端默认）：日 / 周 / 月都先走
    market.full_history_bars（新浪一次取全，失败退腾讯）；正数仍收敛 20..320，
    日线走 market.daily_bars（腾讯优先、新浪兜底），周 / 月线走腾讯。
    新浪兜底不能并发（market.py 注释：3 线程跑 30 只把容器打成段错误），
    这里用模块锁串行取数，再靠内存缓存挡住重复请求：成功 10 分钟、源正常空表
    1 分钟；取数异常（error=True）不写缓存，前端点「重试」立即回源。
    """
    resolved_market, resolved_code = _normalize_target(market, code)
    resolved_period = str(period or "day").strip().lower()
    if resolved_period not in KLINE_PERIODS:
        resolved_period = "day"
    try:
        window = int(days)
    except (TypeError, ValueError):
        window = 250
    # 0 = 全部历史（payload.days 也回 0）；正数仍收敛 20..320
    window = 0 if window <= 0 else max(KLINE_MIN_DAYS, min(KLINE_MAX_DAYS, window))
    try:
        name, _ = _lookup_profile(db, resolved_market, resolved_code)
    except Exception:  # noqa: BLE001 - 名称拿不到不影响看 K 线
        name = ""
    cache_key = (resolved_market, resolved_code, window, resolved_period)

    def cached_payload() -> dict[str, Any] | None:
        hit = _KLINE_CACHE.get(cache_key)
        if hit is None or hit[0] <= time.monotonic():
            return None
        payload = dict(hit[1])
        payload["name"] = name or payload.get("name") or ""
        return payload

    hit = cached_payload()
    if hit is not None:
        return hit

    with _KLINE_LOCK:
        hit = cached_payload()
        if hit is not None:
            return hit
        symbol = _symbol(resolved_market, resolved_code)
        source = ""
        bars: list[dict[str, Any]] = []
        error = False
        try:
            from stock_agent.sources import market as market_source

            if window == 0:
                frame, source = market_source.full_history_bars(symbol, resolved_period)
            elif resolved_period == "day":
                frame, source = market_source.daily_bars(symbol, window)
            else:
                frame = tencent.period_bars(symbol, resolved_period, window)
                source = "tencent_kline"
            bars = _kline_bars(frame)
        except Exception as exc:  # noqa: BLE001 - 行情源挂了给空态，不挡下单
            logger.info("%sK取不到 %s: %s", resolved_period, symbol, exc)
            source = ""
            bars = []
            error = True
        payload: dict[str, Any] = {
            "market": resolved_market,
            "code": resolved_code,
            "name": name,
            "days": window,
            "period": resolved_period,
            "source": source if bars else "",
            "as_of": bars[-1]["date"] if bars else "",
            "bars": bars,
            # 取数异常与「源正常但没数据」分开：前端据此显示加载失败 + 重试
            "error": error,
        }
        if not error:
            ttl = KLINE_TTL if bars else KLINE_EMPTY_TTL
            _KLINE_CACHE[cache_key] = (time.monotonic() + ttl, payload)
        if len(_KLINE_CACHE) > 300:
            now = time.monotonic()
            for key in [k for k, v in _KLINE_CACHE.items() if v[0] <= now]:
                _KLINE_CACHE.pop(key, None)
        return dict(payload)


def lookup_minute(db: Session, market: str, code: str) -> dict[str, Any]:
    """交易页分时：当日 1 分钟价格 / 均价 / 成交量；取不到返回空 points，不报错。

    `error` 区分两种情况：源异常（挂了 / 超时）`error=True`，源正常但没数据
    `error=False`；前端只看 `error` 决定显示「分时加载失败 + 重试」还是
    「还没有这只票的分时数据」。

    内存缓存：成功 60 秒、源正常空表 30 秒；取数异常（error=True）不写缓存，
    前端点「重试」立即回源。
    """
    resolved_market, resolved_code = _normalize_target(market, code)
    try:
        name, _ = _lookup_profile(db, resolved_market, resolved_code)
    except Exception:  # noqa: BLE001 - 名称拿不到不影响看分时
        name = ""
    cache_key = (resolved_market, resolved_code)

    def cached_payload() -> dict[str, Any] | None:
        hit = _MINUTE_CACHE.get(cache_key)
        if hit is None or hit[0] <= time.monotonic():
            return None
        payload = dict(hit[1])
        payload["name"] = name or payload.get("name") or ""
        return payload

    hit = cached_payload()
    if hit is not None:
        return hit

    with _MINUTE_LOCK:
        hit = cached_payload()
        if hit is not None:
            return hit
        symbol = _symbol(resolved_market, resolved_code)
        points: list[dict[str, Any]] = []
        day = ""
        prev_close: float | None = None
        quote_name = ""
        error = False
        try:
            raw = tencent.minute_data(symbol, resolved_market)
            points = raw.get("points") or []
            day = str(raw.get("date") or "")
            raw_prev = raw.get("prev_close")
            if isinstance(raw_prev, (int, float)) and raw_prev > 0:
                prev_close = float(raw_prev)
            quote_name = str(raw.get("name") or "")
        except Exception as exc:  # noqa: BLE001 - 分时取不到给空态，不挡下单
            logger.info("分时取不到 %s: %s", symbol, exc)
            points = []
            error = True
        payload: dict[str, Any] = {
            "market": resolved_market,
            "code": resolved_code,
            "name": name or quote_name,
            "date": day,
            "prev_close": prev_close,
            "source": "tencent_minute" if points else "",
            "points": points,
            # 取数异常与「源正常但没数据」分开：前端据此显示加载失败 + 重试
            "error": error,
        }
        if not error:
            ttl = MINUTE_TTL if points else MINUTE_EMPTY_TTL
            _MINUTE_CACHE[cache_key] = (time.monotonic() + ttl, payload)
        if len(_MINUTE_CACHE) > 300:
            now = time.monotonic()
            for key in [k for k, v in _MINUTE_CACHE.items() if v[0] <= now]:
                _MINUTE_CACHE.pop(key, None)
        return dict(payload)


def _build_context(
    db: Session, market: str, code: str, trade_date: str
) -> dict[str, Any] | None:
    """保存这笔模拟记录时的事实快照：现价、行业、估值分位、自选、提醒、研报、候选排名。"""
    try:
        context: dict[str, Any] = {"fetched_at": utcnow().isoformat()}
        try:
            snapshot_symbol = _symbol(market, code)
            quote = _quote_from(live_quotes.get_quotes([snapshot_symbol]), snapshot_symbol)
        except Exception:  # noqa: BLE001 - 抓不到行情就记 null
            quote = {}
        context["price"] = quote.get("last_price")
        context["prev_close"] = quote.get("prev_close")
        context["pe_ttm"] = quote.get("pe_ttm")
        context["pb"] = quote.get("pb")
        if quote.get("name"):
            context["name"] = quote["name"]
        try:
            context["pe_percentile"] = valuation_percentile(db, market, code, trade_date, "pe")
            context["pb_percentile"] = valuation_percentile(db, market, code, trade_date, "pb")
        except Exception:  # noqa: BLE001
            context["pe_percentile"] = None
            context["pb_percentile"] = None
        try:
            name, industry = _lookup_profile(db, market, code)
            if not context.get("name") and name:
                context["name"] = name
            if not industry:
                industry = db.scalar(
                    select(SecurityIndustry.level1)
                    .where(SecurityIndustry.market == market, SecurityIndustry.code == code)
                    .limit(1)
                ) or ""
            context["industry"] = industry or None
        except Exception:  # noqa: BLE001
            context["industry"] = None
        try:
            context["in_watchlist"] = bool(
                db.scalar(
                    select(func.count())
                    .select_from(Watchlist)
                    .join(Security, Watchlist.security_id == Security.id)
                    .where(
                        Security.market == market,
                        Security.code == code,
                        Watchlist.active.is_(True),
                    )
                )
            )
            context["price_triggers"] = int(
                db.scalar(
                    select(func.count())
                    .select_from(PriceTrigger)
                    .join(Security, PriceTrigger.security_id == Security.id)
                    .where(
                        Security.market == market,
                        Security.code == code,
                        PriceTrigger.status == "active",
                    )
                )
                or 0
            )
        except Exception:  # noqa: BLE001
            context["in_watchlist"] = None
            context["price_triggers"] = None
        try:
            context["has_research"] = bool(
                db.scalar(
                    select(func.count())
                    .select_from(Analysis)
                    .join(Security, Analysis.security_id == Security.id)
                    .where(Security.market == market, Security.code == code)
                )
            )
            context["has_judgment"] = bool(
                db.scalar(
                    select(func.count())
                    .select_from(JudgmentSnapshot)
                    .where(
                        JudgmentSnapshot.market == market,
                        JudgmentSnapshot.code == code,
                    )
                )
            )
        except Exception:  # noqa: BLE001
            context["has_research"] = None
            context["has_judgment"] = None
        try:
            rank = db.scalar(
                select(SentinelCandidate.rank)
                .where(
                    SentinelCandidate.scan_date == trade_date,
                    SentinelCandidate.market == market,
                    SentinelCandidate.code == code,
                )
                .limit(1)
            )
            if rank is None:
                rank = db.scalar(
                    select(ScanCandidate.rank)
                    .where(
                        ScanCandidate.scan_date == trade_date,
                        ScanCandidate.market == market,
                        ScanCandidate.code == code,
                    )
                    .limit(1)
                )
            context["candidate_rank"] = int(rank) if rank is not None else None
        except Exception:  # noqa: BLE001
            context["candidate_rank"] = None
        return context
    except Exception:  # noqa: BLE001 - 快照是附加记录，不能挡保存
        logger.warning("训练场快照没抓上", exc_info=True)
        return None


def _context_of(row: Trade) -> dict[str, Any]:
    if not row.context_json:
        return {}
    try:
        value = json.loads(row.context_json)
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


# ---------------------------------------------------------------------------
# 账户汇总与训练小结
# ---------------------------------------------------------------------------


def _sample(rows: list[Trade], require_tag: bool = True) -> dict[str, Any]:
    picked = [
        row
        for row in rows
        if row.side in JUDGED_SIDES
        and (not require_tag or (row.reason_tag or "").strip())
    ]
    stocks = {(row.market, row.code) for row in picked}
    return {
        "trades": len(picked),
        "stocks": len(stocks),
        "trade_target": SAMPLE_TRADE_TARGET,
        "stock_target": SAMPLE_STOCK_TARGET,
        "ready": (
            len(picked) >= SAMPLE_TRADE_TARGET and len(stocks) >= SAMPLE_STOCK_TARGET
        ),
    }


def _empty_account() -> dict[str, Any]:
    return {
        "exists": False,
        "initial_cash": None,
        "buy_fee_rate": DEFAULT_BUY_FEE_RATE,
        "sell_fee_rate": DEFAULT_SELL_FEE_RATE,
        "fee_rates": {"buy": DEFAULT_BUY_FEE_RATE, "sell": DEFAULT_SELL_FEE_RATE},
        "created_at": "",
        "cash": None,
        "available_cash": None,
        "frozen_cash": 0.0,
        "pending_order_count": 0,
        "position_value": None,
        "total_assets": None,
        "position_ratio": None,
        "cumulative_pnl": None,
        "cumulative_return_pct": None,
        "day_pnl": None,
        "day_return_pct": None,
        "today_trade_count": 0,
        "trade_count": 0,
        "position_count": 0,
        "missing_quotes": 0,
        "positions": [],
        "sample": _sample([]),
        "default_initial_cash": DEFAULT_INITIAL_CASH,
        "reason_tags": list(REASON_TAGS),
    }


def account_summary(db: Session) -> dict[str, Any]:
    """模拟页顶部四张卡 + 持仓表要的全部数。"""
    account = get_sim_account(db)
    if account is None:
        return _empty_account()
    rows = _sim_rows(db)
    state = _replay(account, [_spec_of(row) for row in rows])
    cash = float(state["cash"])
    today = date.today().isoformat()
    pending = _active_pending_orders(db)
    frozen_cash, frozen_sells = _frozen_of(account, pending)
    book: dict[tuple[str, str], dict[str, Any]] = state["book"]
    symbols = {key: _symbol(key[0], key[1]) for key in book}
    quotes: dict[str, dict[str, Any]] = {}
    if symbols:
        try:
            quotes = live_quotes.get_quotes(list(symbols.values()))
        except Exception:  # noqa: BLE001 - 行情挂了也要能看账本
            quotes = {}
    today_buys: dict[tuple[str, str], float] = defaultdict(float)
    for row in rows:
        if row.trade_date == today and row.side in ("buy", "add"):
            today_buys[(row.market, row.code)] += abs(float(row.shares or 0.0))
    positions: list[dict[str, Any]] = []
    position_value = 0.0
    missing_quotes = 0
    known_day_pnl: list[float] = []
    for key, entry in book.items():
        shares = float(entry["shares"])
        cost = float(entry["cost"])
        avg_cost = round(cost / shares, 3) if shares > 1e-9 else None
        quote = _quote_from(quotes, symbols[key])
        price = quote.get("last_price")
        prev_close = quote.get("prev_close")
        price = float(price) if isinstance(price, (int, float)) and price > 0 else None
        prev_close = (
            float(prev_close)
            if isinstance(prev_close, (int, float)) and prev_close > 0
            else None
        )
        market_value = round(price * shares, 2) if price is not None else None
        pnl = (
            round((price - avg_cost) * shares, 2)
            if price is not None and avg_cost is not None
            else None
        )
        pnl_pct = (
            round((price - avg_cost) / avg_cost * 100, 2)
            if price is not None and avg_cost
            else None
        )
        day_pnl = (
            round((price - prev_close) * shares, 2)
            if price is not None and prev_close is not None
            else None
        )
        if market_value is None:
            missing_quotes += 1
            position_value += cost
        else:
            position_value += market_value
        if day_pnl is not None:
            known_day_pnl.append(day_pnl)
        available = shares
        if key[0] == "A":
            available = max(0.0, shares - today_buys.get(key, 0.0))
        t1_locked = max(0.0, shares - available)
        available = max(0.0, available - frozen_sells.get(key, 0.0))
        name = entry.get("name") or quote.get("name") or key[1]
        positions.append(
            {
                "market": key[0],
                "code": key[1],
                "name": name,
                "shares": round(shares, 2),
                "available": round(available, 2),
                "t1_locked": round(t1_locked, 2),
                "avg_cost": avg_cost,
                "price": price,
                "prev_close": prev_close,
                "market_value": market_value,
                "pnl": pnl,
                "pnl_pct": pnl_pct,
                "day_pnl": day_pnl,
            }
        )
    positions.sort(
        key=lambda item: float(item["market_value"] or 0.0)
        or float(item["avg_cost"] or 0.0) * float(item["shares"] or 0.0),
        reverse=True,
    )
    position_value = round(position_value, 2)
    total_assets = round(cash + position_value, 2)
    cumulative_pnl = round(total_assets - float(account.initial_cash), 2)
    cumulative_return_pct = (
        round(cumulative_pnl / float(account.initial_cash) * 100, 2)
        if account.initial_cash
        else None
    )
    if not positions:
        day_pnl_total: float | None = 0.0
    elif known_day_pnl:
        day_pnl_total = round(sum(known_day_pnl), 2)
    else:
        day_pnl_total = None
    day_return_pct: float | None = None
    if day_pnl_total is not None:
        base = total_assets - day_pnl_total
        day_return_pct = round(day_pnl_total / base * 100, 2) if base > 0 else None
    position_ratio = round(position_value / total_assets * 100, 2) if total_assets > 0 else 0.0
    active_rows = [row for row in rows if row.side in ACTIVE_SIDES]
    return {
        "exists": True,
        "initial_cash": float(account.initial_cash),
        "buy_fee_rate": float(account.buy_fee_rate),
        "sell_fee_rate": float(account.sell_fee_rate),
        "fee_rates": {
            "buy": float(account.buy_fee_rate),
            "sell": float(account.sell_fee_rate),
        },
        "created_at": account.created_at.isoformat() if account.created_at else "",
        "cash": cash,
        "available_cash": max(0.0, round(cash - frozen_cash, 2)),
        "frozen_cash": frozen_cash,
        "pending_order_count": len(pending),
        "position_value": position_value,
        "total_assets": total_assets,
        "position_ratio": position_ratio,
        "cumulative_pnl": cumulative_pnl,
        "cumulative_return_pct": cumulative_return_pct,
        "day_pnl": day_pnl_total,
        "day_return_pct": day_return_pct,
        "today_trade_count": sum(1 for row in active_rows if row.trade_date == today),
        "trade_count": len(active_rows),
        "position_count": len(positions),
        "missing_quotes": missing_quotes,
        "positions": positions,
        "sample": _sample(rows),
        "reason_tags": list(REASON_TAGS),
    }


def _pe_bucket(value: float | None) -> str:
    if value is None:
        return ""
    low = max(0, min(90, int(float(value) // 10) * 10))
    return f"{low}-{low + 10}"


def _holding_days(rows: list[Trade]) -> tuple[list[int], dict[int, float]]:
    """FIFO 配对卖出：返回每笔配上的持有天数列表，以及每笔卖出按股数加权的持有天数。"""
    lots: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    days: list[int] = []
    by_trade: dict[int, float] = {}
    ordered = sorted(rows, key=lambda row: (row.trade_date, row.id or 0))
    for row in ordered:
        qty = abs(float(row.shares or 0.0))
        if qty <= 0:
            continue
        key = (row.market, row.code)
        if row.side in ("buy", "add"):
            lots[key].append({"date": row.trade_date, "shares": qty})
        elif row.side in ("sell", "reduce"):
            remaining = qty
            weighted = 0.0
            consumed = 0.0
            while remaining > 1e-6 and lots[key]:
                lot = lots[key][0]
                take = min(remaining, lot["shares"])
                try:
                    span = max(
                        0,
                        (
                            date.fromisoformat(row.trade_date)
                            - date.fromisoformat(lot["date"])
                        ).days,
                    )
                except ValueError:
                    span = 0
                days.append(span)
                weighted += span * take
                consumed += take
                lot["shares"] -= take
                remaining -= take
                if lot["shares"] <= 1e-6:
                    lots[key].pop(0)
            if consumed > 0 and row.id is not None:
                by_trade[row.id] = round(weighted / consumed, 1)
    return days, by_trade


def _median(values: list[int]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[middle])
    return round((ordered[middle - 1] + ordered[middle]) / 2, 1)


def _summary_from_rows(rows: list[Trade], require_tag: bool = True) -> dict[str, Any]:
    tagged = [row for row in rows if row.side in JUDGED_SIDES]
    total = len(tagged)
    days, by_trade = _holding_days(rows)
    by_tag: list[dict[str, Any]] = []
    for tag in REASON_TAGS:
        group = [row for row in tagged if (row.reason_tag or "") == tag]
        if not group:
            continue
        pe_values: list[float] = []
        for row in group:
            value = _context_of(row).get("pe_percentile")
            if isinstance(value, (int, float)):
                pe_values.append(float(value))
        pe_avg = round(sum(pe_values) / len(pe_values), 1) if pe_values else None
        by_tag.append(
            {
                "tag": tag,
                "count": len(group),
                "share": round(len(group) / total * 100, 1) if total else 0.0,
                "buy_count": sum(1 for row in group if row.side in ("buy", "add")),
                "sell_count": sum(1 for row in group if row.side in ("sell", "reduce")),
                "hold_count": sum(1 for row in group if row.side == "hold"),
                "pe_n": len(pe_values),
                "pe_avg": pe_avg,
                "pe_bucket": _pe_bucket(pe_avg),
                "enough": len(group) >= MIN_TAG_SAMPLE,
            }
        )
    by_tag.sort(key=lambda item: (-int(item["count"]), REASON_TAGS.index(item["tag"])))
    horizon_filled = sum(1 for row in tagged if (row.horizon or "").strip())
    invalidation_filled = sum(1 for row in tagged if (row.invalidation or "").strip())
    return {
        "sample": _sample(rows, require_tag=require_tag),
        "total": total,
        "by_tag": by_tag,
        "closed": {
            "count": len(days),
            "avg_holding_days": round(sum(days) / len(days), 1) if days else None,
            "median_holding_days": _median(days),
        },
        "horizon_filled": horizon_filled,
        "horizon_fill_rate": (
            round(horizon_filled / total * 100, 1) if total else None
        ),
        "invalidation_filled": invalidation_filled,
        "invalidation_fill_rate": (
            round(invalidation_filled / total * 100, 1) if total else None
        ),
        "holding_days_by_trade": by_trade,
    }


def training_summary(db: Session) -> dict[str, Any]:
    """本地统计：标签分布、PE 分位桶、FIFO 持有天数、填写率。不调模型。"""
    account = get_sim_account(db)
    if account is None:
        return {"exists": False, **_summary_from_rows([])}
    rows = _sim_rows(db)
    return {"exists": True, **_summary_from_rows(rows)}


def sample_progress(db: Session, source: str = SOURCE_SIM) -> dict[str, Any]:
    """某一路的样本进度：实盘流水通常没有理由标签，不卡标签。"""
    if source == SOURCE_REAL:
        return _sample(_real_rows(db), require_tag=False)
    if source == SOURCE_SIM:
        return _sample(_sim_rows(db))
    raise TrainingError(f"没有「{source}」这个来源")


# ---------------------------------------------------------------------------
# 规则草案
# ---------------------------------------------------------------------------


def rule_json(row: TrainingRule, criterion: Criterion | None = None) -> dict[str, Any]:
    try:
        evidence = json.loads(row.evidence_json) if row.evidence_json else []
    except (ValueError, TypeError):
        evidence = []
    return {
        "id": row.id,
        "source": row.source or SOURCE_SIM,
        "text": row.text,
        "basis": row.basis,
        "target": row.target,
        "criterion_id": row.criterion_id,
        "suggested_value": row.suggested_value,
        "evidence": evidence if isinstance(evidence, list) else [],
        "status": row.status,
        "created_at": row.created_at.isoformat() if row.created_at else "",
        "decided_at": row.decided_at.isoformat() if row.decided_at else "",
        "criterion_label": criterion.label if criterion else "",
        "criterion_value": criterion.value if criterion else None,
    }


def _rule_rows(db: Session, source: str | None = None) -> list[TrainingRule]:
    query = select(TrainingRule)
    if source is not None:
        query = query.where(TrainingRule.source == source)
    return list(db.scalars(query.order_by(TrainingRule.id.desc())).all())


def list_rules(db: Session, source: str | None = None) -> dict[str, list[dict[str, Any]]]:
    """规则草案列表：source=None 全部来源（框架审核用），指定则只看那一路。"""
    if source is not None:
        _check_source(source)
    criteria = {row.id: row for row in list_criteria(db)}
    groups: dict[str, list[dict[str, Any]]] = {
        "pending": [],
        "adopted": [],
        "dismissed": [],
    }
    for row in _rule_rows(db, source):
        item = rule_json(row, criteria.get(row.criterion_id) if row.criterion_id else None)
        groups.setdefault(row.status, []).append(item)
    groups["pending"].reverse()
    return groups


def _draft_records(rows: list[Trade], by_trade: dict[int, float]) -> list[dict[str, Any]]:
    tagged = [row for row in rows if row.side in JUDGED_SIDES]
    records: list[dict[str, Any]] = []
    for row in tagged[-MAX_DRAFT_RECORDS:]:
        context = _context_of(row)
        pe = context.get("pe_percentile")
        records.append(
            {
                "日期": row.trade_date,
                "动作": SIDE_LABELS.get(row.side, row.side),
                "理由标签": row.reason_tag or "",
                "理由": (row.reason or "")[:200],
                "PE分位桶": _pe_bucket(pe) if isinstance(pe, (int, float)) else "",
                "持有天数": by_trade.get(row.id) if row.side in ("sell", "reduce") else None,
                "计划持有": (row.horizon or "")[:100],
                "失效条件": (row.invalidation or "")[:200],
            }
        )
    return records


def _rule_identity(
    target: str, criterion_id: int | None, suggested_value: float | None, text: str
) -> tuple[Any, ...]:
    if target == "criterion":
        return ("criterion", criterion_id, round(float(suggested_value or 0.0), 6))
    return ("preference", (text or "").strip())


def draft_rules(db: Session, source: str = SOURCE_SIM) -> dict[str, Any]:
    """生成 0-3 条规则草案（待确认）。样本不够 400，没配模型 409。

    source=sim 看模拟训练流水（要求带理由标签）；source=real 看实盘流水（不卡标签）。
    """
    _check_source(source)
    facts: dict[str, Any] | None = None
    if source == SOURCE_REAL:
        rows = _real_rows(db)
        summary = _summary_from_rows(rows, require_tag=False)
        sample = summary["sample"]
        if not sample["ready"]:
            raise TrainingNotEnough(
                f"实盘样本还不够：要至少 {SAMPLE_TRADE_TARGET} 笔操作且覆盖 "
                f"{SAMPLE_STOCK_TARGET} 只股票"
                f"（现在 {sample['trades']} 笔 · {sample['stocks']} 只）"
            )
        facts = real_review_facts(db)
    else:
        account = get_sim_account(db)
        if account is None:
            raise TrainingError("先创建模拟账户")
        rows = _sim_rows(db)
        summary = _summary_from_rows(rows)
        sample = summary["sample"]
        if not sample["ready"]:
            raise TrainingNotEnough(
                f"样本还不够：要至少 {SAMPLE_TRADE_TARGET} 笔带理由的操作且覆盖 "
                f"{SAMPLE_STOCK_TARGET} 只股票"
                f"（现在 {sample['trades']} 笔 · {sample['stocks']} 只）"
            )
    settings = get_settings()
    if not llm_configured(settings):
        raise TrainingNoModel("还没配置研究模型：到设置 → 连接里配好模型服务后再生成规则草案")
    criteria = list_criteria(db)
    existing = _rule_rows(db)
    adopted: list[dict[str, Any]] = []
    dismissed: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for row in existing:
        if row.status not in ("adopted", "dismissed"):
            continue
        brief = {
            "text": row.text,
            "target": row.target,
            "criterion_id": row.criterion_id,
            "suggested_value": row.suggested_value,
        }
        if row.status == "adopted":
            adopted.append(brief)
        else:
            dismissed.append(brief)
        seen.add(_rule_identity(row.target, row.criterion_id, row.suggested_value, row.text))
    criteria_payload = [
        {
            "id": row.id,
            "label": row.label,
            "metric": row.metric,
            "op": row.op,
            "value": row.value,
        }
        for row in criteria
    ]
    records = _draft_records(rows, summary["holding_days_by_trade"])
    if source == SOURCE_REAL and facts is not None:
        payload = {
            "数据来源": "实盘",
            "样本进度": sample,
            "实盘统计": {
                "交易笔数": facts["trade_count"],
                "买入笔数": facts["buy_count"],
                "卖出笔数": facts["sell_count"],
                "当前持仓": facts["position_count"],
                "已配对卖出": facts["closed_count"],
                "已实现平均收益": facts["realized_avg_pct"],
                "已实现胜率": facts["realized_win_rate"],
                "持有天数中位": facts["holding_days_median"],
                "持有天数最长": facts["holding_days_max"],
                "最早交易日": facts["first_trade_date"],
                "最近交易日": facts["last_trade_date"],
            },
            "我的口径": criteria_payload,
            "已有规则": {"已采纳": adopted, "已忽略": dismissed},
            "记录": records,
        }
    else:
        payload = {
            "样本进度": sample,
            "标签统计": [
                {key: value for key, value in item.items() if key != "enough"}
                for item in summary["by_tag"]
            ],
            "已平仓": summary["closed"],
            "计划持有填写率": summary["horizon_fill_rate"],
            "失效条件填写率": summary["invalidation_fill_rate"],
            "我的口径": criteria_payload,
            "已有规则": {"已采纳": adopted, "已忽略": dismissed},
            "记录": records,
        }
    from stock_agent.agent import ArkResearchClient

    client = ArkResearchClient(
        settings,
        model=research_model(db, settings),
        effort=research_effort(db, settings),
    )
    try:
        batch = client.draft_training_rules(payload)
    except ValueError as exc:
        raise TrainingError(str(exc)) from exc
    except RuntimeError as exc:
        raise TrainingError(str(exc)) from exc
    criterion_map = {row.id: row for row in criteria}
    picked: list[dict[str, Any]] = []
    for item in batch.rules:
        text = (item.text or "").strip()
        if not text:
            continue
        target = "criterion" if item.target == "criterion" else "preference"
        criterion_id: int | None = None
        suggested_value: float | None = None
        if target == "criterion":
            criterion = criterion_map.get(item.criterion_id or -1)
            if criterion is None or item.suggested_value is None:
                continue
            if abs(float(criterion.value) - float(item.suggested_value)) < 1e-9:
                continue
            criterion_id = criterion.id
            suggested_value = float(item.suggested_value)
        identity = _rule_identity(target, criterion_id, suggested_value, text)
        if identity in seen:
            continue
        seen.add(identity)
        picked.append(
            {
                "text": text,
                "basis": (item.basis or "").strip(),
                "target": target,
                "criterion_id": criterion_id,
                "suggested_value": suggested_value,
                "evidence": [str(line).strip() for line in item.evidence if str(line).strip()][:5],
            }
        )
        if len(picked) >= MAX_DRAFT_RULES:
            break
    # 每次重新生成只替换同一来源上一批没处理的草案；已采纳 / 已忽略的留着
    db.execute(
        delete(TrainingRule).where(
            TrainingRule.status == "pending", TrainingRule.source == source
        )
    )
    for item in picked:
        db.add(
            TrainingRule(
                text=item["text"],
                basis=item["basis"],
                target=item["target"],
                criterion_id=item["criterion_id"],
                suggested_value=item["suggested_value"],
                evidence_json=json.dumps(item["evidence"], ensure_ascii=False),
                status="pending",
                source=source,
            )
        )
    db.commit()
    return {**list_rules(db, source), "generated": len(picked)}


def adopt_rule(db: Session, rule_id: int) -> dict[str, Any]:
    """采纳一条规则：改口径阈值或记偏好规则。只有这里会真的改东西。"""
    row = db.get(TrainingRule, rule_id)
    if row is None:
        raise TrainingRuleNotFound("这条规则不存在")
    if row.status != "pending":
        raise TrainingRuleError("这条规则已经处理过了")
    rescan_needed = False
    if row.target == "criterion":
        if row.criterion_id is None or row.suggested_value is None:
            raise TrainingRuleError("这条规则缺少口径或阈值，没法采纳")
        try:
            update_criterion(db, row.criterion_id, value=row.suggested_value)
        except CriterionNotFound as exc:
            raise TrainingRuleError("要改的口径不存在了") from exc
        except CriterionError as exc:
            raise TrainingRuleError(str(exc)) from exc
        rescan_needed = True
    row.status = "adopted"
    row.decided_at = utcnow()
    db.commit()
    criterion = db.get(Criterion, row.criterion_id) if row.criterion_id else None
    return {"rule": rule_json(row, criterion), "rescan_needed": rescan_needed}


def dismiss_rule(db: Session, rule_id: int) -> dict[str, Any]:
    """不要这条规则；已确认的偏好规则也可以停用（不删）。"""
    row = db.get(TrainingRule, rule_id)
    if row is None:
        raise TrainingRuleNotFound("这条规则不存在")
    if row.status == "dismissed":
        raise TrainingRuleError("这条规则已经忽略了")
    if row.status == "adopted" and row.target != "preference":
        raise TrainingRuleError("已经改过的口径阈值不能在这里停用，去设置里的口径改")
    row.status = "dismissed"
    row.decided_at = utcnow()
    db.commit()
    criterion = db.get(Criterion, row.criterion_id) if row.criterion_id else None
    return rule_json(row, criterion)


def adopted_preference_rules(db: Session) -> list[dict[str, Any]]:
    """已确认的偏好规则：进偏好档案和初判上下文，不改打分排序。"""
    rows = db.scalars(
        select(TrainingRule)
        .where(
            TrainingRule.status == "adopted",
            TrainingRule.target == "preference",
        )
        .order_by(TrainingRule.id)
    ).all()
    return [rule_json(row) for row in rows]
