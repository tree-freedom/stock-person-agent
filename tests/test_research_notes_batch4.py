"""研究工作台批 4 回归：笔记自动保存与历史、插入步骤表、要盯的事、跨账号隔离与助理工具权限。

覆盖：
- 步骤表接口：把当前项目的步骤清单生成 Markdown 表格（竖线转义、换行变 <br>、空值写「—」、
  按 position 排序、已搞定写 是/否）；空项目返回空串；跨账号 404；
- 笔记追加：只在末尾追加不覆盖、重复内容不重复追加、留历史快照（source=assistant + summary）、
  超 20000 字整次拒绝且原内容不变；跨账号不能追加别的账号项目；
- 要盯的事：HTTP 增删改（改内容、设到期日、用 null 清空到期日、非法日期 422、空内容 422）、
  跨账号按 id 读写一律 404；
- 助理四个新工具：read_research_project / read_research_material 只读不需要权限；
  add_research_note / add_research_watch_item 没权限返回 permission_required、什么都不写，
  申请卡只生成不写授权，授权后才写；写入归属当前账号，资料正文截断标 truncated；
  来源 source_items 写清用了哪份资料（资料：标题）和哪段笔记（笔记：股票名 · 片段）；
- 账号隔离：别的账号读不到也写不到别人的项目、资料、笔记、要盯的事；主人授权不继承给别的账号。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from stock_agent import (
    assistant_permissions,
    assistant_tools,
    auth,
    auth_routes,
    database,
    research,
    web,
)
from stock_agent.assistant import ChatTurn, _merge_tool_source_items
from stock_agent.database import (
    AuthUser,
    Document,
    Security,
    bind_user_scope,
    ensure_schema,
)
from stock_agent.research import NOTE_MAX_CHARS

OWNER_PASSWORD = "owner-pass-123"
MEMBER_PASSWORD = "member-pass-123"


@pytest.fixture
def batch4_env(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'batch4.db'}",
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
                Security(
                    id=1,
                    market="A",
                    code="508001",
                    symbol="508001.SH",
                    name="浙商沪杭甬REIT",
                    industry="REIT",
                    sector_template="reit",
                ),
                Security(
                    id=2,
                    market="A",
                    code="600519",
                    symbol="600519.SH",
                    name="贵州茅台",
                    industry="白酒",
                    sector_template="general",
                ),
                Document(
                    id=1,
                    security_id=1,
                    doc_type="annual_report",
                    title="浙商沪杭甬REIT 2025 年年度报告",
                    published_at="2026-03-31",
                    source_name="东方财富",
                    source_url="https://example.com/508001-2025.pdf",
                ),
            ]
        )
        db.commit()
    yield SimpleNamespace(engine=engine, factory=factory)
    engine.dispose()


def _client() -> TestClient:
    return TestClient(web.app, base_url="http://127.0.0.1:8766")


def _login(username: str, password: str) -> TestClient:
    client = _client()
    response = client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return client


def _owner_client() -> TestClient:
    return _login("owner", OWNER_PASSWORD)


def _member_client() -> TestClient:
    return _login("member", MEMBER_PASSWORD)


def _create_project(client: TestClient, security_id: int = 1) -> dict:
    response = client.post("/api/research/projects", json={"security_id": security_id})
    assert response.status_code == 201, response.text
    return response.json()


def _scoped_session(env: SimpleNamespace, user_id: int):
    db = env.factory()
    bind_user_scope(db, user_id)
    return db


# ---------------------------------------------------------------- 插入步骤表


def test_steps_table_markdown_escaping_and_cross_account_404(batch4_env):
    owner = _owner_client()
    project_id = _create_project(owner)["id"]

    empty = owner.get(f"/api/research/projects/{project_id}/steps/table")
    assert empty.status_code == 200, empty.text
    assert empty.json() == {"project_id": project_id, "total": 0, "markdown": ""}

    first = owner.post(
        f"/api/research/projects/{project_id}/steps",
        json={
            "position": 2,
            "question": "收费公路车流量 | 同比怎么算？\n要口径清楚",
            "material_hint": "年报 / 通行费收入",
            "source_hint": "公告",
            "pass_criteria": "近 3 年现金流覆盖分派",
            "done": True,
        },
    )
    assert first.status_code == 201, first.text
    second = owner.post(
        f"/api/research/projects/{project_id}/steps",
        json={"position": 1, "question": "这只 REIT 的底层资产是什么？"},
    )
    assert second.status_code == 201, second.text

    table = owner.get(f"/api/research/projects/{project_id}/steps/table")
    assert table.status_code == 200, table.text
    body = table.json()
    assert body["total"] == 2
    lines = body["markdown"].split("\n")
    assert lines[0] == "| # | 要回答的问题 | 看哪份材料 | 去哪查 | 怎么判过关 | 已搞定 |"
    assert lines[1] == "| --- | --- | --- | --- | --- | --- |"
    # 按 position 排序：position=1 的在第 1 行
    assert lines[2].startswith("| 1 | 这只 REIT 的底层资产是什么？ |")
    assert "| — | — | — | 否 |" in lines[2]
    assert "收费公路车流量 \\| 同比怎么算？<br>要口径清楚" in lines[3]
    assert lines[3].endswith("| 是 |")

    member = _member_client()
    assert member.get(f"/api/research/projects/{project_id}/steps/table").status_code == 404


# ---------------------------------------------------------------- 笔记追加与历史


def test_append_note_appends_dedupes_keeps_history_and_rejects_over_limit(batch4_env):
    with _scoped_session(batch4_env, 1) as db:
        project, created = research.enter_project(db, security_id=1)
        assert created is True
        pid = project["id"]

        first = research.append_note(
            db, pid, text="第一段：分红率按最新年报核对。", source="assistant", summary="助理追加"
        )
        assert first["added"] is True
        assert first["changed"] is True
        assert first["content"] == "第一段：分红率按最新年报核对。"
        assert first["history_count"] == 1
        revisions = research.list_note_revisions(db, pid)
        assert revisions[0]["source"] == "assistant"
        assert revisions[0]["summary"] == "助理追加"

        duplicate = research.append_note(db, pid, text="第一段：分红率按最新年报核对。")
        assert duplicate["added"] is False
        assert duplicate["history_count"] == 1
        assert duplicate["content"] == "第一段：分红率按最新年报核对。"

        second = research.append_note(
            db, pid, text="第二段：车流量口径待核查。", source="assistant", summary="补充一条"
        )
        assert second["added"] is True
        assert second["history_count"] == 2
        assert second["content"] == "第一段：分红率按最新年报核对。\n\n第二段：车流量口径待核查。"
        newest = research.list_note_revisions(db, pid, with_content=True)[0]
        assert newest["version"] == 2
        assert newest["summary"] == "补充一条"
        assert newest["content"].endswith("第二段：车流量口径待核查。")

        # 超上限整次拒绝，原内容不变
        with pytest.raises(research.ResearchInvalid) as excinfo:
            research.append_note(db, pid, text="字" * (NOTE_MAX_CHARS + 1))
        assert str(NOTE_MAX_CHARS) in str(excinfo.value)
        kept = research.get_note(db, pid)
        assert kept["content"] == "第一段：分红率按最新年报核对。\n\n第二段：车流量口径待核查。"
        assert kept["history_count"] == 2

        # 空内容拒绝
        with pytest.raises(research.ResearchInvalid):
            research.append_note(db, pid, text="   \n  ")


def test_note_and_watch_items_are_isolated_between_accounts(batch4_env):
    owner = _owner_client()
    project_id = _create_project(owner)["id"]
    saved = owner.put(
        f"/api/research/projects/{project_id}/note",
        json={"content": "主人的研究笔记", "summary": "初稿"},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["history_count"] == 1

    member = _member_client()
    # 别的账号读写同一个项目一律 404
    assert member.get(f"/api/research/projects/{project_id}/note").status_code == 404
    assert (
        member.put(
            f"/api/research/projects/{project_id}/note", json={"content": "想覆盖别人笔记"}
        ).status_code
        == 404
    )
    assert (
        member.delete(f"/api/research/projects/{project_id}/note").status_code == 404
    )
    assert (
        member.get(f"/api/research/projects/{project_id}/note/revisions").status_code == 404
    )
    assert (
        member.get(f"/api/research/projects/{project_id}/note/revisions/1").status_code
        == 404
    )
    # 自己的项目自己写，互不影响
    own_id = _create_project(member)["id"]
    assert own_id != project_id
    own_note = member.put(
        f"/api/research/projects/{own_id}/note", json={"content": "同事自己的笔记"}
    )
    assert own_note.status_code == 200
    assert own_note.json()["content"] == "同事自己的笔记"
    assert (
        owner.get(f"/api/research/projects/{project_id}/note").json()["content"]
        == "主人的研究笔记"
    )
    # 主人也看不到同事的笔记
    assert owner.get(f"/api/research/projects/{own_id}/note").status_code == 404

    # 服务层按作用域追加：同事不能写主人的项目
    with _scoped_session(batch4_env, 2) as db:
        with pytest.raises(research.ResearchNotFound):
            research.append_note(db, project_id, text="越权追加")
    with _scoped_session(batch4_env, 1) as db:
        kept = research.get_note(db, project_id)
        assert kept["content"] == "主人的研究笔记"
        assert kept["history_count"] == 1


def test_watch_items_crud_due_date_and_cross_account_404(batch4_env):
    owner = _owner_client()
    project_id = _create_project(owner)["id"]

    created = owner.post(
        f"/api/research/projects/{project_id}/watch-items",
        json={"content": "看年报里的车流量明细", "due_date": "2027-01-15"},
    )
    assert created.status_code == 201, created.text
    item = created.json()
    assert item["due_date"] == "2027-01-15"
    assert item["converted_to_checkpoint"] is False
    second = owner.post(
        f"/api/research/projects/{project_id}/watch-items",
        json={"content": "分红公告"},
    )
    assert second.status_code == 201, second.text
    assert second.json()["due_date"] is None

    listed = owner.get(f"/api/research/projects/{project_id}/watch-items").json()
    assert listed["total"] == 2
    # 有到期日的排前面
    assert listed["items"][0]["id"] == item["id"]

    updated = owner.put(
        f"/api/research/watch-items/{item['id']}",
        json={"content": "看年报里的车流量与收费标准", "due_date": "2027-02-01"},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["content"] == "看年报里的车流量与收费标准"
    assert updated.json()["due_date"] == "2027-02-01"

    cleared = owner.put(
        f"/api/research/watch-items/{item['id']}", json={"due_date": None}
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["due_date"] is None

    assert (
        owner.put(
            f"/api/research/watch-items/{item['id']}", json={"due_date": "2027/01/15"}
        ).status_code
        == 422
    )
    assert (
        owner.put(
            f"/api/research/watch-items/{item['id']}", json={"content": "   "}
        ).status_code
        == 422
    )
    assert (
        owner.post(
            f"/api/research/projects/{project_id}/watch-items",
            json={"content": "x", "due_date": "2026-02-30"},
        ).status_code
        == 422
    )

    member = _member_client()
    assert member.get(f"/api/research/watch-items/{item['id']}").status_code == 404
    assert (
        member.put(f"/api/research/watch-items/{item['id']}", json={"content": "改"}).status_code
        == 404
    )
    assert member.delete(f"/api/research/watch-items/{item['id']}").status_code == 404
    assert member.get(f"/api/research/projects/{project_id}/watch-items").status_code == 404

    deleted = owner.delete(f"/api/research/watch-items/{item['id']}")
    assert deleted.status_code == 200
    assert owner.get(f"/api/research/watch-items/{item['id']}").status_code == 404


# ---------------------------------------------------------------- 助理四个新工具


def _seed_project(env: SimpleNamespace, user_id: int = 1) -> dict:
    with _scoped_session(env, user_id) as db:
        project, _created = research.enter_project(db, security_id=1)
        pid = project["id"]
        research.create_step(
            db,
            pid,
            position=0,
            question="底层资产的车流量与收费标准是什么？",
            material_hint="2025 年年度报告",
            source_hint="公告",
            pass_criteria="原文有明确数字",
        )
        material = research.create_material(
            db,
            pid,
            category="financial_report",
            title="浙商沪杭甬REIT 2025 年年度报告",
            source="东方财富",
            url="https://example.com/508001-2025.pdf",
            evidence_level="fact",
            content="【事实】2025 年通行费收入 12.34 亿元。\n【估算】2026 年约 12.8 亿元。",
        )
        research.save_note(db, pid, content="先记两句：关注分红率和车流量口径。", summary="初稿")
        research.create_watch_item(db, pid, content="看年报里的车流量明细", due_date="2027-01-15")
        return {
            "project_id": pid,
            "material_id": material["id"],
            "security_id": 1,
        }


def test_read_tools_are_readonly_and_include_note_and_material_sources(batch4_env):
    seeded = _seed_project(batch4_env)
    with _scoped_session(batch4_env, 1) as db:
        # 没有任何长期授权也能读
        assert assistant_permissions.list_granted(db) == []
        result = assistant_tools.call(
            db, "read_research_project", {"market": "A", "code": "508001"}
        )
        assert result["ok"] is True
        assert result["project"]["name"] == "浙商沪杭甬REIT"
        assert result["steps"][0]["question"].startswith("底层资产的")
        assert result["watch_items"][0]["content"] == "看年报里的车流量明细"
        assert result["watch_items"][0]["due_date"] == "2027-01-15"
        assert result["materials"][0]["material_id"] == seeded["material_id"]
        assert result["materials"][0]["evidence_level"] == "事实"
        assert result["note"]["excerpt"].startswith("先记两句")
        assert result["note"]["truncated"] is False
        labels = [item["label"] for item in result["source_items"]]
        assert labels[0] == "研究项目：浙商沪杭甬REIT"
        assert labels[1].startswith("笔记：浙商沪杭甬REIT · 先记两句：关注分红率")
        assert all(item["target"] == "/study/1" for item in result["source_items"])
        assert assistant_permissions.list_granted(db) == []

        material = assistant_tools.call(
            db, "read_research_material", {"material_id": seeded["material_id"]}
        )
        assert material["ok"] is True
        assert material["material"]["title"] == "浙商沪杭甬REIT 2025 年年度报告"
        assert "12.34 亿元" in material["material"]["content"]
        assert material["material"]["truncated"] is False
        assert material["source_items"][0]["label"] == "资料：浙商沪杭甬REIT 2025 年年度报告"
        assert material["source_items"][0]["target"] == "/study/1"
        assert material["source_items"][0]["hint"] == "财报 · 事实 · 东方财富"
        assert assistant_permissions.list_granted(db) == []

        # source_items 不交给模型（调用方会摘掉）；直接 call 时仍在返回值里
        assert (
            assistant_tools.call(db, "read_research_material", {"material_id": 999})["error"]
            == "研究资料不存在"
        )
        assert "error" in assistant_tools.call(db, "read_research_material", {})

        # 笔记超过 1200 字时摘录截断并标 truncated
        research.save_note(db, seeded["project_id"], content="长" * 1300)
        long_note = assistant_tools.call(
            db, "read_research_project", {"security_id": 1}
        )
        assert long_note["note"]["truncated"] is True
        assert len(long_note["note"]["excerpt"]) == 1201


def test_add_research_note_permission_and_write_scope(batch4_env):
    seeded = _seed_project(batch4_env)
    with _scoped_session(batch4_env, 1) as db:
        blocked = assistant_tools.call(
            db,
            "add_research_note",
            {"security_id": 1, "text": "助理追加的结论：分红率 5%。"},
        )
        assert blocked["permission_required"] == "add_research_note"
        assert "记研究笔记" in blocked["error"]
        note_after = research.get_note(db, seeded["project_id"])
        assert note_after["content"] == "先记两句：关注分红率和车流量口径。"
        assert research.get_note(db, seeded["project_id"])["history_count"] == 1

        card = assistant_tools.call(
            db, "request_permission", {"permission": "add_research_note", "reason": "记笔记"}
        )
        assert card["ok"] is True
        assert card["permission_request"]["label"] == "记研究笔记"
        assert card["permission_request"]["permission"] == "add_research_note"
        # 申请卡不写授权
        assert assistant_permissions.has_permission(db, "add_research_note") is False

        assistant_permissions.grant(db, "add_research_note")
        ok = assistant_tools.call(
            db,
            "add_research_note",
            {"security_id": 1, "text": "助理追加的结论：分红率 5%。", "summary": "记下结论"},
        )
        assert ok["ok"] is True
        assert ok["added"] is True
        assert ok["security_id"] == 1
        expected_label = "笔记：浙商沪杭甬REIT · 助理追加的结论：分红率 5%。"
        assert ok["source_items"][0]["label"] == expected_label
        assert ok["source_items"][0]["target"] == "/study/1"
        note = research.get_note(db, seeded["project_id"])
        expected_content = "先记两句：关注分红率和车流量口径。\n\n助理追加的结论：分红率 5%。"
        assert note["content"] == expected_content
        assert note["history_count"] == 2
        newest = research.list_note_revisions(db, seeded["project_id"])[0]
        assert newest["source"] == "assistant"
        assert newest["summary"] == "记下结论"

        again = assistant_tools.call(
            db, "add_research_note", {"security_id": 1, "text": "助理追加的结论：分红率 5%。"}
        )
        assert again["ok"] is True
        assert again["added"] is False
        assert research.get_note(db, seeded["project_id"])["history_count"] == 2

        assert "error" in assistant_tools.call(
            db, "add_research_note", {"security_id": 1, "text": "   "}
        )
        assert "error" in assistant_tools.call(
            db, "add_research_note", {"security_id": 1, "text": "字" * 2001}
        )
        # 没有研究项目的票：报错并提示先进入项目，不自动建项目
        missing = assistant_tools.call(
            db, "add_research_note", {"security_id": 2, "text": "x"}
        )
        assert "还没有研究项目" in missing["error"]

        # 撤销权限后立刻不能再写
        assert assistant_permissions.revoke(db, "add_research_note") is True
        revoked = assistant_tools.call(
            db, "add_research_note", {"security_id": 1, "text": "撤销后的内容"}
        )
        assert revoked["permission_required"] == "add_research_note"
        assert "撤销后的内容" not in research.get_note(db, seeded["project_id"])["content"]

    # 跨账号隔离：同事读不到主人项目/资料，也不能往主人项目写；主人授权不继承
    with _scoped_session(batch4_env, 2) as member_db:
        assert assistant_permissions.has_permission(member_db, "add_research_note") is False
        read_blocked = assistant_tools.call(
            member_db, "read_research_project", {"security_id": seeded["security_id"]}
        )
        assert "还没有研究项目" in read_blocked["error"]
        material_blocked = assistant_tools.call(
            member_db, "read_research_material", {"material_id": seeded["material_id"]}
        )
        assert material_blocked["error"] == "研究资料不存在"
        # 即使给同事授权，他也没有主人的项目可写
        assistant_permissions.grant(member_db, "add_research_note")
        write_missing = assistant_tools.call(
            member_db, "add_research_note", {"security_id": 1, "text": "越权写入"}
        )
        assert "还没有研究项目" in write_missing["error"]
    with _scoped_session(batch4_env, 1) as owner_db:
        assert "越权写入" not in research.get_note(owner_db, seeded["project_id"])["content"]


def test_add_research_watch_item_permission_validation_and_scope(batch4_env):
    seeded = _seed_project(batch4_env)
    with _scoped_session(batch4_env, 1) as db:
        blocked = assistant_tools.call(
            db,
            "add_research_watch_item",
            {"security_id": 1, "content": "跟踪季报披露", "due_date": "2027-04-30"},
        )
        assert blocked["permission_required"] == "add_research_watch_item"
        assert "加要盯的事" in blocked["error"]
        assert len(research.list_watch_items(db, seeded["project_id"])) == 1

        card = assistant_tools.call(
            db,
            "request_permission",
            {"permission": "add_research_watch_item", "reason": "加一条要盯的事"},
        )
        assert card["permission_request"]["label"] == "加要盯的事"
        assert assistant_permissions.has_permission(db, "add_research_watch_item") is False

        assistant_permissions.grant(db, "add_research_watch_item")
        ok = assistant_tools.call(
            db,
            "add_research_watch_item",
            {"market": "A", "code": "508001", "content": "跟踪季报披露", "due_date": "2027-04-30"},
        )
        assert ok["ok"] is True
        assert ok["watch_item"]["content"] == "跟踪季报披露"
        assert ok["watch_item"]["due_date"] == "2027-04-30"
        assert ok["security_id"] == 1
        items = research.list_watch_items(db, seeded["project_id"])
        assert len(items) == 2
        assert any(item["content"] == "跟踪季报披露" for item in items)

        bad_date = assistant_tools.call(
            db,
            "add_research_watch_item",
            {"security_id": 1, "content": "日期不对", "due_date": "2027/04/30"},
        )
        assert "YYYY-MM-DD" in bad_date["error"]
        assert "error" in assistant_tools.call(
            db, "add_research_watch_item", {"security_id": 1, "content": "  "}
        )
        assert len(research.list_watch_items(db, seeded["project_id"])) == 2

        # 主人撤销权限后立刻停用
        assistant_permissions.revoke(db, "add_research_watch_item")
        revoked = assistant_tools.call(
            db, "add_research_watch_item", {"security_id": 1, "content": "撤销后加不了"}
        )
        assert revoked["permission_required"] == "add_research_watch_item"

    with _scoped_session(batch4_env, 2) as member_db:
        assert assistant_permissions.has_permission(member_db, "add_research_watch_item") is False
        assistant_permissions.grant(member_db, "add_research_watch_item")
        missing = assistant_tools.call(
            member_db, "add_research_watch_item", {"security_id": 1, "content": "越权加一条"}
        )
        assert "还没有研究项目" in missing["error"]
    with _scoped_session(batch4_env, 1) as owner_db:
        watch_items = research.list_watch_items(owner_db, seeded["project_id"])
        contents = [item["content"] for item in watch_items]
        assert "越权加一条" not in contents
        assert "撤销后加不了" not in contents


def test_merge_tool_source_items_adds_labels_dedupes_and_caps() -> None:
    turn = ChatTurn(
        conversation_id=1,
        title="t",
        context_label="浙商沪杭甬REIT",
        sources=["行情快照"],
        model="m",
        effort="",
        system_prompt="s",
        messages=[],
        user_message_id=1,
        source_items=[{"label": "行情快照", "hint": "h", "target": "/security/1?section=quote"}],
    )
    result = {
        "ok": True,
        "source_items": [
            {
                "label": "资料：浙商沪杭甬REIT 2025 年年度报告",
                "hint": "财报 · 事实 · 东方财富",
                "target": "/study/1",
            },
            {
                "label": "笔记：浙商沪杭甬REIT · 先记两句",
                "hint": "研究项目笔记片段",
                "target": "/study/1",
            },
            {"label": "资料：浙商沪杭甬REIT 2025 年年度报告", "hint": "重复"},
        ],
    }
    cleaned = _merge_tool_source_items(turn, result)
    assert "source_items" not in cleaned
    labels = [item["label"] for item in turn.source_items]
    assert labels == [
        "行情快照",
        "资料：浙商沪杭甬REIT 2025 年年度报告",
        "笔记：浙商沪杭甬REIT · 先记两句",
    ]
    assert turn.sources == labels
    assert turn.source_items[1]["target"] == "/study/1"
    # 补足到上限后不再增加
    for index in range(20):
        turn.source_items.append({"label": f"x{index}", "hint": "h"})
    turn.source_items = turn.source_items[:14]
    _merge_tool_source_items(
        turn, {"ok": True, "source_items": [{"label": "超出上限", "hint": "h"}]}
    )
    assert len(turn.source_items) == 14
    assert "超出上限" not in turn.sources
