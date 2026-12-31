"""把沪杭甬 REIT（508001）自助研究包导入成指定账号下的研究项目（命令行）。

用法：
    python -m stock_agent.research_import /path/to/沪杭甬REIT-自助研究包
    python -m stock_agent.research_import /path/to/沪杭甬REIT-自助研究包 --account liwangping
    python -m stock_agent.research_import /path/to/包 --json

约束：
- 目标账号默认主人账号（auth_users.role=owner），也可用 --account 指定用户名；
- 先查 508001 是否已登记为收费公路 REIT，没登记就补登记（走 reit_registry 的登记函数）；
- 4 份 Markdown 各成一条可读资料（正文存 content），标题按文件名、顺序按文件名；
- `材料/` 下的全部附件复制到 data/research/<账号>/<项目>/ 并各建一条资料（file_path）；
- 15 步路线图导入成步骤清单；「要盯的三件事」导入成要盯的事；
  「还没查到的」清单写进项目 missing_note（每行带【没核到】）；
- 笔记区按资料包里的研究笔记模板预填一份（已有非空笔记时不覆盖）；
- 重复执行幂等：已有项目、资料、步骤、要盯的事、笔记都跳过或更新，不建第二份；
- 不调模型、不改数据结构、不碰旧专区与生产环境。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import re
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from stock_agent import accounts, database, research, research_collect, research_files
from stock_agent.config import Settings, get_settings
from stock_agent.database import (
    AuthUser,
    Security,
    SecurityUniverse,
    ensure_schema,
)
from stock_agent.reit_registry import (
    normalize_reit_code,
    register_reit_security,
    registered_reit_security,
)
from stock_agent.reit_types import reit_type
from stock_agent.reit_valuation import ReitValuationError

PACK_CODE = "508001"
PACK_NAME = "浙商沪杭甬REIT"
PACK_SOURCE = "沪杭甬REIT 自助研究包"
PACK_DIR_NAME = "材料"
MISSING_PREFIX = research_collect.AUTO_MISSING_PREFIX
WATCH_MAX_CHARS = 500

_STEP_HEADER_RE = re.compile(r"(?m)^### 第\s*(\d+)\s*步｜(.+?)\s*$")
_STEP_LABEL_RE = re.compile(
    r"(?m)^\*\*(要回答的问题|先看包里|要做的事|自己去哪查|查到了怎么记|做到什么算过关)\*\*[：:]?\s*(.*)$"
)
_WATCH_SECTION_RE = re.compile(
    r"(?ms)^##\s*三、[^\n]*要盯[^\n]*\n(.*?)(?=^##\s*四、|^##\s*五、|\Z)"
)
_WATCH_ITEM_RE = re.compile(r"(?m)^###\s*(盯的第[一二三四五六七八九十]+件：.+?)\s*$")
_TEMPLATE_SECTION_RE = re.compile(
    r"(?ms)^##\s*四、[^\n]*研究笔记模板[^\n]*\n(.*?)(?=^##\s*五、|\Z)"
)
_MISSING_DOC_HEADING_RE = re.compile(r"(?m)^###\s+(.+?)\s*$")
_SECTION_THREE_RE = re.compile(
    r"(?ms)^##\s*三、[^\n]*\n(.*?)(?=^##\s*四、|\Z)"
)
_MD_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")


class PackError(ValueError):
    """资料包内容不符合预期，或者导入前置条件不满足。"""


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _mime_type(path: Path) -> str:
    suffix = path.suffix.lower()
    known = {
        ".md": "text/markdown",
        ".csv": "text/csv",
        ".srt": "text/plain",
        ".mp4": "video/mp4",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    }
    if suffix in known:
        return known[suffix][:64]
    guessed = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    # research_materials.mime_type 列长度 64：太长的标准 MIME 存通用二进制，读取时按后缀再猜
    return guessed if len(guessed) <= 64 else "application/octet-stream"


def _pack_datetime(meta: dict[str, Any]) -> datetime:
    raw = str(meta.get("date") or "").strip()
    if raw:
        try:
            return datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=UTC)
        except ValueError:
            pass
    return datetime.now(UTC)


def _clean_inline(text: str) -> str:
    """把 Markdown 列表块压成一段可读文字：去列表符号、合并换行。"""
    lines: list[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or re.fullmatch(r"-{3,}|\*{3,}|_{3,}", line):
            continue
        line = re.sub(r"^[-*+]\s+", "", line)
        line = re.sub(r"^\d+[.)]\s+", "", line)
        if not line or line.startswith(">"):
            continue
        lines.append(line)
    return "；".join(lines).strip("； ")


def _clean_plain(text: str) -> str:
    return _MD_BOLD_RE.sub(r"\1", text or "").strip()


def _section_text(block: str, label: str) -> str:
    """从步骤块里按 **label** 取内容（到下一个已知 label 为止）。"""
    matches = list(_STEP_LABEL_RE.finditer(block))
    for index, match in enumerate(matches):
        if match.group(1) != label:
            continue
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(block)
        head = match.group(2).strip()
        rest = block[start:end].strip()
        return "\n".join(part for part in (head, rest) if part).strip()
    return ""


def parse_steps(doc_text: str) -> list[dict[str, Any]]:
    headers = list(_STEP_HEADER_RE.finditer(doc_text))
    if len(headers) != 15:
        raise PackError(f"路线图应有 15 步，实际解析到 {len(headers)} 步")
    steps: list[dict[str, Any]] = []
    for index, match in enumerate(headers):
        number = int(match.group(1))
        title = match.group(2).strip()
        start = match.end()
        end = headers[index + 1].start() if index + 1 < len(headers) else len(doc_text)
        block = doc_text[start:end]
        # 截到下一节标题之前
        next_section = re.search(r"(?m)^##\s+", block)
        if next_section is not None:
            block = block[: next_section.start()]
        answer = _clean_inline(_section_text(block, "要回答的问题"))
        material = _clean_inline(_section_text(block, "先看包里"))
        todo = _clean_inline(_section_text(block, "要做的事"))
        source = _clean_inline(_section_text(block, "自己去哪查"))
        record = _clean_inline(_section_text(block, "查到了怎么记"))
        passing = _clean_inline(_section_text(block, "做到什么算过关"))
        if todo:
            material = f"{material}；要做：{todo}" if material else f"要做：{todo}"
        if record:
            passing = f"{passing}；查到了怎么记：{record}" if passing else f"查到了怎么记：{record}"
        question = f"{title}：{answer}" if answer else title
        if not question.strip():
            raise PackError(f"第 {number} 步缺少要回答的问题")
        steps.append(
            {
                "position": number - 1 if number >= 1 else index,
                "question": question[:2000],
                "material_hint": material[:2000],
                "source_hint": source[:1000],
                "pass_criteria": passing[:2000],
            }
        )
    return steps


def parse_watch_items(doc_text: str) -> list[dict[str, str]]:
    section = _WATCH_SECTION_RE.search(doc_text)
    if section is None:
        raise PackError("资料包里没找到「接下来要盯的三件事」一节")
    body = section.group(1)
    matches = list(_WATCH_ITEM_RE.finditer(body))
    if len(matches) != 3:
        raise PackError(f"要盯的事应有 3 件，实际解析到 {len(matches)} 件")
    items: list[dict[str, str]] = []
    for index, match in enumerate(matches):
        heading = match.group(1).strip()
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(body)
        chunk = body[start:end]
        detail = ""
        for raw in chunk.splitlines():
            line = raw.strip()
            if not line or re.fullmatch(r"-{3,}|\*{3,}|_{3,}", line):
                continue
            line = re.sub(r"^[-*+]\s+", "", line)
            line = _clean_plain(line)
            line = re.sub(r"\s+", " ", line).strip()
            if not line:
                continue
            if not detail:
                detail = line
            elif detail.endswith("：") or detail.endswith(":"):
                detail += line
            else:
                detail += "；" + line
        content = f"{heading}｜{detail}" if detail else heading
        content = re.sub(r"[；;]\s*[；;]+", "；", content).strip("； ")
        if len(content) > WATCH_MAX_CHARS:
            content = content[: WATCH_MAX_CHARS - 1].rstrip("； ") + "…"
        key = heading.split("：", 1)[0] + "："
        items.append({"key": key, "content": content})
    return items


def parse_note_template(doc_text: str) -> str:
    section = _TEMPLATE_SECTION_RE.search(doc_text)
    if section is None:
        raise PackError("资料包里没找到「研究笔记模板」一节")
    body = section.group(1)
    body = re.split(r"(?m)^---\s*$", body, maxsplit=1)[0]
    content = body.strip()
    if not content:
        raise PackError("研究笔记模板为空")
    return content


def parse_missing_lines(missing_text: str) -> list[str]:
    lines: list[str] = []
    seen: set[str] = set()

    def add(text: str, limit: int = 220) -> None:
        clean = re.sub(r"\s+", " ", _clean_plain(text)).strip("； ")
        if not clean:
            return
        if len(clean) > limit:
            clean = clean[: limit - 1].rstrip() + "…"
        line = f"{MISSING_PREFIX}{clean}"
        if line in seen:
            return
        seen.add(line)
        lines.append(line)

    section_three = _SECTION_THREE_RE.search(missing_text)
    section_three_start = section_three.start() if section_three else len(missing_text)
    for match in _MISSING_DOC_HEADING_RE.finditer(missing_text):
        if match.start() >= section_three_start:
            continue
        add(match.group(1).strip())
    if section_three is not None:
        for raw in section_three.group(1).splitlines():
            line = raw.strip()
            if not line.startswith("|") or not line.endswith("|"):
                continue
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            if len(cells) < 3:
                continue
            if not cells[0].isdigit():
                continue
            add(f"{cells[1]}：{cells[2]}")
    if not lines:
        raise PackError("还没查到的清单为空")
    return lines


def parse_pack(pack_dir: Path) -> dict[str, Any]:
    if not pack_dir.is_dir():
        raise PackError(f"资料包目录不存在：{pack_dir}")
    meta_path = pack_dir / "pack.json"
    meta: dict[str, Any] = {}
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PackError(f"pack.json 无法读取：{exc}") from exc
    root_docs = sorted(
        path for path in pack_dir.glob("*.md") if path.is_file()
    )
    if len(root_docs) != 4:
        raise PackError(f"资料包根目录应有 4 份 Markdown，实际找到 {len(root_docs)} 份")
    docs: list[dict[str, Any]] = []
    for path in root_docs:
        content = path.read_text(encoding="utf-8")
        stem = path.stem
        docs.append(
            {
                "title": stem,
                "filename": path.name,
                "content": content,
                "sha256": _sha256_text(content),
                "evidence_level": "unverified" if stem.startswith("02") else "fact",
            }
        )
    starter = next((d for d in docs if d["filename"].startswith("00")), docs[0])
    missing_doc = next((d for d in docs if d["filename"].startswith("02")), None)
    if missing_doc is None:
        raise PackError("资料包根目录缺少 02-还没查到的.md")
    steps = parse_steps(starter["content"])
    watch_items = parse_watch_items(starter["content"])
    note_template = parse_note_template(starter["content"])
    missing_lines = parse_missing_lines(missing_doc["content"])

    material_dir = pack_dir / PACK_DIR_NAME
    attachments: list[dict[str, Any]] = []
    if material_dir.is_dir():
        for path in sorted(p for p in material_dir.rglob("*") if p.is_file()):
            rel = path.relative_to(pack_dir).as_posix()
            attachments.append(
                {
                    "rel": rel,
                    "abs": path,
                    "title": rel,
                    "sha256": _sha256_file(path),
                    "size_bytes": path.stat().st_size,
                    "mime_type": _mime_type(path),
                }
            )
    if not attachments:
        raise PackError("资料包缺少 材料/ 附件目录或目录为空")

    return {
        "pack_dir": pack_dir,
        "meta": meta,
        "fetched_at": _pack_datetime(meta),
        "docs": docs,
        "steps": steps,
        "watch_items": watch_items,
        "note_template": note_template,
        "missing_lines": missing_lines,
        "attachments": attachments,
    }


def resolve_account(db: Session, account: str | None) -> AuthUser:
    if account and str(account).strip():
        try:
            user = accounts.find_user_by_username(db, str(account).strip())
        except accounts.AccountNotFound as exc:
            raise PackError(f"目标账号不存在：{account}") from exc
        if user.disabled:
            raise PackError(f"目标账号已停用：{account}")
        return user
    owner = db.scalar(
        select(AuthUser).where(AuthUser.role == "owner").order_by(AuthUser.id)
    )
    if owner is None:
        raise PackError("库里没有主人账号（auth_users.role=owner），请先用账号入口建号")
    if owner.disabled:
        raise PackError("主人账号已停用，无法导入")
    return owner


def ensure_508001_registered(db: Session) -> tuple[Security, bool]:
    """确认 508001 已登记为收费公路 REIT；没登记就按系统登记入口补登记。"""
    if reit_type(PACK_CODE) != "收费公路":
        raise PackError("REIT 类型对照表里 508001 不是收费公路，停止导入")
    _, code, symbol = normalize_reit_code(PACK_CODE)
    security = db.scalar(select(Security).where(Security.code == code))
    if registered_reit_security(db, security):
        assert security is not None
        return security, False
    universe = db.scalar(select(SecurityUniverse).where(SecurityUniverse.code == code))
    name = ""
    if security is not None and (security.name or "").strip():
        name = security.name.strip()
    elif universe is not None and (universe.name or "").strip():
        name = universe.name.strip()
    try:
        security = register_reit_security(
            db,
            code=PACK_CODE,
            name=name or PACK_NAME,
            market="A",
            commit=True,
        )
    except ReitValuationError as exc:
        raise PackError(f"补登记 508001 失败：{exc}") from exc
    return security, True


def _material_values(doc: dict[str, Any], fetched_at: datetime) -> dict[str, Any]:
    return {
        "category": "upload",
        "source": PACK_SOURCE,
        "fetched_at": fetched_at,
        "url": "",
        "file_path": "",
        "mime_type": "",
        "size_bytes": len(doc["content"].encode("utf-8")),
        "sha256": doc["sha256"],
        "evidence_level": doc["evidence_level"],
        "user_provided": True,
        "content": doc["content"],
    }


def _attachment_values(
    item: dict[str, Any], fetched_at: datetime, stored_path: str
) -> dict[str, Any]:
    return {
        "category": "upload",
        "source": PACK_SOURCE,
        "fetched_at": fetched_at,
        "url": "",
        "file_path": stored_path,
        "mime_type": item["mime_type"],
        "size_bytes": int(item["size_bytes"]),
        "sha256": item["sha256"],
        "evidence_level": "fact",
        "user_provided": True,
        "content": "",
    }


def _existing_matches(row: dict[str, Any], values: dict[str, Any]) -> bool:
    if row.get("category") != values["category"]:
        return False
    if (row.get("source") or "") != values["source"]:
        return False
    if (row.get("url") or "") != values["url"]:
        return False
    if (row.get("file_path") or "") != values["file_path"]:
        return False
    if (row.get("mime_type") or "") != values["mime_type"]:
        return False
    if int(row.get("size_bytes") or 0) != int(values["size_bytes"]):
        return False
    if (row.get("sha256") or "") != values["sha256"]:
        return False
    if row.get("evidence_level") != values["evidence_level"]:
        return False
    if bool(row.get("user_provided")) != bool(values["user_provided"]):
        return False
    current_fetched = row.get("fetched_at")
    if current_fetched:
        try:
            parsed = datetime.fromisoformat(
                str(current_fetched).replace("Z", "+00:00")
            )
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            if parsed.astimezone(UTC).replace(microsecond=0) != values[
                "fetched_at"
            ].astimezone(UTC).replace(microsecond=0):
                return False
        except (TypeError, ValueError):
            return False
    return True


def _upsert_material(
    db: Session,
    project_id: int,
    existing_by_title: dict[str, dict[str, Any]],
    title: str,
    values: dict[str, Any],
    *,
    content: str | None = None,
) -> str:
    row = existing_by_title.get(title)
    if row is None:
        created = research.create_material(db, project_id, title=title, **values)
        existing_by_title[title] = {**created, "content": values.get("content", "")}
        return "created"
    if content is not None and "content" not in row:
        full = research.get_material(db, int(row["id"]))
        row["content"] = full.get("content") or ""
    changed = not _existing_matches(row, values)
    if content is not None and (row.get("content") or "") != content:
        changed = True
    if not changed:
        return "skipped"
    changes = dict(values)
    if content is not None:
        changes["content"] = content
    updated = research.update_material(db, int(row["id"]), changes)
    existing_by_title[title] = {
        **updated,
        "content": changes.get("content", row.get("content", "")),
    }
    return "updated"


def _copy_attachments(
    pack: dict[str, Any], root: Path, project_path: Path
) -> tuple[dict[str, str], dict[str, int]]:
    """复制附件到项目目录，返回 {资料标题: 相对附件根目录的 file_path} 与计数。"""
    stored: dict[str, str] = {}
    copied = 0
    skipped = 0
    project_path.mkdir(parents=True, exist_ok=True)
    for item in pack["attachments"]:
        rel = item["rel"]
        destination = (project_path / rel).resolve()
        try:
            destination.relative_to(project_path.resolve())
        except ValueError as exc:
            raise PackError(f"附件相对路径越界：{rel}") from exc
        destination.parent.mkdir(parents=True, exist_ok=True)
        need_copy = True
        if destination.is_file() and destination.stat().st_size == item["size_bytes"]:
            if _sha256_file(destination) == item["sha256"]:
                need_copy = False
        if need_copy:
            temp = destination.with_name(destination.name + ".importing")
            shutil.copy2(item["abs"], temp)
            temp.replace(destination)
            copied += 1
        else:
            skipped += 1
        stored[item["title"]] = research_files.relative_to_root(root, destination)
    return stored, {"files_copied": copied, "files_skipped": skipped}


def import_pack(
    pack_dir: str | Path,
    *,
    account: str | None = None,
    settings: Settings | None = None,
    research_dir: str | Path | None = None,
    session: Session | None = None,
) -> dict[str, Any]:
    """把资料包导入成一个账号下的 508001 研究项目；返回导入摘要。"""
    pack_path = Path(pack_dir).expanduser().resolve()
    pack = parse_pack(pack_path)
    settings_obj = settings if settings is not None else get_settings()
    root = (
        Path(research_dir).expanduser().resolve()
        if research_dir is not None
        else research_files.research_root(settings_obj)
    )
    own_session = session is None
    db = session if session is not None else database.SessionLocal()
    try:
        user = resolve_account(db, account)
        security, registered_now = ensure_508001_registered(db)
        # 绑定账号作用域后再动个人表
        if getattr(db, "info", None) is not None:
            database.bind_user_scope(db, int(user.id))
        project_path = research_files.project_dir(root, user.username, security.code)

        project, project_created = research.enter_project(
            db,
            security_id=int(security.id),
            status="to_research",
            created_from="import",
        )
        project_id = int(project["id"])
        stored_paths, file_counts = _copy_attachments(pack, root, project_path)

        fetched_at = pack["fetched_at"]
        materials = research.list_materials(db, project_id)
        existing_by_title = {str(row["title"]): row for row in materials}
        counts = {
            "docs": {"created": 0, "updated": 0, "skipped": 0},
            "attachments": {"created": 0, "updated": 0, "skipped": 0},
        }
        # 先建附件（倒序建，列表按 id 倒序时文件夹顺序正好正序），再倒序建四份文档：
        # 列表按 fetched_at desc, id desc 排序，得到 00→01→02→03 后接附件。
        for item in reversed(pack["attachments"]):
            values = _attachment_values(
                item, fetched_at, stored_paths[item["title"]]
            )
            result = _upsert_material(
                db, project_id, existing_by_title, item["title"], values, content=""
            )
            counts["attachments"][result] += 1
        for doc in reversed(pack["docs"]):
            values = _material_values(doc, fetched_at)
            result = _upsert_material(
                db,
                project_id,
                existing_by_title,
                doc["title"],
                values,
                content=doc["content"],
            )
            counts["docs"][result] += 1

        # 步骤：按 position 幂等，不重复建；已存在（含用户改过的）跳过保留
        existing_steps = research.list_steps(db, project_id)
        step_by_position = {int(row["position"]): row for row in existing_steps}
        step_questions = {str(row["question"]) for row in existing_steps}
        step_counts = {"created": 0, "skipped": 0}
        for step in pack["steps"]:
            position = int(step["position"])
            if position in step_by_position or step["question"] in step_questions:
                step_counts["skipped"] += 1
                continue
            created_step = research.create_step(
                db,
                project_id,
                position=position,
                question=step["question"],
                material_hint=step["material_hint"],
                source_hint=step["source_hint"],
                pass_criteria=step["pass_criteria"],
                done=False,
            )
            step_by_position[position] = created_step
            step_questions.add(step["question"])
            step_counts["created"] += 1

        # 要盯的事：按「盯的第X件：」前缀幂等，已有同样一件就跳过保留
        existing_watch = research.list_watch_items(db, project_id)
        watch_counts = {"created": 0, "skipped": 0}
        for item in pack["watch_items"]:
            key = item["key"]
            if any(
                key in str(row.get("content") or "")
                or str(row.get("content") or "") == item["content"]
                for row in existing_watch
            ):
                watch_counts["skipped"] += 1
                continue
            created_watch = research.create_watch_item(
                db, project_id, content=item["content"], due_date=None
            )
            existing_watch.append(created_watch)
            watch_counts["created"] += 1

        # 笔记：已有非空笔记不覆盖，只在空/没有时按模板预填
        note = research.get_note(db, project_id)
        if (note.get("content") or "").strip():
            note_result = "skipped"
        else:
            research.save_note(
                db,
                project_id,
                content=pack["note_template"],
                source="import",
                summary="按资料包的研究笔记模板预填",
            )
            note_result = "created"

        # 「还没查到的」：以【没核到】行整体重建，保留手写备注
        current_project = research.get_project(db, project_id)
        merged_note = research_collect.merge_missing_note(
            current_project.get("missing_note") or "", pack["missing_lines"]
        )
        if merged_note != (current_project.get("missing_note") or ""):
            research.update_project(db, project_id, {"missing_note": merged_note})

        return {
            "ok": True,
            "account": user.username,
            "user_id": int(user.id),
            "project_id": project_id,
            "project_created": project_created,
            "security_id": int(security.id),
            "security_code": security.code,
            "security_name": security.name,
            "reit_registered_now": registered_now,
            "pack_dir": str(pack_path),
            "project_dir": str(project_path),
            "docs": {
                "total": len(pack["docs"]),
                **counts["docs"],
                "titles": [doc["title"] for doc in pack["docs"]],
            },
            "attachments": {
                "total": len(pack["attachments"]),
                **counts["attachments"],
                **file_counts,
            },
            "steps": {"total": len(pack["steps"]), **step_counts},
            "watch_items": {"total": len(pack["watch_items"]), **watch_counts},
            "note": note_result,
            "missing_note_lines": len(pack["missing_lines"]),
        }
    finally:
        if own_session:
            db.close()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m stock_agent.research_import",
        description=(
            "把沪杭甬 REIT（508001）自助研究包导入成指定账号下的研究项目；"
            "重复执行不会产生重复项目或重复资料。"
        ),
    )
    parser.add_argument(
        "pack_dir",
        help="资料包目录（含 4 份 Markdown、pack.json 与 材料/ 目录）",
    )
    parser.add_argument(
        "--account",
        default=None,
        help="目标账号用户名；不填时默认主人账号（role=owner）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="以 JSON 输出导入摘要，便于脚本调用",
    )
    return parser


def _print_summary(result: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, ensure_ascii=False))
        return
    docs = result["docs"]
    attachments = result["attachments"]
    steps = result["steps"]
    watch = result["watch_items"]
    print(f"账号：{result['account']}（id={result['user_id']}）")
    print(
        f"研究项目：508001（project_id={result['project_id']}，"
        f"{'新建' if result['project_created'] else '已存在'}）"
    )
    print(
        "REIT 登记："
        + ("本次补登记为收费公路 REIT" if result["reit_registered_now"] else "已是收费公路 REIT")
    )
    print(f"资料包：{result['pack_dir']}")
    docs_part = (
        f"{docs['total']} 份文档（新建 {docs['created']} / 更新 {docs['updated']}"
        f" / 跳过 {docs['skipped']}）"
    )
    attach_part = (
        f"{attachments['total']} 个附件（新建 {attachments['created']}"
        f" / 更新 {attachments['updated']} / 跳过 {attachments['skipped']}）"
    )
    print(f"资料：{docs_part}，{attach_part}")
    print(
        f"附件文件：复制 {attachments['files_copied']} 个，"
        f"已存在跳过 {attachments['files_skipped']} 个；目录 {result['project_dir']}"
    )
    print(
        f"步骤：{steps['total']} 步（新建 {steps['created']} / 跳过 {steps['skipped']}）；"
        f"要盯的事：{watch['total']} 件（新建 {watch['created']} / 跳过 {watch['skipped']}）"
    )
    print(
        f"笔记：{'按模板预填' if result['note'] == 'created' else '已有内容，跳过'}；"
        f"还没查到清单：{result['missing_note_lines']} 条【没核到】"
    )


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        bind = getattr(database.SessionLocal, "kw", {}).get("bind")
        if bind is not None:
            ensure_schema(bind)
        result = import_pack(args.pack_dir, account=args.account)
        _print_summary(result, bool(args.json))
        return 0
    except (PackError, ReitValuationError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"导入失败：{exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI 给出可读错误
        if args.json:
            print(
                json.dumps(
                    {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                    ensure_ascii=False,
                )
            )
        else:
            print(f"导入失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
