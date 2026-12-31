"""研究工作台（批 1）后端底座：5 张表与账号隔离的业务逻辑。

范围（本批只做底座）：
- 研究项目 research_projects：按账号 + 标的，一只票一个项目（唯一约束 + 进入幂等）；
- 步骤 research_steps、资料 research_materials、笔记 research_notes、要盯的事
  research_watch_items 都按 project_id 挂在项目下，删除项目时一起删（批 2 的收集进度
  research_collect_status 同样随项目删除）；
- 全部继承 UserOwned，由作用域会话自动按账号过滤；跨账号按 id 访问一律 404；
- 笔记留改动历史（快照存在 research_notes.history_json，不另建第 6 张表），
  有长度上限，超限直接拒绝；
- 不调模型、不做自动收集、不做转判断点：这些留给后续批次，本批只留字段。
"""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from stock_agent.database import (
    RESEARCH_REVIEW_ALERT_PREFIX,
    RESEARCH_WATCH_ALERT_PREFIX,
    Alert,
    AlertAck,
    Analysis,
    Checkpoint,
    Document,
    ResearchCollectStatus,
    ResearchMaterial,
    ResearchNote,
    ResearchProject,
    ResearchStep,
    ResearchWatchItem,
    Security,
    utcnow,
)

PROJECT_STATUS_LABELS: dict[str, str] = {
    "collecting": "收集中",
    "to_research": "待研究",
    "concluded": "已出结论",
    "recheck": "待复核",
}
DEFAULT_PROJECT_STATUS = "to_research"

MATERIAL_CATEGORY_LABELS: dict[str, str] = {
    "announcement": "公告",
    "financial_report": "财报",
    "news": "新闻",
    "industry_peer": "行业同业",
    # 批 2 自动收集会写这两类；只新增取值，原有分类与校验不变
    "market": "行情",
    "index": "指数",
    "upload": "自己上传",
}
DEFAULT_MATERIAL_CATEGORY = "announcement"

EVIDENCE_LEVEL_LABELS: dict[str, str] = {
    "fact": "事实",
    "estimate": "估算",
    "unverified": "没核到",
}
DEFAULT_EVIDENCE_LEVEL = "fact"

CREATED_FROM_VALUES = ("manual", "deep_research", "import")

NOTE_MAX_CHARS = 20000
NOTE_HISTORY_LIMIT = 20
NOTE_SOURCES = ("manual", "assistant", "import", "restore")
NOTE_PREVIEW_CHARS = 200

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ResearchNotFound(LookupError):
    """项目 / 步骤 / 资料 / 笔记 / 要盯的事不存在，或属于别的账号（一律 404）。"""


class ResearchInvalid(ValueError):
    """输入不合法（状态、日期、分类、超长等），接口回 422。"""


def _aware(stamp: datetime | None) -> datetime | None:
    if stamp is None:
        return None
    if stamp.tzinfo is None:
        return stamp.replace(tzinfo=UTC)
    return stamp


def _iso(stamp: datetime | None) -> str | None:
    aware = _aware(stamp)
    return aware.isoformat() if aware is not None else None


