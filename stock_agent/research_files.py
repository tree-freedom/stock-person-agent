"""研究项目附件目录：data/research/<账号>/<项目>/ 的路径解析与安全校验。

导入 508001 资料包时，附件（图表、视频、PPT、CSV、字幕等）复制到
`<document_dir 的上一级>/research/<账号>/<标的代码>/`，不进 git；
项目页通过接口按资料 id 读取附件，接口先按账号作用域查到资料行，再只允许
读取当前账号、当前项目目录内的文件，防止路径穿越、跨账号读取与符号链接逃逸。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from stock_agent.config import Settings

_ACCOUNT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_PROJECT_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")

# 站内内联查看只允许这类文件；HTML / SVG / PPTX 等其余类型一律按附件下载。
_INLINE_SUFFIXES = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".bmp",
        ".mp4",
        ".webm",
        ".ogg",
        ".mov",
        ".txt",
        ".md",
        ".markdown",
        ".csv",
        ".srt",
        ".tsv",
        ".json",
        ".log",
    }
)


class ResearchFileError(ValueError):
    """附件路径不合法或文件不存在。"""


def research_root(settings: Settings | None = None) -> Path:
    """附件根目录：默认是 document_dir 的同级 research 目录（即 data/research）。"""
    override = os.getenv("RESEARCH_DIR", "").strip()
    if override:
        return Path(override)
    if settings is None:
        from stock_agent.config import get_settings

        settings = get_settings()
    return Path(settings.document_dir).parent / "research"


def safe_account_dirname(username: str) -> str:
    value = (username or "").strip()
    if not _ACCOUNT_NAME_RE.fullmatch(value):
        raise ResearchFileError(f"账号名不能用作附件目录名：{username!r}")
    return value


def safe_project_dirname(code: str) -> str:
    value = (code or "").strip()
    if not _PROJECT_CODE_RE.fullmatch(value):
        raise ResearchFileError(f"项目标识不能用作附件目录名：{code!r}")
    return value


def project_dir(root: Path, username: str, project_code: str) -> Path:
    return Path(root) / safe_account_dirname(username) / safe_project_dirname(project_code)


def relative_to_root(root: Path, path: Path) -> str:
    """把文件路径转成相对附件根目录的 posix 路径（存进 research_materials.file_path）。"""
    try:
        return path.resolve().relative_to(Path(root).resolve()).as_posix()
    except (ValueError, OSError) as exc:
        raise ResearchFileError("附件文件不在研究附件目录内") from exc


def inline_allowed(path: str | Path) -> bool:
    """这份附件是否允许浏览器内联查看（白名单之外一律下载）。"""
    return Path(str(path)).suffix.lower() in _INLINE_SUFFIXES


def _safe_candidate(stored: str) -> tuple[str, Path]:
    raw = (stored or "").strip()
    if not raw:
        raise ResearchFileError("这份资料没有附件文件")
    if "\x00" in raw or ".." in raw or "\\" in raw:
        raise ResearchFileError("附件路径不合法")
    if raw.startswith("/"):
        raise ResearchFileError("附件路径不合法")
    candidate = Path(raw)
    if candidate.is_absolute():
        raise ResearchFileError("附件路径不合法")
    return raw, candidate


def _resolve_under_project(
    root: Path, candidate: Path, *, username: str, project_code: str, must_exist: bool
) -> Path:
    base = project_dir(root, username, project_code).resolve()
    root_resolved = Path(root).resolve()
    try:
        resolved = (root_resolved / candidate).resolve()
        resolved.relative_to(root_resolved)
        resolved.relative_to(base)
        if resolved == base:
            raise ResearchFileError("附件路径不合法")
        if must_exist and not resolved.is_file():
            raise ResearchFileError("附件文件不存在")
    except ResearchFileError:
        raise
    except (ValueError, OSError, RuntimeError) as exc:
        # 空字节、非法字符、符号链接循环等一律归一成「路径不合法」，由接口回 404/422
        raise ResearchFileError("附件路径不合法") from exc
    return resolved


def resolve_in_project(
    root: Path, stored: str, *, username: str, project_code: str
) -> Path:
    """读取附件：解析后的真实路径必须落在当前账号、当前项目目录内。"""
    _, candidate = _safe_candidate(stored)
    return _resolve_under_project(
        root, candidate, username=username, project_code=project_code, must_exist=True
    )


def normalize_client_file_path(
    root: Path, stored: str, *, username: str, project_code: str
) -> str:
    """写入资料时校验客户端传来的 file_path：必须是当前账号自己的目录前缀下的相对路径。"""
    raw = (stored or "").strip()
    if not raw:
        return ""
    _, candidate = _safe_candidate(raw)
    account = safe_account_dirname(username)
    code = safe_project_dirname(project_code)
    parts = candidate.parts
    if len(parts) < 3 or parts[0] != account or parts[1] != code:
        raise ResearchFileError(
            f"附件路径必须落在当前账号自己的目录下：{account}/{code}/"
        )
    _resolve_under_project(
        root, candidate, username=username, project_code=project_code, must_exist=False
    )
    return candidate.as_posix()
