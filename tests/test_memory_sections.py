"""Bunny 式助手第 2 批：记忆固定四分区、迁移、读取优先级与纠正确认卡。"""

from __future__ import annotations

import re
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import assistant_tools, memory_document, memory_maintenance, web
from stock_agent.config import get_settings
from stock_agent.database import Base, MemoryDocument, MemoryRevision, get_db
from stock_agent.memory_document import (
    SECTIONS,
    ensure_sections,
    get_document,
    get_revision,
    list_revisions,
    migrate_legacy_document,
    prioritized_content,
    restore_revision,
    save_correction,
    save_document,
    split_sections,
)
from stock_agent.models import MemoryUpdate
from stock_agent.prompts import memory_update_system_prompt


def _factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _settings():
    return replace(get_settings(), ark_api_key="test-key", feishu_webhook_url="")


class FakeClient:
    def __init__(self, content: str, summary: str = "自动整理", on_call=None) -> None:
        self.content = content
        self.summary = summary
        self.on_call = on_call
        self.calls: list[dict] = []

    def update_memory(self, payload: dict) -> MemoryUpdate:
        self.calls.append(payload)
        if self.on_call is not None:
            self.on_call(payload)
        return MemoryUpdate(content=self.content, change_summary=self.summary)


def test_legacy_document_migration_preserves_content_and_records_baseline() -> None:
    factory = _factory()
    old = "我不碰有色，只买低估值。\n\n- 看不懂的生意不碰\n- 少看盘"
    with factory() as session:
        session.add(MemoryDocument(id=1, content=old))
        session.commit()

        assert migrate_legacy_document(session) is True
        content = get_document(session)["content"]
        for name in SECTIONS:
            assert f"## {name}" in content
        # 任意旧文档整段原样放进「关于我」，一个字都不能丢
        assert old in content

        rows = session.scalars(select(MemoryRevision).order_by(MemoryRevision.id)).all()
        baseline = next(row for row in rows if row.source == "baseline")
        assert baseline.content == old
        labels = [
            item["source_label"]
            for item in list_revisions(session)
            if item["source"] == "baseline"
        ]
        assert labels == ["修改前"]
        assert get_revision(session, baseline.id)["content"] == old
        assert any(row.source == "migrate" for row in rows)

        count = len(rows)
        assert migrate_legacy_document(session) is False
        assert len(session.scalars(select(MemoryRevision)).all()) == count


def test_legacy_prefill_labels_map_to_new_sections_without_losing_lines() -> None:
    factory = _factory()
    old = "训练场规则\n- 不追高，等回调\n\n我说过的\n- 有色不要\n\n我不碰的行业\n工业金属"
    with factory() as session:
        session.add(MemoryDocument(id=1, content=old))
        session.commit()
        assert migrate_legacy_document(session) is True
        content = get_document(session)["content"]
        for line in old.splitlines():
            if line.strip():
                assert line in content
        sections = split_sections(content)
        assert "不追高" in sections["研究约定"]
        assert "有色不要" in sections["偏好与纠正"]
        assert "工业金属" in sections["不碰什么"]
        baseline = session.scalars(
            select(MemoryRevision).where(MemoryRevision.source == "baseline")
        ).one()
        assert baseline.content == old


def test_ensure_sections_handles_empty_and_partial_documents() -> None:
    skeleton = ensure_sections("")
    for name in SECTIONS:
        assert f"## {name}" in skeleton
    assert ensure_sections(skeleton) == skeleton

    partial = "## 偏好与纠正\n\n- 不追热点\n\n## 研究约定\n\n- 只看现金流"
    normalized = ensure_sections(partial)
    for name in SECTIONS:
        assert f"## {name}" in normalized
    sections = split_sections(normalized)
    assert "不追热点" in sections["偏好与纠正"]
    assert "只看现金流" in sections["研究约定"]


def test_prioritized_memory_puts_preferences_and_rules_first_and_respects_limit() -> None:
    content = (
        "## 关于我\n\n" + ("关于我内容" * 1200) + "\n\n"
        "## 偏好与纠正\n\n- 不追热点\n\n"
        "## 研究约定\n\n- 只看现金流\n\n"
        "## 不碰什么\n\n- 不碰有色"
    )
    out = prioritized_content(content, 4000)
    assert len(out) <= 4000
    assert out.startswith("## 偏好与纠正")
    assert "不追热点" in out
    assert "只看现金流" in out
    assert out.index("## 偏好与纠正") < out.index("## 研究约定") < out.index("## 关于我")


