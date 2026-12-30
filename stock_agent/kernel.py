"""常驻智能体内核：24 小时在线的自主决策循环与任务账本。

- 每分钟廉价检查一次（scheduler 的 agent_kernel 作业），没事不调模型；
- 到点（next_wake_at）才醒来：带状态与工具清单调用模型，模型用原生工具调用
  查数据 / 给自己排任务 / 调 finish 设下次醒来；每轮记一条 job_runs
  （agent_tick；没事时 detail 以「本轮无事」开头，活动页归静默）；
- 任务账本 agent_tasks：内核给自己安排的事（deep_research / industry_scan），
  到点由执行器执行，各记一条 job_runs（agent_task）；
- 运行状态存 app_settings（键 agent_kernel_state）：enabled / next_wake_at /
  wake_reason，summary 等从 job_runs 最新一条取，不挤占 200 字符的值列；
- 预算：每日最多 kernel_max_wakes_per_day 次醒来；唤醒间隔由模型给，再夹在
  [kernel_min_wake_minutes, kernel_max_wake_minutes] 内；
- 红线：工具只读与安排研究/扫描，没有任何交易/下单工具，不自动下单。
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stock_agent import industry_scan, kernel_tools
from stock_agent.app_settings import resolve_llm
from stock_agent.config import Settings, get_settings
from stock_agent.database import (
    ActivityFeedback,
    AgentTask,
    AppSetting,
    JobRun,
    Security,
    SessionLocal,
    bind_owner_scope,
)

logger = logging.getLogger(__name__)

STATE_KEY = "agent_kernel_state"
TICK_JOB = "agent_tick"
TASK_JOB = "agent_task"
TASK_KINDS = ("deep_research", "industry_scan")
TASK_KIND_LABELS = {"deep_research": "深度研究", "industry_scan": "行业机会扫描"}
TASK_SOURCE_LABELS = {
    "agent": "智能体",
    "valuation_signal": "估值信号",
    "price_trigger": "到价触发",
}
TASK_STATUS_LABELS = {
    "queued": "排队中",
    "running": "进行中",
    "done": "已完成",
    "failed": "失败",
    "dropped": "已撤销",
}
ACTIVE_STATUSES = ("queued", "running")
QUIET_PREFIX = "本轮无事"
DEFAULT_IDLE_MINUTES = 30
ERROR_BACKOFF_MINUTES = 15
MAX_DETAIL = 1500
MAX_TOOL_CALLS = 16
MAX_TITLE = 200
MAX_REASON = 600
MAX_WAKE_REASON = 40

_wake_lock = threading.Lock()
_task_lock = threading.Lock()
_check_lock = threading.Lock()

SYSTEM_PROMPT = (
    "你是用户 24 小时在线的股票研究智能体内核，不是聊天助手："
    "每次醒来你自己决定要不要做事、做什么，并安排好下一次醒来。\n\n"
    "你可以用的工具：\n"
    "- 查持仓、自选、待处理信号、当前计划与阻碍、搜标的、查个股估值分位、"
    "做行业机会扫描（scan_industries）；\n"
    "- schedule_task：给自己安排一件到点自动执行的事。"
    "kind=deep_research 对某只已建档个股发起深度研究"
    "（传 security_id，或先用 search_securities 确认）；"
    "kind=industry_scan 做一次行业机会扫描（可传 market=A 或 HK）；\n"
    "- finish：结束本轮，用一句中文总结这轮做了什么 / 为什么没事，"
    "并给出下次醒来间隔（分钟）。\n\n"
    "工作方式：\n"
    "1. 先看状态判断有没有值得做的：新信号、计划与阻碍、自选变化、"
    "上次没做完的事、用户「不符合」的反馈。\n"
    "2. 主动：没人提醒时也可以自己安排行业扫描、给值得的票排深度研究；"
    "用户反馈「不符合」的方向不要重复排。\n"
    "3. 不要重复排已在行程里的相同任务；每轮最多安排 3 件事，把唤醒预算花在刀刃上。\n"
    "4. 没事就把 next_wake_minutes 设长（如 120–360）；"
    "正在跟进就设短（如 15–60）。\n"
    "5. 红线：不自动下单、不给买卖指令、不编造数据；"
    "你只做研究、整理、扫描和提醒。每次必须调用 finish 结束。"
)

SCHEDULE_TASK_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "schedule_task",
        "description": (
            "给自己安排一件到点自动执行的事。kind=deep_research 需要已建档个股的 "
            "security_id（或 market + code）；kind=industry_scan 可选 market=A 或 HK。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "kind": {"type": "string", "enum": ["deep_research", "industry_scan"]},
                "reason": {"type": "string"},
                "security_id": {"type": "integer"},
                "market": {"type": "string"},
                "code": {"type": "string"},
                "priority": {"type": "integer"},
                "due_in_minutes": {"type": "integer"},
            },
            "required": ["title", "kind", "reason"],
        },
    },
}

FINISH_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "finish",
        "description": (
            "结束本轮醒来：一句中文总结这轮做了什么 / 为什么没事，"
            "并设置下次醒来间隔（分钟）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "next_wake_minutes": {"type": "integer"},
            },
            "required": ["summary", "next_wake_minutes"],
        },
    },
}

TOOL_SPECS: list[dict[str, Any]] = [
    *kernel_tools.TOOL_SPECS,
    SCHEDULE_TASK_SPEC,
    FINISH_SPEC,
]


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(stamp: datetime | None) -> datetime | None:
    if stamp is None:
        return None
    if stamp.tzinfo is None:
        return stamp.replace(tzinfo=UTC)
    return stamp.astimezone(UTC)


def _iso(stamp: datetime | None) -> str:
    aware = _aware(stamp)
    return aware.isoformat() if aware is not None else ""


def _parse_iso(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return _aware(datetime.fromisoformat(text))
    except ValueError:
        return None


def _coerce_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _fmt_local(stamp: datetime | None, settings: Settings) -> str:
    aware = _aware(stamp)
    if aware is None:
        return ""
    local = aware.astimezone(ZoneInfo(settings.app_timezone))
    return local.strftime("%m-%d %H:%M")


def _loads(text: str | None) -> dict[str, Any]:
    try:
        data = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def payload_json(payload: dict[str, Any]) -> str:
    """任务参数规范化 JSON：落库 / 去重 / 冷却比对都按这一份写法。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


