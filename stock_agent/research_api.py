"""研究工作台（批 1）接口：5 张表的增删改查，全部按账号隔离。

路径统一挂在 /api/research 下：
- 未登录 401（沿用全局登录中间件）；跨账号按 id 读写一律 404（不是 403），
  主人也读不到别人的项目、资料与笔记；
- 项目按 (账号, 标的) 唯一：POST /projects 幂等，重复进入返回已有项目（created=false）；
- 删除项目会一并删掉它的步骤、资料、笔记、要盯的事和资料收集进度；
- 笔记有长度上限（20000 字），超限回 422，并留改动历史（快照在笔记行内）；
- 不调模型、不做自动收集、不做转判断点。
"""

from __future__ import annotations

import mimetypes
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from stock_agent import research, research_collect, research_files
from stock_agent.config import get_settings
from stock_agent.database import AuthUser, Security, get_db, session_user_id

router = APIRouter(prefix="/api/research", tags=["research"])

DbSession = Annotated[Session, Depends(get_db)]


class ProjectEnterIn(BaseModel):
    security_id: int | None = None
    symbol: str | None = None
    market: str | None = None
    code: str | None = None
    status: str | None = None
    next_review_date: str | None = None
    missing_note: str | None = None
    created_from: str = "manual"


class ProjectUpdateIn(BaseModel):
    status: str | None = None
    last_researched_at: datetime | None = None
    next_review_date: str | None = None
    missing_note: str | None = None


class StepIn(BaseModel):
    position: int | None = None
    question: str = ""
    material_hint: str = ""
    source_hint: str = ""
    pass_criteria: str = ""
    done: bool | None = False


class StepUpdateIn(BaseModel):
    position: int | None = None
    question: str | None = None
    material_hint: str | None = None
    source_hint: str | None = None
    pass_criteria: str | None = None
    done: bool | None = None


class MaterialIn(BaseModel):
    category: str = research.DEFAULT_MATERIAL_CATEGORY
    title: str = ""
    source: str = ""
    fetched_at: datetime | None = None
    url: str = ""
    document_id: int | None = None
    file_path: str = ""
    mime_type: str = ""
    size_bytes: int = 0
    sha256: str = ""
    evidence_level: str = research.DEFAULT_EVIDENCE_LEVEL
    user_provided: bool = False
    content: str = ""


class MaterialUpdateIn(BaseModel):
    category: str | None = None
    title: str | None = None
    source: str | None = None
    fetched_at: datetime | None = None
    url: str | None = None
    document_id: int | None = None
    file_path: str | None = None
    mime_type: str | None = None
    size_bytes: int | None = None
    sha256: str | None = None
    evidence_level: str | None = None
    user_provided: bool | None = None
    content: str | None = None


class NoteSaveIn(BaseModel):
    # 字段都可以不传：只更新真正传了的字段，不传 content 时正文保持不变；
    # 显式传空串 "" 仍然算清空正文。
    content: str | None = None
    summary: str | None = None
    source: str | None = None


class WatchItemIn(BaseModel):
    content: str = ""
    due_date: str | None = None
    converted_to_checkpoint: bool = False
    checkpoint_id: int | None = None


class WatchItemUpdateIn(BaseModel):
    content: str | None = None
    due_date: str | None = None
    converted_to_checkpoint: bool | None = None
    checkpoint_id: int | None = None


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, research.ResearchNotFound):
        return HTTPException(404, str(exc))
    if isinstance(exc, research.ResearchInvalid):
        return HTTPException(422, str(exc))
    if isinstance(exc, research_files.ResearchFileError):
        return HTTPException(422, str(exc))
    return HTTPException(400, str(exc))


def _session_username(db: Session) -> str | None:
    """当前作用域会话对应的账号用户名（附件目录按账号名隔离）。"""
    user_id = session_user_id(db)
    if user_id is None:
        return None
    user = db.get(AuthUser, int(user_id))
    if user is None:
        return None
    return user.username


def _validated_material_file_path(
    db: Session, project_id: int, file_path: str | None
) -> str:
    """写资料时校验客户端 file_path：必须是当前账号、当前项目目录下的相对路径。"""
    raw = (file_path or "").strip()
    if not raw:
        return ""
    project = research.get_project_row(db, int(project_id))
    security = db.get(Security, int(project.security_id))
    username = _session_username(db)
    if security is None or not username:
        raise research_files.ResearchFileError("无法确定附件归属目录")
    root = research_files.research_root(get_settings())
    return research_files.normalize_client_file_path(
        root, raw, username=username, project_code=security.code
    )