def test_auto_refresh_preserves_four_sections_and_prompt_excludes_progress() -> None:
    prompt = memory_update_system_prompt("{}")
    for name in SECTIONS:
        assert name in prompt
    assert "不要把进展、待办" in prompt
    assert "## 关于我" in prompt

    factory = _factory()
    settings = _settings()
    with factory() as session:
        save_document(session, ensure_sections("旧内容"))
        client = FakeClient("整理后的记忆\n- 新增事实", "补充信息")
        result = memory_maintenance.refresh_memory(
            session, settings=settings, client=client
        )
        assert result["updated"] is True
        content = result["document"]["content"]
        for name in SECTIONS:
            assert f"## {name}" in content
        assert "新增事实" in content


def test_auto_refresh_does_not_overwrite_concurrent_sectioned_edit() -> None:
    factory = _factory()
    settings = _settings()
    with factory() as session:
        save_document(session, ensure_sections("旧内容"))

        def concurrent(_payload: dict) -> None:
            with factory() as other:
                save_document(other, ensure_sections("用户刚改的内容"))

        client = FakeClient(ensure_sections("模型整理结果"), "自动整理", on_call=concurrent)
        result = memory_maintenance.refresh_memory(
            session, settings=settings, client=client
        )
        assert result["updated"] is False
        assert result["skipped"] == "conflict"
        current = get_document(session)["content"]
        assert "用户刚改的内容" in current
        assert "模型整理结果" not in current
        for name in SECTIONS:
            assert f"## {name}" in current


def test_auto_refresh_over_limit_keeps_sections_and_priority_content() -> None:
    factory = _factory()
    settings = _settings()
    with factory() as session:
        save_document(session, ensure_sections("旧内容"))
        huge = (
            "## 关于我\n\n" + ("甲" * 15000) + "\n\n"
            "## 偏好与纠正\n\n- 关键偏好\n\n"
            "## 研究约定\n\n- 关键约定\n\n"
            "## 不碰什么\n\n" + ("乙" * 6000)
        )
        client = FakeClient(huge, "大量信息")
        result = memory_maintenance.refresh_memory(
            session, settings=settings, client=client
        )
        content = result["document"]["content"]
        assert len(content) <= memory_document.MAX_CHARS
        for name in SECTIONS:
            assert f"## {name}" in content
        assert "关键偏好" in content
        assert "关键约定" in content


def test_correction_tool_proposes_card_without_writing() -> None:
    factory = _factory()
    with factory() as session:
        result = assistant_tools.call(
            session,
            "propose_memory_correction",
            {"quote": "以后别这样，别一上来就推票", "content": "不要一上来推票"},
        )
        assert result["ok"] is True
        proposal = result["proposal"]
        assert proposal["action"] == "correct_memory"
        assert proposal["section"] == "偏好与纠正"
        assert proposal["quote"] == "以后别这样，别一上来就推票"
        assert proposal["content"] == "不要一上来推票"
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", proposal["date"])
        assert session.scalars(select(MemoryDocument)).all() == []
        assert session.scalars(select(MemoryRevision)).all() == []

        missing = assistant_tools.call(
            session, "propose_memory_correction", {"quote": "记错了", "content": " "}
        )
        assert "content" in missing["error"]


def test_save_correction_writes_preferences_and_keeps_history() -> None:
    factory = _factory()
    with factory() as session:
        save_document(session, ensure_sections("长期持有"))
        payload = save_correction(
            session,
            quote="以后别这样",
            content="不要一上来推票",
            date="2026-12-28",
        )
        assert payload["added"] is True
        assert payload["updated_by"] == "correction"
        assert "- 2026-12-28：不要一上来推票（原话：以后别这样）" in split_sections(
            payload["content"]
        )["偏好与纠正"]
        revisions = list_revisions(session)
        assert revisions[0]["source"] == "correction"
        restored = restore_revision(session, revisions[1]["id"])
        assert restored["restored"] is True
        assert "不要一上来推票" not in restored["content"]

        with pytest.raises(ValueError):
            save_correction(session, quote="", content="x")
        with pytest.raises(ValueError):
            save_correction(session, quote="x", content=" ")
        with pytest.raises(ValueError):
            save_correction(session, quote="x", content="y", date="2026/12/28")