# ---------------------------------------------------------------- 状态


def load_state(db: Session) -> dict[str, Any]:
    base: dict[str, Any] = {"enabled": True, "next_wake_at": "", "wake_reason": ""}
    row = db.get(AppSetting, STATE_KEY)
    if row is None or not row.value:
        return base
    data = _loads(row.value)
    if "enabled" in data:
        base["enabled"] = bool(data.get("enabled", True))
    base["next_wake_at"] = str(data.get("next_wake_at") or "")
    base["wake_reason"] = str(data.get("wake_reason") or "")[:MAX_WAKE_REASON]
    return base


def save_state(db: Session, state: dict[str, Any]) -> None:
    payload = {
        "enabled": bool(state.get("enabled", True)),
        "next_wake_at": str(state.get("next_wake_at") or ""),
        "wake_reason": str(state.get("wake_reason") or "")[:MAX_WAKE_REASON],
    }
    value = json.dumps(payload, ensure_ascii=False)
    row = db.get(AppSetting, STATE_KEY)
    if row is None:
        db.add(AppSetting(key=STATE_KEY, value=value))
    else:
        row.value = value
    db.commit()


def set_enabled(db: Session, enabled: bool) -> bool:
    state = load_state(db)
    state["enabled"] = bool(enabled)
    save_state(db, state)
    return state["enabled"]


def request_wake(db: Session, reason: str = "") -> dict[str, Any]:
    """让内核尽快醒来（用户点「不符合」、手动唤醒等）：把下次醒来时间拨到现在。"""
    state = load_state(db)
    state["next_wake_at"] = _iso(_now())
    state["wake_reason"] = (reason or "").strip()[:MAX_WAKE_REASON]
    save_state(db, state)
    return state


# ---------------------------------------------------------------- 任务账本


def _resolve_security(db: Session, payload: dict[str, Any]) -> Security | None:
    raw_id = payload.get("security_id")
    if raw_id not in (None, ""):
        try:
            return db.get(Security, int(raw_id))
        except (TypeError, ValueError):
            return None
    code = str(payload.get("code") or "").strip()
    market = str(payload.get("market") or "").upper()
    if not code:
        return None
    query = select(Security).where(Security.code == code)
    if market in ("A", "HK"):
        query = query.where(Security.market == market)
    return db.scalars(query.order_by(Security.id)).first()


def _normalize_payload(
    db: Session, kind: str, payload: dict[str, Any] | None
) -> tuple[dict[str, Any], Security | None]:
    raw = payload or {}
    if kind == "deep_research":
        security = _resolve_security(db, raw)
        if security is None:
            raise ValueError(
                "deep_research 任务需要已建档个股的 security_id（或 market + code）；"
                "可先用 search_securities 确认"
            )
        return {"security_id": security.id}, security
    if kind == "industry_scan":
        market = str(raw.get("market") or "A").upper()
        if market not in ("A", "HK"):
            market = "A"
        return {"market": market}, None
    raise ValueError("任务类型只能是 deep_research 或 industry_scan")