# ---------------------------------------------------------------- 项目


@router.get("/projects")
def list_projects(db: DbSession, security_id: int | None = None) -> dict[str, Any]:
    items = research.list_projects(db, security_id=security_id)
    return {"items": items, "total": len(items)}


@router.post("/projects", status_code=201)
def enter_project(payload: ProjectEnterIn, db: DbSession) -> dict[str, Any]:
    try:
        data, created = research.enter_project(
            db,
            security_id=payload.security_id,
            symbol=payload.symbol,
            market=payload.market,
            code=payload.code,
            status=payload.status,
            next_review_date=payload.next_review_date,
            missing_note=payload.missing_note,
            created_from=payload.created_from,
        )
    except (research.ResearchNotFound, research.ResearchInvalid) as exc:
        raise _http_error(exc) from exc
    data["created"] = created
    return data


@router.get("/projects/{project_id}")
def get_project(project_id: int, db: DbSession) -> dict[str, Any]:
    try:
        return research.get_project(db, project_id)
    except research.ResearchNotFound as exc:
        raise _http_error(exc) from exc


@router.put("/projects/{project_id}")
def update_project(
    project_id: int, payload: ProjectUpdateIn, db: DbSession
) -> dict[str, Any]:
    try:
        return research.update_project(
            db, project_id, payload.model_dump(exclude_unset=True)
        )
    except (research.ResearchNotFound, research.ResearchInvalid) as exc:
        raise _http_error(exc) from exc


@router.delete("/projects/{project_id}")
def delete_project(project_id: int, db: DbSession) -> dict[str, Any]:
    try:
        return research.delete_project(db, project_id)
    except research.ResearchNotFound as exc:
        raise _http_error(exc) from exc


# ---------------------------------------------------------------- 自动收集


@router.post("/projects/{project_id}/collect")
def start_collect(
    project_id: int, tasks: BackgroundTasks, db: DbSession
) -> dict[str, Any]:
    """发起资料收集后台任务；重复或并发点只起一个任务，其余 409，跨账号 404。"""
    try:
        project = research.get_project_row(db, project_id)
    except research.ResearchNotFound as exc:
        raise _http_error(exc) from exc
    uid = session_user_id(db)
    if uid is None:
        raise HTTPException(401, "当前会话没有绑定用户作用域")
    # 数据库层原子占用：并发请求只有一个能改成 running，其余直接 409，不起第二个任务
    project_token = research_collect.project_token_of(project)
    if not research_collect.claim_collect_start(project_id, uid):
        current = research_collect.read_collect_status(db, project_id)
        stage = current["stage"] or "准备"
        raise HTTPException(
            409,
            f"该项目的资料收集正在进行（{stage}），完成后再发起",
        )
    research_collect.mark_project_collecting(
        db, project_id, project_token=project_token
    )
    tasks.add_task(
        research_collect.run_research_collect_job,
        get_settings(),
        project_id,
        uid,
        project_token,
    )
    return {"ok": True, "message": "资料收集任务已开始"}


@router.get("/projects/{project_id}/collect/status")
def collect_status(project_id: int, db: DbSession) -> dict[str, Any]:
    try:
        research.get_project_row(db, project_id)
    except research.ResearchNotFound as exc:
        raise _http_error(exc) from exc
    return research_collect.read_collect_status(db, project_id)


@router.post("/projects/{project_id}/collect/cancel")
def cancel_collect(project_id: int, db: DbSession) -> dict[str, Any]:
    try:
        research.get_project_row(db, project_id)
    except research.ResearchNotFound as exc:
        raise _http_error(exc) from exc
    if not research_collect.request_collect_cancel(db, project_id):
        raise HTTPException(409, "当前没有进行中的资料收集")
    return {"ok": True, "message": "已请求暂停，当前步骤结束后退出"}


# ---------------------------------------------------------------- 步骤


@router.get("/projects/{project_id}/steps")
def list_steps(project_id: int, db: DbSession) -> dict[str, Any]:
    try:
        items = research.list_steps(db, project_id)
    except research.ResearchNotFound as exc:
        raise _http_error(exc) from exc
    return {"items": items, "total": len(items)}


@router.get("/projects/{project_id}/steps/table")
def steps_table(project_id: int, db: DbSession) -> dict[str, Any]:
    """把当前项目的步骤清单生成 Markdown 表格（笔记里的「插入步骤表」）。"""
    try:
        return research.steps_table(db, project_id)
    except research.ResearchNotFound as exc:
        raise _http_error(exc) from exc


