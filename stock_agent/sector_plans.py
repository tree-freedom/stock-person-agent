"""赛道计划的增删改查。

一条计划记的是"这个赛道我怎么看"：判断（thesis）、关注点（focus）、进度（status）、
复盘结论（review_note）。深研和跟踪都挂在它下面，不用另开一套东西。

status 记的是研究进度，不是买卖建议：观察 / 深研中 / 已兑现 / 已否证。
"""

from __future__ import annotations

import logging

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stock_agent.database import IndustryPlan

logger = logging.getLogger(__name__)

STATUSES = ("watch", "dive", "verified", "dropped")
STATUS_LABELS = {"watch": "观察", "dive": "深研中", "verified": "已兑现", "dropped": "已否证"}
MAX_PLANS = 50
MAX_TEXT = 2000


class PlanError(ValueError):
    """赛道计划参数不对。"""


class PlanNotFound(PlanError):
    """要改的那条计划不存在。"""


def plan_json(row: IndustryPlan) -> dict[str, object]:
    return {
        "id": row.id,
        "market": row.market,
        "level1": row.level1,
        "level2": row.level2 or "",
        "thesis": row.thesis or "",
        "focus": row.focus or "",
        "status": row.status,
        "review_note": row.review_note or "",
        "created_at": row.created_at.isoformat() if row.created_at else "",
        "updated_at": row.updated_at.isoformat() if row.updated_at else "",
    }


def list_plans(db: Session, market: str | None = None) -> list[dict[str, object]]:
    rows = db.scalars(
        select(IndustryPlan).order_by(IndustryPlan.market, IndustryPlan.level1)
    ).all()
    return [plan_json(row) for row in rows if market is None or row.market == market]


def _check(level1: str, level2: str, status: str) -> tuple[str, str, str]:
    name = (level1 or "").strip()
    if not name:
        raise PlanError("先选一个赛道")
    if len(name) > 64:
        raise PlanError("赛道名太长了")
    second = (level2 or "").strip()
    if len(second) > 64:
        raise PlanError("二级名太长了")
    if status not in STATUSES:
        raise PlanError(f"状态只能是：{'、'.join(STATUSES)}")
    return name, second, status


def create_plan(
    db: Session,
    *,
    market: str,
    level1: str,
    level2: str = "",
    thesis: str = "",
    focus: str = "",
    status: str = "watch",
) -> dict[str, object]:
    name, second, state = _check(level1, level2, status)
    existing = db.scalar(
        select(IndustryPlan).where(
            IndustryPlan.market == market,
            IndustryPlan.level1 == name,
            IndustryPlan.level2 == second,
        )
    )
    if existing:
        raise PlanError("这个赛道已经有计划了，直接改那条")
    if db.scalar(select(func.count()).select_from(IndustryPlan)) >= MAX_PLANS:
        raise PlanError(f"最多 {MAX_PLANS} 条计划")
    row = IndustryPlan(
        market=market,
        level1=name,
        level2=second,
        thesis=(thesis or "").strip()[:MAX_TEXT],
        focus=(focus or "").strip()[:MAX_TEXT],
        status=state,
    )
    db.add(row)
    db.commit()
    return plan_json(row)


def update_plan(
    db: Session,
    plan_id: int,
    *,
    thesis: str | None = None,
    focus: str | None = None,
    status: str | None = None,
    review_note: str | None = None,
) -> dict[str, object]:
    row = db.get(IndustryPlan, plan_id)
    if not row:
        raise PlanNotFound("这条计划不存在")
    if status is not None and status not in STATUSES:
        raise PlanError(f"状态只能是：{'、'.join(STATUSES)}")
    if thesis is not None:
        row.thesis = thesis.strip()[:MAX_TEXT]
    if focus is not None:
        row.focus = focus.strip()[:MAX_TEXT]
    if review_note is not None:
        row.review_note = review_note.strip()[:MAX_TEXT]
    if status is not None:
        row.status = status
    db.commit()
    return plan_json(row)


def delete_plan(db: Session, plan_id: int) -> None:
    row = db.get(IndustryPlan, plan_id)
    if not row:
        raise PlanNotFound("这条计划不存在")
    db.delete(row)
    db.commit()
