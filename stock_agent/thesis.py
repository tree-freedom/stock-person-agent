"""判断的生命周期：研报产出假设 → 跟踪项 → 复核 → 更新观点 → 复盘。

这个模块负责把 `ResearchReport` 里那些原本只是文本的话（失效条件、催化剂
确认信号、情景信号、验证清单、目标价）变成有状态的对象，并在每次定时复核
里推着它们往前走。没有它，研报写完就只是一份文档。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stock_agent.database import (
    CHECKPOINT_ALERT_PREFIX,
    Alert,
    Analysis,
    Checkpoint,
    CheckpointJudgment,
    Document,
    JobRun,
    Security,
    SessionLocal,
    ValuationMetric,
    Watchlist,
    bind_owner_scope,
    utcnow,
)
from stock_agent.models import ResearchReport
from stock_agent.notifier import build_notifier

logger = logging.getLogger(__name__)

OPEN = "open"
CONFIRMED = "confirmed"
BROKEN = "broken"
EXPIRED = "expired"
DROPPED = "dropped"
SUPERSEDED = "superseded"

TERMINAL = {CONFIRMED, BROKEN, EXPIRED, DROPPED, SUPERSEDED}

KIND_LABELS = {
    "target": "目标价",
    "invalidation": "失效条件",
    "regression": "回归路径",
    "catalyst": "催化剂",
    "signpost": "情景信号",
    "verification": "验证项",
}

# 一份研报最多抽出这么多条：全抽出来会有二十几条，清单本身就没人看了。
MAX_PER_REPORT = 12
# 多久以内的变更评估算"新证据"
EVIDENCE_WINDOW_DAYS = 7

# 一次模型调用最多判这么多条：同一只票的判断项一起问，省调用也省上下文。
JUDGE_BATCH_SIZE = 8
# 证据里的材料按类型分档截断：定期报告要留够财务数据，公告够看事件就行。
EVIDENCE_REPORT_CHARS = 6000
EVIDENCE_DOC_CHARS = 1500
# 证据里最多带几份变更评估
EVIDENCE_ASSESSMENT_LIMIT = 3
AUTO_NOTE_PREFIX = "自动判定："


def _judgeable(row: Checkpoint) -> bool:
    """人工判断项都交给 AI 先判；目标价有到价规则，不走模型。"""
    return row.check_type == "manual"


def _assessment_text(analysis: Analysis) -> str:
    """把一份公告评估摊开成一段字。"""
    try:
        payload = json.loads(analysis.payload_json)
    except json.JSONDecodeError:
        return ""
    facts = "；".join(str(item) for item in (payload.get("facts") or [])[:8])
    effect = str(payload.get("thesis_effect") or "")
    reason = str(payload.get("thesis_effect_reason") or "")
    parts = [
        str(payload.get("event_summary") or ""),
        facts,
        f"公告评估初判：{effect}，{reason}" if effect else "",
    ]
    return " ".join(part for part in parts if part)[:2000]


def _evidence_bundle(session: Session, security_id: int) -> tuple[str, str]:
    """这只票当前最相关的一手材料，摊成一段字；返回（文本, 指纹）。

    取材口径与深研一致：最新年报 + 最新中报/季报 + 最近的重大公告。
    不能只取"判断项写出来之后"的材料：实测判断项的报告比库里所有文档都新
    （报告 12-02～12-07，文档最新 12-04），只取之后的会一条都取不到，AI 永远空手。

    指纹是"这批材料"的身份证：指纹没变就不再问模型，新材料进来才重判。
    """
    from stock_agent.documents import effective_doc_type, select_core_documents

    docs = select_core_documents(session, security_id)
    assessments = list(
        session.scalars(
            select(Analysis)
            .where(
                Analysis.security_id == security_id,
                Analysis.analysis_type == "change_assessment",
            )
            .order_by(Analysis.created_at.desc())
            .limit(EVIDENCE_ASSESSMENT_LIMIT)
        ).all()
    )
    parts: list[str] = []
    keys: list[str] = []
    for doc in docs:
        doc_type = effective_doc_type(doc)
        cap = (
            EVIDENCE_REPORT_CHARS
            if doc_type in {"annual_report", "interim_report", "quarterly_report"}
            else EVIDENCE_DOC_CHARS
        )
        body = " ".join((doc.text_content or "").split())[:cap]
        parts.append(f"【{doc.published_at}｜{doc.title[:80]}】{body}")
        keys.append(f"d{doc.id}")
    for item in assessments:
        text = _assessment_text(item)
        if not text:
            continue
        created = _aware(item.created_at)
        day = created.date().isoformat() if created else ""
        parts.append(f"【变更评估 {day}】{text}")
        keys.append(f"a{item.id}")
    fingerprint = hashlib.sha1("|".join(sorted(keys)).encode()).hexdigest()[:16]
    return "\n".join(parts), fingerprint

_UNIT_DAYS = {"天": 1, "周": 7, "个月": 30, "月": 30, "个季度": 91, "季度": 91, "年": 365}


def _aware(value: datetime | None) -> datetime | None:
    """SQLite 读回来的时间是 naive 的，直接和 aware 的 now 比会抛 TypeError。"""
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _parse_day(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(str(text)[:10]).replace(tzinfo=UTC)
    except ValueError:
        return None


def due_from_window(text: str, today: date | None = None) -> datetime | None:
    """把"未来 1-2 个季度""3-6 个月"这类时间窗折成一个到期日。

    宁可粗糙也不能没有：没有到期日，跟踪项就会永远挂在清单上没人管。
    解析不出来（"待定""视审批进度"）就返回 None，交给用户自己设。
    """
    if not text:
        return None
    base = today or date.today()
    matches = re.findall(r"(\d+)\s*(个季度|个月|季度|年|月|周|天)", text)
    if matches:
        # "2026年报收入增速"里的 2026 是具体年份，不是"2026 年后"：
        # 按偏移量算会得到 4052 年这种荒唐到期日。
        explicit_years = [
            date(int(num), 12, 31)
            for num, unit in matches
            if unit == "年" and 1990 <= int(num) <= 2100
        ]
        if explicit_years:
            future = [year for year in explicit_years if year > base]
            # 文本里出现多个年份时取最远的那个：窗口写到"2027年中报"，
            # 到期日就不能停在 2026-12-31——否则跟踪项会在窗口没走完时先被判过期。
            due = max(future) if future else min(explicit_years) + timedelta(days=120)
            return datetime.combine(due, datetime.min.time(), tzinfo=UTC)
        # 取区间上界，宁可多给一点时间，也不要提前把假设判死；再长的窗口按 5 年封顶
        days = min(max(int(num) * _UNIT_DAYS[unit] for num, unit in matches), 1825)
    elif "半年" in text:
        days = 182
    elif "明年" in text:
        days = 365
    elif "下个季度" in text or "下一季度" in text:
        days = 91
    else:
        return None
    return datetime.combine(base + timedelta(days=days), datetime.min.time(), tzinfo=UTC)


# 模型经常不给"有效期"，留空的话这些跟踪项永远不会到期、也就永远不被复核。
# 按类型给一个兜底期限：催化剂看一个季度、验证项赶下一个披露季、情景信号给半年；
# 失效条件不给期限——它本来就该一直有效，直到真的被触发。
DEFAULT_HORIZON_DAYS: dict[str, int] = {
    "target": 90,
    "regression": 180,
    "catalyst": 90,
    "signpost": 180,
    "verification": 120,
}


def _default_due(kind: str, base: date | None = None) -> datetime | None:
    days = DEFAULT_HORIZON_DAYS.get(kind)
    if days is None:
        return None
    start = base or date.today()
    return datetime.combine(start + timedelta(days=days), datetime.min.time(), tzinfo=UTC)


def _scenario_text(report: ResearchReport) -> str:
    return " / ".join(f"{item.thesis}" for item in report.scenarios if item.thesis)[:600]


def _draft_items(report: ResearchReport) -> list[dict[str, Any]]:
    """从研报里抽候选跟踪项。顺序即优先级：先目标价、失效条件，再回归路径。"""
    valid_until = _parse_day(report.valid_until)
    items: list[dict[str, Any]] = []

    if report.target_price_status == "resolved" and report.target_price_low:
        low = report.target_price_low
        high = report.target_price_high or low
        items.append(
            {
                "kind": "target",
                "text": f"股价达到目标价下限 {low:.2f}",
                # 推导路径太长，正文里有；这里只留区间，免得一行撑成三行
                "detail": f"目标区间 {low:.2f}–{high:.2f}",
                "check_type": "price",
                "check_op": "<=",
                "check_value": low,
                "due_at": valid_until or _default_due("target"),
            }
        )

    if report.invalidation_condition:
        items.append(
            {
                "kind": "invalidation",
                "text": report.invalidation_condition[:240],
                "detail": "出现即视为本版逻辑失效，需要重新研究",
                "check_type": "manual",
                "due_at": valid_until,
            }
        )

    # 回归路径：目标价和失效条件之间的那段路。没有它，"估值会回归"只是一句话，
    # 盯不到该盯的变量上。
    regression = report.valuation_regression
    if regression and regression.mechanism != "unresolved" and regression.path:
        milestones = "；".join(regression.milestones[:2])
        items.append(
            {
                "kind": "regression",
                "text": regression.path[:200],
                "detail": (
                    f"时间窗：{regression.time_window or '未给出'}；节点：{milestones or '未给出'}"
                ),
                "check_type": "manual",
                "due_at": due_from_window(regression.time_window) or _default_due("regression"),
            }
        )

    for catalyst in report.catalysts[:3]:
        signals = "；".join(catalyst.confirmation_signals[:3])
        items.append(
            {
                "kind": "catalyst",
                "text": catalyst.title[:200],
                "detail": f"{catalyst.time_window}；确认信号：{signals or '未给出'}",
                "check_type": "manual",
                "due_at": due_from_window(catalyst.time_window) or _default_due("catalyst"),
            }
        )

    base = next((item for item in report.scenarios if item.name == "base"), None)
    for signpost in (base.signposts if base else [])[:3]:
        items.append(
            {
                "kind": "signpost",
                "source_scenario": "base",
                "text": signpost[:200],
                "check_type": "manual",
                "due_at": valid_until or _default_due("signpost"),
            }
        )

    for item in report.verification_checklist[:3]:
        items.append(
            {
                "kind": "verification",
                "text": item[:200],
                "check_type": "manual",
                # 验证动作也要有期限，否则它会永远挂在清单上没人管
                "due_at": valid_until or _default_due("verification"),
            }
        )
    for item in items:
        if item.get("detail"):
            item["detail"] = item["detail"][:80]
    return items[:MAX_PER_REPORT]


def build_checkpoints(
    session: Session, analysis: Analysis, report: ResearchReport
) -> list[Checkpoint]:
    """研报落库后建跟踪项。

    同一只股票的旧清单不必全部推倒：文字完全一致的条目直接续到新版本上
    （保留提出时间，看得出"这条盯了三个季度还没验证"），其余置 superseded，
    历史留着不删。
    """
    drafts = _draft_items(report)
    existing = list(
        session.scalars(
            select(Checkpoint).where(
                Checkpoint.security_id == analysis.security_id,
                Checkpoint.status == OPEN,
                Checkpoint.analysis_id != analysis.id,
            )
        ).all()
    )
    reusable = {(item.kind, item.text): item for item in existing}
    created: list[Checkpoint] = []

    for draft in drafts:
        key = (draft["kind"], draft["text"])
        carried = reusable.pop(key, None)
        if carried is not None:
            carried.analysis_id = analysis.id
            carried.version = analysis.version
            carried.detail = draft.get("detail", "")
            carried.check_type = draft.get("check_type", "manual")
            carried.check_op = draft.get("check_op", "")
            carried.check_value = draft.get("check_value")
            carried.due_at = draft.get("due_at")
            carried.source_scenario = draft.get("source_scenario", "")
            created.append(carried)
            continue
        row = Checkpoint(
            security_id=analysis.security_id,
            analysis_id=analysis.id,
            version=analysis.version,
            kind=draft["kind"],
            source_scenario=draft.get("source_scenario", ""),
            text=draft["text"],
            detail=draft.get("detail", ""),
            check_type=draft.get("check_type", "manual"),
            check_op=draft.get("check_op", ""),
            check_value=draft.get("check_value"),
            due_at=draft.get("due_at"),
        )
        session.add(row)
        created.append(row)

    for stale in reusable.values():
        stale.status = SUPERSEDED
        stale.resolve_note = f"已被 v{analysis.version} 的新清单取代"
        stale.resolved_at = utcnow()

    session.commit()
    return created


def backfill_checkpoints(session: Session) -> int:
    """给升级前就存在的研报补一份清单。

    只处理"一只票一条清单都没有"的情况，且只取最新版：升级当天不该把三个月前
    的老报告翻出来重新开工，也不该覆盖用户已经在用的清单。
    """
    created = 0
    security_ids = list(session.scalars(select(Security.id)).all())
    for security_id in security_ids:
        existing = session.scalar(
            select(func.count()).select_from(Checkpoint).where(
                Checkpoint.security_id == security_id
            )
        )
        if existing:
            continue
        latest = session.scalar(
            select(Analysis)
            .where(
                Analysis.security_id == security_id,
                Analysis.analysis_type == "deep_research",
            )
            .order_by(Analysis.version.desc())
            .limit(1)
        )
        if latest is None:
            continue
        try:
            report = ResearchReport.model_validate_json(latest.payload_json)
            created += len(build_checkpoints(session, latest, report))
        except Exception:  # noqa: BLE001 - 结构不全的老报告跳过，不影响启动
            logger.info("回填跟踪项跳过 security_id=%s", security_id, exc_info=True)
    return created


def list_checkpoints(
    session: Session, security_id: int, include_closed: bool = True
) -> list[Checkpoint]:
    query = select(Checkpoint).where(Checkpoint.security_id == security_id)
    if not include_closed:
        query = query.where(Checkpoint.status == OPEN)
    return list(
        session.scalars(query.order_by(Checkpoint.status, Checkpoint.due_at, Checkpoint.id)).all()
    )


def resolve_checkpoint(
    session: Session, checkpoint: Checkpoint, status: str, note: str = ""
) -> Checkpoint:
    if status not in {OPEN, CONFIRMED, BROKEN, DROPPED}:
        raise ValueError(f"不支持的跟踪项状态：{status}")
    checkpoint.status = status
    checkpoint.resolve_note = note[:500]
    checkpoint.needs_review = False
    checkpoint.resolved_at = None if status == OPEN else utcnow()
    session.commit()
    return checkpoint


def _apply_price_checks(session: Session, rows: list[Checkpoint]) -> int:
    """到价是事实，不需要人确认：直接判成立。取不到行情就跳过，下轮再试。"""
    from stock_agent.services import as_candidate
    from stock_agent.sources.market import fetch_market_snapshot_light

    hit = 0
    by_security: dict[int, list[Checkpoint]] = {}
    for row in rows:
        if row.kind == "target" and row.check_value:
            by_security.setdefault(row.security_id, []).append(row)

    for security_id, items in by_security.items():
        security = session.get(Security, security_id)
        if security is None:
            continue
        try:
            snapshot = fetch_market_snapshot_light(as_candidate(security))
        except Exception as exc:  # noqa: BLE001 - 单只取价失败不影响其余复核
            logger.info("复核取价失败 security_id=%s: %s", security_id, exc)
            continue
        price = snapshot.last_price
        if not price:
            continue
        for row in items:
            if row.check_op == "<=" and price <= (row.check_value or 0):
                row.status = CONFIRMED
                row.resolve_note = f"现价 {price:.2f} 已到目标下限 {row.check_value:.2f}"
                row.resolved_at = utcnow()
                row.needs_review = False
                hit += 1
    return hit


def _apply_evidence(session: Session, rows: list[Checkpoint]) -> list[Checkpoint]:
    """把最近的重大公告评估挂到清单上，只标"待复核"，不替用户下结论。

    返回这一轮刚挂上新证据的条目：自动核对只问它们一次，
    否则同一条待复核会被每天送去问一遍模型。
    """
    cutoff = utcnow() - timedelta(days=EVIDENCE_WINDOW_DAYS)
    marked: list[Checkpoint] = []
    by_security: dict[int, list[Checkpoint]] = {}
    for row in rows:
        by_security.setdefault(row.security_id, []).append(row)

    for security_id, items in by_security.items():
        assessments = session.scalars(
            select(Analysis)
            .where(
                Analysis.security_id == security_id,
                Analysis.analysis_type == "change_assessment",
                Analysis.created_at >= cutoff,
            )
            .order_by(Analysis.created_at.desc())
            .limit(5)
        ).all()
        for assessment in assessments:
            try:
                payload = json.loads(assessment.payload_json)
            except json.JSONDecodeError:
                continue
            if payload.get("materiality") not in {"critical", "important"}:
                continue
            summary = str(payload.get("event_summary") or "")[:120]
            effect = str(payload.get("thesis_effect") or "")
            for row in items:
                if row.evidence_analysis_id == assessment.id:
                    continue
                row.evidence_analysis_id = assessment.id
                row.needs_review = True
                row.evidence_note = f"{summary}（原逻辑：{effect or '未知'}）"[:300]
                marked.append(row)
    return marked


def _auto_judge(
    session: Session, settings: Any, rows: list[Checkpoint]
) -> tuple[int, int, int, int]:
    """有新材料才判：同一批材料只问一次，没有材料一条都不问。

    返回（成立, 推翻, 证据不足, 调用失败的批次数）。没配模型（settings 缺省或没有
    key）就整段跳过：定时任务会传 settings，测试和手工调用不传，行为保持原样。
    """
    if settings is None:
        return 0, 0, 0, 0

    groups: dict[int, list[Checkpoint]] = {}
    for row in rows:
        if row.status != OPEN or not _judgeable(row):
            continue
        groups.setdefault(row.security_id, []).append(row)
    if not groups:
        return 0, 0, 0, 0

    from stock_agent.agent import ArkResearchClient
    from stock_agent.app_settings import resolve_llm

    resolved = resolve_llm(session, "background", settings)
    if not resolved.configured:
        return 0, 0, 0, 0
    client = ArkResearchClient(
        settings,
        model=resolved.model,
        effort=resolved.effort,
        llm=resolved,
    )
    confirmed = broken = insufficient = failed = 0
    for security_id, items in groups.items():
        evidence, key = _evidence_bundle(session, security_id)
        if not evidence.strip():
            # 这只票库里没有任何带正文的材料：问了也是白问
            continue
        asked = set(
            session.scalars(
                select(CheckpointJudgment.checkpoint_id).where(
                    CheckpointJudgment.evidence_key == key,
                    CheckpointJudgment.checkpoint_id.in_([row.id for row in items]),
                )
            ).all()
        )
        pending = [row for row in items if row.id not in asked]
        for start in range(0, len(pending), JUDGE_BATCH_SIZE):
            chunk = pending[start : start + JUDGE_BATCH_SIZE]
            try:
                verdicts = client.judge_checkpoints(
                    [
                        {
                            "index": index,
                            "kind": row.kind,
                            "判断项": row.text,
                            "确认信号与时间窗口": row.detail,
                            "是否已过到期日": (
                                _aware(row.due_at) is not None
                                and _aware(row.due_at) < utcnow()
                            ),
                        }
                        for index, row in enumerate(chunk)
                    ],
                    evidence,
                )
            except Exception as exc:  # noqa: BLE001 - 一批判不了不影响其余
                # 这条不能咽下去：实测模型输出格式不对时整批会被吞，
                # 任务摘要里还写着"证据不足"，看起来像是判过了
                logger.warning("自动核对失败 security_id=%s: %s", security_id, exc)
                failed += 1
                continue
            by_index = {item.index: item for item in verdicts.items}
            for index, row in enumerate(chunk):
                verdict = by_index.get(index)
                if verdict is None:
                    # 模型漏了这条：下轮材料不变还会再问一次
                    continue
                basis = [
                    str(item).strip()
                    for item in [*verdict.numbers, *verdict.quotes]
                    if str(item).strip()
                ]
                # 失效条件只允许被推翻：它成立意味着本版逻辑失效，
                # "逻辑没失效"不该由 AI 说了算
                allowed = {BROKEN} if row.kind == "invalidation" else {CONFIRMED, BROKEN}
                if verdict.verdict in allowed and basis:
                    row.status = verdict.verdict
                    row.resolve_note = (
                        f"{AUTO_NOTE_PREFIX}{verdict.reason}（依据：{'、'.join(basis[:3])}）"
                    )[:500]
                    row.resolved_at = utcnow()
                    row.needs_review = False
                    if verdict.verdict == CONFIRMED:
                        confirmed += 1
                    else:
                        broken += 1
                else:
                    # 拿不出依据的结论等于在猜，不写进命中率
                    insufficient += 1
                session.add(
                    CheckpointJudgment(
                        checkpoint_id=row.id,
                        evidence_key=key,
                        verdict=verdict.verdict,
                        reason=verdict.reason[:500],
                        basis_json=json.dumps(basis[:5], ensure_ascii=False),
                    )
                )
    return confirmed, broken, insufficient, failed


def judgment_verdicts(session: Session, checkpoint_ids: list[int]) -> dict[int, str]:
    """每条判断项最近一次 AI 核对的结论：给界面标"AI 看过了"用。

    没有记录的就是从没问过模型——这两种在清单上看起来一模一样，得能分开。
    """
    if not checkpoint_ids:
        return {}
    rows = session.execute(
        select(
            CheckpointJudgment.checkpoint_id,
            CheckpointJudgment.verdict,
            CheckpointJudgment.judged_at,
            CheckpointJudgment.id,
        )
        .where(CheckpointJudgment.checkpoint_id.in_(checkpoint_ids))
        .order_by(CheckpointJudgment.judged_at.desc(), CheckpointJudgment.id.desc())
    ).all()
    result: dict[int, str] = {}
    for checkpoint_id, verdict, _judged_at, _row_id in rows:
        result.setdefault(checkpoint_id, verdict)
    return result


def _checkpoint_alert_text(row: Checkpoint, security: Security | None) -> tuple[str, str]:
    """把一条被推翻 / 到期的判断点写成今天页能直接看的一段话。"""
    name = security.name if security else "未知"
    label = KIND_LABELS.get(row.kind, "判断点")
    text = " ".join((row.text or "").split())[:200]
    note = " ".join((row.resolve_note or "").split())[:300]
    lines = [f"[{label}] {text}"]
    if row.status == BROKEN:
        title = f"[判断点] {name}：判断点被推翻"
        lines.append(note or "AI 判定推翻")
    else:
        title = f"[判断点] {name}：判断点到期未验证"
        due = _aware(row.due_at)
        if due is not None:
            lines.append(f"到期日 {due.date().isoformat()}")
        lines.append(note or "到期仍未验证")
    return title, "\n".join(lines)


def _create_checkpoint_alerts(session: Session, rows: list[Checkpoint]) -> list[Alert]:
    """本轮从待验证变成推翻 / 到期的判断点，各留一条待办提醒（同一状态只留一次）。"""
    created: list[Alert] = []
    for row in rows:
        if row.status not in {BROKEN, EXPIRED}:
            continue
        fingerprint = f"{CHECKPOINT_ALERT_PREFIX}{row.id}:{row.status}"
        exists = session.scalar(select(Alert.id).where(Alert.fingerprint == fingerprint))
        if exists is not None:
            continue
        security = session.get(Security, row.security_id)
        title, body = _checkpoint_alert_text(row, security)
        alert = Alert(
            security_id=row.security_id,
            document_id=None,
            fingerprint=fingerprint,
            level="important",
            title=title,
            body=body,
        )
        session.add(alert)
        created.append(alert)
    return created


def ensure_checkpoint_alerts(session: Session, rows: list[Checkpoint]) -> list[Alert]:
    """公开入口：给被推翻 / 到期的判断点补待办提醒（同指纹只建一次，不 commit）。"""
    return _create_checkpoint_alerts(session, rows)


def _notify_checkpoint_alerts(settings: Any, alerts: list[Alert]) -> int:
    """飞书推判断点提醒；没配飞书或推失败都不影响复核本身。"""
    if settings is None or not alerts:
        return 0
    try:
        notifier = build_notifier(settings)
        if not notifier.configured:
            return 0
    except Exception as exc:  # noqa: BLE001 - 通知初始化失败不能拖垮复核
        logger.warning("判断点提醒初始化通知渠道失败：%s", exc)
        return 0
    base = str(getattr(settings, "app_base_url", "") or "").rstrip("/")
    sent = 0
    for alert in alerts:
        try:
            ok = notifier.send(
                alert.title,
                alert.body,
                f"{base}/security/{alert.security_id}" if base else None,
            )
            alert.sent = bool(ok)
            if ok:
                sent += 1
        except Exception as exc:  # noqa: BLE001 - 单条推送失败不影响其余
            logger.warning("判断点提醒推送失败 alert_id=%s：%s", alert.id, exc)
    return sent


def review_checkpoints(settings: Any = None) -> str:
    """定时复核：到期、到价、新证据。跑完返回一句人能看懂的摘要。"""
    session = SessionLocal()
    bind_owner_scope(session)
    run = JobRun(job_name="thesis_review")
    session.add(run)
    session.commit()
    try:
        now = utcnow()
        open_rows = list(
            session.scalars(select(Checkpoint).where(Checkpoint.status == OPEN)).all()
        )
        overdue = {
            row.id
            for row in open_rows
            if _aware(row.due_at) is not None and _aware(row.due_at) < now
        }
        active = [row for row in open_rows if row.id not in overdue]
        hit = _apply_price_checks(session, active)
        fresh = _apply_evidence(session, active)
        marked = len(fresh)
        # 有新材料的先给 agent 判一次：拿得出依据就落状态，判不了才标过期
        confirmed, broken, insufficient, failed = _auto_judge(session, settings, open_rows)
        expired = 0
        for row in open_rows:
            if row.status == OPEN and row.id in overdue:
                row.status = EXPIRED
                row.resolve_note = "到期仍未验证"
                row.resolved_at = now
                expired += 1
        # 被推翻或到期的判断点进今天页待办：复用 alerts + alert_acks，飞书同步提醒
        alerts = _create_checkpoint_alerts(session, open_rows)
        session.commit()
        sent = _notify_checkpoint_alerts(settings, alerts)
        detail = (
            f"到期 {expired} 条，到价 {hit} 条，新证据待复核 {marked} 条，"
            f"AI 判成立 {confirmed} 条、推翻 {broken} 条，证据不足 {insufficient} 条。"
            + (
                f"新增待办提醒 {len(alerts)} 条"
                + (f"（飞书已推 {sent} 条）" if sent else "")
                + "。"
                if alerts
                else ""
            )
            + (f"另有 {failed} 批调用失败，详见日志。" if failed else "")
        )
        run.status = "success"
        run.detail = detail
        return detail
    except Exception as exc:
        session.rollback()
        run.status = "failed"
        run.detail = str(exc)[:500]
        raise
    finally:
        run.finished_at = utcnow()
        session.commit()
        session.close()


def empty_summary() -> dict[str, Any]:
    return {
        "open": 0,
        "confirmed": 0,
        "broken": 0,
        "expired": 0,
        "needs_review": 0,
        "next_due_at": None,
        "total": 0,
        "hit_rate": None,
    }


def summaries_for(session: Session, security_ids: list[int]) -> dict[int, dict[str, Any]]:
    """看板用：每只股票的清单状态。一次查完，别在循环里查库。"""
    if not security_ids:
        return {}
    rows = session.scalars(
        select(Checkpoint).where(Checkpoint.security_id.in_(security_ids))
    ).all()
    result: dict[int, dict[str, Any]] = {}
    for row in rows:
        bucket = result.setdefault(
            row.security_id,
            {
                "open": 0,
                "confirmed": 0,
                "broken": 0,
                "expired": 0,
                "needs_review": 0,
                "next_due_at": None,
                "total": 0,
            },
        )
        bucket["total"] += 1
        if row.status in {OPEN, CONFIRMED, BROKEN, EXPIRED}:
            bucket[row.status] += 1
        if row.status == OPEN and row.needs_review:
            bucket["needs_review"] += 1
        if row.status == OPEN and row.due_at is not None:
            current = bucket["next_due_at"]
            due = _aware(row.due_at)
            if current is None or (due is not None and due < _aware(current)):
                bucket["next_due_at"] = due
    for bucket in result.values():
        due = bucket["next_due_at"]
        bucket["next_due_at"] = due.isoformat() if isinstance(due, datetime) else None
        settled = bucket["confirmed"] + bucket["broken"]
        bucket["hit_rate"] = (
            round(bucket["confirmed"] / settled * 100) if settled else None
        )
    return result


def _scenario_text_from_dicts(scenarios: list[dict[str, Any]]) -> str:
    return " / ".join(str(item.get("thesis") or "") for item in scenarios if item.get("thesis"))[
        :600
    ]


def _report_brief(payload: dict[str, Any]) -> dict[str, Any]:
    scenarios = [
        {"name": item.get("name"), "thesis": item.get("thesis", "")}
        for item in payload.get("scenarios", [])
    ]
    return {
        "one_line_view": payload.get("one_line_view", ""),
        "research_priority": payload.get("research_priority", ""),
        "target_price_status": payload.get("target_price_status", ""),
        "target_price_low": payload.get("target_price_low"),
        "target_price_high": payload.get("target_price_high"),
        "valid_until": payload.get("valid_until", ""),
        "invalidation_condition": payload.get("invalidation_condition", ""),
        "valuation_view": payload.get("valuation_view", ""),
        "scenarios": scenarios,
        "scenario_text": _scenario_text_from_dicts(scenarios),
    }


def diff_reports(previous: dict[str, Any], current: ResearchReport) -> list[dict[str, Any]]:
    """版本差异：后端算，不让模型自己说"我改了哪些"——它会漏，也会编。"""
    before = _report_brief(previous)
    after = {
        "one_line_view": current.one_line_view,
        "research_priority": current.research_priority,
        "target_price_status": current.target_price_status,
        "target_price_low": current.target_price_low,
        "target_price_high": current.target_price_high,
        "valid_until": current.valid_until,
        "invalidation_condition": current.invalidation_condition,
        "valuation_view": current.valuation_view,
        "scenario_text": _scenario_text(current),
    }

    def target_text(item: dict[str, Any]) -> str:
        low, high = item.get("target_price_low"), item.get("target_price_high")
        if item.get("target_price_status") != "resolved" or low is None:
            return "未给出"
        return f"{low:.2f}–{(high or low):.2f}"

    rows = [
        ("one_line_view", "一句话观点", before["one_line_view"], after["one_line_view"]),
        (
            "research_priority",
            "研究优先级",
            before["research_priority"],
            after["research_priority"],
        ),
        ("target", "目标价", target_text(before), target_text(after)),
        (
            "invalidation_condition",
            "失效条件",
            before["invalidation_condition"],
            after["invalidation_condition"],
        ),
        ("scenarios", "情景假设", before["scenario_text"], after["scenario_text"]),
        ("valuation_view", "估值判断", before["valuation_view"], after["valuation_view"]),
    ]
    changes = [
        {"field": field, "label": label, "before": prev, "after": cur, "changed": prev != cur}
        for field, label, prev, cur in rows
    ]
    low_before, low_after = before.get("target_price_low"), after.get("target_price_low")
    if low_before and low_after:
        pct = (low_after - low_before) / low_before * 100
        changes.append(
            {
                "field": "target_delta",
                "label": "目标价变化",
                "before": f"{pct:+.1f}%",
                "after": "",
                "changed": abs(pct) >= 0.5,
            }
        )
    return changes


_CACHE: dict[str, tuple[float, Any]] = {}


def _cached(key: str, ttl: int, builder: Any) -> Any:
    now = time.time()
    hit = _CACHE.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    value = builder()
    _CACHE[key] = (now, value)
    return value


def security_brief(session: Session, security: Security) -> dict[str, Any]:
    """初判：决定"值不值得花两小时深研"的那几个数，取不到就给 null，不编。

    与「关键统计」卡重名的指标（PE / PB / 分位 / ROE / 市值 / 距 52 周高点）
    直接复用 `security_profile.security_stats` 的同一份口径，避免同页两套数；
    统计卡取不到的值才回落到自己的快照 / 估值指标。
    """
    from stock_agent.security_profile import security_stats
    from stock_agent.services import as_candidate
    from stock_agent.sources.market import (
        fetch_market_snapshot,
        fetch_market_snapshot_light,
    )

    candidate = as_candidate(security)

    def build() -> dict[str, Any]:
        snapshot = None
        warning = ""
        try:
            snapshot = fetch_market_snapshot(candidate)
        except Exception:  # noqa: BLE001 - 历史行情挂了就退到实时快照
            try:
                snapshot = fetch_market_snapshot_light(candidate)
                warning = "仅实时快照，历史收益率缺"
            except Exception as inner:  # noqa: BLE001
                warning = f"行情源不可用：{str(inner)[:80]}"
        doc_count = session.scalar(
            select(func.count()).select_from(Document).where(Document.security_id == security.id)
        )
        latest_doc = session.scalar(
            select(Document.published_at)
            .where(Document.security_id == security.id)
            .order_by(Document.published_at.desc())
            .limit(1)
        )
        metric = session.get(ValuationMetric, (security.market, security.code))
        stats = security_stats(session, security)
        stat_values = {
            cell.get("key"): cell.get("value")
            for group in stats.get("groups") or []
            for cell in group.get("cells") or []
        }

        def pick(key: str, fallback: Any) -> Any:
            value = stat_values.get(key)
            return value if value is not None else fallback

        return {
            "security": {
                "id": security.id,
                "code": security.code,
                "name": security.name,
                "market": security.market,
                "industry": security.industry,
            },
            "as_of": stats.get("as_of") or (snapshot.as_of if snapshot else ""),
            "last_price": snapshot.last_price if snapshot else None,
            "market_cap": pick("market_cap", snapshot.market_cap if snapshot else None),
            "pe_ttm": pick("pe_ttm", snapshot.pe_ttm if snapshot else None),
            "pb": pick("pb", snapshot.pb if snapshot else None),
            "return_1y_pct": snapshot.return_1y_pct if snapshot else None,
            "distance_from_52w_high_pct": pick(
                "distance_from_52w_high_pct",
                snapshot.distance_from_52w_high_pct if snapshot else None,
            ),
            # 三年分位/ROE 以关键统计口径为准（优先最新报告期 ROE），缺失再回落估值指标
            "pe_percentile_3y": pick(
                "pe_percentile_3y", metric.pe_percentile_3y if metric else None
            ),
            "pb_percentile_3y": pick(
                "pb_percentile_3y", metric.pb_percentile_3y if metric else None
            ),
            "roe_now": pick("roe_pct", metric.roe_now if metric else None),
            "roe_trend_3y": pick("roe_trend_3y", metric.roe_trend_3y if metric else None),
            "documents": doc_count or 0,
            "latest_document": latest_doc or "",
            "warning": warning,
        }

    return _cached(f"brief:{security.id}", 120, build)


def _watchlist_price_parts(
    securities: list[Security],
) -> list[tuple[float | None, float | None, str]]:
    """自选清单的（现价, 昨收, 行情时间）：走统一行情层（5 秒合并 + 总预算），漏的再逐只补。"""
    from stock_agent import live_quotes
    from stock_agent.services import as_candidate
    from stock_agent.sources.market import fetch_market_snapshot_light, tencent_symbol

    if not securities:
        return []
    symbols = [tencent_symbol(as_candidate(security)) for security in securities]
    try:
        raw = live_quotes.get_quotes(symbols)
    except Exception as exc:  # noqa: BLE001 - 批量失败就退到逐只
        logger.info("自选批量取价失败：%s", exc)
        raw = {}

    parts: list[tuple[float | None, float | None, str]] = []
    missing: list[int] = []
    for index, symbol in enumerate(symbols):
        quote = raw.get("v_" + symbol) or raw.get(symbol) or {}
        last = quote.get("last_price")
        prev = quote.get("prev_close")
        price = float(last) if isinstance(last, (int, float)) and last > 0 else None
        prev_close = float(prev) if isinstance(prev, (int, float)) and prev > 0 else None
        parts.append((price, prev_close, str(quote.get("as_of") or "")))
        if price is None:
            missing.append(index)

    def price_of(index: int) -> float | None:
        try:
            return fetch_market_snapshot_light(as_candidate(securities[index])).last_price
        except Exception as exc:  # noqa: BLE001 - 取不到价就空着，别让整页报错
            logger.info("自选取价失败 %s: %s", securities[index].symbol, exc)
            return None

    # 批量里漏了的（停牌、代码特殊）再逐只补一次；逐只补只拿现价，昨收与时间留空
    if missing:
        with ThreadPoolExecutor(max_workers=6) as pool:
            for index, price in zip(missing, pool.map(price_of, missing), strict=True):
                parts[index] = (price, None, "")
    return parts


def _watchlist_prices(securities: list[Security]) -> list[float | None]:
    """自选清单的现价（保留旧入口，取值逻辑在 _watchlist_price_parts）。"""
    return [price for price, _, _ in _watchlist_price_parts(securities)]


def watchlist_spaces(session: Session, ttl: int = 120) -> dict[int, dict[str, Any]]:
    """列表页用的"目标价空间"：现价 vs 目标区间。

    目标价（研报结论）按 ttl 缓存；现价走统一行情层，与自选报价共用同一份快照，
    不再各自缓存两分钟、也不再重复取价。
    """
    from stock_agent.repository import latest_report

    items = list(session.scalars(select(Watchlist).where(Watchlist.active.is_(True))).all())

    def build_targets() -> dict[int, dict[str, Any]]:
        targets: dict[int, dict[str, Any]] = {}
        for item in items:
            latest = latest_report(session, item.security_id)
            if not latest:
                targets[item.security_id] = {"status": "no_report"}
                continue
            payload = json.loads(latest[0].payload_json)
            if payload.get("target_price_status") != "resolved" or not payload.get(
                "target_price_low"
            ):
                targets[item.security_id] = {"status": "no_target"}
                continue
            low = float(payload["target_price_low"])
            high = float(payload.get("target_price_high") or low)
            targets[item.security_id] = {
                "status": "ok",
                "target_low": low,
                "target_high": high,
            }
        return targets

    targets = _cached("watchlist_spaces", ttl, build_targets)
    prices = _watchlist_prices([item.security for item in items])

    spaces: dict[int, dict[str, Any]] = {}
    for item, price in zip(items, prices, strict=True):
        base = targets.get(item.security_id) or {"status": "no_report"}
        if base["status"] != "ok":
            spaces[item.security_id] = dict(base)
            continue
        low = base["target_low"]
        high = base["target_high"]
        if not price or price <= 0:
            spaces[item.security_id] = {
                "status": "no_price",
                "target_low": low,
                "target_high": high,
            }
            continue
        mid = (low + high) / 2
        spaces[item.security_id] = {
            "status": "ok",
            "price": price,
            "target_low": low,
            "target_high": high,
            # 与复盘页同一口径：按目标区间中值算
            "target_mid": round(mid, 2),
            "upside_pct": round((mid - price) / price * 100, 1),
        }
    return spaces


def watchlist_quotes(session: Session, ttl: int = 120) -> dict[int, dict[str, Any]]:
    """自选列表用的「现价 + 估值分位」：不依赖研报目标价，每只都给。

    价格走统一行情层（5 秒合并，失败返回上次快照）；估值分位读本地表，按 ttl
    缓存（盘中基本不变）。自选名单一变，清单指纹跟着变，不会拿旧名单的估值糊弄。
    """
    items = list(session.scalars(select(Watchlist).where(Watchlist.active.is_(True))).all())
    if not items:
        return {}
    signature = ",".join(str(item.security_id) for item in items)

    def build_metrics() -> dict[int, dict[str, Any]]:
        rows = session.scalars(
            select(ValuationMetric).where(
                ValuationMetric.market.in_({item.security.market for item in items}),
                ValuationMetric.code.in_({item.security.code for item in items}),
            )
        ).all()
        by_key = {(row.market, row.code): row for row in rows}
        metrics: dict[int, dict[str, Any]] = {}
        for item in items:
            row = by_key.get((item.security.market, item.security.code))
            metrics[item.security_id] = {
                "pe_now": row.pe_now if row else None,
                "pb_now": row.pb_now if row else None,
                "roe_now": row.roe_now if row else None,
                "pe_percentile_3y": row.pe_percentile_3y if row else None,
                "pb_percentile_3y": row.pb_percentile_3y if row else None,
                "roe_trend_3y": row.roe_trend_3y if row else None,
                "as_of": row.as_of if row else "",
            }
        return metrics

    metrics = _cached(f"watchlist_metrics:{signature}", ttl, build_metrics)
    parts = _watchlist_price_parts([item.security for item in items])

    quotes: dict[int, dict[str, Any]] = {}
    for item, (price, prev_close, quote_as_of) in zip(items, parts, strict=True):
        change_pct = (
            round((price - prev_close) / prev_close * 100, 2)
            if price is not None and prev_close is not None
            else None
        )
        quotes[item.security_id] = {
            "price": price,
            "prev_close": prev_close,
            "change_pct": change_pct,
            "quote_as_of": quote_as_of,
            **metrics.get(
                item.security_id,
                {
                    "pe_now": None,
                    "pb_now": None,
                    "roe_now": None,
                    "pe_percentile_3y": None,
                    "pb_percentile_3y": None,
                    "roe_trend_3y": None,
                    "as_of": "",
                },
            ),
        }
    return quotes


def repair_due_dates(session: Session) -> int:
    """把历史上算错或缺失的到期日补齐。

    两种坏数据：一是"2026年报收入增速"被按偏移量算成 4052 年（永远不到期），
    二是模型没给有效期、due_at 留空（永远不被复核）。两种都等于跟踪项被静默丢掉。
    """
    horizon = utcnow() + timedelta(days=1825)
    fixed = 0
    for row in session.scalars(select(Checkpoint).where(Checkpoint.status == OPEN)):
        due = row.due_at
        if due is not None and due.tzinfo is None:
            due = due.replace(tzinfo=UTC)
        if due is None:
            row.due_at = due_from_window(row.text) or _default_due(row.kind)
        elif due > horizon:
            row.due_at = due_from_window(row.text) or _default_due(row.kind)
        else:
            continue
        if row.due_at is not None:
            fixed += 1
    if fixed:
        session.commit()
    return fixed