def is_b_share(market: str | None, code: str | None, industry: str | None = "") -> bool:
    """A 股市场里的 B 股：行业标记为「B股」或代码段 900（沪 B）/ 200（深 B）。"""
    if (industry or "").strip() == "B股":
        return True
    if (market or "").strip().upper() != "A":
        return False
    clean = (code or "").strip().split(".", 1)[0]
    return clean.startswith("900") or clean.startswith("200")


def create_task(
    db: Session,
    *,
    title: str = "",
    kind: str,
    reason: str = "",
    payload: dict[str, Any] | None = None,
    due_at: datetime | None = None,
    priority: int = 0,
    created_by: str = "agent",
    source: str = "agent",
    fingerprint: str = "",
    settings: Settings | None = None,
) -> AgentTask:
    """往任务账本里加一条；同类型同参数且还在排队/执行中的不重复排。"""
    clean_kind = (kind or "").strip()
    if clean_kind not in TASK_KINDS:
        raise ValueError("任务类型只能是 deep_research 或 industry_scan")
    normalized, security = _normalize_payload(db, clean_kind, payload)
    effective_settings = settings or get_settings()
    if (
        clean_kind == "deep_research"
        and security is not None
        and not effective_settings.enable_b_share_auto_research
        and is_b_share(security.market, security.code, security.industry)
    ):
        raise ValueError(
            f"B 股自动深研已关闭：{security.name}（{security.code}）暂无可用财报/公告源，"
            "不自动排队；需要时请在个股页手动发起研究"
        )
    payload_text = payload_json(normalized)
    duplicate = db.scalars(
        select(AgentTask)
        .where(
            AgentTask.kind == clean_kind,
            AgentTask.status.in_(ACTIVE_STATUSES),
            AgentTask.payload == payload_text,
        )
        .order_by(AgentTask.id)
        .limit(1)
    ).first()
    if duplicate is not None:
        raise ValueError(f"已有相同任务在排队：{duplicate.title}")
    clean_title = (title or "").strip()[:MAX_TITLE]
    if not clean_title:
        if security is not None:
            clean_title = f"深度研究：{security.name}"
        else:
            label = "A 股" if normalized.get("market") == "A" else "港股"
            clean_title = f"行业机会扫描（{label}）"
    row = AgentTask(
        title=clean_title,
        reason=(reason or "").strip()[:MAX_REASON],
        kind=clean_kind,
        payload=payload_text,
        status="queued",
        priority=_coerce_int(priority, 0),
        created_by=(created_by or "agent")[:16],
        source=(source or "agent")[:32],
        fingerprint=(fingerprint or "")[:128],
        due_at=_aware(due_at),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _task_json(row: AgentTask) -> dict[str, Any]:
    return {
        "id": row.id,
        "title": row.title or "",
        "reason": row.reason or "",
        "kind": row.kind,
        "kind_label": TASK_KIND_LABELS.get(row.kind, row.kind),
        "status": row.status,
        "status_label": TASK_STATUS_LABELS.get(row.status, row.status),
        "due_at": _iso(row.due_at),
        "created_at": _iso(row.created_at),
        "started_at": _iso(row.started_at),
        "finished_at": _iso(row.finished_at),
        "result": (row.result or "")[:300],
        "created_by": row.created_by or "",
        "source": row.source or "agent",
        "source_label": TASK_SOURCE_LABELS.get(
            row.source or "agent", row.source or "agent"
        ),
        "attempts": row.attempts or 0,
    }


def _agenda_rows(db: Session, limit: int = 10) -> list[AgentTask]:
    return list(
        db.scalars(
            select(AgentTask)
            .where(AgentTask.status.in_(ACTIVE_STATUSES))
            .order_by(AgentTask.priority.desc(), AgentTask.id)
            .limit(limit)
        ).all()
    )


def _recent_task_rows(db: Session, limit: int = 5) -> list[AgentTask]:
    return list(
        db.scalars(
            select(AgentTask)
            .where(AgentTask.status.in_(("done", "failed", "dropped")))
            .order_by(AgentTask.finished_at.desc(), AgentTask.id.desc())
            .limit(limit)
        ).all()
    )


def _next_due(db: Session, now: datetime) -> AgentTask | None:
    return db.scalars(
        select(AgentTask)
        .where(
            AgentTask.status == "queued",
            (AgentTask.due_at.is_(None)) | (AgentTask.due_at <= now),
        )
        .order_by(AgentTask.priority.desc(), AgentTask.due_at.asc(), AgentTask.id.asc())
        .limit(1)
    ).first()


def _wakes_today(db: Session, settings: Settings, now: datetime) -> int:
    tz = ZoneInfo(settings.app_timezone)
    local = now.astimezone(tz)
    day_start = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
    count = db.scalar(
        select(func.count())
        .select_from(JobRun)
        .where(JobRun.job_name == TICK_JOB, JobRun.started_at >= day_start)
    )
    return int(count or 0)


def _next_local_midnight_plus(settings: Settings, now: datetime, minutes: int = 1) -> datetime:
    tz = ZoneInfo(settings.app_timezone)
    local = now.astimezone(tz)
    tomorrow = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return (tomorrow + timedelta(minutes=minutes)).astimezone(UTC)


def recover_interrupted(reason: str = "服务重启，任务中断") -> int:
    """启动时把残留的 running 任务收尾，避免永远挂在进行中。"""
    db = bind_owner_scope(SessionLocal())
    try:
        rows = list(db.scalars(select(AgentTask).where(AgentTask.status == "running")).all())
        now = _now()
        for row in rows:
            row.status = "failed"
            row.result = reason
            row.finished_at = now
            row.updated_at = now
        if rows:
            db.commit()
        return len(rows)
    except Exception:  # noqa: BLE001 - 清理失败不能挡服务启动
        db.rollback()
        logger.warning("清理中断的自主任务失败", exc_info=True)
        return 0
    finally:
        db.close()


# ---------------------------------------------------------------- 概况（活动页）


def overview(db: Session, settings: Settings | None = None) -> dict[str, Any]:
    """自主运行概况：状态、开关、下次 / 上次醒来、今日唤醒次数与行程。"""
    settings = settings or get_settings()
    now = _now()
    state = load_state(db)
    last_run = db.scalars(
        select(JobRun)
        .where(JobRun.job_name == TICK_JOB)
        .order_by(JobRun.started_at.desc(), JobRun.id.desc())
        .limit(1)
    ).first()
    enabled = bool(state.get("enabled", True))
    if not enabled:
        status, label = "paused", "已暂停"
    elif last_run is not None and last_run.status == "running":
        status, label = "running", "运行中"
    elif last_run is not None and last_run.status == "failed":
        if "未配置模型密钥" in (last_run.detail or ""):
            status, label = "no_key", "未配置模型"
        else:
            status, label = "failed", "最近失败"
    else:
        status, label = "ok", "常驻中"
    return {
        "enabled": enabled,
        "status": status,
        "status_label": label,
        "next_wake_at": state.get("next_wake_at") or "",
        "wake_reason": state.get("wake_reason") or "",
        "last_wake_at": _iso(last_run.started_at) if last_run is not None else "",
        "last_summary": ((last_run.detail or "")[:300]) if last_run is not None else "",
        "last_status": last_run.status if last_run is not None else "",
        "today_wakes": _wakes_today(db, settings, now),
        "max_wakes_per_day": settings.kernel_max_wakes_per_day,
        "tasks": [_task_json(row) for row in _agenda_rows(db)],
        "recent_tasks": [_task_json(row) for row in _recent_task_rows(db)],
    }


# ---------------------------------------------------------------- 给模型的状态摘要


def _recent_feedback(db: Session, limit: int = 8) -> list[dict[str, str]]:
    since = _now() - timedelta(days=14)
    rows = db.execute(
        select(
            ActivityFeedback.verdict,
            ActivityFeedback.note,
            JobRun.job_name,
            JobRun.detail,
        )
        .join(JobRun, ActivityFeedback.run_id == JobRun.id)
        .where(ActivityFeedback.updated_at >= since)
        .order_by(ActivityFeedback.updated_at.desc(), ActivityFeedback.run_id.desc())
        .limit(limit)
    ).all()
    out: list[dict[str, str]] = []
    for verdict, note, job_name, detail in rows:
        first = (detail or "").strip().splitlines()[0].strip() if detail else ""
        out.append(
            {
                "表态": "符合预期" if verdict == "fit" else "不符合",
                "备注": (note or "")[:200],
                "活动": (first or job_name or "")[:80],
            }
        )
    return out


def build_state_payload(db: Session, settings: Settings, now: datetime) -> dict[str, Any]:
    tz = ZoneInfo(settings.app_timezone)
    local = now.astimezone(tz)
    weekdays = "一二三四五六日"
    holdings = kernel_tools.call(db, "list_holdings", {}).get("items", [])
    watch = kernel_tools.call(db, "list_watchlist", {}).get("items", [])
    if not settings.enable_b_share_auto_research:
        # 关闭期间别让模型在状态里看到 B 股又去安排自动深研
        watch = [
            item
            for item in watch
            if not is_b_share(item.get("market"), item.get("code"), item.get("industry"))
        ]
    pending = kernel_tools.call(db, "list_signals", {"limit": 5}).get("items", [])
    plan_data = kernel_tools.call(db, "list_plans", {}, settings)
    agenda = [
        {
            "id": row.id,
            "title": row.title,
            "kind": TASK_KIND_LABELS.get(row.kind, row.kind),
            "status": TASK_STATUS_LABELS.get(row.status, row.status),
            "due_at": _fmt_local(row.due_at, settings),
        }
        for row in _agenda_rows(db, limit=8)
    ]
    recent = [
        {
            "title": row.title,
            "kind": TASK_KIND_LABELS.get(row.kind, row.kind),
            "status": TASK_STATUS_LABELS.get(row.status, row.status),
            "result": (row.result or "")[:160],
        }
        for row in _recent_task_rows(db, limit=5)
    ]
    payload = {
        "当前时间": f"{local:%Y-%m-%d %H:%M} 周{weekdays[local.weekday()]}",
        "今日已醒来": _wakes_today(db, settings, now),
        "每日唤醒上限": settings.kernel_max_wakes_per_day,
        "当前行程": agenda,
        "最近执行": recent,
        "最近用户反馈": _recent_feedback(db),
        "持仓": [f"{item.get('name')} {item.get('code')}" for item in holdings[:10]],
        "自选": [
            f"{item.get('name')} {item.get('code')}"
            + (f"（{(item.get('thesis') or '')[:30]}）" if item.get("thesis") else "")
            for item in watch[:15]
        ],
        "待处理信号": [
            {"name": item.get("name"), "code": item.get("code"), "title": item.get("title")}
            for item in pending[:5]
        ],
        "当前计划": [row.get("title") for row in plan_data.get("plans", [])[:6]],
        "未处理阻碍": [row.get("title") for row in plan_data.get("blockers", [])[:6]],
    }
    if not settings.enable_b_share_auto_research:
        payload["自动深研限制"] = (
            "B 股暂无可用财报/公告源，自动深研已关闭；不要为 B 股排 deep_research 任务"
        )
    return payload


# ---------------------------------------------------------------- 工具循环


def _parse_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(str(raw or "{}"))
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _tool_schedule_task(
    db: Session,
    args: dict[str, Any],
    ctx: dict[str, Any],
    settings: Settings,
) -> dict[str, Any]:
    if len(ctx["created"]) >= settings.kernel_max_tasks_per_tick:
        return {"error": f"本轮最多安排 {settings.kernel_max_tasks_per_tick} 件事"}
    active = db.scalar(
        select(func.count())
        .select_from(AgentTask)
        .where(AgentTask.status.in_(ACTIVE_STATUSES))
    )
    if int(active or 0) >= settings.kernel_max_queued_tasks:
        return {"error": "任务账本已满，先把已有任务做完"}
    kind = str(args.get("kind") or "").strip()
    if kind not in TASK_KINDS:
        return {"error": "kind 只能是 deep_research 或 industry_scan"}
    payload: dict[str, Any] = {}
    if kind == "deep_research":
        if args.get("security_id") not in (None, ""):
            payload["security_id"] = args.get("security_id")
        if args.get("market"):
            payload["market"] = str(args.get("market"))
        if args.get("code"):
            payload["code"] = str(args.get("code"))
    elif args.get("market"):
        payload["market"] = str(args.get("market"))
    try:
        delay = _coerce_int(args.get("due_in_minutes"), 0)
        delay = max(0, min(7 * 24 * 60, delay))
        task = create_task(
            db,
            title=str(args.get("title") or ""),
            kind=kind,
            reason=str(args.get("reason") or ""),
            payload=payload,
            due_at=_now() + timedelta(minutes=delay) if delay else _now(),
            priority=_coerce_int(args.get("priority"), 0),
            created_by="agent",
            settings=settings,
        )
    except ValueError as exc:
        return {"error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - 安排失败交回模型
        db.rollback()
        return {"error": f"安排失败：{type(exc).__name__}: {exc}"[:300]}
    ctx["created"].append({"id": task.id, "title": task.title, "kind": kind})
    return {
        "ok": True,
        "task_id": task.id,
        "title": task.title,
        "kind": kind,
        "kind_label": TASK_KIND_LABELS.get(kind, kind),
        "due_at": _iso(task.due_at),
    }


def _execute_tool(
    db: Session,
    name: str,
    args: dict[str, Any],
    ctx: dict[str, Any],
    settings: Settings,
) -> dict[str, Any]:
    if name == "schedule_task":
        return _tool_schedule_task(db, args, ctx, settings)
    result = kernel_tools.call(db, name, args, settings)
    if name == "scan_industries" and not result.get("error"):
        ctx["inspected"] = True
    return result


def _run_tool_loop(
    db: Session,
    client: Any,
    messages: list[dict[str, Any]],
    ctx: dict[str, Any],
    settings: Settings,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "summary": "",
        "next_wake_minutes": settings.kernel_idle_minutes,
        "finished": False,
    }
    for _ in range(settings.kernel_max_tool_rounds):
        message = client.tool_turn(messages, TOOL_SPECS)
        tool_calls = list(getattr(message, "tool_calls", None) or [])
        content = getattr(message, "content", None) or ""
        if not tool_calls:
            result["summary"] = str(content).strip()[:400] or "模型没有安排新任务"
            result["finished"] = True
            return result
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
            name = str(tc.function.name)
            args = _parse_args(tc.function.arguments)
            ctx["tool_calls"] += 1
            if name == "finish":
                summary = str(args.get("summary") or "").strip()
                result["summary"] = summary[:400] or "本轮结束"
                result["next_wake_minutes"] = _coerce_int(
                    args.get("next_wake_minutes"), settings.kernel_idle_minutes
                )
                result["finished"] = True
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": json.dumps({"ok": True}, ensure_ascii=False),
                    }
                )
                return result
            output = _execute_tool(db, name, args, ctx, settings)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps(output, ensure_ascii=False)[:4000],
                }
            )
            if ctx["tool_calls"] >= MAX_TOOL_CALLS:
                result["summary"] = result["summary"] or "工具调用达到上限，本轮到此为止"
                result["finished"] = True
                return result
    result["summary"] = result["summary"] or "达到最大轮次，本轮到此为止"
    result["finished"] = True
    return result


