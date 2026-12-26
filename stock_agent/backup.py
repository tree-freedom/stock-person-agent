"""SQLite 备份：每天一份，保留最近 7 份。

为什么在应用里做而不是服务器 cron：这个项目的数据全在一个 SQLite 文件里，容器把
它挂在 volume 上；应用内备份不需要额外进服务器配定时，也不会因为换机器而漏掉。
用的是 SQLite 官方的 backup API（页级一致性拷贝），不是 `cp`——`cp` 在有写入时
可能拷到半截事务，恢复时会报 malformed。

备份落在 `/data/backups`（volume 里），随数据目录一起持久化。
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from stock_agent.config import Settings
from stock_agent.database import JobRun, SessionLocal

KEEP_BACKUPS = 7


def _database_path(settings: Settings) -> Path:
    url = settings.database_url
    if not url.startswith("sqlite:///"):
        raise ValueError(f"只支持 SQLite 备份，当前是 {url}")
    return Path(url.replace("sqlite:///", "/", 1))


def backup_dir(settings: Settings) -> Path:
    return _database_path(settings).parent / "backups"


def run_backup(settings: Settings) -> dict:
    """做一份备份并轮转，返回结果摘要（同时写一条 job_runs 便于核对）。"""
    source = _database_path(settings)
    if not source.exists():
        raise FileNotFoundError(f"数据库文件不存在：{source}")
    folder = backup_dir(settings)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
    target = folder / f"stock_agent-{stamp}.db"
    session = SessionLocal()
    run = JobRun(job_name="db_backup")
    session.add(run)
    session.commit()
    try:
        with sqlite3.connect(source) as src, sqlite3.connect(target) as dst:
            src.backup(dst)
        size = target.stat().st_size
        removed = _rotate(folder)
        run.status = "success"
        run.detail = f"{target.name}（{size / 1e6:.1f} MB），保留最近 {KEEP_BACKUPS} 份"
        if removed:
            run.detail += f"，清理 {removed} 份旧备份"
        return {"file": target.name, "size": size, "removed": removed}
    except Exception as exc:
        run.status = "failed"
        run.detail = str(exc)[:500]
        raise
    finally:
        run.finished_at = datetime.now(UTC)
        session.commit()
        session.close()


def _rotate(folder: Path) -> int:
    files = sorted(folder.glob("stock_agent-*.db"), reverse=True)
    removed = 0
    for old in files[KEEP_BACKUPS:]:
        old.unlink(missing_ok=True)
        removed += 1
    return removed


def latest_backup(settings: Settings) -> dict | None:
    folder = backup_dir(settings)
    files = sorted(folder.glob("stock_agent-*.db"), reverse=True)
    if not files:
        return None
    newest = files[0]
    return {
        "file": newest.name,
        "size": newest.stat().st_size,
        "created_at": datetime.fromtimestamp(newest.stat().st_mtime, UTC).isoformat(),
        "count": len(files),
    }
