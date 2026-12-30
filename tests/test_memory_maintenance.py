"""记忆自动维护的测试。

要点：
- 事实没变化不调模型；新事实出现才重写文档并留一条自动版本；
- 第一次改写前把旧记忆（预填 / 旧内容）留一份，能回滚；
- 模型生成期间有人手动改了文档，这次不覆盖（conflict）；
- 无密钥 / 并发占用 / 模型空输出都不能把记忆弄丢。
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import memory_maintenance
from stock_agent.config import get_settings
from stock_agent.database import (
    Base,
    JobRun,
    MemoryDocument,
    MemoryRevision,
    PreferenceNote,
    Trade,
)
from stock_agent.memory_document import (
    add_assistant_note,
    get_document,
    list_revisions,
    restore_revision,
    save_document,
)
from stock_agent.memory_maintenance import (
    MemoryMaintenanceError,
    collect_facts,
    facts_digest,
    refresh_memory,
    stored_digest,
)
from stock_agent.models import MemoryUpdate


def _factory() -> sessionmaker:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _settings():
    return replace(get_settings(), ark_api_key="test-key", feishu_webhook_url="")


def _trade(code: str, name: str, *, reason: str = "") -> Trade:
    return Trade(
        market="A",
        code=code,
        name=name,
        side="buy",
        trade_date="2026-12-01",
        price=10.0,
        shares=100.0,
        amount=1000.0,
        source="manual",
        account="real",
        reason=reason,
    )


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


def test_auto_refresh_updates_document_and_skips_when_facts_unchanged() -> None:
    factory = _factory()
    settings = _settings()
    with factory() as session:
        session.add(_trade("600001", "票1", reason="估值低"))
        session.commit()

        facts = collect_facts(session, settings)
        assert any(row["name"] == "票1" for row in facts["recent_trades"])
        assert any(row["name"] == "票1" for row in facts["positions"])
        digest = facts_digest(facts)
        assert digest == facts_digest(collect_facts(session, settings))

        client = FakeClient("我的持仓\n- 持有票1", "补充了当前持仓")
        first = refresh_memory(session, settings=settings, client=client)
        assert first["updated"] is True
        assert first["document"]["content"] == "我的持仓\n- 持有票1"
        assert first["document"]["updated_by"] == "auto"
        assert first["document"]["revision_count"] == 1
        assert stored_digest(session) == digest
        assert client.calls[0]["facts"]["recent_trades"][0]["reason"] == "估值低"

        # 事实没变：不再调模型
        second = refresh_memory(session, settings=settings, client=client)
        assert second["updated"] is False
        assert second["skipped"] == "unchanged"
        assert len(client.calls) == 1

        # 新交易出现：digest 变化，下一轮会再整理
        session.add(_trade("600002", "票2"))
        session.commit()
        assert stored_digest(session) != facts_digest(collect_facts(session, settings))
        client.content = "我的持仓\n- 持有票1、票2"
        client.summary = "新增票2"
        third = refresh_memory(session, settings=settings, client=client)
        assert third["updated"] is True
        assert len(client.calls) == 2
        assert third["document"]["revision_count"] == 2


def test_first_auto_update_keeps_prefill_as_revision() -> None:
    factory = _factory()
    settings = _settings()
    with factory() as session:
        session.add(
            PreferenceNote(
                market="A",
                code="600001",
                name="票1",
                reason="sector",
                text="有色不要",
                active=True,
            )
        )
        session.commit()
        prefill = get_document(session)["content"]
        assert "有色不要" in prefill

        client = FakeClient("整理后的记忆\n- 不碰有色", "并入现有偏好")
        result = refresh_memory(session, settings=settings, client=client)
        assert result["updated"] is True
        revisions = list_revisions(session)
        assert [row["source"] for row in revisions] == ["auto", "prefill"]
        assert "有色不要" in revisions[1]["preview"]

        restored = restore_revision(session, revisions[1]["id"])
        assert restored["restored"] is True
        assert "有色不要" in restored["content"]
        assert restored["updated_by"] == "restore"


def test_auto_refresh_does_not_overwrite_concurrent_manual_edit() -> None:
    factory = _factory()
    settings = _settings()
    with factory() as session:
        save_document(session, "旧内容")

        def concurrent(_payload: dict) -> None:
            with factory() as other:
                save_document(other, "用户刚写的")

        client = FakeClient("模型结果", "自动整理", on_call=concurrent)
        result = refresh_memory(session, settings=settings, client=client)
        assert result["updated"] is False
        assert result["skipped"] == "conflict"
        assert get_document(session)["content"] == "用户刚写的"
        # conflict 不更新 digest，下一轮还会再试
        assert stored_digest(session) == ""


def test_forced_refresh_skips_writing_same_content() -> None:
    factory = _factory()
    settings = _settings()
    with factory() as session:
        save_document(session, "已有内容")
        client = FakeClient("已有内容", "")
        first = refresh_memory(session, settings=settings, client=client)
        assert first["updated"] is False
        assert first["skipped"] == "no-change"
        assert get_document(session)["revision_count"] == 1
        assert stored_digest(session)
        # 强制刷新仍然会调模型，但内容一样就不写新版本
        called = len(client.calls)
        forced = refresh_memory(session, settings=settings, force=True, client=client)
        assert forced["skipped"] == "no-change"
        assert len(client.calls) == called + 1
        assert get_document(session)["revision_count"] == 1


def test_empty_model_output_does_not_erase_memory() -> None:
    factory = _factory()
    settings = _settings()
    with factory() as session:
        save_document(session, "别丢")
        with pytest.raises(MemoryMaintenanceError):
            refresh_memory(session, settings=settings, client=FakeClient("", ""))
        assert get_document(session)["content"] == "别丢"
        assert stored_digest(session) == ""


def test_model_error_is_wrapped_and_memory_stays() -> None:
    factory = _factory()
    settings = _settings()
    with factory() as session:
        save_document(session, "别丢")

        class BrokenClient:
            def update_memory(self, _payload: dict) -> MemoryUpdate:
                raise RuntimeError("网关超时")

        with pytest.raises(MemoryMaintenanceError, match="网关超时"):
            refresh_memory(session, settings=settings, client=BrokenClient())
        assert get_document(session)["content"] == "别丢"


def test_facts_digest_ignores_today() -> None:
    facts = {"today": "2026-12-21", "positions": [{"name": "票1"}]}
    assert facts_digest(facts) == facts_digest({**facts, "today": "2027-01-02"})


def test_refresh_without_key_skips() -> None:
    factory = _factory()
    settings = replace(_settings(), ark_api_key="")
    with factory() as session:
        result = refresh_memory(session, settings=settings)
        assert result["updated"] is False
        assert result["skipped"] == "no-key"


def test_refresh_busy_when_lock_is_held() -> None:
    factory = _factory()
    settings = _settings()
    with factory() as session:
        assert memory_maintenance._lock.acquire(blocking=False)
        try:
            result = refresh_memory(
                session, settings=settings, client=FakeClient("x", "y")
            )
        finally:
            memory_maintenance._lock.release()
        assert result["updated"] is False
        assert result["skipped"] == "busy"


def test_scheduled_refresh_records_job_run(monkeypatch) -> None:
    import stock_agent.database as database_module

    factory = _factory()
    settings = _settings()
    monkeypatch.setattr(database_module, "SessionLocal", lambda: factory())
    monkeypatch.setattr(
        memory_maintenance,
        "refresh_memory",
        lambda db, settings=None: {"updated": False, "skipped": "unchanged"},
    )
    result = memory_maintenance.run_scheduled_refresh(settings)
    assert result["skipped"] == "unchanged"
    with factory() as session:
        row = session.scalars(select(JobRun)).one()
        assert row.job_name == "memory_maintenance"
        assert row.status == "success"
        assert "没有变化" in row.detail
        assert row.finished_at is not None


def test_scheduled_refresh_records_failure_and_continues(monkeypatch) -> None:
    import stock_agent.database as database_module

    factory = _factory()
    settings = _settings()
    monkeypatch.setattr(database_module, "SessionLocal", lambda: factory())

    def boom(db, settings=None):
        raise RuntimeError("模型挂了")

    monkeypatch.setattr(memory_maintenance, "refresh_memory", boom)
    result = memory_maintenance.run_scheduled_refresh(settings)
    assert result["updated"] is False
    assert result["skipped"] == "error"
    with factory() as session:
        row = session.scalars(select(JobRun)).one()
        assert row.status == "failed"
        assert "模型挂了" in row.detail
        assert row.finished_at is not None


def test_add_assistant_note_appends_once_and_records_revision() -> None:
    factory = _factory()
    with factory() as session:
        save_document(session, "原有记忆")
        first = add_assistant_note(session, "看不懂的生意不碰")
        assert first["added"] is True
        assert "看不懂的生意不碰" in first["content"]
        assert first["updated_by"] == "assistant"
        count = first["revision_count"]

        again = add_assistant_note(session, "看不懂的生意不碰")
        assert again["added"] is False
        assert again["revision_count"] == count

        with pytest.raises(ValueError):
            add_assistant_note(session, "   ")
        assert session.scalars(select(MemoryRevision)).all()
        assert session.scalars(select(MemoryDocument)).one().content.endswith(
            "- 看不懂的生意不碰"
        )


def test_refresh_memory_uses_background_role_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """后台整理角色单独指定档案与模型时，自动整理记忆要用解析后的配置。"""
    from stock_agent import app_settings, connections

    settings = replace(
        get_settings(),
        ark_api_key="",
        ark_base_url="https://env.example.com/v1",
        ark_model="env-model",
        connections_file=tmp_path / "connections.json",
        feishu_webhook_url="",
        feishu_signing_secret="",
        feishu_credential_file=tmp_path / "feishu.json",
    )
    factory = _factory()
    with factory() as session:
        session.add(_trade("600001", "票1", reason="估值低"))
        session.commit()
        connections.save_llm_profile(
            None,
            {
                "name": "主力",
                "base_url": "https://default.example.com/v1",
                "model": "default-model",
                "api_key": "default-key",
            },
            settings,
        )
        created = connections.save_llm_profile(
            None,
            {
                "name": "后台专用",
                "base_url": "https://background.example.com/v1",
                "model": "background-default",
                "api_key": "background-key",
            },
            settings,
        )
        background_id = created["profiles"][1]["id"]
        app_settings.set_model_roles(
            session,
            {"background": {"profile": background_id, "model": "background-model"}},
            settings,
        )
        app_settings.set_research_effort(session, "low")
        captured: dict = {}

        class FakeClient:
            def __init__(self, settings_arg, model=None, effort="", llm=None):
                captured.update(model=model, effort=effort, llm=llm)

            def update_memory(self, payload):
                return MemoryUpdate(content="我的持仓\n- 持有票1", change_summary="自动整理")

        monkeypatch.setattr("stock_agent.agent.ArkResearchClient", FakeClient)

        result = refresh_memory(session, settings=settings)

    assert result["updated"] is True
    assert captured["llm"].profile_id == background_id
    assert captured["llm"].base_url == "https://background.example.com/v1"
    assert captured["llm"].api_key == "background-key"
    assert captured["model"] == "background-model"
    assert captured["effort"] == "low"
