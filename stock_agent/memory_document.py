"""设置页的记忆文档：一份可点击编辑的文本，加上历史版本。

只有一行（id=1）存在 memory_documents 表；用户改完保存、agent 自动整理、
助理「记进记忆」都写这一行，每次真正的内容变化都在 memory_revisions 留一份快照。
还没保存过时，读取返回按现有记忆拼出的初始文字（训练场规则 / 我说过的 /
不碰的行业），这样从旧的三张卡切过来不会丢掉已经记住的东西。
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stock_agent.database import MemoryDocument, MemoryRevision
from stock_agent.preferences import preference_profile

# 旧版单账号记忆文档固定用 id=1；多账号后按 user_id 各存一行，这里只保留常量兼容
DOCUMENT_ID = 1
MAX_CHARS = 20000
# 助理「记进记忆」一次最多写多少字
MAX_NOTE_CHARS = 500
# 手动连续输入（800ms 自动保存）在这个窗口内合并成一条历史版本
MANUAL_MERGE_SECONDS = 300
REVISION_LIMIT = 30
PREVIEW_CHARS = 200

# 记忆文档固定四块：顺序固定，助理读取时「偏好与纠正」「研究约定」优先
SECTION_ABOUT = "关于我"
SECTION_PREFERENCES = "偏好与纠正"
SECTION_RULES = "研究约定"
SECTION_AVOID = "不碰什么"
SECTIONS: tuple[str, ...] = (
    SECTION_ABOUT,
    SECTION_PREFERENCES,
    SECTION_RULES,
    SECTION_AVOID,
)
PRIORITY_SECTIONS: tuple[str, ...] = (SECTION_PREFERENCES, SECTION_RULES)
_SECTION_LINE = re.compile(
    r"^\s{0,3}#{1,6}\s*(关于我|偏好与纠正|研究约定|不碰什么)\s*$"
)
_LEGACY_SECTION_MAP: dict[str, str] = {
    "训练场规则": SECTION_RULES,
    "我说过的": SECTION_PREFERENCES,
    "我不碰的行业": SECTION_AVOID,
}
BEIJING = ZoneInfo("Asia/Shanghai")

SOURCE_LABELS: dict[str, str] = {
    "prefill": "旧记忆预填",
    "baseline": "修改前",
    "manual": "手动编辑",
    "auto": "自动整理",
    "assistant": "助理记入",
    "restore": "恢复历史",
    "migrate": "加分区标题",
    "correction": "纠正确认",
}


class MemoryConflict(ValueError):
    """整理期间文档被改过：这次不覆盖，等下一轮再整理。"""


def _current_document(db: Session) -> MemoryDocument | None:
    """当前用户自己的记忆文档；会话已按 user_id 作用域过滤，一人至多一行。"""
    return db.scalars(select(MemoryDocument).order_by(MemoryDocument.id).limit(1)).first()


def _normalize_newlines(content: str) -> str:
    return (content or "").replace("\r\n", "\n").replace("\r", "\n")


def _section_names(content: str) -> set[str]:
    names: set[str] = set()
    for line in _normalize_newlines(content).split("\n"):
        match = _SECTION_LINE.match(line)
        if match:
            names.add(match.group(1))
    return names


def is_sectioned(content: str) -> bool:
    """是否已经包含四个固定小标题。"""
    return _section_names(content) >= set(SECTIONS)


def split_sections(content: str) -> dict[str, str]:
    """按固定小标题拆成四块；不属于任何小标题的文本归到「关于我」，不丢内容。"""
    sections = {name: "" for name in SECTIONS}
    current: str | None = None
    prefix: list[str] = []
    for line in _normalize_newlines(content).split("\n"):
        match = _SECTION_LINE.match(line)
        if match:
            current = match.group(1)
            continue
        if current is None:
            prefix.append(line)
        else:
            body = sections[current]
            sections[current] = f"{body}\n{line}" if body else line
    prefix_text = "\n".join(prefix).strip("\n")
    if prefix_text:
        body = sections[SECTION_ABOUT]
        sections[SECTION_ABOUT] = f"{prefix_text}\n\n{body}" if body.strip() else prefix_text
    return {name: body.strip("\n") for name, body in sections.items()}


def render_sections(sections: dict[str, str]) -> str:
    """按固定顺序渲染四个小标题；空的块只留小标题。"""
    blocks: list[str] = []
    for name in SECTIONS:
        body = (sections.get(name) or "").strip("\n")
        heading = f"## {name}"
        blocks.append(f"{heading}\n\n{body}" if body.strip() else heading)
    return "\n\n".join(blocks)


def _legacy_sections(content: str) -> dict[str, str]:
    """旧格式文档拆进四个分区：旧预填小标题按语义归位，其余原文归「关于我」。"""
    text = _normalize_newlines(content)
    sections = {name: "" for name in SECTIONS}
    if not text.strip():
        return sections
    lines = text.split("\n")
    has_legacy_heading = False
    for line in lines:
        key = line.strip()
        if key.startswith("#"):
            key = key.lstrip("#").strip()
        if key in _LEGACY_SECTION_MAP:
            has_legacy_heading = True
            break
    if not has_legacy_heading:
        # 任意旧正文整段原样放进「关于我」，一个字都不改
        sections[SECTION_ABOUT] = text.rstrip("\n")
        return sections
    buckets: dict[str, list[str]] = {name: [] for name in SECTIONS}
    current = SECTION_ABOUT
    for line in lines:
        key = line.strip()
        if key.startswith("#"):
            key = key.lstrip("#").strip()
        mapped = _LEGACY_SECTION_MAP.get(key)
        if mapped is not None:
            current = mapped
        buckets[current].append(line)
    for name in SECTIONS:
        sections[name] = "\n".join(buckets[name]).strip("\n")
    return sections


def ensure_sections(content: str) -> str:
    """把旧格式 / 部分分区补成四个固定小标题；已经完整分区的文档原样返回。"""
    text = content or ""
    if is_sectioned(text):
        return text
    if not text.strip():
        return render_sections({})
    if _section_names(text):
        return render_sections(split_sections(text))
    return render_sections(_legacy_sections(text))


def prioritized_content(content: str, limit: int | None = None) -> str:
    """助理读记忆时先读「偏好与纠正」「研究约定」，再读其余部分，避免重点被截掉。"""
    text = (content or "").strip()
    if not text:
        return ""
    if is_sectioned(text):
        sections = split_sections(text)
        ordered = [
            *PRIORITY_SECTIONS,
            *(name for name in SECTIONS if name not in PRIORITY_SECTIONS),
        ]
        blocks: list[str] = []
        for name in ordered:
            body = (sections.get(name) or "").strip("\n")
            blocks.append(f"## {name}\n\n{body}" if body.strip() else f"## {name}")
        text = "\n\n".join(blocks)
    if limit is not None and len(text) > limit:
        text = text[: max(limit - 1, 0)].rstrip() + "…"
    return text


def fit_sections(content: str, limit: int = MAX_CHARS) -> str:
    """超长时优先压缩「关于我」「不碰什么」，尽量保住重点分区和四个小标题。"""
    text = content or ""
    if len(text) <= limit:
        return text
    if not is_sectioned(text):
        return text[:limit].rstrip()
    sections = split_sections(text)
    for name in (SECTION_ABOUT, SECTION_AVOID, SECTION_PREFERENCES, SECTION_RULES):
        rendered = render_sections(sections)
        excess = len(rendered) - limit
        if excess <= 0:
            break
        body = sections.get(name) or ""
        if not body.strip():
            continue
        keep = len(body) - excess - 1
        sections[name] = (body[:keep].rstrip() + "…") if keep > 0 else ""
    result = render_sections(sections)
    if len(result) > limit:
        result = result[: max(limit - 1, 0)].rstrip() + "…"
    return result


def migrate_legacy_document(db: Session) -> bool:
    """启动迁移：给旧文档加四个固定小标题，改前先留一份「修改前」版本。"""
    row = _current_document(db)
    if row is None:
        return False
    old = row.content or ""
    if not old.strip() or is_sectioned(old):
        return False
    new_content = ensure_sections(old)
    if new_content == old:
        return False
    now = datetime.now(UTC)
    db.add(
        MemoryRevision(
            content=old,
            summary="修改前的记忆",
            source="baseline",
            created_at=now,
        )
    )
    db.flush()
    row.content = new_content
    row.updated_at = now
    db.add(
        MemoryRevision(
            content=new_content,
            summary="加上「关于我 / 偏好与纠正 / 研究约定 / 不碰什么」四个分区小标题",
            source="migrate",
            created_at=now,
        )
    )
    db.commit()
    db.refresh(row)
    return True


def _initial_content(db: Session) -> str:
    """把现有三块记忆拼成带四个固定小标题的预填文字；都没有就是空串。"""
    profile = preference_profile(db)
    sections = {name: "" for name in SECTIONS}

    rules = [
        str(rule.get("text") or "").strip()
        for rule in (profile.get("training_rules") or [])
    ]
    rules = [text for text in rules if text]
    if rules:
        # 保留旧小标题文字，方便老用户对上原来的预填内容
        sections[SECTION_RULES] = "训练场规则\n" + "\n".join(
            f"- {text}" for text in rules
        )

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
        sections[SECTION_PREFERENCES] = "我说过的\n" + "\n".join(notes)

    industries = [
        str(name).strip()
        for name in (profile.get("blocked_industries") or [])
        if str(name).strip()
    ]
    if industries:
        sections[SECTION_AVOID] = "我不碰的行业\n" + "、".join(industries)
    if not any(body.strip() for body in sections.values()):
        return ""
    return render_sections(sections)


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
    row = _current_document(db)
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
    row = _current_document(db)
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
        row = MemoryDocument(content=content)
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


def today_beijing() -> str:
    return datetime.now(UTC).astimezone(BEIJING).date().isoformat()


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
    if is_sectioned(current):
        # 已分区的文档追加到「偏好与纠正」；旧格式文档保持原来的末尾追加
        sections = split_sections(current)
        body = sections[SECTION_PREFERENCES]
        sections[SECTION_PREFERENCES] = f"{body}\n{line}" if body.strip() else line
        content = render_sections(sections)
    else:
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


def save_correction(
    db: Session,
    *,
    quote: str,
    content: str,
    date: str = "",
) -> dict[str, Any]:
    """用户点了记忆纠正确认卡：把纠正写进「偏好与纠正」，留历史版本可回滚。"""
    original = (quote or "").strip()
    text = " ".join((content or "").split())
    if not original:
        raise ValueError("缺少用户原话")
    if not text:
        raise ValueError("纠正内容不能为空")
    if len(original) > MAX_NOTE_CHARS:
        raise ValueError(f"用户原话最多 {MAX_NOTE_CHARS} 字")
    if len(text) > MAX_NOTE_CHARS:
        raise ValueError(f"一次最多记 {MAX_NOTE_CHARS} 字")
    day = (date or "").strip() or today_beijing()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise ValueError("日期格式应为 YYYY-MM-DD")
    current = get_document(db)["content"]
    sections = split_sections(ensure_sections(current))
    entry = f"- {day}：{text}（原话：{original}）"
    body = sections[SECTION_PREFERENCES]
    if entry in body.splitlines():
        payload = get_document(db)
        payload["added"] = False
    else:
        sections[SECTION_PREFERENCES] = f"{body}\n{entry}" if body.strip() else entry
        new_content = render_sections(sections)
        if len(new_content) > MAX_CHARS:
            raise ValueError(f"记忆文档最多 {MAX_CHARS} 字")
        payload = save_document(
            db,
            new_content,
            source="correction",
            summary=f"纠正确认：{text[:40]}",
        )
        payload["added"] = True
    payload["section"] = SECTION_PREFERENCES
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
