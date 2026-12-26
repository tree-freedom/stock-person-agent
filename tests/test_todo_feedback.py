"""待办页统一反馈：知道了 / 不用了（可选原因与原话）与撤销。

要点：
- today_item / blocker / alert / trigger_event 四类目标都能记一条 todo_feedback；
- 「不用了」带原因或原话时追加 preference_notes(source=todo)，不带时只改状态；
- 单次拒绝不写 sentinel_feedback（不做 30 天屏蔽），也不改选股口径；
- 撤销恢复目标状态、停用关联原话（不删行），且重复撤销不报错；
- 参数不对 400，目标不存在 404。
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from stock_agent import today_feed, web
from stock_agent.database import (
    AgentBlocker,
    Alert,
    AlertAck,
    Base,
    PreferenceNote,
    PriceTrigger,
    Security,
    SentinelFeedback,
    TodayItem,
    TodoFeedback,
    TriggerEvent,
    TriggerEventAck,
    get_db,
)


def _factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'todo-feedback.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture()
def api_client(tmp_path):
    factory = _factory(tmp_path)

    def override_db():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    web.app.dependency_overrides[get_db] = override_db
    try:
        yield TestClient(web.app), factory
    finally:
        web.app.dependency_overrides.clear()


def _security(session) -> Security:
    row = Security(
        market="A",
        code="000333",
        symbol="sz000333",
        name="美的集团",
        industry="家电",
        sector_template="general",
    )
    session.add(row)
    session.commit()
    return row


def _today_item(session, security: Security, **overrides) -> TodayItem:
    now = datetime.now(UTC)
    values = {
        "date": today_feed.current_date(),
        "fingerprint": "opportunity:A:000333",
        "kind": "opportunity",
        "security_id": security.id,
        "ref_type": "candidate",
        "ref_id": None,
        "title": "美的集团",
        "why": "估值低、现金流稳",
        "priority": 4,
        "payload_json": (
            '{"market":"A","code":"000333","name":"美的集团","industry":"家电"}'
        ),
        "status": "active",
        "created_at": now,
        "updated_at": now,
    }
    values.update(overrides)
    row = TodayItem(**values)
    session.add(row)
    session.commit()
    return row


def _blocker(session, security: Security, **overrides) -> AgentBlocker:
    now = datetime.now(UTC)
    values = {
        "plan_id": None,
        "security_id": security.id,
        "kind": "operation",
        "source": "agent",
        "title": "等美的集团三季报确认毛利率",
        "detail": "由你确认，系统不会自动下单",
        "action_hint": "看财报",
        "fingerprint": "agent:op:1",
        "status": "open",
        "created_at": now,
        "updated_at": now,
    }
    values.update(overrides)
    row = AgentBlocker(**values)
    session.add(row)
    session.commit()
    return row


def _alert(session, security: Security, **overrides) -> Alert:
    now = datetime.now(UTC)
    values = {
        "security_id": security.id,
        "document_id": None,
        "fingerprint": "checkpoint:1",
        "level": "important",
        "title": "[判断点] 美的集团：判断点被推翻",
        "body": "毛利率不及预期",
        "sent": False,
        "created_at": now,
    }
    values.update(overrides)
    row = Alert(**values)
    session.add(row)
    session.commit()
    return row


def _trigger_event(session, security: Security) -> TriggerEvent:
    now = datetime.now(UTC)
    trigger = PriceTrigger(
        security_id=security.id,
        direction="at_or_below",
        target_price=60.0,
        status="triggered",
        note="跌到 60 看看",
        base_price=65.0,
        distance_pct=-7.69,
        created_at=now,
    )
    session.add(trigger)
    session.flush()
    event = TriggerEvent(
        trigger_id=trigger.id,
        security_id=security.id,
        fingerprint="event:1",
        observed_price=59.8,
        target_price=60.0,
        direction="at_or_below",
        title="美的集团到价提醒",
        body="现价 59.80 触发 ≤ 60.00",
        sent=False,
        created_at=now,
    )
    session.add(event)
    session.commit()
    return event


def test_today_item_dismiss_records_feedback_note_and_undo(api_client) -> None:
    api, factory = api_client
    with factory() as session:
        sec = _security(session)
        item = _today_item(session, sec)
        item_id = item.id

    response = api.post(
        "/api/todo/feedback",
        json={
            "target_type": "today_item",
            "target_id": item_id,
            "action": "dismissed",
            "reason": "small",
            "text": "太小了，不好动手",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["target_type"] == "today_item"
    assert body["target_kind"] == "opportunity"
    assert body["action"] == "dismissed"
    assert body["reason"] == "small"
    assert body["reason_label"] == "太小不好动手"
    assert body["text"] == "太小了，不好动手"
    assert body["note_id"] is not None
    assert body["active"] is True
    feedback_id = body["id"]

    with factory() as session:
        item = session.get(TodayItem, item_id)
        assert item.status == "dismissed"
        assert item.handled_at is not None
        row = session.scalars(select(TodoFeedback)).one()
        assert row.source == "todo"
        assert row.market == "A"
        assert row.code == "000333"
        assert row.name == "美的集团"
        assert "估值低、现金流稳" in row.snapshot_json
        notes = session.scalars(select(PreferenceNote)).all()
        assert len(notes) == 1
        assert notes[0].source == "todo"
        assert notes[0].active is True
        assert notes[0].reason == "small"
        assert notes[0].text == "太小了，不好动手"
        assert "target_type" in notes[0].snapshot_json
        # 单次拒绝只影响当前待办：不写 30 天屏蔽
        assert session.scalars(select(SentinelFeedback)).all() == []

    assert api.get("/api/dashboard").json()["today_items"] == []

    undone = api.post(f"/api/todo/feedback/{feedback_id}/undo")
    assert undone.status_code == 200
    assert undone.json()["ok"] is True
    assert undone.json()["restored"] is True
    assert undone.json()["feedback"]["active"] is False

    with factory() as session:
        assert session.get(TodayItem, item_id).status == "active"
        assert session.get(TodayItem, item_id).handled_at is None
        assert session.scalars(select(TodoFeedback)).one().active is False
        assert session.scalars(select(PreferenceNote)).one().active is False
        # 停用不是删除
        assert session.scalars(select(PreferenceNote)).all()

    assert len(api.get("/api/dashboard").json()["today_items"]) == 1

    again = api.post(f"/api/todo/feedback/{feedback_id}/undo")
    assert again.status_code == 200
    assert again.json()["restored"] is False


def test_dismiss_without_reason_or_text_only_changes_status(api_client) -> None:
    api, factory = api_client
    with factory() as session:
        sec = _security(session)
        item = _today_item(session, sec)
        item_id = item.id

    response = api.post(
        "/api/todo/feedback",
        json={"target_type": "today_item", "target_id": item_id, "action": "dismissed"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["reason"] == ""
    assert body["text"] == ""
    assert body["note_id"] is None
    with factory() as session:
        assert session.get(TodayItem, item_id).status == "dismissed"
        assert session.scalars(select(TodoFeedback)).one().action == "dismissed"
        assert session.scalars(select(PreferenceNote)).all() == []


def test_blocker_dismiss_and_handled_undo(api_client) -> None:
    api, factory = api_client
    with factory() as session:
        sec = _security(session)
        blocker = _blocker(session, sec)
        blocker_id = blocker.id

    dismissed = api.post(
        "/api/todo/feedback",
        json={
            "target_type": "blocker",
            "target_id": blocker_id,
            "action": "dismissed",
            "reason": "disagree",
            "text": "这个操作意见我不认同",
        },
    )
    assert dismissed.status_code == 200
    body = dismissed.json()
    assert body["target_kind"] == "operation"
    assert body["reason_label"] == "判断不认同"
    feedback_id = body["id"]
    with factory() as session:
        assert session.get(AgentBlocker, blocker_id).status == "dismissed"
        note = session.scalars(select(PreferenceNote)).one()
        assert note.source == "todo"
        assert note.name == "美的集团"
        assert note.reason == "disagree"
    assert api.get("/api/plans").json()["blockers"] == []

    undone = api.post(f"/api/todo/feedback/{feedback_id}/undo")
    assert undone.status_code == 200
    assert undone.json()["restored"] is True
    with factory() as session:
        blocker = session.get(AgentBlocker, blocker_id)
        assert blocker.status == "open"
        assert blocker.resolved_at is None

    handled = api.post(
        "/api/todo/feedback",
        json={"target_type": "blocker", "target_id": blocker_id, "action": "handled"},
    )
    assert handled.status_code == 200
    assert handled.json()["action"] == "handled"
    assert handled.json()["reason"] == ""
    with factory() as session:
        assert session.get(AgentBlocker, blocker_id).status == "done"

    undone = api.post(f"/api/todo/feedback/{handled.json()['id']}/undo")
    assert undone.status_code == 200
    with factory() as session:
        assert session.get(AgentBlocker, blocker_id).status == "open"


def test_alert_and_trigger_event_feedback_and_undo(api_client) -> None:
    api, factory = api_client
    with factory() as session:
        sec = _security(session)
        alert = _alert(session, sec)
        event = _trigger_event(session, sec)
        alert_id = alert.id
        event_id = event.id

    alert_resp = api.post(
        "/api/todo/feedback",
        json={
            "target_type": "alert",
            "target_id": alert_id,
            "action": "dismissed",
            "reason": "later",
            "text": "等财报出来再看",
        },
    )
    assert alert_resp.status_code == 200
    assert alert_resp.json()["target_kind"] == "checkpoint"
    assert alert_resp.json()["reason_label"] == "先放放"
    with factory() as session:
        assert session.get(AlertAck, alert_id) is not None
        note = session.scalars(select(PreferenceNote)).one()
        assert note.reason == "later"
        assert note.text == "等财报出来再看"
        assert note.snapshot_json

    undone = api.post(f"/api/todo/feedback/{alert_resp.json()['id']}/undo")
    assert undone.status_code == 200
    assert undone.json()["restored"] is True
    with factory() as session:
        assert session.get(AlertAck, alert_id) is None
        assert session.scalars(select(PreferenceNote)).one().active is False

    event_resp = api.post(
        "/api/todo/feedback",
        json={
            "target_type": "trigger_event",
            "target_id": event_id,
            "action": "dismissed",
            "reason": "done",
            "text": "已经手动处理过了",
        },
    )
    assert event_resp.status_code == 200
    assert event_resp.json()["target_kind"] == "trigger"
    assert event_resp.json()["reason_label"] == "已经处理过了"
    with factory() as session:
        assert session.get(TriggerEventAck, event_id) is not None
        assert len(session.scalars(select(PreferenceNote)).all()) == 2

    undone = api.post(f"/api/todo/feedback/{event_resp.json()['id']}/undo")
    assert undone.status_code == 200
    with factory() as session:
        assert session.get(TriggerEventAck, event_id) is None


def test_todo_feedback_validation_and_text_only_reason(api_client) -> None:
    api, factory = api_client
    with factory() as session:
        sec = _security(session)
        alert = _alert(
            session,
            sec,
            fingerprint="valuation:1",
            title="美的集团估值信号",
            body="PE 分位低于 20%",
        )
        alert_id = alert.id

    assert (
        api.post(
            "/api/todo/feedback",
            json={"target_type": "unknown", "target_id": alert_id, "action": "handled"},
        ).status_code
        == 400
    )
    assert (
        api.post(
            "/api/todo/feedback",
            json={"target_type": "alert", "target_id": alert_id, "action": "bad"},
        ).status_code
        == 400
    )
    assert (
        api.post(
            "/api/todo/feedback",
            json={"target_type": "alert", "target_id": 9999, "action": "handled"},
        ).status_code
        == 404
    )
    assert (
        api.post(
            "/api/todo/feedback",
            json={
                "target_type": "alert",
                "target_id": alert_id,
                "action": "dismissed",
                "reason": "不存在的理由",
            },
        ).status_code
        == 400
    )

    text_only = api.post(
        "/api/todo/feedback",
        json={
            "target_type": "alert",
            "target_id": alert_id,
            "action": "dismissed",
            "reason": "不存在的理由",
            "text": "这条先不管",
        },
    )
    assert text_only.status_code == 200
    assert text_only.json()["reason"] == "other"
    assert text_only.json()["text"] == "这条先不管"
    with factory() as session:
        row = session.scalars(select(TodoFeedback)).one()
        assert row.target_kind == "valuation"
        note = session.scalars(select(PreferenceNote)).one()
        assert note.reason == "other"
        assert note.text == "这条先不管"