def _clamp_wake_minutes(value: int, settings: Settings) -> int:
    return max(
        settings.kernel_min_wake_minutes,
        min(settings.kernel_max_wake_minutes, int(value)),
    )


def _compose_detail(
    ctx: dict[str, Any], result: dict[str, Any], next_at: datetime, settings: Settings
) -> str:
    summary = str(result.get("summary") or "").strip()
    titles = [item["title"] for item in ctx["created"]]
    if titles:
        head = f"安排 {len(titles)} 件事：" + "、".join(titles)
        text = f"{head}。{summary}" if summary else head
    elif ctx.get("inspected"):
        text = f"行业机会扫描完成。{summary}" if summary else "行业机会扫描完成"
    else:
        text = f"{QUIET_PREFIX}：{summary}" if summary else QUIET_PREFIX
    suffix = f"（下次醒来 {_fmt_local(next_at, settings)}）"
    return f"{text}{suffix}"[:MAX_DETAIL]


# ---------------------------------------------------------------- 醒来与检查


def wake(
    settings: Settings | None = None,
    *,
    now: datetime | None = None,
    client: Any | None = None,
) -> dict[str, Any]:
    """醒来一轮：调模型（原生工具调用）→ 记 job_runs(agent_tick) → 设下次醒来。"""
    settings = settings or get_settings()
    current = _aware(now) or _now()
    if not _wake_lock.acquire(blocking=False):
        return {"skipped": "busy"}
    created: list[dict[str, Any]] = []
    inspected = False
    try:
        db = bind_owner_scope(SessionLocal())
        try:
            run = JobRun(job_name=TICK_JOB, status="running")
            db.add(run)
            db.commit()
            run_id = run.id
            active_client = client
            resolved = resolve_llm(db, "background", settings)
            payload = build_state_payload(db, settings, current)
        finally:
            db.close()

        status = "success"
        detail = ""
        result: dict[str, Any] = {}
        next_minutes = settings.kernel_idle_minutes
        try:
            if not resolved.configured and active_client is None:
                raise RuntimeError("未配置模型密钥")
            if active_client is None:
                from stock_agent.agent import ArkResearchClient

                active_client = ArkResearchClient(
                    settings,
                    model=resolved.model,
                    effort=resolved.effort,
                    llm=resolved,
                )
            messages: list[dict[str, Any]] = [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
            ]
            ctx: dict[str, Any] = {"created": [], "tool_calls": 0, "inspected": False}
            tool_db = bind_owner_scope(SessionLocal())
            try:
                result = _run_tool_loop(tool_db, active_client, messages, ctx, settings)
            finally:
                tool_db.close()
            created = ctx["created"]
            inspected = bool(ctx["inspected"])
            next_minutes = _clamp_wake_minutes(
                _coerce_int(result.get("next_wake_minutes"), settings.kernel_idle_minutes),
                settings,
            )
        except Exception as exc:  # noqa: BLE001 - 醒来失败要记录并退避，不能抛死调度
            status = "failed"
            detail = (str(exc) or type(exc).__name__)[:500]
            next_minutes = ERROR_BACKOFF_MINUTES
            logger.warning("智能体内核醒来失败：%s", exc)

        next_at = current + timedelta(minutes=next_minutes)
        if status == "success":
            detail = _compose_detail(
                {"created": created, "inspected": inspected}, result, next_at, settings
            )
        db = bind_owner_scope(SessionLocal())
        try:
            row = db.get(JobRun, run_id)
            if row is not None:
                row.status = status
                row.detail = detail or ("已完成" if status == "success" else "失败")
                row.finished_at = _now()
            state = load_state(db)
            state["next_wake_at"] = _iso(next_at)
            state["wake_reason"] = ""
            save_state(db, state)
            db.commit()
        except Exception:  # noqa: BLE001 - 记录失败不掩盖本轮结果
            db.rollback()
            logger.exception("记录内核醒来结果失败")
        finally:
            db.close()
        return {
            "ok": status == "success",
            "run_id": run_id,
            "status": status,
            "detail": detail,
            "next_wake_at": _iso(next_at),
            "scheduled": [item["title"] for item in created],
        }
    finally:
        _wake_lock.release()


