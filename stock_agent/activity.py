"""智能体活动：把 job_runs 里智能体相关轮次与产出串成可读的活动页数据。

- 只读聚合：job_runs 白名单（记忆整理 / 计划与阻碍 / 今日推荐 / 判断复核 /
  估值信号扫描 / 深度研究），排除通知派发、到价轮询等基础设施任务；
- 有产出的轮次按运行时间窗关联 today_items / agent_plans / agent_blockers /
  memory_revisions，静默跳过默认折叠进摘要；
- 「符合预期 / 不符合」写 activity_feedback（每个 run 至多一条，可覆盖）；
- 手动刷新（刷新计划 / 刷新推荐 / 立即整理记忆）走 record_manual_run 补记
  job_runs，detail 以「手动触发：」开头，不改 job_runs 表结构。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, not_, or_, select
from sqlalchemy.orm import Session

from stock_agent import kernel
from stock_agent.database import (
    ActivityFeedback,
    AgentBlocker,
    AgentPlan,
    JobRun,
    MemoryRevision,
    Security,
    TodayItem,
)

logger = logging.getLogger(__name__)

DEFAULT_DAYS = 7
MAX_DAYS = 30
MAX_ITEMS = 300
MAX_OUTPUTS = 20
MAX_NOTE = 200
MANUAL_PREFIX = "手动触发："
RESEARCH_PREFIX = "deep_research:"
VERDICTS = ("fit", "unfit")
QUIET_MARKERS = ("跳过", "无需修改", "没有变化", "本轮无事")

# 与 scheduler.py 的 cron 对齐：period 与「该跑没跑」阈值（分钟）
SCHEDULED_KINDS: tuple[dict[str, Any], ...] = (
    {
        "key": "agent_plan",
        "label": "计划与阻碍",
        "cadence": "每半小时 · :10 / :40",
        "overdue_minutes": 90,
    },
    {
        "key": "today_feed",
        "label": "今日推荐",
        "cadence": "每半小时 · :20 / :50",
        "overdue_minutes": 90,
    },
    {
        "key": "memory_maintenance",
        "label": "记忆整理",
        "cadence": "每半小时 · :05 / :35",
        "overdue_minutes": 90,
    },
    {
        "key": "thesis_review",
        "label": "判断复核",
        "cadence": "每天 18:40",
        "overdue_minutes": 1560,
    },
    {
        "key": "signal_scan",
        "label": "估值信号扫描",
        "cadence": "每天 19:05",
        "overdue_minutes": 1560,
    },
)
SCHEDULED_KEYS = tuple(kind["key"] for kind in SCHEDULED_KINDS)
KIND_LABELS: dict[str, str] = {kind["key"]: kind["label"] for kind in SCHEDULED_KINDS}
KIND_LABELS["deep_research"] = "深度研究"
KERNEL_KINDS = (kernel.TICK_JOB, kernel.TASK_JOB)
KIND_LABELS[kernel.TICK_JOB] = "自主醒来"
KIND_LABELS[kernel.TASK_JOB] = "自主任务"
OUTPUT_KINDS = frozenset({"agent_plan", "today_feed", "memory_maintenance", "deep_research"})


def _aware(stamp: datetime | None) -> datetime | None:
    if stamp is None:
        return None
    if stamp.tzinfo is None:
        return stamp.replace(tzinfo=UTC)
    return stamp.astimezone(UTC)


def _iso(stamp: datetime | None) -> str:
    aware = _aware(stamp)
    return aware.isoformat() if aware is not None else ""


def _is_agent_job(job_name: str) -> bool:
    return (
        job_name in SCHEDULED_KEYS
        or job_name.startswith(RESEARCH_PREFIX)
        or job_name in KERNEL_KINDS
    )


def _kind_of(job_name: str) -> str:
    return "deep_research" if job_name.startswith(RESEARCH_PREFIX) else job_name


def _research_security_id(job_name: str) -> int | None:
    if not job_name.startswith(RESEARCH_PREFIX):
        return None
    try:
        return int(job_name[len(RESEARCH_PREFIX) :])
    except ValueError:
        return None


THESIS_ZERO_PREFIX = (
    "到期 0 条，到价 0 条，新证据待复核 0 条，AI 判成立 0 条、推翻 0 条，证据不足 0 条。"
)


def _is_quiet(detail: str | None) -> bool:
    text = detail or ""
    if any(marker in text for marker in QUIET_MARKERS):
        return True
    # 判断复核 / 信号扫描的定时 detail 是数字摘要：全零且没新增待办、没调用失败就是空跑
    if text.startswith(THESIS_ZERO_PREFIX) and "新增待办提醒" not in text and "另有" not in text:
        return True
    return text.startswith("算出 ") and "写入 0 条，飞书发出 0 条" in text and "\n" not in text


def _quiet_expr() -> Any:
    detail = func.coalesce(JobRun.detail, "")
    clauses = [detail.like(f"%{marker}%") for marker in QUIET_MARKERS]
    clauses.append(
        and_(
            detail.like(f"{THESIS_ZERO_PREFIX}%"),
            detail.notlike("%新增待办提醒%"),
            detail.notlike("%另有%"),
        )
    )
    clauses.append(
        and_(
            detail.like("算出 %"),
            detail.like("%写入 0 条，飞书发出 0 条%"),
            detail.notlike("%\n%"),
        )
    )
    return or_(*clauses)


def _agent_filter() -> Any:
    return or_(
        JobRun.job_name.in_(SCHEDULED_KEYS),
        JobRun.job_name.like(f"{RESEARCH_PREFIX}%"),
        JobRun.job_name.in_(KERNEL_KINDS),
    )


def _outcome(run: JobRun) -> str:
    if run.status == "running":
        return "running"
    if run.status == "failed":
        return "failed"
    if run.status == "cancelled":
        return "cancelled"
    if _is_quiet(run.detail):
        return "quiet"
    return "active"


def _trigger(run: JobRun) -> str:
    return "manual" if (run.detail or "").startswith(MANUAL_PREFIX) else "scheduled"


def _strip_manual(detail: str | None) -> str:
    text = detail or ""
    if text.startswith(MANUAL_PREFIX):
        return text[len(MANUAL_PREFIX) :].lstrip()
    return text


def _title_of(run: JobRun) -> str:
    kind = _kind_of(run.job_name)
    text = _strip_manual(run.detail).strip()
    if not text:
        return KIND_LABELS.get(kind, kind)
    first_line = text.splitlines()[0].strip()
    first = first_line.split("。", 1)[0].strip() or first_line
    if len(first) > 72:
        first = first[:71].rstrip() + "…"
    return first


def _time_bounds(run: JobRun) -> tuple[datetime, datetime] | None:
    start = _aware(run.started_at)
    if start is None:
        return None
    end = _aware(run.finished_at) or datetime.now(UTC)
    return start - timedelta(seconds=2), end + timedelta(seconds=2)


def _in_window(column: Any, low: datetime, high: datetime) -> Any:
    return and_(column >= low, column <= high)


def _output_item(
    kind: str,
    row_id: int,
    label: str,
    title: str,
    href: str,
    *,
    security_id: int | None = None,
    status: str = "",
) -> dict[str, Any]:
    return {
        "type": kind,
        "label": label,
        "id": row_id,
        "title": title,
        "href": href,
        "security_id": security_id,
        "status": status,
    }


def _deep_research_output(db: Session, run: JobRun) -> list[dict[str, Any]]:
    security_id = _research_security_id(run.job_name)
    if security_id is None:
        return []
    security = db.get(Security, security_id)
    title = security.name if security is not None else f"个股 #{security_id}"
    return [
        _output_item(
            "research",
            security_id,
            "研究报告",
            title,
            f"/security/{security_id}",
            security_id=security_id,
        )
    ]


def _plan_outputs(db: Session, low: datetime, high: datetime) -> list[dict[str, Any]]:
    outputs: list[dict[str, Any]] = []
    plans = db.scalars(
        select(AgentPlan)
        .where(
            or_(
                _in_window(AgentPlan.created_at, low, high),
                _in_window(AgentPlan.updated_at, low, high),
            )
        )
        .order_by(AgentPlan.id)
    ).all()
    for plan in plans:
        href = f"/security/{plan.security_id}" if plan.security_id else "/"
        outputs.append(
            _output_item(
                "plan",
                plan.id,
                "计划",
                plan.title or "当前计划",
                href,
                security_id=plan.security_id,
                status=plan.status or "",
            )
        )
    blockers = db.scalars(
        select(AgentBlocker)
        .where(
            or_(
                _in_window(AgentBlocker.created_at, low, high),
                _in_window(AgentBlocker.updated_at, low, high),
            )
        )
        .order_by(AgentBlocker.id)
    ).all()
    for blocker in blockers:
        outputs.append(
            _output_item(
                "blocker",
                blocker.id,
                "阻碍",
                blocker.title or "待处理阻碍",
                "/",
                security_id=blocker.security_id,
                status=blocker.status or "",
            )
        )
    return outputs


def _today_feed_outputs(db: Session, low: datetime, high: datetime) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(TodayItem)
        .where(
            or_(
                _in_window(TodayItem.created_at, low, high),
                _in_window(TodayItem.updated_at, low, high),
            )
        )
        .order_by(TodayItem.priority.desc(), TodayItem.id)
    ).all()
    return [
        _output_item(
            "today_item",
            row.id,
            "今日推荐",
            row.title or "今日推荐",
            "/",
            security_id=row.security_id,
            status=row.status or "",
        )
        for row in rows
    ]


def _memory_outputs(db: Session, low: datetime, high: datetime) -> list[dict[str, Any]]:
    revisions = db.scalars(
        select(MemoryRevision)
        .where(
            _in_window(MemoryRevision.created_at, low, high),
            MemoryRevision.source == "auto",
        )
        .order_by(MemoryRevision.id)
    ).all()
    return [
        _output_item("memory", rev.id, "记忆版本", rev.summary or "自动整理", "/settings")
        for rev in revisions
    ]


def _outputs_for(db: Session, run: JobRun) -> list[dict[str, Any]]:
    kind = _kind_of(run.job_name)
    if kind not in OUTPUT_KINDS:
        return []
    if kind == "deep_research":
        return _deep_research_output(db, run)
    bounds = _time_bounds(run)
    if bounds is None:
        return []
    low, high = bounds
    if kind == "agent_plan":
        return _plan_outputs(db, low, high)
    if kind == "today_feed":
        return _today_feed_outputs(db, low, high)
    return _memory_outputs(db, low, high)


def _feedback_json(row: ActivityFeedback) -> dict[str, Any]:
    return {
        "verdict": row.verdict or "fit",
        "note": row.note or "",
        "updated_at": _iso(row.updated_at),
    }


def _item_json(
    db: Session, run: JobRun, outcome: str, feedback: ActivityFeedback | None
) -> dict[str, Any]:
    outputs = _outputs_for(db, run) if outcome == "active" else []
    start = _aware(run.started_at)
    end = _aware(run.finished_at)
    duration_ms = None
    if start is not None and end is not None and end >= start:
        duration_ms = int((end - start).total_seconds() * 1000)
    return {
        "id": run.id,
        "kind": _kind_of(run.job_name),
        "kind_label": KIND_LABELS.get(_kind_of(run.job_name), run.job_name),
        "job_name": run.job_name,
        "status": run.status,
        "outcome": outcome,
        "trigger": _trigger(run),
        "title": _title_of(run),
        "detail": run.detail or "",
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
        "duration_ms": duration_ms,
        "security_id": _research_security_id(run.job_name),
        "outputs": outputs[:MAX_OUTPUTS],
        "output_count": len(outputs),
        "feedback": _feedback_json(feedback) if feedback is not None else None,
    }


def _latest(db: Session, conditions: list[Any]) -> JobRun | None:
    return db.scalars(
        select(JobRun)
        .where(*conditions)
        .order_by(JobRun.started_at.desc(), JobRun.id.desc())
        .limit(1)
    ).first()


def _agent_status(
    kind: dict[str, Any], last: JobRun | None, now: datetime
) -> tuple[str, str]:
    if last is None:
        return "never", "还没跑过"
    if last.status == "running":
        return "running", "运行中"
    if last.status == "failed":
        return "failed", "最近失败"
    if "未配置模型密钥" in (last.detail or ""):
        return "no_key", "未配置模型"
    overdue = kind.get("overdue_minutes")
    started = _aware(last.started_at)
    if overdue and started is not None and (now - started).total_seconds() > overdue * 60:
        return "stale", "该跑没跑"
    return "ok", "正常"


def _manual_run_expr() -> Any:
    return func.coalesce(JobRun.detail, "").like(f"{MANUAL_PREFIX}%")


def _scheduled_last(db: Session, key: str) -> JobRun | None:
    """节奏摘要看定时轮次：手动刷新只进时间线，不覆盖定时健康状态。"""
    scheduled = _latest(db, [JobRun.job_name == key, not_(_manual_run_expr())])
    if scheduled is not None:
        return scheduled
    return _latest(db, [JobRun.job_name == key])


def _scheduled_agent_row(
    db: Session,
    kind: dict[str, Any],
    window_runs: list[JobRun],
    outcomes: dict[int, str],
    now: datetime,
) -> dict[str, Any]:
    key = kind["key"]
    last = _scheduled_last(db, key)
    last_success = _latest(db, [JobRun.job_name == key, JobRun.status == "success"])
    last_active = _latest(
        db,
        [JobRun.job_name == key, JobRun.status == "success", not_(_quiet_expr())],
    )
    recent = [run for run in window_runs if run.job_name == key]
    recent_outcomes = [outcomes[run.id] for run in recent]
    status, label = _agent_status(kind, last, now)
    return {
        "key": key,
        "label": kind["label"],
        "cadence": kind["cadence"],
        "status": status,
        "status_label": label,
        "last_run_at": _iso(last.started_at) if last is not None else "",
        "last_status": last.status if last is not None else "",
        "last_success_at": _iso(last_success.started_at) if last_success is not None else "",
        "last_active_at": _iso(last_active.started_at) if last_active is not None else "",
        "last_detail": ((last.detail or "")[:300]) if last is not None else "",
        "recent_total": len(recent),
        "recent_active": recent_outcomes.count("active"),
        "recent_quiet": recent_outcomes.count("quiet"),
        "recent_failed": recent_outcomes.count("failed"),
    }


def _research_agent_row(
    db: Session, window_runs: list[JobRun], outcomes: dict[int, str]
) -> dict[str, Any]:
    last = _latest(db, [JobRun.job_name.like(f"{RESEARCH_PREFIX}%")])
    recent = [run for run in window_runs if run.job_name.startswith(RESEARCH_PREFIX)]
    recent_outcomes = [outcomes[run.id] for run in recent]
    if last is None:
        status, label = "never", "还没跑过"
    elif last.status == "running":
        status, label = "running", "运行中"
    elif last.status == "failed":
        status, label = "failed", "最近失败"
    else:
        status, label = "ok", "按需运行"
    active = [run for run in recent if outcomes[run.id] == "active"]
    success = last is not None and last.status == "success"
    return {
        "key": "deep_research",
        "label": "深度研究",
        "cadence": "按需触发 · 个股页发起研究",
        "status": status,
        "status_label": label,
        "last_run_at": _iso(last.started_at) if last is not None else "",
        "last_status": last.status if last is not None else "",
        "last_success_at": _iso(last.started_at) if success and last is not None else "",
        "last_active_at": _iso(active[0].started_at) if active else "",
        "last_detail": ((last.detail or "")[:300]) if last is not None else "",
        "recent_total": len(recent),
        "recent_active": recent_outcomes.count("active"),
        "recent_quiet": 0,
        "recent_failed": recent_outcomes.count("failed"),
    }


def overview(
    db: Session, *, days: int = DEFAULT_DAYS, include_quiet: bool = False
) -> dict[str, Any]:
    """活动页数据：摘要 + 每类节奏 + 活动时间线。"""
    try:
        span = int(days)
    except (TypeError, ValueError):
        span = DEFAULT_DAYS
    span = max(1, min(MAX_DAYS, span))
    now = datetime.now(UTC)
    since = now - timedelta(days=span)
    window_runs = list(
        db.scalars(
            select(JobRun)
            .where(_agent_filter(), JobRun.started_at >= since)
            .order_by(JobRun.started_at.desc(), JobRun.id.desc())
        ).all()
    )
    outcomes = {run.id: _outcome(run) for run in window_runs}
    summary = {
        "total": len(window_runs),
        "active": sum(1 for value in outcomes.values() if value == "active"),
        "quiet": sum(1 for value in outcomes.values() if value == "quiet"),
        "failed": sum(1 for value in outcomes.values() if value == "failed"),
        "running": sum(1 for value in outcomes.values() if value == "running"),
        "cancelled": sum(1 for value in outcomes.values() if value == "cancelled"),
        "manual": sum(1 for run in window_runs if _trigger(run) == "manual"),
        "fit": 0,
        "unfit": 0,
    }
    verdict_rows = db.execute(
        select(ActivityFeedback.verdict, func.count())
        .join(JobRun, ActivityFeedback.run_id == JobRun.id)
        .where(_agent_filter(), JobRun.started_at >= since)
        .group_by(ActivityFeedback.verdict)
    ).all()
    for verdict, count in verdict_rows:
        if verdict in ("fit", "unfit"):
            summary[verdict] = int(count)

    visible = [
        run
        for run in window_runs
        if include_quiet or outcomes[run.id] != "quiet" or _trigger(run) == "manual"
    ]
    truncated = len(visible) > MAX_ITEMS
    visible = visible[:MAX_ITEMS]
    feedback_map: dict[int, ActivityFeedback] = {}
    if visible:
        rows = db.scalars(
            select(ActivityFeedback).where(
                ActivityFeedback.run_id.in_([run.id for run in visible])
            )
        ).all()
        feedback_map = {row.run_id: row for row in rows}
    items = [
        _item_json(db, run, outcomes[run.id], feedback_map.get(run.id)) for run in visible
    ]
    agents = [
        _scheduled_agent_row(db, kind, window_runs, outcomes, now) for kind in SCHEDULED_KINDS
    ]
    agents.append(_research_agent_row(db, window_runs, outcomes))
    return {
        "generated_at": _iso(now),
        "days": span,
        "include_quiet": bool(include_quiet),
        "summary": summary,
        "agents": agents,
        "autonomy": kernel.overview(db),
        "items": items,
        "truncated": truncated,
    }


def save_feedback(db: Session, run_id: int, verdict: str, note: str = "") -> dict[str, Any]:
    """记录一条活动是否符合预期：每个 run 一条，重复提交覆盖。"""
    clean = (verdict or "").strip()
    if clean not in VERDICTS:
        raise ValueError("表态只能是 fit 或 unfit")
    run = db.get(JobRun, run_id)
    if run is None or not _is_agent_job(run.job_name):
        raise LookupError("这条活动不存在")
    text = (note or "").strip()[:MAX_NOTE]
    now = datetime.now(UTC)
    row = db.scalars(select(ActivityFeedback).where(ActivityFeedback.run_id == run_id)).first()
    if row is None:
        row = ActivityFeedback(run_id=run_id, verdict=clean, note=text)
        db.add(row)
    else:
        row.verdict = clean
        row.note = text
        row.updated_at = now
    db.commit()
    db.refresh(row)
    return _feedback_json(row)


def record_manual_run(
    db: Session,
    job_name: str,
    action: Callable[[], dict[str, Any]],
    describe: Callable[[dict[str, Any]], str],
) -> dict[str, Any]:
    """手动触发的智能体任务：补记一条 job_runs（detail 以「手动触发：」开头）。"""
    run = JobRun(job_name=job_name)
    db.add(run)
    db.commit()
    run_id = run.id
    status = "success"
    detail = ""
    try:
        result = action()
        try:
            detail = str(describe(result) or "").strip() or "已执行"
        except Exception:  # noqa: BLE001 - 描述失败不影响任务结果
            detail = "已执行"
        return result
    except Exception as exc:
        status = "failed"
        detail = str(exc) or exc.__class__.__name__
        raise
    finally:
        try:
            db.rollback()
            row = db.get(JobRun, run_id)
            if row is not None:
                row.status = status
                row.detail = (MANUAL_PREFIX + detail)[:500]
                row.finished_at = datetime.now(UTC)
                db.commit()
        except Exception:  # noqa: BLE001 - 记录失败不掩盖任务结果
            logger.exception("记录手动智能体活动失败")
            db.rollback()


def describe_plan_result(result: dict[str, Any]) -> str:
    skipped = str(result.get("skipped") or "")
    if result.get("updated"):
        stats = result.get("stats") or {}
        summary = str(result.get("change_summary") or "").strip()
        base = (
            f"已更新计划：新 {stats.get('plans_created', 0)} / "
            f"改 {stats.get('plans_updated', 0)} / 归档 {stats.get('plans_dropped', 0)}"
        )
        return f"{base}。{summary}" if summary else base
    if skipped == "unchanged":
        return "事实没有变化，已跳过"
    if skipped == "no-change":
        return "模型判断无需修改"
    if skipped == "busy":
        return "已有计划任务在进行，本轮跳过"
    if skipped == "no-key":
        return "未配置模型密钥，跳过生成计划（已记录授权阻碍）"
    return skipped or "已跳过"


def describe_today_feed_result(result: dict[str, Any]) -> str:
    skipped = str(result.get("skipped") or "")
    if result.get("updated"):
        return f"已选出 {result.get('selected', 0)} 条今日推荐"
    if skipped == "unchanged":
        return "候选没有变化，已跳过"
    if skipped == "no-candidates":
        return "候选池为空，没有可推荐的"
    if skipped == "no-key":
        return "未配置模型密钥，跳过今日推荐"
    if skipped == "busy":
        return "已有今日推荐任务在进行，本轮跳过"
    return skipped or "已跳过"


def describe_memory_result(result: dict[str, Any]) -> str:
    skipped = str(result.get("skipped") or "")
    if result.get("updated"):
        summary = str(result.get("change_summary") or "").strip()
        return f"已更新记忆：{summary}" if summary else "已更新记忆"
    if skipped == "unchanged":
        return "事实没有变化，已跳过"
    if skipped == "no-change":
        return "模型判断无需修改"
    if skipped == "conflict":
        return "整理期间记忆被手动修改，本轮跳过"
    if skipped == "busy":
        return "已有整理在进行，本轮跳过"
    if skipped == "no-key":
        return "未配置模型密钥，跳过"
    return skipped or "已跳过"
