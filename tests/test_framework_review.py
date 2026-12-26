"""用户框架迭代 3：确定性建议引擎 + 确认闭环的测试。

要点：
- 样本门槛：口径建议同因 ≥3 次 / 30 天内；训练场草案沿用 ≥20 笔 / ≥8 只；引擎 ≤3 条、候选 ≤5 条；
- 建议只是读：GET 不改任何真源、不升版；只有 POST adopt 才改并升版；
- 采纳走既有机制（口径改值+重扫 / 训练规则采纳 / 写偏好原话），不要记住（冷却 / 状态）；
- 每条建议带 evidence / 事件编号；事件写失败不影响动作；已处理 / 已失效 404。
"""

from __future__ import annotations

import json
from datetime import UTC, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import framework_events, framework_review, web
from stock_agent.criteria import list_criteria, seed_defaults, update_criterion
from stock_agent.database import (
    AssistantConversation,
    AssistantMessage,
    Base,
    Criterion,
    FrameworkCandidate,
    FrameworkEvent,
    FrameworkSuggestionDismissal,
    FrameworkVersion,
    PreferenceNote,
    SentinelFeedback,
    Trade,
    TrainingRule,
    get_db,
    utcnow,
)


@pytest.fixture
def factory() -> sessionmaker:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@pytest.fixture
def client(factory: sessionmaker) -> TestClient:
    def override_db():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    web.app.dependency_overrides[get_db] = override_db
    try:
        yield TestClient(web.app)
    finally:
        web.app.dependency_overrides.pop(get_db, None)


