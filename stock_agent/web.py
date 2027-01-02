from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import pandas as pd
from fastapi import BackgroundTasks, Body, Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session

from stock_agent import (
    activity,
    admin_routes,
    assistant,
    assistant_permissions,
    auth,
    auth_routes,
    connections,
    framework,
    framework_events,
    framework_insight,
    framework_review,
    http_security,
    index_reference,
    kernel,
    opportunity_mail,
    plans,
    range_usage,
    reit_valuation_api,
    research,
    research_api,
    research_collect,
    security_registration_api,
    style,
    today_feed,
    todo_feedback,
)
from stock_agent.app_settings import (
    EFFORT_LEVELS,
    available_models,
    llm_runtime,
    model_roles,
    research_effort,
    research_model,
    role_profile_options,
    set_llm_runtime,
    set_model_roles,
    set_research_effort,
    set_research_model,
    test_llm_connection,
)
from stock_agent.backup import latest_backup, run_backup
from stock_agent.claims import (
    ClaimError,
    ClaimNotFound,
    backfill_claims,
    claim_evidence,
    claim_json,
    list_claims,
    sync_sector_claims,
    update_claim,
)
from stock_agent.config import get_settings
from stock_agent.connections import llm_configured
from stock_agent.criteria import (
    FEEDBACK_REASONS,
    CriterionError,
    CriterionNotFound,
    FeedbackError,
    candidates_page,
    criterion_json,
    list_criteria,
    list_echo,
    markets_to_rescan,
    record_feedback,
    request_rescan,
    scan_status,
    seed_defaults,
    update_criterion,
)
from stock_agent.criteria import (
    score_panel as criteria_score_panel,
)
from stock_agent.daily_screen import list_hits as daily_screen_list_hits
from stock_agent.daily_screen import overview as daily_screen_overview
from stock_agent.database import (
    ACCOUNT_SIM,
    CHECKPOINT_ALERT_PREFIX,
    RESEARCH_ALERT_PREFIX,
    Alert,
    AlertAck,
    Analysis,
    AssistantMessage,
    Checkpoint,
    Claim,
    Criterion,
    Document,
    JobRun,
    PriceTrigger,
    ResearchCancel,
    ResearchStatus,
    ScreenPreset,
    Security,
    SecurityUniverse,
    SessionLocal,
    Trade,
    TrainingRule,
    TriggerEvent,
    TriggerEventAck,
    Watchlist,
    bind_owner_scope,
    get_db,
    init_db,
    session_user_id,
)
from stock_agent.datasource import probe_and_store as probe_datasources
from stock_agent.datasource import probe_in_background
from stock_agent.datasource import status as datasource_status
from stock_agent.evidence import latest as evidence_latest
from stock_agent.feishu_integration import FeishuRegistrationManager, integration_status
from stock_agent.industry_data import candidate_pool, industry_catalog
from stock_agent.memory_document import add_assistant_note as add_assistant_memory_note
from stock_agent.memory_document import get_document as read_memory_document
from stock_agent.memory_document import get_revision as get_memory_revision
from stock_agent.memory_document import list_revisions as list_memory_revisions
from stock_agent.memory_document import migrate_legacy_document as migrate_memory_document
from stock_agent.memory_document import restore_revision as restore_memory_revision
from stock_agent.memory_document import save_correction as save_memory_correction
from stock_agent.memory_document import save_document as save_memory_document
from stock_agent.memory_maintenance import MemoryMaintenanceError, refresh_memory
from stock_agent.models import ResearchReport
from stock_agent.notifier import FeishuNotifier
from stock_agent.preferences import (
    preference_profile,
    record_note,
    set_note_active,
)
from stock_agent.progress import (
    ResearchProgress,
    mark_interrupted,
    mark_interrupted_jobs,
    read_status,
)
from stock_agent.ranking import latest_replay as ranking_latest
from stock_agent.reit_registry import REIT_INDUSTRY, drop_reit_frame, is_reit, is_reit_like
from stock_agent.reit_types import reit_type
from stock_agent.repository import (
    add_to_watchlist,
    latest_report,
    list_trigger_events,
    list_triggers,
    list_watchlist,
    pause_triggers_for_security,
    set_trigger_status,
    upsert_security,
)
from stock_agent.scheduler import build_scheduler
from stock_agent.screener import (
    DEFAULT_LIMIT,
    MOVERS,
    MOVERS_LIMIT_DEFAULT,
    OPERATOR_LABELS,
    OPERATORS,
    apply_filters,
    catalog_of,
    current_panel,
    default_conditions,
    default_sort,
    metric_catalog,
    panel_state,
    rank_panel,
    research_presets,
    start_panel_build,
    validate_conditions,
)
from stock_agent.sector_plans import (
    PlanError,
    PlanNotFound,
    create_plan,
    delete_plan,
    list_plans,
    update_plan,
)
from stock_agent.security_profile import (
    security_financials,
    security_peers,
    security_returns,
    security_stats,
)
from stock_agent.services import monitor_all, run_research_job
from stock_agent.signals import pending_signals, scan_valuation_signals, watching_summary
from stock_agent.snapshots import record_judgment, record_trade_judgment
from stock_agent.sources import ifind, kb
from stock_agent.sources.industry import prefetch as prefetch_industry
from stock_agent.thesis import (
    KIND_LABELS,
    backfill_checkpoints,
    diff_reports,
    judgment_verdicts,
    list_checkpoints,
    repair_due_dates,
    resolve_checkpoint,
    security_brief,
    summaries_for,
    watchlist_quotes,
    watchlist_spaces,
)
from stock_agent.trades import (
    TradeImportError,
    TradeNotFound,
    TradeNotManual,
    behavior_features,
    delete_trade,
    import_mcp_positions,
    import_mcp_trades,
    import_trades,
    latest_profile,
    list_trades,
    parse_broker_file,
    parse_mcp_money_history,
    positions,
    profile_summary,
    record_trade,
    update_trade,
)
from stock_agent.training import (
    RULE_SOURCES,
    TrainingAccountExists,
    TrainingError,
    TrainingNoModel,
    TrainingOrderNotFound,
    TrainingRuleError,
    TrainingRuleNotFound,
    account_summary,
    adopt_rule,
    cancel_order,
    create_order,
    create_sim_account,
    delete_sim_trade,
    dismiss_rule,
    draft_rules,
    list_orders,
    list_rules,
    lookup_kline,
    lookup_minute,
    lookup_quote,
    match_pending_orders,
    record_sim_trade,
    training_summary,
    update_order,
    update_sim_trade,
)
from stock_agent.triggers import (
    create_manual_trigger,
    describe_trigger,
    dispatch_notifications,
    live_trigger_quotes,
    poll_price_triggers,
)
from stock_agent.universe import (
    ensure_universe_async,
    lookup,
    search_universe,
    sync_universe,
    to_candidate,
    universe_size,
)

settings = get_settings()
logger = logging.getLogger(__name__)
scheduler = build_scheduler(settings)
feishu_registration = FeishuRegistrationManager(settings)
DbSession = Annotated[Session, Depends(get_db)]
frontend_dist = Path(__file__).resolve().parent.parent / "frontend" / "dist"


def _safe_snapshot(write) -> None:  # type: ignore[no-untyped-def]
    """快照是附加记录：它写失败，不能把已经成功的表态或交易弄挂。"""
    try:
        write()
    except Exception:  # noqa: BLE001
        logger.warning("判断快照没写上", exc_info=True)


def _security_id_of(db: Session, market: str, code: str) -> int | None:
    """按 market + code 找已建档的股票 id；没建档就返回 None（事件仍记为全局）。"""
    if not code:
        return None
    return db.scalar(
        select(Security.id).where(
            Security.market == (market or "A"), Security.code == str(code)
        )
    )


def _event_subject(name: Any, code: Any) -> str:
    return str(name or "").strip() or str(code or "").strip() or "未命名"


def _event_side(side: Any) -> str:
    key = str(side or "")
    return framework_events.SIDE_LABELS.get(key, key)


def _safe_event(db: Session, kind: str, **kwargs: Any) -> None:
    """框架事件是附加记录：写失败只记 warning，不能把已经成功的动作弄挂。"""
    try:
        framework_events.record_event(db, kind, **kwargs)
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.warning("框架事件没写上：%s", kind, exc_info=True)


def _trade_event(
    db: Session, kind: str, verb: str, result: dict[str, Any], account: str
) -> None:
    account_label = "模拟" if account == ACCOUNT_SIM else "实盘"
    _safe_event(
        db,
        kind,
        title=(
            f"{verb}：{_event_side(result.get('side'))} "
            f"{_event_subject(result.get('name'), result.get('code'))}（{account_label}）"
        ),
        security_id=_security_id_of(
            db, str(result.get("market") or ""), str(result.get("code") or "")
        ),
        ref_type="trade",
        ref_id=result.get("id"),
        detail={
            "account": account,
            "side": result.get("side"),
            "trade_date": result.get("trade_date"),
            "price": result.get("price"),
            "shares": result.get("shares"),
            "reason_tag": result.get("reason_tag") or "",
        },
    )


class WatchlistCreate(BaseModel):
    # security_id 是已建档股票的 id（个股页加自选时用）；universe_id 是标的池
    # security_universe.id，由搜索结果带上来；query 兼容老调用，同样要过存在校验。
    security_id: int | None = None
    universe_id: int | None = None
    query: str = ""
    thesis_note: str = ""


class WatchlistNoteUpdate(BaseModel):
    thesis_note: str


class SecurityOpen(BaseModel):
    market: str = "A"
    code: str
    # 标的池里的行业常常是「未知」，候选落库时带的那个更准
    industry: str = ""


class TriggerCreate(BaseModel):
    security_id: int
    direction: str = "at_or_below"
    target_price: float
    note: str = ""


class TriggerStatusUpdate(BaseModel):
    status: str


class CheckpointUpdate(BaseModel):
    # open / confirmed / broken / dropped 四态，其余由系统写入
    status: str
    note: str = ""


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    if settings.auth_enabled:
        auth.bootstrap_user(settings)
    # 后台线程随进程一起死，重启后残留的 running 永远不会自己结束，先清掉
    interrupted = mark_interrupted()
    if interrupted:
        logger.info("已把 %s 条残留的研究进度标记为中断", interrupted)
    stale_jobs = mark_interrupted_jobs()
    if stale_jobs:
        logger.info("已把 %s 条残留的运行中作业记录收尾", stale_jobs)
    try:
        interrupted_collect = research_collect.mark_collect_interrupted()
        if interrupted_collect:
            logger.info("已把 %s 条残留的资料收集进度标记为中断", interrupted_collect)
    except Exception:  # noqa: BLE001 - 清理失败不能挡住服务启动
        logger.warning("清理残留资料收集进度失败", exc_info=True)
    try:
        interrupted_tasks = kernel.recover_interrupted()
        if interrupted_tasks:
            logger.info("已把 %s 条残留的自主任务标记为中断", interrupted_tasks)
    except Exception:  # noqa: BLE001 - 清理失败不能挡住服务启动
        logger.warning("清理残留自主任务失败", exc_info=True)
    # 存量研报补一份跟踪清单：功能上线前写好的报告，不该因为"当时还没有这张表"
    # 就永远没有可跟踪的判断
    try:
        db = SessionLocal()
        bind_owner_scope(db)
        try:
            created = backfill_checkpoints(db)
            repaired = repair_due_dates(db)
            migrated_memory = migrate_memory_document(db)
        finally:
            db.close()
        if created:
            logger.info("已为存量研报补出 %s 条跟踪项", created)
        if repaired:
            logger.info("已修正 %s 条离谱的到期日", repaired)
        if migrated_memory:
            logger.info("旧记忆文档已加上四个固定分区小标题（改前版本已留历史）")
    except Exception:  # noqa: BLE001 - 回填失败不能挡住服务启动
        logger.warning("回填跟踪项失败", exc_info=True)
    ensure_universe_async()
    prefetch_industry()
    probe_in_background()
    if settings.enable_scheduler and not scheduler.running:
        scheduler.start()
    yield
    if scheduler.running:
        scheduler.shutdown(wait=False)


app = FastAPI(title="stock-person-agent API", lifespan=lifespan)
app.add_middleware(auth.AuthMiddleware)
# 后加的中间件包在最外层，401/静态资源响应也能带上安全头
app.add_middleware(http_security.SecurityHeadersMiddleware)
app.include_router(auth_routes.router)
app.include_router(admin_routes.router)
app.include_router(security_registration_api.router)
app.include_router(reit_valuation_api.router)
app.include_router(research_api.router)


def _iso(value) -> str | None:
    """SQLite 读回来是裸 UTC，必须带时区再给前端，否则浏览器按本地时间解析，
    界面上所有任务时间都会晚 8 小时（曾经就是这样）。"""
    if not value:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


def _security_json(security: Security) -> dict:
    return {
        "id": security.id,
        "market": security.market,
        "code": security.code,
        "symbol": security.symbol,
        "name": security.name,
        "industry": security.industry,
        "reit_type": reit_type(security.code) if is_reit(security.industry) else "",
        "sector_template": security.sector_template,
    }


