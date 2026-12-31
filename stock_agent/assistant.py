"""AI 投资助理：只读问答的上下文拼装、会话读写与流式事件。

只读：不替用户改任何业务数据，只在 assistant_conversations / assistant_messages
两张表里记对话本身。回答基于「工作台数据」与只读工具返回（行情快照 / 财务摘要 / 估值 /
到价提醒等）；到价提醒只生成待确认建议卡，用户点确认后走既有 POST /api/triggers 创建。
外部取数失败只降级成缺一块，不挡问答。
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select, update
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session, sessionmaker

from stock_agent import assistant_tools, plans, research, today_feed, user_context
from stock_agent.agent import ArkResearchClient
from stock_agent.app_settings import ResolvedLlm, resolve_llm
from stock_agent.config import Settings
from stock_agent.connections import llm_configured
from stock_agent.database import (
    Analysis,
    AssistantConversation,
    AssistantMessage,
    Document,
    PriceTrigger,
    ResearchProject,
    Security,
    Watchlist,
    bind_owner_scope,
    bind_user_scope,
    session_user_id,
    utcnow,
)
from stock_agent.memory_document import effective_content, prioritized_content
from stock_agent.models import ResearchPoint, ResearchReport
from stock_agent.prompts import assistant_system_prompt
from stock_agent.repository import (
    ensure_security,
    latest_report,
    list_triggers,
    list_watchlist,
)
from stock_agent.security_profile import security_financials
from stock_agent.thesis import list_checkpoints, security_brief, summaries_for
from stock_agent.trades import positions
from stock_agent.training import get_sim_account

logger = logging.getLogger(__name__)

MAX_MESSAGE_CHARS = 2000
MAX_HISTORY_MESSAGES = 8
HISTORY_CHAR_LIMIT = 1200
MAX_SECURITIES = 3
MAX_TOKENS = 2400
# 助理一次回答最多跑几轮工具（每轮可以并行调多个工具），防止工具循环停不下来。
# 5 轮：名字匹配不唯一时可能多搜一两轮，再查详情、申请权限，最后写正文，3 轮会不够。
MAX_TOOL_ROUNDS = 5
# 单个工具结果交给模型前的字符上限，避免一次查太多把上下文撑爆
MAX_TOOL_RESULT_CHARS = 6000
LIST_LIMIT = 30
MAX_CONVERSATION_TITLE_CHARS = 60
# 记忆文档进上下文的上限：再长就截断，避免把问答 token 预算撑爆
MEMORY_CONTEXT_CHARS = 4000
# 研究工作台进上下文的上限：笔记只带前 1200 字摘录、资料只列索引（正文用 read_research_material 读）
RESEARCH_NOTE_CONTEXT_CHARS = 1200
RESEARCH_MATERIAL_INDEX_LIMIT = 60
RESEARCH_STEPS_CONTEXT_LIMIT = 40
MAX_TURN_SOURCES = 14
# 边生成边落库的节流：每 0.8 秒或每多 120 字存一次，客户端点停止时已生成的内容不会丢
SAVE_INTERVAL_SECONDS = 0.8
SAVE_INTERVAL_CHARS = 120
BEIJING = ZoneInfo("Asia/Shanghai")
# 证券简称里的通用后缀：问「美的怎么样」能对上「美的集团」，但不会把「集团」当股票名
NAME_SUFFIXES = (
    "集团", "股份", "控股", "科技", "银行", "证券", "汽车", "电子", "医药", "药业",
    "能源", "实业", "发展", "国际", "生物", "材料", "新材", "传媒", "资本", "投资",
    "保险", "地产", "置业", "环境", "重工", "工业", "机械", "电器", "食品", "饮料",
    "酒业", "纸业", "化学", "化工", "航空", "港口", "高速", "电力", "水务", "燃气",
    "物流", "软件", "信息", "通信", "网络", "智能", "光电", "半导体", "医疗", "健康",
    "家居", "服饰", "纺织", "钢铁", "矿业", "有色", "黄金", "铝业",
)
GENERIC_ALIASES = frozenset({"中国", "中华", "控股", "集团", "股份", "国际", "实业", "发展"})

# 来源标签 -> 跳转目标 / 悬停说明：旧消息只存字符串，新消息存带目标的来源对象。
SECURITY_SOURCE_TARGETS: dict[str, tuple[str, str]] = {
    "行情快照": ("?section=quote", "查看该股行情与估值"),
    "财务摘要": ("?section=financials", "查看该股财务摘要"),
    "最新研报": ("?tab=overview", "查看该股最新研报的研究摘要"),
    "判断清单": ("?tab=thesis", "查看该股研究判断与待验证清单"),
    "公告": ("?section=docs", "查看该股公告与材料"),
}
SOURCE_TARGETS: dict[str, tuple[str, str]] = {
    "我的自选": ("/me?tab=watchlist", "查看我的自选股与关注理由"),
    "我的持仓": ("/me?tab=positions", "查看当前持仓与成本"),
    "到价提醒": ("/me?tab=triggers", "查看到价提醒设置"),
    "模拟账户": ("/me?tab=sim", "查看模拟交易账户"),
    "我的记忆": ("/settings", "查看我的记忆文档"),
    "近 90 天差距与熟悉度": ("/review", "查看复盘页的差距与熟悉度"),
    "当前计划": ("/", "去今天页查看当前计划"),
    "待处理阻碍": ("/", "去今天页查看待处理阻碍"),
    "今日推荐": ("/", "去今天页查看今日推荐"),
}
FOCUS_SOURCE_PREFIXES = ("今日推荐", "当前计划", "待处理阻碍")


def _source_item(label: str, security: Security | None = None) -> dict[str, Any]:
    """把来源标签转成前端可渲染的来源对象；能定位的带 target，悬停都有说明。"""
    item: dict[str, Any] = {"label": label}
    if label in SECURITY_SOURCE_TARGETS:
        suffix, hint = SECURITY_SOURCE_TARGETS[label]
        item["hint"] = hint
        if security is not None:
            item["target"] = f"/security/{security.id}{suffix}"
            item["security_id"] = security.id
        return item
    if label.startswith("我的框架"):
        version = label.removeprefix("我的框架").strip()
        item["hint"] = "查看我的框架规则" + (f" {version}" if version else "")
        item["target"] = "/me?tab=framework"
        return item
    if label in SOURCE_TARGETS:
        target, hint = SOURCE_TARGETS[label]
        item["hint"] = hint
        item["target"] = target
        return item
    for prefix in FOCUS_SOURCE_PREFIXES:
        if label.startswith(prefix):
            item["hint"] = f"去今天页查看{prefix}条目"
            item["target"] = "/"
            return item
    if label.startswith("研究项目：") or label.startswith("笔记："):
        is_note = label.startswith("笔记：")
        if security is not None:
            item["hint"] = "查看该股的研究项目" if not is_note else "查看该股研究项目的笔记"
            item["target"] = f"/study/{security.id}"
            item["security_id"] = security.id
        else:
            item["hint"] = "查看研究项目" if not is_note else "查看研究笔记"
        return item
    if label.startswith("资料："):
        item["hint"] = "查看该股研究项目里的这份资料"
        if security is not None:
            item["target"] = f"/study/{security.id}"
            item["security_id"] = security.id
        return item
    item["hint"] = "本次回答引用的数据来源"
    return item


def _research_label_security(
    label: str, securities: list[Security], fallback: Security | None
) -> Security | None:
    """研究项目 / 笔记标签里带了股票名：跳到标签自己那只票，而不是焦点那一只。"""
    if not (label.startswith("研究项目：") or label.startswith("笔记：")):
        return fallback
    for security in securities:
        if label == f"研究项目：{security.name}" or f"：{security.name} · " in label:
            return security
    return fallback


def _source_items_for(
    labels: list[str], securities: list[Security], effective_security_id: int | None
) -> list[dict[str, Any]]:
    primary = next((item for item in securities if item.id == effective_security_id), None)
    if primary is None and securities:
        primary = securities[0]
    return [
        _source_item(label, _research_label_security(label, securities, primary))
        for label in labels
    ]


Bind = Engine | Connection


class AssistantError(ValueError):
    """请求本身不合法：空问题、超长、没配模型。"""


class AssistantNotFound(LookupError):
    """对话不存在。"""


@dataclass
class ChatTurn:
    """一轮问答在开始流式输出前就定下来的东西。"""

    conversation_id: int
    title: str
    context_label: str
    sources: list[str]
    model: str
    effort: str
    system_prompt: str
    messages: list[dict[str, str]]
    user_message_id: int
    source_items: list[dict[str, Any]] = field(default_factory=list)
    replace_message_id: int | None = None
    llm: ResolvedLlm | None = None
    user_id: int | None = None


def _clip(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _iso(value: datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


def _today() -> str:
    return datetime.now(UTC).astimezone(BEIJING).date().isoformat()


# ---------------------------------------------------------------- 识别提到的股票


def _aliases(name: str) -> list[str]:
    """从证券简称生成可匹配的别名：全称、去掉通用后缀、去掉「中国」前缀。"""
    name = (name or "").strip()
    if not name:
        return []
    result = [name]
    for suffix in NAME_SUFFIXES:
        if name.endswith(suffix) and len(name) - len(suffix) >= 2:
            result.append(name[: -len(suffix)])
            break
    if name.startswith("中国") and len(name) - 2 >= 2:
        result.append(name[2:])
    return [item for item in result if len(item) >= 2 and item not in GENERIC_ALIASES]


def detect_securities(session: Session, question: str) -> list[Security]:
    """从问题里认出手提到的股票：代码或常用简称，按出现的先后排，最多 3 只。"""
    if not question:
        return []
    hits: list[tuple[int, int, Security]] = []
    for security in session.scalars(select(Security).order_by(Security.id)).all():
        position = -1
        if security.code and len(security.code) >= 4 and security.code in question:
            position = question.index(security.code)
        else:
            for alias in _aliases(security.name):
                if alias in question:
                    position = question.index(alias)
                    break
        if position >= 0:
            hits.append((position, security.id or 0, security))
    hits.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in hits[:MAX_SECURITIES]]


# ---------------------------------------------------------------- 上下文拼装


def _research_note_snippet(text: str, limit: int = 16) -> str:
    flat = " ".join((text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[:limit] + "…"


def _research_pack(
    session: Session, security: Security
) -> tuple[dict[str, Any] | None, list[str]]:
    """把当前账号这只票的研究项目带进上下文（只读、按账号过滤）；拿不到不挡问答。"""
    try:
        project = session.scalar(
            select(ResearchProject).where(ResearchProject.security_id == security.id)
        )
        if project is None:
            return None, []
        data = research.get_project(session, project.id)
        steps = research.list_steps(session, project.id)
        watch_items = research.list_watch_items(session, project.id)
        materials = research.list_materials(session, project.id)
        note = research.get_note(session, project.id)
    except Exception as exc:  # noqa: BLE001 - 研究项目读不出来只降级，不挡问答
        logger.warning("助理取研究项目失败 %s：%s", security.symbol, exc)
        return None, []
    content = note.get("content") or ""
    truncated = len(content) > RESEARCH_NOTE_CONTEXT_CHARS
    excerpt = content[:RESEARCH_NOTE_CONTEXT_CHARS] + ("…" if truncated else "")
    pack: dict[str, Any] = {
        "project_id": project.id,
        "security_id": security.id,
        "name": security.name,
        "code": security.code,
        "symbol": security.symbol,
        "status": data.get("status"),
        "status_label": data.get("status_label"),
        "next_review_date": data.get("next_review_date"),
        "counts": data.get("counts"),
        "steps": [
            {
                "position": step.get("position"),
                "question": _clip(step.get("question"), 160),
                "done": bool(step.get("done")),
            }
            for step in steps[:RESEARCH_STEPS_CONTEXT_LIMIT]
        ],
        "watch_items": [
            {
                "content": _clip(item.get("content"), 160),
                "due_date": item.get("due_date"),
            }
            for item in watch_items[:20]
        ],
        "materials": [
            {
                "material_id": item.get("id"),
                "title": _clip(item.get("title"), 120),
                "category": item.get("category_label"),
                "evidence_level": item.get("evidence_label"),
                "source": _clip(item.get("source"), 60),
                "chars": item.get("content_chars", 0),
                "url": item.get("url") or "",
            }
            for item in materials[:RESEARCH_MATERIAL_INDEX_LIMIT]
        ],
        "note": {
            "exists": bool(note.get("exists")),
            "chars": note.get("chars", 0),
            "history_count": note.get("history_count", 0),
            "updated_at": note.get("updated_at"),
            "excerpt": excerpt,
            "truncated": truncated,
        },
    }
    labels = [f"研究项目：{security.name}"]
    if content:
        labels.append(f"笔记：{security.name} · {_research_note_snippet(content)}")
    return pack, labels


def _brief_pack(session: Session, security: Security) -> dict[str, Any]:
    fields = (
        "as_of", "last_price", "market_cap", "pe_ttm", "pb", "return_1y_pct",
        "distance_from_52w_high_pct", "pe_percentile_3y", "pb_percentile_3y", "roe_now",
        "roe_trend_3y", "documents", "latest_document", "warning",
    )
    try:
        brief = security_brief(session, security)
    except Exception as exc:  # noqa: BLE001 - 外部行情失败只降级，不挡问答
        logger.warning("助理取行情失败 %s：%s", security.symbol, exc)
        return {"warning": "行情快照取不到"}
    return {key: brief.get(key) for key in fields}


def _points(items: list[ResearchPoint], limit: int = 5) -> list[dict[str, str]]:
    return [
        {"title": _clip(item.title, 60), "analysis": _clip(item.analysis, 220)}
        for item in items[:limit]
    ]


def _report_pack(analysis: Analysis, report: ResearchReport) -> dict[str, Any]:
    pack: dict[str, Any] = {
        "version": analysis.version,
        "data_as_of": report.data_as_of,
        "one_line_view": _clip(report.one_line_view, 400),
        "claim_statement": _clip(report.claim_statement, 400),
        "research_priority": report.research_priority,
        "business_model": _clip(report.business_model, 400),
        "valuation_view": _clip(report.valuation_view, 500),
        "target_price": {
            "status": report.target_price_status,
            "low": report.target_price_low,
            "high": report.target_price_high,
            "basis": _clip(report.target_price_basis, 300),
        },
        "invalidation_condition": _clip(report.invalidation_condition, 300),
        "valid_until": report.valid_until,
        "financial_metrics": [
            {
                "name": item.name,
                "current": item.current_value,
                "prior": item.prior_value or "",
                "trend": item.trend,
                "interpretation": _clip(item.interpretation, 160),
            }
            for item in report.financial_metrics[:8]
        ],
        "strengths": _points(report.strengths),
        "risks": _points(report.risks),
        "value_trap_risks": _points(report.value_trap_risks, 4),
        "catalysts": [
            {
                "title": item.title,
                "category": item.category,
                "time_window": item.time_window,
                "impact_path": _clip(item.impact_path, 200),
                "priced_in": item.priced_in,
                "confirmation_signals": [_clip(text, 80) for text in item.confirmation_signals[:4]],
                "invalidation_conditions": [
                    _clip(text, 80) for text in item.invalidation_conditions[:4]
                ],
            }
            for item in report.catalysts[:5]
        ],
        "scenarios": [
            {
                "name": item.name,
                "thesis": _clip(item.thesis, 260),
                "assumptions": [_clip(text, 100) for text in item.assumptions[:4]],
                "signposts": [_clip(text, 100) for text in item.signposts[:4]],
            }
            for item in report.scenarios[:3]
        ],
        "verification_checklist": [_clip(text, 120) for text in report.verification_checklist[:6]],
        "missing_information": [_clip(text, 120) for text in report.missing_information[:6]],
    }
    regression = report.valuation_regression
    if regression is not None:
        pack["valuation_regression"] = {
            "mechanism": regression.mechanism,
            "current_anchor": _clip(regression.current_anchor, 160),
            "target_anchor": _clip(regression.target_anchor, 160),
            "path": _clip(regression.path, 300),
            "time_window": _clip(regression.time_window, 80),
            "milestones": [_clip(text, 100) for text in regression.milestones[:4]],
            "invalidation_conditions": [
                _clip(text, 100) for text in regression.invalidation_conditions[:4]
            ],
        }
    review = report.role_review
    if review is not None:
        pack["role_review"] = {
            "lenses": [
                {
                    "role": lens.role,
                    "view": _clip(lens.view, 240),
                    "confidence": lens.confidence,
                    "objection": _clip(lens.objection, 160),
                }
                for lens in (review.technical, review.fundamental, review.risk)
            ],
            "cross_check": {
                "agreements": [_clip(text, 100) for text in review.cross_check.agreements[:3]],
                "conflicts": [_clip(text, 100) for text in review.cross_check.conflicts[:3]],
                "resolution": _clip(review.cross_check.resolution, 240),
            },
        }
    return pack


def _financials_pack(security: Security) -> dict[str, Any]:
    try:
        raw = security_financials(security)
    except Exception as exc:  # noqa: BLE001 - 外部财报失败只降级
        logger.warning("助理取财务失败 %s：%s", security.symbol, exc)
        return {"warning": "财务摘要取不到"}
    keys = (
        "report_date", "period", "revenue", "revenue_yoy_pct", "net_profit_parent",
        "net_profit_parent_yoy_pct", "gross_margin_pct", "net_margin_pct", "eps",
        "roe_pct", "debt_asset_ratio_pct",
    )
    annual = [
        {key: row.get(key) for key in keys}
        for row in (raw.get("annual") or [])[-4:]
        if isinstance(row, dict)
    ]
    latest = raw.get("latest")
    return {
        "source": raw.get("source", ""),
        "currency": raw.get("currency", ""),
        "report_date": raw.get("report_date", ""),
        "report_period": raw.get("report_period", ""),
        "annual": annual,
        "latest": {key: latest.get(key) for key in keys} if isinstance(latest, dict) else None,
        "warning": raw.get("warning", ""),
    }


def _security_pack(
    session: Session,
    security: Security,
    held: dict[tuple[str, str], dict[str, Any]],
    active_triggers: list[PriceTrigger],
) -> dict[str, Any]:
    pack: dict[str, Any] = {
        "id": security.id,
        "code": security.code,
        "name": security.name,
        "market": security.market,
        "industry": security.industry,
        "sector_template": security.sector_template,
        "brief": _brief_pack(session, security),
        "financials": _financials_pack(security),
    }
    try:
        latest = latest_report(session, security.id)
    except Exception as exc:  # noqa: BLE001 - 旧研报格式异常不该挡问答
        logger.warning("助理取研报失败 %s：%s", security.symbol, exc)
        latest = None
    pack["latest_report"] = _report_pack(*latest) if latest else None

    try:
        summary = summaries_for(session, [security.id]).get(security.id, {})
        rows = list_checkpoints(session, security.id, include_closed=True)[:12]
        pack["checkpoints"] = {
            "summary": summary,
            "items": [
                {
                    "kind": row.kind,
                    "status": row.status,
                    "needs_review": bool(row.needs_review),
                    "text": _clip(row.text, 140),
                    "due_at": _iso(row.due_at),
                }
                for row in rows
            ],
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("助理取判断清单失败 %s：%s", security.symbol, exc)
        pack["checkpoints"] = {"summary": {}, "items": []}

    docs = session.scalars(
        select(Document)
        .where(Document.security_id == security.id)
        .order_by(Document.published_at.desc(), Document.id.desc())
        .limit(8)
    ).all()
    pack["recent_documents"] = [
        {
            "document_id": doc.id,
            "title": _clip(doc.title, 120),
            "published_at": doc.published_at,
            "doc_type": doc.doc_type,
            "parsed": bool((doc.text_content or "").strip()),
        }
        for doc in docs
    ]

    watch = session.scalar(
        select(Watchlist).where(
            Watchlist.security_id == security.id, Watchlist.active.is_(True)
        )
    )
    pack["in_watchlist"] = watch is not None
    pack["watchlist_note"] = _clip(watch.thesis_note, 200) if watch else ""

    position = held.get((security.market, security.code))
    pack["position"] = (
        {
            "shares": position.get("shares"),
            "avg_cost": position.get("avg_cost"),
            "invested": position.get("invested"),
            "market_value": position.get("market_value"),
            "first_buy_date": position.get("first_buy_date", ""),
            "note": _clip(position.get("note"), 60),
        }
        if position
        else None
    )
    pack["triggers"] = [
        {
            "direction": trigger.direction,
            "target_price": trigger.target_price,
            "note": _clip(trigger.note, 80),
        }
        for trigger in active_triggers
        if trigger.security_id == security.id
    ]
    return pack


def _global_pack(
    session: Session,
) -> tuple[dict[str, Any], list[str], dict[tuple[str, str], dict[str, Any]], list[PriceTrigger]]:
    sources: list[str] = []
    pack: dict[str, Any] = {}
    held: dict[tuple[str, str], dict[str, Any]] = {}
    active_triggers: list[PriceTrigger] = []

    try:
        items = list_watchlist(session)
        researched = set(
            session.scalars(
                select(Analysis.security_id)
                .where(Analysis.analysis_type == "deep_research")
                .distinct()
            ).all()
        )
        pack["watchlist"] = {
            "count": len(items),
            "items": [
                {
                    "name": item.security.name,
                    "code": item.security.code,
                    "market": item.security.market,
                    "note": _clip(item.thesis_note, 60),
                    "researched": item.security_id in researched,
                }
                for item in items[:LIST_LIMIT]
            ],
        }
        if items:
            sources.append("我的自选")
    except Exception as exc:  # noqa: BLE001
        logger.warning("助理取自选失败：%s", exc)
        pack["watchlist"] = {"count": 0, "items": [], "warning": "自选取不到"}

    try:
        rows = positions(session)
        pack["positions"] = [
            {
                "market": row.get("market", ""),
                "code": row.get("code", ""),
                "name": row.get("name", ""),
                "shares": row.get("shares"),
                "avg_cost": row.get("avg_cost"),
                "invested": row.get("invested"),
                "market_value": row.get("market_value"),
                "first_buy_date": row.get("first_buy_date", ""),
                "note": _clip(row.get("note"), 60),
            }
            for row in rows[:LIST_LIMIT]
        ]
        for row in rows:
            held[(row.get("market", ""), row.get("code", ""))] = row
        if rows:
            sources.append("我的持仓")
    except Exception as exc:  # noqa: BLE001
        logger.warning("助理取持仓失败：%s", exc)
        pack["positions"] = []

    try:
        active_triggers = [t for t in list_triggers(session) if t.status == "active"]
        pack["active_triggers"] = [
            {
                "name": trigger.security.name if trigger.security else "",
                "direction": trigger.direction,
                "target_price": trigger.target_price,
                "note": _clip(trigger.note, 80),
            }
            for trigger in active_triggers[:LIST_LIMIT]
        ]
        if active_triggers:
            sources.append("到价提醒")
    except Exception as exc:  # noqa: BLE001
        logger.warning("助理取提醒失败：%s", exc)
        pack["active_triggers"] = []

    try:
        account = get_sim_account(session)
        pack["sim_account"] = (
            {
                "initial_cash": account.initial_cash,
                "buy_fee_rate": account.buy_fee_rate,
                "sell_fee_rate": account.sell_fee_rate,
                "created_at": _iso(account.created_at),
            }
            if account is not None
            else None
        )
        if account is not None:
            sources.append("模拟账户")
    except Exception as exc:  # noqa: BLE001
        logger.warning("助理取模拟账户失败：%s", exc)
        pack["sim_account"] = None

    return pack, sources, held, active_triggers


def _security_sources(pack: dict[str, Any]) -> list[str]:
    labels: list[str] = []
    brief = pack.get("brief") or {}
    if any(
        brief.get(key) is not None
        for key in ("last_price", "pe_ttm", "pb", "pe_percentile_3y", "pb_percentile_3y")
    ) or brief.get("as_of"):
        labels.append("行情快照")
    if pack.get("latest_report"):
        labels.append("最新研报")
    financials = pack.get("financials") or {}
    if financials.get("annual") or financials.get("latest"):
        labels.append("财务摘要")
    if (pack.get("checkpoints") or {}).get("items"):
        labels.append("判断清单")
    if pack.get("recent_documents"):
        labels.append("公告")
    return labels


def _focus_pack(
    session: Session, focus_type: str | None, focus_id: int | None
) -> dict[str, Any] | None:
    """用户从今天页某条推荐 / 计划 / 阻碍点「问助理」带进来的上下文。"""
    if not focus_type or focus_id is None:
        return None
    try:
        if focus_type == "today_item":
            data = today_feed.get_today_item(session, focus_id)
            if data is None:
                return None
            payload = data.get("payload") or {}
            security = (
                {
                    "id": data["security_id"],
                    "name": data["security_name"],
                    "symbol": data["security_symbol"],
                }
                if data.get("security_id")
                else None
            )
            if security is None:
                # 老推荐条目 / 扫描候选可能没建档：按 payload 里的市场 + 代码从标的池补建
                resolved = ensure_security(
                    session,
                    market=str(payload.get("market") or ""),
                    code=str(payload.get("code") or ""),
                )
                if resolved is not None:
                    security = {
                        "id": resolved.id,
                        "name": resolved.name,
                        "symbol": resolved.symbol,
                    }
            return {
                "type": "today_item",
                "label": "今日推荐",
                "kind": data["kind_label"],
                "title": data["title"],
                "why": _clip(data["why"], 200),
                "payload": payload,
                "security": security,
            }
        if focus_type == "plan":
            data = plans.get_plan(session, focus_id)
            if data is None:
                return None
            security = (
                {
                    "id": data["security_id"],
                    "name": data["security_name"],
                    "symbol": data["security_symbol"],
                }
                if data.get("security_id")
                else None
            )
            return {
                "type": "plan",
                "label": "当前计划",
                "title": data["title"],
                "detail": _clip(data["detail"], 300),
                "reason": _clip(data["reason"], 200),
                "status": data["status"],
                "security": security,
            }
        if focus_type == "blocker":
            data = plans.get_blocker(session, focus_id)
            if data is None:
                return None
            security = (
                {
                    "id": data["security_id"],
                    "name": data["security_name"],
                    "symbol": data["security_symbol"],
                }
                if data.get("security_id")
                else None
            )
            return {
                "type": "blocker",
                "label": "待处理阻碍",
                "kind": data["kind_label"],
                "title": data["title"],
                "detail": _clip(data["detail"], 300),
                "action_hint": _clip(data["action_hint"], 120),
                "status": data["status"],
                "security": security,
            }
    except Exception as exc:  # noqa: BLE001 - 条目上下文取不到不挡问答
        logger.warning("助理取条目上下文失败：%s", exc)
        _focus_rollback(session)
    return None


def _focus_rollback(session: Session) -> None:
    try:
        session.rollback()
    except Exception:  # noqa: BLE001
        pass


def _today_pack(
    session: Session, settings: Settings | None = None
) -> tuple[dict[str, Any], list[str]]:
    """当前计划、待处理阻碍与今日推荐：助理回答「我现在有什么计划」时的事实来源。"""
    pack: dict[str, Any] = {}
    sources: list[str] = []
    try:
        rows = plans.list_plans(session)[:8]
        pack["plans"] = [
            {
                "id": row["id"],
                "name": row["security_name"],
                "symbol": row["security_symbol"],
                "title": _clip(row["title"], 80),
                "detail": _clip(row["detail"], 160),
                "reason": _clip(row["reason"], 120),
            }
            for row in rows
        ]
        if rows:
            sources.append("当前计划")
    except Exception as exc:  # noqa: BLE001
        logger.warning("助理取当前计划失败：%s", exc)
        _focus_rollback(session)
        pack["plans"] = []
    try:
        rows = plans.list_open_blockers(session, settings)[:8]
        pack["blockers"] = [
            {
                "id": row["id"],
                "kind": row["kind_label"],
                "title": _clip(row["title"], 80),
                "detail": _clip(row["detail"], 160),
                "action_hint": _clip(row["action_hint"], 80),
                "security": row["security_name"],
            }
            for row in rows
        ]
        if rows:
            sources.append("待处理阻碍")
    except Exception as exc:  # noqa: BLE001
        logger.warning("助理取待处理阻碍失败：%s", exc)
        _focus_rollback(session)
        pack["blockers"] = []
    try:
        rows = today_feed.list_today_items(session)[:8]
        pack["today_items"] = [
            {
                "id": row["id"],
                "kind": row["kind_label"],
                "title": _clip(row["title"], 80),
                "why": _clip(row["why"], 120),
                "security": row["security_name"],
            }
            for row in rows
        ]
        if rows:
            sources.append("今日推荐")
    except Exception as exc:  # noqa: BLE001
        logger.warning("助理取今日推荐失败：%s", exc)
        _focus_rollback(session)
        pack["today_items"] = []
    return pack, sources


def build_context(
    session: Session,
    security_id: int | None,
    question: str,
    *,
    focus_type: str | None = None,
    focus_id: int | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """拼出这一轮给模型的工作台数据快照。"""
    focus_pack = _focus_pack(session, focus_type, focus_id)
    focus_security_id = None
    if focus_pack and focus_pack.get("security"):
        focus_security_id = focus_pack["security"].get("id")
    effective_security_id = security_id if security_id is not None else focus_security_id
    securities: list[Security] = []
    if effective_security_id is not None:
        current = session.get(Security, effective_security_id)
        if current is not None:
            securities.append(current)
    for item in detect_securities(session, question):
        if all(item.id != existing.id for existing in securities):
            securities.append(item)
    securities = securities[:MAX_SECURITIES]

    payload, sources, held, active_triggers = _global_pack(session)
    today_pack, today_sources = _today_pack(session, settings)
    payload = {"today": _today(), **payload, **today_pack}
    sources.extend(today_sources)
    if focus_pack:
        payload["today_focus"] = focus_pack
        sources.append(str(focus_pack.get("label") or ""))
    try:
        memory = effective_content(session)
    except Exception as exc:  # noqa: BLE001 - 记忆读不出来不挡问答
        logger.warning("助理取记忆失败：%s", exc)
        memory = ""
    if memory:
        memory = prioritized_content(memory, MEMORY_CONTEXT_CHARS)
    if memory:
        payload["memory"] = memory
        sources.append("我的记忆")
    if securities:
        packs = [
            _security_pack(session, security, held, active_triggers)
            for security in securities
        ]
        payload["securities"] = packs
        for pack in packs:
            sources.extend(_security_sources(pack))
    research_packs: list[dict[str, Any]] = []
    for security in securities:
        research_pack, research_labels = _research_pack(session, security)
        if research_pack is not None:
            research_packs.append(research_pack)
            sources.extend(research_labels)
    if research_packs:
        payload["research_projects"] = research_packs
    try:
        context_security_id = (
            effective_security_id
            if effective_security_id is not None
            else (securities[0].id if len(securities) == 1 else None)
        )
        # 三处模型共用同一份只读用户上下文：这里拿框架、近 90 天差距、最近动作与当前个股
        pack = user_context.build_user_context(session, security_id=context_security_id)
        actions = pack.get("actions") or []
        fw_block = pack.get("framework")
        if fw_block:
            fw = dict(fw_block)
            # framework 契约保持原形状（4 键事件）；带 detail 的动作放 user_context
            fw["recent_events"] = [
                {key: item.get(key) for key in ("id", "kind", "title", "date")}
                for item in actions
            ]
            payload["framework"] = fw
            if fw.get("version"):
                sources.append(f"我的框架 v{fw['version']}")
        payload["user_context"] = {
            "window_days": pack.get("window_days"),
            "insight": pack.get("insight"),
            "focus": pack.get("focus"),
            "recent_actions": actions,
        }
        insight = pack.get("insight") or {}
        if insight.get("gap") or insight.get("familiarity") or insight.get("pending"):
            sources.append("近 90 天差距与熟悉度")
    except Exception as exc:  # noqa: BLE001
        logger.warning("助理取框架失败：%s", exc)
    if focus_pack:
        prefix = str(focus_pack.get("label") or "")
        title = str(focus_pack.get("title") or "")
        label = f"{prefix}：{_clip(title, 22)}" if title else prefix
    else:
        label = "、".join(security.name for security in securities) if securities else "工作台全局"
    deduped: list[str] = []
    for source in sources:
        if source and source not in deduped:
            deduped.append(source)
    deduped = deduped[:14]
    return {
        "label": label,
        "sources": deduped,
        "source_items": _source_items_for(deduped, securities, effective_security_id),
        "payload": payload,
        "securities": [security.id for security in securities],
    }


# ---------------------------------------------------------------- 会话读写


def _history(
    session: Session, conversation_id: int, before_id: int | None = None
) -> list[dict[str, str]]:
    statement = select(AssistantMessage).where(
        AssistantMessage.conversation_id == conversation_id
    )
    if before_id is not None:
        statement = statement.where(AssistantMessage.id < before_id)
    rows = session.scalars(
        statement.order_by(AssistantMessage.id.desc()).limit(MAX_HISTORY_MESSAGES)
    ).all()
    result: list[dict[str, str]] = []
    for row in reversed(rows):
        content = (row.content or "").strip()
        if not content or row.role not in {"user", "assistant"}:
            continue
        result.append({"role": row.role, "content": _clip(content, HISTORY_CHAR_LIMIT)})
    return result


def _sources_of(message: AssistantMessage) -> list[str]:
    return [item["label"] for item in _source_items_of(message)]


def _source_items_of(message: AssistantMessage) -> list[dict[str, Any]]:
    try:
        value = json.loads(message.sources_json or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(value, list):
        return []
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in value:
        if isinstance(entry, str):
            label = entry.strip()
            if not label:
                continue
            item = _source_item(label)
        elif isinstance(entry, dict):
            label = str(entry.get("label") or "").strip()
            if not label:
                continue
            item = {"label": label}
            for key in ("target", "hint", "security_id"):
                if entry.get(key) not in (None, ""):
                    item[key] = entry[key]
        else:
            continue
        if item["label"] in seen:
            continue
        seen.add(item["label"])
        items.append(item)
    return items


def message_json(message: AssistantMessage) -> dict[str, Any]:
    return {
        "id": message.id,
        "role": message.role,
        "content": message.content,
        "sources": _sources_of(message),
        "source_items": _source_items_of(message),
        "model": message.model,
        "created_at": _iso(message.created_at),
    }


def conversation_json(
    conversation: AssistantConversation, message_count: int | None = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": conversation.id,
        "title": conversation.title,
        "security_id": conversation.security_id,
        "created_at": _iso(conversation.created_at),
        "updated_at": _iso(conversation.updated_at),
    }
    if message_count is not None:
        payload["message_count"] = message_count
    return payload


def list_conversations(
    session: Session, limit: int = LIST_LIMIT
) -> list[dict[str, Any]]:
    statement = select(AssistantConversation)
    rows = session.scalars(
        statement.order_by(
            AssistantConversation.updated_at.desc(), AssistantConversation.id.desc()
        ).limit(limit)
    ).all()
    if not rows:
        return []
    counts = dict(
        session.execute(
            select(AssistantMessage.conversation_id, func.count(AssistantMessage.id))
            .where(AssistantMessage.conversation_id.in_([row.id for row in rows]))
            .group_by(AssistantMessage.conversation_id)
        ).all()
    )
    return [conversation_json(row, int(counts.get(row.id, 0))) for row in rows]


def _get_conversation(
    session: Session, conversation_id: int
) -> AssistantConversation | None:
    return session.get(AssistantConversation, conversation_id)


def conversation_detail(
    session: Session, conversation_id: int
) -> dict[str, Any]:
    conversation = _get_conversation(session, conversation_id)
    if conversation is None:
        raise AssistantNotFound("对话不存在")
    rows = session.scalars(
        select(AssistantMessage)
        .where(AssistantMessage.conversation_id == conversation_id)
        .order_by(AssistantMessage.id)
    ).all()
    return {
        **conversation_json(conversation, len(rows)),
        "messages": [message_json(row) for row in rows],
    }


def delete_conversation(session: Session, conversation_id: int) -> bool:
    conversation = _get_conversation(session, conversation_id)
    if conversation is None:
        return False
    # SQLite 没开外键级联，先显式删消息再删会话
    session.execute(
        delete(AssistantMessage).where(AssistantMessage.conversation_id == conversation_id)
    )
    session.delete(conversation)
    session.commit()
    return True


def rename_conversation(
    session: Session, conversation_id: int, title: str
) -> dict[str, Any]:
    conversation = _get_conversation(session, conversation_id)
    if conversation is None:
        raise AssistantNotFound("对话不存在")
    clean = (title or "").strip()
    if not clean:
        raise AssistantError("标题不能为空")
    if len(clean) > MAX_CONVERSATION_TITLE_CHARS:
        raise AssistantError(f"标题太长了，最多 {MAX_CONVERSATION_TITLE_CHARS} 字")
    # 显式写回原 updated_at：SQLAlchemy 的 onupdate 会把标题修改也算成一次更新，
    # 导致历史列表按最近时间排序时被改名顶到最前；改名不应改变会话的时间顺序。
    session.execute(
        update(AssistantConversation)
        .where(AssistantConversation.id == conversation.id)
        .values(title=clean, updated_at=AssistantConversation.updated_at)
    )
    session.commit()
    session.refresh(conversation)
    count = session.scalar(
        select(func.count(AssistantMessage.id)).where(
            AssistantMessage.conversation_id == conversation.id
        )
    )
    return conversation_json(conversation, int(count or 0))


def validate_question(message: str, settings: Settings) -> str:
    """只校验不落库：先挡住空问题、超长问题与未配置模型。"""
    question = (message or "").strip()
    if not question:
        raise AssistantError("问题不能为空")
    if len(question) > MAX_MESSAGE_CHARS:
        raise AssistantError(f"问题太长了，最多 {MAX_MESSAGE_CHARS} 字")
    if not llm_configured(settings):
        raise AssistantError(
            "尚未配置模型服务（在设置 → 连接里配置，或设置 ARK_API_KEY），无法使用 AI 助理"
        )
    return question


def prepare_chat(
    session: Session,
    settings: Settings,
    *,
    message: str,
    conversation_id: int | None = None,
    security_id: int | None = None,
    focus_type: str | None = None,
    focus_id: int | None = None,
) -> ChatTurn:
    """校验、落库用户消息、拼上下文；模型调用留给下一步的流式输出。"""
    question = validate_question(message, settings)

    conversation: AssistantConversation | None = None
    if conversation_id is not None:
        conversation = _get_conversation(session, conversation_id)
        if conversation is None:
            raise AssistantNotFound("对话不存在")
    current_security = (
        session.get(Security, security_id) if security_id is not None else None
    )
    prior = _history(session, conversation.id) if conversation is not None else []
    effective_id = (
        current_security.id
        if current_security is not None
        else (conversation.security_id if conversation is not None else None)
    )
    # 先拼上下文再建会话 / 落用户消息：上下文取数降级时会 rollback，
    # 此时会话还没有未提交的写入，不会把新会话或用户消息回滚掉。
    context = build_context(
        session,
        effective_id,
        question,
        focus_type=focus_type,
        focus_id=focus_id,
        settings=settings,
    )

    if conversation is None:
        conversation = AssistantConversation(
            title=question[:24],
            security_id=current_security.id if current_security is not None else None,
        )
        session.add(conversation)
        session.flush()
    else:
        if current_security is not None and conversation.security_id != current_security.id:
            conversation.security_id = current_security.id
        if not conversation.title:
            conversation.title = question[:24]

    user_message = AssistantMessage(
        conversation_id=conversation.id, role="user", content=question
    )
    session.add(user_message)
    conversation.updated_at = utcnow()
    session.commit()
    session.refresh(user_message)

    resolved = resolve_llm(session, "assistant", settings)
    model = resolved.model
    effort = resolved.effort
    rendered = (
        f"当前页面：{context['label']}\n"
        f"工作台数据（JSON）：\n{json.dumps(context['payload'], ensure_ascii=False)}\n\n"
        f"我的问题：{question}"
    )
    return ChatTurn(
        conversation_id=conversation.id,
        title=conversation.title,
        context_label=context["label"],
        sources=list(context["sources"]),
        source_items=list(context["source_items"]),
        model=model,
        effort=effort,
        system_prompt=assistant_system_prompt(_today()),
        messages=[*prior, {"role": "user", "content": rendered}],
        user_message_id=user_message.id,
        llm=resolved,
        user_id=session_user_id(session),
    )


def prepare_regenerate(
    session: Session,
    settings: Settings,
    *,
    message_id: int,
) -> ChatTurn:
    """重答最后一条助理回答：复用原问题重新拼上下文，流式覆盖旧回答，不新增消息。"""
    message = session.get(AssistantMessage, message_id)
    if message is None:
        raise AssistantNotFound("消息不存在")
    conversation = _get_conversation(session, message.conversation_id)
    if conversation is None:
        raise AssistantNotFound("消息不存在")
    if message.role != "assistant":
        raise AssistantError("只能重新生成助理回答")
    rows = session.scalars(
        select(AssistantMessage)
        .where(AssistantMessage.conversation_id == conversation.id)
        .order_by(AssistantMessage.id)
    ).all()
    if not rows or rows[-1].id != message.id:
        raise AssistantError("只能重新生成最后一条回答")
    user_row = next(
        (row for row in reversed(rows) if row.id < message.id and row.role == "user"),
        None,
    )
    if user_row is None:
        raise AssistantError("找不到这条回答对应的问题")
    question = validate_question(user_row.content, settings)
    context = build_context(
        session, conversation.security_id, question, settings=settings
    )
    prior = _history(session, conversation.id, before_id=user_row.id)
    resolved = resolve_llm(session, "assistant", settings)
    model = resolved.model
    effort = resolved.effort
    rendered = (
        f"当前页面：{context['label']}\n"
        f"工作台数据（JSON）：\n{json.dumps(context['payload'], ensure_ascii=False)}\n\n"
        f"我的问题：{question}"
    )
    return ChatTurn(
        conversation_id=conversation.id,
        title=conversation.title,
        context_label=context["label"],
        sources=list(context["sources"]),
        source_items=list(context["source_items"]),
        model=model,
        effort=effort,
        system_prompt=assistant_system_prompt(_today()),
        messages=[*prior, {"role": "user", "content": rendered}],
        user_message_id=user_row.id,
        replace_message_id=message.id,
        llm=resolved,
        user_id=session_user_id(session),
    )


# ---------------------------------------------------------------- 流式输出


def _session_for(bind: Bind, user_id: int | None = None) -> Session:
    session = sessionmaker(bind=bind, autoflush=False, expire_on_commit=False)()
    if user_id is not None:
        bind_user_scope(session, int(user_id))
    else:
        bind_owner_scope(session)
    return session


def save_assistant_message(
    bind: Bind,
    conversation_id: int,
    content: str,
    sources: list[str],
    model: str,
    message_id: int | None = None,
    source_items: list[dict[str, Any]] | None = None,
    user_id: int | None = None,
) -> int | None:
    """流式输出期间请求会话可能已经关了，用绑定到同一个库的新会话落库。

    传 message_id 就更新那条回复（边生成边存），不传就新建。对话在回答中途被删掉
    就返回 None：宁可丢掉半句回答，也不要留下没有会话的孤儿消息。
    """
    with _session_for(bind, user_id) as session:
        conversation = session.get(AssistantConversation, conversation_id)
        if conversation is None:
            return None
        if message_id is not None:
            message = session.get(AssistantMessage, message_id)
            if message is None or message.conversation_id != conversation_id:
                return None
            message.content = content
            message.sources_json = json.dumps(
                source_items if source_items is not None else sources,
                ensure_ascii=False,
            )
            message.model = model
        else:
            message = AssistantMessage(
                conversation_id=conversation_id,
                role="assistant",
                content=content,
                sources_json=json.dumps(
                    source_items if source_items is not None else sources,
                    ensure_ascii=False,
                ),
                model=model,
            )
            session.add(message)
        conversation.updated_at = utcnow()
        session.commit()
        session.refresh(message)
        return int(message.id)


def _parse_tool_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(str(raw or "{}"))
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _run_tool(
    bind: Bind,
    name: str,
    args: dict[str, Any],
    settings: Settings | None = None,
    user_id: int | None = None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """一条工具调用的独立会话执行；工具异常也变成 {"error": ...} 交回模型。"""
    try:
        with Session(bind=bind) as db:
            if user_id is not None:
                bind_user_scope(db, int(user_id))
            else:
                bind_owner_scope(db)
            return assistant_tools.call(db, name, args, settings=settings, context=context)
    except Exception as exc:  # noqa: BLE001 - 工具异常不能让问答挂掉
        logger.warning("助理工具执行失败 %s：%s", name, exc)
        return {"error": f"{type(exc).__name__}: {exc}"[:300]}


# DeepSeek 网关/模型偶发把工具调用按原始 DSML 文本塞进正文（实测多发生在没带 tools
# 的收尾流式调用里）。这些标记不该给用户看到，宁可丢掉也不直出乱码。
DSML_START = "<｜｜DSML｜｜"
DSML_CALLS_END = "</｜｜DSML｜｜ calls>"
# 收尾流式（不带 tools）前的提醒：模型仍想调工具时就会把调用写成 DSML 原文。
WRAP_UP_NOTE = (
    "工具调用次数已用完。请不要再调用任何工具，也不要输出任何工具调用标记；"
    "直接根据上面的工具结果用中文正文回答，拿不到的数据就说明拿不到。"
)


def _dsml_prefix_tail(text: str) -> int:
    """text 末尾有几个字符可能是 DSML_START 的前半截（流式片段会把标记切开）。"""
    for size in range(min(len(text), len(DSML_START) - 1), 0, -1):
        if DSML_START.startswith(text[-size:]):
            return size
    return 0


def _strip_dsml_events(events: Iterator[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """把 delta 里混进来的 DSML 原文剪掉；其余事件原样透传。"""
    buf = ""
    in_block = False
    for event in events:
        if event.get("type") == "dsml_reset":
            # 上一轮畸形 DSML 没闭合时，收尾流式前先清掉残留状态，避免吞掉干净回答
            buf, in_block = "", False
            continue
        if event.get("type") != "delta":
            if buf and not in_block:
                yield {"type": "delta", "text": buf}
            buf, in_block = "", False
            yield event
            continue
        buf += str(event.get("text") or "")
        out: list[str] = []
        while buf:
            if in_block:
                end = buf.find(DSML_CALLS_END)
                if end == -1:
                    keep = len(DSML_CALLS_END) - 1
                    buf = buf[-keep:] if len(buf) > keep else buf
                    break
                buf = buf[end + len(DSML_CALLS_END):]
                in_block = False
                continue
            start = buf.find(DSML_START)
            if start != -1:
                out.append(buf[:start])
                buf = buf[start + len(DSML_START):]
                in_block = True
                continue
            tail = _dsml_prefix_tail(buf)
            if tail:
                out.append(buf[:-tail])
                buf = buf[-tail:]
            else:
                out.append(buf)
                buf = ""
            break
        text = "".join(out)
        if text:
            yield {"type": "delta", "text": text}
    if buf and not in_block:
        yield {"type": "delta", "text": buf}


def _wrap_up_events(
    client: Any, turn: ChatTurn, messages: list[dict[str, Any]]
) -> Iterator[dict[str, Any]]:
    """不带工具再流式收尾：必须明说「不要再调用工具」，否则模型会把调用写成 DSML 原文。"""
    for piece in client.chat_stream(
        turn.system_prompt,
        [*messages[1:], {"role": "user", "content": WRAP_UP_NOTE}],
        max_tokens=MAX_TOKENS,
    ):
        yield {"type": "delta", "text": piece}


def _fallback_answer_events(
    client: Any,
    turn: ChatTurn,
    messages: list[dict[str, Any]],
    *,
    used_tool: bool,
) -> Iterator[dict[str, Any]]:
    """工具轮失败后的兜底：优先走带重试的流式收集，再退回普通流式。"""
    retry = getattr(client, "_stream_content_with_retry", None)
    if callable(retry):
        fallback_messages = list(messages)
        if used_tool:
            fallback_messages.append({"role": "user", "content": WRAP_UP_NOTE})
        content, _usage = retry(fallback_messages, MAX_TOKENS)
        if content.strip():
            yield {"type": "delta", "text": content}
            return
    stream = getattr(client, "chat_stream", None)
    if not callable(stream):
        raise RuntimeError("模型没有可用的流式回答方式")
    history = (
        [*messages[1:], {"role": "user", "content": WRAP_UP_NOTE}]
        if used_tool
        else turn.messages
    )
    for piece in stream(turn.system_prompt, history, max_tokens=MAX_TOKENS):
        yield {"type": "delta", "text": piece}


def _merge_tool_source_items(turn: ChatTurn, result: Any) -> Any:
    """把工具结果里的 source_items 并进本轮来源：来源列表写清用了哪份资料、哪段笔记。

    工具返回的 source_items 不交给模型看（从结果里摘掉），只记到这一轮回答的来源里，
    随增量保存与 done 事件一起落库；仍受 14 项上限约束。
    """
    if not isinstance(result, dict):
        return result
    raw = result.pop("source_items", None)
    if not isinstance(raw, list):
        return result
    if turn.source_items is None:
        turn.source_items = []
    existing = {
        str(item.get("label") or "")
        for item in turn.source_items
        if isinstance(item, dict)
    }
    for item in raw:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").strip()
        if not label or label in existing:
            continue
        if len(turn.source_items) >= MAX_TURN_SOURCES:
            break
        clean: dict[str, Any] = {
            "label": label,
            "hint": str(item.get("hint") or "本次回答引用的数据来源"),
        }
        for key in ("target", "security_id"):
            if item.get(key) not in (None, ""):
                clean[key] = item[key]
        turn.source_items.append(clean)
        if label not in turn.sources:
            turn.sources.append(label)
        existing.add(label)
    return result


def _answer_events(
    client: Any, turn: ChatTurn, bind: Bind, settings: Settings | None = None
) -> Iterator[dict[str, Any]]:
    """先跑有界工具循环（模型决定查什么），再产出正文增量。

    事件：{"type": "delta", "text"} / {"type": "tool", "name", "label"} /
    {"type": "proposal", "proposal"} / {"type": "permission_request", "request"}。
    有 stream_tool_turn 的客户端每轮都走流式（正文边收边下发，工具名一出现就先报进度）；
    旧桩客户端没有 stream_tool_turn 时退回 tool_turn。工具轮失败但还没吐出正文时走
    _stream_content_with_retry 兜底，不直接挂掉。
    """
    stream_tool_turn = getattr(client, "stream_tool_turn", None)
    tool_turn = getattr(client, "tool_turn", None)
    use_stream = callable(stream_tool_turn)
    if not use_stream and not callable(tool_turn):
        for piece in client.chat_stream(turn.system_prompt, turn.messages, max_tokens=MAX_TOKENS):
            yield {"type": "delta", "text": piece}
        return
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": turn.system_prompt},
        *turn.messages,
    ]
    used_tool = False
    for _ in range(MAX_TOOL_ROUNDS):
        emitted_content = False
        announced_indices: set[Any] = set()
        message: Any = None
        try:
            if use_stream:
                for event in stream_tool_turn(
                    messages, assistant_tools.TOOL_SPECS, max_tokens=MAX_TOKENS
                ):
                    kind = event.get("type")
                    if kind == "delta":
                        text = str(event.get("text") or "")
                        if text:
                            emitted_content = True
                            yield {"type": "delta", "text": text}
                    elif kind == "tool_progress":
                        name = str(event.get("name") or "")
                        index = event.get("index")
                        if index is not None:
                            announced_indices.add(index)
                        if name:
                            yield {
                                "type": "tool",
                                "name": name,
                                "label": assistant_tools.label(name),
                            }
                    elif kind == "message":
                        message = event.get("message")
            else:
                message = tool_turn(messages, assistant_tools.TOOL_SPECS)
        except Exception as exc:  # noqa: BLE001
            if emitted_content:
                # 已经流给用户的内容不能悄悄重来一遍；交给上层出 error，已生成部分照常落库
                raise
            logger.warning("助理工具轮失败，改走兜底回答：%s", exc)
            yield from _fallback_answer_events(client, turn, messages, used_tool=used_tool)
            return
        if message is None:
            if emitted_content:
                raise RuntimeError("模型流式输出没有返回完整消息")
            logger.warning("助理工具轮没有返回消息，改走兜底回答")
            yield from _fallback_answer_events(client, turn, messages, used_tool=used_tool)
            return
        tool_calls = list(getattr(message, "tool_calls", None) or [])
        content = str(getattr(message, "content", None) or "")
        if not tool_calls:
            if emitted_content:
                if DSML_START in content:
                    # 模型把工具调用写成了 DSML 正文：正文增量已被外层剪掉，再补一轮干净的收尾流式
                    logger.warning("模型把工具调用写成了 DSML 正文，改走收尾流式")
                    yield {"type": "dsml_reset"}
                    yield from _wrap_up_events(client, turn, messages)
                return
            if content.strip() and DSML_START not in content:
                yield {"type": "delta", "text": content}
                return
            if content.strip():
                logger.warning("模型把工具调用写成了 DSML 正文，改走收尾流式")
                yield from _wrap_up_events(client, turn, messages)
                return
            for piece in client.chat_stream(
                turn.system_prompt, turn.messages, max_tokens=MAX_TOKENS
            ):
                yield {"type": "delta", "text": piece}
            return
        used_tool = True
        messages.append(
            {
                "role": "assistant",
                "content": content,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments or "{}",
                        },
                    }
                    for tc in tool_calls
                ],
            }
        )
        for tc in tool_calls:
            name = str(getattr(tc.function, "name", "") or "")
            args = _parse_tool_args(getattr(tc.function, "arguments", ""))
            index = getattr(tc, "index", None)
            if index is None or index not in announced_indices:
                yield {"type": "tool", "name": name, "label": assistant_tools.label(name)}
            result = _run_tool(
                bind,
                name,
                args,
                settings,
                getattr(turn, "user_id", None),
                context={
                    "conversation_id": turn.conversation_id,
                    "message_id": turn.user_message_id,
                },
            )
            result = _merge_tool_source_items(turn, result)
            proposal = result.get("proposal") if isinstance(result, dict) else None
            if isinstance(proposal, dict):
                yield {"type": "proposal", "proposal": proposal}
            permission_request = (
                result.get("permission_request") if isinstance(result, dict) else None
            )
            if isinstance(permission_request, dict):
                yield {"type": "permission_request", "request": permission_request}
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps(result, ensure_ascii=False, default=str)[
                        :MAX_TOOL_RESULT_CHARS
                    ],
                }
            )
    # 工具轮用完模型还没给正文：不带工具再流式收尾，保证一定有回答。
    yield from _wrap_up_events(client, turn, messages)


def stream_events(settings: Settings, turn: ChatTurn, bind: Bind) -> Iterator[dict[str, Any]]:
    """start → delta* →（error）→ done；客户端中断时在 finally 里保存已生成的部分。"""
    source_items = getattr(turn, "source_items", None)
    replace_id = getattr(turn, "replace_message_id", None)
    yield {
        "type": "start",
        "conversation_id": turn.conversation_id,
        "title": turn.title,
        "context_label": turn.context_label,
        "sources": turn.sources,
        "source_items": source_items or [],
        "model": turn.model,
    }
    parts: list[str] = []
    saved_id: int | None = replace_id
    stored_any = False
    error: str | None = None
    finalized = False
    gone = False
    chars = 0
    saved_chars = 0
    saved_at = 0.0
    try:
        try:
            client = ArkResearchClient(
                settings,
                model=turn.model,
                effort=turn.effort,
                llm=getattr(turn, "llm", None),
            )
            for event in _strip_dsml_events(
                _answer_events(client, turn, bind, settings)
            ):
                if event.get("type") != "delta":
                    yield event
                    continue
                piece = str(event.get("text") or "")
                if not piece:
                    continue
                parts.append(piece)
                chars += len(piece)
                # 客户端点停止时生成器可能停在 yield 上再也回不到 finally，
                # 所以边生成边存（先存再吐）：首段立刻存，之后按时间/字数节流
                if not gone and (
                    saved_id is None
                    or not stored_any
                    or chars - saved_chars >= SAVE_INTERVAL_CHARS
                    or time.monotonic() - saved_at >= SAVE_INTERVAL_SECONDS
                ):
                    try:
                        stored = save_assistant_message(
                            bind,
                            turn.conversation_id,
                            "".join(parts).strip(),
                            turn.sources,
                            turn.model,
                            message_id=saved_id,
                            source_items=source_items,
                            user_id=getattr(turn, "user_id", None),
                        )
                    except Exception:  # noqa: BLE001 - 落库失败不打断回答，结尾还会再存
                        logger.exception("增量保存助理回复失败")
                    else:
                        saved_at = time.monotonic()
                        saved_chars = chars
                        if stored is None:
                            gone = True
                        else:
                            saved_id = stored
                            stored_any = True
                yield {"type": "delta", "text": piece}
        except Exception as exc:  # noqa: BLE001 - 原因要原样给前端看
            logger.warning("助理模型调用失败：%s", exc)
            error = str(exc) or "模型调用失败"
        content = "".join(parts).strip()
        if content and not gone:
            try:
                stored = save_assistant_message(
                    bind,
                    turn.conversation_id,
                    content,
                    turn.sources,
                    turn.model,
                    message_id=saved_id,
                    source_items=source_items,
                    user_id=getattr(turn, "user_id", None),
                )
                if stored is None:
                    gone = True
                else:
                    saved_id = stored
                    stored_any = True
            except Exception as exc:  # noqa: BLE001
                logger.exception("保存助理回复失败")
                if error is None:
                    error = f"回复已生成，但没能存进本地库：{exc}"
        finalized = True
        if error is not None:
            yield {"type": "error", "detail": error}
        has_new = saved_id is not None and (stored_any or replace_id is None)
        yield {
            "type": "done",
            "conversation_id": turn.conversation_id,
            "message_id": saved_id,
            "sources": turn.sources if has_new else [],
            "source_items": (source_items or []) if has_new else [],
        }
    finally:
        # 正常结束已经存过；中途被关掉（停止 / 断开）时把已有内容补存到最新
        if not finalized and not gone:
            partial = "".join(parts).strip()
            if partial:
                try:
                    save_assistant_message(
                        bind,
                        turn.conversation_id,
                        partial,
                        turn.sources,
                        turn.model,
                        message_id=saved_id,
                        source_items=source_items,
                        user_id=getattr(turn, "user_id", None),
                    )
                except Exception:  # noqa: BLE001
                    logger.exception("保存中断的部分回复失败")
