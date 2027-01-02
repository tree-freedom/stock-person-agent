"""账户与角色隔离（批 1）回归测试：表清单、作用域隔离、迁移脚本。

覆盖点：
- 46 张历史个人表 + user_settings + REIT 估值两张新表都继承 UserOwned，
  SQLite 里都带 user_id NOT NULL 外键与索引，唯一约束/唯一索引都包含 user_id；
  ResearchCancel 主键是 (user_id, security_id)；
- 生产模式（无测试默认作用域）下，裸会话碰个人表直接 MissingUserScope（fail-closed）；
- 两个账号的数据互相看不到、写不进去，同一只股票可各有一份自选/研究状态/取消请求；
- 个人 app_settings 键（权限与 digest）按账号隔离；记忆文档一人一份互不覆盖；
- 个人后台任务（进度、mark_interrupted）显式绑定主人作用域；
- 启动初始化 bootstrap_user 不再改已有账号的角色/停用状态/密码；
- 迁移脚本：--dry-run 只读、单事务 --apply、逐表行数/摘要一致、可重跑、
  中途失败整体回滚，主人改 owner、旧 guest 停用并清会话、个人键迁到 user_settings。
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, select, update
from sqlalchemy.orm import sessionmaker

from stock_agent import (
    assistant,
    assistant_permissions,
    auth,
    database,
    memory_document,
    progress,
    valuation,
    valuation_daily,
)
from stock_agent.config import get_settings
from stock_agent.database import (
    AppSetting,
    AssistantConversation,
    AssistantMessage,
    AuthUser,
    Base,
    CrossUserWrite,
    MissingUserScope,
    ResearchCancel,
    ResearchStatus,
    Security,
    Watchlist,
    bind_owner_scope,
    bind_user_scope,
    get_db,
    owner_session,
    personal_table_names,
    session_user_id,
    user_scoped_session,
)
from stock_agent.migrate_accounts_batch1 import (
    MIGRATION_NAME,
    MigrationFailure,
    migrate,
)

# 生产 7fbd663 里的 46 张个人表（含 assistant_conversations 等子表）
LEGACY_PERSONAL_TABLES = {
    "activity_feedback",
    "agent_blockers",
    "agent_plans",
    "agent_task_triggers",
    "agent_tasks",
    "alert_acks",
    "alerts",
    "analyses",
    "assistant_conversations",
    "assistant_messages",
    "candidate_briefs",
    "checkpoint_judgments",
    "checkpoints",
    "claims",
    "criteria",
    "evidence",
    "feature_evidence",
    "framework_candidates",
    "framework_events",
    "framework_suggestion_dismissals",
    "framework_versions",
    "industry_plans",
    "judgment_snapshots",
    "memory_documents",
    "memory_revisions",
    "position_snapshots",
    "preference_notes",
    "price_triggers",
    "profile_snapshots",
    "ranking_replay",
    "research_cancel",
    "research_status",
    "screen_presets",
    "sentinel_candidates",
    "sentinel_echo",
    "sentinel_feedback",
    "sim_accounts",
    "sim_orders",
    "style_profiles",
    "today_items",
    "todo_feedback",
    "trades",
    "training_rules",
    "trigger_event_acks",
    "trigger_events",
    "watchlist",
}
# 后来新增的个人表也必须走同一套账号隔离：REIT 估值方案与计算快照（批 2）、
# 研究工作台 5 张表（研究项目 / 步骤 / 资料 / 笔记 / 要盯的事，批 1）、
# 资料收集进度表（批 2）
LATER_PERSONAL_TABLES = {
    "reit_valuation_profiles",
    "reit_valuation_runs",
    "research_projects",
    "research_steps",
    "research_materials",
    "research_notes",
    "research_watch_items",
    "research_collect_status",
    # 每日规则筛（L1，0 模型）命中结果：与红利每日筛选共用一张表
    "daily_screen_hits",
    # 机会邮件第 3 批：用量账本 / 已发送条目（30 天去重）/ 每小时检查与降级留痕
    "range_usage",
    "opportunity_mail_items",
    "opportunity_mail_runs",
    # 机会邮件第 4 批：模型结果缓存（输入 / 模型 / prompt 版本不变时复用，按账号隔离）
    "opportunity_model_cache",
    # 每天 08:00/17:00 机会邮件：关注股票更新事件与首次基线（7 天冷却 / 规则 30 天去重）
    "opportunity_watch_events",
}
EXPECTED_PERSONAL_TABLES = (
    LEGACY_PERSONAL_TABLES | LATER_PERSONAL_TABLES | {"user_settings"}
)
MIGRATION_TABLES = EXPECTED_PERSONAL_TABLES - {"user_settings"}


@pytest.fixture()
def temp_factory(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'isolation.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(database, "SessionLocal", factory)
    yield factory
    engine.dispose()


def _seed_users_and_security(factory: sessionmaker) -> tuple[int, int, int]:
    with factory() as session:
        session.add_all(
            [
                AuthUser(
                    id=1,
                    username="owner",
                    password_hash="hash-owner",
                    role="owner",
                    display_name="主人",
                    disabled=False,
                ),
                AuthUser(
                    id=2,
                    username="alice",
                    password_hash="hash-alice",
                    role="user",
                    display_name="Alice",
                    disabled=False,
                ),
                Security(
                    id=1,
                    market="A",
                    code="600519",
                    symbol="600519.SH",
                    name="贵州茅台",
                    industry="白酒",
                    sector_template="general",
                ),
                Security(
                    id=2,
                    market="A",
                    code="000001",
                    symbol="000001.SZ",
                    name="平安银行",
                    industry="银行",
                    sector_template="general",
                ),
            ]
        )
        session.commit()
    return 1, 2, 1


# ---------------------------------------------------------------- 表清单与约束


def test_personal_table_inventory_is_exact_and_user_owned():
    assert personal_table_names() == frozenset(EXPECTED_PERSONAL_TABLES)
    for name in sorted(EXPECTED_PERSONAL_TABLES):
        table = Base.metadata.tables[name]
        assert "user_id" in table.columns, name
        column = table.columns["user_id"]
        assert column.nullable is False, name
        targets = {fk.target_fullname for fk in column.foreign_keys}
        assert "auth_users.id" in targets, name
        assert not any(col.unique for col in table.columns), name
        for constraint in table.constraints:
            columns = [col.name for col in getattr(constraint, "columns", [])]
            if constraint.__class__.__name__ == "UniqueConstraint":
                assert "user_id" in columns, (name, columns)
        for index in table.indexes:
            if index.unique:
                assert "user_id" in {col.name for col in index.columns}, (name, index.name)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    assert {"user_settings", "schema_migrations"} <= tables
    assert "user_id" not in {c["name"] for c in inspector.get_columns("app_settings")}
    for name in sorted(EXPECTED_PERSONAL_TABLES):
        columns = {column["name"]: column for column in inspector.get_columns(name)}
        assert columns["user_id"]["nullable"] is False, name
        foreign_keys = inspector.get_foreign_keys(name)
        assert any(
            fk["constrained_columns"] == ["user_id"]
            and fk["referred_table"] == "auth_users"
            and fk["referred_columns"] == ["id"]
            for fk in foreign_keys
        ), name
        indexes = inspector.get_indexes(name)
        assert any(index["column_names"] == ["user_id"] for index in indexes), name
        for index in indexes:
            if index.get("unique"):
                assert "user_id" in index["column_names"], (name, index)
        for unique in inspector.get_unique_constraints(name):
            assert "user_id" in unique["column_names"], (name, unique)
    research_cancel_pk = inspector.get_pk_constraint("research_cancel")[
        "constrained_columns"
    ]
    assert research_cancel_pk == ["user_id", "security_id"]
    memory_doc_uniques = inspector.get_unique_constraints("memory_documents")
    assert any(unique["column_names"] == ["user_id"] for unique in memory_doc_uniques)


# ---------------------------------------------------------------- 作用域隔离


def test_missing_scope_fails_closed_only_for_personal_tables(temp_factory, monkeypatch):
    monkeypatch.setattr(database, "_test_default_user_id", None)
    _seed_users_and_security(temp_factory)
    with temp_factory() as session:
        assert session.scalar(select(Security.id)) == 1
        with pytest.raises(MissingUserScope):
            session.scalars(select(Watchlist)).all()
        session.add(Watchlist(security_id=1, thesis_note="越权", active=True))
        with pytest.raises(MissingUserScope):
            session.commit()
        session.rollback()
        session.add(Watchlist(security_id=1, thesis_note="越权", active=True))
        with pytest.raises(MissingUserScope):
            session.flush()
        session.rollback()


def test_two_users_are_isolated_but_share_global_securities(temp_factory, monkeypatch):
    monkeypatch.setattr(database, "_test_default_user_id", None)
    owner_id, alice_id, security_id = _seed_users_and_security(temp_factory)

    with user_scoped_session(owner_id) as session:
        session.add(Watchlist(security_id=security_id, thesis_note="主人的笔记", active=True))
        session.add(ResearchStatus(security_id=security_id, status="running", stage="准备"))
        session.add(ResearchCancel(security_id=security_id))
        session.commit()
        owner_watchlist_id = session.scalars(select(Watchlist.id)).one()

    with user_scoped_session(alice_id) as session:
        assert session.scalars(select(Watchlist)).all() == []
        assert session.scalars(select(ResearchStatus)).all() == []
        assert session.scalars(select(ResearchCancel)).all() == []
        assert session.get(Watchlist, owner_watchlist_id) is None
        assert session.get(Security, security_id) is not None
        assert progress.read_status(session, security_id)["status"] == "idle"
        session.add(Watchlist(security_id=security_id, thesis_note="Alice 的笔记", active=True))
        session.add(ResearchStatus(security_id=security_id, status="running", stage="准备"))
        session.add(ResearchCancel(security_id=security_id))
        session.commit()

    with user_scoped_session(owner_id) as session:
        rows = session.scalars(select(Watchlist)).all()
        assert [row.thesis_note for row in rows] == ["主人的笔记"]
        assert progress.read_status(session, security_id)["status"] == "cancelling"
        session.add(
            Watchlist(security_id=2, thesis_note="写入别人", active=True, user_id=alice_id)
        )
        with pytest.raises(CrossUserWrite):
            session.commit()
        session.rollback()
        row = session.scalars(select(Watchlist)).one()
        row.user_id = alice_id
        with pytest.raises(CrossUserWrite):
            session.commit()
        session.rollback()

    with user_scoped_session(alice_id) as session:
        session.execute(update(Watchlist).values(thesis_note="批量改"))
        session.commit()
    with user_scoped_session(owner_id) as session:
        assert session.scalars(select(Watchlist.thesis_note)).one() == "主人的笔记"


def test_memory_document_per_user_and_unique(temp_factory, monkeypatch):
    monkeypatch.setattr(database, "_test_default_user_id", None)
    owner_id, alice_id, _ = _seed_users_and_security(temp_factory)
    with user_scoped_session(owner_id) as session:
        saved = memory_document.save_document(session, "主人的记忆", summary="初始化")
        assert saved["content"] == "主人的记忆"
    with user_scoped_session(alice_id) as session:
        saved = memory_document.save_document(session, "Alice 的记忆", summary="初始化")
        assert saved["content"] == "Alice 的记忆"
    with user_scoped_session(owner_id) as session:
        assert memory_document.get_document(session)["content"] == "主人的记忆"
        assert session.scalars(select(database.MemoryDocument)).one().content == "主人的记忆"
    with user_scoped_session(alice_id) as session:
        assert memory_document.get_document(session)["content"] == "Alice 的记忆"
        rows = session.scalars(select(database.MemoryDocument)).all()
        assert len(rows) == 1


def test_assistant_permissions_and_conversations_are_per_user(temp_factory, monkeypatch):
    monkeypatch.setattr(database, "_test_default_user_id", None)
    owner_id, alice_id, _ = _seed_users_and_security(temp_factory)
    with user_scoped_session(owner_id) as session:
        assistant_permissions.grant(session, "add_watchlist")
        conversation = AssistantConversation(title="主人的对话")
        session.add(conversation)
        session.flush()
        conversation_id = conversation.id
        session.add(
            AssistantMessage(conversation_id=conversation_id, role="user", content="问主人")
        )
        session.commit()
    with user_scoped_session(alice_id) as session:
        assert assistant_permissions.has_permission(session, "add_watchlist") is False
        assert assistant_permissions.list_granted(session) == []
        assert assistant.list_conversations(session) == []
        with pytest.raises(assistant.AssistantNotFound):
            assistant.conversation_detail(session, conversation_id)
    with user_scoped_session(owner_id) as session:
        assert assistant_permissions.has_permission(session, "add_watchlist") is True
        assert [row["id"] for row in assistant.list_conversations(session)] == [conversation_id]
        detail = assistant.conversation_detail(session, conversation_id)
        assert detail["messages"][0]["content"] == "问主人"


def test_user_settings_and_app_settings_are_separate(temp_factory, monkeypatch):
    monkeypatch.setattr(database, "_test_default_user_id", None)
    owner_id, alice_id, _ = _seed_users_and_security(temp_factory)
    with user_scoped_session(owner_id) as session:
        database.set_user_setting(session, "research_model", "owner-model")
        session.commit()
    with user_scoped_session(alice_id) as session:
        assert database.get_user_setting(session, "research_model") is None
        database.set_user_setting(session, "research_model", "alice-model")
        session.commit()
    with user_scoped_session(owner_id) as session:
        row = database.get_user_setting(session, "research_model")
        assert row is not None and row.value == "owner-model"
        assert session.scalars(select(AppSetting)).all() == []
    with user_scoped_session(alice_id) as session:
        row = database.get_user_setting(session, "research_model")
        assert row is not None and row.value == "alice-model"


def test_owner_scope_binds_actual_owner_role(temp_factory, monkeypatch):
    monkeypatch.setattr(database, "_test_default_user_id", None)
    with temp_factory() as session:
        session.add_all(
            [
                AuthUser(
                    id=1,
                    username="normal",
                    password_hash="x",
                    role="user",
                    display_name="普通",
                    disabled=False,
                ),
                AuthUser(
                    id=5,
                    username="boss",
                    password_hash="x",
                    role="owner",
                    display_name="主人",
                    disabled=False,
                ),
            ]
        )
        session.commit()
    with owner_session() as session:
        assert session_user_id(session) == 5
    session = temp_factory()
    bind_owner_scope(session)
    assert session_user_id(session) == 5
    session.close()
    other = temp_factory()
    bind_user_scope(other, 1)
    bind_owner_scope(other)
    assert session_user_id(other) == 1
    other.close()


def test_background_progress_writes_owner_scope_only(temp_factory, monkeypatch):
    monkeypatch.setattr(database, "_test_default_user_id", None)
    monkeypatch.setattr(progress, "SessionLocal", temp_factory)
    owner_id, alice_id, security_id = _seed_users_and_security(temp_factory)
    tracker = progress.ResearchProgress(security_id)
    tracker.start()
    with user_scoped_session(owner_id) as session:
        assert progress.read_status(session, security_id)["status"] == "running"
    with user_scoped_session(alice_id) as session:
        assert progress.read_status(session, security_id)["status"] == "idle"

    alice_progress = progress.ResearchProgress(security_id, user_id=alice_id)
    alice_progress.start()
    with user_scoped_session(alice_id) as session:
        assert progress.read_status(session, security_id)["status"] == "running"
    # 启动清理只收主人作用域（批 1 个人后台任务只跑主人）
    assert progress.mark_interrupted() == 1
    with user_scoped_session(owner_id) as session:
        assert progress.read_status(session, security_id)["status"] == "interrupted"
    with user_scoped_session(alice_id) as session:
        assert progress.read_status(session, security_id)["status"] == "running"


def test_get_db_binds_logged_in_user_and_local_owner(temp_factory, monkeypatch):
    monkeypatch.setattr(database, "_test_default_user_id", None)
    _seed_users_and_security(temp_factory)
    ctx = auth.AuthContext(id=2, username="alice", display_name="Alice", role="user")
    monkeypatch.setattr(auth, "auth_enabled", lambda: True)
    monkeypatch.setattr(auth, "current_user", lambda: ctx)
    generator = get_db()
    session = next(generator)
    try:
        assert session_user_id(session) == 2
    finally:
        generator.close()

    monkeypatch.setattr(auth, "auth_enabled", lambda: False)
    generator = get_db()
    session = next(generator)
    try:
        assert session_user_id(session) == 1
    finally:
        generator.close()


# ---------------------------------------------------------------- 启动初始化与角色


def test_bootstrap_user_does_not_overwrite_existing_owner(temp_factory):
    with temp_factory() as session:
        session.add(
            AuthUser(
                id=1,
                username="owner",
                password_hash=auth.hash_password("keep-pass-123"),
                role="owner",
                display_name="原主人名",
                disabled=False,
            )
        )
        session.commit()
    settings = replace(
        get_settings(),
        auth_enabled=True,
        auth_username="owner",
        auth_password="other-pass-456",
    )
    auth.bootstrap_user(settings)
    with temp_factory() as session:
        row = session.get(AuthUser, 1)
        assert row is not None
        assert row.role == "owner"
        assert row.disabled is False
        assert row.display_name == "原主人名"
        assert auth.verify_password("keep-pass-123", row.password_hash) is True
        assert auth.verify_password("other-pass-456", row.password_hash) is False
    assert auth.authenticate_user("owner", "keep-pass-123") is not None


def test_bootstrap_user_does_not_reenable_disabled_account(temp_factory):
    with temp_factory() as session:
        session.add(
            AuthUser(
                id=1,
                username="owner",
                password_hash=auth.hash_password("keep-pass-123"),
                role="owner",
                display_name="主人",
                disabled=True,
            )
        )
        session.commit()
    settings = replace(
        get_settings(),
        auth_enabled=True,
        auth_username="owner",
        auth_password="keep-pass-123",
    )
    auth.bootstrap_user(settings)
    with temp_factory() as session:
        row = session.get(AuthUser, 1)
        assert row is not None and row.disabled is True and row.role == "owner"
    assert auth.authenticate_user("owner", "keep-pass-123") is None


def test_bootstrap_user_creates_first_owner_with_owner_role(temp_factory):
    settings = replace(
        get_settings(),
        auth_enabled=True,
        auth_username="boss",
        auth_password="boss-pass-123",
    )
    auth.bootstrap_user(settings)
    with temp_factory() as session:
        row = session.scalar(select(AuthUser).where(AuthUser.username == "boss"))
        assert row is not None
        assert row.role == "owner"
        assert row.disabled is False


# ---------------------------------------------------------------- 迁移脚本


LEGACY_SCHEMA = """
CREATE TABLE auth_users (
    id INTEGER NOT NULL PRIMARY KEY,
    username VARCHAR(64) NOT NULL,
    password_hash VARCHAR(256) NOT NULL,
    role VARCHAR(16) NOT NULL,
    display_name VARCHAR(64) NOT NULL,
    disabled BOOLEAN NOT NULL,
    created_at DATETIME NOT NULL,
    last_login_at DATETIME
);
CREATE TABLE auth_sessions (
    token_hash VARCHAR(64) NOT NULL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at DATETIME NOT NULL,
    expires_at DATETIME NOT NULL
);
CREATE TABLE app_settings (
    key VARCHAR(64) NOT NULL PRIMARY KEY,
    value VARCHAR(200) NOT NULL,
    updated_at DATETIME NOT NULL
);
CREATE TABLE securities (
    id INTEGER NOT NULL PRIMARY KEY,
    market VARCHAR(8) NOT NULL,
    code VARCHAR(16) NOT NULL,
    symbol VARCHAR(24) NOT NULL,
    name VARCHAR(128) NOT NULL,
    industry VARCHAR(128) NOT NULL,
    sector_template VARCHAR(32) NOT NULL,
    created_at DATETIME NOT NULL
);
CREATE TABLE watchlist (
    id INTEGER NOT NULL PRIMARY KEY,
    security_id INTEGER NOT NULL UNIQUE,
    thesis_note TEXT NOT NULL,
    active BOOLEAN NOT NULL,
    added_at DATETIME NOT NULL,
    last_checked_at DATETIME,
    FOREIGN KEY(security_id) REFERENCES securities (id)
);
CREATE TABLE research_cancel (
    security_id INTEGER NOT NULL PRIMARY KEY,
    requested_at DATETIME NOT NULL,
    FOREIGN KEY(security_id) REFERENCES securities (id)
);
CREATE TABLE research_status (
    id INTEGER NOT NULL PRIMARY KEY,
    security_id INTEGER NOT NULL UNIQUE,
    status VARCHAR(16) NOT NULL,
    step INTEGER NOT NULL,
    total INTEGER NOT NULL,
    stage VARCHAR(64) NOT NULL,
    detail TEXT NOT NULL,
    started_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    FOREIGN KEY(security_id) REFERENCES securities (id)
);
CREATE TABLE assistant_conversations (
    id INTEGER NOT NULL PRIMARY KEY,
    title VARCHAR(120) NOT NULL,
    security_id INTEGER,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    user_id INTEGER
);
CREATE TABLE memory_documents (
    id INTEGER NOT NULL PRIMARY KEY,
    content TEXT NOT NULL,
    updated_at DATETIME NOT NULL
);
CREATE TABLE today_items (
    id INTEGER NOT NULL PRIMARY KEY,
    date VARCHAR(10) NOT NULL,
    fingerprint VARCHAR(80) NOT NULL,
    kind VARCHAR(16) NOT NULL,
    security_id INTEGER,
    ref_type VARCHAR(24) NOT NULL,
    ref_id INTEGER,
    title VARCHAR(300) NOT NULL,
    why TEXT NOT NULL,
    priority INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    status VARCHAR(16) NOT NULL,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    handled_at DATETIME,
    CONSTRAINT uq_today_item_date_fp UNIQUE (date, fingerprint)
);
"""


def _build_legacy_db(path: Path) -> None:
    con = sqlite3.connect(path)
    try:
        con.executescript(LEGACY_SCHEMA)
        now = "2026-12-27 00:00:00.000000"
        con.execute(
            "INSERT INTO securities VALUES "
            "(1,'A','600519','600519.SH','贵州茅台','白酒','general',?)",
            (now,),
        )
        con.executemany(
            "INSERT INTO auth_users VALUES (?,?,?,?,?,?,?,NULL)",
            [
                (1, "owner", "hash-owner", "user", "主人", 0, now),
                (2, "guest-aaa", "x", "guest", "访客A", 0, now),
                (3, "guest-bbb", "x", "guest", "访客B", 0, now),
                (4, "alice", "hash-alice", "user", "Alice", 0, now),
            ],
        )
        con.executemany(
            "INSERT INTO auth_sessions VALUES (?,?,?,?)",
            [
                ("owner-token", 1, now, now),
                ("guest-1-token", 2, now, now),
                ("guest-2-token", 3, now, now),
                ("alice-token", 4, now, now),
            ],
        )
        con.executemany(
            "INSERT INTO app_settings VALUES (?,?,?)",
            [
                ("assistant_perm:add_watchlist", "2026-12-01T00:00:00+00:00", now),
                ("memory_facts_digest", "digest-memory", now),
                ("agent_plan_digest", "digest-plan", now),
                ("today_feed_digest", "digest-today", now),
                ("research_model", "ark-code-latest", now),
                ("agent_kernel_state", "{}", now),
            ],
        )
        con.execute("INSERT INTO watchlist VALUES (1,1,'旧笔记',1,?,NULL)", (now,))
        con.execute("INSERT INTO research_cancel VALUES (1,?)", (now,))
        con.execute(
            "INSERT INTO research_status VALUES (1,1,'running',0,6,'准备','',?,?)",
            (now, now),
        )
        con.execute(
            "INSERT INTO assistant_conversations VALUES (1,'旧对话',1,?,?,NULL)",
            (now, now),
        )
        con.execute("INSERT INTO memory_documents VALUES (1,'旧记忆',?)", (now,))
        con.execute(
            "INSERT INTO today_items VALUES "
            "(1,'2026-12-27','fp-1','signal',1,'security',1,'旧推荐','理由',1,'{}',"
            "'open',?,?,NULL)",
            (now, now),
        )
        con.commit()
    finally:
        con.close()


def test_migration_dry_run_is_read_only_and_reports_plan(tmp_path):
    db_path = tmp_path / "legacy.db"
    _build_legacy_db(db_path)
    before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    report = migrate(db_path, apply=False)
    after = hashlib.sha256(db_path.read_bytes()).hexdigest()
    assert before == after
    assert report["already_applied"] is False
    assert report["owner"]["id"] == 1 and report["owner"]["role"] == "user"
    assert len(report["tables"]) == len(MIGRATION_TABLES)
    actions = {item["name"]: item["action"] for item in report["tables"]}
    assert actions["watchlist"] == "rebuild"
    assert actions["trades"] == "create"
    assert report["app_settings"]["keys_to_move"] == [
        "agent_plan_digest",
        "assistant_perm:add_watchlist",
        "memory_facts_digest",
        "today_feed_digest",
    ]
    assert report["auth"]["guests_to_disable"] == 2
    assert report["auth"]["guest_sessions_to_delete"] == 2
    assert report["quick_check_before"] == "ok"


def test_migration_rolls_back_whole_transaction_on_midway_failure(tmp_path):
    db_path = tmp_path / "rollback.db"
    _build_legacy_db(db_path)
    with pytest.raises(MigrationFailure, match="模拟中途失败"):
        migrate(db_path, apply=True, simulate_failure_after=2)
    con = sqlite3.connect(db_path)
    try:
        assert "user_id" not in [row[1] for row in con.execute("PRAGMA table_info(watchlist)")]
        tables = {
            row[0]
            for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "user_settings" not in tables
        assert "schema_migrations" not in tables
        assert con.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM research_cancel").fetchone()[0] == 1
        assert con.execute("SELECT role FROM auth_users WHERE id=1").fetchone()[0] == "user"
        assert con.execute("SELECT disabled FROM auth_users WHERE id=2").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM auth_sessions").fetchone()[0] == 4
        assert con.execute("SELECT COUNT(*) FROM app_settings").fetchone()[0] == 6
    finally:
        con.close()


def test_migration_apply_is_complete_and_idempotent(tmp_path):
    db_path = tmp_path / "apply.db"
    _build_legacy_db(db_path)
    report = migrate(db_path, apply=True)
    assert report["already_applied"] is False
    assert report["quick_check_before"] == "ok"
    assert report["quick_check_after"] == "ok"
    assert report["new_foreign_key_violations"] == {}
    assert len(report["tables"]) == len(MIGRATION_TABLES)
    for item in report["tables"]:
        assert item["rows_before"] == item["rows_after"], item["name"]
        assert item["digest_match"] is True, item["name"]
    assert report["app_settings"]["moved_keys"] == [
        "agent_plan_digest",
        "assistant_perm:add_watchlist",
        "memory_facts_digest",
        "today_feed_digest",
    ]
    assert report["auth"] == {"guests_disabled": 2, "guest_sessions_deleted": 2}

    con = sqlite3.connect(db_path)
    try:
        for name in sorted(MIGRATION_TABLES):
            columns = {row[1]: row for row in con.execute(f'PRAGMA table_info("{name}")')}
            assert "user_id" in columns, name
            assert columns["user_id"][3] == 1, name
            assert (
                con.execute(
                    f'SELECT COUNT(*) FROM "{name}" WHERE user_id IS NULL OR user_id != 1'
                ).fetchone()[0]
                == 0
            ), name
        assert con.execute("SELECT thesis_note, user_id FROM watchlist").fetchall() == [
            ("旧笔记", 1)
        ]
        assert con.execute("SELECT content FROM memory_documents").fetchall() == [("旧记忆",)]
        assert con.execute("SELECT title, user_id FROM assistant_conversations").fetchall() == [
            ("旧对话", 1)
        ]
        assert con.execute("SELECT user_id, security_id FROM research_cancel").fetchall() == [
            (1, 1)
        ]
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                "INSERT INTO watchlist (security_id, thesis_note, active, added_at, user_id) "
                "VALUES (1,'重复',1,'2026-12-27',1)"
            )
        con.rollback()
        con.execute(
            "INSERT INTO watchlist (security_id, thesis_note, active, added_at, user_id) "
            "VALUES (1,'Alice 笔记',1,'2026-12-27',4)"
        )
        con.rollback()
        pk = [
            row[1]
            for row in sorted(
                con.execute('PRAGMA table_info("research_cancel")').fetchall(),
                key=lambda row: row[5],
            )
            if row[5]
        ]
        assert pk == ["user_id", "security_id"]
        assert con.execute(
            "SELECT key, value FROM user_settings ORDER BY key"
        ).fetchall() == [
            ("agent_plan_digest", "digest-plan"),
            ("assistant_perm:add_watchlist", "2026-12-01T00:00:00+00:00"),
            ("memory_facts_digest", "digest-memory"),
            ("today_feed_digest", "digest-today"),
        ]
        assert con.execute("SELECT key FROM app_settings ORDER BY key").fetchall() == [
            ("agent_kernel_state",),
            ("research_model",),
        ]
        assert con.execute(
            "SELECT id, role, disabled FROM auth_users ORDER BY id"
        ).fetchall() == [
            (1, "owner", 0),
            (2, "guest", 1),
            (3, "guest", 1),
            (4, "user", 0),
        ]
        assert con.execute(
            "SELECT token_hash FROM auth_sessions ORDER BY token_hash"
        ).fetchall() == [("alice-token",), ("owner-token",)]
        assert con.execute("SELECT name FROM schema_migrations").fetchall() == [
            (MIGRATION_NAME,)
        ]
        assert con.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    finally:
        con.close()

    after_first = hashlib.sha256(db_path.read_bytes()).hexdigest()
    second = migrate(db_path, apply=True)
    assert second["already_applied"] is True
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == after_first
    dry_again = migrate(db_path, apply=False)
    assert dry_again["already_applied"] is True


def test_valuation_daily_backfill_binds_owner_scope(temp_factory, monkeypatch):
    """个人 CLI 任务（--only-bought 读判断快照）在无默认作用域下按主人作用域跑。"""
    monkeypatch.setattr(database, "_test_default_user_id", None)
    _seed_users_and_security(temp_factory)
    monkeypatch.setattr(valuation_daily, "SessionLocal", temp_factory)
    monkeypatch.setattr(valuation_daily, "init_db", lambda: None)
    monkeypatch.setattr(valuation_daily, "universe_codes", lambda db: [])
    monkeypatch.setattr(valuation, "sync_hk_current", lambda db, ok: "")
    monkeypatch.setattr(valuation, "_recompute", lambda db, market: {})
    summary = valuation_daily.backfill(only_bought=True, replace=False)
    assert summary["codes"] == 0
    assert summary["written"] == 0
