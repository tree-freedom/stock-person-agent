"""研究工作台（批 5）复核提醒：到期要盯的事 / 到了下次复核日 / 失效条件被触发。

- 复用现有 alerts + alert_acks + todo_feedback：不新建消息中心；
- 每条提醒带稳定指纹（research:watch:<id>:<日期> / research:review:<项目>:<日期> /
  checkpoint:<id>:<状态>），重复跑不重复建；用户点「知道了」或「不用了」写 AlertAck；
- 后台按账号逐个跑（各自读自己的项目、资料、要盯的事），账号之间互不可见；
- 外部通知（飞书等）只给主人账号发，非主人账号只落今天页卡片，不发任何外发渠道。
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from stock_agent import thesis
from stock_agent.accounts import ROLES
from stock_agent.config import Settings, get_settings
from stock_agent.database import (
    RESEARCH_REVIEW_ALERT_PREFIX,
    RESEARCH_WATCH_ALERT_PREFIX,
    Alert,
    AuthUser,
    Checkpoint,
    JobRun,
    ResearchProject,
    ResearchWatchItem,
    Security,
    SessionLocal,
    bind_owner_scope,
    bind_user_scope,
    utcnow,
)
from stock_agent.notifier import build_notifier
from stock_agent.research import PROJECT_STATUS_LABELS

logger = logging.getLogger(__name__)

BEIJING = ZoneInfo("Asia/Shanghai")


def beijing_today() -> date:
    return datetime.now(UTC).astimezone(BEIJING).date()


def _parse_day(text: str | None) -> date | None:
    if not text:
        return None
    try:
        return date.fromisoformat(str(text)[:10])
    except ValueError:
        return None


def _alert_exists(db: Session, fingerprint: str) -> bool:
    return (
        db.scalar(select(Alert.id).where(Alert.fingerprint == fingerprint)) is not None
    )


def _security_name(db: Session, security_id: int) -> str:
    security = db.get(Security, security_id)
    return security.name if security is not None else "未知"


def _notify_alerts(
    settings: Any, alerts: list[Alert], links: dict[int, str]
) -> int:
    """主人账号才调用：飞书等渠道没配或发送失败都不影响提醒落库。"""
    if settings is None or not alerts:
        return 0
    try:
        notifier = build_notifier(settings)
        if not notifier.configured:
            return 0
    except Exception as exc:  # noqa: BLE001 - 通知初始化失败不能拖垮提醒
        logger.warning("研究复核提醒初始化通知渠道失败：%s", exc)
        return 0
    sent = 0
    for alert in alerts:
        try:
            ok = notifier.send(alert.title, alert.body, links.get(alert.id))
            alert.sent = bool(ok)
            if ok:
                sent += 1
        except Exception as exc:  # noqa: BLE001 - 单条失败不影响其余
            logger.warning("研究复核提醒推送失败 alert_id=%s：%s", alert.id, exc)
    return sent


def sync_research_reminders(
    db: Session,
    *,
    today: date | None = None,
    settings: Any = None,
    notify: bool = False,
) -> dict[str, Any]:
    """在当前账号作用域里生成复核提醒（幂等）；返回本轮新建条数。

    notify=True 仅用于主人账号；非主人账号传 False，不碰任何外发渠道。
    """
    day = today or beijing_today()
    projects = {
        row.id: row for row in db.scalars(select(ResearchProject)).all()
    }
    created: list[Alert] = []
    links: dict[int, str] = {}
    watch_count = review_count = 0

    # 1) 到期的要盯的事（已经转成判断点的交给判断点复核，不重复提醒）
    for item in db.scalars(select(ResearchWatchItem)).all():
        if item.converted_to_checkpoint:
            continue
        due = _parse_day(item.due_date)
        if due is None or due > day:
            continue
        project = projects.get(item.project_id)
        if project is None:
            continue
        fingerprint = f"{RESEARCH_WATCH_ALERT_PREFIX}{item.id}:{due.isoformat()}"
        if _alert_exists(db, fingerprint):
            continue
        name = _security_name(db, project.security_id)
        alert = Alert(
            security_id=project.security_id,
            document_id=None,
            fingerprint=fingerprint,
            level="important",
            title=f"[研究复核] {name}：要盯的事到期",
            body=(
                f"要盯的事：{item.content[:300]}\n"
                f"到期日 {due.isoformat()}\n"
                "到研究项目里核对资料和笔记；看过了点「知道了」，不用管点「不用了」。"
            ),
            created_at=utcnow(),
        )
        db.add(alert)
        db.flush()
        created.append(alert)
        watch_count += 1

    # 2) 到了下次复核日
    for project in projects.values():
        due = _parse_day(project.next_review_date)
        if due is None or due > day:
            continue
        fingerprint = (
            f"{RESEARCH_REVIEW_ALERT_PREFIX}{project.id}:{due.isoformat()}"
        )
        if _alert_exists(db, fingerprint):
            continue
        name = _security_name(db, project.security_id)
        status_label = PROJECT_STATUS_LABELS.get(project.status, project.status)
        alert = Alert(
            security_id=project.security_id,
            document_id=None,
            fingerprint=fingerprint,
            level="important",
            title=f"[研究复核] {name}：到了下次复核日",
            body=(
                f"下次复核日 {due.isoformat()}（当前状态：{status_label}）\n"
                "到研究项目里更新资料、笔记和要盯的事，必要时跑一次研报。"
            ),
            created_at=utcnow(),
        )
        db.add(alert)
        db.flush()
        created.append(alert)
        review_count += 1

    # 3) 被触发的失效条件：复用判断点提醒那一套（同指纹只建一次）
    invalidation_rows = list(
        db.scalars(
            select(Checkpoint).where(
                Checkpoint.kind == "invalidation",
                Checkpoint.status.in_(("broken", "expired")),
            )
        ).all()
    )
    if invalidation_rows:
        checkpoint_alerts = thesis.ensure_checkpoint_alerts(db, invalidation_rows)
        created.extend(checkpoint_alerts)

    db.flush()
    for alert in created:
        links[alert.id] = f"/study/{alert.security_id}" if (
            (alert.fingerprint or "").startswith("research:")
        ) else f"/security/{alert.security_id}"
    sent = 0
    if notify and settings is not None:
        sent = _notify_alerts(settings, created, links)
    db.commit()
    invalidation_count = len(created) - watch_count - review_count
    return {
        "watch": watch_count,
        "review": review_count,
        "invalidation": invalidation_count,
        "created": len(created),
        "sent": sent,
    }


def _active_users(base: Session) -> list[Any]:
    rows = list(
        base.scalars(
            select(AuthUser)
            .where(
                AuthUser.role.in_(ROLES),
                AuthUser.disabled.is_(False),
            )
            .order_by(AuthUser.id)
        ).all()
    )
    if rows:
        return rows
    return [SimpleNamespace(id=None, role="owner", username="owner")]


def run_research_reminders(settings: Settings | None = None) -> dict[str, Any]:
    """调度入口：按账号逐个同步复核提醒；非主人账号不发外部通知。"""
    settings = settings or get_settings()
    base = SessionLocal()
    try:
        users = _active_users(base)
    finally:
        base.close()
    totals = {
        "users": 0,
        "watch": 0,
        "review": 0,
        "invalidation": 0,
        "created": 0,
        "sent": 0,
        "failed": 0,
    }
    for user in users:
        db = SessionLocal()
        try:
            if getattr(user, "id", None) is not None:
                bind_user_scope(db, int(user.id))
            else:
                bind_owner_scope(db)
            result = sync_research_reminders(
                db,
                settings=settings,
                notify=getattr(user, "role", "") == "owner",
            )
            totals["users"] += 1
            for key in ("watch", "review", "invalidation", "created", "sent"):
                totals[key] += int(result.get(key) or 0)
        except Exception:  # noqa: BLE001 - 单个账号失败不影响其他账号
            totals["failed"] += 1
            logger.exception(
                "研究复核提醒失败 user=%s", getattr(user, "username", "?")
            )
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
        finally:
            db.close()

    job = SessionLocal()
    try:
        bind_owner_scope(job)
        now = utcnow()
        job.add(
            JobRun(
                job_name="research_reminders",
                status="success" if not totals["failed"] else "failed",
                detail=(
                    f"账号 {totals['users']} 个；新增提醒 {totals['created']} 条"
                    f"（要盯到期 {totals['watch']}、复核日 {totals['review']}、"
                    f"失效条件 {totals['invalidation']}）"
                    + (f"，外部通知 {totals['sent']} 条" if totals["sent"] else "")
                    + (f"；失败账号 {totals['failed']} 个" if totals["failed"] else "")
                )[:500],
                started_at=now,
                finished_at=utcnow(),
            )
        )
        job.commit()
    except Exception:  # noqa: BLE001 - 记日志失败不掩盖结果
        logger.exception("记录研究复核提醒任务失败")
        job.rollback()
    finally:
        job.close()
    return totals
