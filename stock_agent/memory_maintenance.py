"""记忆自动维护：把持仓、交易、自选、口径等事实持续合并进整篇记忆文档。

只做一件事：事实有变化时调用模型重写整篇文档，保留历史版本并可在设置页回滚。
事实没有变化就不调模型（digest 按账号存在 user_settings）；无模型密钥时安静跳过。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from stock_agent import style
from stock_agent.app_settings import resolve_llm
from stock_agent.config import Settings, get_settings
from stock_agent.connections import llm_configured
from stock_agent.criteria import FEEDBACK_REASONS, active_feedback
from stock_agent.database import (
    ACCOUNT_REAL,
    Checkpoint,
    PreferenceNote,
    Security,
    Trade,
    UserSetting,
    Watchlist,
    get_user_setting,
)
from stock_agent.framework_events import SIDE_LABELS
from stock_agent.memory_document import (
    MAX_CHARS,
    SECTIONS,
    MemoryConflict,
    ensure_sections,
    fit_sections,
    get_document,
    is_sectioned,
    save_document,
)
from stock_agent.preferences import rule_lines
from stock_agent.trades import positions

logger = logging.getLogger(__name__)

FACTS_DIGEST_KEY = "memory_facts_digest"
MAX_TRADES = 30
MAX_WATCHLIST = 50
MAX_NOTES = 50
MAX_CHECKPOINTS = 30
MAX_FACT_CHARS = 160

_lock = threading.Lock()


class MemoryMaintenanceError(RuntimeError):
    """自动整理失败（模型报错 / 输出无效）。"""


def _clip(value: Any, limit: int = MAX_FACT_CHARS) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _date(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value[:10]
    stamp = value if getattr(value, "tzinfo", None) else value.replace(tzinfo=UTC)
    return stamp.astimezone(UTC).date().isoformat()


def _today(settings: Settings) -> str:
    return datetime.now(ZoneInfo(settings.app_timezone)).date().isoformat()


def collect_facts(db: Session, settings: Settings | None = None) -> dict[str, Any]:
    """整理需要的用户事实：只读、确定性，不含会随行情飘动的现价。"""
    settings = settings or get_settings()

    held: list[dict[str, Any]] = []
    for row in positions(db):
        shares = row.get("shares")
        try:
            if shares is not None and float(shares) <= 0:
                continue
        except (TypeError, ValueError):
            pass
        held.append(
            {
                "market": row.get("market") or "",
                "code": row.get("code") or "",
                "name": row.get("name") or "",
                "shares": shares,
                "avg_cost": row.get("avg_cost"),
                "first_buy_date": row.get("first_buy_date") or "",
                "note": _clip(row.get("note"), 120),
            }
        )
        if len(held) >= MAX_TRADES:
            break

    trade_rows = db.scalars(
        select(Trade)
        .where(Trade.account == ACCOUNT_REAL)
        .order_by(Trade.trade_date.desc(), Trade.id.desc())
        .limit(MAX_TRADES)
    ).all()
    recent_trades = [
        {
            "date": row.trade_date,
            "market": row.market,
            "code": row.code,
            "name": row.name,
            "side": SIDE_LABELS.get(row.side, row.side),
            "price": row.price,
            "shares": row.shares,
            "reason": _clip(row.reason),
            "reason_tag": row.reason_tag or "",
            "horizon": _clip(row.horizon, 60),
            "invalidation": _clip(row.invalidation, 120),
        }
        for row in trade_rows
    ]

    watch_rows = db.execute(
        select(Watchlist, Security)
        .join(Security, Watchlist.security_id == Security.id)
        .where(Watchlist.active.is_(True))
        .order_by(Watchlist.added_at.desc(), Watchlist.id.desc())
        .limit(MAX_WATCHLIST)
    ).all()
    watchlist = [
        {
            "market": security.market,
            "code": security.code,
            "name": security.name,
            "industry": security.industry,
            "thesis_note": _clip(watch.thesis_note, 200),
            "added_at": _date(watch.added_at),
        }
        for watch, security in watch_rows
    ]

    note_rows = db.scalars(
        select(PreferenceNote)
        .where(PreferenceNote.active.is_(True))
        .order_by(PreferenceNote.id.desc())
        .limit(MAX_NOTES)
    ).all()
    dismissed = [
        {
            "date": _date(row.created_at),
            "market": row.market,
            "code": row.code,
            "name": row.name,
            "industry": row.industry,
            "reason": FEEDBACK_REASONS.get(row.reason, row.reason),
            "text": _clip(row.text),
            "source": row.source,
        }
        for row in note_rows
    ]

    try:
        blocked = sorted(active_feedback(db)["industries"])
    except Exception:  # noqa: BLE001 - 反馈窗口取不到不挡其他事实
        logger.warning("记忆整理取不碰行业失败", exc_info=True)
        db.rollback()
        blocked = []

    criteria = [
        {"label": item["label"], "dimension": item["dimension"], "text": item["text"]}
        for item in rule_lines(db)
    ]

    training_rules: list[dict[str, str]] = []
    try:
        from stock_agent.training import adopted_preference_rules

        training_rules = [
            {"text": row["text"], "basis": row["basis"]}
            for row in adopted_preference_rules(db)
        ]
    except Exception:  # noqa: BLE001 - 训练规则读不出来不挡其他事实
        logger.warning("记忆整理取训练规则失败")
        db.rollback()

    style_summary: list[str] = []
    style_counts: dict[str, int] = {}
    try:
        cached = style.load_profile(db)
        style_summary = [
            str(line).strip()
            for line in (cached.get("summary") or [])
            if str(line).strip()
        ][:8]
        style_counts = {
            "sample_count": len(cached.get("samples") or []),
            "negatives": len(cached.get("negatives") or []),
        }
    except Exception:  # noqa: BLE001 - 画像读不出来不挡其他事实
        logger.warning("记忆整理取交易画像失败")
        db.rollback()

    checkpoint_rows = db.execute(
        select(Checkpoint, Security)
        .join(Security, Checkpoint.security_id == Security.id)
        .where(Checkpoint.status == "open")
        .order_by(Checkpoint.id.desc())
        .limit(MAX_CHECKPOINTS)
    ).all()
    checkpoints = [
        {
            "market": security.market,
            "code": security.code,
            "name": security.name,
            "kind": checkpoint.kind,
            "text": _clip(checkpoint.text),
            "due_at": _date(checkpoint.due_at),
        }
        for checkpoint, security in checkpoint_rows
    ]

    return {
        "today": _today(settings),
        "positions": held,
        "recent_trades": recent_trades,
        "watchlist": watchlist,
        "dismissed_cards": dismissed,
        "blocked_industries": blocked,
        "criteria": criteria,
        "training_rules": training_rules,
        "style_summary": style_summary,
        "style_counts": style_counts,
        "open_checkpoints": checkpoints,
    }


def facts_digest(facts: dict[str, Any]) -> str:
    """事实摘要：只随事实变化；today 只给模型看日期，不进摘要，否则每天都会重跑。"""
    stable = {key: value for key, value in facts.items() if key != "today"}
    blob = json.dumps(stable, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def stored_digest(db: Session) -> str:
    row = get_user_setting(db, FACTS_DIGEST_KEY)
    return (row.value or "") if row is not None else ""


def _set_digest(db: Session, digest: str) -> None:
    row = get_user_setting(db, FACTS_DIGEST_KEY)
    if row is None:
        db.add(UserSetting(key=FACTS_DIGEST_KEY, value=digest))
    else:
        row.value = digest
    db.commit()


def refresh_memory(
    db: Session,
    *,
    settings: Settings | None = None,
    force: bool = False,
    client: Any = None,
) -> dict[str, Any]:
    """把事实合并进记忆文档：事实没变且非强制时跳过。

    返回 {updated, skipped, change_summary?, document}；skipped 取值：
    no-key / busy / unchanged / no-change / conflict。
    """
    settings = settings or get_settings()
    resolved = resolve_llm(db, "background", settings) if client is None else None
    if client is None and not resolved.configured:
        return {"updated": False, "skipped": "no-key", "document": get_document(db)}
    if not _lock.acquire(blocking=False):
        return {"updated": False, "skipped": "busy", "document": get_document(db)}
    try:
        base = str(get_document(db).get("content") or "")
        facts = collect_facts(db, settings)
        digest = facts_digest(facts)
        if not force and stored_digest(db) == digest:
            return {
                "updated": False,
                "skipped": "unchanged",
                "document": get_document(db),
            }
        if client is None:
            from stock_agent.agent import ArkResearchClient

            client = ArkResearchClient(
                settings,
                model=resolved.model,
                effort=resolved.effort,
                llm=resolved,
            )
        try:
            result = client.update_memory({"current_memory": base, "facts": facts})
        except (ValueError, RuntimeError) as exc:
            raise MemoryMaintenanceError(f"整理记忆失败：{exc}") from exc
        new_content = str(getattr(result, "content", "") or "").strip()
        summary = _clip(getattr(result, "change_summary", ""), 200)
        if not new_content and base.strip():
            raise MemoryMaintenanceError("模型返回了空的记忆文档，这次没有改动")
        # 按四块保留：文档已有分区或模型输出带小标题时，补全成四个固定小标题
        if is_sectioned(base) or any(f"## {name}" in new_content for name in SECTIONS):
            new_content = ensure_sections(new_content)
        if len(new_content) > MAX_CHARS:
            new_content = fit_sections(new_content, MAX_CHARS)
            summary = summary or "自动整理"
        if new_content == base.strip():
            _set_digest(db, digest)
            return {
                "updated": False,
                "skipped": "no-change",
                "document": get_document(db),
            }
        try:
            save_document(
                db,
                new_content,
                source="auto",
                summary=summary or "自动整理",
                expected=base,
            )
        except MemoryConflict:
            return {
                "updated": False,
                "skipped": "conflict",
                "document": get_document(db),
            }
        _set_digest(db, digest)
        return {
            "updated": True,
            "skipped": "",
            "change_summary": summary,
            "document": get_document(db),
        }
    finally:
        _lock.release()


def run_scheduled_refresh(settings: Settings | None = None) -> dict[str, Any]:
    """调度器入口：用独立会话跑一次，记一条 job_runs，不抛异常打断后台线程。"""
    settings = settings or get_settings()
    if not llm_configured(settings):
        return {"updated": False, "skipped": "no-key"}
    from stock_agent.database import JobRun, SessionLocal, bind_owner_scope

    db = SessionLocal()
    bind_owner_scope(db)
    run = JobRun(job_name="memory_maintenance")
    db.add(run)
    db.commit()
    run_id = run.id
    status = "success"
    detail = ""
    try:
        result = refresh_memory(db, settings=settings)
        skipped = str(result.get("skipped") or "")
        if result.get("updated"):
            summary = str(result.get("change_summary") or "").strip()
            detail = f"已更新记忆：{summary}" if summary else "已更新记忆"
        elif skipped == "unchanged":
            detail = "事实没有变化，已跳过"
        elif skipped == "no-change":
            detail = "模型判断无需修改"
        elif skipped == "conflict":
            detail = "整理期间记忆被手动修改，本轮跳过"
        elif skipped == "busy":
            detail = "已有整理在进行，本轮跳过"
        elif skipped == "no-key":
            detail = "未配置模型密钥，跳过"
        else:
            detail = skipped or "已跳过"
        return result
    except Exception as exc:  # noqa: BLE001 - 定时任务失败只记录，下一轮再试
        logger.exception("定时整理记忆失败")
        status = "failed"
        detail = str(exc)[:500]
        db.rollback()
        return {"updated": False, "skipped": "error"}
    finally:
        try:
            row = db.get(JobRun, run_id)
            if row is not None:
                row.status = status
                row.detail = detail[:500]
                row.finished_at = datetime.now(UTC)
                db.commit()
        except Exception:  # noqa: BLE001 - 记录失败不掩盖整理结果
            logger.exception("记录记忆整理任务失败")
            db.rollback()
        db.close()
