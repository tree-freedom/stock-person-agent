"""常驻智能体内核的数据工具：查持仓 / 自选 / 信号 / 计划 / 估值 / 行业扫描 / 搜标的。

只读，不写库、不下单。内核的写操作只有任务账本（schedule_task）和结束本轮（finish），
在 kernel.py 里处理。每个 handler 返回可 JSON 序列化的 dict；出错由 call() 兜成
{"error": ...} 交给模型，不抛到循环外。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from stock_agent import industry_scan, plans, signals, trades, universe
from stock_agent.config import Settings
from stock_agent.database import Security, ValuationMetric, Watchlist

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_holdings",
            "description": "查看当前实盘持仓（代码、名称、股数、成本）。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_watchlist",
            "description": "查看当前自选列表（含关注理由与行业）。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_signals",
            "description": "查看还没处理的估值信号（最新在前，含 alert id 可用于标记已处理）。",
            "parameters": {
                "type": "object",
                "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 20}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_plans",
            "description": "查看当前生效的计划与未处理的阻碍。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_securities",
            "description": (
                "按名称 / 代码 / 拼音首字母搜标的，返回 market、code、名称、行业与 "
                "security_id（已建档才有）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_valuation",
            "description": (
                "查一只票的估值分位：PE / PB 三年分位、ROE 与 ROE 三年趋势。"
                "传 security_id，或 market + code。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "security_id": {"type": "integer"},
                    "market": {"type": "string"},
                    "code": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scan_industries",
            "description": (
                "行业机会扫描：按行业汇总 PE 三年分位中位数与 ROE 三年趋势，"
                "返回偏便宜且在改善的行业及候选股。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "market": {"type": "string", "enum": ["A", "HK"]},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 10},
                },
            },
        },
    },
]


def _int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(low, min(high, number))


def _list_holdings(db: Session, args: dict[str, Any]) -> dict[str, Any]:
    rows = trades.positions(db)
    items = [
        {
            "market": row.get("market"),
            "code": row.get("code"),
            "name": row.get("name"),
            "shares": row.get("shares"),
            "avg_cost": row.get("avg_cost"),
        }
        for row in rows[:20]
    ]
    return {"count": len(rows), "items": items}


def _list_watchlist(db: Session, args: dict[str, Any]) -> dict[str, Any]:
    rows = db.execute(
        select(Security, Watchlist.thesis_note)
        .join(Watchlist, Watchlist.security_id == Security.id)
        .where(Watchlist.active.is_(True))
        .order_by(Watchlist.added_at.desc(), Watchlist.id.desc())
        .limit(40)
    ).all()
    items = [
        {
            "security_id": security.id,
            "market": security.market,
            "code": security.code,
            "name": security.name,
            "industry": security.industry,
            "thesis": (note or "")[:200],
        }
        for security, note in rows
    ]
    return {"count": len(items), "items": items}


def _list_signals(db: Session, args: dict[str, Any]) -> dict[str, Any]:
    limit = _int(args.get("limit"), 10, 1, 20)
    rows = signals.pending_signals(db, limit=limit)
    items = [
        {
            "id": row.get("id"),
            "security_id": row.get("security_id"),
            "name": row.get("name"),
            "code": row.get("code"),
            "title": row.get("title"),
            "why": row.get("why"),
            "created_at": row.get("created_at"),
        }
        for row in rows
    ]
    return {"count": len(items), "items": items}


def _list_plans(
    db: Session, args: dict[str, Any], settings: Settings | None = None
) -> dict[str, Any]:
    plan_rows = plans.list_plans(db, "active")[:8]
    blocker_rows = plans.list_open_blockers(db, settings)[:8]
    return {
        "plans": [
            {
                "id": row.get("id"),
                "security_id": row.get("security_id"),
                "name": row.get("security_name"),
                "title": row.get("title"),
                "detail": (row.get("detail") or "")[:200],
            }
            for row in plan_rows
        ],
        "blockers": [
            {
                "id": row.get("id"),
                "kind": row.get("kind_label"),
                "security_id": row.get("security_id"),
                "name": row.get("security_name"),
                "title": row.get("title"),
                "detail": (row.get("detail") or "")[:200],
            }
            for row in blocker_rows
        ],
    }


def _search_securities(db: Session, args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query") or "").strip()
    if not query:
        return {"error": "query 不能为空", "items": []}
    limit = _int(args.get("limit"), 8, 1, 20)
    lowered = query.lower()
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    direct = db.scalars(
        select(Security)
        .where(
            or_(
                Security.code.like(f"{query}%"),
                Security.name.like(f"%{query}%"),
                Security.symbol.like(f"{lowered}%"),
            )
        )
        .order_by(Security.id)
        .limit(limit)
    ).all()
    for row in direct:
        seen.add((row.market, row.code))
        items.append(
            {
                "security_id": row.id,
                "market": row.market,
                "code": row.code,
                "name": row.name,
                "industry": row.industry,
            }
        )
    if len(items) < limit:
        for entry in universe.search_universe(db, query, limit=limit):
            market = str(entry.get("market") or "")
            code = str(entry.get("code") or "")
            if (market, code) in seen:
                continue
            existing = db.scalars(
                select(Security).where(Security.market == market, Security.code == code)
            ).first()
            seen.add((market, code))
            items.append(
                {
                    "security_id": existing.id if existing is not None else None,
                    "market": market,
                    "code": code,
                    "name": entry.get("name"),
                    "industry": entry.get("industry"),
                }
            )
            if len(items) >= limit:
                break
    return {"items": items[:limit]}


def _get_valuation(db: Session, args: dict[str, Any]) -> dict[str, Any]:
    security: Security | None = None
    security_id = args.get("security_id")
    if security_id not in (None, ""):
        try:
            security = db.get(Security, int(security_id))
        except (TypeError, ValueError):
            security = None
    else:
        market = str(args.get("market") or "").upper()
        code = str(args.get("code") or "").strip()
        if code:
            query = select(Security).where(Security.code == code)
            if market:
                query = query.where(Security.market == market)
            security = db.scalars(query.order_by(Security.id)).first()
    if security is None:
        return {"error": "没找到这只已建档的股票；可先用 search_securities 查"}
    metric = db.scalars(
        select(ValuationMetric).where(
            ValuationMetric.market == security.market,
            ValuationMetric.code == security.code,
        )
    ).first()
    if metric is None:
        return {
            "name": security.name,
            "market": security.market,
            "code": security.code,
            "error": "还没有估值分位数据",
        }
    return {
        "security_id": security.id,
        "name": security.name,
        "market": security.market,
        "code": security.code,
        "pe_now": metric.pe_now,
        "pb_now": metric.pb_now,
        "pe_percentile_3y": metric.pe_percentile_3y,
        "pb_percentile_3y": metric.pb_percentile_3y,
        "roe_now": metric.roe_now,
        "roe_trend_3y": metric.roe_trend_3y,
        "as_of": metric.as_of,
        "sample_count": metric.sample_count,
    }


def _scan_industries(db: Session, args: dict[str, Any]) -> dict[str, Any]:
    market = str(args.get("market") or "A").upper()
    limit = _int(args.get("limit"), 5, 1, 10)
    return industry_scan.scan(db, market=market, limit=limit)


HANDLERS = {
    "list_holdings": _list_holdings,
    "list_watchlist": _list_watchlist,
    "list_signals": _list_signals,
    "list_plans": _list_plans,
    "search_securities": _search_securities,
    "get_valuation": _get_valuation,
    "scan_industries": _scan_industries,
}


def call(
    db: Session,
    name: str,
    arguments: dict[str, Any],
    settings: Settings | None = None,
) -> dict[str, Any]:
    """执行一个只读数据工具；任何异常都变成 {"error": ...} 交回模型。"""
    handler = HANDLERS.get(name)
    if handler is None:
        return {"error": f"未知工具：{name}"}
    try:
        if name == "list_plans":
            return _list_plans(db, arguments or {}, settings)
        return handler(db, arguments or {})
    except Exception as exc:  # noqa: BLE001 - 工具异常不能让内核循环挂掉
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return {"error": f"{type(exc).__name__}: {exc}"[:300]}