def execute_task(settings: Settings | None = None, task_id: int | None = None) -> dict[str, Any]:
    """执行一条自主任务（同步）：deep_research 调现有深研；industry_scan 跑行业聚合。"""
    settings = settings or get_settings()
    now = _now()
    db = bind_owner_scope(SessionLocal())
    try:
        task = db.get(AgentTask, task_id) if task_id is not None else None
        if task is None or task.status not in ("queued", "running"):
            return {"ok": False, "error": "任务不存在或已完成"}
        task.status = "running"
        if task.started_at is None:
            task.started_at = now
        task.attempts = (task.attempts or 0) + 1
        task.updated_at = now
        run = JobRun(job_name=TASK_JOB, status="running", detail=f"执行中：{task.title}"[:500])
        db.add(run)
        db.commit()
        run_id = run.id
        kind = task.kind
        payload = _loads(task.payload)
        started_at = _aware(task.started_at) or now
    finally:
        db.close()

    status = "success"
    detail = ""
    try:
        if kind == "industry_scan":
            work = bind_owner_scope(SessionLocal())
            try:
                scanned = industry_scan.scan(work, market=str(payload.get("market") or "A"))
            finally:
                work.close()
            detail = industry_scan.describe(scanned)
        elif kind == "deep_research":
            security_id = _coerce_int(payload.get("security_id"), 0)
            if security_id <= 0:
                raise ValueError("deep_research 任务缺少 security_id")
            name = f"个股 #{security_id}"
            security = None
            check = bind_owner_scope(SessionLocal())
            try:
                security = check.get(Security, security_id)
                if security is not None:
                    name = security.name
            finally:
                check.close()
            if (
                security is not None
                and not settings.enable_b_share_auto_research
                and is_b_share(security.market, security.code, security.industry)
            ):
                status = "failed"
                detail = f"自主研究：{name} 已跳过——B 股自动深研已关闭"
            else:
                from stock_agent.services import run_research_job

                run_research_job(settings, security_id)
                research_run = None
                check = bind_owner_scope(SessionLocal())
                try:
                    research_run = check.scalars(
                        select(JobRun)
                        .where(
                            JobRun.job_name == f"deep_research:{security_id}",
                            JobRun.started_at >= started_at,
                        )
                        .order_by(JobRun.id.desc())
                        .limit(1)
                    ).first()
                    research_status = research_run.status if research_run is not None else ""
                    research_detail = (
                        (research_run.detail or "") if research_run is not None else ""
                    )
                finally:
                    check.close()
                if research_status == "success":
                    detail = f"自主研究：{name} 已完成——{research_detail or '研报已生成'}"
                elif research_run is not None:
                    status = "failed"
                    detail = f"自主研究：{name} 失败——{research_detail or research_status}"
                else:
                    status = "failed"
                    detail = f"自主研究：{name} 未留下研究记录"
        else:
            raise ValueError(f"未知任务类型：{kind}")
    except Exception as exc:  # noqa: BLE001 - 任务失败写回账本，不抛死执行器
        status = "failed"
        detail = f"自主任务失败：{(str(exc) or type(exc).__name__)[:400]}"
        logger.warning("自主任务 %s 失败：%s", task_id, exc)

    detail = detail[:MAX_DETAIL]
    db2 = bind_owner_scope(SessionLocal())
    try:
        row = db2.get(AgentTask, task_id)
        run_row = db2.get(JobRun, run_id)
        finished = _now()
        if row is not None:
            row.status = "done" if status == "success" else "failed"
            row.result = detail[:1000]
            row.finished_at = finished
            row.updated_at = finished
            row.run_id = run_id
        if run_row is not None:
            run_row.status = status
            run_row.detail = detail or ("已执行" if status == "success" else "失败")
            run_row.finished_at = finished
        db2.commit()
    except Exception:  # noqa: BLE001
        db2.rollback()
        logger.exception("写回自主任务结果失败")
    finally:
        db2.close()
    return {"ok": status == "success", "status": status, "detail": detail}


