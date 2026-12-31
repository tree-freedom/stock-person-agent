from __future__ import annotations

import json
import logging
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stock_agent.database import (
    Analysis,
    Document,
    PriceTrigger,
    Security,
    SecurityUniverse,
    TriggerEvent,
    TriggerEventAck,
    Watchlist,
)
from stock_agent.models import ResearchReport, SecurityCandidate
from stock_agent.reit_registry import REIT_INDUSTRY, is_reit, is_reit_like

logger = logging.getLogger(__name__)


def upsert_security(session: Session, candidate: SecurityCandidate) -> Security:
    security = session.scalar(select(Security).where(Security.symbol == candidate.symbol))
    # 标准 REIT 行业（来自标的池同步的 REIT 组或主人手工登记）允许写入；
    # 其他 REIT 类变体（如 REITs / 中文别名）继续忽略，不能借此把普通标的改成 REIT。
    candidate_reit_like = is_reit_like(candidate.industry)
    candidate_reit = is_reit(candidate.industry)
    if security is None:
        data = candidate.model_dump()
        if candidate_reit:
            data["industry"] = REIT_INDUSTRY
        elif candidate_reit_like:
            data["industry"] = "未知"
        security = Security(**data)
        session.add(security)
    elif not is_reit(security.industry) or candidate_reit:
        security.name = candidate.name
        if candidate_reit:
            security.industry = REIT_INDUSTRY
        # 标的池里的行业大多是「未知」：不能拿占位值把库里已有的行业冲掉
        elif not candidate_reit_like:
            if candidate.industry and candidate.industry != "未知":
                security.industry = candidate.industry
            elif not security.industry:
                security.industry = candidate.industry
        security.sector_template = candidate.sector_template
    # 手工登记的 REIT 不被非 REIT 来源覆盖名字 / 行业
    session.commit()
    session.refresh(security)
    return security


def ensure_security(session: Session, *, market: str, code: str) -> Security | None:
    """按市场 + 代码找已建档标的；没有就从标的池（security_universe）补建一条。

    只认标的池里的权威代码 / 名称 / symbol，不凭空拼；标的池里也没有就返回 None，
    由调用方按「没有建档」降级。
    """
    market = (market or "").strip().upper()
    code = (code or "").strip()
    if not market or not code:
        return None
    security = session.scalar(
        select(Security).where(Security.market == market, Security.code == code)
    )
    if security is not None:
        return security
    row = session.scalar(
        select(SecurityUniverse).where(
            SecurityUniverse.market == market, SecurityUniverse.code == code
        )
    )
    if row is None or not row.symbol:
        return None
    try:
        from stock_agent import universe

        return upsert_security(session, universe.to_candidate(row))
    except Exception as exc:  # noqa: BLE001 - 建档失败只降级，不挡读路径
        logger.warning("候选建档失败 %s %s：%s", market, code, exc)
        session.rollback()
        return None


def add_to_watchlist(session: Session, security: Security, thesis_note: str = "") -> Watchlist:
    item = session.scalar(select(Watchlist).where(Watchlist.security_id == security.id))
    if item is None:
        item = Watchlist(security_id=security.id, thesis_note=thesis_note, active=True)
        session.add(item)
    else:
        item.active = True
        if thesis_note:
            item.thesis_note = thesis_note
    session.commit()
    session.refresh(item)
    return item


def list_watchlist(session: Session) -> list[Watchlist]:
    statement = (
        select(Watchlist)
        .join(Watchlist.security)
        .where(Watchlist.active.is_(True))
        .order_by(Security.market, Security.code)
    )
    return list(session.scalars(statement).all())


def next_analysis_version(session: Session, security_id: int, analysis_type: str) -> int:
    latest = session.scalar(
        select(func.max(Analysis.version)).where(
            Analysis.security_id == security_id,
            Analysis.analysis_type == analysis_type,
        )
    )
    return int(latest or 0) + 1


def save_report(
    session: Session,
    security_id: int,
    report: ResearchReport,
    model: str,
) -> Analysis:
    analysis = Analysis(
        security_id=security_id,
        analysis_type="deep_research",
        version=next_analysis_version(session, security_id, "deep_research"),
        model=model,
        data_as_of=report.data_as_of,
        payload_json=report.model_dump_json(),
    )
    session.add(analysis)
    session.commit()
    session.refresh(analysis)
    return analysis


def latest_report(session: Session, security_id: int) -> tuple[Analysis, ResearchReport] | None:
    analysis = session.scalar(
        select(Analysis)
        .where(
            Analysis.security_id == security_id,
            Analysis.analysis_type == "deep_research",
        )
        .order_by(Analysis.version.desc())
        .limit(1)
    )
    if analysis is None:
        return None
    return analysis, ResearchReport.model_validate_json(analysis.payload_json)


def find_document_by_url(session: Session, url: str) -> Document | None:
    return session.scalar(select(Document).where(Document.source_url == url))


def documents_for_research(session: Session, security_id: int, limit: int = 20) -> list[Document]:
    statement = (
        select(Document)
        .where(Document.security_id == security_id)
        .order_by(Document.published_at.desc())
        .limit(limit)
    )
    return list(session.scalars(statement).all())