def _normalize_dt(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _normalize_newlines(value: str | None) -> str:
    return (value or "").replace("\r\n", "\n").replace("\r", "\n")


def _validate_date(value: str | None, *, field: str) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if not _DATE_RE.match(text):
        raise ResearchInvalid(f"{field}格式应为 YYYY-MM-DD")
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise ResearchInvalid(f"{field}不是有效日期") from exc
    return text


def _validate_choice(value: str | None, labels: dict[str, str], *, field: str) -> str:
    text = (value or "").strip()
    if text not in labels:
        raise ResearchInvalid(f"{field}不合法，可选：{' / '.join(labels)}")
    return text


def _validate_status(value: str | None) -> str:
    return _validate_choice(value, PROJECT_STATUS_LABELS, field="项目状态")


def _drop_pending_research_alerts(db: Session, patterns: list[str]) -> int:
    """删掉当前账号下指纹匹配这些前缀、还没处理的提醒；已处理的历史不动。"""
    if not patterns:
        return 0
    acked = select(AlertAck.alert_id).where(AlertAck.alert_id == Alert.id).exists()
    rows = list(
        db.scalars(
            select(Alert).where(
                or_(*(Alert.fingerprint.like(pattern) for pattern in patterns)),
                ~acked,
            )
        ).all()
    )
    for row in rows:
        db.delete(row)
    if rows:
        db.flush()
    return len(rows)


def _security_brief(security: Security | None) -> dict[str, Any] | None:
    if security is None:
        return None
    return {
        "id": int(security.id),
        "market": security.market,
        "code": security.code,
        "symbol": security.symbol,
        "name": security.name,
        "industry": security.industry,
    }


def resolve_security(
    db: Session,
    *,
    security_id: int | None = None,
    symbol: str | None = None,
    market: str | None = None,
    code: str | None = None,
) -> Security:
    """按 security_id 或 symbol / code 找已纳入研究的标的；找不到回 404。"""
    if security_id is not None:
        security = db.get(Security, int(security_id))
        if security is None:
            raise ResearchNotFound("标的不存在")
        return security
    if symbol and symbol.strip():
        security = db.scalar(
            select(Security).where(Security.symbol == symbol.strip().upper())
        )
        if security is not None:
            return security
    if code and str(code).strip():
        clean_code = str(code).strip().upper()
        stmt = select(Security).where(Security.code == clean_code)
        if market and market.strip():
            stmt = stmt.where(Security.market == market.strip().upper())
        security = db.scalar(stmt)
        if security is not None:
            return security
    raise ResearchNotFound("标的不存在")


# ---------------------------------------------------------------- 项目


def _project_counts(db: Session, project_id: int) -> dict[str, int]:
    steps_total = int(
        db.scalar(
            select(func.count())
            .select_from(ResearchStep)
            .where(ResearchStep.project_id == project_id)
        )
        or 0
    )
    steps_done = int(
        db.scalar(
            select(func.count())
            .select_from(ResearchStep)
            .where(ResearchStep.project_id == project_id, ResearchStep.done.is_(True))
        )
        or 0
    )
    materials = int(
        db.scalar(
            select(func.count())
            .select_from(ResearchMaterial)
            .where(ResearchMaterial.project_id == project_id)
        )
        or 0
    )
    watch_items = int(
        db.scalar(
            select(func.count())
            .select_from(ResearchWatchItem)
            .where(ResearchWatchItem.project_id == project_id)
        )
        or 0
    )
    note = db.scalar(
        select(ResearchNote).where(ResearchNote.project_id == project_id).limit(1)
    )
    return {
        "steps_total": steps_total,
        "steps_done": steps_done,
        "materials": materials,
        "watch_items": watch_items,
        "note_chars": len((note.content or "") if note is not None else ""),
    }


def project_json(db: Session, row: ResearchProject) -> dict[str, Any]:
    return {
        "id": row.id,
        "security_id": row.security_id,
        "security": _security_brief(db.get(Security, row.security_id)),
        "status": row.status,
        "status_label": PROJECT_STATUS_LABELS.get(row.status, row.status or ""),
        "last_researched_at": _iso(row.last_researched_at),
        "next_review_date": row.next_review_date or None,
        "missing_note": row.missing_note or "",
        "created_from": row.created_from or "manual",
        "counts": _project_counts(db, row.id),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def list_projects(db: Session, *, security_id: int | None = None) -> list[dict[str, Any]]:
    stmt = select(ResearchProject).order_by(
        ResearchProject.updated_at.desc(), ResearchProject.id.desc()
    )
    if security_id is not None:
        stmt = stmt.where(ResearchProject.security_id == int(security_id))
    rows = list(db.scalars(stmt).all())
    return [project_json(db, row) for row in rows]


def get_project_row(db: Session, project_id: int) -> ResearchProject:
    row = db.get(ResearchProject, int(project_id))
    if row is None:
        raise ResearchNotFound("研究项目不存在")
    return row


def get_project(db: Session, project_id: int) -> dict[str, Any]:
    row = get_project_row(db, project_id)
    return project_json(db, row)


def enter_project(
    db: Session,
    *,
    security_id: int | None = None,
    symbol: str | None = None,
    market: str | None = None,
    code: str | None = None,
    status: str | None = None,
    next_review_date: str | None = None,
    missing_note: str | None = None,
    created_from: str = "manual",
) -> tuple[dict[str, Any], bool]:
    """进入一只票的研究项目：已有就返回已有项目（幂等），没有才新建。

    返回 (project_json, created)；重复进入不会产生第二个项目，也不会覆盖已有内容。
    """
    security = resolve_security(
        db, security_id=security_id, symbol=symbol, market=market, code=code
    )
    existing = db.scalar(
        select(ResearchProject).where(ResearchProject.security_id == security.id)
    )
    if existing is not None:
        return project_json(db, existing), False
    clean_status = (
        _validate_status(status) if status is not None else DEFAULT_PROJECT_STATUS
    )
    clean_date = _validate_date(next_review_date, field="下次复核日")
    clean_from = (created_from or "manual").strip()
    if clean_from not in CREATED_FROM_VALUES:
        clean_from = "manual"
    now = utcnow()
    row = ResearchProject(
        security_id=security.id,
        status=clean_status,
        next_review_date=clean_date,
        missing_note=missing_note or "",
        created_from=clean_from,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        # 并发进入同一只票：唯一约束兜底，回滚后返回已经建好的那个项目
        db.rollback()
        existing = db.scalar(
            select(ResearchProject).where(ResearchProject.security_id == security.id)
        )
        if existing is None:
            raise
        return project_json(db, existing), False
    db.refresh(row)
    return project_json(db, row), True


def update_project(db: Session, project_id: int, changes: dict[str, Any]) -> dict[str, Any]:
    row = get_project_row(db, project_id)
    old_review = row.next_review_date
    if "status" in changes:
        row.status = _validate_status(changes["status"])
    if "last_researched_at" in changes:
        row.last_researched_at = _normalize_dt(changes["last_researched_at"])
    if "next_review_date" in changes:
        row.next_review_date = _validate_date(
            changes["next_review_date"], field="下次复核日"
        )
        if row.next_review_date != old_review:
            _drop_pending_research_alerts(
                db, [f"{RESEARCH_REVIEW_ALERT_PREFIX}{row.id}:%"]
            )
    if "missing_note" in changes:
        row.missing_note = changes["missing_note"] or ""
    row.updated_at = utcnow()
    db.commit()
    db.refresh(row)
    return project_json(db, row)


def delete_project(db: Session, project_id: int) -> dict[str, Any]:
    """删除项目，并把它的步骤、资料、笔记、要盯的事和资料收集进度一起删掉。

    收集进度不删的话，SQLite 复用项目主键时新项目会继承旧的 running 状态。
    """
    row = get_project_row(db, project_id)
    watch_ids = [
        int(item.id)
        for item in db.scalars(
            select(ResearchWatchItem).where(ResearchWatchItem.project_id == row.id)
        ).all()
    ]
    _drop_pending_research_alerts(
        db,
        [f"{RESEARCH_REVIEW_ALERT_PREFIX}{row.id}:%"]
        + [f"{RESEARCH_WATCH_ALERT_PREFIX}{wid}:%" for wid in watch_ids],
    )
    deleted = {
        "steps": 0,
        "materials": 0,
        "notes": 0,
        "watch_items": 0,
        "collect_status": 0,
    }
    for model, key in (
        (ResearchStep, "steps"),
        (ResearchMaterial, "materials"),
        (ResearchNote, "notes"),
        (ResearchWatchItem, "watch_items"),
        (ResearchCollectStatus, "collect_status"),
    ):
        children = list(
            db.scalars(select(model).where(model.project_id == row.id)).all()
        )
        for child in children:
            db.delete(child)
        deleted[key] = len(children)
    db.delete(row)
    db.commit()
    return {"ok": True, "deleted_id": project_id, "deleted": deleted}


# ---------------------------------------------------------------- 步骤


def step_json(row: ResearchStep) -> dict[str, Any]:
    return {
        "id": row.id,
        "project_id": row.project_id,
        "position": row.position,
        "question": row.question or "",
        "material_hint": row.material_hint or "",
        "source_hint": row.source_hint or "",
        "pass_criteria": row.pass_criteria or "",
        "done": bool(row.done),
        "done_at": _iso(row.done_at),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def _get_step_row(db: Session, step_id: int) -> ResearchStep:
    row = db.get(ResearchStep, int(step_id))
    if row is None:
        raise ResearchNotFound("研究步骤不存在")
    return row


def list_steps(db: Session, project_id: int) -> list[dict[str, Any]]:
    project = get_project_row(db, project_id)
    rows = list(
        db.scalars(
            select(ResearchStep)
            .where(ResearchStep.project_id == project.id)
            .order_by(ResearchStep.position.asc(), ResearchStep.id.asc())
        ).all()
    )
    return [step_json(row) for row in rows]


def create_step(
    db: Session,
    project_id: int,
    *,
    position: int | None = None,
    question: str = "",
    material_hint: str = "",
    source_hint: str = "",
    pass_criteria: str = "",
    done: bool | None = False,
) -> dict[str, Any]:
    project = get_project_row(db, project_id)
    text = (question or "").strip()
    if not text:
        raise ResearchInvalid("步骤要回答的问题不能为空")
    if position is None:
        max_position = db.scalar(
            select(func.max(ResearchStep.position)).where(
                ResearchStep.project_id == project.id
            )
        )
        position = int(max_position) + 1 if max_position is not None else 0
    is_done = bool(done)
    now = utcnow()
    row = ResearchStep(
        project_id=project.id,
        position=int(position),
        question=text,
        material_hint=material_hint or "",
        source_hint=source_hint or "",
        pass_criteria=pass_criteria or "",
        done=is_done,
        done_at=now if is_done else None,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return step_json(row)


def get_step(db: Session, step_id: int) -> dict[str, Any]:
    return step_json(_get_step_row(db, step_id))


def update_step(db: Session, step_id: int, changes: dict[str, Any]) -> dict[str, Any]:
    row = _get_step_row(db, step_id)
    if "question" in changes:
        text = (changes["question"] or "").strip()
        if not text:
            raise ResearchInvalid("步骤要回答的问题不能为空")
        row.question = text
    for field in ("material_hint", "source_hint", "pass_criteria"):
        if field in changes:
            setattr(row, field, changes[field] or "")
    if "position" in changes and changes["position"] is not None:
        row.position = int(changes["position"])
    if "done" in changes and changes["done"] is not None:
        new_done = bool(changes["done"])
        if new_done and not row.done:
            row.done_at = utcnow()
        elif not new_done:
            row.done_at = None
        row.done = new_done
    row.updated_at = utcnow()
    db.commit()
    db.refresh(row)
    return step_json(row)


def delete_step(db: Session, step_id: int) -> dict[str, Any]:
    row = _get_step_row(db, step_id)
    db.delete(row)
    db.commit()
    return {"ok": True, "deleted_id": step_id}


STEPS_TABLE_HEADERS = ("#", "要回答的问题", "看哪份材料", "去哪查", "怎么判过关", "已搞定")


def _md_cell(value: Any) -> str:
    """Markdown 表格单元格：竖线转义、换行变 <br>，空值写「—」。"""
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return "—"
    return text.replace("|", "\\|").replace("\n", "<br>")


def steps_table_markdown(steps: list[dict[str, Any]]) -> str:
    """把步骤清单生成一张 Markdown 表格（笔记里的「插入步骤表」用）；空清单返回空串。"""
    if not steps:
        return ""
    ordered = sorted(
        steps,
        key=lambda item: (int(item.get("position") or 0), int(item.get("id") or 0)),
    )
    lines = [
        "| " + " | ".join(STEPS_TABLE_HEADERS) + " |",
        "| " + " | ".join("---" for _ in STEPS_TABLE_HEADERS) + " |",
    ]
    for index, step in enumerate(ordered, start=1):
        cells = [
            str(index),
            _md_cell(step.get("question")),
            _md_cell(step.get("material_hint")),
            _md_cell(step.get("source_hint")),
            _md_cell(step.get("pass_criteria")),
            "是" if step.get("done") else "否",
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def steps_table(db: Session, project_id: int) -> dict[str, Any]:
    steps = list_steps(db, project_id)
    return {
        "project_id": int(project_id),
        "total": len(steps),
        "markdown": steps_table_markdown(steps),
    }


# ---------------------------------------------------------------- 资料


def material_json(row: ResearchMaterial, *, with_content: bool = False) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": row.id,
        "project_id": row.project_id,
        "category": row.category,
        "category_label": MATERIAL_CATEGORY_LABELS.get(row.category, row.category or ""),
        "title": row.title or "",
        "source": row.source or "",
        "fetched_at": _iso(row.fetched_at),
        "url": row.url or "",
        "document_id": row.document_id,
        "file_path": row.file_path or "",
        "mime_type": row.mime_type or "",
        "size_bytes": int(row.size_bytes or 0),
        "sha256": row.sha256 or "",
        "evidence_level": row.evidence_level,
        "evidence_label": EVIDENCE_LEVEL_LABELS.get(
            row.evidence_level, row.evidence_level or ""
        ),
        "user_provided": bool(row.user_provided),
        "has_content": bool(row.content),
        "content_chars": len(row.content or ""),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }
    if with_content:
        payload["content"] = row.content or ""
    return payload


def _get_material_row(db: Session, material_id: int) -> ResearchMaterial:
    row = db.get(ResearchMaterial, int(material_id))
    if row is None:
        raise ResearchNotFound("研究资料不存在")
    return row


def list_materials(
    db: Session, project_id: int, *, category: str | None = None
) -> list[dict[str, Any]]:
    project = get_project_row(db, project_id)
    stmt = select(ResearchMaterial).where(ResearchMaterial.project_id == project.id)
    if category is not None and str(category).strip():
        clean = _validate_choice(
            category, MATERIAL_CATEGORY_LABELS, field="资料分类"
        )
        stmt = stmt.where(ResearchMaterial.category == clean)
    stmt = stmt.order_by(ResearchMaterial.fetched_at.desc(), ResearchMaterial.id.desc())
    rows = list(db.scalars(stmt).all())
    return [material_json(row) for row in rows]


def _validate_document_id(db: Session, document_id: int | None) -> int | None:
    if document_id is None:
        return None
    doc = db.get(Document, int(document_id))
    if doc is None:
        raise ResearchInvalid("引用的公告不存在")
    return int(document_id)


def create_material(
    db: Session,
    project_id: int,
    *,
    category: str = DEFAULT_MATERIAL_CATEGORY,
    title: str = "",
    source: str = "",
    fetched_at: datetime | None = None,
    url: str = "",
    document_id: int | None = None,
    file_path: str = "",
    mime_type: str = "",
    size_bytes: int = 0,
    sha256: str = "",
    evidence_level: str = DEFAULT_EVIDENCE_LEVEL,
    user_provided: bool = False,
    content: str = "",
) -> dict[str, Any]:
    project = get_project_row(db, project_id)
    clean_title = (title or "").strip()
    if not clean_title:
        raise ResearchInvalid("资料标题不能为空")
    if len(clean_title) > 500:
        raise ResearchInvalid("资料标题最多 500 字")
    clean_category = _validate_choice(
        category, MATERIAL_CATEGORY_LABELS, field="资料分类"
    )
    clean_evidence = _validate_choice(
        evidence_level, EVIDENCE_LEVEL_LABELS, field="证据标记"
    )
    fingerprint = (sha256 or "").strip()
    if len(fingerprint) > 64:
        raise ResearchInvalid("文件指纹最多 64 个字符")
    clean_document_id = _validate_document_id(db, document_id)
    now = utcnow()
    row = ResearchMaterial(
        project_id=project.id,
        category=clean_category,
        title=clean_title,
        source=(source or "").strip(),
        fetched_at=_normalize_dt(fetched_at) or now,
        url=(url or "").strip(),
        document_id=clean_document_id,
        file_path=(file_path or "").strip(),
        mime_type=(mime_type or "").strip()[:64],
        size_bytes=max(0, int(size_bytes or 0)),
        sha256=fingerprint,
        evidence_level=clean_evidence,
        user_provided=bool(user_provided),
        content=content or "",
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return material_json(row, with_content=True)


def get_material(db: Session, material_id: int) -> dict[str, Any]:
    return material_json(_get_material_row(db, material_id), with_content=True)


def update_material(
    db: Session, material_id: int, changes: dict[str, Any]
) -> dict[str, Any]:
    row = _get_material_row(db, material_id)
    if "title" in changes:
        clean_title = (changes["title"] or "").strip()
        if not clean_title:
            raise ResearchInvalid("资料标题不能为空")
        if len(clean_title) > 500:
            raise ResearchInvalid("资料标题最多 500 字")
        row.title = clean_title
    if "category" in changes:
        row.category = _validate_choice(
            changes["category"], MATERIAL_CATEGORY_LABELS, field="资料分类"
        )
    if "evidence_level" in changes:
        row.evidence_level = _validate_choice(
            changes["evidence_level"], EVIDENCE_LEVEL_LABELS, field="证据标记"
        )
    if "source" in changes:
        row.source = (changes["source"] or "").strip()
    if "fetched_at" in changes and changes["fetched_at"] is not None:
        row.fetched_at = _normalize_dt(changes["fetched_at"])
    if "url" in changes:
        row.url = (changes["url"] or "").strip()
    if "document_id" in changes:
        row.document_id = _validate_document_id(db, changes["document_id"])
    if "file_path" in changes:
        row.file_path = (changes["file_path"] or "").strip()
    if "mime_type" in changes:
        row.mime_type = (changes["mime_type"] or "").strip()[:64]
    if "size_bytes" in changes:
        row.size_bytes = max(0, int(changes["size_bytes"] or 0))
    if "sha256" in changes:
        fingerprint = (changes["sha256"] or "").strip()
        if len(fingerprint) > 64:
            raise ResearchInvalid("文件指纹最多 64 个字符")
        row.sha256 = fingerprint
    if "user_provided" in changes:
        row.user_provided = bool(changes["user_provided"])
    if "content" in changes:
        row.content = changes["content"] or ""
    row.updated_at = utcnow()
    db.commit()
    db.refresh(row)
    return material_json(row, with_content=True)


def delete_material(db: Session, material_id: int) -> dict[str, Any]:
    row = _get_material_row(db, material_id)
    db.delete(row)
    db.commit()
    return {"ok": True, "deleted_id": material_id}


# ---------------------------------------------------------------- 笔记


def _note_row(db: Session, project_id: int) -> ResearchNote | None:
    return db.scalar(
        select(ResearchNote).where(ResearchNote.project_id == project_id).limit(1)
    )


def _load_history(raw: str | None) -> list[dict[str, Any]]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def _history_preview(item: dict[str, Any], *, with_content: bool = False) -> dict[str, Any]:
    content = str(item.get("content") or "")
    preview = " ".join(content.split())
    if len(preview) > NOTE_PREVIEW_CHARS:
        preview = preview[: NOTE_PREVIEW_CHARS - 1].rstrip() + "…"
    payload: dict[str, Any] = {
        "version": int(item.get("version") or 0),
        "source": item.get("source") or "manual",
        "summary": item.get("summary") or "",
        "preview": preview,
        "chars": len(content),
        "created_at": item.get("created_at") or "",
    }
    if with_content:
        payload["content"] = content
    return payload


def note_json(row: ResearchNote | None, project_id: int) -> dict[str, Any]:
    if row is None:
        return {
            "id": None,
            "project_id": project_id,
            "exists": False,
            "content": "",
            "chars": 0,
            "max_chars": NOTE_MAX_CHARS,
            "history_count": 0,
            "created_at": None,
            "updated_at": None,
        }
    history = _load_history(row.history_json)
    return {
        "id": row.id,
        "project_id": row.project_id,
        "exists": True,
        "content": row.content or "",
        "chars": len(row.content or ""),
        "max_chars": NOTE_MAX_CHARS,
        "history_count": len(history),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def get_note(db: Session, project_id: int) -> dict[str, Any]:
    project = get_project_row(db, project_id)
    return note_json(_note_row(db, project.id), project.id)


def _apply_note_content(
    *,
    row: ResearchNote | None,
    project_id: int,
    text: str,
    now: datetime,
    source: str,
    summary: str,
) -> tuple[ResearchNote, bool]:
    """把正文写到笔记行上（没有就新建一行）；内容变了才追加一条历史快照。"""
    old_content = (row.content or "") if row is not None else ""
    changed = old_content != text
    if row is None:
        row = ResearchNote(
            project_id=project_id,
            content=text,
            history_json="[]",
            created_at=now,
            updated_at=now,
        )
    elif changed:
        row.content = text
        row.updated_at = now
    if changed:
        history = _load_history(row.history_json)
        next_version = (
            max((int(item.get("version") or 0) for item in history), default=0) + 1
        )
        history.append(
            {
                "version": next_version,
                "content": text,
                "source": source,
                "summary": summary,
                "created_at": now.isoformat(),
            }
        )
        row.history_json = json.dumps(
            history[-NOTE_HISTORY_LIMIT:], ensure_ascii=False
        )
    return row, changed


def save_note(
    db: Session,
    project_id: int,
    *,
    content: str | None = None,
    source: str = "manual",
    summary: str = "",
) -> dict[str, Any]:
    """保存笔记（没有就新建，有就更新）；超长直接拒绝；内容变了才留历史快照。

    content=None 表示这次没传正文（只带 summary / source 之类），正文保持不变、
    不产生空快照；显式传空串 "" 才表示清空正文。
    """
    project = get_project_row(db, project_id)
    pid = int(project.id)
    clean_source = (source or "manual").strip()
    if clean_source not in NOTE_SOURCES:
        clean_source = "manual"
    clean_summary = (summary or "")[:200]
    if content is None:
        row = _note_row(db, pid)
        payload = note_json(row, pid)
        payload["changed"] = False
        return payload
    text = _normalize_newlines(content)
    if len(text) > NOTE_MAX_CHARS:
        raise ResearchInvalid(
            f"笔记最多 {NOTE_MAX_CHARS} 字，当前 {len(text)} 字"
        )
    now = utcnow()
    row = _note_row(db, pid)
    if row is None:
        new_row, changed = _apply_note_content(
            row=None,
            project_id=pid,
            text=text,
            now=now,
            source=clean_source,
            summary=clean_summary,
        )
        db.add(new_row)
        try:
            db.commit()
        except IntegrityError:
            # 并发首次保存：另一笔事务先插入了同一项目的笔记，回滚后重查已有行再更新
            db.rollback()
            existing = _note_row(db, pid)
            if existing is None:
                raise
            row, changed = _apply_note_content(
                row=existing,
                project_id=pid,
                text=text,
                now=now,
                source=clean_source,
                summary=clean_summary,
            )
            db.commit()
        else:
            row = new_row
    else:
        row, changed = _apply_note_content(
            row=row,
            project_id=pid,
            text=text,
            now=now,
            source=clean_source,
            summary=clean_summary,
        )
        db.commit()
    db.refresh(row)
    payload = note_json(row, pid)
    payload["changed"] = changed
    return payload


def append_note(
    db: Session,
    project_id: int,
    *,
    text: str,
    source: str = "assistant",
    summary: str = "",
) -> dict[str, Any]:
    """在笔记末尾追加一段（助理记笔记用）：只追加不覆盖，内容重复不重复追加，留历史快照。"""
    project = get_project_row(db, project_id)
    pid = int(project.id)
    clean = _normalize_newlines(text).strip()
    if not clean:
        raise ResearchInvalid("笔记追加内容不能为空")
    current = _note_row(db, pid)
    existing = (current.content or "") if current is not None else ""
    if clean in existing:
        payload = note_json(current, pid)
        payload["changed"] = False
        payload["added"] = False
        return payload
    merged = clean if not existing.strip() else existing.rstrip("\n") + "\n\n" + clean
    if len(merged) > NOTE_MAX_CHARS:
        raise ResearchInvalid(
            f"追加后超过笔记上限 {NOTE_MAX_CHARS} 字，本次没有写入；请先在研究项目页精简笔记"
        )
    payload = save_note(
        db,
        pid,
        content=merged,
        source=source,
        summary=(summary or "助理追加")[:200],
    )
    payload["added"] = bool(payload.get("changed"))
    return payload


def list_note_revisions(
    db: Session, project_id: int, *, with_content: bool = False
) -> list[dict[str, Any]]:
    project = get_project_row(db, project_id)
    row = _note_row(db, project.id)
    if row is None:
        return []
    history = _load_history(row.history_json)
    return [
        _history_preview(item, with_content=with_content)
        for item in reversed(history)
    ]


def get_note_revision(db: Session, project_id: int, version: int) -> dict[str, Any]:
    project = get_project_row(db, project_id)
    row = _note_row(db, project.id)
    history = _load_history(row.history_json) if row is not None else []
    for item in history:
        if int(item.get("version") or 0) == int(version):
            return _history_preview(item, with_content=True)
    raise ResearchNotFound("没有这个笔记历史版本")


def delete_note(db: Session, project_id: int) -> dict[str, Any]:
    project = get_project_row(db, project_id)
    row = _note_row(db, project.id)
    if row is None:
        return {"ok": True, "project_id": project.id, "deleted": False}
    db.delete(row)
    db.commit()
    return {"ok": True, "project_id": project.id, "deleted": True}


# ---------------------------------------------------------------- 要盯的事


def watch_item_json(row: ResearchWatchItem) -> dict[str, Any]:
    return {
        "id": row.id,
        "project_id": row.project_id,
        "content": row.content or "",
        "due_date": row.due_date or None,
        "converted_to_checkpoint": bool(row.converted_to_checkpoint),
        "checkpoint_id": row.checkpoint_id,
        "converted_at": _iso(row.converted_at),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def _get_watch_item_row(db: Session, item_id: int) -> ResearchWatchItem:
    row = db.get(ResearchWatchItem, int(item_id))
    if row is None:
        raise ResearchNotFound("要盯的事不存在")
    return row


def list_watch_items(db: Session, project_id: int) -> list[dict[str, Any]]:
    project = get_project_row(db, project_id)
    rows = list(
        db.scalars(
            select(ResearchWatchItem)
            .where(ResearchWatchItem.project_id == project.id)
            .order_by(
                ResearchWatchItem.due_date.is_(None),
                ResearchWatchItem.due_date.asc(),
                ResearchWatchItem.id.asc(),
            )
        ).all()
    )
    return [watch_item_json(row) for row in rows]


def create_watch_item(
    db: Session,
    project_id: int,
    *,
    content: str,
    due_date: str | None = None,
    converted_to_checkpoint: bool = False,
    checkpoint_id: int | None = None,
) -> dict[str, Any]:
    project = get_project_row(db, project_id)
    text = (content or "").strip()
    if not text:
        raise ResearchInvalid("要盯的事内容不能为空")
    clean_due = _validate_date(due_date, field="到期日")
    now = utcnow()
    converted = bool(converted_to_checkpoint)
    row = ResearchWatchItem(
        project_id=project.id,
        content=text,
        due_date=clean_due,
        converted_to_checkpoint=converted,
        checkpoint_id=int(checkpoint_id) if checkpoint_id is not None else None,
        converted_at=now if converted else None,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return watch_item_json(row)


def get_watch_item(db: Session, item_id: int) -> dict[str, Any]:
    return watch_item_json(_get_watch_item_row(db, item_id))


def update_watch_item(
    db: Session, item_id: int, changes: dict[str, Any]
) -> dict[str, Any]:
    row = _get_watch_item_row(db, item_id)
    old_due = row.due_date
    old_converted = bool(row.converted_to_checkpoint)
    if "content" in changes:
        text = (changes["content"] or "").strip()
        if not text:
            raise ResearchInvalid("要盯的事内容不能为空")
        row.content = text
    if "due_date" in changes:
        row.due_date = _validate_date(changes["due_date"], field="到期日")
    if "converted_to_checkpoint" in changes:
        new_converted = bool(changes["converted_to_checkpoint"])
        if new_converted and not row.converted_to_checkpoint:
            row.converted_at = utcnow()
        elif not new_converted:
            row.converted_at = None
        row.converted_to_checkpoint = new_converted
    if "checkpoint_id" in changes:
        value = changes["checkpoint_id"]
        row.checkpoint_id = int(value) if value is not None else None
    if (
        ("due_date" in changes and row.due_date != old_due)
        or (
            "converted_to_checkpoint" in changes
            and row.converted_to_checkpoint
            and not old_converted
        )
    ):
        _drop_pending_research_alerts(
            db, [f"{RESEARCH_WATCH_ALERT_PREFIX}{row.id}:%"]
        )
    row.updated_at = utcnow()
    db.commit()
    db.refresh(row)
    return watch_item_json(row)


def delete_watch_item(db: Session, item_id: int) -> dict[str, Any]:
    row = _get_watch_item_row(db, item_id)
    _drop_pending_research_alerts(
        db, [f"{RESEARCH_WATCH_ALERT_PREFIX}{row.id}:%"]
    )
    db.delete(row)
    db.commit()
    return {"ok": True, "deleted_id": item_id}


# ---------------------------------------------------------------- 批 5：研报背景与转判断点

REPORT_MATERIAL_LIMIT = 20
REPORT_MATERIAL_EXCERPT_CHARS = 300
REPORT_NOTE_EXCERPT_CHARS = 1500
REPORT_CONTEXT_MAX_CHARS = 6000


def report_context(
    db: Session,
    security_id: int,
    *,
    max_chars: int = REPORT_CONTEXT_MAX_CHARS,
) -> dict[str, Any] | None:
    """当前账号这只票的研究项目背景：资料摘要 + 笔记摘录（批 5 研报带上）。

    只读当前会话绑定的账号：项目、资料、笔记都走 UserOwned 作用域过滤，
    别的账号即使有同一只票的项目也读不到。没有项目返回 None。
    """
    project = db.scalar(
        select(ResearchProject).where(ResearchProject.security_id == int(security_id))
    )
    if project is None:
        return None
    rows = list(
        db.scalars(
            select(ResearchMaterial)
            .where(ResearchMaterial.project_id == project.id)
            .order_by(ResearchMaterial.fetched_at.desc(), ResearchMaterial.id.desc())
            .limit(REPORT_MATERIAL_LIMIT)
        ).all()
    )
    materials: list[dict[str, Any]] = []
    for row in rows:
        content = " ".join((row.content or "").split())
        excerpt = content[:REPORT_MATERIAL_EXCERPT_CHARS]
        if len(content) > REPORT_MATERIAL_EXCERPT_CHARS:
            excerpt += "…"
        materials.append(
            {
                "title": (row.title or "")[:200],
                "category": MATERIAL_CATEGORY_LABELS.get(row.category, row.category),
                "source": (row.source or "")[:80],
                "evidence_level": EVIDENCE_LEVEL_LABELS.get(
                    row.evidence_level, row.evidence_level
                ),
                "user_provided": bool(row.user_provided),
                "excerpt": excerpt,
            }
        )
    note = db.scalar(select(ResearchNote).where(ResearchNote.project_id == project.id))
    note_content = (note.content or "").strip() if note is not None else ""
    note_excerpt = note_content[:REPORT_NOTE_EXCERPT_CHARS]
    if len(note_content) > REPORT_NOTE_EXCERPT_CHARS:
        note_excerpt += "…"
    data: dict[str, Any] = {
        "project_id": project.id,
        "status": project.status,
        "next_review_date": project.next_review_date or None,
        "materials": materials,
        "note_excerpt": note_excerpt,
        "note_chars": len(note_content),
    }
    # 总长度封顶：按固定顺序循环收缩，保证最终 JSON 真正不超过 max_chars
    def _raw_len(payload: dict[str, Any]) -> int:
        return len(json.dumps(payload, ensure_ascii=False, default=str))

    if _raw_len(data) > max_chars:
        data["truncated"] = True
        # 1) 先收笔记摘录，最低留 120 字
        while _raw_len(data) > max_chars and len(data["note_excerpt"]) > 120:
            data["note_excerpt"] = data["note_excerpt"][
                : max(120, len(data["note_excerpt"]) // 2)
            ]
        # 2) 再逐级收紧每条资料的摘要
        for limit in (150, 80, 40, 20):
            if _raw_len(data) <= max_chars:
                break
            for item in data["materials"]:
                if len(item["excerpt"]) > limit:
                    item["excerpt"] = item["excerpt"][:limit]
        # 3) 资料从后往前丢，默认至少留 1 条
        while _raw_len(data) > max_chars and len(data["materials"]) > 1:
            data["materials"].pop()
        # 4) 极端上限时把笔记清空，仍超再丢最后一条资料，保证循环终止
        while _raw_len(data) > max_chars and data["note_excerpt"]:
            data["note_excerpt"] = data["note_excerpt"][
                : len(data["note_excerpt"]) // 2
            ]
        while _raw_len(data) > max_chars and data["materials"]:
            data["materials"].pop()
    return data


def mark_project_researched(
    db: Session,
    security_id: int,
    *,
    next_review_date: str | None = None,
) -> dict[str, Any] | None:
    """研报写完后回写当前账号这只票的研究项目：上次研究时间、已出结论、下次复核日。

    没有项目就不新建；下次复核日取研报 valid_until（格式不对忽略）。
    """
    project = db.scalar(
        select(ResearchProject).where(ResearchProject.security_id == int(security_id))
    )
    if project is None:
        return None
    old_review = project.next_review_date
    now = utcnow()
    project.last_researched_at = now
    project.status = "concluded"
    if next_review_date:
        try:
            valid = _validate_date(next_review_date, field="下次复核日")
        except ResearchInvalid:
            valid = None
        if valid:
            project.next_review_date = valid
    if project.next_review_date != old_review:
        _drop_pending_research_alerts(
            db, [f"{RESEARCH_REVIEW_ALERT_PREFIX}{project.id}:%"]
        )
    project.updated_at = now
    db.commit()
    db.refresh(project)
    return project_json(db, project)


def convert_watch_item_to_checkpoint(db: Session, item_id: int) -> dict[str, Any]:
    """把一条「要盯的事」一键转成个股页判断点（验证项），幂等。

    转出来的判断点属于当前账号：进入个股页「判断」页签，参与定时复核；
    已经转过的再点一次返回原来的判断点，不重复建。
    """
    row = _get_watch_item_row(db, item_id)
    project = get_project_row(db, row.project_id)
    # 转成判断点后由判断点复核接管，旧的要盯到期提醒作废
    _drop_pending_research_alerts(
        db, [f"{RESEARCH_WATCH_ALERT_PREFIX}{row.id}:%"]
    )
    if row.converted_to_checkpoint and row.checkpoint_id is not None:
        existing = db.get(Checkpoint, int(row.checkpoint_id))
        if existing is not None:
            return {
                "ok": True,
                "created": False,
                "watch_item": watch_item_json(row),
                "checkpoint": _converted_checkpoint_json(existing),
            }
    due_at: datetime | None = None
    if row.due_date:
        try:
            due_at = datetime.strptime(row.due_date, "%Y-%m-%d").replace(tzinfo=UTC)
        except ValueError:
            due_at = None
    analysis = db.scalar(
        select(Analysis)
        .where(
            Analysis.security_id == project.security_id,
            Analysis.analysis_type == "deep_research",
        )
        .order_by(Analysis.version.desc(), Analysis.id.desc())
        .limit(1)
    )
    if analysis is None:
        # checkpoints.analysis_id 非空：还没有研报时建一条人工来源占位，
        # 不影响研报计数（只数 deep_research），也不伪造行情/判断内容。
        analysis = Analysis(
            security_id=project.security_id,
            analysis_type="research_watch",
            version=1,
            model="manual",
            data_as_of=date.today().isoformat(),
            payload_json="{}",
        )
        db.add(analysis)
        db.flush()
    text = (row.content or "").strip()
    checkpoint = db.scalar(
        select(Checkpoint).where(
            Checkpoint.analysis_id == analysis.id,
            Checkpoint.kind == "verification",
            Checkpoint.text == text,
        )
    )
    created = False
    if checkpoint is None:
        checkpoint = Checkpoint(
            security_id=project.security_id,
            analysis_id=analysis.id,
            version=analysis.version or 1,
            kind="verification",
            source_scenario="",
            text=text,
            detail="来自研究项目的「要盯的事」",
            check_type="manual",
            check_op="",
            check_value=None,
            due_at=due_at,
            status="open",
            needs_review=False,
            evidence_note="",
            resolve_note="",
        )
        db.add(checkpoint)
        db.flush()
        created = True
    now = utcnow()
    row.converted_to_checkpoint = True
    row.checkpoint_id = int(checkpoint.id)
    row.converted_at = row.converted_at or now
    row.updated_at = now
    db.commit()
    db.refresh(row)
    db.refresh(checkpoint)
    return {
        "ok": True,
        "created": created,
        "watch_item": watch_item_json(row),
        "checkpoint": _converted_checkpoint_json(checkpoint),
    }


def _converted_checkpoint_json(row: Checkpoint) -> dict[str, Any]:
    return {
        "id": row.id,
        "security_id": row.security_id,
        "kind": row.kind,
        "kind_label": "验证项",
        "text": row.text,
        "status": row.status,
        "due_at": _iso(row.due_at),
    }