def _start_due_task(settings: Settings) -> bool:
    """启动一条到点任务（后台线程）；已经有任务在执行时返回 False。"""
    if not _task_lock.acquire(blocking=False):
        return False
    task_id: int | None = None
    try:
        db = bind_owner_scope(SessionLocal())
        try:
            task = _next_due(db, _now())
            task_id = task.id if task is not None else None
        finally:
            db.close()
        if task_id is None:
            _task_lock.release()
            return False
        thread = threading.Thread(
            target=_run_task_thread,
            args=(settings, task_id),
            daemon=True,
            name=f"agent-task-{task_id}",
        )
        thread.start()
        return True
    except Exception:
        _task_lock.release()
        raise


def _run_task_thread(settings: Settings, task_id: int) -> None:
    try:
        execute_task(settings, task_id)
    finally:
        _task_lock.release()


def _push_wake_after_budget(db: Session, settings: Settings, now: datetime) -> None:
    state = load_state(db)
    state["next_wake_at"] = _iso(_next_local_midnight_plus(settings, now))
    state["wake_reason"] = "今日唤醒预算已用完"
    save_state(db, state)


def _route_events(settings: Settings, now: datetime) -> None:
    """确定性触发路由：扫事件命中规则就建任务；失败只记日志，不拦任务和醒来。"""
    try:
        from stock_agent import task_router

        summary = task_router.scan(settings, now=now)
        if summary.get("created"):
            logger.info(
                "触发路由新建任务 %s 条（duplicate=%s cooldown=%s deferred=%s）",
                summary["created"],
                summary.get("duplicate"),
                summary.get("cooldown"),
                summary.get("deferred"),
            )
    except Exception:  # noqa: BLE001 - 路由异常不能拖垮内核检查
        logger.exception("触发路由扫描失败")