@pytest.fixture(autouse=True)
def fake_rescan(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []

    def _fake(markets=("A", "HK"), limit=50, scan_date=""):
        calls.append(tuple(markets))
        return {"started": False, "queued": False}

    monkeypatch.setattr(framework_review, "request_rescan", _fake)
    return calls


def _liquid(session) -> Criterion:
    return next(row for row in list_criteria(session) if row.tag_key == "liquid")


def _add_feedback(
    session, count: int, *, reason: str = "small", days_ago: int = 0, offset: int = 0
) -> None:
    now = utcnow()
    rows = []
    for index in range(count):
        row = SentinelFeedback(
            market="A",
            code=f"6000{offset + index:02d}",
            name=f"测试票{offset + index}",
            industry="测试行业",
            action="dismiss",
            reason=reason,
            scan_date="2026-12-16",
        )
        row.updated_at = now - timedelta(days=days_ago)
        row.created_at = now - timedelta(days=days_ago)
        rows.append(row)
    session.add_all(rows)
    session.commit()


def _add_assistant_message(session) -> tuple[int, int]:
    conversation = AssistantConversation(title="测试对话")
    session.add(conversation)
    session.flush()
    message = AssistantMessage(
        conversation_id=conversation.id,
        role="assistant",
        content="依据框架回答。",
        sources_json='["我的框架 v1"]',
        model="test-model",
    )
    session.add(message)
    session.commit()
    return conversation.id, message.id


def _aware(value):
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def test_criteria_suggestion_requires_sample_and_does_not_change_truth(
    factory: sessionmaker, client: TestClient
) -> None:
    with factory() as session:
        seed_defaults(session)
        liquid = _liquid(session)
        liquid_id = liquid.id
        liquid_value = liquid.value
    first = client.get("/api/framework").json()
    assert first["version"] == 1
    assert first["suggestions"] == []
    assert first["candidates"] == []

    with factory() as session:
        _add_feedback(session, 2)
    assert client.get("/api/framework").json()["suggestions"] == []

    with factory() as session:
        _add_feedback(session, 1, offset=2)
    body = client.get("/api/framework").json()
    assert body["version"] == 1
    assert body["digest"] == first["digest"]
    items = body["suggestions"]
    assert len(items) == 1
    item = items[0]
    assert item["id"] == "criteria:liquid:100000000"
    assert item["source"] == "criteria"
    assert item["source_label"] == "口径建议"
    assert "日成交额达标" in item["title"] and "1 亿" in item["title"]
    assert "太小不好动手" in item["detail"]
    assert "3 次" in item["sample"]
    assert "重扫" in item["effect"]
    assert len(item["evidence"]) == 3
    assert any("测试票0" in line for line in item["evidence"])
    assert item["event_ids"] == []

    # 建议只是读：真源没被改，版本没升
    with factory() as session:
        assert session.get(Criterion, liquid_id).value == liquid_value
        assert session.scalar(select(func.count()).select_from(PreferenceNote)) == 0
        assert session.scalar(select(func.count()).select_from(TrainingRule)) == 0
        assert session.scalar(select(func.count()).select_from(FrameworkVersion)) == 1
        assert (
            session.scalar(select(func.count()).select_from(FrameworkSuggestionDismissal)) == 0
        )
    criteria_body = client.get("/api/criteria").json()
    assert len(criteria_body["suggestions"]) == 1
    assert criteria_body["suggestions"][0]["id"] == "criteria:liquid:100000000"
    assert criteria_body["suggestions"][0]["tag_key"] == "liquid"


def test_criteria_suggestion_window_and_value_gate(
    factory: sessionmaker, client: TestClient
) -> None:
    with factory() as session:
        seed_defaults(session)
        _add_feedback(session, 3, days_ago=31)
    assert client.get("/api/framework").json()["suggestions"] == []

    with factory() as session:
        _add_feedback(session, 3, offset=10)
        liquid = _liquid(session)
        update_criterion(session, liquid.id, value=1e8)
    assert client.get("/api/framework").json()["suggestions"] == []


def test_adopt_criteria_suggestion_updates_criterion_rescans_and_bumps_version(
    factory: sessionmaker, client: TestClient, fake_rescan: list[tuple[str, ...]]
) -> None:
    with factory() as session:
        seed_defaults(session)
        _add_feedback(session, 3)
        liquid_id = _liquid(session).id
    before = client.get("/api/framework").json()
    assert len(before["suggestions"]) == 1
    response = client.post(
        "/api/framework/suggestions/criteria:liquid:100000000/adopt"
    )
    assert response.status_code == 200
    after = response.json()
    assert after["version"] == 2
    assert after["digest"] != before["digest"]
    assert after["suggestions"] == []
    assert fake_rescan and set(fake_rescan[0]) == {"A", "HK"}
    with factory() as session:
        liquid = session.get(Criterion, liquid_id)
        assert liquid is not None and liquid.value == 1e8
        event = session.scalars(
            select(FrameworkEvent).order_by(FrameworkEvent.id.desc()).limit(1)
        ).first()
        assert event is not None
        assert event.kind == "criterion_change"
        assert event.title == "改口径：日成交额达标"
        assert event.ref_id == liquid_id
        assert event.framework_version == 2
        detail = json.loads(event.detail_json)
        assert detail["value"] == 1e8
        assert detail["before"]["value"] == 5e7
    again = client.post(
        "/api/framework/suggestions/criteria:liquid:100000000/adopt"
    )
    assert again.status_code == 404
    assert client.post("/api/framework/suggestions/nope:1/adopt").status_code == 404


def test_dismiss_criteria_suggestion_sets_30_day_cooldown(
    factory: sessionmaker, client: TestClient
) -> None:
    with factory() as session:
        seed_defaults(session)
        _add_feedback(session, 3)
    before = client.get("/api/framework").json()
    assert len(before["suggestions"]) == 1
    response = client.post(
        "/api/framework/suggestions/criteria:liquid:100000000/dismiss"
    )
    assert response.status_code == 200
    data = response.json()
    assert data["version"] == before["version"]
    assert data["digest"] == before["digest"]
    assert data["suggestions"] == []
    assert client.get("/api/criteria").json()["suggestions"] == []
    with factory() as session:
        rows = session.scalars(select(FrameworkSuggestionDismissal)).all()
        assert len(rows) == 1
        row = rows[0]
        assert row.fingerprint == "criteria:liquid:100000000"
        assert row.source == "criteria"
        gap = _aware(row.cooldown_until) - _aware(row.dismissed_at)
        assert timedelta(days=29) < gap <= timedelta(days=30)
        event = session.scalars(
            select(FrameworkEvent).order_by(FrameworkEvent.id.desc()).limit(1)
        ).first()
        assert event is not None
        assert event.kind == "suggestion_dismiss"
        assert event.ref_type == "framework_suggestion"
        detail = json.loads(event.detail_json)
        assert detail["fingerprint"] == "criteria:liquid:100000000"
    blocked = client.post(
        "/api/framework/suggestions/criteria:liquid:100000000/dismiss"
    )
    assert blocked.status_code == 404
    # 冷却过期后重新出现，再点不要会更新同一行
    with factory() as session:
        row = session.scalars(select(FrameworkSuggestionDismissal)).first()
        assert row is not None
        row.cooldown_until = utcnow() - timedelta(days=1)
        session.commit()
    again = client.get("/api/framework").json()
    assert [item["id"] for item in again["suggestions"]] == [
        "criteria:liquid:100000000"
    ]
    second = client.post(
        "/api/framework/suggestions/criteria:liquid:100000000/dismiss"
    )
    assert second.status_code == 200
    with factory() as session:
        assert (
            session.scalar(select(func.count()).select_from(FrameworkSuggestionDismissal))
            == 1
        )


def test_real_training_rule_uses_real_sample_label(factory: sessionmaker) -> None:
    with factory() as session:
        session.add_all(
            [
                Trade(
                    market="A", code="600519", name="贵州茅台", side="buy",
                    trade_date="2026-01-05", shares=100, price=10, account="real",
                ),
                Trade(
                    market="A", code="600519", name="贵州茅台", side="buy",
                    trade_date="2026-01-06", shares=100, price=10, account="real",
                ),
                Trade(
                    market="A", code="000001", name="平安银行", side="buy",
                    trade_date="2026-01-07", shares=100, price=10, account="real",
                ),
            ]
        )
        rule = TrainingRule(
            text="",
            basis="实盘里多数卖出持有超过一个月",
            target="preference",
            status="pending",
            source="real",
        )
        session.add(rule)
        session.commit()
        items = framework_review.list_suggestions(session)
        item = next(entry for entry in items if entry["id"] == f"training:{rule.id}")
    assert item["title"] == "实盘规则草案"
    assert item["sample"] == "实盘样本 3/20 笔 · 2/8 只"


def test_training_suggestions_unified_cap_and_actions(
    factory: sessionmaker, client: TestClient, fake_rescan: list[tuple[str, ...]]
) -> None:
    with factory() as session:
        seed_defaults(session)
        liquid = _liquid(session)
        liquid_id = liquid.id
        rule_pref = TrainingRule(
            text="只在 PE 三年分位低于 30% 时买入",
            basis="模拟交易里低分位买入占多数",
            target="preference",
            evidence_json='["买入 14 笔 PE 分位 < 30", "样本 24 笔 / 9 只"]',
            status="pending",
        )
        rule_crit = TrainingRule(
            text="把日成交额门槛提到 1 亿",
            basis="流动性标签样本偏少",
            target="criterion",
            criterion_id=liquid_id,
            suggested_value=1e8,
            evidence_json='["模拟成交额分布"]',
            status="pending",
        )
        rule_extra = TrainingRule(
            text="第三条待确认草案", basis="", target="preference", status="pending"
        )
        rule_fourth = TrainingRule(
            text="第四条待确认草案", basis="", target="preference", status="pending"
        )
        session.add_all([rule_pref, rule_crit, rule_extra, rule_fourth])
        session.commit()
        pref_id, crit_rule_id, extra_id = rule_pref.id, rule_crit.id, rule_extra.id
    with factory() as session:
        _add_feedback(session, 3)
    data = client.get("/api/framework").json()
    engine_items = [item for item in data["suggestions"] if item["source"] != "candidate"]
    assert len(engine_items) == 3
    assert [item["source"] for item in engine_items] == [
        "criteria",
        "training",
        "training",
    ]
    assert [item["id"] for item in engine_items[1:]] == [
        f"training:{pref_id}",
        f"training:{crit_rule_id}",
    ]
    first_training = engine_items[1]
    assert first_training["source_label"] == "训练场草案"
    assert first_training["title"] == "只在 PE 三年分位低于 30% 时买入"
    assert "记进记忆" in first_training["detail"]
    assert "模拟样本 0/20 笔 · 0/8 只" in first_training["sample"]
    assert any("低分位买入" in line for line in first_training["evidence"])
    assert first_training["event_ids"] == []
    crit_training = engine_items[2]
    assert "改口径「日成交额达标」" in crit_training["detail"]
    assert "5000 万 → 1 亿" in crit_training["detail"]
    assert "e+" not in crit_training["detail"]
    before_version = data["version"]
    response = client.post(
        f"/api/framework/suggestions/training:{crit_rule_id}/adopt"
    )
    assert response.status_code == 200
    after = response.json()
    assert after["version"] == before_version + 1
    assert fake_rescan and set(fake_rescan[-1]) == {"A", "HK"}
    with factory() as session:
        criterion = session.get(Criterion, liquid_id)
        assert criterion is not None and criterion.value == 1e8
        rule = session.get(TrainingRule, crit_rule_id)
        assert rule is not None and rule.status == "adopted" and rule.decided_at is not None
        event = session.scalars(
            select(FrameworkEvent).order_by(FrameworkEvent.id.desc()).limit(1)
        ).first()
        assert event is not None
        assert event.kind == "rule_adopt" and event.ref_id == crit_rule_id
    ids_after = [item["id"] for item in after["suggestions"]]
    assert f"training:{crit_rule_id}" not in ids_after
    assert f"training:{extra_id}" in ids_after
    version_before = after["version"]
    dismiss = client.post(
        f"/api/framework/suggestions/training:{pref_id}/dismiss"
    )
    assert dismiss.status_code == 200
    dismissed = dismiss.json()
    assert dismissed["version"] == version_before
    assert f"training:{pref_id}" not in [item["id"] for item in dismissed["suggestions"]]
    with factory() as session:
        rule = session.get(TrainingRule, pref_id)
        assert rule is not None and rule.status == "dismissed"
        event = session.scalars(
            select(FrameworkEvent).order_by(FrameworkEvent.id.desc()).limit(1)
        ).first()
        assert event is not None
        assert event.kind == "rule_dismiss"
        detail = json.loads(event.detail_json)
        assert detail["was_adopted"] is False
    assert (
        client.post(f"/api/framework/suggestions/training:{pref_id}/adopt").status_code
        == 404
    )


def test_adopt_training_preference_rule_bumps_version(
    factory: sessionmaker, client: TestClient
) -> None:
    with factory() as session:
        seed_defaults(session)
        rule = TrainingRule(
            text="单只不超过总仓位 20%",
            basis="模拟持仓集中度",
            target="preference",
            evidence_json="[]",
            status="pending",
        )
        session.add(rule)
        session.commit()
        rule_id = rule.id
    before = client.get("/api/framework").json()
    assert [item["id"] for item in before["suggestions"]] == [f"training:{rule_id}"]
    response = client.post(
        f"/api/framework/suggestions/training:{rule_id}/adopt"
    )
    assert response.status_code == 200
    after = response.json()
    assert after["version"] == before["version"] + 1
    assert after["suggestions"] == []
    discipline = next(layer for layer in after["layers"] if layer["key"] == "discipline")
    assert f"training:{rule_id}" in [item["id"] for item in discipline["items"]]


def test_candidate_suggestion_adopt_and_dismiss(
    factory: sessionmaker, client: TestClient
) -> None:
    with factory() as session:
        seed_defaults(session)
        conv_id, msg_id = _add_assistant_message(session)
    first = client.post(
        f"/api/assistant/messages/{msg_id}/candidate",
        json={"text": "我只做看得懂的生意"},
    )
    assert first.status_code == 200
    candidate_id = first.json()["id"]
    before = client.get("/api/framework").json()
    assert before["version"] == 1
    items = before["suggestions"]
    assert len(items) == 1
    item = items[0]
    assert item["id"] == f"candidate:{candidate_id}"
    assert item["source"] == "candidate"
    assert item["source_label"] == "助理候选"
    assert item["title"] == "我只做看得懂的生意"
    assert "不设样本门槛" in item["sample"]
    assert "边界与沟通" in item["effect"]
    assert any(
        f"会话 #{conv_id}" in line and f"消息 #{msg_id}" in line
        for line in item["evidence"]
    )
    with factory() as session:
        saved_event = session.scalars(
            select(FrameworkEvent).where(FrameworkEvent.kind == "framework_candidate")
        ).first()
        assert saved_event is not None
        assert item["event_ids"] == [saved_event.id]
    response = client.post(
        f"/api/framework/suggestions/candidate:{candidate_id}/adopt"
    )
    assert response.status_code == 200
    after = response.json()
    assert after["version"] == 2
    assert after["suggestions"] == []
    boundary = next(layer for layer in after["layers"] if layer["key"] == "boundaries")
    assert boundary["count"] == 1
    assert boundary["items"][0]["detail"] == "我只做看得懂的生意"
    with factory() as session:
        notes = session.scalars(select(PreferenceNote)).all()
        assert len(notes) == 1
        assert notes[0].active is True and notes[0].source == "assistant"
        assert json.loads(notes[0].snapshot_json)["candidate_id"] == candidate_id
        candidate = session.get(FrameworkCandidate, candidate_id)
        assert candidate is not None and candidate.status == "adopted"
        assert candidate.decided_at is not None
        event = session.scalars(
            select(FrameworkEvent).order_by(FrameworkEvent.id.desc()).limit(1)
        ).first()
        assert event is not None
        assert event.kind == "candidate_adopt"
        assert event.ref_type == "framework_candidate" and event.ref_id == candidate_id
        assert json.loads(event.detail_json)["note_id"] == notes[0].id
    assert (
        client.post(f"/api/framework/suggestions/candidate:{candidate_id}/adopt").status_code
        == 404
    )

    with factory() as session:
        _, msg2 = _add_assistant_message(session)
    second = client.post(
        f"/api/assistant/messages/{msg2}/candidate",
        json={"text": "不碰自己看不懂的行业"},
    )
    candidate2 = second.json()["id"]
    version_before = after["version"]
    dismiss = client.post(
        f"/api/framework/suggestions/candidate:{candidate2}/dismiss"
    )
    assert dismiss.status_code == 200
    dismissed = dismiss.json()
    assert dismissed["version"] == version_before
    assert dismissed["suggestions"] == []
    with factory() as session:
        row = session.get(FrameworkCandidate, candidate2)
        assert row is not None and row.status == "dismissed"
        assert row.decided_at is not None
        assert session.scalar(select(func.count()).select_from(PreferenceNote)) == 1
        event = session.scalars(
            select(FrameworkEvent).order_by(FrameworkEvent.id.desc()).limit(1)
        ).first()
        assert event is not None and event.kind == "candidate_dismiss"
    assert (
        client.post(f"/api/framework/suggestions/candidate:{candidate2}/dismiss").status_code
        == 404
    )


def test_candidate_list_limited_to_five_newest_first(
    factory: sessionmaker, client: TestClient
) -> None:
    with factory() as session:
        seed_defaults(session)
    candidate_ids: list[int] = []
    for index in range(6):
        with factory() as session:
            _, msg_id = _add_assistant_message(session)
        response = client.post(
            f"/api/assistant/messages/{msg_id}/candidate",
            json={"text": f"候选 {index}"},
        )
        assert response.status_code == 200
        candidate_ids.append(response.json()["id"])
    data = client.get("/api/framework").json()
    items = [item for item in data["suggestions"] if item["source"] == "candidate"]
    assert len(items) == 5
    assert [item["id"] for item in items] == [
        f"candidate:{cid}" for cid in reversed(candidate_ids[1:])
    ]


def test_event_failure_does_not_break_adopt(
    factory: sessionmaker, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    with factory() as session:
        seed_defaults(session)
        _add_feedback(session, 3)
        liquid_id = _liquid(session).id
    before = client.get("/api/framework").json()
    assert len(before["suggestions"]) == 1

    def boom(*args, **kwargs):
        raise RuntimeError("事件写失败")

    monkeypatch.setattr(framework_events, "record_event", boom)
    response = client.post(
        "/api/framework/suggestions/criteria:liquid:100000000/adopt"
    )
    assert response.status_code == 200
    after = response.json()
    assert after["version"] == before["version"] + 1
    assert after["suggestions"] == []
    with factory() as session:
        assert session.get(Criterion, liquid_id).value == 1e8
        assert session.scalar(select(func.count()).select_from(FrameworkEvent)) == 0