def _checkpoint_json(row: Checkpoint, verdicts: dict[int, str] | None = None) -> dict:
    return {
        "id": row.id,
        "kind": row.kind,
        "kind_label": KIND_LABELS.get(row.kind, row.kind),
        "text": row.text,
        "detail": row.detail,
        "status": row.status,
        "version": row.version,
        "check_type": row.check_type,
        "check_value": row.check_value,
        "due_at": _iso(row.due_at),
        "needs_review": row.needs_review,
        "evidence_note": row.evidence_note,
        "resolve_note": row.resolve_note,
        # AI 核对过但没落状态的条目（绝大多数是"证据不足"）：界面上要能看出来
        "ai_verdict": (verdicts or {}).get(row.id),
        "created_at": _iso(row.created_at),
        "resolved_at": _iso(row.resolved_at),
    }


def _watchlist_json(
    db: Session,
    item: Watchlist,
    thesis: dict | None = None,
    space: dict | None = None,
) -> dict:
    latest = latest_report(db, item.security_id)
    report = latest[1] if latest else None
    return {
        "id": item.id,
        "security": _security_json(item.security),
        "thesis_note": item.thesis_note,
        "added_at": _iso(item.added_at),
        "last_checked_at": _iso(item.last_checked_at),
        "thesis": thesis,
        "space": space,
        "report": (
            {
                "version": latest[0].version,
                "one_line_view": report.one_line_view,
                "research_priority": report.research_priority,
                "data_as_of": report.data_as_of,
                "catalyst_count": len(report.catalysts),
                "risk_count": len(report.risks),
            }
            if report
            else None
        ),
    }


def _alert_json(db: Session, alert: Alert, ack: AlertAck | None = None) -> dict:
    security = db.get(Security, alert.security_id)
    # 今天页按这个分四类：判断点提醒 / 估值信号 / 公告告警
    fingerprint = alert.fingerprint or ""
    if fingerprint.startswith(CHECKPOINT_ALERT_PREFIX):
        kind = "checkpoint"
    elif fingerprint.startswith(RESEARCH_ALERT_PREFIX):
        kind = "research"
    elif alert.document_id is None:
        kind = "valuation"
    else:
        kind = "notice"
    document = db.get(Document, alert.document_id) if alert.document_id is not None else None
    return {
        "id": alert.id,
        "security_id": alert.security_id,
        "document_id": alert.document_id,
        "source_url": document.source_url if document else "",
        "kind": kind,
        "security_name": security.name if security else "未知",
        "security_symbol": security.symbol if security else "",
        "level": alert.level,
        "title": alert.title,
        "body": alert.body,
        "sent": alert.sent,
        "handled": ack is not None,
        "handled_at": _iso(ack.handled_at) if ack else None,
        "created_at": _iso(alert.created_at),
    }


def _acks_for(db: Session, alerts: list[Alert]) -> dict[int, AlertAck]:
    if not alerts:
        return {}
    rows = db.scalars(
        select(AlertAck).where(AlertAck.alert_id.in_([item.id for item in alerts]))
    ).all()
    return {row.alert_id: row for row in rows}


def _event_acks_for(db: Session, events: list[TriggerEvent]) -> dict[int, TriggerEventAck]:
    if not events:
        return {}
    rows = db.scalars(
        select(TriggerEventAck).where(TriggerEventAck.event_id.in_([item.id for item in events]))
    ).all()
    return {row.event_id: row for row in rows}


def _trigger_json(
    trigger: PriceTrigger, live: tuple[float, float] | None = None
) -> dict:
    security = trigger.security
    # live = (最新现价, 距目标价%)，来自行情现算；取不到时沿用创建提醒时的基准价
    current_price, distance_pct = (
        live if live is not None else (trigger.base_price, trigger.distance_pct)
    )
    explained = describe_trigger(trigger)
    return {
        "id": trigger.id,
        "security_id": trigger.security_id,
        "security_name": security.name if security else "未知",
        "security_symbol": security.symbol if security else "",
        "direction": trigger.direction,
        "target_price": trigger.target_price,
        "base_price": trigger.base_price,
        "current_price": current_price,
        "distance_pct": distance_pct,
        "status": trigger.status,
        "note": trigger.note,
        "why": explained["why"],
        "note_basis": explained["note_basis"],
        "note_invalidation": explained["note_invalidation"],
        "source": trigger.source,
        "created_at": _iso(trigger.created_at),
        "last_checked_at": _iso(trigger.last_checked_at),
        "triggered_at": _iso(trigger.triggered_at),
    }


def _trigger_event_json(event: TriggerEvent, ack: TriggerEventAck | None = None) -> dict:
    security = event.security
    explained = (
        describe_trigger(event.trigger)
        if event.trigger is not None
        else {"why": "", "note_basis": "", "note_invalidation": ""}
    )
    return {
        "id": event.id,
        "trigger_id": event.trigger_id,
        "security_id": event.security_id,
        "security_name": security.name if security else "未知",
        "security_symbol": security.symbol if security else "",
        "observed_price": event.observed_price,
        "target_price": event.target_price,
        "direction": event.direction,
        "title": event.title,
        "body": event.body,
        "why": explained["why"],
        "note_basis": explained["note_basis"],
        "note_invalidation": explained["note_invalidation"],
        "sent": event.sent,
        "handled": ack is not None,
        "handled_at": _iso(ack.handled_at) if ack else None,
        "created_at": _iso(event.created_at),
    }


def _job_json(job: JobRun) -> dict:
    return {
        "id": job.id,
        "job_name": job.job_name,
        "status": job.status,
        "detail": job.detail,
        "started_at": _iso(job.started_at),
        "finished_at": _iso(job.finished_at),
    }


@app.get("/api/dashboard")
def dashboard(db: DbSession):
    items = list_watchlist(db)
    alerts = list(db.scalars(select(Alert).order_by(Alert.created_at.desc()).limit(50)).all())
    # 最近 50 条之外，未处理的判断点提醒和重要公告也要带上：
    # 不能被高频 routine 公告挤出今天页（今天页只看 critical / important 公告）。
    known_alert_ids = {alert.id for alert in alerts}
    pending_extras = db.scalars(
        select(Alert)
        .where(
            or_(
                Alert.fingerprint.like(f"{CHECKPOINT_ALERT_PREFIX}%"),
                Alert.fingerprint.like(f"{RESEARCH_ALERT_PREFIX}%"),
                and_(
                    Alert.document_id.is_not(None),
                    Alert.level.in_(("critical", "important")),
                ),
            )
        )
        .where(
            ~select(AlertAck.alert_id)
            .where(AlertAck.alert_id == Alert.id)
            .exists()
        )
        .order_by(Alert.created_at.desc())
    ).all()
    for item in pending_extras:
        if item.id not in known_alert_ids:
            alerts.append(item)
            known_alert_ids.add(item.id)
    acks = _acks_for(db, alerts)
    # 通知派发每 30 秒一条，直接 limit 20 会让时间线全是同一个任务。
    # 按任务名取"最近一次"（SQL 侧 group by，不受高频任务挤占），
    # 深度研究按标的一行一个名字，合并成一类，否则跑过的票会把其他任务挤掉。
    group = case(
        (JobRun.job_name.like("deep_research:%"), "deep_research"),
        else_=JobRun.job_name,
    )
    ranked = select(
        JobRun.id.label("id"),
        func.row_number()
        .over(partition_by=group, order_by=JobRun.started_at.desc())
        .label("rn"),
    ).subquery()
    jobs = list(
        db.scalars(
            select(JobRun)
            .join(ranked, JobRun.id == ranked.c.id)
            .where(ranked.c.rn == 1)
            .order_by(JobRun.started_at.desc())
            .limit(20)
        ).all()
    )
    triggers = list_triggers(db, limit=20)
    live_triggers = live_trigger_quotes(db, triggers)
    # 今天页待办只看到还没标记已处理的到价事件
    events = list_trigger_events(db, limit=20, pending_only=True)
    # 只数没处理过的：处理过的紧急告警不该继续顶着红点
    critical_count = (
        db.scalar(
            select(func.count(Alert.id))
            .where(Alert.level == "critical")
            .where(
                ~select(AlertAck.alert_id)
                .where(AlertAck.alert_id == Alert.id)
                .exists()
            )
        )
        or 0
    )
    pending_notification_count = (
        db.scalar(select(func.count(TriggerEvent.id)).where(TriggerEvent.sent.is_(False))) or 0
    )
    reports_count = (
        db.scalar(select(func.count(Analysis.id)).where(Analysis.analysis_type == "deep_research"))
        or 0
    )
    summaries = summaries_for(db, [item.security_id for item in items])
    # 目标价空间：现价与目标区间的距离。取价失败就少一只，不影响整页。
    spaces = watchlist_spaces(db)
    active_plans = plans.list_plans(db)
    open_blockers = plans.list_open_blockers(db, settings)
    today_items = today_feed.list_today_items(db)
    research_projects = research.list_projects(db)
    return {
        "status": {
            "ark_configured": llm_configured(settings),
            "feishu_configured": FeishuNotifier(settings).configured,
            "scheduler_enabled": settings.enable_scheduler,
        },
        # 放在这里而不是 /api/settings：那份要走网关拿模型清单（6 秒超时），
        # 首页等不起。阈值只是本地配置，直接给。
        "undervalued_threshold_pct": settings.undervalued_threshold_pct,
        "metrics": {
            "watchlist_count": len(items),
            "report_count": reports_count,
            "critical_alert_count": critical_count,
            "pending_research_count": sum(
                1 for item in items if not latest_report(db, item.security_id)
            ),
            "active_trigger_count": sum(1 for t in triggers if t.status == "active"),
            "trigger_event_count": len(events),
            "pending_notification_count": pending_notification_count,
            # 旧机会池已下线（不再产生新候选），保留字段兼容既有前端契约
            "candidate_count": 0,
            "plan_count": len(active_plans),
            "blocker_count": len(open_blockers),
            "today_item_count": len(today_items),
        },
        "watchlist": [
            _watchlist_json(
                db, item, summaries.get(item.security_id), spaces.get(item.security_id)
            )
            for item in items
        ],
        "alerts": [_alert_json(db, alert, acks.get(alert.id)) for alert in alerts],
        "jobs": [_job_json(job) for job in jobs],
        "triggers": [_trigger_json(t, live_triggers.get(t.id)) for t in triggers],
        "trigger_events": [_trigger_event_json(e) for e in events],
        "plans": active_plans,
        "blockers": open_blockers,
        "today_items": today_items,
        "today_date": today_feed.current_date(),
        "research_projects": research_projects,
        "daily_screen": daily_screen_overview(db),
    }


