"""我的框架：应用与回看（迭代 4）。

三个只读聚合，全部确定性、不调模型、不改任何真源、不升框架版本：
1. 研报对照清单：个股最新研报逐条对照启用的选股口径 + 4 条研究标准，
   只给「满足 / 不满足 / 缺数据」和事实句；
2. 每条规则的 90 天回看：被引用次数、动作事件数、快照例外与真实计数；
3. 复盘差距卡 + 熟悉度指标：近 90 天「说的 vs 做的」与四项可复算指标。

判据：复盘能看到差距；指标可复算；仍不给买卖建议。
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from stock_agent import framework, training
from stock_agent.config import get_settings
from stock_agent.criteria import list_criteria
from stock_agent.database import (
    ACCOUNT_REAL,
    ACCOUNT_SIM,
    Analysis,
    AssistantMessage,
    Checkpoint,
    FrameworkEvent,
    FrameworkVersion,
    PreferenceNote,
    Trade,
    ValuationMetric,
    utcnow,
)
from stock_agent.preferences import _value_text, correction_stats
from stock_agent.thesis import KIND_LABELS, MAX_PER_REPORT
from stock_agent.trades import real_review_facts
from stock_agent.training import JUDGED_SIDES, REASON_TAGS, adopted_preference_rules

logger = logging.getLogger(__name__)

# 回看 / 差距卡 / 熟悉度指标统一窗口（天）
INSIGHT_WINDOW_DAYS = 90
# 引用解析：版本号后面同一句最多看这么多字
CITATION_WINDOW_CHARS = 80
# 研报里可能带 evidence 的七类条目（与 framework 研究标准「证据与克制」一致）
EVIDENCE_FIELDS: tuple[str, ...] = (
    "financial_metrics",
    "strengths",
    "risks",
    "governance_and_accounting",
    "undervaluation_hypotheses",
    "value_trap_risks",
    "catalysts",
)
# 选股口径指标 → valuation_metrics 列（只有这 5 个有按股值）
SELECTION_METRIC_FIELDS: dict[str, str] = {
    "pe_percentile_3y": "pe_percentile_3y",
    "pb_percentile_3y": "pb_percentile_3y",
    "pe_ttm": "pe_now",
    "pb": "pb_now",
    "roe_trend_3y": "roe_trend_3y",
}
# 交易快照 context_json 字段 → 能判定的口径指标（例外统计只认这几个）
CONTEXT_METRIC_FIELDS: dict[str, str] = {
    "pe_percentile_3y": "pe_percentile",
    "pb_percentile_3y": "pb_percentile",
    "pe_ttm": "pe_ttm",
    "pb": "pb",
}
OP_SYMBOL: dict[str, str] = {"gt": ">", "gte": "≥", "lt": "<", "lte": "≤"}
MECHANISM_LABELS: dict[str, str] = {
    "earnings_growth": "盈利增长",
    "multiple_recovery": "估值修复",
    "both": "两者都有",
    "unresolved": "证据不足",
}
REGRESSION_MECHANISMS = ("earnings_growth", "multiple_recovery", "both")
RESEARCH_TITLES: dict[str, str] = {
    str(entry["id"]): str(entry["title"]) for entry in framework.RESEARCH_ITEMS
}
CHECKPOINT_STATUS_LABELS: dict[str, str] = {
    "open": "待验证",
    "confirmed": "成立",
    "broken": "推翻",
    "expired": "已过期",
    "superseded": "被取代",
    "dropped": "已放弃",
}

# 引用解析用的正则：只认规则编号形态，避免把普通词算进去
RULE_ID_PATTERN = re.compile(
    r"(?<![\w:])(?:criteria:\d+|training:\d+|pref:\d+|style:summary"
    r"|research:[a-z_]+|stats:[a-z_]+)(?![\w:])"
)
VERSION_PATTERN = re.compile(r"框架\s*[vV](\d+)")
SENTENCE_END_PATTERN = re.compile(r"[。！？!?\n]")


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _local_date(value: datetime) -> date:
    """按应用时区算日期（和 criteria._today / preferences 窗口同一套）。"""
    aware = _aware(value)
    try:
        zone = ZoneInfo(get_settings().app_timezone)
    except Exception:  # noqa: BLE001 - 时区配置不对就退回 UTC
        zone = UTC
    return aware.astimezone(zone).date()


def _cutoff_dt(now: datetime) -> datetime:
    return _aware(now) - timedelta(days=INSIGHT_WINDOW_DAYS)


def _cutoff_date(now: datetime) -> str:
    return (_local_date(now) - timedelta(days=INSIGHT_WINDOW_DAYS)).isoformat()


def _json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _hit(op: str, value: float, threshold: float) -> bool:
    if op == "gt":
        return value > threshold
    if op == "gte":
        return value >= threshold
    if op == "lt":
        return value < threshold
    return value <= threshold


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _safe_scalars(db: Session, statement: Any) -> list[Any]:
    """可选表 / 查询失败时降级为空列表，不把只读接口拖成 500。"""
    try:
        return list(db.scalars(statement).all())
    except SQLAlchemyError:
        db.rollback()
        logger.warning("框架回看查询失败，已降级为空", exc_info=True)
        return []


def _current_snapshot(db: Session) -> tuple[int, dict[str, Any]]:
    """只读取当前框架版本与四层规则，不写库、不升版。

    digest 与最新版本一致就是当前版本；不一致时给出的版本号与下次
    `ensure_framework` 会升到的版本一致。
    """
    payload = framework.compile_rules(db)
    digest = framework._digest(payload)  # noqa: SLF001 - 同包复用编译口径
    latest = framework._latest(db)  # noqa: SLF001
    if latest is not None and latest.digest == digest:
        return int(latest.version), payload
    return (int(latest.version) if latest is not None else 0) + 1, payload


def _window_trades(db: Session, now: datetime) -> list[Trade]:
    cutoff_date = _cutoff_date(now)
    rows = _safe_scalars(db, select(Trade).where(Trade.trade_date >= cutoff_date))
    return [row for row in rows if (row.trade_date or "") >= cutoff_date]


def _window_events(db: Session, now: datetime) -> list[FrameworkEvent]:
    cutoff_dt = _cutoff_dt(now)
    rows = _safe_scalars(db, select(FrameworkEvent).where(FrameworkEvent.created_at >= cutoff_dt))
    return [
        row
        for row in rows
        if row.created_at is None or _aware(row.created_at) >= cutoff_dt
    ]


def _window_messages(db: Session, now: datetime) -> list[AssistantMessage]:
    cutoff_dt = _cutoff_dt(now)
    rows = _safe_scalars(
        db,
        select(AssistantMessage).where(
            AssistantMessage.role == "assistant",
            AssistantMessage.created_at >= cutoff_dt,
        ),
    )
    return [
        row
        for row in rows
        if row.created_at is None or _aware(row.created_at) >= cutoff_dt
    ]


def _window_reports(db: Session, now: datetime) -> list[Analysis]:
    cutoff_dt = _cutoff_dt(now)
    rows = _safe_scalars(
        db,
        select(Analysis).where(
            Analysis.analysis_type == "deep_research",
            Analysis.created_at >= cutoff_dt,
        ),
    )
    return [
        row
        for row in rows
        if row.created_at is None or _aware(row.created_at) >= cutoff_dt
    ]


def _window_checkpoints(db: Session, now: datetime) -> list[Checkpoint]:
    cutoff_dt = _cutoff_dt(now)
    rows = _safe_scalars(db, select(Checkpoint).where(Checkpoint.created_at >= cutoff_dt))
    return [
        row
        for row in rows
        if row.created_at is None or _aware(row.created_at) >= cutoff_dt
    ]


# ---------------------------------------------------------------------------
# 1. 研报对照清单
# ---------------------------------------------------------------------------


def _report_evidence_count(report: Any) -> int:
    count = 0
    for name in EVIDENCE_FIELDS:
        for item in getattr(report, name, None) or []:
            if getattr(item, "evidence", None):
                count += 1
    return count


def _payload_has_evidence(payload: dict[str, Any]) -> bool:
    for name in EVIDENCE_FIELDS:
        items = payload.get(name)
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict) and item.get("evidence"):
                return True
    return False


def _judge_criterion(
    criterion: Any, metric_row: ValuationMetric | None
) -> tuple[str, str]:
    """一条选股口径对这只票：满足 / 不满足 / 缺数据 + 事实句。"""
    symbol = OP_SYMBOL.get(criterion.op, criterion.op)
    threshold_text = _value_text(criterion.metric, float(criterion.value))
    rule_text = f"口径 {symbol} {threshold_text}"
    field = SELECTION_METRIC_FIELDS.get(criterion.metric)
    if field is None:
        return "missing", f"没有按股数据可判（{rule_text}）"
    value = _number(getattr(metric_row, field, None)) if metric_row is not None else None
    if value is None:
        return "missing", f"这只票还没有这项估值数据（{rule_text}）"
    verdict = "met" if _hit(criterion.op, value, float(criterion.value)) else "unmet"
    current_text = _value_text(criterion.metric, value)
    return verdict, f"当前 {current_text}，{rule_text}"


def _research_check_items(
    db: Session, report: Any, analysis: Analysis | None
) -> list[dict[str, str]]:
    """研究标准 4 条：按最新研报 + 该版检查点判，只给三态与事实。"""
    items: list[dict[str, str]] = []

    # research:base —— 免责声明 + 至少一条带 evidence 的条目
    disclaimer_ok = bool(str(getattr(report, "disclaimer", "") or "").strip())
    evidence_count = _report_evidence_count(report)
    base_met = disclaimer_ok and evidence_count > 0
    disclaimer_text = "免责声明已写" if disclaimer_ok else "缺免责声明"
    if evidence_count > 0:
        evidence_text = f"带证据的条目 {evidence_count} 条"
    else:
        evidence_text = "没有带证据的条目"
    items.append(
        {
            "id": "research:base",
            "title": RESEARCH_TITLES["research:base"],
            "verdict": "met" if base_met else "unmet",
            "fact": f"{disclaimer_text} · {evidence_text}",
        }
    )

    # research:target —— resolved 要区间 / 依据 / 复核日期 / 失效条件齐全；
    # unresolved 要价格为空且写了失效条件
    status = str(getattr(report, "target_price_status", "") or "unresolved")
    resolved = status == "resolved"
    low = getattr(report, "target_price_low", None)
    high = getattr(report, "target_price_high", None)
    basis = str(getattr(report, "target_price_basis", "") or "").strip()
    valid_until = str(getattr(report, "valid_until", "") or "").strip()
    invalidation = str(getattr(report, "invalidation_condition", "") or "").strip()
    if resolved:
        problems: list[str] = []
        if low is None or high is None or low <= 0 or high <= 0 or low > high:
            problems.append("价格区间无效")
        if not basis:
            problems.append("缺推导依据")
        if not valid_until:
            problems.append("缺复核日期")
        if not invalidation:
            problems.append("缺失效条件")
        if problems:
            items.append(
                {
                    "id": "research:target",
                    "title": RESEARCH_TITLES["research:target"],
                    "verdict": "unmet",
                    "fact": "目标价已定，但" + "、".join(problems),
                }
            )
        else:
            items.append(
                {
                    "id": "research:target",
                    "title": RESEARCH_TITLES["research:target"],
                    "verdict": "met",
                    "fact": (
                        f"目标价 {float(low):.2f}–{float(high):.2f}"
                        " · 推导依据、复核日期、失效条件齐全"
                    ),
                }
            )
    else:
        problems = []
        if low is not None or high is not None:
            problems.append("状态未定却填了目标价")
        if not invalidation:
            problems.append("缺失效条件")
        if problems:
            items.append(
                {
                    "id": "research:target",
                    "title": RESEARCH_TITLES["research:target"],
                    "verdict": "unmet",
                    "fact": "、".join(problems),
                }
            )
        else:
            items.append(
                {
                    "id": "research:target",
                    "title": RESEARCH_TITLES["research:target"],
                    "verdict": "met",
                    "fact": "目标价未定（证据不足），失效条件已写",
                }
            )

    # research:regression —— resolved 要机制 + 路径 + 时间窗；未定目标价时不适用
    if not resolved:
        items.append(
            {
                "id": "research:regression",
                "title": RESEARCH_TITLES["research:regression"],
                "verdict": "met",
                "fact": "目标价未定，不适用",
            }
        )
    else:
        regression = getattr(report, "valuation_regression", None)
        mechanism = str(getattr(regression, "mechanism", "") or "") if regression else ""
        path = str(getattr(regression, "path", "") or "").strip() if regression else ""
        window = (
            str(getattr(regression, "time_window", "") or "").strip() if regression else ""
        )
        if mechanism in REGRESSION_MECHANISMS and path and window:
            label = MECHANISM_LABELS.get(mechanism, mechanism)
            items.append(
                {
                    "id": "research:regression",
                    "title": RESEARCH_TITLES["research:regression"],
                    "verdict": "met",
                    "fact": f"机制：{label} · 路径与时间窗已写",
                }
            )
        else:
            problems = []
            if mechanism not in REGRESSION_MECHANISMS:
                if mechanism:
                    problems.append(f"机制为{MECHANISM_LABELS.get(mechanism, mechanism)}")
                else:
                    problems.append("缺机制")
            if not path:
                problems.append("缺路径")
            if not window:
                problems.append("缺时间窗")
            items.append(
                {
                    "id": "research:regression",
                    "title": RESEARCH_TITLES["research:regression"],
                    "verdict": "unmet",
                    "fact": "、".join(problems),
                }
            )

    # research:checkpoints —— 这一版 1–12 条且类型都在六类内
    rows: list[Checkpoint] = []
    analysis_id = getattr(analysis, "id", None) if analysis is not None else None
    if analysis_id is not None:
        rows = _safe_scalars(
            db, select(Checkpoint).where(Checkpoint.analysis_id == analysis_id)
        )
    kinds = [str(row.kind or "") for row in rows]
    invalid = sorted({kind for kind in kinds if kind not in KIND_LABELS})
    if not rows:
        items.append(
            {
                "id": "research:checkpoints",
                "title": RESEARCH_TITLES["research:checkpoints"],
                "verdict": "missing",
                "fact": "这一版还没有抽取检查点",
            }
        )
    elif len(rows) > MAX_PER_REPORT or invalid:
        problems = []
        if len(rows) > MAX_PER_REPORT:
            problems.append(f"{len(rows)} 条，超过上限 {MAX_PER_REPORT}")
        if invalid:
            problems.append("含未知类型：" + "、".join(invalid))
        items.append(
            {
                "id": "research:checkpoints",
                "title": RESEARCH_TITLES["research:checkpoints"],
                "verdict": "unmet",
                "fact": "；".join(problems),
            }
        )
    else:
        present = [label for key, label in KIND_LABELS.items() if key in set(kinds)]
        items.append(
            {
                "id": "research:checkpoints",
                "title": RESEARCH_TITLES["research:checkpoints"],
                "verdict": "met",
                "fact": f"{len(rows)} 条检查点：" + "、".join(present),
            }
        )
    return items


def report_checklist(
    db: Session,
    security: Any,
    report: Any,
    analysis: Analysis | None,
) -> dict[str, Any]:
    """最新研报对照当前框架：选股口径 + 研究标准，逐条给三态与事实（只读）。"""
    version, payload = _current_snapshot(db)
    layers = {
        str(layer.get("key")): layer
        for layer in (payload.get("layers") or [])
        if isinstance(layer, dict)
    }
    criteria_rows = {row.id: row for row in list_criteria(db)}
    metric_row = db.get(ValuationMetric, (security.market, security.code))
    selection: list[dict[str, str]] = []
    for item in (layers.get("selection") or {}).get("items") or []:
        rule_id = str(item.get("id") or "")
        if not rule_id.startswith("criteria:"):
            continue
        try:
            criterion_id = int(rule_id.split(":", 1)[1])
        except ValueError:
            continue
        criterion = criteria_rows.get(criterion_id)
        if criterion is None or not criterion.enabled:
            continue
        verdict, fact = _judge_criterion(criterion, metric_row)
        selection.append(
            {
                "id": rule_id,
                "title": criterion.label,
                "verdict": verdict,
                "fact": fact,
            }
        )
    groups = [
        {
            "layer": framework.LAYER_TITLES["selection"],
            "items": selection,
        },
        {
            "layer": framework.LAYER_TITLES["research"],
            "items": _research_check_items(db, report, analysis),
        },
    ]
    summary = {"met": 0, "unmet": 0, "missing": 0}
    for group in groups:
        for item in group["items"]:
            summary[item["verdict"]] += 1
    return {"version": version, "summary": summary, "groups": groups}


# ---------------------------------------------------------------------------
# 2. 每条规则的 90 天回看
# ---------------------------------------------------------------------------


def _citation_pattern(rule_id: str) -> re.Pattern[str]:
    return re.compile(r"(?<![\w:])" + re.escape(rule_id) + r"(?![\w:])")


def _count_citations(pattern: re.Pattern[str], messages: list[AssistantMessage]) -> int:
    total = 0
    for message in messages:
        content = message.content or ""
        total += len(pattern.findall(content))
    return total


def _lookback_stats(db: Session, now: datetime) -> dict[str, Any]:
    reports = _window_reports(db, now)
    payloads = [_json_dict(row.payload_json) for row in reports]
    target_resolved = sum(
        1 for payload in payloads if str(payload.get("target_price_status") or "") == "resolved"
    )
    regression_given = 0
    for payload in payloads:
        regression = payload.get("valuation_regression")
        if not isinstance(regression, dict):
            continue
        if str(regression.get("mechanism") or "") in REGRESSION_MECHANISMS:
            regression_given += 1
    checkpoints = _window_checkpoints(db, now)
    status_counts = Counter(str(row.status or "") for row in checkpoints)
    trades = _window_trades(db, now)
    sim = sum(1 for row in trades if (row.account or ACCOUNT_REAL) == ACCOUNT_SIM)
    real = len(trades) - sim
    judged_rows = [row for row in trades if (row.side or "") in JUDGED_SIDES]
    tagged_rows = [row for row in judged_rows if (row.reason_tag or "").strip()]
    return {
        "reports": len(reports),
        "reports_with_evidence": sum(1 for payload in payloads if _payload_has_evidence(payload)),
        "target_resolved": target_resolved,
        "target_unresolved": len(payloads) - target_resolved,
        "regression_given": regression_given,
        "regression_unresolved": len(payloads) - regression_given,
        "checkpoints": len(checkpoints),
        "cp_confirmed": status_counts.get("confirmed", 0),
        "cp_broken": status_counts.get("broken", 0),
        "cp_open": status_counts.get("open", 0),
        "cp_expired": status_counts.get("expired", 0),
        "cp_superseded": status_counts.get("superseded", 0),
        "cp_dropped": status_counts.get("dropped", 0),
        "trades": len(trades),
        "real": real,
        "sim": sim,
        "judged": len(judged_rows),
        "tagged": len(tagged_rows),
        "tagged_horizon": sum(1 for row in tagged_rows if (row.horizon or "").strip()),
        "tagged_invalidation": sum(
            1 for row in tagged_rows if (row.invalidation or "").strip()
        ),
    }


def _facts_for(rule_id: str, stats: dict[str, Any]) -> list[str]:
    if rule_id == "research:base":
        if not stats["reports"]:
            return []
        return [
            f"研报 {stats['reports']} 份（带证据 {stats['reports_with_evidence']} 份）"
        ]
    if rule_id == "research:target":
        if not stats["reports"]:
            return []
        return [f"目标价已定 {stats['target_resolved']} · 未定 {stats['target_unresolved']}"]
    if rule_id == "research:regression":
        if not stats["reports"]:
            return []
        return [
            f"回归路径给出 {stats['regression_given']} · 证据不足 {stats['regression_unresolved']}"
        ]
    if rule_id == "research:checkpoints":
        if not stats["checkpoints"]:
            return []
        parts = [
            f"成立 {stats['cp_confirmed']}",
            f"推翻 {stats['cp_broken']}",
            f"待验证 {stats['cp_open']}",
        ]
        for key in ("cp_expired", "cp_superseded", "cp_dropped"):
            if stats[key]:
                parts.append(f"{CHECKPOINT_STATUS_LABELS[key[3:]]} {stats[key]}")
        return [f"判断点 {stats['checkpoints']} 条：" + " · ".join(parts)]
    if rule_id == "stats:trades":
        if not stats["trades"]:
            return []
        return [f"实盘 {stats['real']} · 模拟 {stats['sim']}"]
    if rule_id == "stats:reasons":
        if not stats["judged"]:
            return []
        return [f"带理由标签 {stats['tagged']}/{stats['judged']} 笔"]
    if rule_id == "stats:plan":
        if not stats["tagged"]:
            return []
        return [
            f"计划持有填写 {stats['tagged_horizon']}/{stats['tagged']}"
            f" · 失效条件 {stats['tagged_invalidation']}/{stats['tagged']}"
        ]
    if rule_id == "style:summary":
        if not stats["trades"]:
            return []
        return [f"交易 {stats['trades']} 笔"]
    return []


def _citable_text(
    cited: int,
    actions: int,
    exceptions: int | None,
    facts: list[str],
    judgeable: bool,
) -> str:
    if not cited and not actions and exceptions is None and not facts and not judgeable:
        return "近 90 天：无记录"
    parts = [f"被引用 {cited} 次", f"动作 {actions} 次"]
    if exceptions is not None:
        parts.append(f"例外 {exceptions} 次")
    elif judgeable:
        parts.append("无快照样本")
    parts.extend(facts)
    return "近 90 天：" + " · ".join(parts)


def rule_lookback(db: Session, now: datetime | None = None) -> dict[str, Any]:
    """每条现行规则近 90 天的事实回看（只读）：引用、动作、例外与计数。"""
    current = _aware(now or utcnow())
    _, payload = _current_snapshot(db)
    criteria_rows = {row.id: row for row in list_criteria(db)}
    messages = _window_messages(db, current)
    events = _window_events(db, current)
    action_counts: Counter[tuple[str, int]] = Counter()
    adopt_note_counts: Counter[int] = Counter()
    for event in events:
        if event.ref_type and event.ref_id is not None:
            action_counts[(str(event.ref_type), int(event.ref_id))] += 1
        if event.kind == "candidate_adopt":
            note_id = _json_dict(event.detail_json).get("note_id")
            if isinstance(note_id, int) and not isinstance(note_id, bool):
                adopt_note_counts[note_id] += 1
    trade_contexts: list[dict[str, Any]] = []
    for row in _window_trades(db, current):
        if (row.side or "") not in ("buy", "add"):
            continue
        context = training._context_of(row)  # noqa: SLF001 - 复用快照解析
        if context:
            trade_contexts.append(context)
    stats = _lookback_stats(db, current)

    items: list[dict[str, Any]] = []
    for layer in payload.get("layers") or []:
        if not isinstance(layer, dict):
            continue
        layer_title = str(layer.get("title") or "")
        for item in layer.get("items") or []:
            if not isinstance(item, dict):
                continue
            rule_id = str(item.get("id") or "")
            if not rule_id:
                continue
            facts = _facts_for(rule_id, stats)
            cited: int | None = None
            actions: int | None = None
            exceptions: int | None = None
            if rule_id.startswith("criteria:"):
                cited = _count_citations(_citation_pattern(rule_id), messages)
                try:
                    criterion_id = int(rule_id.split(":", 1)[1])
                except ValueError:
                    criterion_id = -1
                criterion = criteria_rows.get(criterion_id)
                actions = action_counts.get(("criterion", criterion_id), 0)
                field = (
                    CONTEXT_METRIC_FIELDS.get(criterion.metric)
                    if criterion is not None
                    else None
                )
                judgeable = field is not None
                if criterion is not None and field is not None:
                    sample = 0
                    violations = 0
                    for context in trade_contexts:
                        value = _number(context.get(field))
                        if value is None:
                            continue
                        sample += 1
                        if not _hit(criterion.op, value, float(criterion.value)):
                            violations += 1
                    exceptions = violations if sample else None
                text = _citable_text(cited, actions, exceptions, facts, judgeable)
            elif rule_id.startswith("training:"):
                cited = _count_citations(_citation_pattern(rule_id), messages)
                try:
                    rule_number = int(rule_id.split(":", 1)[1])
                except ValueError:
                    rule_number = -1
                actions = action_counts.get(("training_rule", rule_number), 0)
                text = _citable_text(cited, actions, None, facts, False)
            elif rule_id.startswith("pref:"):
                cited = _count_citations(_citation_pattern(rule_id), messages)
                try:
                    note_id = int(rule_id.split(":", 1)[1])
                except ValueError:
                    note_id = -1
                actions = action_counts.get(("pref_note", note_id), 0) + (
                    adopt_note_counts.get(note_id, 0)
                )
                text = _citable_text(cited, actions, None, facts, False)
            else:
                text = "近 90 天：" + " · ".join(facts) if facts else "近 90 天：无记录"
            items.append(
                {
                    "id": rule_id,
                    "layer": layer_title,
                    "title": str(item.get("title") or ""),
                    "cited": cited,
                    "actions": actions,
                    "exceptions": exceptions,
                    "facts": facts,
                    "text": text,
                }
            )
    return {"window_days": INSIGHT_WINDOW_DAYS, "items": items}


# ---------------------------------------------------------------------------
# 3. 复盘差距卡 + 熟悉度指标
# ---------------------------------------------------------------------------


def gap_card(db: Session, now: datetime | None = None) -> dict[str, Any]:
    """近 90 天「说的 vs 做的」差距卡：只列事实与差距，不评价对错。"""
    current = _aware(now or utcnow())
    criteria = list_criteria(db, enabled_only=True)
    notes = _safe_scalars(
        db, select(PreferenceNote).where(PreferenceNote.active.is_(True))
    )
    preference_notes = sum(1 for row in notes if (row.text or "").strip())
    try:
        adopted_rules = adopted_preference_rules(db)
    except SQLAlchemyError:
        db.rollback()
        adopted_rules = []
    said = {
        "criteria": len(criteria),
        "preference_notes": preference_notes,
        "training_rules": len(adopted_rules),
    }

    trades = _window_trades(db, current)
    sim = sum(1 for row in trades if (row.account or ACCOUNT_REAL) == ACCOUNT_SIM)
    real = len(trades) - sim
    judged_rows = [row for row in trades if (row.side or "") in JUDGED_SIDES]
    judged = len(judged_rows)
    tagged_rows = [row for row in judged_rows if (row.reason_tag or "").strip()]
    tagged = len(tagged_rows)
    horizon_filled = sum(1 for row in judged_rows if (row.horizon or "").strip())
    invalidation_filled = sum(1 for row in judged_rows if (row.invalidation or "").strip())
    tag_counts = Counter((row.reason_tag or "").strip() for row in tagged_rows)
    by_tag = [
        {"tag": tag, "count": count}
        for tag, count in sorted(
            tag_counts.items(),
            key=lambda pair: (
                -pair[1],
                REASON_TAGS.index(pair[0]) if pair[0] in REASON_TAGS else len(REASON_TAGS),
            ),
        )
    ]
    days, _ = training._holding_days(trades)  # noqa: SLF001 - 复用 FIFO 配对
    closed_count = len(days)
    median_holding_days = training._median(days)  # noqa: SLF001

    exception_sample = 0
    exceptions = 0
    for row in trades:
        if (row.side or "") not in ("buy", "add"):
            continue
        context = training._context_of(row)  # noqa: SLF001
        if not context:
            continue
        for criterion in criteria:
            field = CONTEXT_METRIC_FIELDS.get(criterion.metric)
            if not field:
                continue
            value = _number(context.get(field))
            if value is None:
                continue
            exception_sample += 1
            if not _hit(criterion.op, value, float(criterion.value)):
                exceptions += 1

    done = {
        "trades": len(trades),
        "real": real,
        "sim": sim,
        "judged": judged,
        "tagged": tagged,
        "horizon_filled": horizon_filled,
        "invalidation_filled": invalidation_filled,
        "horizon_fill_rate": round(horizon_filled / judged * 100, 1) if judged else None,
        "invalidation_fill_rate": (
            round(invalidation_filled / judged * 100, 1) if judged else None
        ),
        "by_tag": by_tag,
        "closed_count": closed_count,
        "median_holding_days": median_holding_days,
        "exception_sample": exception_sample,
        "exceptions": exceptions,
    }

    findings: list[str] = []
    if not trades and (said["criteria"] or said["preference_notes"] or said["training_rules"]):
        findings.append("近 90 天没有交易记录，看不出「做的」")
    if judged and tagged < judged:
        findings.append(f"可判定交易 {judged} 笔，带理由标签 {tagged} 笔")
    if judged and (horizon_filled < judged or invalidation_filled < judged):
        findings.append(
            f"计划持有填写 {horizon_filled}/{judged} 笔 · "
            f"失效条件 {invalidation_filled}/{judged} 笔"
        )
    if not exception_sample:
        findings.append("没有带快照的交易，算不了例外")
    elif exceptions:
        findings.append(
            f"带快照的买入里，{exceptions} 项不满足启用的口径（共检查 {exception_sample} 项）"
        )
    return {
        "window_days": INSIGHT_WINDOW_DAYS,
        "said": said,
        "done": done,
        "findings": findings,
    }


def _calibration_metric(db: Session, cutoff_dt: datetime) -> dict[str, Any]:
    """预测校准：近 90 天已判定（成立 / 推翻）的判断点里成立占多少。"""
    rows = _safe_scalars(db, select(Checkpoint).where(Checkpoint.resolved_at.is_not(None)))
    confirmed = 0
    broken = 0
    for row in rows:
        if row.status not in ("confirmed", "broken") or row.resolved_at is None:
            continue
        if _aware(row.resolved_at) < cutoff_dt:
            continue
        if row.status == "confirmed":
            confirmed += 1
        else:
            broken += 1
    denominator = confirmed + broken
    rate = round(confirmed / denominator * 100, 1) if denominator else None
    detail = (
        f"成立 {confirmed} · 推翻 {broken}"
        if denominator
        else "近 90 天还没有判定的判断点"
    )
    return {
        "key": "calibration",
        "label": "预测校准",
        "rate": rate,
        "numerator": confirmed,
        "denominator": denominator,
        "detail": detail,
        "window_days": INSIGHT_WINDOW_DAYS,
    }


def _correction_metric(db: Session) -> dict[str, Any]:
    """纠正率：直接复用 preferences.correction_stats(days=90) 的口径。"""
    try:
        stats = correction_stats(db, days=INSIGHT_WINDOW_DAYS)
    except SQLAlchemyError:
        db.rollback()
        logger.warning("纠正率查询失败，已降级为空", exc_info=True)
        stats = {"corrections": 0, "cards_shown": 0, "correction_rate": None}
    numerator = int(stats.get("corrections") or 0)
    denominator = int(stats.get("cards_shown") or 0)
    return {
        "key": "correction",
        "label": "纠正率",
        "rate": stats.get("correction_rate"),
        "numerator": numerator,
        "denominator": denominator,
        "detail": f"否掉 {numerator} 次 · 展示 {denominator} 张",
        "window_days": INSIGHT_WINDOW_DAYS,
    }


def _suggestion_repeat_metric(db: Session, current: datetime) -> dict[str, Any]:
    """建议重复度：同一身份的建议被「不要」超过一次的部分占总次数。"""
    events = _window_events(db, current)
    identities: list[str] = []
    for event in events:
        if event.kind == "suggestion_dismiss":
            fingerprint = str(_json_dict(event.detail_json).get("fingerprint") or "").strip()
            identity = fingerprint or f"framework_suggestion:{event.ref_id or ''}"
        elif event.kind == "rule_dismiss":
            identity = f"training:{event.ref_id}"
        elif event.kind == "candidate_dismiss":
            identity = f"framework_candidate:{event.ref_id}"
        else:
            continue
        identities.append(identity)
    denominator = len(identities)
    numerator = denominator - len(set(identities))
    rate = round(numerator / denominator * 100, 1) if denominator else None
    detail = (
        f"同一建议重复 {numerator} 次 · 「不要」{denominator} 次"
        if denominator
        else "近 90 天还没有「不要」记录"
    )
    return {
        "key": "suggestion_repeat",
        "label": "建议重复度",
        "rate": rate,
        "numerator": numerator,
        "denominator": denominator,
        "detail": detail,
        "window_days": INSIGHT_WINDOW_DAYS,
    }


def _version_rule_ids(
    db: Session, version: int, cache: dict[int, set[str]]
) -> set[str]:
    if version in cache:
        return cache[version]
    ids: set[str] = set()
    row = None
    try:
        row = db.scalar(
            select(FrameworkVersion).where(FrameworkVersion.version == version).limit(1)
        )
    except SQLAlchemyError:
        db.rollback()
        logger.warning("框架版本查询失败，已降级为空", exc_info=True)
    if row is not None:
        payload = _json_dict(row.payload_json)
        for layer in payload.get("layers") or []:
            if not isinstance(layer, dict):
                continue
            for item in layer.get("items") or []:
                if isinstance(item, dict) and item.get("id"):
                    ids.add(str(item["id"]))
    cache[version] = ids
    return ids


def _citation_accuracy_metric(db: Session, current: datetime) -> dict[str, Any]:
    """引用准确率：助理回答里「框架 vN」后引用的规则编号是否真在 vN 里。"""
    messages = _window_messages(db, current)
    cache: dict[int, set[str]] = {}
    numerator = 0
    denominator = 0
    for message in messages:
        content = message.content or ""
        matches = list(VERSION_PATTERN.finditer(content))
        for index, match in enumerate(matches):
            try:
                version = int(match.group(1))
            except ValueError:
                continue
            start = match.end()
            end = min(len(content), start + CITATION_WINDOW_CHARS)
            if index + 1 < len(matches):
                end = min(end, matches[index + 1].start())
            window_text = content[start:end]
            stop = SENTENCE_END_PATTERN.search(window_text)
            if stop is not None:
                window_text = window_text[: stop.start()]
            ids = RULE_ID_PATTERN.findall(window_text)
            if not ids:
                continue
            known = _version_rule_ids(db, version, cache)
            for rule_id in ids:
                denominator += 1
                if rule_id in known:
                    numerator += 1
    rate = round(numerator / denominator * 100, 1) if denominator else None
    detail = (
        f"引用 {denominator} 次 · 有效 {numerator} 次"
        if denominator
        else "近 90 天还没有引用"
    )
    return {
        "key": "citation_accuracy",
        "label": "引用准确率",
        "rate": rate,
        "numerator": numerator,
        "denominator": denominator,
        "detail": detail,
        "window_days": INSIGHT_WINDOW_DAYS,
    }


def familiarity(db: Session, now: datetime | None = None) -> list[dict[str, Any]]:
    """四项可复算的熟悉度指标：预测校准 / 纠正率 / 建议重复度 / 引用准确率。"""
    current = _aware(now or utcnow())
    cutoff_dt = _cutoff_dt(current)
    return [
        _calibration_metric(db, cutoff_dt),
        _correction_metric(db),
        _suggestion_repeat_metric(db, current),
        _citation_accuracy_metric(db, current),
    ]


def insight_json(db: Session, now: datetime | None = None) -> dict[str, Any]:
    """GET /api/framework/insight：近 90 天差距卡 + 熟悉度指标 + 实盘全部事实（只读）。"""
    current = _aware(now or utcnow())
    return {
        "window_days": INSIGHT_WINDOW_DAYS,
        "gap": gap_card(db, current),
        "familiarity": familiarity(db, current),
        "real": real_review_facts(db),
    }