@router.post("/projects/{project_id}/steps", status_code=201)
def create_step(project_id: int, payload: StepIn, db: DbSession) -> dict[str, Any]:
    try:
        return research.create_step(
            db,
            project_id,
            position=payload.position,
            question=payload.question,
            material_hint=payload.material_hint,
            source_hint=payload.source_hint,
            pass_criteria=payload.pass_criteria,
            done=payload.done,
        )
    except (research.ResearchNotFound, research.ResearchInvalid) as exc:
        raise _http_error(exc) from exc


@router.get("/steps/{step_id}")
def get_step(step_id: int, db: DbSession) -> dict[str, Any]:
    try:
        return research.get_step(db, step_id)
    except research.ResearchNotFound as exc:
        raise _http_error(exc) from exc


@router.put("/steps/{step_id}")
def update_step(step_id: int, payload: StepUpdateIn, db: DbSession) -> dict[str, Any]:
    try:
        return research.update_step(db, step_id, payload.model_dump(exclude_unset=True))
    except (research.ResearchNotFound, research.ResearchInvalid) as exc:
        raise _http_error(exc) from exc


@router.delete("/steps/{step_id}")
def delete_step(step_id: int, db: DbSession) -> dict[str, Any]:
    try:
        return research.delete_step(db, step_id)
    except research.ResearchNotFound as exc:
        raise _http_error(exc) from exc


# ---------------------------------------------------------------- 资料


@router.get("/projects/{project_id}/materials")
def list_materials(
    project_id: int, db: DbSession, category: str | None = None
) -> dict[str, Any]:
    try:
        items = research.list_materials(db, project_id, category=category)
    except (research.ResearchNotFound, research.ResearchInvalid) as exc:
        raise _http_error(exc) from exc
    return {"items": items, "total": len(items)}


@router.post("/projects/{project_id}/materials", status_code=201)
def create_material(
    project_id: int, payload: MaterialIn, db: DbSession
) -> dict[str, Any]:
    try:
        fields = payload.model_dump()
        fields["file_path"] = _validated_material_file_path(
            db, project_id, fields.get("file_path")
        )
        return research.create_material(db, project_id, **fields)
    except research_files.ResearchFileError as exc:
        raise _http_error(exc) from exc
    except (research.ResearchNotFound, research.ResearchInvalid) as exc:
        raise _http_error(exc) from exc


@router.get("/materials/{material_id}")
def get_material(material_id: int, db: DbSession) -> dict[str, Any]:
    try:
        return research.get_material(db, material_id)
    except research.ResearchNotFound as exc:
        raise _http_error(exc) from exc


@router.get("/materials/{material_id}/file")
def get_material_file(
    material_id: int, db: DbSession, download: bool = False
) -> FileResponse:
    """读取导入到 data/research/<账号>/<项目>/ 的附件：默认站内看，download=1 下载。

    先按账号作用域查资料行（别人的资料或跨账号 404），再只允许读取 research
    附件目录内的文件，绝对路径与 .. 一律拒绝。
    """
    try:
        material = research.get_material(db, material_id)
    except research.ResearchNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    stored = str(material.get("file_path") or "").strip()
    if not stored:
        raise HTTPException(404, "这份资料没有附件文件")
    try:
        project = research.get_project_row(db, int(material["project_id"]))
        security = db.get(Security, int(project.security_id))
        username = _session_username(db)
        if security is None or not username:
            raise research_files.ResearchFileError("附件路径不合法")
        root = research_files.research_root(get_settings())
        path = research_files.resolve_in_project(
            root, stored, username=username, project_code=security.code
        )
    except (research.ResearchNotFound, research_files.ResearchFileError) as exc:
        raise HTTPException(404, str(exc)) from exc
    guessed = mimetypes.guess_type(path.name)[0]
    media_type = guessed or str(material.get("mime_type") or "") or "application/octet-stream"
    if download or not research_files.inline_allowed(path):
        return FileResponse(path, media_type=media_type, filename=path.name)
    return FileResponse(
        path,
        media_type=media_type,
        filename=path.name,
        content_disposition_type="inline",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
        },
    )


@router.put("/materials/{material_id}")
def update_material(
    material_id: int, payload: MaterialUpdateIn, db: DbSession
) -> dict[str, Any]:
    try:
        material = research.get_material(db, material_id)
        fields = payload.model_dump(exclude_unset=True)
        if "file_path" in fields:
            fields["file_path"] = _validated_material_file_path(
                db, int(material["project_id"]), fields["file_path"]
            )
        return research.update_material(db, material_id, fields)
    except research_files.ResearchFileError as exc:
        raise _http_error(exc) from exc
    except (research.ResearchNotFound, research.ResearchInvalid) as exc:
        raise _http_error(exc) from exc


