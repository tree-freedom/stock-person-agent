"""研究工作台批 1 回归：5 张新表的增删改查、账号隔离与边界。

覆盖：
- 空态：新账号项目列表为空、空项目下步骤 / 资料 / 笔记 / 要盯的事都为空；
- 5 张表自动建好并继承 UserOwned（进个人表清单，由 ensure_schema 建表）；
- 同一只票重复进入只有一个项目（唯一约束 + 幂等 created=false），按 security_id /
  symbol / code 进入都认同一只票；
- 每个表增删改查；资料分类 / 证据标记 / 引用公告校验；要盯的事到期日校验与
  「转判断点」字段先留位；
- 笔记长度上限 20000 字，超限 422 拒绝且原内容不变；改动留历史版本；
- 跨账号按 id 读写一律 404（普通账号、测试账号、主人账号都看不到别人的项目、
  资料和笔记）；
- 删除项目时步骤、资料、笔记、要盯的事一起删掉，且不影响别的项目。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from stock_agent import auth, auth_routes, database, web
from stock_agent.database import (
    AuthUser,
    Document,
    Security,
    ensure_schema,
    personal_table_names,
)
from stock_agent.research import NOTE_MAX_CHARS

OWNER_PASSWORD = "owner-pass-123"
MEMBER_PASSWORD = "member-pass-123"
TESTER_PASSWORD = "tester-pass-123"
RESEARCH_TABLES = {
    "research_projects",
    "research_steps",
    "research_materials",
    "research_notes",
    "research_watch_items",
}


@pytest.fixture
def research_env(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'research.db'}",
        connect_args={"check_same_thread": False},
    )
    ensure_schema(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(database, "_test_default_user_id", None)
    monkeypatch.setattr(auth, "auth_enabled", lambda: True)
    auth_routes.reset_login_rate_limit()
    with factory() as db:
        db.add_all(
            [
                AuthUser(
                    id=1,
                    username="owner",
                    password_hash=auth.hash_password(OWNER_PASSWORD),
                    role="owner",
                    display_name="主人",
                    disabled=False,
                ),
                AuthUser(
                    id=2,
                    username="member",
                    password_hash=auth.hash_password(MEMBER_PASSWORD),
                    role="user",
                    display_name="普通同事",
                    disabled=False,
                ),
                AuthUser(
                    id=3,
                    username="qa",
                    password_hash=auth.hash_password(TESTER_PASSWORD),
                    role="test",
                    display_name="测试账号",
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
                Document(
                    id=1,
                    security_id=1,
                    doc_type="annual_report",
                    title="贵州茅台 2025 年年度报告",
                    published_at="2026-03-31",
                    source_name="东方财富",
                    source_url="https://example.com/600519-2025.pdf",
                ),
            ]
        )
        db.commit()
    yield SimpleNamespace(engine=engine, factory=factory)
    engine.dispose()


def _client() -> TestClient:
    return TestClient(web.app, base_url="http://127.0.0.1:8766")


def _login(client: TestClient, username: str, password: str) -> None:
    response = client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text


def _owner_client() -> TestClient:
    client = _client()
    _login(client, "owner", OWNER_PASSWORD)
    return client


def _member_client() -> TestClient:
    client = _client()
    _login(client, "member", MEMBER_PASSWORD)
    return client


def _tester_client() -> TestClient:
    client = _client()
    _login(client, "qa", TESTER_PASSWORD)
    return client


def _create_project(client: TestClient, security_id: int = 1, **extra) -> dict:
    response = client.post(
        "/api/research/projects", json={"security_id": security_id, **extra}
    )
    assert response.status_code == 201, response.text
    return response.json()


def _raw_count(env: SimpleNamespace, table: str, where: str = "", params=None) -> int:
    sql = f"SELECT COUNT(*) FROM {table}"
    if where:
        sql += f" WHERE {where}"
    with env.engine.connect() as connection:
        return int(connection.execute(text(sql), params or {}).scalar() or 0)


# ---------------------------------------------------------------- 空态与建表


def test_new_account_sees_empty_state_and_tables_are_created(research_env):
    assert RESEARCH_TABLES <= set(personal_table_names())
    with research_env.engine.connect() as connection:
        tables = {
            row[0]
            for row in connection.execute(
                text("SELECT name FROM sqlite_master WHERE type='table'")
            )
        }
    assert RESEARCH_TABLES <= tables

    client = _owner_client()
    listed = client.get("/api/research/projects")
    assert listed.status_code == 200
    assert listed.json() == {"items": [], "total": 0}

    project = _create_project(client)
    assert project["created"] is True
    assert project["status"] == "to_research"
    assert project["status_label"] == "待研究"
    assert project["security"]["code"] == "600519"
    assert project["security"]["name"] == "贵州茅台"
    assert project["last_researched_at"] is None
    assert project["next_review_date"] is None
    assert project["missing_note"] == ""
    assert project["counts"] == {
        "steps_total": 0,
        "steps_done": 0,
        "materials": 0,
        "watch_items": 0,
        "note_chars": 0,
    }

    project_id = project["id"]
    assert client.get(f"/api/research/projects/{project_id}/steps").json() == {
        "items": [],
        "total": 0,
    }
    assert client.get(f"/api/research/projects/{project_id}/materials").json() == {
        "items": [],
        "total": 0,
    }
    assert client.get(f"/api/research/projects/{project_id}/watch-items").json() == {
        "items": [],
        "total": 0,
    }
    note = client.get(f"/api/research/projects/{project_id}/note").json()
    assert note["exists"] is False
    assert note["content"] == ""
    assert note["chars"] == 0
    assert note["max_chars"] == NOTE_MAX_CHARS
    assert note["history_count"] == 0


def test_unauthenticated_requests_are_rejected(research_env):
    client = _client()
    assert client.get("/api/research/projects").status_code == 401


# ---------------------------------------------------------------- 幂等与项目增删改查


def test_entering_same_security_twice_keeps_one_project(research_env):
    owner = _owner_client()
    first = _create_project(owner, security_id=1, next_review_date="2027-01-15")
    second = owner.post("/api/research/projects", json={"security_id": 1})
    assert second.status_code == 201, second.text
    second_body = second.json()
    assert second_body["created"] is False
    assert second_body["id"] == first["id"]
    # 重复进入不覆盖已有字段
    assert second_body["next_review_date"] == "2027-01-15"

    by_symbol = owner.post(
        "/api/research/projects", json={"symbol": "600519.SH"}
    ).json()
    assert by_symbol["created"] is False
    assert by_symbol["id"] == first["id"]

    by_code = owner.post(
        "/api/research/projects", json={"code": "600519", "market": "A"}
    ).json()
    assert by_code["created"] is False
    assert by_code["id"] == first["id"]

    assert owner.get("/api/research/projects").json()["total"] == 1
    assert _raw_count(
        research_env,
        "research_projects",
        "user_id = :uid AND security_id = 1",
        {"uid": 1},
    ) == 1

    # 另一个账号进入同一只票：各自一个项目，互不影响
    member = _member_client()
    member_project = _create_project(member, security_id=1)
    assert member_project["created"] is True
    assert member_project["id"] != first["id"]
    assert member.get("/api/research/projects").json()["total"] == 1
    assert owner.get("/api/research/projects").json()["total"] == 1


def test_enter_project_validation(research_env):
    client = _owner_client()
    assert (
        client.post("/api/research/projects", json={"security_id": 999}).status_code
        == 404
    )
    assert client.post("/api/research/projects", json={}).status_code == 404
    bad_status = client.post(
        "/api/research/projects", json={"security_id": 1, "status": "unknown"}
    )
    assert bad_status.status_code == 422
    bad_date = client.post(
        "/api/research/projects",
        json={"security_id": 1, "next_review_date": "2027/01/15"},
    )
    assert bad_date.status_code == 422
    assert client.get("/api/research/projects/999").status_code == 404


def test_project_update_and_status_fields(research_env):
    client = _owner_client()
    project = _create_project(client)
    project_id = project["id"]

    updated = client.put(
        f"/api/research/projects/{project_id}",
        json={
            "status": "collecting",
            "last_researched_at": "2026-12-31T10:00:00+08:00",
            "next_review_date": "2027-01-15",
            "missing_note": "车流量明细还没查到（【没核到】）",
        },
    )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["status"] == "collecting"
    assert body["status_label"] == "收集中"
    assert body["last_researched_at"] == "2026-12-31T02:00:00+00:00"
    assert body["next_review_date"] == "2027-01-15"
    assert body["missing_note"] == "车流量明细还没查到（【没核到】）"

    for status, label in (
        ("concluded", "已出结论"),
        ("recheck", "待复核"),
    ):
        response = client.put(
            f"/api/research/projects/{project_id}", json={"status": status}
        )
        assert response.status_code == 200
        assert response.json()["status_label"] == label

    cleared = client.put(
        f"/api/research/projects/{project_id}", json={"next_review_date": None}
    )
    assert cleared.status_code == 200
    assert cleared.json()["next_review_date"] is None

    assert (
        client.put(
            f"/api/research/projects/{project_id}", json={"status": "bad"}
        ).status_code
        == 422
    )
    assert (
        client.put(
            f"/api/research/projects/{project_id}",
            json={"next_review_date": "2027-13-40"},
        ).status_code
        == 422
    )


# ---------------------------------------------------------------- 步骤


def test_steps_crud_and_progress_counts(research_env):
    client = _owner_client()
    project_id = _create_project(client)["id"]

    first = client.post(
        f"/api/research/projects/{project_id}/steps",
        json={
            "question": "收费公路车流量是否恢复？",
            "material_hint": "2025 年年度报告 第三节",
            "source_hint": "交易所公告 / 年报原文",
            "pass_criteria": "能对上近三年车流量与通行费收入同向变化",
        },
    )
    assert first.status_code == 201, first.text
    first_body = first.json()
    assert first_body["position"] == 0
    assert first_body["done"] is False
    assert first_body["question"] == "收费公路车流量是否恢复？"
    assert first_body["material_hint"] == "2025 年年度报告 第三节"
    assert first_body["source_hint"] == "交易所公告 / 年报原文"
    assert first_body["pass_criteria"] == "能对上近三年车流量与通行费收入同向变化"

    second = client.post(
        f"/api/research/projects/{project_id}/steps",
        json={"question": "分派率与可分配金额是否匹配？", "position": 5},
    ).json()
    assert second["position"] == 5

    listed = client.get(f"/api/research/projects/{project_id}/steps").json()
    assert listed["total"] == 2
    assert [item["id"] for item in listed["items"]] == [first_body["id"], second["id"]]

    done = client.put(
        f"/api/research/steps/{first_body['id']}", json={"done": True}
    )
    assert done.status_code == 200
    assert done.json()["done"] is True
    assert done.json()["done_at"] is not None

    undone = client.put(
        f"/api/research/steps/{first_body['id']}", json={"done": False}
    ).json()
    assert undone["done"] is False
    assert undone["done_at"] is None

    renamed = client.put(
        f"/api/research/steps/{first_body['id']}",
        json={"question": "改过的问题", "material_hint": "改过的材料"},
    ).json()
    assert renamed["question"] == "改过的问题"
    assert renamed["material_hint"] == "改过的材料"

    project = client.get(f"/api/research/projects/{project_id}").json()
    assert project["counts"]["steps_total"] == 2
    assert project["counts"]["steps_done"] == 0

    assert client.get(f"/api/research/steps/{second['id']}").status_code == 200
    assert (
        client.post(
            f"/api/research/projects/{project_id}/steps", json={"question": "  "}
        ).status_code
        == 422
    )
    assert (
        client.put(
            f"/api/research/steps/{first_body['id']}", json={"question": ""}
        ).status_code
        == 422
    )
    assert client.delete(f"/api/research/steps/{second['id']}").status_code == 200
    assert client.get(f"/api/research/steps/{second['id']}").status_code == 404


# ---------------------------------------------------------------- 资料


def test_materials_crud_categories_evidence_and_document_reference(research_env):
    client = _owner_client()
    project_id = _create_project(client)["id"]

    announcement = client.post(
        f"/api/research/projects/{project_id}/materials",
        json={
            "category": "announcement",
            "title": "贵州茅台 2025 年年度报告",
            "source": "东方财富",
            "fetched_at": "2026-12-30T08:00:00+00:00",
            "url": "https://example.com/600519-2025.pdf",
            "document_id": 1,
            "sha256": "a" * 64,
            "evidence_level": "fact",
            "user_provided": False,
            "file_path": "data/research/1/1/600519-2025.pdf",
            "mime_type": "application/pdf",
            "size_bytes": 2048,
        },
    )
    assert announcement.status_code == 201, announcement.text
    body = announcement.json()
    assert body["category"] == "announcement"
    assert body["category_label"] == "公告"
    assert body["document_id"] == 1
    assert body["sha256"] == "a" * 64
    assert body["evidence_level"] == "fact"
    assert body["evidence_label"] == "事实"
    assert body["user_provided"] is False
    assert body["url"] == "https://example.com/600519-2025.pdf"
    assert body["fetched_at"].startswith("2026-12-30T08:00:00")
    assert body["size_bytes"] == 2048

    upload = client.post(
        f"/api/research/projects/{project_id}/materials",
        json={
            "category": "upload",
            "title": "自己整理的现金流假设",
            "source": "自己上传",
            "evidence_level": "estimate",
            "user_provided": True,
            "content": "# 现金流假设\n\n- 每年 1.08",
            "sha256": "b" * 64,
        },
    )
    assert upload.status_code == 201, upload.text
    upload_body = upload.json()
    assert upload_body["category_label"] == "自己上传"
    assert upload_body["evidence_label"] == "估算"
    assert upload_body["user_provided"] is True
    assert upload_body["content"].startswith("# 现金流假设")

    for category, label in (
        ("financial_report", "财报"),
        ("news", "新闻"),
        ("industry_peer", "行业同业"),
    ):
        created = client.post(
            f"/api/research/projects/{project_id}/materials",
            json={"category": category, "title": f"{label}资料"},
        )
        assert created.status_code == 201
        assert created.json()["category_label"] == label

    listed = client.get(f"/api/research/projects/{project_id}/materials").json()
    assert listed["total"] == 5
    assert all("content" not in item for item in listed["items"])
    assert all("has_content" in item for item in listed["items"])

    filtered = client.get(
        f"/api/research/projects/{project_id}/materials", params={"category": "upload"}
    ).json()
    assert filtered["total"] == 1
    assert filtered["items"][0]["id"] == upload_body["id"]

    detail = client.get(f"/api/research/materials/{upload_body['id']}").json()
    assert detail["content"] == "# 现金流假设\n\n- 每年 1.08"

    updated = client.put(
        f"/api/research/materials/{body['id']}",
        json={
            "evidence_level": "unverified",
            "document_id": None,
            "title": "年报（未核对原文）",
        },
    )
    assert updated.status_code == 200, updated.text
    updated_body = updated.json()
    assert updated_body["evidence_level"] == "unverified"
    assert updated_body["evidence_label"] == "没核到"
    assert updated_body["document_id"] is None
    assert updated_body["title"] == "年报（未核对原文）"

    assert (
        client.post(
            f"/api/research/projects/{project_id}/materials",
            json={"category": "unknown", "title": "x"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/research/projects/{project_id}/materials",
            json={"evidence_level": "guess", "title": "x"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/research/projects/{project_id}/materials",
            json={"title": "x", "document_id": 999},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/research/projects/{project_id}/materials",
            json={"title": "   "},
        ).status_code
        == 422
    )
    assert (
        client.get(
            f"/api/research/projects/{project_id}/materials",
            params={"category": "unknown"},
        ).status_code
        == 422
    )

    assert client.delete(f"/api/research/materials/{body['id']}").status_code == 200
    assert client.get(f"/api/research/materials/{body['id']}").status_code == 404


# ---------------------------------------------------------------- 笔记


def test_note_saves_history_and_rejects_over_limit(research_env):
    client = _owner_client()
    project_id = _create_project(client)["id"]

    first = client.put(
        f"/api/research/projects/{project_id}/note",
        json={"content": "第一版笔记", "summary": "初次记录"},
    )
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body["exists"] is True
    assert first_body["content"] == "第一版笔记"
    assert first_body["chars"] == 5
    assert first_body["history_count"] == 1
    assert first_body["changed"] is True

    same = client.put(
        f"/api/research/projects/{project_id}/note",
        json={"content": "第一版笔记"},
    ).json()
    assert same["changed"] is False
    assert same["history_count"] == 1

    second = client.put(
        f"/api/research/projects/{project_id}/note",
        json={"content": "第二版笔记\n新增一行", "summary": "补充假设", "source": "manual"},
    ).json()
    assert second["changed"] is True
    assert second["history_count"] == 2
    assert second["content"] == "第二版笔记\n新增一行"

    revisions = client.get(
        f"/api/research/projects/{project_id}/note/revisions"
    ).json()
    assert revisions["total"] == 2
    newest = revisions["items"][0]
    assert newest["version"] == 2
    assert "content" not in newest
    assert newest["summary"] == "补充假设"
    assert newest["chars"] == len("第二版笔记\n新增一行")
    with_content = client.get(
        f"/api/research/projects/{project_id}/note/revisions",
        params={"with_content": True},
    ).json()
    assert with_content["items"][0]["content"] == "第二版笔记\n新增一行"
    old = client.get(
        f"/api/research/projects/{project_id}/note/revisions/1"
    ).json()
    assert old["content"] == "第一版笔记"
    assert (
        client.get(
            f"/api/research/projects/{project_id}/note/revisions/99"
        ).status_code
        == 404
    )

    at_limit = client.put(
        f"/api/research/projects/{project_id}/note",
        json={"content": "字" * NOTE_MAX_CHARS},
    )
    assert at_limit.status_code == 200, at_limit.text
    assert at_limit.json()["chars"] == NOTE_MAX_CHARS

    over_limit = client.put(
        f"/api/research/projects/{project_id}/note",
        json={"content": "字" * (NOTE_MAX_CHARS + 1)},
    )
    assert over_limit.status_code == 422
    assert str(NOTE_MAX_CHARS) in over_limit.json()["detail"]
    kept = client.get(f"/api/research/projects/{project_id}/note").json()
    assert kept["chars"] == NOTE_MAX_CHARS
    assert kept["content"] == "字" * NOTE_MAX_CHARS

    deleted = client.delete(f"/api/research/projects/{project_id}/note")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True
    after = client.get(f"/api/research/projects/{project_id}/note").json()
    assert after["exists"] is False
    assert after["content"] == ""


def test_note_partial_update_keeps_content_and_explicit_empty_clears(research_env):
    client = _owner_client()
    project_id = _create_project(client)["id"]

    first = client.put(
        f"/api/research/projects/{project_id}/note",
        json={"content": "第一版正文"},
    )
    assert first.status_code == 200, first.text
    assert first.json()["changed"] is True
    assert first.json()["history_count"] == 1

    # 只传 summary（或 source）：正文保持不动，不产生空快照/新版本
    only_summary = client.put(
        f"/api/research/projects/{project_id}/note",
        json={"summary": "只补充说明"},
    )
    assert only_summary.status_code == 200, only_summary.text
    body = only_summary.json()
    assert body["content"] == "第一版正文"
    assert body["chars"] == 5
    assert body["changed"] is False
    assert body["history_count"] == 1

    only_source = client.put(
        f"/api/research/projects/{project_id}/note",
        json={"source": "assistant"},
    )
    assert only_source.status_code == 200, only_source.text
    assert only_source.json()["content"] == "第一版正文"
    assert only_source.json()["changed"] is False
    assert only_source.json()["history_count"] == 1

    # 显式传空串仍然算清空正文
    cleared = client.put(
        f"/api/research/projects/{project_id}/note",
        json={"content": ""},
    )
    assert cleared.status_code == 200, cleared.text
    cleared_body = cleared.json()
    assert cleared_body["content"] == ""
    assert cleared_body["chars"] == 0
    assert cleared_body["changed"] is True
    assert cleared_body["history_count"] == 2


def test_note_concurrent_first_save_recovers_from_integrity_error(
    research_env, monkeypatch
):
    from stock_agent import research

    client = _owner_client()
    project_id = _create_project(client)["id"]
    existing = client.put(
        f"/api/research/projects/{project_id}/note",
        json={"content": "先保存的正文"},
    )
    assert existing.status_code == 200
    assert existing.json()["history_count"] == 1

    # 模拟并发首次保存：第一次查笔记时另一笔事务还没提交（查不到），
    # 插入时撞上 (user_id, project_id) 唯一约束，应回滚重查再更新而不是 500。
    real_note_row = research._note_row
    calls = {"count": 0}

    def flaky_note_row(db, pid):
        calls["count"] += 1
        if calls["count"] == 1:
            return None
        return real_note_row(db, pid)

    monkeypatch.setattr(research, "_note_row", flaky_note_row)

    response = client.put(
        f"/api/research/projects/{project_id}/note",
        json={"content": "并发写入的正文"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["content"] == "并发写入的正文"
    assert body["changed"] is True
    assert body["history_count"] == 2
    assert calls["count"] >= 2

    revisions = client.get(
        f"/api/research/projects/{project_id}/note/revisions"
    ).json()
    assert revisions["total"] == 2
    assert revisions["items"][0]["version"] == 2
    assert (
        _raw_count(
            research_env,
            "research_notes",
            "project_id = :pid",
            {"pid": project_id},
        )
        == 1
    )


# ---------------------------------------------------------------- 要盯的事


def test_watch_items_crud_due_date_and_converted_fields(research_env):
    client = _owner_client()
    project_id = _create_project(client)["id"]

    created = client.post(
        f"/api/research/projects/{project_id}/watch-items",
        json={"content": "看 2027 年一季度车流量公告", "due_date": "2027-03-31"},
    )
    assert created.status_code == 201, created.text
    item = created.json()
    assert item["content"] == "看 2027 年一季度车流量公告"
    assert item["due_date"] == "2027-03-31"
    assert item["converted_to_checkpoint"] is False
    assert item["checkpoint_id"] is None
    assert item["converted_at"] is None

    earlier = client.post(
        f"/api/research/projects/{project_id}/watch-items",
        json={"content": "分红公告", "due_date": "2026-12-01"},
    ).json()
    no_due = client.post(
        f"/api/research/projects/{project_id}/watch-items",
        json={"content": "还没定日期"},
    ).json()
    assert no_due["due_date"] is None

    listed = client.get(f"/api/research/projects/{project_id}/watch-items").json()
    assert listed["total"] == 3
    assert [row["id"] for row in listed["items"]] == [
        earlier["id"],
        item["id"],
        no_due["id"],
    ]

    converted = client.put(
        f"/api/research/watch-items/{item['id']}",
        json={"converted_to_checkpoint": True, "checkpoint_id": 42},
    ).json()
    assert converted["converted_to_checkpoint"] is True
    assert converted["checkpoint_id"] == 42
    assert converted["converted_at"] is not None

    cleared = client.put(
        f"/api/research/watch-items/{item['id']}",
        json={"due_date": None, "converted_to_checkpoint": False},
    ).json()
    assert cleared["due_date"] is None
    assert cleared["converted_to_checkpoint"] is False
    assert cleared["converted_at"] is None

    assert (
        client.post(
            f"/api/research/projects/{project_id}/watch-items",
            json={"content": "x", "due_date": "2027/03/31"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/research/projects/{project_id}/watch-items",
            json={"content": " "},
        ).status_code
        == 422
    )
    assert (
        client.put(
            f"/api/research/watch-items/{item['id']}", json={"content": ""}
        ).status_code
        == 422
    )
    assert client.get(f"/api/research/watch-items/{item['id']}").status_code == 200
    assert client.delete(f"/api/research/watch-items/{item['id']}").status_code == 200
    assert client.get(f"/api/research/watch-items/{item['id']}").status_code == 404


# ---------------------------------------------------------------- 跨账号隔离


def test_cross_account_reads_and_writes_return_404(research_env):
    owner = _owner_client()
    owner_project = _create_project(owner, security_id=1)
    pid = owner_project["id"]

    owner_step = owner.post(
        f"/api/research/projects/{pid}/steps",
        json={"question": "主人的步骤"},
    ).json()
    owner_material = owner.post(
        f"/api/research/projects/{pid}/materials",
        json={"title": "主人的资料", "content": "主人的资料正文"},
    ).json()
    owner_note = owner.put(
        f"/api/research/projects/{pid}/note",
        json={"content": "主人的私人研究笔记"},
    ).json()
    owner_watch = owner.post(
        f"/api/research/projects/{pid}/watch-items",
        json={"content": "主人要盯的事"},
    ).json()

    for label, client in (("member", _member_client()), ("qa", _tester_client())):
        assert client.get("/api/research/projects").json()["total"] == 0, label
        assert client.get(f"/api/research/projects/{pid}").status_code == 404, label
        assert (
            client.put(
                f"/api/research/projects/{pid}", json={"status": "concluded"}
            ).status_code
            == 404
        ), label
        assert client.delete(f"/api/research/projects/{pid}").status_code == 404, label

        for path in ("steps", "materials", "watch-items", "note"):
            assert (
                client.get(f"/api/research/projects/{pid}/{path}").status_code == 404
            ), (label, path)

        assert (
            client.get(
                f"/api/research/projects/{pid}/note/revisions"
            ).status_code
            == 404
        ), label
        assert (
            client.put(
                f"/api/research/projects/{pid}/note", json={"content": "越权写入"}
            ).status_code
            == 404
        ), label
        assert client.delete(f"/api/research/projects/{pid}/note").status_code == 404
        assert (
            client.post(
                f"/api/research/projects/{pid}/steps", json={"question": "越权步骤"}
            ).status_code
            == 404
        ), label
        assert (
            client.post(
                f"/api/research/projects/{pid}/materials", json={"title": "越权资料"}
            ).status_code
            == 404
        ), label
        assert (
            client.post(
                f"/api/research/projects/{pid}/watch-items", json={"content": "越权盯事"}
            ).status_code
            == 404
        ), label

        assert client.get(f"/api/research/steps/{owner_step['id']}").status_code == 404
        assert (
            client.put(
                f"/api/research/steps/{owner_step['id']}", json={"question": "改"}
            ).status_code
            == 404
        )
        assert (
            client.delete(f"/api/research/steps/{owner_step['id']}").status_code == 404
        )
        assert (
            client.get(f"/api/research/materials/{owner_material['id']}").status_code
            == 404
        )
        assert (
            client.put(
                f"/api/research/materials/{owner_material['id']}",
                json={"title": "改"},
            ).status_code
            == 404
        )
        assert (
            client.delete(
                f"/api/research/materials/{owner_material['id']}"
            ).status_code
            == 404
        )
        assert (
            client.get(f"/api/research/watch-items/{owner_watch['id']}").status_code
            == 404
        )
        assert (
            client.put(
                f"/api/research/watch-items/{owner_watch['id']}",
                json={"content": "改"},
            ).status_code
            == 404
        )
        assert (
            client.delete(
                f"/api/research/watch-items/{owner_watch['id']}"
            ).status_code
            == 404
        )
        assert owner_note["id"] is not None

    # 主人也读不到别人的项目资料和笔记：用普通账号建一份，主人与测试账号都 404
    member = _member_client()
    member_project = _create_project(member, security_id=2)
    member_pid = member_project["id"]
    member_material = member.post(
        f"/api/research/projects/{member_pid}/materials",
        json={"title": "同事的资料", "content": "同事的资料正文"},
    ).json()
    member_note = member.put(
        f"/api/research/projects/{member_pid}/note",
        json={"content": "同事的私人研究笔记"},
    ).json()
    member_step = member.post(
        f"/api/research/projects/{member_pid}/steps",
        json={"question": "同事的步骤"},
    ).json()

    for client in (_owner_client(), _tester_client()):
        assert client.get(f"/api/research/projects/{member_pid}").status_code == 404
        assert (
            client.get(f"/api/research/projects/{member_pid}/note").status_code == 404
        )
        assert (
            client.put(
                f"/api/research/projects/{member_pid}/note",
                json={"content": "主人想覆盖"},
            ).status_code
            == 404
        )
        assert (
            client.get(f"/api/research/materials/{member_material['id']}").status_code
            == 404
        )
        assert (
            client.get(f"/api/research/steps/{member_step['id']}").status_code == 404
        )
        assert (
            client.delete(f"/api/research/projects/{member_pid}").status_code == 404
        )

    # 越权尝试后，数据保持原样；各自项目列表仍只看到自己的
    member_note_after = member.get(
        f"/api/research/projects/{member_pid}/note"
    ).json()
    assert member_note_after["content"] == "同事的私人研究笔记"
    assert member_note["content"] == "同事的私人研究笔记"
    owner_projects = owner.get("/api/research/projects").json()
    assert [item["id"] for item in owner_projects["items"]] == [pid]
    member_projects = member.get("/api/research/projects").json()
    assert [item["id"] for item in member_projects["items"]] == [member_pid]

    # 主人自己那份项目和孩子都还在
    assert owner.get(f"/api/research/projects/{pid}").status_code == 200
    assert (
        owner.get(f"/api/research/materials/{owner_material['id']}").json()["content"]
        == "主人的资料正文"
    )
    assert (
        owner.get(f"/api/research/projects/{pid}/note").json()["content"]
        == "主人的私人研究笔记"
    )


# ---------------------------------------------------------------- 删除级联


def test_deleting_project_cascades_to_all_children(research_env):
    client = _owner_client()
    project_id = _create_project(client, security_id=1)["id"]
    other_project_id = _create_project(client, security_id=2)["id"]
    other_step = client.post(
        f"/api/research/projects/{other_project_id}/steps",
        json={"question": "别的项目的步骤"},
    ).json()

    step_ids = []
    for question in ("步骤一", "步骤二"):
        step_ids.append(
            client.post(
                f"/api/research/projects/{project_id}/steps",
                json={"question": question},
            ).json()["id"]
        )
    material_ids = []
    for title in ("资料一", "资料二"):
        material_ids.append(
            client.post(
                f"/api/research/projects/{project_id}/materials",
                json={"title": title},
            ).json()["id"]
        )
    watch_ids = []
    for content in ("盯事一", "盯事二"):
        watch_ids.append(
            client.post(
                f"/api/research/projects/{project_id}/watch-items",
                json={"content": content},
            ).json()["id"]
        )
    note = client.put(
        f"/api/research/projects/{project_id}/note",
        json={"content": "要跟着项目一起删的笔记"},
    ).json()
    assert note["exists"] is True

    assert _raw_count(
        research_env, "research_steps", "project_id = :pid", {"pid": project_id}
    ) == 2
    assert _raw_count(
        research_env, "research_materials", "project_id = :pid", {"pid": project_id}
    ) == 2
    assert _raw_count(
        research_env, "research_notes", "project_id = :pid", {"pid": project_id}
    ) == 1
    assert _raw_count(
        research_env, "research_watch_items", "project_id = :pid", {"pid": project_id}
    ) == 2

    deleted = client.delete(f"/api/research/projects/{project_id}")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted"] == {
        "steps": 2,
        "materials": 2,
        "notes": 1,
        "watch_items": 2,
        "collect_status": 0,
    }
    assert deleted.json()["deleted_id"] == project_id

    assert client.get(f"/api/research/projects/{project_id}").status_code == 404
    assert client.get(f"/api/research/steps/{step_ids[0]}").status_code == 404
    assert client.get(f"/api/research/materials/{material_ids[0]}").status_code == 404
    assert client.get(f"/api/research/watch-items/{watch_ids[0]}").status_code == 404
    for table in (
        "research_projects",
        "research_steps",
        "research_materials",
        "research_notes",
        "research_watch_items",
    ):
        column = "id" if table == "research_projects" else "project_id"
        assert (
            _raw_count(research_env, table, f"{column} = :pid", {"pid": project_id})
            == 0
        ), table

    # 别的项目不受影响
    other = client.get(f"/api/research/projects/{other_project_id}")
    assert other.status_code == 200
    assert other.json()["counts"]["steps_total"] == 1
    assert client.get(f"/api/research/steps/{other_step['id']}").status_code == 200

    # 删掉以后同一只票可以重新进入，建一个新的空项目
    reentered = _create_project(client, security_id=1)
    assert reentered["created"] is True
    assert reentered["id"] != project_id
    assert reentered["counts"]["steps_total"] == 0