def test_lifespan_migrates_legacy_document_on_startup(monkeypatch, tmp_path) -> None:
    db_path = tmp_path / "startup.db"
    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    old = "旧记忆内容\n- 一条偏好"
    with factory() as session:
        session.add(MemoryDocument(id=1, content=old))
        session.commit()

    monkeypatch.setattr(web, "init_db", lambda: None)
    monkeypatch.setattr(web, "SessionLocal", factory)
    monkeypatch.setattr(web, "mark_interrupted", lambda: 0)
    monkeypatch.setattr(web, "mark_interrupted_jobs", lambda: 0)
    monkeypatch.setattr(web.kernel, "recover_interrupted", lambda: 0)
    monkeypatch.setattr(web, "ensure_universe_async", lambda: None)
    monkeypatch.setattr(web, "prefetch_industry", lambda: None)
    monkeypatch.setattr(web, "probe_in_background", lambda: None)
    monkeypatch.setattr(web, "backfill_checkpoints", lambda db: 0)
    monkeypatch.setattr(web, "repair_due_dates", lambda db: 0)
    monkeypatch.setattr(
        web,
        "settings",
        replace(web.settings, enable_scheduler=False, auth_enabled=False),
    )

    with TestClient(web.app):
        pass

    with factory() as session:
        content = session.get(MemoryDocument, 1).content
        for name in SECTIONS:
            assert f"## {name}" in content
        assert old in content
        baseline = session.scalars(
            select(MemoryRevision).where(MemoryRevision.source == "baseline")
        ).one()
        assert baseline.content == old
        assert "修改前" in memory_document.SOURCE_LABELS[baseline.source]


@pytest.fixture()
def client(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'memory.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    def override_db():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    web.app.dependency_overrides[get_db] = override_db
    yield TestClient(web.app), factory
    web.app.dependency_overrides.clear()


def test_correction_api_writes_only_after_confirm_and_can_restore(client) -> None:
    api, factory = client
    with factory() as session:
        save_document(session, ensure_sections("## 关于我\n\n长期持有"))

    rejected = api.post(
        "/api/preferences/document/correction",
        json={"quote": "", "content": "不要一上来推票"},
    )
    assert rejected.status_code == 400
    assert "不要一上来推票" not in api.get("/api/preferences/document").json()["content"]

    confirmed = api.post(
        "/api/preferences/document/correction",
        json={
            "quote": "以后别这样",
            "content": "不要一上来推票",
            "date": "2026-12-28",
        },
    )
    assert confirmed.status_code == 200
    body = confirmed.json()
    assert body["added"] is True
    assert body["updated_by"] == "correction"
    sections = split_sections(body["content"])
    assert "- 2026-12-28：不要一上来推票（原话：以后别这样）" in sections["偏好与纠正"]

    revisions = api.get("/api/preferences/document/revisions").json()["items"]
    assert revisions[0]["source"] == "correction"
    previous = revisions[1]
    restored = api.post(f"/api/preferences/document/revisions/{previous['id']}/restore")
    assert restored.status_code == 200
    assert restored.json()["restored"] is True
    assert "不要一上来推票" not in restored.json()["content"]


def test_empty_document_and_too_long_document_edges(client) -> None:
    api, _factory = client
    assert api.put("/api/preferences/document", json={"content": ""}).status_code == 200
    assert api.get("/api/preferences/document").json()["content"] == ""

    too_long = api.put("/api/preferences/document", json={"content": "字" * 20001})
    assert too_long.status_code == 400
    assert api.get("/api/preferences/document").json()["content"] == ""

    # 空文档上确认一条纠正也能落成完整的四分区
    confirmed = api.post(
        "/api/preferences/document/correction",
        json={"quote": "以后别这样", "content": "先看事实", "date": "2026-12-28"},
    )
    assert confirmed.status_code == 200
    content = confirmed.json()["content"]
    for name in SECTIONS:
        assert f"## {name}" in content
    assert "先看事实" in split_sections(content)["偏好与纠正"]
