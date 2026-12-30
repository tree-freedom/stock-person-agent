"""账户与角色隔离（批 1）数据库迁移脚本。

把单账号时代的个人数据表升级为按 user_id 隔离的多账号表结构：

- 46 张个人表统一重建：补 user_id NOT NULL 外键与索引，唯一键改为含 user_id 的复合键；
- 新建 user_settings，把 app_settings 里个人键（assistant_perm:* 与三个 digest）迁入主人名下；
- 新建 schema_migrations 并记录本次迁移名字，重复运行直接跳过；
- auth_users 里 id=1 的主人角色改为 owner；旧 guest 账号停用并清掉它们的登录会话。

用法（在项目目录或容器里）：

    python -m stock_agent.migrate_accounts_batch1 --dry-run --db /path/to/stock_agent.db
    python -m stock_agent.migrate_accounts_batch1 --apply --db /path/to/stock_agent.db

--dry-run 只读打开数据库，不写任何内容；--apply 在单个 SQLite 事务里完成全部表重建与数据迁移，
中途任何一步失败都会整体回滚，不会留下半迁移状态。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

MIGRATION_NAME = "accounts_batch1_user_isolation"

# 从 app_settings 迁到 user_settings 的个人键：助手长期权限 + 三个个人 digest
PERMISSION_PREFIX = "assistant_perm:"
PERSONAL_DIGEST_KEYS = (
    "memory_facts_digest",
    "agent_plan_digest",
    "today_feed_digest",
)


class MigrationFailure(RuntimeError):
    """迁移失败；apply 模式下此时事务已回滚。"""


def q(identifier: str) -> str:
    """SQLite 标识符加双引号。"""
    return '"' + identifier.replace('"', '""') + '"'


def is_personal_app_key(key: str) -> bool:
    return key.startswith(PERMISSION_PREFIX) or key in PERSONAL_DIGEST_KEYS


def _sqlite_dialect() -> Any:
    from sqlalchemy.dialects import sqlite

    return sqlite.dialect()


def _target_metadata_tables() -> tuple[dict[str, Any], Any, Any]:
    from stock_agent import database as dbmod

    legacy = sorted(dbmod.personal_table_names() - {"user_settings"})
    tables = {name: dbmod.Base.metadata.tables[name] for name in legacy}
    return (
        tables,
        dbmod.Base.metadata.tables["user_settings"],
        dbmod.Base.metadata.tables["schema_migrations"],
    )


def _create_table_sql(table: Any) -> str:
    from sqlalchemy.schema import CreateTable

    return str(CreateTable(table).compile(dialect=_sqlite_dialect()))


def _create_index_sqls(table: Any) -> list[str]:
    from sqlalchemy.schema import CreateIndex

    indexes = sorted(table.indexes, key=lambda item: item.name or "")
    return [str(CreateIndex(index).compile(dialect=_sqlite_dialect())) for index in indexes]


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _table_columns(con: sqlite3.Connection, name: str) -> list[str]:
    return [row[1] for row in con.execute(f"PRAGMA table_info({q(name)})")]


def _row_count(con: sqlite3.Connection, name: str) -> int:
    return int(con.execute(f"SELECT COUNT(*) FROM {q(name)}").fetchone()[0])


def _fingerprint(con: sqlite3.Connection, name: str, columns: list[str]) -> str:
    """按旧列集合对整表数据算一个稳定摘要，用来核对迁移前后业务数据没变。"""
    cols = ", ".join(q(column) for column in columns)
    rows = con.execute(f"SELECT {cols} FROM {q(name)}").fetchall()
    encoded = sorted(
        json.dumps(list(row), ensure_ascii=False, default=str, separators=(",", ":"))
        for row in rows
    )
    return hashlib.sha256("\n".join(encoded).encode("utf-8")).hexdigest()


def _quick_check(con: sqlite3.Connection) -> str:
    rows = con.execute("PRAGMA quick_check").fetchall()
    return str(rows[0][0]) if rows else ""


def _fk_violation_counts(con: sqlite3.Connection) -> Counter[tuple[str, str]]:
    """外键不一致按（表, 父表）计数；老库里已有的孤儿行不算本次迁移新增。"""
    return Counter(
        (str(row[0]), str(row[2]))
        for row in con.execute("PRAGMA foreign_key_check").fetchall()
    )


def _load_personals(
    con: sqlite3.Connection, tables: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """采集每张个人表迁移前的行数、摘要与列信息（只读）。"""
    report: dict[str, dict[str, Any]] = {}
    for name in tables:
        if not _table_exists(con, name):
            report[name] = {"rows": 0, "digest": "", "exists": False, "old_columns": []}
            continue
        old_columns = _table_columns(con, name)
        copy_columns = [column for column in old_columns if column != "user_id"]
        report[name] = {
            "rows": _row_count(con, name),
            "digest": _fingerprint(con, name, copy_columns),
            "exists": True,
            "old_columns": old_columns,
            "copy_columns": copy_columns,
        }
    return report


def _already_applied(con: sqlite3.Connection) -> bool:
    if not _table_exists(con, "schema_migrations"):
        return False
    row = con.execute(
        "SELECT 1 FROM schema_migrations WHERE name=? LIMIT 1", (MIGRATION_NAME,)
    ).fetchone()
    return row is not None


def _resolve_owner(con: sqlite3.Connection) -> tuple[dict[str, Any], list[tuple[Any, ...]]]:
    if not _table_exists(con, "auth_users"):
        raise MigrationFailure("数据库里没有 auth_users 表，无法确定主人账号")
    rows = con.execute(
        "SELECT id, username, role, disabled FROM auth_users ORDER BY id"
    ).fetchall()
    if not rows:
        raise MigrationFailure("auth_users 表为空，无法确定主人账号")
    owner = next((row for row in rows if int(row[0]) == 1), None)
    if owner is None:
        owner = next((row for row in rows if (row[2] or "") == "owner"), None)
    if owner is None:
        owner = next((row for row in rows if (row[2] or "") != "guest"), None)
    if owner is None:
        raise MigrationFailure("auth_users 里找不到主人账号（id=1 或非 guest 账号）")
    return (
        {"id": int(owner[0]), "username": str(owner[1] or ""), "role": str(owner[2] or "")},
        rows,
    )


def _plan_moves(con: sqlite3.Connection) -> dict[str, Any]:
    personal_keys: list[str] = []
    if _table_exists(con, "app_settings"):
        keys = [
            row[0]
            for row in con.execute("SELECT key FROM app_settings ORDER BY key").fetchall()
        ]
        personal_keys = [key for key in keys if is_personal_app_key(str(key))]
    guests = []
    if _table_exists(con, "auth_users"):
        guests = [
            int(row[0])
            for row in con.execute(
                "SELECT id FROM auth_users WHERE role='guest' ORDER BY id"
            ).fetchall()
        ]
    sessions = 0
    if guests and _table_exists(con, "auth_sessions"):
        placeholders = ",".join("?" for _ in guests)
        sessions = int(
            con.execute(
                f"SELECT COUNT(*) FROM auth_sessions WHERE user_id IN ({placeholders})",
                guests,
            ).fetchone()[0]
        )
    null_conversation_users = 0
    if _table_exists(con, "assistant_conversations"):
        columns = _table_columns(con, "assistant_conversations")
        if "user_id" in columns:
            null_conversation_users = int(
                con.execute(
                    "SELECT COUNT(*) FROM assistant_conversations WHERE user_id IS NULL"
                ).fetchone()[0]
            )
        else:
            null_conversation_users = _row_count(con, "assistant_conversations")
    return {
        "app_settings_keys": personal_keys,
        "guest_ids": guests,
        "guest_sessions": sessions,
        "conversation_rows_without_owner": null_conversation_users,
    }


def _report_dry_run(
    con: sqlite3.Connection,
    db_path: str,
    tables: dict[str, Any],
    owner: dict[str, Any],
    snapshot: dict[str, dict[str, Any]],
    moves: dict[str, Any],
) -> dict[str, Any]:
    return {
        "migration": MIGRATION_NAME,
        "mode": "dry-run",
        "db": db_path,
        "already_applied": False,
        "owner": owner,
        "quick_check_before": _quick_check(con),
        "foreign_key_violations_before": sum(_fk_violation_counts(con).values()),
        "tables": [
            {
                "name": name,
                "action": "rebuild" if snapshot[name]["exists"] else "create",
                "rows_before": snapshot[name]["rows"],
                "rows_after": None,
                "digest_before": snapshot[name]["digest"],
            }
            for name in sorted(tables)
        ],
        "rows_total_before": sum(item["rows"] for item in snapshot.values()),
        "app_settings": {"keys_to_move": moves["app_settings_keys"]},
        "auth": {
            "owner_id": owner["id"],
            "owner_role_before": owner["role"],
            "guests_to_disable": len(moves["guest_ids"]),
            "guest_ids": moves["guest_ids"],
            "guest_sessions_to_delete": moves["guest_sessions"],
        },
        "assistant_conversations_without_owner": moves["conversation_rows_without_owner"],
    }


def _apply_migration(
    con: sqlite3.Connection,
    db_path: str,
    tables: dict[str, Any],
    user_settings_table: Any,
    schema_migrations_table: Any,
    owner: dict[str, Any],
    snapshot: dict[str, dict[str, Any]],
    moves: dict[str, Any],
    simulate_failure_after: int | None,
) -> dict[str, Any]:
    quick_before = _quick_check(con)
    fk_before = _fk_violation_counts(con)
    con.execute("BEGIN IMMEDIATE")
    try:
        # 再查一次标记，防止并发下重复执行
        if _table_exists(con, "schema_migrations") and con.execute(
            "SELECT 1 FROM schema_migrations WHERE name=? LIMIT 1", (MIGRATION_NAME,)
        ).fetchone():
            con.execute("ROLLBACK")
            return {
                "migration": MIGRATION_NAME,
                "mode": "apply",
                "db": db_path,
                "already_applied": True,
                "quick_check": _quick_check(con),
            }

        # 新表：schema_migrations、user_settings
        if not _table_exists(con, "schema_migrations"):
            con.execute(_create_table_sql(schema_migrations_table))
        if not _table_exists(con, "user_settings"):
            con.execute(_create_table_sql(user_settings_table))
            for ddl in _create_index_sqls(user_settings_table):
                con.execute(ddl)

        table_reports: list[dict[str, Any]] = []
        processed = 0
        for name in sorted(tables):
            table = tables[name]
            target_columns = [column.name for column in table.columns]
            old = snapshot[name]
            if not old["exists"]:
                con.execute(_create_table_sql(table))
                for ddl in _create_index_sqls(table):
                    con.execute(ddl)
                table_reports.append(
                    {
                        "name": name,
                        "action": "create",
                        "rows_before": 0,
                        "rows_after": 0,
                        "digest_before": "",
                        "digest_after": "",
                        "digest_match": True,
                    }
                )
                processed += 1
                if simulate_failure_after is not None and processed == simulate_failure_after:
                    raise MigrationFailure(f"模拟中途失败：已重建 {processed} 张表")
                continue

            old_columns: list[str] = old["old_columns"]
            copy_columns: list[str] = old["copy_columns"]
            missing = [
                column
                for column in target_columns
                if column != "user_id" and column not in old_columns
            ]
            if missing:
                raise MigrationFailure(
                    f"{name} 旧表缺少目标列 {missing}，不自动补造数据，先人工确认"
                )

            tmp_name = f"__old_{name}"
            if _table_exists(con, tmp_name):
                con.execute(f"DROP TABLE {q(tmp_name)}")

            con.execute(f"ALTER TABLE {q(name)} RENAME TO {q(tmp_name)}")
            con.execute(_create_table_sql(table))

            insert_columns = ", ".join(q(column) for column in target_columns)
            select_parts = [
                "?" if column == "user_id" else q(column) for column in target_columns
            ]
            select_sql = ", ".join(select_parts)
            cursor = con.execute(
                f"INSERT INTO {q(name)} ({insert_columns}) "
                f"SELECT {select_sql} FROM {q(tmp_name)}",
                (owner["id"],),
            )
            copied = int(cursor.rowcount)
            if copied != old["rows"]:
                raise MigrationFailure(
                    f"{name} 行数不一致：迁移前 {old['rows']}，复制后 {copied}"
                )
            con.execute(f"DROP TABLE {q(tmp_name)}")
            for ddl in _create_index_sqls(table):
                con.execute(ddl)

            # 迁移后业务数据（不含 user_id）必须与迁移前完全一致
            digest_after = _fingerprint(con, name, copy_columns)
            if digest_after != old["digest"]:
                raise MigrationFailure(f"{name} 数据摘要前后不一致，已中止")
            bad_owner_rows = int(
                con.execute(
                    f"SELECT COUNT(*) FROM {q(name)} WHERE user_id IS NULL OR user_id != ?",
                    (owner["id"],),
                ).fetchone()[0]
            )
            if bad_owner_rows:
                raise MigrationFailure(f"{name} 还有 {bad_owner_rows} 行没有归到主人名下")
            table_reports.append(
                {
                    "name": name,
                    "action": "rebuild",
                    "rows_before": old["rows"],
                    "rows_after": copied,
                    "digest_before": old["digest"],
                    "digest_after": digest_after,
                    "digest_match": True,
                }
            )
            processed += 1
            if simulate_failure_after is not None and processed == simulate_failure_after:
                raise MigrationFailure(f"模拟中途失败：已重建 {processed} 张表")

        # app_settings 个人键 -> user_settings（主人名下），然后从全局表删除
        moved_settings: list[str] = []
        if _table_exists(con, "app_settings"):
            rows = con.execute(
                "SELECT key, value, updated_at FROM app_settings ORDER BY key"
            ).fetchall()
            for key, value, updated_at in rows:
                if not is_personal_app_key(str(key)):
                    continue
                con.execute(
                    "INSERT INTO user_settings (user_id, key, value, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    (owner["id"], str(key), value, updated_at),
                )
                con.execute("DELETE FROM app_settings WHERE key = ?", (str(key),))
                moved_settings.append(str(key))

        # 主人角色与旧 guest 停用
        con.execute("UPDATE auth_users SET role = 'owner' WHERE id = ?", (owner["id"],))
        guest_ids = moves["guest_ids"]
        disabled = 0
        sessions_deleted = 0
        if guest_ids:
            placeholders = ",".join("?" for _ in guest_ids)
            before = int(
                con.execute(
                    f"SELECT COUNT(*) FROM auth_users "
                    f"WHERE id IN ({placeholders}) AND disabled = 0",
                    guest_ids,
                ).fetchone()[0]
            )
            con.execute(
                f"UPDATE auth_users SET disabled = 1 WHERE id IN ({placeholders})",
                guest_ids,
            )
            disabled = before
            if _table_exists(con, "auth_sessions"):
                placeholders = ",".join("?" for _ in guest_ids)
                cursor = con.execute(
                    f"DELETE FROM auth_sessions WHERE user_id IN ({placeholders})",
                    guest_ids,
                )
                sessions_deleted = int(cursor.rowcount)

        detail = {
            "owner_id": owner["id"],
            "tables": len(table_reports),
            "rows_total": sum(item["rows_after"] for item in table_reports),
            "settings_moved": moved_settings,
            "guests_disabled": disabled,
            "guest_sessions_deleted": sessions_deleted,
        }
        con.execute(
            "INSERT INTO schema_migrations (name, applied_at, detail) VALUES (?, ?, ?)",
            (
                MIGRATION_NAME,
                datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S.%f"),
                json.dumps(detail, ensure_ascii=False),
            ),
        )

        fk_after = _fk_violation_counts(con)
        new_fk_violations = fk_after - fk_before
        if new_fk_violations:
            raise MigrationFailure(
                f"外键检查发现迁移新增的不一致：{dict(new_fk_violations)}"
            )
        quick_after = _quick_check(con)
        if quick_after.lower() != "ok":
            raise MigrationFailure(f"迁移后 quick_check 未通过：{quick_after}")
        con.execute("COMMIT")
    except Exception:
        try:
            con.execute("ROLLBACK")
        except Exception:  # noqa: BLE001 - 可能事务已结束
            pass
        raise

    return {
        "migration": MIGRATION_NAME,
        "mode": "apply",
        "db": db_path,
        "already_applied": False,
        "owner": {**owner, "role": "owner"},
        "quick_check_before": quick_before,
        "quick_check_after": quick_after,
        "foreign_key_violations_before": sum(fk_before.values()),
        "foreign_key_violations_after": sum(fk_after.values()),
        "new_foreign_key_violations": dict(new_fk_violations),
        "tables": table_reports,
        "rows_total": sum(item["rows_after"] for item in table_reports),
        "app_settings": {"moved_keys": moved_settings},
        "auth": {
            "guests_disabled": disabled,
            "guest_sessions_deleted": sessions_deleted,
        },
        "schema_migration_recorded": MIGRATION_NAME,
    }


def migrate(
    db_path: str | Path,
    *,
    apply: bool,
    simulate_failure_after: int | None = None,
) -> dict[str, Any]:
    """对给定 SQLite 数据库执行（或演练）批 1 隔离迁移。"""
    path = Path(db_path)
    if not path.is_file():
        raise MigrationFailure(f"数据库文件不存在：{path}")
    resolved = str(path.resolve())
    tables, user_settings_table, schema_migrations_table = _target_metadata_tables()

    if apply:
        con = sqlite3.connect(resolved, isolation_level=None)
        try:
            con.execute("PRAGMA foreign_keys = OFF")
            con.execute("PRAGMA legacy_alter_table = ON")
            if _already_applied(con):
                return {
                    "migration": MIGRATION_NAME,
                    "mode": "apply",
                    "db": resolved,
                    "already_applied": True,
                    "quick_check": _quick_check(con),
                }
            owner, rows = _resolve_owner(con)
            snapshot = _load_personals(con, tables)
            moves = _plan_moves(con)
            return _apply_migration(
                con,
                resolved,
                tables,
                user_settings_table,
                schema_migrations_table,
                owner,
                snapshot,
                moves,
                simulate_failure_after,
            )
        finally:
            try:
                con.execute("PRAGMA legacy_alter_table = OFF")
                con.execute("PRAGMA foreign_keys = ON")
            except Exception:  # noqa: BLE001
                pass
            con.close()

    con = sqlite3.connect(f"file:{quote(resolved)}?mode=ro", uri=True)
    try:
        if _already_applied(con):
            return {
                "migration": MIGRATION_NAME,
                "mode": "dry-run",
                "db": resolved,
                "already_applied": True,
                "quick_check": _quick_check(con),
            }
        owner, _rows = _resolve_owner(con)
        snapshot = _load_personals(con, tables)
        moves = _plan_moves(con)
        return _report_dry_run(con, resolved, tables, owner, snapshot, moves)
    finally:
        con.close()


def _default_db_path() -> str:
    from stock_agent.config import get_settings

    url = get_settings().database_url
    if not url.startswith("sqlite:///"):
        raise MigrationFailure("只支持 SQLite 数据库；请用 --db 指定 sqlite 文件")
    raw = url.split("?", 1)[0].removeprefix("sqlite:///")
    if not raw or raw == ":memory:":
        raise MigrationFailure("无法从 DATABASE_URL 解析数据库文件；请用 --db 指定")
    return raw


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="账户与角色隔离（批 1）数据库迁移：可重跑、单事务回滚"
    )
    parser.add_argument("--db", default=None, help="SQLite 数据库文件路径；默认取 DATABASE_URL")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="只读检查将要做的事，不写库")
    mode.add_argument("--apply", action="store_true", help="执行迁移（单事务，失败整体回滚）")
    parser.add_argument(
        "--simulate-failure-after",
        type=int,
        default=None,
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)
    try:
        db_path = args.db or _default_db_path()
        report = migrate(
            db_path,
            apply=bool(args.apply),
            simulate_failure_after=args.simulate_failure_after,
        )
    except Exception as exc:  # noqa: BLE001 - 命令行要把失败原因与退出码讲清楚
        print(
            json.dumps(
                {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1
    print(json.dumps({"ok": True, **report}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
