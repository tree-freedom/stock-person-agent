"""设置页的记忆文档：一份可点击编辑的文本，加上历史版本。

只有一行（id=1）存在 memory_documents 表；用户改完保存、agent 自动整理、
助理「记进记忆」都写这一行，每次真正的内容变化都在 memory_revisions 留一份快照。
还没保存过时，读取返回按现有记忆拼出的初始文字（训练场规则 / 我说过的 /
不碰的行业），这样从旧的三张卡切过来不会丢掉已经记住的东西。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stock_agent.database import MemoryDocument, MemoryRevision
from stock_agent.preferences import preference_profile

DOCUMENT_ID = 1
MAX_CHARS = 20000
# 助理「记进记忆」一次最多写多少字
MAX_NOTE_CHARS = 500
# 手动连续输入（800ms 自动保存）在这个窗口内合并成一条历史版本
MANUAL_MERGE_SECONDS = 300
REVISION_LIMIT = 30
PREVIEW_CHARS = 200

SOURCE_LABELS: dict[str, str] = {
    "prefill": "旧记忆预填",
    "baseline": "修改前",
    "manual": "手动编辑",
    "auto": "自动整理",
    "assistant": "助理记入",
    "restore": "恢复历史",
}


class MemoryConflict(ValueError):
    """整理期间文档被改过：这次不覆盖，等下一轮再整理。"""


def _initial_content(db: Session) -> str:
    """把现有的三块记忆拼成一段能直接改的文字；都没有就是空串。"""
    profile = preference_profile(db)
    parts: list[str] = []

    rules = [
        str(rule.get("text") or "").strip()
        for rule in (profile.get("training_rules") or [])
    ]
    rules = [text for text in rules if text]
    if rules:
        parts.append("训练场规则\n" + "\n".join(f"- {text}" for text in rules))

    notes: list[str] = []
    for note in profile.get("memories") or []:
        if not note.get("active"):
            continue
        text = str(note.get("text") or note.get("reason_label") or "记了一条").strip()
        subject = str(note.get("name") or note.get("code") or "").strip()
        reason = str(note.get("reason_label") or "").strip()
        meta = " · ".join(part for part in (subject, reason) if part)
        notes.append(f"- {text}" + (f"（{meta}）" if meta else ""))
    if notes:
        parts.append("我说过的\n" + "\n".join(notes))

    industries = [
        str(name).strip()
        for name in (profile.get("blocked_industries") or [])
        if str(name).strip()
    ]
    if industries:
        parts.append("我不碰的行业\n" + "、".join(industries))
    return "\n\n".join(parts)


def _aware(stamp: datetime | None) -> datetime | None:
    if stamp is not None and stamp.tzinfo is None:
        return stamp.replace(tzinfo=UTC)
    return stamp


def _iso(stamp: datetime | None) -> str:
    aware = _aware(stamp)
    return aware.isoformat() if aware is not None else ""


def _latest_revision(db: Session) -> MemoryRevision | None:
    return db.scalars(
        select(MemoryRevision).order_by(MemoryRevision.id.desc()).limit(1)
    ).first()


def _revision_count(db: Session) -> int:
    return int(db.scalar(select(func.count()).select_from(MemoryRevision)) or 0)


def _payload(db: Session, row: MemoryDocument | None, content: str) -> dict[str, Any]:
    latest = _latest_revision(db)
    source = latest.source if latest is not None else ("" if row is None else "manual")
    auto = db.scalars(
        select(MemoryRevision)
        .where(MemoryRevision.source == "auto")
        .order_by(MemoryRevision.id.desc())
        .limit(1)
    ).first()
    stamp = _aware(row.updated_at) if row is not None else None
    return {
        "content": content,
        "updated_at": stamp.isoformat() if stamp is not None else "",
        "updated_by": source,
        "updated_by_label": SOURCE_LABELS.get(source, ""),
        "auto_updated_at": _iso(auto.created_at) if auto is not None else "",
        "revision_count": _revision_count(db),
    }


def get_document(db: Session) -> dict[str, Any]:
    """读文档：保存过就返回保存的内容，没保存过返回按现有记忆拼出的初始文字。"""
    row = db.get(MemoryDocument, DOCUMENT_ID)
    if row is None:
        return _payload(db, None, _initial_content(db))
    return _payload(db, row, row.content or "")


def effective_content(db: Session) -> str:
    """给助理 / 研报 / 推荐卡读取的有效记忆正文（未保存时就是预填内容）。"""
    return str(get_document(db).get("content") or "").strip()


def _record_revision(
    db: Session,
    *,
    content: str,
    source: str,
    summary: str,
    at: datetime,
) -> MemoryRevision | None:
    """记一个版本；手动保存 5 分钟内连续输入合并成同一条。"""
    latest = _latest_revision(db)
    if source == "manual" and latest is not None and latest.source == "manual":
        stamp = _aware(latest.created_at)
        if stamp is not None and at - stamp <= timedelta(seconds=MANUAL_MERGE_SECONDS):
            if latest.content == content:
                return None
            latest.content = content
            if summary:
                latest.summary = summary[:200]
            latest.created_at = at
            db.flush()
            return latest
    if latest is not None and latest.content == content:
        return None
    row = MemoryRevision(
        content=content,
        summary=(summary or "")[:200],
        source=source,
        created_at=at,
    )
    db.add(row)
    db.flush()
    return row


def save_document(
    db: Session,
    content: str,
    *,
    source: str = "manual",
    summary: str = "",
    expected: str | None = None,
) -> dict[str, Any]:
    """保存文档并留一份历史版本。

    expected 给自动整理用：传了就必须和当前有效内容一致，否则抛 MemoryConflict，
    保证模型生成期间用户刚改的内容不会被覆盖。
    """
    if len(content) > MAX_CHARS:
        raise ValueError(f"记忆文档最多 {MAX_CHARS} 字")
    if expected is not None:
        # 自动整理在模型调用期间可能有人手动保存：先丢掉缓存，再比对基准内容
        db.expire_all()
    row = db.get(MemoryDocument, DOCUMENT_ID)
    old_content = (row.content or "") if row is not None else _initial_content(db)
    if expected is not None and old_content != expected:
        raise MemoryConflict("记忆在整理期间被修改过")
    now = datetime.now(UTC)
    changed = old_content != content
    # 第一次改动前先留一份旧内容：之后还能滚回最初的状态
    if _revision_count(db) == 0 and old_content.strip() and changed:
        db.add(
            MemoryRevision(
                content=old_content,
                summary="旧记忆预填" if row is None else "修改前的记忆",
                source="prefill" if row is None else "baseline",
                created_at=now,
            )
        )
        db.flush()
    if row is None:
        row = MemoryDocument(id=DOCUMENT_ID, content=content)
        db.add(row)
    elif changed:
        row.content = content
        row.updated_at = now
    db.flush()
    if changed:
        _record_revision(
            db, content=content, source=source, summary=summary, at=now
        )
    db.commit()
    db.refresh(row)
    return _payload(db, row, row.content or "")


def add_assistant_note(
    db: Session, text: str, *, summary: str = ""
) -> dict[str, Any]:
    """把助理对话里的一句话记进记忆文档（追加一行，重复内容不重复追加）。"""
    value = (text or "").strip()
    if not value:
        raise ValueError("内容不能为空")
    if len(value) > MAX_NOTE_CHARS:
        raise ValueError(f"一次最多记 {MAX_NOTE_CHARS} 字")
    current = get_document(db)["content"]
    if _has_line(current, value):
        payload = get_document(db)
        payload["added"] = False
        return payload
    line = f"- {value}"
    content = f"{current.rstrip()}\n{line}" if current.strip() else line
    if len(content) > MAX_CHARS:
        raise ValueError(f"记忆文档最多 {MAX_CHARS} 字")
    payload = save_document(
        db,
        content,
        source="assistant",
        summary=(summary or f"记入：{value[:40]}").strip(),
    )
    payload["added"] = True
    return payload


def _has_line(content: str, text: str) -> bool:
    target = text.strip()
    for line in content.splitlines():
        clean = line.strip()
        if clean.startswith(("- ", "* ")):
            clean = clean[2:].strip()
        if clean == target:
            return True
    return False


def _revision_json(row: MemoryRevision, *, with_content: bool = False) -> dict[str, Any]:
    raw = row.content or ""
    preview = " ".join(raw.split())
    if len(preview) > PREVIEW_CHARS:
        preview = preview[: PREVIEW_CHARS - 1].rstrip() + "…"
    payload: dict[str, Any] = {
        "id": row.id,
        "source": row.source,
        "source_label": SOURCE_LABELS.get(row.source, row.source or "版本"),
        "summary": row.summary or "",
        "preview": preview,
        "chars": len(raw),
        "created_at": _iso(row.created_at),
    }
    if with_content:
        payload["content"] = raw
    return payload


def list_revisions(db: Session, limit: int = REVISION_LIMIT) -> list[dict[str, Any]]:
    """历史版本，最近的在前。"""
    rows = db.scalars(
        select(MemoryRevision).order_by(MemoryRevision.id.desc()).limit(limit)
    ).all()
    return [_revision_json(row) for row in rows]


def get_revision(db: Session, revision_id: int) -> dict[str, Any]:
    row = db.get(MemoryRevision, revision_id)
    if row is None:
        raise LookupError("没有这个历史版本")
    return _revision_json(row, with_content=True)


def restore_revision(db: Session, revision_id: int) -> dict[str, Any]:
    """恢复到某个历史版本：复制旧内容成一条新版本，旧版本本身不删。"""
    row = db.get(MemoryRevision, revision_id)
    if row is None:
        raise LookupError("没有这个历史版本")
    current = get_document(db)["content"]
    if (row.content or "") == current:
        payload = get_document(db)
        payload["restored"] = False
        return payload
    payload = save_document(
        db,
        row.content or "",
        source="restore",
        summary=f"恢复到版本 #{row.id}",
    )
    payload["restored"] = True
    return payload