def documents_pending_assessment(
    session: Session, security_id: int, since: str, limit: int = 40
) -> list[Document]:
    """窗口内还没做过变更评估的公告，按发布日倒序。

    为什么不能只看"这轮新入库的那些"：深研会先把同一只票的公告收进库，
    监控轮次再跑时 collect_documents 会因为 URL 已存在而跳过它们，
    于是这些公告永远进不了评估环节——曾出现 302 份有正文的 material 公告、
    被评估过的只有 1 份的情况。

    这里改成按"发布时间在监控窗口内 + 从未评估过"来找：
    无论这份公告是监控收的还是深研收的，都逃不掉。
    """
    assessed = select(Analysis.document_id).where(
        Analysis.analysis_type == "change_assessment",
        Analysis.document_id.is_not(None),
    )
    statement = (
        select(Document)
        .where(
            Document.security_id == security_id,
            Document.published_at >= since,
            Document.id.notin_(assessed),
            # 没有正文就评不了，也不该占着队列的名额。
            # 正文后来补上了（backfill_material_text 会去补），这里自然又能看到它。
            Document.text_content.is_not(None),
            func.trim(Document.text_content) != "",
        )
        .order_by(Document.published_at.desc(), Document.id.desc())
        .limit(limit)
    )
    return list(session.scalars(statement).all())


def documents_without_text(session: Session, security_id: int, since: str) -> list[Document]:
    """窗口内"看见过但读不出来"的公告。

    没有正文就没法评估，但数量得让人知道——否则这份公告就无声无息地
    从系统里消失了。正文后来补上的，会重新出现在待评估队列里。
    """
    statement = (
        select(Document)
        .where(
            Document.security_id == security_id,
            Document.published_at >= since,
            (Document.text_content.is_(None)) | (func.trim(Document.text_content) == ""),
        )
        .order_by(Document.published_at.desc())
    )
    return list(session.scalars(statement).all())


def mark_watchlist_checked(session: Session, item: Watchlist, at: datetime) -> None:
    item.last_checked_at = at
    session.commit()


def analysis_payload(analysis: Analysis) -> dict:
    return json.loads(analysis.payload_json)


def create_trigger(
    session: Session,
    security: Security,
    direction: str,
    target_price: float,
    note: str = "",
    source: str = "manual",
    base_price: float | None = None,
    distance_pct: float | None = None,
) -> PriceTrigger:
    trigger = PriceTrigger(
        security_id=security.id,
        direction=direction,
        target_price=target_price,
        note=note,
        source=source,
        base_price=base_price,
        distance_pct=distance_pct,
    )
    session.add(trigger)
    session.commit()
    session.refresh(trigger)
    return trigger


def list_triggers(session: Session, limit: int = 100) -> list[PriceTrigger]:
    statement = (
        select(PriceTrigger)
        .order_by(
            PriceTrigger.status.asc(),
            PriceTrigger.created_at.desc(),
        )
        .limit(limit)
    )
    return list(session.scalars(statement).all())


def list_active_triggers(session: Session) -> list[PriceTrigger]:
    return list(
        session.scalars(
            select(PriceTrigger).where(PriceTrigger.status == "active")
        ).all()
    )


def pause_triggers_for_security(session: Session, security_id: int) -> int:
    """停掉某只标的全部 active 触发器。

    退订自选等于"不再跟踪"：价格提醒如果继续跑，用户会收到一只自己删掉的
    股票的推送，比没有提醒更糟。
    """
    rows = list(
        session.scalars(
            select(PriceTrigger).where(
                PriceTrigger.security_id == security_id,
                PriceTrigger.status == "active",
            )
        ).all()
    )
    for trigger in rows:
        trigger.status = "paused"
    session.commit()
    return len(rows)


def find_trigger_event(session: Session, trigger_id: int, fingerprint: str) -> TriggerEvent | None:
    return session.scalar(
        select(TriggerEvent).where(
            TriggerEvent.trigger_id == trigger_id,
            TriggerEvent.fingerprint == fingerprint,
        )
    )


def create_trigger_event(
    session: Session,
    trigger: PriceTrigger,
    fingerprint: str,
    observed_price: float,
    title: str,
    body: str,
) -> TriggerEvent | None:
    if find_trigger_event(session, trigger.id, fingerprint):
        return None
    event = TriggerEvent(
        trigger_id=trigger.id,
        security_id=trigger.security_id,
        fingerprint=fingerprint,
        observed_price=observed_price,
        target_price=trigger.target_price,
        direction=trigger.direction,
        title=title,
        body=body,
    )
    session.add(event)
    session.commit()
    session.refresh(event)
    return event


def list_trigger_events(
    session: Session, limit: int = 100, *, pending_only: bool = False
) -> list[TriggerEvent]:
    """到价事件，最新的在前。pending_only 只要还没标记已处理的（今天页待办）。"""
    query = select(TriggerEvent)
    if pending_only:
        query = query.where(
            ~select(TriggerEventAck.event_id)
            .where(TriggerEventAck.event_id == TriggerEvent.id)
            .exists()
        )
    return list(
        session.scalars(
            query.order_by(TriggerEvent.created_at.desc(), TriggerEvent.id.desc()).limit(limit)
        ).all()
    )


def list_unsent_trigger_events(session: Session, limit: int = 50) -> list[TriggerEvent]:
    return list(
        session.scalars(
            select(TriggerEvent)
            .where(TriggerEvent.sent.is_(False))
            .order_by(TriggerEvent.created_at.asc())
            .limit(limit)
        ).all()
    )


def find_trigger_by_source(session: Session, security_id: int, source: str) -> PriceTrigger | None:
    return session.scalar(
        select(PriceTrigger).where(
            PriceTrigger.security_id == security_id,
            PriceTrigger.source == source,
        )
    )


def set_trigger_status(session: Session, trigger: PriceTrigger, status: str) -> None:
    trigger.status = status
    if status == "triggered":
        from stock_agent.database import utcnow

        trigger.triggered_at = utcnow()
    session.commit()