@router.delete("/materials/{material_id}")
def delete_material(material_id: int, db: DbSession) -> dict[str, Any]:
    try:
        return research.delete_material(db, material_id)
    except research.ResearchNotFound as exc:
        raise _http_error(exc) from exc


# ---------------------------------------------------------------- 笔记


@router.get("/projects/{project_id}/note")
def get_note(project_id: int, db: DbSession) -> dict[str, Any]:
    try:
        return research.get_note(db, project_id)
    except research.ResearchNotFound as exc:
        raise _http_error(exc) from exc


@router.put("/projects/{project_id}/note")
def save_note(project_id: int, payload: NoteSaveIn, db: DbSession) -> dict[str, Any]:
    fields = payload.model_dump(exclude_unset=True)
    content = fields.get("content") if "content" in fields else None
    summary = fields.get("summary")
    source = fields.get("source")
    try:
        return research.save_note(
            db,
            project_id,
            content=content,
            source=source if source is not None else "manual",
            summary=summary if summary is not None else "",
        )
    except (research.ResearchNotFound, research.ResearchInvalid) as exc:
        raise _http_error(exc) from exc


@router.delete("/projects/{project_id}/note")
def delete_note(project_id: int, db: DbSession) -> dict[str, Any]:
    try:
        return research.delete_note(db, project_id)
    except research.ResearchNotFound as exc:
        raise _http_error(exc) from exc


@router.get("/projects/{project_id}/note/revisions")
def list_note_revisions(
    project_id: int, db: DbSession, with_content: bool = False
) -> dict[str, Any]:
    try:
        items = research.list_note_revisions(
            db, project_id, with_content=with_content
        )
    except research.ResearchNotFound as exc:
        raise _http_error(exc) from exc
    return {"items": items, "total": len(items)}


@router.get("/projects/{project_id}/note/revisions/{version}")
def get_note_revision(
    project_id: int, version: int, db: DbSession
) -> dict[str, Any]:
    try:
        return research.get_note_revision(db, project_id, version)
    except research.ResearchNotFound as exc:
        raise _http_error(exc) from exc


# ---------------------------------------------------------------- 要盯的事


@router.get("/projects/{project_id}/watch-items")
def list_watch_items(project_id: int, db: DbSession) -> dict[str, Any]:
    try:
        items = research.list_watch_items(db, project_id)
    except research.ResearchNotFound as exc:
        raise _http_error(exc) from exc
    return {"items": items, "total": len(items)}


@router.post("/projects/{project_id}/watch-items", status_code=201)
def create_watch_item(
    project_id: int, payload: WatchItemIn, db: DbSession
) -> dict[str, Any]:
    try:
        return research.create_watch_item(
            db,
            project_id,
            content=payload.content,
            due_date=payload.due_date,
            converted_to_checkpoint=payload.converted_to_checkpoint,
            checkpoint_id=payload.checkpoint_id,
        )
    except (research.ResearchNotFound, research.ResearchInvalid) as exc:
        raise _http_error(exc) from exc


@router.get("/watch-items/{item_id}")
def get_watch_item(item_id: int, db: DbSession) -> dict[str, Any]:
    try:
        return research.get_watch_item(db, item_id)
    except research.ResearchNotFound as exc:
        raise _http_error(exc) from exc


@router.put("/watch-items/{item_id}")
def update_watch_item(
    item_id: int, payload: WatchItemUpdateIn, db: DbSession
) -> dict[str, Any]:
    try:
        return research.update_watch_item(
            db, item_id, payload.model_dump(exclude_unset=True)
        )
    except (research.ResearchNotFound, research.ResearchInvalid) as exc:
        raise _http_error(exc) from exc


@router.post("/watch-items/{item_id}/convert")
def convert_watch_item(item_id: int, db: DbSession) -> dict[str, Any]:
    """把一条要盯的事一键转成个股页判断点（验证项）；重复点幂等，跨账号 404。"""
    try:
        return research.convert_watch_item_to_checkpoint(db, item_id)
    except (research.ResearchNotFound, research.ResearchInvalid) as exc:
        raise _http_error(exc) from exc


@router.delete("/watch-items/{item_id}")
def delete_watch_item(item_id: int, db: DbSession) -> dict[str, Any]:
    try:
        return research.delete_watch_item(db, item_id)
    except research.ResearchNotFound as exc:
        raise _http_error(exc) from exc
