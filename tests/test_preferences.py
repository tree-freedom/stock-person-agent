"""偏好档案的测试。

要点：
- 当前状态和历史日志分开：同一只票纠正两次，状态一条（取最新），
  历史两条（append-only），不能互相覆盖；
- 纠正率的分母是实际给我看过的卡数，不是库里存的候选条数；
- 复盘那段只讲事实，不许出现「建议」这种替我做决定的话。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import web
from stock_agent.criteria import markets_to_rescan, record_feedback, seed_defaults
from stock_agent.database import (
    Base,
    MemoryDocument,
    MemoryRevision,
    PreferenceNote,
    SentinelCandidate,
    SentinelEcho,
    SentinelFeedback,
    TrainingRule,
    get_db,
)
from stock_agent.memory_document import save_document
from stock_agent.preferences import (
    correction_stats,
    list_notes,
    preference_profile,
    record_note,
    rule_lines,
    set_note_active,
    weekly_review_text,
)


def _factory() -> sessionmaker:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _echo_rows(session, count: int = 10, *, scan_date: str | None = None) -> None:
    """模拟已经展示过的卡：回音里 pushed 的行。默认落在今天，避免日期窗口把测试甩过期。"""
    scan_date = scan_date or date.today().isoformat()
    for index in range(count):
        session.add(
            SentinelEcho(
                scan_date=scan_date,
                market="A",
                code=f"6000{index:02d}",
                name=f"票{index}",
                industry="工业金属",
                kind="pushed",
            )
        )
    session.commit()


def test_state_and_history_are_two_things() -> None:
    factory = _factory()
    with factory() as session:
        record_feedback(
            session, market="A", code="600001", action="dismiss", reason="small"
        )
        record_note(
            session,
            market="A",
            code="600001",
            name="票1",
            reason="small",
            text="太小了，我动不了",
        )
        # 第二次纠正：状态覆盖，历史追加
        record_feedback(
            session, market="A", code="600001", action="dismiss", reason="sector"
        )
        record_note(
            session,
            market="A",
            code="600001",
            name="票1",
            industry="工业金属",
            reason="sector",
            text="这个行业我不碰",
        )

        states = session.scalars(select(SentinelFeedback)).all()
        assert len(states) == 1
        assert states[0].reason == "sector"

        notes = session.scalars(select(PreferenceNote)).all()
        assert len(notes) == 2
        assert [row.reason for row in notes] == ["small", "sector"]


def test_correction_rate_uses_cards_actually_shown() -> None:
    factory = _factory()
    with factory() as session:
        _echo_rows(session, 10)
        stats = correction_stats(session)
        assert stats["cards_shown"] == 10
        assert stats["corrections"] == 0
        assert stats["correction_rate"] == 0.0

        record_note(session, market="A", code="600001", reason="small")
        stats = correction_stats(session)
        assert stats["corrections"] == 1
        # 10 张里否了 1 张 = 10%，不是拿库里存的候选数当分母
        assert stats["correction_rate"] == 10.0


def test_correction_rate_is_none_without_shown_cards() -> None:
    factory = _factory()
    with factory() as session:
        stats = correction_stats(session)
        assert stats["cards_shown"] == 0
        assert stats["correction_rate"] is None


def test_rule_lines_are_written_for_humans() -> None:
    factory = _factory()
    with factory() as session:
        seed_defaults(session)
        lines = rule_lines(session)
        assert lines
        texts = {row["text"] for row in lines}
        assert any("PE 三年分位" in text for text in texts)
        # 成交额是元，写成人话是「万」或「亿」
        assert any("万" in text or "亿" in text for text in texts)
        for row in lines:
            assert row["tag_key"] and row["label"]
            # 复盘页要挑「最近改过的那条口径」：没有时间就挑不出来
            assert row["updated_at"]


def test_weekly_review_only_states_facts() -> None:
    factory = _factory()
    with factory() as session:
        _echo_rows(session, 10)
        record_note(
            session,
            market="A",
            code="600001",
            name="票1",
            industry="工业金属",
            reason="sector",
            text="有色我不要",
        )
        record_note(session, market="A", code="600002", reason="small")

        text = weekly_review_text(session)
        assert "否了 2 只" in text
        assert "工业金属" in text
        assert "有色我不要" in text
        # 只讲事实，不替我做决定
        assert "建议" not in text
        assert "买入" not in text
        assert "卖出" not in text


def test_note_can_be_deactivated_not_deleted() -> None:
    factory = _factory()
    with factory() as session:
        note = record_note(session, market="A", code="600001", text="先放一放")
        updated = set_note_active(session, note["id"], False)
        assert updated["active"] is False
        # 留着，只是不再采用
        assert len(session.scalars(select(PreferenceNote)).all()) == 1
        assert len(list_notes(session)) == 1


def test_markets_to_rescan_covers_hk() -> None:
    factory = _factory()
    with factory() as session:
        # 港股没有候选也不该被漏掉：否则改一次口径，港股就掉队一天
        assert markets_to_rescan(session) == ("A", "HK")


def test_profile_has_rules_memories_and_stats() -> None:
    factory = _factory()
    with factory() as session:
        seed_defaults(session)
        _echo_rows(session, 10)
        record_note(session, market="A", code="600001", reason="sector", text="有色不要")
        payload = preference_profile(session)
        assert payload["rules"]
        assert payload["memories"][0]["text"] == "有色不要"
        assert payload["stats"]["cards_shown"] == 10
        assert "blocked_industries" in payload


@pytest.fixture()
def client(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'pref.db'}",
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


def test_feedback_api_also_writes_history(client) -> None:
    api, factory = client
    response = api.post(
        "/api/sentinel/feedback",
        json={
            "market": "A",
            "code": "600001",
            "name": "票1",
            "industry": "工业金属",
            "action": "dismiss",
            "reason": "sector",
            "text": "这个行业我不碰",
            "snapshot": {"pe_percentile_3y": 12.0},
        },
    )
    assert response.status_code == 200
    with factory() as session:
        notes = session.scalars(select(PreferenceNote)).all()
        assert len(notes) == 1
        assert notes[0].text == "这个行业我不碰"
        assert notes[0].source == "candidate"
        assert notes[0].snapshot_json


def test_profile_api_and_note_toggle(client) -> None:
    api, factory = client
    created = api.post(
        "/api/sentinel/feedback",
        json={
            "market": "HK",
            "code": "00001",
            "name": "长和",
            "action": "dismiss",
            "reason": "unclear",
            "text": "这类太贵",
        },
    )
    assert created.status_code == 200
    with factory() as session:
        note_id = session.scalars(select(PreferenceNote)).one().id

    profile = api.get("/api/preferences/profile")
    assert profile.status_code == 200
    body = profile.json()
    assert body["memories"][0]["text"] == "这类太贵"
    assert body["memories"][0]["source"] == "candidate"

    toggled = api.patch(f"/api/preferences/notes/{note_id}", json={"active": False})
    assert toggled.status_code == 200
    assert toggled.json()["active"] is False


def test_memory_document_is_prefilled_from_existing_memory(client) -> None:
    api, factory = client
    with factory() as session:
        session.add(
            TrainingRule(
                text="不追高，等回调",
                basis="模拟训练场",
                target="preference",
                status="adopted",
            )
        )
        record_note(
            session,
            market="A",
            code="600001",
            name="票1",
            reason="sector",
            text="有色不要",
        )
        record_feedback(
            session,
            market="A",
            code="600001",
            action="dismiss",
            reason="sector",
            industry="工业金属",
        )
        session.commit()

    doc = api.get("/api/preferences/document")
    assert doc.status_code == 200
    body = doc.json()
    assert body["updated_at"] == ""
    content = body["content"]
    assert "训练场规则" in content and "不追高，等回调" in content
    assert "我说过的" in content and "有色不要" in content
    assert "我不碰的行业" in content and "工业金属" in content
    # 预填只是读取时拼出来的，还没保存就不写库
    with factory() as session:
        assert session.scalars(select(MemoryDocument)).all() == []


def test_memory_document_saves_and_overrides_prefill(client) -> None:
    api, factory = client
    saved = api.put("/api/preferences/document", json={"content": "只碰看得懂的公司"})
    assert saved.status_code == 200
    body = saved.json()
    assert body["content"] == "只碰看得懂的公司"
    assert body["updated_at"]

    with factory() as session:
        rows = session.scalars(select(MemoryDocument)).all()
        assert len(rows) == 1
        assert rows[0].content == "只碰看得懂的公司"

    # 保存过一次之后就以保存的内容为准，不再回落到预填
    assert api.get("/api/preferences/document").json()["content"] == "只碰看得懂的公司"
    # 清空也要真的存成空串，不能变回预填
    empty = api.put("/api/preferences/document", json={"content": ""})
    assert empty.status_code == 200
    assert api.get("/api/preferences/document").json()["content"] == ""


def test_memory_document_rejects_too_long(client) -> None:
    api, _factory = client
    response = api.put("/api/preferences/document", json={"content": "字" * 20001})
    assert response.status_code == 400


def test_text_only_correction_is_accepted(client) -> None:
    """只写一句话、不选理由，也要能记下来。

    这是 v1 最容易踩的洞：界面允许只写原话，后端却要求给一个分类理由，
    结果整次纠正被拒——用户说了话，系统什么都没收到。
    """
    api, factory = client
    response = api.post(
        "/api/sentinel/feedback",
        json={
            "market": "HK",
            "code": "02899",
            "name": "紫金矿业",
            "industry": "工业金属",
            "action": "dismiss",
            "text": "这类我一年到头不碰",
            "snapshot": {"pe_percentile_3y": 12.0},
        },
    )
    assert response.status_code == 200
    assert response.json()["reason"] == "other"
    with factory() as session:
        states = session.scalars(select(SentinelFeedback)).all()
        assert len(states) == 1
        assert states[0].reason == "other"
        notes = session.scalars(select(PreferenceNote)).all()
        assert len(notes) == 1
        assert notes[0].text == "这类我一年到头不碰"
        assert notes[0].reason == "other"


def test_text_only_dismissal_hides_the_card_today(client) -> None:
    """说「不对」就要真的生效：这只票今天不再出现，不用等明天重扫。"""
    api, factory = client
    with factory() as session:
        session.add(
            SentinelCandidate(
                scan_date="2026-12-13",
                market="HK",
                code="02899",
                name="紫金矿业",
                industry="工业金属",
                rank=1,
                score=5,
                total=8,
                hits_json="[]",
                snapshot_json="{}",
            )
        )
        session.commit()
    assert len(api.get("/api/sentinel/candidates", params={"market": "HK"}).json()["items"]) == 1

    response = api.post(
        "/api/sentinel/feedback",
        json={
            "market": "HK",
            "code": "02899",
            "name": "紫金矿业",
            "industry": "工业金属",
            "action": "dismiss",
            "text": "这类我一年到头不碰",
        },
    )
    assert response.status_code == 200
    assert api.get("/api/sentinel/candidates", params={"market": "HK"}).json()["items"] == []


def test_dismiss_without_reason_or_text_is_rejected(client) -> None:
    """什么也没说就点「不对」：不收，也不能留下半条记录。"""
    api, factory = client
    response = api.post(
        "/api/sentinel/feedback",
        json={"market": "HK", "code": "02899", "action": "dismiss"},
    )
    assert response.status_code == 400
    with factory() as session:
        assert session.scalars(select(SentinelFeedback)).all() == []
        assert session.scalars(select(PreferenceNote)).all() == []


def test_judgment_is_never_stored_as_a_reason(client) -> None:
    """理由只放事实：「看空」是判断，不能当成理由存下来。"""
    api, factory = client
    response = api.post(
        "/api/sentinel/feedback",
        json={
            "market": "A",
            "code": "600001",
            "action": "dismiss",
            "reason": "看空",
            "text": "这个位置太贵了",
        },
    )
    assert response.status_code == 200
    assert response.json()["reason"] == "other"
    with factory() as session:
        notes = session.scalars(select(PreferenceNote)).all()
        assert notes[0].reason == "other"


def test_signal_correction_does_not_count_as_card_correction() -> None:
    """信号上的纠正没有对应的卡，不能混进纠正率的分母口径里。"""
    factory = _factory()
    with factory() as session:
        _echo_rows(session, 10)
        record_note(
            session,
            market="HK",
            code="00001",
            name="长和",
            text="这类太贵",
            source="signal",
        )
        profile = preference_profile(session)
        assert profile["stats"]["cards_shown"] == 10
        assert profile["stats"]["corrections"] == 0
        note = profile["memories"][0]
        assert note["source"] == "signal"
        # 效果不能照抄候选卡那套：信号上的纠正不动今天的名单
        assert "没动今天的名单" in note["effect"]


def test_weekly_review_keeps_signal_corrections_apart() -> None:
    factory = _factory()
    with factory() as session:
        _echo_rows(session, 10)
        record_note(
            session,
            market="A",
            code="600001",
            name="票1",
            industry="工业金属",
            reason="sector",
            text="有色不要",
        )
        record_note(
            session, market="HK", code="00001", name="长和", text="这类太贵", source="signal"
        )
        text = weekly_review_text(session)
        assert "否了 1 只" in text
        assert "信号上你还纠正过 1 次" in text
        assert "工业金属" in text
        assert "建议" not in text


def test_manual_save_keeps_prefill_and_coalesces_quick_edits(client):
    api, factory = client
    with factory() as session:
        record_note(
            session,
            market="A",
            code="600001",
            name="票1",
            reason="sector",
            text="有色不要",
        )
    prefill = api.get("/api/preferences/document").json()["content"]
    assert "有色不要" in prefill

    first = api.put("/api/preferences/document", json={"content": "新版一"})
    assert first.status_code == 200
    assert first.json()["updated_by"] == "manual"
    assert first.json()["revision_count"] == 2  # 预填 + 新版一

    # 5 分钟内连续编辑合并成同一条历史，不刷一堆版本
    second = api.put("/api/preferences/document", json={"content": "新版二"})
    assert second.json()["revision_count"] == 2
    revisions = api.get("/api/preferences/document/revisions").json()["items"]
    assert [item["source"] for item in revisions] == ["manual", "prefill"]
    assert revisions[0]["preview"] == "新版二"
    assert "有色不要" in revisions[1]["preview"]

    # 超过合并窗口再保存会另起一条历史
    with factory() as session:
        row = session.scalars(
            select(MemoryRevision).where(MemoryRevision.source == "manual")
        ).one()
        row.created_at = datetime(2020, 1, 1, tzinfo=UTC)
        session.commit()
    third = api.put("/api/preferences/document", json={"content": "新版三"})
    assert third.json()["revision_count"] == 3


def test_revision_detail_and_restore_roundtrip(client):
    api, factory = client
    assert api.put("/api/preferences/document", json={"content": "第一版"}).status_code == 200
    with factory() as session:
        row = session.scalars(select(MemoryRevision)).one()
        row.created_at = datetime(2020, 1, 1, tzinfo=UTC)
        old_id = row.id
        session.commit()
    assert api.put("/api/preferences/document", json={"content": "第二版"}).json()[
        "revision_count"
    ] == 2

    items = api.get("/api/preferences/document/revisions").json()["items"]
    assert items[0]["preview"] == "第二版"
    assert "content" not in items[0]
    detail = api.get(f"/api/preferences/document/revisions/{old_id}")
    assert detail.status_code == 200
    assert detail.json()["content"] == "第一版"

    restored = api.post(f"/api/preferences/document/revisions/{old_id}/restore")
    assert restored.status_code == 200
    answer = restored.json()
    assert answer["restored"] is True
    assert answer["content"] == "第一版"
    assert answer["updated_by"] == "restore"
    assert answer["revision_count"] == 3
    assert api.get("/api/preferences/document").json()["content"] == "第一版"

    # 再恢复同一个版本：内容一样，不再加历史
    again = api.post(f"/api/preferences/document/revisions/{old_id}/restore")
    assert again.json()["restored"] is False
    assert again.json()["revision_count"] == 3

    assert api.get("/api/preferences/document/revisions/99999").status_code == 404
    assert api.post("/api/preferences/document/revisions/99999/restore").status_code == 404


def test_memory_refresh_without_key_is_rejected(client, monkeypatch):
    api, _factory = client
    monkeypatch.setattr(web, "settings", replace(web.settings, ark_api_key=""))
    response = api.post("/api/preferences/document/refresh")
    assert response.status_code == 409
    assert "研究模型" in response.json()["detail"]


def test_memory_refresh_endpoint_returns_flat_document(client, monkeypatch):
    api, _factory = client
    seen: list[dict] = []

    def fake_refresh(db, *, settings=None, force=False, client=None):
        seen.append({"force": force})
        doc = save_document(db, "整理后的记忆", source="auto", summary="补了持仓")
        return {
            "updated": True,
            "skipped": "",
            "change_summary": "补了持仓",
            "document": doc,
        }

    monkeypatch.setattr(web, "refresh_memory", fake_refresh)
    response = api.post("/api/preferences/document/refresh")
    assert response.status_code == 200
    body = response.json()
    assert body["updated"] is True
    assert body["content"] == "整理后的记忆"
    assert body["change_summary"] == "补了持仓"
    assert body["updated_by"] == "auto"
    assert seen == [{"force": False}]