@app.get("/api/notices")
def notices(
    db: DbSession,
    page: int = 1,
    page_size: int = 20,
    security_id: int | None = None,
):
    """自选资讯：全部公告告警（含已处理），按时间倒序分页，可按公司筛选。"""
    page = max(1, page)
    page_size = min(max(page_size, 1), 100)
    conditions = [Alert.document_id.is_not(None)]
    if security_id is not None:
        conditions.append(Alert.security_id == security_id)
    total = db.scalar(select(func.count(Alert.id)).where(*conditions)) or 0
    important_total = (
        db.scalar(
            select(func.count(Alert.id)).where(
                *conditions,
                Alert.level.in_(("critical", "important")),
            )
        )
        or 0
    )
    security_count = (
        db.scalar(
            select(func.count(func.distinct(Alert.security_id))).where(*conditions)
        )
        or 0
    )
    rows = list(
        db.scalars(
            select(Alert)
            .where(*conditions)
            .order_by(Alert.created_at.desc(), Alert.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
    )
    acks = _acks_for(db, rows)
    # 筛选项不受当前公司筛选影响，按最近一条公告时间倒序
    option_rows = db.execute(
        select(
            Security,
            func.count(Alert.id),
            func.max(Alert.created_at),
        )
        .join(Alert, Alert.security_id == Security.id)
        .where(Alert.document_id.is_not(None))
        .group_by(Security.id)
        .order_by(func.max(Alert.created_at).desc(), Security.name)
    ).all()
    return {
        "items": [_alert_json(db, alert, acks.get(alert.id)) for alert in rows],
        "total": total,
        "important_total": important_total,
        "security_count": security_count,
        "page": page,
        "page_size": page_size,
        "securities": [
            {
                "security_id": security.id,
                "security_name": security.name,
                "security_symbol": security.symbol,
                "notice_count": count,
            }
            for security, count, _latest in option_rows
        ],
    }


@app.get("/api/watchlist")
def watchlist_list(db: DbSession):
    """我的自选列表：每只带现价和估值分位（不依赖研报目标价）。

    market_open 给前端决定要不要继续轮询（休市只拉一次就停）。
    """
    from stock_agent import live_quotes

    items = list_watchlist(db)
    summaries = summaries_for(db, [item.security_id for item in items])
    spaces = watchlist_spaces(db)
    quotes = watchlist_quotes(db)
    markets = {item.security.market for item in items}
    return {
        "items": [
            {
                **_watchlist_json(
                    db, item, summaries.get(item.security_id), spaces.get(item.security_id)
                ),
                "quote": quotes.get(item.security_id),
            }
            for item in items
        ],
        "market_open": (
            any(live_quotes.market_open(market) for market in markets)
            if markets
            else live_quotes.market_open()
        ),
    }


@app.post("/api/watchlist")
def create_watchlist_item(payload: WatchlistCreate, db: DbSession):
    try:
        if payload.security_id is not None:
            security = db.get(Security, payload.security_id)
            if security is None:
                raise ValueError("股票不存在")
        elif payload.universe_id is not None:
            row = db.get(SecurityUniverse, payload.universe_id)
            if row is None:
                raise ValueError("该标的已不在标的池中，请重新搜索选择")
            security = upsert_security(db, to_candidate(row))
        else:
            keyword = payload.query.strip()
            if not keyword:
                raise ValueError("请输入股票代码或名称")
            matches = lookup(db, keyword, limit=5)
            if not matches:
                raise ValueError(f"没有找到「{keyword}」，请从搜索结果里选择一只已上市的标的")
            security = upsert_security(db, to_candidate(matches[0]))
        item = add_to_watchlist(db, security, payload.thesis_note)
        return _watchlist_json(db, item)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, str(exc)) from exc


@app.patch("/api/watchlist/{security_id}")
def update_watchlist_note(security_id: int, payload: WatchlistNoteUpdate, db: DbSession):
    item = db.scalar(select(Watchlist).where(Watchlist.security_id == security_id))
    if not item:
        raise HTTPException(404, "自选股不存在")
    item.thesis_note = payload.thesis_note
    db.commit()
    return _watchlist_json(db, item)


@app.delete("/api/watchlist/{security_id}")
def remove_watchlist_item(security_id: int, db: DbSession):
    item = db.scalar(select(Watchlist).where(Watchlist.security_id == security_id))
    if item:
        item.active = False
        db.commit()
        # 不再跟踪就别再提醒：留下 active 触发器会让用户继续收到已删标的的推送
        pause_triggers_for_security(db, security_id)
    return {"ok": True}


@app.post("/api/securities/universe/sync", dependencies=[Depends(auth.require_owner)])
def sync_security_universe(db: DbSession):
    """手动刷新标的池。每日 08:40 会自动跑一次，这里只用于应急。"""
    return {"ok": True, **sync_universe(db)}


@app.get("/api/securities/search")
def search_securities(db: DbSession, q: str = "", limit: int = 10):
    """标的池搜索。必须注册在 /api/securities/{security_id} 之前，否则会被路径参数吞掉。"""
    items = search_universe(db, q, limit=max(1, min(limit, 20)))
    if items:
        return {"items": items, "ready": True}
    return {"items": [], "ready": universe_size(db) > 0}


@app.post("/api/securities/open")
def open_security(payload: SecurityOpen, db: DbSession):
    """按代码把一只票建档并返回 id，不进自选。

    哨兵给的候选大多不在自选里，也不该为了看一眼就把它塞进自选——
    自选是「我决定跟踪的」，候选只是「AI 今天让我看的」，两件事不能混。
    """
    market = payload.market.strip().upper() or "A"
    code = payload.code.strip()
    row = db.scalar(
        select(SecurityUniverse).where(
            SecurityUniverse.market == market,
            SecurityUniverse.code == code,
        )
    )
    if row is None:
        raise HTTPException(404, "标的池里没有这只票")
    security = upsert_security(db, to_candidate(row))
    supplied_industry = payload.industry.strip()
    # 标的池里属于 REIT 组的行，打开时可以写入标准 REIT 行业（来自标的池同步）；
    # 其他 REIT 类变体仍忽略，避免普通标的被手工登记成 REIT。
    allowed_reit = is_reit(supplied_industry) and is_reit(row.industry)
    if (
        supplied_industry
        and (allowed_reit or not is_reit_like(supplied_industry))
        and security.industry in ("", "未知")
    ):
        security.industry = REIT_INDUSTRY if allowed_reit else supplied_industry
        db.commit()
    return {
        "id": security.id,
        "market": security.market,
        "code": security.code,
        "symbol": security.symbol,
        "name": security.name,
    }


@app.get("/api/securities/{security_id}")
def security_detail(security_id: int, db: DbSession):
    security = db.get(Security, security_id)
    if not security:
        raise HTTPException(404, "股票不存在")
    latest = latest_report(db, security_id)
    documents = list(
        db.scalars(
            select(Document)
            .where(Document.security_id == security_id)
            .order_by(Document.published_at.desc())
            .limit(100)
        ).all()
    )
    histories = list(
        db.scalars(
            select(Analysis)
            .where(
                Analysis.security_id == security_id,
                Analysis.analysis_type == "deep_research",
            )
            .order_by(Analysis.version.desc())
        ).all()
    )
    changes = list(
        db.scalars(
            select(Analysis)
            .where(
                Analysis.security_id == security_id,
                Analysis.analysis_type == "change_assessment",
            )
            .order_by(Analysis.created_at.desc())
            .limit(30)
        ).all()
    )
    alerts = list(
        db.scalars(
            select(Alert)
            .where(Alert.security_id == security_id)
            .order_by(Alert.created_at.desc())
            .limit(30)
        ).all()
    )
    acks = _acks_for(db, alerts)
    # 详情页要能直接「移出自选 / 改关注理由」，所以把这条自选记录带上，
    # 不然前端得为了一个按钮去拉整个 dashboard。
    watchlist_item = db.scalar(
        select(Watchlist).where(
            Watchlist.security_id == security_id,
            Watchlist.active.is_(True),
        )
    )
    triggers = list(
        db.scalars(
            select(PriceTrigger)
            .where(PriceTrigger.security_id == security_id)
            .order_by(PriceTrigger.created_at.desc())
        ).all()
    )
    trigger_events = list(
        db.scalars(
            select(TriggerEvent)
            .where(TriggerEvent.security_id == security_id)
            .order_by(TriggerEvent.created_at.desc())
            .limit(30)
        ).all()
    )
    event_acks = _event_acks_for(db, trigger_events)
    payload = {
        "security": _security_json(security),
        "analysis": (
            {
                "id": latest[0].id,
                "version": latest[0].version,
                "model": latest[0].model,
                "created_at": _iso(latest[0].created_at),
            }
            if latest
            else None
        ),
        "report": latest[1].model_dump(mode="json") if latest else None,
        "documents": [
            {
                "id": doc.id,
                "doc_type": doc.doc_type,
                "title": doc.title,
                "published_at": doc.published_at,
                "source_name": doc.source_name,
                "source_url": doc.source_url,
                "parsed": bool(doc.text_content),
            }
            for doc in documents
        ],
        "histories": [
            {
                "id": history.id,
                "version": history.version,
                "model": history.model,
                "data_as_of": history.data_as_of,
                "created_at": _iso(history.created_at),
            }
            for history in histories
        ],
        "changes": [
            {
                "id": change.id,
                "data_as_of": change.data_as_of,
                "created_at": _iso(change.created_at),
                "payload": json.loads(change.payload_json),
            }
            for change in changes
        ],
        "alerts": [_alert_json(db, alert, acks.get(alert.id)) for alert in alerts],
        "watchlist": (
            {
                "id": watchlist_item.id,
                "thesis_note": watchlist_item.thesis_note,
                "added_at": _iso(watchlist_item.added_at),
            }
            if watchlist_item
            else None
        ),
        "triggers": [_trigger_json(t) for t in triggers],
        "trigger_events": [
            _trigger_event_json(e, event_acks.get(e.id)) for e in trigger_events
        ],
    }
    if latest:
        # 对照清单的版本号要跟当前框架一致：复用 ensure_framework（digest 未变不升版）
        framework.ensure_framework(db, commit=True)
        payload["framework_check"] = framework_insight.report_checklist(
            db, security, latest[1], latest[0]
        )
    else:
        payload["framework_check"] = None
    return payload


@app.post("/api/securities/{security_id}/research")
def trigger_research(security_id: int, tasks: BackgroundTasks, db: DbSession):
    security = db.get(Security, security_id)
    if security is None:
        raise HTTPException(404, "股票不存在")
    current = read_status(db, security_id)
    if current["running"]:
        # 重复点会并发跑两份研究：双倍模型费用，两份报告抢同一行版本号
        raise HTTPException(409, f"该标的研究正在进行（{current['stage']}），完成后再发起")
    uid = session_user_id(db)
    if uid is None:
        raise HTTPException(401, "当前会话没有绑定用户作用域")
    # 先把"已提交"落库：BackgroundTasks 要等响应发完才执行，
    # 前端紧接着轮询时必须能立刻看到 running，否则又会回到"点了没反应"
    ResearchProgress(security_id, user_id=uid).start()
    tasks.add_task(run_research_job, settings, security_id, uid)
    _safe_event(
        db,
        "research_start",
        title=f"发起研究：{_event_subject(security.name, security.code)}",
        security_id=security.id,
        ref_type="security",
        ref_id=security.id,
        detail={"market": security.market, "code": security.code},
    )
    return {"ok": True, "message": "研究任务已开始"}


@app.post("/api/securities/{security_id}/research/cancel")
def cancel_research(security_id: int, db: DbSession):
    """暂停一次研究。

    只是"请求"：真正的退出发生在任务的下一个检查点（每下载一份公告、每次
    换阶段）。模型调用中途没法打断，所以接口如实说"当前步骤结束后退出"，
    页面继续轮询，等状态变 cancelled。
    """
    if not db.get(Security, security_id):
        raise HTTPException(404, "股票不存在")
    row = db.scalar(
        select(ResearchStatus).where(ResearchStatus.security_id == security_id)
    )
    if row is None or row.status not in ("running", "cancelling"):
        raise HTTPException(409, "当前没有进行中的研究")
    if row.status == "running":
        existing = db.scalar(
            select(ResearchCancel).where(ResearchCancel.security_id == security_id)
        )
        if existing is None:
            db.add(ResearchCancel(security_id=security_id))
        row.status = "cancelling"
        row.detail = "正在停止：当前步骤结束后退出"
        row.updated_at = datetime.now(UTC)
        db.commit()
    return {"ok": True, "message": "已请求暂停，当前步骤结束后退出"}


@app.get("/api/securities/{security_id}/research/status")
def research_progress(security_id: int, db: DbSession):
    if not db.get(Security, security_id):
        raise HTTPException(404, "股票不存在")
    return read_status(db, security_id)


@app.get("/api/securities/{security_id}/thesis")
def security_thesis(security_id: int, db: DbSession):
    """一只股票的全部"判断"：清单、版本差异。

    版本差异是后端算出来的字段级对比，不让模型自述"我改了什么"——
    模型会漏，也会把没改的说成改了。
    """
    security = db.get(Security, security_id)
    if security is None:
        raise HTTPException(404, "股票不存在")
    versions = list(
        db.scalars(
            select(Analysis)
            .where(
                Analysis.security_id == security_id,
                Analysis.analysis_type == "deep_research",
            )
            .order_by(Analysis.version.desc())
            .limit(2)
        ).all()
    )
    diff = None
    if len(versions) == 2:
        try:
            diff = diff_reports(
                json.loads(versions[1].payload_json),
                ResearchReport.model_validate_json(versions[0].payload_json),
            )
        except Exception:  # noqa: BLE001 - 老版本结构不完整时宁可不显示差异
            diff = None
    summary = summaries_for(db, [security_id]).get(security_id)
    rows = list_checkpoints(db, security_id)
    verdicts = judgment_verdicts(db, [row.id for row in rows])
    return {
        "security": _security_json(security),
        "summary": summary,
        "checkpoints": [_checkpoint_json(row, verdicts) for row in rows],
        "version": versions[0].version if versions else None,
        "previous_version": versions[1].version if len(versions) == 2 else None,
        "diff": diff,
    }


@app.patch("/api/checkpoints/{checkpoint_id}")
def update_checkpoint(checkpoint_id: int, payload: CheckpointUpdate, db: DbSession):
    row = db.get(Checkpoint, checkpoint_id)
    if row is None:
        raise HTTPException(404, "跟踪项不存在")
    try:
        resolve_checkpoint(db, row, payload.status, payload.note)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    result = _checkpoint_json(row, judgment_verdicts(db, [row.id]))
    status_label = framework_events.CHECKPOINT_STATUS_LABELS.get(
        payload.status, payload.status
    )
    _safe_event(
        db,
        "checkpoint_judge",
        title=f"判断点{status_label}：{(row.text or '').strip()}",
        security_id=row.security_id,
        ref_type="checkpoint",
        ref_id=row.id,
        detail={
            "status": payload.status,
            "kind": row.kind,
            "note": (payload.note or "")[:200],
        },
    )
    return result





class AlertHandledUpdate(BaseModel):
    handled: bool = True


@app.patch("/api/alerts/{alert_id}")
def update_alert_handled(alert_id: int, payload: AlertHandledUpdate, db: DbSession):
    """标记/撤销"已处理"。信号看过了就该能收起来，否则列表只会越积越长。"""
    alert = db.get(Alert, alert_id)
    if alert is None:
        raise HTTPException(404, "告警不存在")
    row = db.get(AlertAck, alert_id)
    if payload.handled and row is None:
        db.add(AlertAck(alert_id=alert_id))
    elif not payload.handled and row is not None:
        db.delete(row)
    db.commit()
    return _alert_json(db, alert, db.get(AlertAck, alert_id))


@app.get("/api/signals/pending")
def signal_pending(db: DbSession):
    """待办：所有还没处理的信号 + 盯的盘子多大。

    没有信号时 items 是空数组，watching 仍然给全 —— 空待办和新装的系统
    在页面上必须长得不一样。
    """
    return {"items": pending_signals(db), "watching": watching_summary(db)}


@app.post("/api/signals/scan", dependencies=[Depends(auth.require_owner)])
def signal_scan():
    """手动扫一次信号：算出穿过我这条线的票，写库并推一条飞书（仅主人触发）。"""
    return {"detail": scan_valuation_signals(settings)}


@app.get("/api/securities/{security_id}/brief")
def security_brief_view(security_id: int, db: DbSession):
    """初判用的体检数据：一个请求、不调模型，够决定要不要花两小时深研。"""
    security = db.get(Security, security_id)
    if security is None:
        raise HTTPException(404, "股票不存在")
    return security_brief(db, security)


def _security_or_404(db: DbSession, security_id: int) -> Security:
    security = db.get(Security, security_id)
    if security is None:
        raise HTTPException(404, "股票不存在")
    return security


@app.get("/api/securities/{security_id}/returns")
def security_returns_view(security_id: int, db: DbSession):
    """周期表现：十个区间涨幅，日线算短中期 + 月线算长周期，缺数据为 null。"""
    return security_returns(_security_or_404(db, security_id))


@app.get("/api/securities/{security_id}/stats")
def security_stats_view(security_id: int, db: DbSession):
    """关键统计：估值 / 盈利 / 成长 / 规模四组 24 格，缺数据为 null。"""
    return security_stats(db, _security_or_404(db, security_id))


@app.get("/api/securities/{security_id}/financials")
def security_financials_view(security_id: int, db: DbSession):
    """财务摘要：年报旧 → 新（最多 6 期）+ 最新报告期 + detail（指标 / 三表全历史）。"""
    return security_financials(_security_or_404(db, security_id))


@app.get("/api/securities/{security_id}/peers")
def security_peers_view(security_id: int, db: DbSession):
    """同行比较：同市场同行业一级分类，按总市值取前 10（不含自己）。"""
    return security_peers(db, _security_or_404(db, security_id))


@app.post("/api/monitor", dependencies=[Depends(auth.require_owner)])
def trigger_monitor(tasks: BackgroundTasks):
    """手动触发公告监控（会发外发通知的全局流水线，仅主人）。"""
    tasks.add_task(monitor_all, settings)
    return {"ok": True, "message": "监控任务已开始"}


# 筛选面板目前只有两个市场：A 股和港股。指标目录、股票池、默认条件都按市场分开。
ScreenMarket = Literal["A", "HK"]


class ScreenFilterRequest(BaseModel):
    market: ScreenMarket = "A"
    conditions: list[dict[str, Any]]
    logic: Literal["and", "or"] = "and"
    sort: str = "total_yield_pct"
    descending: bool = True
    limit: int = DEFAULT_LIMIT
    # 至少命中几条我自己的口径：0 = 不卡这一道
    min_hits: int = 0


class ScreenMoversRequest(BaseModel):
    market: ScreenMarket = "A"
    list: str = "gainers"
    limit: int = MOVERS_LIMIT_DEFAULT


@app.get("/api/market/official-indexes")
def market_official_indexes(db: DbSession):
    """找股页顶部「官方指数对照」：六条官方指数点位、区间涨跌与银行 / 四大行权重。"""
    return index_reference.snapshot(db=db)


@app.get("/api/screener/metrics")
def screener_metrics(market: ScreenMarket = "A"):
    """某个市场筛选能用的指标、运算符和默认条件。"""
    return {
        "market": market,
        "metrics": metric_catalog(market),
        "operators": [{"op": op, "label": OPERATOR_LABELS[op]} for op in OPERATORS],
        "defaults": default_conditions(market),
        "default_sort": default_sort(market),
        "research_presets": research_presets(market),
    }


@app.get("/api/screener/panel")
def screener_panel_state(market: ScreenMarket = "A"):
    """面板拉数进度。A 股首次拉全市场要一分多钟，所以单独给一个轮询口。"""
    return panel_state(market)


@app.post("/api/screener/panel")
def screener_panel_start(refresh: bool = False, market: ScreenMarket = "A"):
    """后台重拉面板。已在拉就不重复起；refresh=1 时即使没过期也重拉。"""
    return start_panel_build(refresh=refresh, market=market)


@app.post("/api/screener/filter")
def screener_filter(payload: ScreenFilterRequest, db: DbSession):
    """在已拉好的面板上按条件筛选。纯计算，改条件立刻回。

    面板还没拉好就返回 202 和当前状态，页面去轮询 /api/screener/panel，
    不在这里干等一分多钟——那样网关早就超时了。
    """
    panel = current_panel(payload.market)
    if panel is None:
        return JSONResponse(
            status_code=202,
            content={
                "ready": False,
                "state": start_panel_build(market=payload.market),
            },
        )
    frame = panel[0]
    # ST 和退市股不可交易：推荐那一路也是先挡掉的，别在这里冒出来
    if "name" in frame.columns:
        names = frame["name"].fillna("").astype(str)
        frame = frame[
            ~(names.str.upper().str.contains("ST") | names.str.contains("退"))
        ]
    # 标了 REIT 的标的只走「按假设算账」，不进股票筛选结果
    frame = drop_reit_frame(frame, session=db, market=payload.market)
    # 我自己的口径命中数：卡片上要显示命中几条，也能按命中数卡一道门槛
    criteria = list_criteria(db, enabled_only=True)
    if criteria:
        frame = criteria_score_panel(frame, criteria)
    else:
        frame = frame.assign(score=0, total=0, hits="")
    if payload.min_hits > 0:
        frame = frame[frame["score"] >= payload.min_hits]
    # 风格分：卡片右上角的「像谁」——和推荐那一路用的是同一套画像
    profile = style.load_profile(db)
    samples = profile.get("samples") or []
    sort = payload.sort
    if sort not in frame.columns or frame[sort].isna().all():
        # 这列整列没数（三年分位要靠估值库）：退到市净率，便宜的排前面
        if "pb" in frame.columns:
            sort = "pb"
    try:
        result = apply_filters(
            frame,
            payload.conditions,
            logic=payload.logic,
            sort=sort,
            descending=payload.descending,
            # 一次最多回 500 行：面板有五千多只，全放出去是几 MB 的 JSON
            limit=min(max(1, payload.limit), 500),
            market=payload.market,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    result.update(panel[1])
    result["ready"] = True
    result["state"] = panel_state(payload.market)
    # 风格分只算筛出来的这些行：全市场五千多行逐行算要十几秒，等不起
    if samples and result["items"]:
        small = pd.DataFrame(result["items"])
        scored = style.score_panel(
            small, samples, profile.get("negatives") or [], payload.market
        )
        for record, score, match in zip(
            result["items"], scored["style_score"], scored["style_match"], strict=True
        ):
            record["style_score"] = score
            record["style_match"] = match
    return result


@app.post("/api/screener/movers")
def screener_movers(payload: ScreenMoversRequest, db: DbSession):
    """市场榜单：按固定字段排序看全市场前 N 只，纯计算，不跑口径与风格分。

    面板还没拉好同样返回 202 让页面轮询；有缓存（可能已过期）就直接出，
    需要最新数据时页面先调 /api/screener/panel?refresh=true 再重拉。
    """
    if payload.list not in MOVERS:
        raise HTTPException(400, f"没有「{payload.list}」这个榜单")
    panel = current_panel(payload.market)
    if panel is None:
        return JSONResponse(
            status_code=202,
            content={
                "ready": False,
                "state": start_panel_build(market=payload.market),
            },
        )
    frame = panel[0]
    # 与自定义筛选同一条范围：ST 和退市股不出现在榜单里
    if "name" in frame.columns:
        names = frame["name"].fillna("").astype(str)
        frame = frame[
            ~(names.str.upper().str.contains("ST") | names.str.contains("退"))
        ]
    frame = drop_reit_frame(frame, session=db, market=payload.market)
    result = rank_panel(
        frame, payload.list, market=payload.market, limit=payload.limit
    )
    result.update(panel[1])
    result["ready"] = True
    result["list"] = payload.list
    result["state"] = panel_state(payload.market)
    return result


MAX_PRESETS = 20


class ScreenPresetCreate(BaseModel):
    name: str
    market: ScreenMarket = "A"
    conditions: list[dict[str, Any]]
    logic: Literal["and", "or"] = "and"
    sort: str = "total_yield_pct"
    descending: bool = True


def _preset_json(row: ScreenPreset) -> dict[str, Any]:
    payload = row.payload or {}
    return {
        "id": row.id,
        "name": row.name,
        # 存下来的时候还没有市场这一项的老预设都是 A 股
        "market": payload.get("market", "A"),
        "conditions": payload.get("conditions", []),
        "logic": payload.get("logic", "and"),
        "sort": payload.get("sort", "total_yield_pct"),
        "descending": bool(payload.get("descending", True)),
        "created_at": row.created_at.isoformat() if row.created_at else "",
    }


@app.get("/api/screener/presets")
def screen_preset_list(db: DbSession):
    """保存下来的筛选条件，新的在前。"""
    rows = db.scalars(select(ScreenPreset).order_by(ScreenPreset.id.desc())).all()
    return {"items": [_preset_json(row) for row in rows]}


@app.post("/api/screener/presets")
def screen_preset_create(payload: ScreenPresetCreate, db: DbSession):
    """把当前这套条件存下来。条件过的是和筛选同一套校验，筛不了的条件也存不进库。"""
    name = payload.name.strip()
    if not name:
        raise HTTPException(400, "先给这套条件起个名字")
    if len(name) > 40:
        raise HTTPException(400, "名字太长了，40 个字以内")
    try:
        conditions = validate_conditions(payload.conditions, payload.market)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if payload.sort not in catalog_of(payload.market)[1]:
        raise HTTPException(400, f"没有「{payload.sort}」这个指标，不能按它排序")
    if db.scalar(select(func.count()).select_from(ScreenPreset)) >= MAX_PRESETS:
        raise HTTPException(400, f"最多存 {MAX_PRESETS} 套，先删掉不用的")
    row = ScreenPreset(
        name=name,
        payload={
            "market": payload.market,
            "conditions": conditions,
            "logic": payload.logic,
            "sort": payload.sort,
            "descending": payload.descending,
        },
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _preset_json(row)


@app.delete("/api/screener/presets/{preset_id}")
def screen_preset_delete(preset_id: int, db: DbSession):
    row = db.get(ScreenPreset, preset_id)
    if row is None:
        raise HTTPException(404, "这套条件已经不在了")
    db.delete(row)
    db.commit()
    return {"ok": True}


@app.get("/api/daily-screen/overview")
def daily_screen_overview_api(db: DbSession):
    """每日筛选（L1 规则筛）的规则清单与各规则/市场最新命中数（今天页摘要用）。"""
    return daily_screen_overview(db)


@app.get("/api/daily-screen")
def daily_screen_list(
    db: DbSession,
    rule: str = "dividend",
    market: ScreenMarket = "A",
    limit: int = 20,
    offset: int = 0,
):
    """找股页「每日筛选」：某条规则在某市场的最新命中，默认前 20、可展开全部。"""
    try:
        return daily_screen_list_hits(
            db, rule=rule, market=market, limit=limit, offset=offset
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/industries")
def industries(db: DbSession, market: ScreenMarket = "A"):
    """赛道清单：有哪些行业、各有多少成分股、还差多少没归类。"""
    return industry_catalog(db, market)


@app.get("/api/industries/candidates")
def industry_candidates(
    db: DbSession,
    market: ScreenMarket = "A",
    level1: str = "",
    level2: str = "",
    limit: int = 800,
):
    """候选池：这个赛道的成分股 ∩ 面板现有指标。不新造口径，面板没拉好就回 building。

    limit 默认给到 800：最大的赛道（港股非必需性消费）有 508 只，
    砍到 200 会让用户以为这个赛道只有 200 只，另外三百只根本翻不到。
    """
    if not level1.strip():
        raise HTTPException(400, "先选一个赛道")
    return candidate_pool(db, market, level1.strip(), level2.strip(), limit)


@app.get("/api/sector-plans")
def sector_plan_list(db: DbSession, market: str = ""):
    """赛道计划：判断、关注点、进度、复盘结论。"""
    return {"items": list_plans(db, market or None)}


class SectorPlanCreate(BaseModel):
    market: Literal["A", "HK"] = "A"
    level1: str
    level2: str = ""
    thesis: str = ""
    focus: str = ""
    status: str = "watch"


@app.post("/api/sector-plans")
def sector_plan_create(payload: SectorPlanCreate, db: DbSession):
    try:
        return create_plan(
            db,
            market=payload.market,
            level1=payload.level1,
            level2=payload.level2,
            thesis=payload.thesis,
            focus=payload.focus,
            status=payload.status,
        )
    except PlanError as exc:
        raise HTTPException(400, str(exc)) from exc
    # 赛道判断也要变成判断对象，深研时才能带上赛道的看法
    sync_sector_claims(db)


class SectorPlanUpdate(BaseModel):
    thesis: str | None = None
    focus: str | None = None
    status: str | None = None
    review_note: str | None = None


@app.patch("/api/sector-plans/{plan_id}")
def sector_plan_update(plan_id: int, payload: SectorPlanUpdate, db: DbSession):
    try:
        return update_plan(
            db,
            plan_id,
            thesis=payload.thesis,
            focus=payload.focus,
            status=payload.status,
            review_note=payload.review_note,
        )
    except PlanNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except PlanError as exc:
        raise HTTPException(400, str(exc)) from exc
    sync_sector_claims(db)


@app.delete("/api/sector-plans/{plan_id}")
def sector_plan_delete(plan_id: int, db: DbSession):
    try:
        delete_plan(db, plan_id)
    except PlanNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    sync_sector_claims(db)
    return {"ok": True}


@app.get("/api/criteria")
def criteria_list(db: DbSession):
    """我的口径：按我的风格给全市场打分用的标签，可改阈值、可关。"""
    # 补一遍默认标签：新增的口径会出现在列表里，已有的不动
    seed_defaults(db)
    return {
        "items": [criterion_json(row) for row in list_criteria(db)],
        # 攒够次数的同类理由会在这里给一条建议：只建议，改不改是我的事
        "suggestions": framework_review.visible_criteria_suggestions(db),
    }


class CriterionUpdate(BaseModel):
    value: float | None = None
    enabled: bool | None = None
    op: str | None = None


@app.patch("/api/criteria/{criterion_id}")
def criterion_update(criterion_id: int, payload: CriterionUpdate, db: DbSession):
    """改一条口径。真的变了就顺手把今天的推荐重扫一遍，不等 18:10。"""
    row = db.get(Criterion, criterion_id)
    before = criterion_json(row) if row is not None else None
    try:
        updated = update_criterion(
            db,
            criterion_id,
            value=payload.value,
            enabled=payload.enabled,
            op=payload.op,
        )
    except CriterionNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except CriterionError as exc:
        raise HTTPException(400, str(exc)) from exc
    # 值没变就不重扫：把同一个阈值又提交一遍，不该换来一次全市场面板
    changed = before is None or any(
        before[field] != updated[field] for field in ("value", "enabled", "op")
    )
    if changed:
        rescan = request_rescan(markets_to_rescan(db))
        only_toggle = before is not None and all(
            before[field] == updated[field] for field in ("value", "op")
        )
        if only_toggle:
            title = f"{'启用' if updated['enabled'] else '停用'}口径：{updated['label']}"
        else:
            title = f"改口径：{updated['label']}"
        _safe_event(
            db,
            "criterion_change",
            title=title,
            ref_type="criterion",
            ref_id=criterion_id,
            detail={
                "label": updated["label"],
                "value": updated["value"],
                "op": updated["op"],
                "enabled": updated["enabled"],
                "before": before,
            },
        )
    else:
        rescan = {"started": False, "queued": False}
    return {**updated, "rescan": rescan}


@app.post("/api/sentinel/scan", dependencies=[Depends(auth.require_owner)])
def sentinel_scan(db: DbSession, market: str = "A", limit: int = 50):
    """手动重扫全市场口径（全局任务，仅主人）；和改完口径后的重扫走同一条路。"""
    result = request_rescan((market,), limit=limit)
    return {
        "ok": True,
        **result,
        "message": f"{market} 口径打分已{'开始' if result['started'] else '排队'}",
    }


@app.get("/api/sentinel/scan/status")
def sentinel_scan_status():
    """今天页据此判断要不要提示「正在重新扫描」。"""
    return scan_status()


@app.get("/api/sentinel/candidates")
def sentinel_candidates(
    db: DbSession,
    scan_date: str = "",
    market: str = "",
    limit: int = 50,
    offset: int = 0,
    mode: str = "agent",
):
    """今天的候选，一页一页给。

    mode=agent：智能体推荐，按像不像我买过的排；
    mode=criteria：用户自己筛的那条路，只看命中我口径的。
    带上 total：页面要显示「已显示 N / 共 M」，翻页器也要知道有几页。
    """
    return candidates_page(
        db, scan_date=scan_date, market=market, limit=limit, offset=offset, mode=mode
    )


class SentinelFeedbackIn(BaseModel):
    market: str
    code: str
    action: str
    reason: str = ""
    name: str = ""
    industry: str = ""
    price: float | None = None
    scan_date: str = ""
    # 我自己补的一句话：只有事实和判断，不写买卖建议
    text: str = ""
    # 当时那票的特征快照：记下来才知道我否的是一只什么样的票
    snapshot: dict[str, Any] = {}


@app.post("/api/sentinel/feedback")
def sentinel_feedback(payload: SentinelFeedbackIn, db: DbSession):
    """我对一张候选卡的表态：深研，或者不对 + 一个理由。

    说「不对」时除了记当前状态（这只票 / 这个行业往后排），
    还留一条历史：我说的原话、当时那票长什么样。
    """
    reason = payload.reason
    if payload.action == "dismiss" and reason not in FEEDBACK_REASONS:
        # 只写一句话也收：记成「other」——这只照样 30 天不再出现，原话进档案。
        # 理由只认事实分类，判断（「看空」）不能当理由存下来。
        if not payload.text.strip():
            raise HTTPException(400, "说一句话或者选个理由")
        reason = "other"
    try:
        result = record_feedback(
            db,
            market=payload.market,
            code=payload.code,
            action=payload.action,
            reason=reason,
            name=payload.name,
            industry=payload.industry,
            price=payload.price,
            scan_date=payload.scan_date,
        )
    except FeedbackError as exc:
        raise HTTPException(400, str(exc)) from exc
    if payload.action == "dismiss":
        record_note(
            db,
            market=payload.market,
            code=payload.code,
            name=payload.name,
            industry=payload.industry,
            reason=reason,
            text=payload.text,
            snapshot=payload.snapshot,
            source="candidate",
        )
    _safe_snapshot(
        lambda: record_judgment(
            db,
            trigger="candidate",
            action=payload.action,
            market=payload.market,
            code=payload.code,
            name=payload.name,
            reason=reason,
            text=payload.text,
            fallback=payload.snapshot,
        )
    )
    return result


class PreferenceNoteIn(BaseModel):
    active: bool = True


@app.get("/api/preferences/profile")
def preferences_profile(db: DbSession):
    """偏好档案：系统当前按什么在挑，加上我说过的每一句。"""
    payload = preference_profile(db)
    # 证据另算一张表：哪些维度真的分得开我买的和全市场。style 先留着，排序还没切过去
    payload["evidence"] = evidence_latest(db, limit=10)
    # 灰度回放：新的证据分和旧打分，把同一批买入各排到第几（今天页的顺序没动）
    payload["replay"] = ranking_latest(db)
    return payload


@app.get("/api/evidence")
def evidence_view(db: DbSession):
    """这一版证据的全部维度：画像页之外，排查时也能直接看全。"""
    return evidence_latest(db)


@app.patch("/api/preferences/notes/{note_id}")
def preferences_note_update(note_id: int, payload: PreferenceNoteIn, db: DbSession):
    """停用或恢复一条我说过的话。停用不是删除：留着，只是不再采用。"""
    try:
        result = set_note_active(db, note_id, payload.active)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    label = str(result.get("name") or result.get("code") or "我的表态").strip()
    _safe_event(
        db,
        "preference_active",
        title=f"{'启用' if result.get('active') else '停用'}偏好：{label}",
        ref_type="pref_note",
        ref_id=note_id,
        detail={"active": result.get("active"), "text": (result.get("text") or "")[:200]},
    )
    return result


class MemoryDocumentIn(BaseModel):
    content: str = ""


class MemoryCorrectionIn(BaseModel):
    quote: str = ""
    content: str = ""
    date: str = ""


@app.post("/api/preferences/document/correction")
def preferences_document_correction(payload: MemoryCorrectionIn, db: DbSession):
    """记忆纠正确认卡点「确认写入」：把纠正写进「偏好与纠正」并留历史可回滚。"""
    try:
        return save_memory_correction(
            db,
            quote=payload.quote,
            content=payload.content,
            date=payload.date,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/preferences/document")
def preferences_document_get(db: DbSession):
    """记忆文档：一份可编辑的文本。没保存过时返回按现有记忆拼出的初始内容。"""
    return read_memory_document(db)


@app.put("/api/preferences/document")
def preferences_document_save(payload: MemoryDocumentIn, db: DbSession):
    """保存记忆文档：覆盖正文，并在历史版本里留一份。"""
    try:
        return save_memory_document(db, payload.content)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/preferences/document/refresh")
def preferences_document_refresh(db: DbSession):
    """立即整理记忆：把持仓、交易、自选等事实合并进文档；结果补记进智能体活动。"""
    try:
        result = activity.record_manual_run(
            db,
            "memory_maintenance",
            lambda: refresh_memory(db, settings=settings),
            activity.describe_memory_result,
        )
    except MemoryMaintenanceError as exc:
        raise HTTPException(502, str(exc)) from exc
    skipped = str(result.get("skipped") or "")
    if skipped == "no-key":
        raise HTTPException(409, "还没配置研究模型：到设置 → 连接里配好模型服务后再整理记忆")
    if skipped == "busy":
        raise HTTPException(409, "正在整理记忆，请稍等")
    if skipped == "conflict":
        raise HTTPException(409, "整理期间记忆被修改过，请再试一次")
    document = result.get("document") or read_memory_document(db)
    return {
        **document,
        "updated": bool(result.get("updated")),
        "skipped": skipped,
        "change_summary": str(result.get("change_summary") or ""),
    }


@app.get("/api/preferences/document/revisions")
def preferences_document_revisions(db: DbSession):
    """记忆文档的历史版本列表（最近的在最前）。"""
    return {"items": list_memory_revisions(db)}


@app.get("/api/preferences/document/revisions/{revision_id}")
def preferences_document_revision(revision_id: int, db: DbSession):
    """某一个历史版本的完整正文。"""
    try:
        return get_memory_revision(db, revision_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.post("/api/preferences/document/revisions/{revision_id}/restore")
def preferences_document_restore(revision_id: int, db: DbSession):
    """恢复到某个历史版本：旧内容复制成一条新版本，历史不删。"""
    try:
        return restore_memory_revision(db, revision_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/sentinel/echo")
def sentinel_echo(db: DbSession):
    """回音：上次推的票、我否掉的票，后来怎样了。"""
    return list_echo(db)



class TradeRecordIn(BaseModel):
    market: str = "A"
    code: str
    side: str
    trade_date: str
    price: float | None = None
    shares: float | None = None
    fee: float | None = None
    reason: str = ""
    name: str = ""
    # 训练场模拟：account=sim 时校验 100 股 / T+1 / 资金，自动算费并抓快照
    account: str = "real"
    reason_tag: str = ""
    horizon: str = ""
    invalidation: str = ""


@app.post("/api/trades")
def trade_record(payload: TradeRecordIn, db: DbSession):
    """手动记一笔：我决定买了/卖了，只记事实。"""
    if payload.account not in ("real", "sim"):
        raise HTTPException(400, "账户只能是 real 或 sim")
    if payload.account == ACCOUNT_SIM:
        try:
            result = record_sim_trade(
                db,
                market=payload.market,
                code=payload.code,
                side=payload.side,
                trade_date=payload.trade_date,
                price=payload.price,
                shares=payload.shares,
                reason=payload.reason,
                name=payload.name,
                reason_tag=payload.reason_tag,
                horizon=payload.horizon,
                invalidation=payload.invalidation,
            )
        except (TrainingError, TradeImportError) as exc:
            raise HTTPException(400, str(exc)) from exc
        _trade_event(db, "trade_add", "记一笔交易", result, ACCOUNT_SIM)
        return result
    try:
        result = record_trade(
            db,
            market=payload.market,
            code=payload.code,
            side=payload.side,
            trade_date=payload.trade_date,
            price=payload.price,
            shares=payload.shares,
            fee=payload.fee,
            reason=payload.reason,
            name=payload.name,
        )
    except TradeImportError as exc:
        raise HTTPException(400, str(exc)) from exc
    _safe_snapshot(
        lambda: record_trade_judgment(
            db,
            market=result["market"],
            code=result["code"],
            name=result["name"],
            side=result["side"],
            trade_date=result["trade_date"],
            price=result["price"],
            reason=result["reason"],
        )
    )
    _trade_event(db, "trade_add", "记一笔交易", result, "real")
    return result


class TradeUpdateIn(BaseModel):
    side: str
    trade_date: str
    price: float | None = None
    shares: float | None = None
    fee: float | None = None
    reason: str = ""
    reason_tag: str | None = None
    horizon: str | None = None
    invalidation: str | None = None


@app.patch("/api/trades/{trade_id}")
def trade_update(trade_id: int, payload: TradeUpdateIn, db: DbSession):
    """改一笔手动记录的交易：股票不变，只改事实。"""
    row = db.get(Trade, trade_id)
    account = (row.account or "real") if row is not None else "real"
    if row is not None and row.account == ACCOUNT_SIM:
        try:
            result = update_sim_trade(
                db,
                trade_id,
                side=payload.side,
                trade_date=payload.trade_date,
                price=payload.price,
                shares=payload.shares,
                reason=payload.reason,
                reason_tag=payload.reason_tag,
                horizon=payload.horizon,
                invalidation=payload.invalidation,
            )
        except TradeNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except (TradeImportError, TradeNotManual, TrainingError) as exc:
            raise HTTPException(400, str(exc)) from exc
        _trade_event(db, "trade_update", "改交易", result, ACCOUNT_SIM)
        return result
    try:
        result = update_trade(
            db,
            trade_id,
            side=payload.side,
            trade_date=payload.trade_date,
            price=payload.price,
            shares=payload.shares,
            fee=payload.fee,
            reason=payload.reason,
        )
    except TradeNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except (TradeImportError, TradeNotManual) as exc:
        raise HTTPException(400, str(exc)) from exc
    _trade_event(db, "trade_update", "改交易", result, account)
    return result


@app.delete("/api/trades/{trade_id}")
def trade_delete(trade_id: int, db: DbSession):
    """删掉一笔手动记录的交易：导入的流水不能删。"""
    row = db.get(Trade, trade_id)
    account = (row.account or "real") if row is not None else "real"
    subject = _event_subject(row.name if row else "", row.code if row else "")
    market = row.market if row else ""
    code = row.code if row else ""
    side = row.side if row else ""
    if row is not None and row.account == ACCOUNT_SIM:
        try:
            result = delete_sim_trade(db, trade_id)
        except TradeNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except (TradeImportError, TradeNotManual, TrainingError) as exc:
            raise HTTPException(400, str(exc)) from exc
    else:
        try:
            result = delete_trade(db, trade_id)
        except TradeNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except TradeNotManual as exc:
            raise HTTPException(400, str(exc)) from exc
    account_label = "模拟" if account == ACCOUNT_SIM else "实盘"
    _safe_event(
        db,
        "trade_delete",
        title=f"删交易：{_event_side(side)} {subject}（{account_label}）",
        security_id=_security_id_of(db, market, code),
        ref_type="trade",
        ref_id=trade_id,
        detail={"account": account, "side": side, "market": market, "code": code},
    )
    return result


@app.get("/api/trades")
def trade_list(db: DbSession, limit: int = 200, account: str = "real"):
    """我的交易记录，最近的在前。account=sim 看训练场模拟成交。"""
    if account not in ("real", "sim"):
        raise HTTPException(400, "账户只能是 real 或 sim")
    return {"items": list_trades(db, limit=limit, account=account)}


@app.get("/api/positions")
def position_list(db: DbSession):
    """当前持仓：按投入金额排。"""
    return {"items": positions(db)}


class SimAccountIn(BaseModel):
    initial_cash: float | None = None


@app.get("/api/training/account")
def training_account(db: DbSession):
    """训练场模拟账户汇总：资产卡 + 持仓 + 费率 + 样本进度。"""
    return account_summary(db)


@app.post("/api/training/account")
def training_account_create(payload: SimAccountIn, db: DbSession):
    """首次创建模拟账户：初始资金默认 100 万，建户后不可改。"""
    try:
        return create_sim_account(db, payload.initial_cash)
    except TrainingAccountExists as exc:
        raise HTTPException(409, str(exc)) from exc
    except TrainingError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/training/quote")
def training_quote(db: DbSession, market: str = "A", code: str = ""):
    """模拟下单面板带价：现价 + 昨收 + 涨跌幅；取不到返回空价格。

    行情刷新时顺手按现价撮合这只票的挂单（失败不影响行情返回）。
    """
    if not code.strip():
        raise HTTPException(400, "代码不能为空")
    quote = lookup_quote(db, market, code)
    if quote.get("price") is not None:
        try:
            match_pending_orders(
                db,
                market=quote["market"],
                code=quote["code"],
                price_map={(quote["market"], quote["code"]): float(quote["price"])},
            )
        except Exception:  # noqa: BLE001 - 撮合失败不能拖垮行情
            logger.warning("委托撮合没跑成", exc_info=True)
    return quote


class TrainingOrderIn(BaseModel):
    market: str = "A"
    code: str
    name: str = ""
    side: str = "buy"
    price: float | None = None
    shares: float | None = None
    reason_tag: str = ""
    horizon: str = ""
    invalidation: str = ""


class TrainingOrderUpdateIn(BaseModel):
    price: float | None = None
    shares: float | None = None


@app.get("/api/training/orders")
def training_orders(db: DbSession, limit: int = 100):
    """模拟委托列表：先按现价撮合挂单，过期的自动标成已过期。"""
    return {"items": list_orders(db, limit=limit)}


@app.post("/api/training/orders")
def training_order_create(payload: TrainingOrderIn, db: DbSession):
    """下一笔限价委托：现价满足条件即成交，否则挂单等成交（当日有效）。"""
    try:
        result = create_order(
            db,
            market=payload.market,
            code=payload.code,
            side=payload.side,
            price=payload.price,
            shares=payload.shares,
            name=payload.name,
            reason_tag=payload.reason_tag,
            horizon=payload.horizon,
            invalidation=payload.invalidation,
        )
    except (TrainingError, TradeImportError) as exc:
        raise HTTPException(400, str(exc)) from exc
    _safe_event(
        db,
        "order_create",
        title=(
            f"模拟下单：{_event_side(result.get('side'))} "
            f"{_event_subject(result.get('name'), result.get('code'))}"
        ),
        security_id=_security_id_of(
            db, str(result.get("market") or ""), str(result.get("code") or "")
        ),
        ref_type="sim_order",
        ref_id=result.get("id"),
        detail={
            "side": result.get("side"),
            "price": result.get("price"),
            "shares": result.get("shares"),
            "status": result.get("status"),
        },
    )
    return result


@app.patch("/api/training/orders/{order_id}")
def training_order_update(order_id: int, payload: TrainingOrderUpdateIn, db: DbSession):
    """改单：只改挂单中的价格 / 数量。"""
    try:
        result = update_order(db, order_id, price=payload.price, shares=payload.shares)
    except TrainingOrderNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except (TrainingError, TradeImportError) as exc:
        raise HTTPException(400, str(exc)) from exc
    _safe_event(
        db,
        "order_update",
        title=f"改模拟委托：{_event_subject(result.get('name'), result.get('code'))}",
        security_id=_security_id_of(
            db, str(result.get("market") or ""), str(result.get("code") or "")
        ),
        ref_type="sim_order",
        ref_id=order_id,
        detail={
            "price": result.get("price"),
            "shares": result.get("shares"),
            "status": result.get("status"),
        },
    )
    return result


@app.post("/api/training/orders/{order_id}/cancel")
def training_order_cancel(order_id: int, db: DbSession):
    """撤单：释放冻结资金 / 可卖。"""
    try:
        result = cancel_order(db, order_id)
    except TrainingOrderNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except (TrainingError, TradeImportError) as exc:
        raise HTTPException(400, str(exc)) from exc
    _safe_event(
        db,
        "order_cancel",
        title=f"撤模拟委托：{_event_subject(result.get('name'), result.get('code'))}",
        security_id=_security_id_of(
            db, str(result.get("market") or ""), str(result.get("code") or "")
        ),
        ref_type="sim_order",
        ref_id=order_id,
        detail={"status": result.get("status")},
    )
    return result


@app.get("/api/training/kline")
def training_kline(
    db: DbSession, market: str = "A", code: str = "", days: int = 250, period: str = "day"
):
    """交易页 K 线：前复权日 / 周 / 月线；取不到返回空 bars，不挡下单。"""
    if not code.strip():
        raise HTTPException(400, "代码不能为空")
    return lookup_kline(db, market, code, days, period)


@app.get("/api/training/minute")
def training_minute(db: DbSession, market: str = "A", code: str = ""):
    """交易页分时：当日 1 分钟价格 / 均价 / 成交量；取不到返回空 points。"""
    if not code.strip():
        raise HTTPException(400, "代码不能为空")
    return lookup_minute(db, market, code)


@app.get("/api/training/summary")
def training_summary_view(db: DbSession):
    """训练小结：本地统计，不调模型。"""
    return training_summary(db)


@app.get("/api/training/rules")
def training_rules_view(db: DbSession, source: str = "sim"):
    """规则草案：待确认 / 已确认 / 不要。source=sim 模拟 / real 实盘。"""
    if source not in RULE_SOURCES:
        raise HTTPException(400, f"没有「{source}」这个来源")
    return list_rules(db, source)


@app.post("/api/training/rules/draft")
def training_rules_draft(db: DbSession, source: str = "sim"):
    """生成 0-3 条规则草案：样本不够 400，没配模型 409。"""
    if source not in RULE_SOURCES:
        raise HTTPException(400, f"没有「{source}」这个来源")
    try:
        result = draft_rules(db, source)
    except TrainingNoModel as exc:
        raise HTTPException(409, str(exc)) from exc
    except TrainingError as exc:
        raise HTTPException(400, str(exc)) from exc
    generated = int(result.get("generated") or 0)
    _safe_event(
        db,
        "rule_draft",
        title=f"生成规则草案 {generated} 条",
        ref_type="training_rule",
        detail={"generated": generated, "source": source},
    )
    return result


@app.post("/api/training/rules/{rule_id}/adopt")
def training_rule_adopt(rule_id: int, db: DbSession):
    """采纳一条规则：改口径阈值（顺带重扫）或记一条偏好规则。"""
    try:
        result = adopt_rule(db, rule_id)
    except TrainingRuleNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except TrainingRuleError as exc:
        raise HTTPException(400, str(exc)) from exc
    if result["rescan_needed"]:
        rescan = request_rescan(markets_to_rescan(db))
    else:
        rescan = {"started": False, "queued": False}
    rule = result["rule"]
    _safe_event(
        db,
        "rule_adopt",
        title=f"采纳规则：{(rule.get('text') or '').strip()}",
        ref_type="training_rule",
        ref_id=rule_id,
        detail={
            "target": rule.get("target"),
            "criterion_id": rule.get("criterion_id"),
            "suggested_value": rule.get("suggested_value"),
            "text": (rule.get("text") or "")[:200],
        },
    )
    return {**rule, "rescan": rescan}


@app.post("/api/training/rules/{rule_id}/dismiss")
def training_rule_dismiss(rule_id: int, db: DbSession):
    """不要这条规则；已确认的偏好规则也可以停用。"""
    before = db.get(TrainingRule, rule_id)
    was_adopted = before is not None and before.status == "adopted"
    try:
        result = dismiss_rule(db, rule_id)
    except TrainingRuleNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except TrainingRuleError as exc:
        raise HTTPException(400, str(exc)) from exc
    verb = "停用已采纳规则" if was_adopted else "忽略规则"
    _safe_event(
        db,
        "rule_dismiss",
        title=f"{verb}：{(result.get('text') or '').strip()}",
        ref_type="training_rule",
        ref_id=rule_id,
        detail={
            "was_adopted": was_adopted,
            "target": result.get("target"),
            "status": result.get("status"),
            "text": (result.get("text") or "")[:200],
        },
    )
    return result


@app.get("/api/profile")
def profile_view(db: DbSession):
    """我的画像：本地算出的行为事实 + 一段人话。

    这里只返回事实。画像随研究一起给模型，是另一条路（见 services）。
    """
    features = behavior_features(db)
    return {
        "features": features,
        "summary": profile_summary(features),
        "snapshot": latest_profile(db),
    }


@app.post("/api/trades/import/preview")
async def trade_import_preview(file: Annotated[UploadFile, File()]):
    """先看一眼这份流水认成了什么。不写库。"""
    data = await file.read()
    try:
        return parse_broker_file(data, file.filename or "flow.csv")
    except TradeImportError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/trades/import")
async def trade_import(db: DbSession, file: Annotated[UploadFile, File()]):
    """导入券商流水。同一行重复导入不会变成两笔。"""
    data = await file.read()
    try:
        return import_trades(db, data, file.filename or "flow.csv")
    except TradeImportError as exc:
        raise HTTPException(400, str(exc)) from exc


class McpMoneyImportIn(BaseModel):
    """投资账本的资金流水：把 MCP 返回的行原样传进来。"""

    rows: list[dict[str, Any]] = []
    source: str = "tzzb"


class McpPositionImportIn(BaseModel):
    """投资账本的持仓快照。"""

    rows: list[dict[str, Any]] = []
    as_of: str = ""
    source: str = "tzzb"


@app.post("/api/trades/import/mcp/preview")
def trade_import_mcp_preview(payload: McpMoneyImportIn):
    """先看一眼投资账本的流水认成了什么。不写库。"""
    try:
        return parse_mcp_money_history(payload.rows, source=payload.source)
    except TradeImportError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/trades/import/mcp")
def trade_import_mcp(db: DbSession, payload: McpMoneyImportIn):
    """导入投资账本的资金流水。同一行重复导入不会变成两笔。"""
    try:
        return import_mcp_trades(db, payload.rows, source=payload.source)
    except TradeImportError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/positions/import/mcp")
def position_import_mcp(db: DbSession, payload: McpPositionImportIn):
    """存一份投资账本的持仓快照。持仓以它为准。"""
    try:
        return import_mcp_positions(
            db, payload.rows, as_of=payload.as_of, source=payload.source
        )
    except TradeImportError as exc:
        raise HTTPException(400, str(exc)) from exc
@app.get("/api/claims")
def claims_list(
    db: DbSession,
    status: str = "",
    kind: str = "",
    scope_type: str = "",
    security_id: int | None = None,
    q: str = "",
    limit: int = 200,
):
    """我的判断：跨标的的判断清单，按最近更新排。"""
    return {
        "items": list_claims(
            db,
            status=status,
            kind=kind,
            scope_type=scope_type,
            security_id=security_id,
            q=q,
            limit=limit,
        )
    }


@app.get("/api/claims/{claim_id}")
def claim_detail(claim_id: int, db: DbSession):
    """一条判断的完整内容：正文、依据、失效条件、证据。"""
    row = db.get(Claim, claim_id)
    if row is None:
        raise HTTPException(404, "这条判断不存在")
    payload = claim_json(row)
    payload["evidence"] = claim_evidence(db, claim_id)
    return payload


class ClaimUpdate(BaseModel):
    status: str | None = None
    statement: str | None = None
    basis: str | None = None


@app.patch("/api/claims/{claim_id}")
def claim_update(claim_id: int, payload: ClaimUpdate, db: DbSession):
    """人工确认/否证，或直接改写判断正文。"""
    try:
        return update_claim(
            db,
            claim_id,
            status=payload.status,
            statement=payload.statement,
            basis=payload.basis,
        )
    except ClaimNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ClaimError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/claims/backfill")
def claims_backfill(db: DbSession):
    """给升级前就存在的研报补判断。每票只取最新一版，重复跑结果一样。"""
    return {"claims": backfill_claims(db), "sector": sync_sector_claims(db)}


@app.get("/api/securities/{security_id}/claims")
def security_claims(security_id: int, db: DbSession):
    """这只票上的判断：个股页的判断区。"""
    return {"items": list_claims(db, security_id=security_id)}


@app.get("/api/triggers")
def get_triggers(db: DbSession):
    triggers = list_triggers(db)
    live = live_trigger_quotes(db, triggers)
    events = list_trigger_events(db)
    acks = _event_acks_for(db, events)
    return {
        "triggers": [_trigger_json(t, live.get(t.id)) for t in triggers],
        "events": [_trigger_event_json(e, acks.get(e.id)) for e in events],
        "poll_minutes": settings.price_poll_minutes,
    }


@app.post("/api/triggers")
def post_trigger(payload: TriggerCreate, db: DbSession):
    security = db.get(Security, payload.security_id)
    if not security:
        raise HTTPException(404, "股票不存在")
    try:
        trigger = create_manual_trigger(
            db, security, payload.direction, payload.target_price, payload.note
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return _trigger_json(trigger)


@app.patch("/api/triggers/{trigger_id}")
def patch_trigger(trigger_id: int, payload: TriggerStatusUpdate, db: DbSession):
    trigger = db.get(PriceTrigger, trigger_id)
    if not trigger:
        raise HTTPException(404, "触发器不存在")
    if payload.status not in {"active", "paused", "triggered"}:
        raise HTTPException(400, "status 只能是 active / paused / triggered")
    set_trigger_status(db, trigger, payload.status)
    return _trigger_json(trigger)


class TriggerEventHandledUpdate(BaseModel):
    handled: bool = True


@app.patch("/api/trigger-events/{event_id}")
def update_trigger_event_handled(
    event_id: int, payload: TriggerEventHandledUpdate, db: DbSession
):
    """标记/撤销到价事件"已处理"：处理过的才从今天页待办里收起来。"""
    event = db.get(TriggerEvent, event_id)
    if event is None:
        raise HTTPException(404, "到价事件不存在")
    row = db.get(TriggerEventAck, event_id)
    if payload.handled and row is None:
        db.add(TriggerEventAck(event_id=event_id))
    elif not payload.handled and row is not None:
        db.delete(row)
    db.commit()
    return _trigger_event_json(event, db.get(TriggerEventAck, event_id))


@app.delete("/api/triggers/{trigger_id}")
def delete_trigger(trigger_id: int, db: DbSession):
    trigger = db.get(PriceTrigger, trigger_id)
    if trigger:
        db.delete(trigger)
        db.commit()
    return {"ok": True}


class BlockerStatusUpdate(BaseModel):
    status: str = "done"


class TodayItemStatusUpdate(BaseModel):
    status: str = "handled"


@app.get("/api/plans")
def get_plans(db: DbSession):
    """当前计划与待处理阻碍：今天页 / 设置页读取。"""
    return {"items": plans.list_plans(db), "blockers": plans.list_open_blockers(db, settings)}


@app.post("/api/plans/refresh")
def refresh_plans_now(db: DbSession):
    """立即按记忆与事实重算计划、系统/操作阻碍；结果补记进智能体活动。"""
    try:
        result = activity.record_manual_run(
            db,
            "agent_plan",
            lambda: plans.refresh_plans(db, settings=settings, force=True),
            activity.describe_plan_result,
        )
    except plans.PlanError as exc:
        raise HTTPException(502, str(exc)) from exc
    skipped = str(result.get("skipped") or "")
    if skipped == "no-key":
        raise HTTPException(409, "还没配置研究模型：到设置 → 连接里配好模型服务后再生成计划")
    if skipped == "busy":
        raise HTTPException(409, "正在生成计划，请稍等")
    return result


@app.post("/api/today/refresh")
def refresh_today_now(db: DbSession):
    """立即按今天的候选池生成今日推荐；结果补记进智能体活动。"""
    try:
        result = activity.record_manual_run(
            db,
            "today_feed",
            lambda: today_feed.refresh_today_feed(db, settings=settings, force=True),
            activity.describe_today_feed_result,
        )
    except today_feed.TodayFeedError as exc:
        raise HTTPException(502, str(exc)) from exc
    skipped = str(result.get("skipped") or "")
    if skipped == "no-key":
        raise HTTPException(409, "还没配置研究模型：到设置 → 连接里配好模型服务后再生成今日推荐")
    if skipped == "busy":
        raise HTTPException(409, "正在生成今日推荐，请稍等")
    return result


@app.patch("/api/blockers/{blocker_id}")
def patch_blocker(blocker_id: int, payload: BlockerStatusUpdate, db: DbSession):
    """处理一条阻碍：done=知道了，dismissed=不用了。"""
    try:
        return plans.resolve_blocker(db, blocker_id, payload.status)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.patch("/api/today/items/{item_id}")
def patch_today_item(item_id: int, payload: TodayItemStatusUpdate, db: DbSession):
    """对一条今日推荐表态：handled=知道了，dismissed=不用了。"""
    try:
        return today_feed.update_today_item(db, item_id, payload.status)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


class TodoFeedbackIn(BaseModel):
    target_type: str
    target_id: int
    action: str = "handled"
    reason: str = ""
    text: str = ""


@app.post("/api/todo/feedback")
def post_todo_feedback(payload: TodoFeedbackIn, db: DbSession):
    """待办页统一表态：知道了 / 不用了，不用了可选原因和一句原话。

    写 todo_feedback 留日志；带原因或原话时追加一条 PreferenceNote；
    只改当前待办状态，不做 30 天屏蔽，长期规则仍要另外确认。
    """
    try:
        return todo_feedback.record_feedback(
            db,
            target_type=payload.target_type,
            target_id=payload.target_id,
            action=payload.action,
            reason=payload.reason,
            text=payload.text,
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except todo_feedback.TodoFeedbackError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/todo/feedback/{feedback_id}/undo")
def undo_todo_feedback(feedback_id: int, db: DbSession):
    """撤销刚才的表态：恢复待办当前状态，停用关联原话（不删行）。"""
    try:
        return todo_feedback.undo_feedback(db, feedback_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.get("/api/agent-activity")
def agent_activity_overview(
    db: DbSession,
    days: int = activity.DEFAULT_DAYS,
    include_quiet: bool = False,
):
    """智能体活动：定时/手动轮次、静默折叠、产出与反馈（只读聚合）。"""
    return activity.overview(db, days=days, include_quiet=include_quiet)


class ActivityFeedbackIn(BaseModel):
    verdict: str = ""
    note: str = ""


@app.post("/api/agent-activity/{run_id}/feedback")
def post_activity_feedback(run_id: int, payload: ActivityFeedbackIn, db: DbSession):
    """给一条智能体活动表态：符合预期 / 不符合（可带一句备注）。不符合会唤醒内核。"""
    try:
        saved = activity.save_feedback(db, run_id, payload.verdict, payload.note)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if saved.get("verdict") == "unfit":
        try:
            kernel.request_wake(db, "用户反馈不符合")
        except Exception:  # noqa: BLE001 - 唤醒失败不影响反馈保存
            logger.warning("反馈后唤醒内核失败", exc_info=True)
    return saved


class AgentKernelToggleIn(BaseModel):
    enabled: bool = True


@app.get("/api/agent-kernel", dependencies=[Depends(auth.require_owner)])
def get_agent_kernel(db: DbSession):
    """常驻智能体内核概况：开关、下次醒来、今日唤醒次数与行程。"""
    return kernel.overview(db)


@app.post("/api/agent-kernel/toggle", dependencies=[Depends(auth.require_owner)])
def toggle_agent_kernel(payload: AgentKernelToggleIn, db: DbSession):
    """暂停 / 恢复常驻内核；恢复时顺便把下次醒来拨到现在。"""
    kernel.set_enabled(db, payload.enabled)
    if payload.enabled:
        kernel.request_wake(db, "恢复常驻")
    return kernel.overview(db)


@app.post("/api/agent-kernel/wake", dependencies=[Depends(auth.require_owner)])
def wake_agent_kernel(db: DbSession):
    """手动唤醒：把下次醒来拨到现在，调度器下一分钟接上。"""
    kernel.request_wake(db, "手动唤醒")
    return kernel.overview(db)


@app.post("/api/trigger-poll", dependencies=[Depends(auth.require_owner)])
def trigger_poll(tasks: BackgroundTasks):
    """手动触发价格轮询（全局流水线，仅主人）。"""
    tasks.add_task(poll_price_triggers, settings)
    return {"ok": True, "message": "价格轮询已开始"}


@app.post("/api/notify-dispatch", dependencies=[Depends(auth.require_owner)])
def notify_dispatch(tasks: BackgroundTasks):
    """手动触发通知分发（会发外发通知，仅主人）。"""
    tasks.add_task(dispatch_notifications, settings)
    return {"ok": True, "message": "通知分发已开始"}


@app.post("/api/feishu/test", dependencies=[Depends(auth.require_owner)])
def test_feishu():
    try:
        sent = FeishuNotifier(settings).send(
            "stock-person-agent 测试",
            "飞书通知连接成功。后续重要公告和周报会发送到这里。",
            settings.app_base_url,
        )
        if not sent:
            raise ValueError("尚未配置飞书：请扫码连接或填写 Webhook 地址")
        return {"ok": True}
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/feishu/status", dependencies=[Depends(auth.require_owner)])
def feishu_status():
    return integration_status(settings)


@app.post("/api/feishu/connect", dependencies=[Depends(auth.require_owner)])
def connect_feishu():
    if integration_status(settings)["connected"]:
        raise HTTPException(409, "飞书已经连接，如需更换账号请先断开")
    session = feishu_registration.start()
    return session.public()


@app.get("/api/feishu/connect/{session_id}", dependencies=[Depends(auth.require_owner)])
def feishu_connect_status(session_id: str):
    session = feishu_registration.get(session_id)
    if not session:
        raise HTTPException(404, "连接会话不存在或已经过期")
    return session.public()


@app.delete("/api/feishu/connection", dependencies=[Depends(auth.require_owner)])
def disconnect_feishu():
    feishu_registration.store.remove()
    return {"ok": True}


@app.get("/healthz", include_in_schema=False)
def healthz() -> PlainTextResponse:
    """Self-report the deployed version for health checks."""
    return PlainTextResponse(f"ok {os.getenv('PORTAL_VERSION', 'dev')}")


@app.get("/api/datasource/health")
def datasource_health(db: DbSession, live: bool = False):
    """数据源体检结果。Gatus 按这个接口探活。

    降级（主用源挂了但备用源顶上）返回 200，只有整组不可用或体检数据过期才 503，
    否则备用源顶住的时候会一直误报。live=1 会当场跑一次体检，耗时约 40 秒。
    """
    if live:
        # 手动体检会真实访问外部数据源，开启登录后只允许主人触发；Gatus 不带 live 的探活仍公开
        auth.require_owner()
        probe_datasources()
    report = datasource_status(db)
    return JSONResponse(report, status_code=200 if report["healthy"] else 503)


class SettingsUpdate(BaseModel):
    research_model: str | None = None
    research_effort: str | None = None
    model_roles: dict[str, Any] | None = None
    llm_runtime: dict[str, Any] | None = None


def _runtime_payload(runtime: Any) -> dict[str, Any]:
    return {
        "timeout_seconds": runtime.timeout_seconds,
        "max_retries": runtime.max_retries,
        "research_context_chars": runtime.research_context_chars,
    }


@app.get("/api/settings", dependencies=[Depends(auth.require_owner)])
def read_settings(db: DbSession) -> dict:
    """研究模型、按功能选模型与运行参数。模型清单来自网关，失败时退回兜底。"""
    models = available_models(settings)
    current = research_model(db, settings)
    default_profile = connections.default_llm_profile(settings)
    runtime = llm_runtime(db, settings)
    return {
        "research_model": current,
        "env_default_model": settings.ark_model,
        "models": models if current in models else [current, *models],
        "ark_configured": llm_configured(settings),
        "research_effort": research_effort(db, settings),
        "efforts": ["", *EFFORT_LEVELS],
        "undervalued_threshold_pct": settings.undervalued_threshold_pct,
        "model_roles": model_roles(db),
        "profile_options": role_profile_options(settings),
        "default_profile_id": (
            default_profile.id if default_profile else connections.LLM_ENV_PROFILE_ID
        ),
        "llm_runtime": _runtime_payload(runtime),
    }


@app.patch("/api/settings", dependencies=[Depends(auth.require_owner)])
def update_settings(payload: SettingsUpdate, db: DbSession) -> dict:
    if (
        payload.research_model is None
        and payload.research_effort is None
        and payload.model_roles is None
        and payload.llm_runtime is None
    ):
        raise HTTPException(400, "没有要改的设置")
    if payload.research_model is not None:
        name = payload.research_model.strip()
        if not name:
            raise HTTPException(400, "模型名不能为空")
        known = available_models(settings)
        if known and name not in known:
            raise HTTPException(400, f"网关没有这个模型：{name}")
        set_research_model(db, name)
    if payload.research_effort is not None:
        try:
            set_research_effort(db, payload.research_effort)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    if payload.model_roles is not None:
        try:
            set_model_roles(db, payload.model_roles, settings)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    if payload.llm_runtime is not None:
        try:
            set_llm_runtime(db, payload.llm_runtime, settings)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    runtime = llm_runtime(db, settings)
    return {
        "research_model": research_model(db, settings),
        "research_effort": research_effort(db, settings),
        "model_roles": model_roles(db),
        "llm_runtime": _runtime_payload(runtime),
        "ok": True,
    }


class OpportunityMailUpdate(BaseModel):
    enabled: bool


@app.get("/api/opportunity-mail", dependencies=[Depends(auth.require_owner)])
def read_opportunity_mail(db: DbSession) -> dict:
    """机会邮件开关、通道（脱敏）、预算与最近检查 / 降级留痕（仅主人）。"""
    return opportunity_mail.status_payload(db, settings)


@app.patch("/api/opportunity-mail", dependencies=[Depends(auth.require_owner)])
def update_opportunity_mail(payload: OpportunityMailUpdate, db: DbSession) -> dict:
    """持久化机会邮件开关（默认关闭；关闭后每天 08:00 / 17:00 检查自动跳过）。"""
    opportunity_mail.set_enabled(db, payload.enabled)
    return {"ok": True, **opportunity_mail.status_payload(db, settings)}


@app.post("/api/opportunity-mail/test", dependencies=[Depends(auth.require_owner)])
def send_opportunity_mail_test(db: DbSession) -> dict:
    """发一封明确标注【测试】的验证邮件到 alert-mail 的告警收件箱（仅主人）。"""
    result = opportunity_mail.send_test_email(db, settings)
    if not result.get("ok"):
        raise HTTPException(400, result.get("detail") or "测试邮件发送失败")
    return result


@app.get("/api/range-usage")
def range_usage_view(
    db: DbSession,
    start: str | None = None,
    end: str | None = None,
    layer: str | None = None,
    month: str | None = None,
) -> dict:
    """用量账本（range_usage）查询：按天按层返回调用次数与 token（当前账号自己的）。"""
    try:
        rows = range_usage.query_usage(
            db, start_date=start, end_date=end, layer=layer, settings=settings
        )
        summary = range_usage.usage_summary(db, month=month, settings=settings)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {
        "rows": rows,
        "summary": summary,
        "layers": list(range_usage.USAGE_LAYERS),
    }


@app.post("/api/backup", dependencies=[Depends(auth.require_owner)])
def trigger_backup():
    """手动备份：定时任务之外，想立刻留一份就点这个。"""
    try:
        return {"ok": True, **run_backup(settings)}
    except Exception as exc:  # noqa: BLE001 - 失败原因原样给用户看
        raise HTTPException(500, f"备份失败：{exc}") from exc


@app.get("/api/backup", dependencies=[Depends(auth.require_owner)])
def read_backup():
    return {"latest": latest_backup(settings), "keep": 7}


@app.get("/api/ifind/status", dependencies=[Depends(auth.require_owner)])
def ifind_status() -> dict:
    """iFinD（同花顺）接入状态：钥匙取到了没有、今天还能调多少次。

    只回状态，不回密钥本身。读一次密钥库会记一条审计，所以这口别被人轮询；
    连接中心里直接填了令牌时不走密钥库，也不会有审计记录。
    """
    token = connections.ifind_token(settings)
    if token:
        status = {
            "secret_name": "ifind-token",
            "token_file": "",
            "token_file_exists": False,
            "cached": True,
            "reachable": True,
            "has_value": True,
            "error": "",
            "source": "connection",
        }
    else:
        status = {
            **kb.secret_status(settings.kb_secret_name),
            "source": "kb" if settings.kb_mcp_url else "none",
        }
    return {
        **status,
        "daily_used": ifind.daily_used(),
        "daily_limit": settings.ifind_daily_call_limit,
        "daily_remaining": ifind.daily_remaining(),
        "base_url": settings.ifind_mcp_base_url,
    }


@app.get("/api/connections", dependencies=[Depends(auth.require_owner)])
def read_connections() -> dict:
    """所有外部连接（通知渠道 / 模型服务 / 数据源）的当前状态；不回密钥明文。"""
    return {"items": connections.list_public(settings)}


@app.put("/api/connections/{kind}", dependencies=[Depends(auth.require_owner)])
def write_connection(
    kind: str, payload: Annotated[dict[str, Any] | None, Body()] = None
) -> dict:
    try:
        item = connections.save_connection(kind, payload or {}, settings)
    except connections.ConnectionConfigError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "item": item}


@app.delete("/api/connections/{kind}", dependencies=[Depends(auth.require_owner)])
def delete_connection(kind: str) -> dict:
    try:
        item = connections.remove_connection(kind, settings)
    except connections.ConnectionConfigError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "item": item}


@app.post("/api/connections/llm/profiles", dependencies=[Depends(auth.require_owner)])
def create_llm_profile(
    payload: Annotated[dict[str, Any] | None, Body()] = None,
) -> dict:
    try:
        item = connections.save_llm_profile(None, payload or {}, settings)
    except connections.ConnectionConfigError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "item": item}


@app.put("/api/connections/llm/profiles/{profile_id}", dependencies=[Depends(auth.require_owner)])
def update_llm_profile(
    profile_id: str,
    payload: Annotated[dict[str, Any] | None, Body()] = None,
) -> dict:
    try:
        item = connections.save_llm_profile(profile_id, payload or {}, settings)
    except connections.ConnectionConfigError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "item": item}


@app.delete(
    "/api/connections/llm/profiles/{profile_id}",
    dependencies=[Depends(auth.require_owner)],
)
def delete_llm_profile(profile_id: str) -> dict:
    try:
        item = connections.remove_llm_profile(profile_id, settings)
    except connections.ConnectionConfigError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "item": item}


@app.post(
    "/api/connections/llm/profiles/{profile_id}/test",
    dependencies=[Depends(auth.require_owner)],
)
def test_llm_profile(profile_id: str) -> dict:
    ok, message = test_llm_connection(settings, profile_id=profile_id)
    if not ok:
        raise HTTPException(400, message)
    return {"ok": True, "message": message}


@app.post("/api/connections/{kind}/test", dependencies=[Depends(auth.require_owner)])
def test_connection(kind: str) -> dict:
    try:
        return connections.test_connection(kind, settings)
    except connections.ConnectionConfigError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - 网络异常原样给用户看
        raise HTTPException(400, f"连接测试失败：{exc}") from exc


@app.get("/api/framework")
def framework_get(db: DbSession):
    return framework.framework_json(db)


@app.get("/api/framework/insight")
def framework_insight_get(db: DbSession):
    """近 90 天回看：复盘差距卡 + 熟悉度指标（只读、可复算）。"""
    return framework_insight.insight_json(db)


@app.post("/api/framework/suggestions/{suggestion_id}/adopt")
def framework_suggestion_adopt(suggestion_id: str, db: DbSession):
    """采纳一条框架建议：经既有机制改真源（口径 / 训练规则 / 偏好原话）。"""
    try:
        framework_review.adopt_suggestion(db, suggestion_id)
    except framework_review.SuggestionNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except framework_review.SuggestionError as exc:
        raise HTTPException(400, str(exc)) from exc
    return framework.framework_json(db)


@app.post("/api/framework/suggestions/{suggestion_id}/dismiss")
def framework_suggestion_dismiss(suggestion_id: str, db: DbSession):
    """不要一条建议：口径建议冷却 30 天；训练场草案 / 助理候选记住不再出现。"""
    try:
        framework_review.dismiss_suggestion(db, suggestion_id)
    except framework_review.SuggestionNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except framework_review.SuggestionError as exc:
        raise HTTPException(400, str(exc)) from exc
    return framework.framework_json(db)


class AssistantChatIn(BaseModel):
    message: str
    conversation_id: int | None = None
    security_id: int | None = None
    # 从今天页某条推荐 / 计划 / 阻碍点「问助理」时带上的条目上下文
    focus_type: str | None = None
    focus_id: int | None = None


def _assistant_sse(events: Iterator[dict[str, Any]]) -> Iterator[str]:
    for event in events:
        yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


@app.get("/api/assistant/conversations")
def assistant_conversations(db: DbSession):
    return {"items": assistant.list_conversations(db)}


@app.get("/api/assistant/conversations/{conversation_id}")
def assistant_conversation(conversation_id: int, db: DbSession):
    try:
        return assistant.conversation_detail(db, conversation_id)
    except assistant.AssistantNotFound as exc:
        raise HTTPException(404, str(exc)) from exc


class AssistantConversationRenameIn(BaseModel):
    title: str = ""


@app.patch("/api/assistant/conversations/{conversation_id}")
def assistant_conversation_rename(
    conversation_id: int, payload: AssistantConversationRenameIn, db: DbSession
):
    """改会话标题：只动 title，不碰 updated_at。"""
    try:
        return assistant.rename_conversation(db, conversation_id, payload.title)
    except assistant.AssistantNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except assistant.AssistantError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.delete("/api/assistant/conversations/{conversation_id}")
def assistant_conversation_delete(conversation_id: int, db: DbSession):
    if not assistant.delete_conversation(db, conversation_id):
        raise HTTPException(404, "对话不存在")
    return {"ok": True}


class AssistantCandidateIn(BaseModel):
    text: str = ""


class AssistantMemoryIn(BaseModel):
    text: str = ""


@app.post("/api/assistant/messages/{message_id}/memory")
def assistant_message_memory(
    message_id: int, payload: AssistantMemoryIn, db: DbSession
):
    """助理回答下的「记进记忆」：把一句话追加进记忆文档并留一个历史版本。"""
    message = db.get(AssistantMessage, message_id)
    if message is None:
        raise HTTPException(404, "消息不存在")
    if message.role != "assistant":
        raise HTTPException(400, "只能对助理回答记进记忆")
    try:
        return add_assistant_memory_note(db, payload.text)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/assistant/messages/{message_id}/candidate")
def assistant_message_candidate(
    message_id: int, payload: AssistantCandidateIn, db: DbSession
):
    """助理回答下的「记进框架」：只存一条待确认候选，不改规则也不升框架版本。"""
    message = db.get(AssistantMessage, message_id)
    if message is None:
        raise HTTPException(404, "消息不存在")
    if message.role != "assistant":
        raise HTTPException(400, "只能对助理回答记候选")
    conversation_id = message.conversation_id
    try:
        candidate, created = framework_events.record_candidate(
            db, message=message, text=payload.text
        )
    except framework_events.CandidateError as exc:
        raise HTTPException(400, str(exc)) from exc
    if created:
        _safe_event(
            db,
            "framework_candidate",
            title=f"记进框架候选：{candidate['text']}",
            ref_type="framework_candidate",
            ref_id=candidate["id"],
            detail={"message_id": message_id, "conversation_id": conversation_id},
        )
    return candidate


class AssistantPermissionIn(BaseModel):
    permission: str = ""


@app.get("/api/assistant/permissions")
def assistant_permissions_list(db: DbSession):
    """已长期允许的助理权限（只列已授权的）。"""
    return {"items": assistant_permissions.list_granted(db)}


@app.post("/api/assistant/permissions")
def assistant_permissions_grant(payload: AssistantPermissionIn, db: DbSession):
    """你在权限申请卡上点「允许，长期有效」：一个权限一行写进 app_settings。"""
    try:
        return assistant_permissions.grant(db, payload.permission)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.delete("/api/assistant/permissions/{permission}")
def assistant_permissions_revoke(permission: str, db: DbSession):
    """撤销一条已授权限（不做界面，留接口手工收回）。"""
    if assistant_permissions.describe(permission) is None:
        raise HTTPException(400, "未知权限")
    return {"ok": assistant_permissions.revoke(db, permission)}


@app.post("/api/assistant/chat")
def assistant_chat(payload: AssistantChatIn, db: DbSession) -> StreamingResponse:
    """只读问答：SSE 流式返回 start → delta* →（error）→ done。"""
    try:
        turn = assistant.prepare_chat(
            db,
            settings,
            message=payload.message,
            conversation_id=payload.conversation_id,
            security_id=payload.security_id,
            focus_type=payload.focus_type,
            focus_id=payload.focus_id,
        )
    except assistant.AssistantError as exc:
        raise HTTPException(400, str(exc)) from exc
    except assistant.AssistantNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    bind = db.get_bind()
    return StreamingResponse(
        _assistant_sse(assistant.stream_events(settings, turn, bind)),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/assistant/messages/{message_id}/regenerate")
def assistant_message_regenerate(message_id: int, db: DbSession) -> StreamingResponse:
    """重新生成最后一条助理回答：覆盖原消息不新增问答行。"""
    try:
        turn = assistant.prepare_regenerate(db, settings, message_id=message_id)
    except assistant.AssistantNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except assistant.AssistantError as exc:
        raise HTTPException(400, str(exc)) from exc
    bind = db.get_bind()
    return StreamingResponse(
        _assistant_sse(assistant.stream_events(settings, turn, bind)),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/health")
@app.get("/health")
def health() -> dict:
    payload = {
        "status": "ok",
        "ark_configured": llm_configured(settings),
    }
    payload.update(
        {
            "feishu_configured": FeishuNotifier(settings).configured,
            "scheduler": settings.enable_scheduler,
            "price_poll_minutes": settings.price_poll_minutes,
        }
    )
    return payload


if (frontend_dist / "assets").exists():
    app.mount("/assets", StaticFiles(directory=frontend_dist / "assets"), name="assets")


@app.get("/{full_path:path}", include_in_schema=False)
def serve_spa(full_path: str):
    index = frontend_dist / "index.html"
    if index.exists():
        return FileResponse(index)
    return JSONResponse(
        {"message": "前端尚未构建，请运行：cd frontend && npm install && npm run build"},
        status_code=503,
    )