def check(settings: Settings | None = None) -> dict[str, Any]:
    """调度器每分钟调用：先跑触发路由，再到点任务先跑（后台线程），否则到点才醒来调模型。"""
    settings = settings or get_settings()
    if not settings.enable_kernel:
        return {"skipped": "disabled"}
    if not _check_lock.acquire(blocking=False):
        return {"skipped": "busy"}
    try:
        db = bind_owner_scope(SessionLocal())
        try:
            state = load_state(db)
            if not state.get("enabled", True):
                return {"skipped": "paused"}
            now = _now()
        finally:
            db.close()
        _route_events(settings, now)
        db = bind_owner_scope(SessionLocal())
        try:
            due = _next_due(db, now)
            due_id = due.id if due is not None else None
        finally:
            db.close()
        if due_id is not None:
            started = _start_due_task(settings)
            return {"started_task": started, "task_id": due_id if started else None}

        db = bind_owner_scope(SessionLocal())
        try:
            state = load_state(db)
            now = _now()
            next_wake = _parse_iso(state.get("next_wake_at"))
            if next_wake is not None and now < next_wake:
                return {"skipped": "sleeping"}
            if _wakes_today(db, settings, now) >= settings.kernel_max_wakes_per_day:
                _push_wake_after_budget(db, settings, now)
                return {"skipped": "budget"}
        finally:
            db.close()
        result = wake(settings)
        return {"woke": True, "result": result}
    finally:
        _check_lock.release()
