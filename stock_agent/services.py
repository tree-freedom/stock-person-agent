from __future__ import annotations

import hashlib
import logging
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from stock_agent import framework_events, research, user_context
from stock_agent.agent import ArkResearchClient
from stock_agent.app_settings import resolve_llm
from stock_agent.claims import build_claims, prior_claims
from stock_agent.config import Settings
from stock_agent.database import (
    Alert,
    Analysis,
    Document,
    JobRun,
    Security,
    SessionLocal,
    Watchlist,
    bind_owner_scope,
    bind_user_scope,
)
from stock_agent.documents import (
    backfill_material_text,
    collect_documents,
    is_material_title,
    research_context,
    select_core_documents,
)
from stock_agent.models import (
    ChangeAssessment,
    Evidence,
    MarketSnapshot,
    ResearchReport,
    SecurityCandidate,
)
from stock_agent.notifier import build_notifier
from stock_agent.observability import EventSink, emit_event
from stock_agent.preferences import weekly_review_text
from stock_agent.progress import NullProgress, ResearchCancelled, ResearchProgress
from stock_agent.reit_registry import is_reit_like
from stock_agent.repository import (
    documents_pending_assessment,
    documents_without_text,
    latest_report,
    list_watchlist,
    mark_watchlist_checked,
    next_analysis_version,
    save_report,
)
from stock_agent.sectors import classify_sector
from stock_agent.sources.fundamentals import AkshareInterfaceMissing, fetch_financials
from stock_agent.sources.market import fetch_market_snapshot
from stock_agent.trades import profile_payload

logger = logging.getLogger(__name__)

# 每轮最多评估多少份公告。港股公告改成拉全量之后，第一次监控可能一次收进
# 几百份，全评就是几百次模型调用加几百条告警。剩下的留在待评估集合里，
# 下一轮接着评（按 document_id 去重，不会重复评同一份）。
ASSESS_PER_ROUND = 5


def _shanghai_date(value: datetime | None) -> date | None:
    """把 UTC 时间戳换算成北京日期。

    SQLite 读回来的是裸 UTC（见 progress._aware），不换算会偏一天：
    锚点偏早会把报告已经覆盖的公告重新排进待评估队列，重复评估一遍。
    """
    if value is None:
        return None
    aware = value if value.tzinfo else value.replace(tzinfo=UTC)
    return aware.astimezone(ZoneInfo("Asia/Shanghai")).date()


def _assess_anchor(
    previous: tuple[Analysis, ResearchReport] | None, item: Watchlist
) -> date | None:
    """待评估公告的起点：上次报告之后。

    变更评估问的是"这份新公告有没有改变上次报告的判断"，基线就是上次报告，
    所以待评估的范围应该是"报告之后发布的东西"，而不是"最近一天发布的"。

    原来的窗口起点跟着监控轮次往前滑：每跑完一轮就变成"昨天"。于是两类公告
    永远轮不到评估——发布日早于昨天、但更晚才进库的（深研补收、港股全量拉取
    都是这样），以及从没被监控过的票，只看得见最近 7 天。

    没有报告的票用加入自选的时间当起点——加入自选之前的公告，本来就没人关心。
    算不出锚点时返回 None，调用方退回收集窗口的起点。
    """
    if previous is not None:
        report_date = _shanghai_date(previous[0].created_at)
        if report_date is not None:
            return report_date
    return _shanghai_date(item.added_at)


def as_candidate(security: Security) -> SecurityCandidate:
    return SecurityCandidate(
        market=security.market,
        code=security.code,
        symbol=security.symbol,
        name=security.name,
        industry=security.industry,
        sector_template=security.sector_template,
    )


def normalize_report_identity(
    report: ResearchReport,
    candidate: SecurityCandidate,
    event_sink: EventSink | None = None,
) -> None:
    values = {
        "security_code": candidate.code,
        "market": candidate.market,
        "sector_template": candidate.sector_template,
    }
    if candidate.name != candidate.code:
        values["company"] = candidate.name
    if candidate.industry != "未知":
        values["industry"] = candidate.industry
    for field, after in values.items():
        before = getattr(report, field)
        if before == after:
            continue
        emit_event(
            event_sink,
            "guard_intervention",
            "identity_normalization",
            field=field,
            before=before,
            after=after,
        )
        setattr(report, field, after)


