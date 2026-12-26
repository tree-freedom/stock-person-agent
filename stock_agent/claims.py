"""我的判断：把研报里可证伪的判断沉淀成长期资产。

研报是一次性产物，判断是长期资产。这里做四件事：

1. 抽取：从一份研报里抽出判断（一条主张 + 最多三条催化剂）；
2. 落库：同一身份（范围+类型+位置）只留一条，内容变了就更新正文、升版本，
   旧版本存进 history，"我当初为什么这么判断"不会随更新一起消失；
3. 装配：把已有的判断装回下一次深研的上下文，让沉淀真的被用上，而不是躺着；
4. 查询：「我的判断」视图，以及人工确认/否证。

两个边界，都是为了别让清单膨胀到没人看：
- kind 只有 thesis（主张）和 catalyst（催化剂）。目标价、回归路径、低估依据、
  价值陷阱不单独成条，它们合进主张的 basis / mechanism / time_window。
- status 记的是研究进度（观察/验证中/已兑现/已否证/作废），不是买卖建议。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from stock_agent.database import (
    Analysis,
    Checkpoint,
    Claim,
    Document,
    Evidence,
    IndustryPlan,
    Security,
    SecurityIndustry,
)
from stock_agent.models import ResearchReport

logger = logging.getLogger(__name__)

THESIS = "thesis"
CATALYST = "catalyst"
CLAIM_KINDS = (THESIS, CATALYST)
KIND_LABELS = {THESIS: "主张", CATALYST: "催化剂"}

WATCH = "watch"
VALIDATING = "validating"
VERIFIED = "verified"
REJECTED = "rejected"
VOID = "void"
CLAIM_STATUSES = (WATCH, VALIDATING, VERIFIED, REJECTED, VOID)
STATUS_LABELS = {
    WATCH: "观察",
    VALIDATING: "验证中",
    VERIFIED: "已兑现",
    REJECTED: "已否证",
    VOID: "作废",
}

SCOPE_SECURITY = "security"
SCOPE_SECTOR = "sector"

# origin：这条判断是谁说的。模型抽的是 model，人改过的记 human。
MODEL = "model"
HUMAN = "human"

# 一份研报最多沉淀这么多条催化剂：再多就是材料的搬运，不是判断
MAX_CATALYSTS = 3
MAX_STATEMENT = 400
MAX_BASIS = 2000
MAX_EVIDENCE_PER_CLAIM = 8
MAX_HISTORY = 10


class ClaimError(ValueError):
    """判断参数不对。"""


class ClaimNotFound(ClaimError):
    """要改的那条判断不存在。"""


@dataclass
class ClaimDraft:
    """一份研报抽出来的一条判断，还没落库。"""

    kind: str
    slot: str = ""
    statement: str = ""
    basis: str = ""
    mechanism: str = ""
    anchors: dict[str, str] = field(default_factory=dict)
    time_window: str = ""
    invalidations: list[str] = field(default_factory=list)
    milestones: list[str] = field(default_factory=list)
    evidence: list[dict[str, Any]] = field(default_factory=list)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _iso(value: datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


def _load_json(text: str | None, default: Any) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return default


def _load_list(text: str | None) -> list[str]:
    value = _load_json(text, [])
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]


def _load_dicts(text: str | None) -> list[dict[str, Any]]:
    """历史版本是结构化的，不能压成字符串——前端要读里面的 version 和 statement。"""
    value = _load_json(text, [])
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _norm_title(text: str) -> str:
    """标题归一：只用来认"是不是同一条催化剂"，不参与内容比较。"""
    return re.sub(r"[\s，,。.、:：;；\-—_·]+", "", (text or "").strip().lower())


def _digest(title: str, url: str | None, page: int | None, statement: str) -> str:
    raw = f"{title}|{url or ''}|{page if page is not None else ''}|{statement}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _collect_evidence(
    *groups: list[Any], limit: int = MAX_EVIDENCE_PER_CLAIM
) -> list[dict[str, Any]]:
    """把研报里的证据条目收成可落库的行，按内容指纹去重。"""
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for group in groups:
        # 传进来的可能是"证据条目"，也可能是"证据条目的列表"，两种都要摊平
        items = group or []
        if items and isinstance(items[0], list):
            items = [entry for sub in items for entry in sub]
        for item in items:
            title = (getattr(item, "source_title", "") or "").strip()
            statement = (getattr(item, "statement", "") or "").strip()
            url = getattr(item, "source_url", None)
            page = getattr(item, "page", None)
            digest = _digest(title, url, page, statement)
            if digest in seen:
                continue
            seen.add(digest)
            rows.append(
                {
                    "source_type": getattr(item, "source_type", "") or "",
                    "source_title": title[:256],
                    "source_url": url or "",
                    "page": page,
                    "content": statement[:2000],
                    "sha256": digest,
                }
            )
            if len(rows) >= limit:
                return rows
    return rows


def _thesis_draft(report: ResearchReport) -> ClaimDraft | None:
    """主判断：研报的一句话观点 + 它凭什么这么看。"""
    # 先用模型显式写的那条判断；老研报没有这个字段，退回 one_line_view。
    statement = (report.claim_statement or "").strip()
    if not statement:
        statement = (report.one_line_view or "").strip()
    if not statement:
        statement = (report.valuation_view or "").strip()
    if not statement:
        return None

    lines: list[str] = []
    if report.valuation_view and report.valuation_view.strip() != statement:
        lines.append(f"估值判断：{report.valuation_view.strip()}")
    if report.target_price_status == "resolved" and report.target_price_low:
        low = report.target_price_low
        high = report.target_price_high or low
        lines.append(f"目标价区间：{low:.2f}–{high:.2f}")
    if report.target_price_basis:
        lines.append(f"目标价依据：{report.target_price_basis}")
    for point in report.undervaluation_hypotheses[:3]:
        lines.append(f"低估依据：{point.title}｜{point.analysis}")
    for point in report.value_trap_risks[:3]:
        lines.append(f"价值陷阱：{point.title}｜{point.analysis}")

    regression = report.valuation_regression
    mechanism = ""
    anchors: dict[str, str] = {}
    time_window = (report.valid_until or "").strip()
    milestones: list[str] = []
    invalidations: list[str] = []
    if regression is not None:
        mechanism = regression.mechanism
        anchors = {
            "current": (regression.current_anchor or "").strip(),
            "target": (regression.target_anchor or "").strip(),
        }
        if regression.path:
            lines.append(f"回归路径：{regression.path}")
        if regression.time_window:
            time_window = regression.time_window
        milestones = [item for item in regression.milestones if item]
        invalidations = [item for item in regression.invalidation_conditions if item]
    if report.invalidation_condition:
        invalidations = [report.invalidation_condition, *invalidations]

    evidence = _collect_evidence(
        *(point.evidence for point in report.undervaluation_hypotheses),
        *(point.evidence for point in report.value_trap_risks),
        *(metric.evidence for metric in report.financial_metrics),
        *(point.evidence for point in report.strengths),
    )
    return ClaimDraft(
        kind=THESIS,
        slot="main",
        statement=statement[:MAX_STATEMENT],
        basis="\n".join(lines)[:MAX_BASIS],
        mechanism=mechanism,
        anchors=anchors,
        time_window=time_window,
        invalidations=invalidations[:6],
        milestones=milestones[:6],
        evidence=evidence,
    )


def _catalyst_draft(catalyst: Any) -> ClaimDraft:
    basis = "\n".join(
        part
        for part in (
            f"影响路径：{catalyst.impact_path}" if catalyst.impact_path else "",
            f"类别：{catalyst.category}" if catalyst.category else "",
            f"定价程度：{catalyst.priced_in}" if catalyst.priced_in else "",
        )
        if part
    )
    return ClaimDraft(
        kind=CATALYST,
        statement=(catalyst.title or "").strip()[:MAX_STATEMENT],
        basis=basis[:MAX_BASIS],
        time_window=(catalyst.time_window or "").strip(),
        invalidations=[item for item in catalyst.invalidation_conditions if item][:6],
        milestones=[item for item in catalyst.confirmation_signals if item][:6],
        evidence=_collect_evidence(catalyst.evidence, limit=6),
    )


def extract_claims(report: ResearchReport) -> list[ClaimDraft]:
    """从一份研报里抽出判断。一条主张 + 最多三条催化剂。"""
    drafts: list[ClaimDraft] = []
    thesis = _thesis_draft(report)
    if thesis is not None:
        drafts.append(thesis)
    for catalyst in report.catalysts[:MAX_CATALYSTS]:
        if not (catalyst.title or "").strip():
            continue
        drafts.append(_catalyst_draft(catalyst))
    return drafts


def sector_scope_key(market: str, level1: str, level2: str = "") -> str:
    """赛道范围的口径必须和赛道计划一致，否则赛道判断接不上。"""
    return f"{market}|{level1 or ''}|{level2 or ''}"


def _assign_slots(
    db: Session, scope_type: str, scope_key: str, drafts: list[ClaimDraft]
) -> None:
    """给催化剂分配稳定的位置。

    位置不能拿标题当：标题改一个字就变成新判断，旧的那条永远挂着。
    这里按标题认领老位置，认领不到再取一个没用过的位置。
    """
    rows = db.scalars(
        select(Claim).where(
            Claim.scope_type == scope_type, Claim.scope_key == scope_key
        )
    ).all()
    catalyst_rows = [row for row in rows if row.kind == CATALYST]
    by_title: dict[str, Claim] = {}
    for row in catalyst_rows:
        by_title.setdefault(_norm_title(row.statement), row)
    used = {row.slot for row in catalyst_rows}
    index = 0
    for draft in drafts:
        if draft.kind != CATALYST:
            continue
        matched = by_title.get(_norm_title(draft.statement))
        if matched is not None:
            draft.slot = matched.slot
            continue
        while f"c{index}" in used:
            index += 1
        draft.slot = f"c{index}"
        used.add(draft.slot)
        index += 1


def _push_history(row: Claim) -> None:
    history = _load_dicts(row.history)
    history.append(
        {
            "version": row.version,
            "statement": row.statement,
            "basis": row.basis or "",
            "at": _iso(row.updated_at) or _now_iso(),
        }
    )
    row.history = json.dumps(history[-MAX_HISTORY:], ensure_ascii=False)


def _apply_draft(row: Claim, draft: ClaimDraft) -> None:
    """把草稿写进行情。内容变了就升版本，旧版本留档。"""
    anchors = json.dumps(draft.anchors, ensure_ascii=False)
    invalidations = json.dumps(draft.invalidations, ensure_ascii=False)
    milestones = json.dumps(draft.milestones, ensure_ascii=False)
    changed = (
        (row.statement or "") != draft.statement
        or (row.basis or "") != draft.basis
        or (row.mechanism or "") != draft.mechanism
        or (row.anchors or "") != anchors
        or (row.time_window or "") != draft.time_window
        or (row.invalidations or "") != invalidations
        or (row.milestones or "") != milestones
    )
    if row.id is not None and changed:
        _push_history(row)
        row.version = row.version + 1
        # 内容变了就是一条待重新验证的判断，之前"已兑现"不能顺延过去
        row.status = WATCH
    row.statement = draft.statement
    row.basis = draft.basis
    row.mechanism = draft.mechanism
    row.anchors = anchors
    row.time_window = draft.time_window
    row.invalidations = invalidations
    row.milestones = milestones
    if row.status == VOID:
        row.status = WATCH


def _write_evidence(
    db: Session, claim: Claim, security_id: int, items: list[dict[str, Any]]
) -> int:
    if not items:
        return 0
    documents = db.scalars(
        select(Document).where(Document.security_id == security_id)
    ).all()
    by_url = {doc.source_url: doc for doc in documents if doc.source_url}
    by_title = {doc.title: doc for doc in documents}
    existing = {
        row.sha256
        for row in db.scalars(select(Evidence).where(Evidence.claim_id == claim.id)).all()
    }
    added = 0
    for item in items:
        digest = item["sha256"]
        if digest in existing:
            continue
        doc = by_url.get(item["source_url"]) if item["source_url"] else None
        if doc is None and item["source_title"]:
            doc = by_title.get(item["source_title"])
        db.add(
            Evidence(
                claim_id=claim.id,
                security_id=security_id,
                document_id=doc.id if doc else None,
                source_type=item["source_type"],
                source_title=item["source_title"],
                source_url=item["source_url"],
                page=item["page"],
                content=item["content"],
                sha256=digest,
            )
        )
        existing.add(digest)
        added += 1
    return added


def _link_checkpoints(
    db: Session, security_id: int, analysis_id: int, claims: list[Claim]
) -> None:
    """把判断挂到它的跟踪项上：判断说"我信什么"，跟踪项管"什么时候核对"。"""
    rows = db.scalars(
        select(Checkpoint).where(
            Checkpoint.security_id == security_id,
            Checkpoint.analysis_id == analysis_id,
        )
    ).all()
    by_kind_text = {(row.kind, row.text): row for row in rows}
    # 主张只能挂一个跟踪项：目标价最可核对，没有目标价就挂回归路径，再没有挂失效条件。
    # 靠字典顺序挑会随插入顺序变，同一条判断两次挂到不同的项上。
    thesis_priority = ("target", "regression", "invalidation")
    for claim in claims:
        if claim.kind == CATALYST:
            target = by_kind_text.get(("catalyst", claim.statement[:200]))
        else:
            target = None
            for kind in thesis_priority:
                matched = next((row for row in rows if row.kind == kind), None)
                if matched is not None:
                    target = matched
                    break
        if target is not None:
            claim.checkpoint_id = target.id


def build_claims(
    db: Session, analysis: Analysis, report: ResearchReport
) -> list[Claim]:
    """把一份研报里的判断沉淀成长期对象。

    同一身份（范围+类型+位置）只留一条：内容没变就原地不动，
    变了就更新正文、升版本、把旧版本存进 history。
    新研报不再提的催化剂置作废，不删除——它曾经是我的判断，留着能看出判断怎么变的。
    """
    scope_type = SCOPE_SECURITY
    scope_key = str(analysis.security_id)
    drafts = extract_claims(report)
    if not drafts:
        return []
    _assign_slots(db, scope_type, scope_key, drafts)

    rows = db.scalars(
        select(Claim).where(
            Claim.scope_type == scope_type, Claim.scope_key == scope_key
        )
    ).all()
    by_identity = {(row.kind, row.slot): row for row in rows}
    touched: list[Claim] = []
    pairs: list[tuple[Claim, list[dict[str, Any]]]] = []
    matched: set[tuple[str, str]] = set()
    for draft in drafts:
        identity = (draft.kind, draft.slot)
        matched.add(identity)
        row = by_identity.get(identity)
        if row is None:
            row = Claim(
                scope_type=scope_type,
                scope_key=scope_key,
                security_id=analysis.security_id,
                kind=draft.kind,
                slot=draft.slot,
                origin="model",
            )
            db.add(row)
        _apply_draft(row, draft)
        row.source_analysis_id = analysis.id
        touched.append(row)
        pairs.append((row, draft.evidence))

    for row in rows:
        if row.kind != CATALYST:
            continue
        if (row.kind, row.slot) in matched:
            continue
        if row.status != VOID:
            row.status = VOID

    db.commit()
    for row, items in pairs:
        _write_evidence(db, row, analysis.security_id, items)
    _link_checkpoints(db, analysis.security_id, analysis.id, touched)
    db.commit()
    return touched


def backfill_claims(db: Session) -> int:
    """给升级前就存在的研报补判断。每票只取最新一版，跑两次结果一样。"""
    pairs = db.execute(
        select(Analysis.security_id, func.max(Analysis.id))
        .where(Analysis.analysis_type == "deep_research")
        .group_by(Analysis.security_id)
    ).all()
    total = 0
    for _security_id, analysis_id in pairs:
        analysis = db.get(Analysis, analysis_id)
        if analysis is None:
            continue
        try:
            report = ResearchReport.model_validate_json(analysis.payload_json)
        except Exception as exc:  # noqa: BLE001 - 一份坏研报不该挡住整轮回填
            logger.warning("研报 %s 解析失败，跳过回填：%s", analysis_id, exc)
            continue
        total += len(build_claims(db, analysis, report))
    return total


def sync_sector_claims(db: Session) -> int:
    """把赛道计划里的判断也变成判断对象，这样深研时能带上赛道的看法。"""
    total = 0
    for plan in db.scalars(select(IndustryPlan)).all():
        thesis = (plan.thesis or "").strip()
        if not thesis:
            continue
        key = sector_scope_key(plan.market, plan.level1, plan.level2)
        row = db.scalar(
            select(Claim).where(
                Claim.scope_type == SCOPE_SECTOR,
                Claim.scope_key == key,
                Claim.kind == THESIS,
                Claim.slot == "main",
            )
        )
        focus = (plan.focus or "").strip()
        if row is None:
            db.add(
                Claim(
                    scope_type=SCOPE_SECTOR,
                    scope_key=key,
                    security_id=None,
                    kind=THESIS,
                    slot="main",
                    statement=thesis[:MAX_STATEMENT],
                    basis=focus[:MAX_BASIS],
                    origin="human",
                    status=WATCH,
                )
            )
            total += 1
            continue
        if row.statement != thesis or (row.basis or "") != focus:
            _push_history(row)
            row.version = row.version + 1
            row.statement = thesis[:MAX_STATEMENT]
            row.basis = focus[:MAX_BASIS]
            row.origin = "human"
            row.status = WATCH
            total += 1
    db.commit()
    return total


def _security_sector(db: Session, security: Security) -> tuple[str, str] | None:
    row = db.scalar(
        select(SecurityIndustry).where(
            SecurityIndustry.market == security.market,
            SecurityIndustry.code == security.code,
        )
    )
    if row is None or not row.level1:
        return None
    return (SCOPE_SECTOR, sector_scope_key(security.market, row.level1, row.level2 or ""))


def prior_claims(
    db: Session, security: Security, limit: int = 12
) -> list[dict[str, Any]]:
    """把已有的判断装成下一次深研要带上的上下文。

    带个股自己的判断和它所在赛道的判断；作废的不带。
    """
    scopes = [(SCOPE_SECURITY, str(security.id))]
    sector = _security_sector(db, security)
    if sector is not None:
        scopes.append(sector)
    rows = db.scalars(
        select(Claim)
        .where(
            Claim.scope_type.in_([item[0] for item in scopes]),
            Claim.scope_key.in_([item[1] for item in scopes]),
            Claim.status != VOID,
        )
        .order_by(Claim.updated_at.desc())
    ).all()
    ordered = sorted(
        rows,
        key=lambda row: (
            0 if row.scope_type == SCOPE_SECURITY else 1,
            0 if row.kind == THESIS else 1,
            -(row.version or 0),
        ),
    )
    return [_compact_claim(row) for row in ordered[:limit]]


def _compact_claim(row: Claim) -> dict[str, Any]:
    return {
        "scope": "个股" if row.scope_type == SCOPE_SECURITY else "赛道",
        "kind": KIND_LABELS.get(row.kind, row.kind),
        "statement": row.statement,
        "basis": (row.basis or "")[:600],
        "status": STATUS_LABELS.get(row.status, row.status),
        "version": row.version,
        "time_window": row.time_window or "",
        "invalidations": _load_list(row.invalidations)[:4],
        "milestones": _load_list(row.milestones)[:4],
    }


def claim_json(row: Claim) -> dict[str, Any]:
    return {
        "id": row.id,
        "scope_type": row.scope_type,
        "scope_key": row.scope_key,
        "security_id": row.security_id,
        "kind": row.kind,
        "kind_label": KIND_LABELS.get(row.kind, row.kind),
        "slot": row.slot,
        "statement": row.statement,
        "basis": row.basis or "",
        "mechanism": row.mechanism or "",
        "anchors": _load_json(row.anchors, {}),
        "time_window": row.time_window or "",
        "invalidations": _load_list(row.invalidations),
        "milestones": _load_list(row.milestones),
        "status": row.status,
        "status_label": STATUS_LABELS.get(row.status, row.status),
        "origin": row.origin,
        "version": row.version,
        "history": _load_dicts(row.history),
        "source_analysis_id": row.source_analysis_id,
        "checkpoint_id": row.checkpoint_id,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def list_claims(
    db: Session,
    *,
    status: str = "",
    kind: str = "",
    scope_type: str = "",
    security_id: int | None = None,
    q: str = "",
    limit: int = 200,
) -> list[dict[str, Any]]:
    statement = select(Claim)
    if status:
        statement = statement.where(Claim.status == status)
    if kind:
        statement = statement.where(Claim.kind == kind)
    if scope_type:
        statement = statement.where(Claim.scope_type == scope_type)
    if security_id is not None:
        statement = statement.where(Claim.security_id == security_id)
    if q:
        # 先过滤再分页：否则第 200 条之后的判断永远搜不到
        needle = q.strip()
        statement = statement.where(
            or_(
                Claim.statement.contains(needle),
                Claim.basis.contains(needle),
            )
        )
    rows = db.scalars(statement.order_by(Claim.updated_at.desc()).limit(limit)).all()
    names = _security_names(db, {row.security_id for row in rows if row.security_id})
    items = []
    for row in rows:
        payload = claim_json(row)
        name, code = names.get(row.security_id, ("", ""))
        payload["security_name"] = name
        payload["security_code"] = code
        items.append(payload)
    return items


def _security_names(db: Session, ids: set[int]) -> dict[int, tuple[str, str]]:
    if not ids:
        return {}
    rows = db.scalars(select(Security).where(Security.id.in_(ids))).all()
    return {row.id: (row.name or "", row.code) for row in rows}


def claim_evidence(db: Session, claim_id: int) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(Evidence)
        .where(Evidence.claim_id == claim_id)
        .order_by(Evidence.id.desc())
    ).all()
    return [
        {
            "id": row.id,
            "source_type": row.source_type,
            "source_title": row.source_title,
            "source_url": row.source_url,
            "page": row.page,
            "content": row.content,
            "document_id": row.document_id,
        }
        for row in rows
    ]


def update_claim(
    db: Session,
    claim_id: int,
    *,
    status: str | None = None,
    statement: str | None = None,
    basis: str | None = None,
) -> dict[str, Any]:
    """人工确认/否证，或直接改写判断正文。人改过的判断 origin 记 human。"""
    row = db.get(Claim, claim_id)
    if row is None:
        raise ClaimNotFound("这条判断不存在")
    if status is not None:
        if status not in CLAIM_STATUSES:
            raise ClaimError(f"状态只能是：{'、'.join(CLAIM_STATUSES)}")
        row.status = status
    if statement is not None and statement.strip() != (row.statement or ""):
        _push_history(row)
        row.version = row.version + 1
        row.statement = statement.strip()[:MAX_STATEMENT]
        row.origin = "human"
    if basis is not None and basis.strip() != (row.basis or ""):
        row.basis = basis.strip()[:MAX_BASIS]
        row.origin = "human"
    db.commit()
    return claim_json(row)