def _all_evidence(report: ResearchReport):
    for metric in report.financial_metrics:
        yield metric.evidence
    for group in (
        report.strengths,
        report.risks,
        report.governance_and_accounting,
        report.undervaluation_hypotheses,
        report.value_trap_risks,
    ):
        for point in group:
            yield point.evidence
    for catalyst in report.catalysts:
        yield catalyst.evidence


def verify_report_evidence(
    report: ResearchReport,
    documents: list[Document],
    event_sink: EventSink | None = None,
) -> int:
    """Remove invented sources and normalize URLs to the local document manifest."""
    by_url = {doc.source_url: doc for doc in documents}
    removed = 0
    for evidence_list in _all_evidence(report):
        valid: list[Evidence] = []
        for evidence in evidence_list:
            if evidence.source_type in ("market_data", "financial_data"):
                if evidence.page is not None:
                    emit_event(
                        event_sink,
                        "guard_intervention",
                        "evidence_verification",
                        action="clear_market_data_page",
                        source_title=evidence.source_title,
                    )
                evidence.page = None
                valid.append(evidence)
                continue
            matched = by_url.get(evidence.source_url or "")
            if matched is None:
                matched = next(
                    (
                        doc
                        for doc in documents
                        if doc.title in evidence.source_title or evidence.source_title in doc.title
                    ),
                    None,
                )
            if matched is None:
                removed += 1
                emit_event(
                    event_sink,
                    "guard_intervention",
                    "evidence_verification",
                    action="remove_unmatched_citation",
                    source_title=evidence.source_title,
                    source_url=evidence.source_url,
                )
                continue
            if evidence.source_title != matched.title or evidence.source_url != matched.source_url:
                emit_event(
                    event_sink,
                    "guard_intervention",
                    "evidence_verification",
                    action="normalize_citation",
                    original_title=evidence.source_title,
                    original_url=evidence.source_url,
                    normalized_title=matched.title,
                    normalized_url=matched.source_url,
                )
            evidence.source_title = matched.title
            evidence.source_url = matched.source_url
            valid.append(evidence)
        evidence_list[:] = valid
    if removed:
        report.missing_information.append(
            f"证据校验移除了 {removed} 条无法与本地材料清单匹配的引用。"
        )
    return removed


def _trader_profile(session: Session) -> dict[str, Any] | None:
    """我的交易画像，出网范围按用户定的方案 C（原始流水全给模型）。

    没有交易记录就返回 None：一份空画像只是噪声。
    """
    try:
        payload = profile_payload(session)
    except Exception as exc:  # noqa: BLE001 - 画像取不到不该拖垮研究
        logger.warning("交易画像取不到（%s）：%s", type(exc).__name__, exc)
        return None
    if not payload.get("features", {}).get("trade_count"):
        return None
    return payload


def run_deep_research(
    session: Session,
    settings: Settings,
    security_id: int,
    event_sink: EventSink | None = None,
    progress: ResearchProgress | NullProgress | None = None,
) -> Analysis:
    security = session.get(Security, security_id)
    if security is None:
        raise ValueError("股票不存在")
    tracker = progress or NullProgress()
    tracker.advance("collect", f"收集 {security.symbol} 近四年披露")
    _, collect_warnings = collect_documents(
        session,
        settings,
        security,
        since=date.today() - timedelta(days=365 * 4),
        on_progress=tracker.document_note,
    )
    # 被跳过的材料要让人看见：数据源限流时这一轮就是"少了几十份公告"，
    # 不写出来，报告质量下降会变成无从解释的玄学。
    if collect_warnings:
        tracker.note(
            f"{len(collect_warnings)} 份材料未取到，已跳过（{collect_warnings[-1][:60]}）"
        )
    # 补下载：以前关键词表漏掉的业绩类公告只有标题没有正文，补上才可能算出目标价
    filled, backfill_warnings = backfill_material_text(session, settings, security)
    if filled:
        tracker.note(f"补下载 {filled} 份此前漏掉的重大公告正文")
    collect_warnings.extend(backfill_warnings)
    # 按类型直取核心材料：最新年报 + 最新中报/季报 + 最近的重要公告。
    # 不按"最新 80 份"取——公告密的票（腾讯四年 692 份）最新 80 份里根本没有年报。
    documents = select_core_documents(session, security.id)
    tracker.note(f"挑出 {len(documents)} 份核心材料，正在拼上下文")
    # 整轮只解析一次：中途用户改设置也不该让同一份研报前后换模型/材料上限
    resolved = resolve_llm(session, "research", settings)
    context = research_context(
        documents,
        max_chars=resolved.research_context_chars,
        event_sink=event_sink,
    )
    candidate = as_candidate(security)
    tracker.advance("market", "拉取腾讯行情与估值快照")
    try:
        market = fetch_market_snapshot(candidate)
    except Exception as exc:
        try:
            from stock_agent.sources.market import fetch_market_snapshot_light

            market = fetch_market_snapshot_light(candidate)
        except Exception:
            market = MarketSnapshot(
                symbol=candidate.symbol,
                name=candidate.name,
                currency="CNY" if candidate.market == "A" else "HKD",
                as_of=date.today().isoformat(),
                raw={"data_warning": f"免费行情源暂不可用：{exc}"},
            )
    # 结构化财报：目标价要"能复算"，光有 PDF 不够——股本、净负债、资本开支这些
    # 能直接进公式的字段，年报正文被截断后模型多半拿不全，只能干填 unresolved。
    try:
        fundamentals = fetch_financials(candidate, market.last_price, market.total_shares)
    except AkshareInterfaceMissing as exc:
        # akshare 改接口名是硬故障：研究照常跑，但必须让人看见要去改代码，
        # 否则表现只是"目标价又变回未定"，没人知道真正原因。
        logger.error("%s 财报接口改名：%s", security.symbol, exc)
        tracker.note("财报数据接口改名，本次研究不带结构化财报")
        fundamentals = None
    except Exception as exc:  # noqa: BLE001 - 取不到就少一块，不拖垮研究
        logger.warning("%s 结构化财报不可用：%s", security.symbol, exc)
        fundamentals = None
    if fundamentals:
        tracker.note("已取得结构化财报数据（东财 F10）")
    previous = latest_report(session, security.id)
    model = resolved.model

    def _model_progress(chars: int, thinking: int) -> None:
        # 生成期间持续报进度：长研报要写十几分钟，静默会让页面误判成卡住，
        # 顺带让"暂停"在模型输出过程中也能立刻生效。
        if chars:
            tracker.note(f"模型正在撰写，已输出 {chars} 字")
        elif thinking:
            tracker.note(f"模型正在推理，已生成 {thinking} 字思考")

    client = ArkResearchClient(
        settings,
        event_sink=event_sink,
        on_token=_model_progress,
        model=model,
        effort=resolved.effort,
        llm=resolved,
    )
    # 把我此前沉淀的判断交给模型逐条复核：沉淀不被用上就只是一堆躺着的数据。
    prior = prior_claims(session, security)
    if prior:
        tracker.note(f"带上 {len(prior)} 条既有判断供本次复核")
    # 我的交易画像：让这份研究对着我的风格写。没有交易记录就不带，不空占位置。
    trader_profile = _trader_profile(session)
    if trader_profile:
        tracker.note("带上我的交易画像，让研究对着我的风格写")
    # 最近框架事件：只作背景，取不到不拖垮研究
    recent_events: list[dict[str, Any]] = []
    try:
        recent_events = framework_events.recent_events(
            session, security_id=security.id, limit=framework_events.RESEARCH_EVENT_LIMIT
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s 最近框架事件取不到：%s", security.symbol, exc)
    if recent_events:
        tracker.note(f"带上 {len(recent_events)} 条最近框架事件作背景")
    # 我的框架规则：与助理同源（user_context.my_rules，只读、不升版、不改口径）
    my_rules: dict[str, Any] | None = None
    try:
        my_rules = user_context.my_rules(session)
    except Exception as exc:  # noqa: BLE001 - 规则取不到不拖垮研究
        logger.warning("%s 我的框架规则取不到：%s", security.symbol, exc)
    if my_rules:
        tracker.note(
            "带上我的框架规则 "
            f"{len(my_rules.get('criteria') or [])} 条口径、"
            f"{len(my_rules.get('preferences') or [])} 条偏好原话、"
            f"{len(my_rules.get('training_rules') or [])} 条训练规则"
        )
    # 研究工作台：把当前账号这只票的项目资料和笔记摘要一起交给模型；
    # 读不到（没项目 / 别的账号的项目）就不带，不空占位置。
    project_context: dict[str, Any] | None = None
    try:
        project_context = research.report_context(session, security.id)
    except Exception as exc:  # noqa: BLE001 - 项目背景取不到不拖垮研究
        logger.warning("%s 研究项目背景取不到：%s", security.symbol, exc)
    if project_context:
        tracker.note(
            "带上研究项目背景："
            f"{len(project_context.get('materials') or [])} 份资料、"
            f"笔记 {project_context.get('note_chars', 0)} 字"
        )
    tracker.advance("analyze", f"{len(context) // 1000} 千字材料交给 {model}")
    request_extra: dict[str, Any] = {
        "prior_claims": prior,
        "trader_profile": trader_profile,
        "recent_events": recent_events,
        "my_rules": my_rules,
    }
    if project_context:
        request_extra["research_project"] = project_context
    report = client.deep_research(
        candidate,
        context,
        market,
        previous[1] if previous else None,
        fundamentals,
        **request_extra,
    )
    normalize_report_identity(report, candidate, event_sink)
    if security.name == security.code and report.company and report.company != security.code:
        security.name = report.company
    # 研究回写只补普通行业；REIT 类行业值只能由主人手工登记，不能靠模型输出写进库
    if (
        security.industry == "未知"
        and report.industry
        and not is_reit_like(report.industry)
    ):
        security.industry = report.industry
    detected_template = classify_sector(report.industry, report.company)
    if security.sector_template == "general" and detected_template != "general":
        emit_event(
            event_sink,
            "guard_intervention",
            "identity_normalization",
            field="sector_template",
            before=report.sector_template,
            after=detected_template,
        )
        security.sector_template = detected_template
    report.sector_template = security.sector_template
    session.commit()
    tracker.advance("verify", "逐条核对页码引用")
    verify_report_evidence(report, documents, event_sink=event_sink)
    if settings.multi_role_enabled and resolved.configured:
        tracker.advance("review", "技术派 / 基本面派 / 风控 并行出观点")
        try:
            report.role_review = client.multi_role_review(
                candidate, context, market, report, fundamentals
            )
            emit_event(
                event_sink,
                "model_response",
                "multi_role_review",
                status="success",
                roles=["technical", "fundamental", "risk"],
            )
        except Exception as exc:
            emit_event(
                event_sink,
                "model_response",
                "multi_role_review",
                status="failed",
                error=str(exc)[:500],
            )
    tracker.advance("save", "存档并同步价格触发器")
    analysis = save_report(session, security.id, report, model)
    try:
        # 结论回写研究项目：上次研究时间、已出结论、下次复核日跟上研报有效期
        research.mark_project_researched(
            session, security.id, next_review_date=report.valid_until
        )
    except Exception as exc:  # noqa: BLE001 - 项目回写失败不拖垮研报
        logger.warning("%s 研究项目回写失败：%s", security.symbol, exc)
    try:
        from stock_agent.thesis import build_checkpoints

        # 研报里那些"什么信号说明我错了"必须变成能被复核的对象，
        # 否则这份报告写完就只是一份文档。
        build_checkpoints(session, analysis, report)
    except Exception as exc:
        emit_event(event_sink, "checkpoint_build", "report_thesis", error=str(exc)[:300])
    try:
        # 研报是一次性产物，判断才是长期资产：抽出来存成长期对象，
        # 下一次深研才带得动它，也才谈得上"沉淀"。
        build_claims(session, analysis, report)
    except Exception as exc:
        emit_event(event_sink, "claim_build", "report_claims", error=str(exc)[:300])
    try:
        from stock_agent.triggers import sync_report_trigger

        sync_report_trigger(session, security, report)
    except Exception as exc:
        emit_event(event_sink, "trigger_sync", "report_target_price", error=str(exc)[:300])
    return analysis


def _assessment_body(assessment: ChangeAssessment) -> str:
    facts = "\n".join(f"- {fact}" for fact in assessment.facts)
    checks = "\n".join(f"- {item}" for item in assessment.verification_items)
    return (
        f"**事件**：{assessment.event_summary}\n\n"
        f"**事实**：\n{facts or '- 暂无'}\n\n"
        f"**原逻辑变化**：{assessment.thesis_effect} — {assessment.thesis_effect_reason}\n\n"
        f"**待验证**：\n{checks or '- 暂无'}"
    )


def _save_change_analysis(
    session: Session,
    security: Security,
    document: Document,
    assessment: ChangeAssessment,
    model: str,
) -> Analysis:
    analysis = Analysis(
        security_id=security.id,
        document_id=document.id,
        analysis_type="change_assessment",
        version=next_analysis_version(session, security.id, "change_assessment"),
        model=model,
        data_as_of=document.published_at,
        payload_json=assessment.model_dump_json(),
    )
    session.add(analysis)
    session.commit()
    return analysis


def _create_alert(
    session: Session,
    security: Security,
    document: Document,
    level: str,
    title: str,
    body: str,
) -> Alert | None:
    fingerprint = hashlib.sha256(
        f"{security.id}|{document.source_url}|{level}".encode()
    ).hexdigest()
    if session.scalar(select(Alert).where(Alert.fingerprint == fingerprint)):
        return None
    alert = Alert(
        security_id=security.id,
        document_id=document.id,
        fingerprint=fingerprint,
        level=level,
        title=title,
        body=body,
    )
    session.add(alert)
    session.commit()
    session.refresh(alert)
    return alert


def monitor_security(
    session: Session,
    settings: Settings,
    item: Watchlist,
) -> tuple[int, list[str]]:
    security = item.security
    # 收集窗口：只管"这轮又来了哪些新公告"，跟报告无关，保持原样
    collect_since = (
        item.last_checked_at.date() - timedelta(days=1)
        if item.last_checked_at
        else date.today() - timedelta(days=7)
    )
    created, warnings = collect_documents(session, settings, security, collect_since)
    filled, _ = backfill_material_text(session, settings, security)
    if filled:
        warnings.append(f"补下载 {filled} 份此前漏掉的重大公告正文")
    previous = latest_report(session, security.id)
    resolved = resolve_llm(session, "research", settings)
    model = resolved.model
    client = (
        ArkResearchClient(
            settings,
            model=resolved.model,
            effort=resolved.effort,
            llm=resolved,
        )
        if resolved.configured
        else None
    )
    notifier = build_notifier(settings)
    alerts = 0
    # 待评估的文档 = 本轮新入库的 + 窗口内早已入库但从没评估过的。
    # 只看 created 的话，深研抢先收进来的公告永远轮不到评估（曾出现 302 份
    # 有正文的 material 公告只被评估过 1 份的情况）。按 document_id 去重。
    # 评估窗口：上次报告之后。跟收集窗口不是一回事。
    assess_since = _assess_anchor(previous, item) or collect_since
    pending = documents_pending_assessment(session, security.id, assess_since.isoformat())
    # 读不出来的公告评不了，但数量要留个痕（写进任务日志，不发飞书）
    unreadable = [
        document
        for document in documents_without_text(session, security.id, assess_since.isoformat())
        if is_material_title(document.title)
    ]
    if unreadable:
        warnings.append(f"{len(unreadable)} 份公告没有正文，暂时没法评估")
    seen: set[int] = set()
    targets = []
    for document in [*created, *pending]:
        if document.id in seen:
            continue
        seen.add(document.id)
        # 不是 material 的公告压根不评估，也不能占掉本轮的额度
        if not is_material_title(document.title):
            continue
        # 没有正文就评不了，也不占额度——额度要留给真能评估的公告。
        # 这里原来会写一条占位评估并标成 important，那是替模型下结论：
        # 它其实一个字都没读到，却照样发飞书、进投资逻辑的证据链。
        if not (document.text_content or "").strip():
            continue
        targets.append(document)
    # 新的先评：created 和 pending 各自是倒序的，合起来未必全局有序
    targets.sort(key=lambda document: document.published_at, reverse=True)
    targets = targets[:ASSESS_PER_ROUND]
    if client is None:
        warnings.append("未配置模型 API Key，跳过变更评估")
        targets = []
    for document in targets:
        assessment = client.assess_change(
            as_candidate(security),
            document.title,
            document.source_url,
            document.text_content,
            previous[1] if previous else None,
        )
        _save_change_analysis(session, security, document, assessment, model)
        level = assessment.materiality
        body = _assessment_body(assessment)
        alert = _create_alert(
            session,
            security,
            document,
            level,
            f"[{level.upper()}] {security.name}：{document.title}",
            body,
        )
        if alert is None:
            continue
        alerts += 1
        if level in {"critical", "important"} and notifier.configured:
            sent = notifier.send(
                alert.title,
                alert.body,
                f"{settings.app_base_url}/security/{security.id}",
            )
            alert.sent = sent
            session.commit()
    mark_watchlist_checked(session, item, datetime.now(UTC))
    return alerts, warnings


def monitor_all(settings: Settings) -> str:
    session = SessionLocal()
    bind_owner_scope(session)
    run = JobRun(job_name="watchlist_monitor")
    session.add(run)
    session.commit()
    total_alerts = 0
    details: list[str] = []
    try:
        for item in list_watchlist(session):
            try:
                count, warnings = monitor_security(session, settings, item)
                total_alerts += count
                if warnings:
                    details.extend(warnings[:3])
            except Exception as exc:
                details.append(f"{item.security.symbol}: {exc}")
        run.status = "success"
        run.detail = f"新增告警 {total_alerts} 条。" + "\n".join(details)
        return run.detail
    except Exception as exc:
        run.status = "failed"
        run.detail = str(exc)
        raise
    finally:
        run.finished_at = datetime.now(UTC)
        session.commit()
        session.close()


def run_research_job(
    settings: Settings, security_id: int, user_id: int | None = None
) -> None:
    session = SessionLocal()
    if user_id is not None:
        bind_user_scope(session, user_id)
    else:
        bind_owner_scope(session)
    run = JobRun(job_name=f"deep_research:{security_id}")
    session.add(run)
    session.commit()
    tracker = ResearchProgress(security_id, user_id=user_id)
    tracker.start()
    try:
        analysis = run_deep_research(session, settings, security_id, progress=tracker)
        run.status = "success"
        run.detail = f"研究报告 v{analysis.version} 已生成"
        tracker.finish(f"研究报告 v{analysis.version} 已生成")
    except ResearchCancelled:
        # 用户主动暂停不是失败：不要写 failed，也不要把异常文案丢进告警
        run.status = "cancelled"
        run.detail = "已暂停：用户手动停止"
        tracker.cancel()
    except Exception as exc:
        run.status = "failed"
        run.detail = str(exc)
        tracker.fail(str(exc))
    finally:
        run.finished_at = datetime.now(UTC)
        session.commit()
        session.close()


def send_weekly_digest(settings: Settings) -> bool:
    notifier = build_notifier(settings)
    if not notifier.configured:
        return False
    session = SessionLocal()
    bind_owner_scope(session)
    try:
        since = datetime.now(UTC) - timedelta(days=7)
        alerts = list(
            session.scalars(
                select(Alert).where(Alert.created_at >= since).order_by(Alert.created_at.desc())
            ).all()
        )
        lines = [f"- {alert.title}" for alert in alerts[:20]]
        body = "过去一周没有重要变化。" if not lines else "\n".join(lines)
        # 这一周我挑错在哪：只讲事实，不包装成模型的自我反思
        review = weekly_review_text(session)
        if review:
            body = f"{body}\n\n【这一周收到的纠正】\n{review}"
        return notifier.send("stock-person-agent 周报", body, settings.app_base_url)
    finally:
        session.close()
