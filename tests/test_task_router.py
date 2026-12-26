"""确定性触发路由器：事件命中规则直接建任务、来源、指纹去重与冷却期。"""

from __future__ import annotations

import json
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import kernel, task_router
from stock_agent.config import get_settings
from stock_agent.database import (
    AgentTask,
    AgentTaskTrigger,
    Alert,
    AlertAck,
    AppSetting,
    Base,
    Security,
    TriggerEvent,
    TriggerEventAck,
    ensure_schema,
)

NOW = datetime(2026, 12, 23, 6, 0, tzinfo=UTC)


@pytest.fixture()
def factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'router.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _settings(**extra):
    base = replace(
        get_settings(),
        ark_api_key="test-key",
        feishu_webhook_url="",
        enable_kernel=True,
        kernel_max_wakes_per_day=3,
        kernel_max_tool_rounds=4,
        kernel_max_tasks_per_tick=2,
        kernel_max_queued_tasks=4,
        kernel_idle_minutes=30,
        kernel_min_wake_minutes=10,
        kernel_max_wake_minutes=240,
    )
    return replace(base, **extra) if extra else base


@pytest.fixture()
def patched(factory, monkeypatch):
    settings = _settings()
    monkeypatch.setattr(kernel, "SessionLocal", factory)
    monkeypatch.setattr(kernel, "get_settings", lambda: settings)
    return factory, settings


def _security(db, *, market="A", code="600519", name="贵州茅台") -> Security:
    row = Security(
        market=market,
        code=code,
        symbol=("sh" if market == "A" else "hk") + code,
        name=name,
        industry="白酒",
        sector_template="general",
    )
    db.add(row)
    db.flush()
    return row


def _set_since(factory, moment: datetime) -> None:
    with factory() as db:
        db.merge(
            AppSetting(
                key=task_router.STATE_KEY,
                value=json.dumps({"since": moment.isoformat()}),
            )
        )
        db.commit()


def _add_alert(
    db,
    security_id: int,
    *,
    created_at: datetime,
    fingerprint: str = "sig-1",
    title: str = "[估值] 贵州茅台（600519.SH）：PE 三年分位 25.0% → 18.0%",
    body: str = (
        "- 触发：PE 三年分位从 25.0% 降到 18.0%\n"
        "- 你的线：30.0%（你历史买入的分位中位数）"
    ),
    document_id: int | None = None,
) -> Alert:
    row = Alert(
        security_id=security_id,
        document_id=document_id,
        fingerprint=fingerprint,
        level="important",
        title=title,
        body=body,
        created_at=created_at,
    )
    db.add(row)
    db.flush()
    return row


def _add_trigger_event(
    db,
    security_id: int,
    *,
    created_at: datetime,
    fingerprint: str = "evt-1",
    trigger_id: int = 7,
    title: str = "[到价] 贵州茅台：1380.00 触发 1400.00",
) -> TriggerEvent:
    row = TriggerEvent(
        trigger_id=trigger_id,
        security_id=security_id,
        fingerprint=fingerprint,
        observed_price=1380.0,
        target_price=1400.0,
        direction="at_or_below",
        title=title,
        body="- 触发：现价 1380.00，跌至目标价 1400.00",
        created_at=created_at,
    )
    db.add(row)
    db.flush()
    return row


def test_first_scan_records_baseline_without_backfilling(patched) -> None:
    factory, settings = patched
    old = NOW - timedelta(days=2)
    with factory() as db:
        security = _security(db)
        _add_alert(db, security.id, created_at=old, fingerprint="sig-old")
        _add_trigger_event(db, security.id, created_at=old, fingerprint="evt-old")
        db.commit()
    summary = task_router.scan(settings, now=NOW)
    assert summary["baseline"] is True
    assert summary["created"] == 0
    with factory() as db:
        assert db.scalars(select(AgentTask)).all() == []
        assert db.scalars(select(AgentTaskTrigger)).all() == []
        state = db.get(AppSetting, task_router.STATE_KEY)
        assert json.loads(state.value)["since"] == NOW.isoformat()
        security = db.scalars(select(Security)).one()
        _add_alert(
            db,
            security.id,
            created_at=NOW + timedelta(minutes=1),
            fingerprint="sig-new",
        )
        db.commit()
    later = task_router.scan(settings, now=NOW + timedelta(minutes=2))
    assert later["baseline"] is False
    assert later["created"] == 1
    with factory() as db:
        task = db.scalars(select(AgentTask)).one()
        assert task.source == "valuation_signal"


def test_valuation_signal_creates_task_with_source_and_fingerprint(patched) -> None:
    factory, settings = patched
    _set_since(factory, NOW - timedelta(hours=1))
    with factory() as db:
        security = _security(db)
        alert = _add_alert(
            db,
            security.id,
            created_at=NOW - timedelta(minutes=5),
            fingerprint="sig-abc",
        )
        db.commit()
        alert_id, security_id = alert.id, security.id
    summary = task_router.scan(settings, now=NOW)
    assert summary["created"] == 1
    with factory() as db:
        task = db.scalars(select(AgentTask)).one()
        assert task.kind == "deep_research"
        assert task.status == "queued"
        assert task.priority == 60
        assert task.created_by == "router"
        assert task.source == "valuation_signal"
        assert task.fingerprint == "valuation_signal:sig-abc"
        assert task.payload == json.dumps({"security_id": security_id})
        assert task.title == "深度研究：贵州茅台（估值信号触发）"
        assert "估值信号触发" in task.reason
        assert "PE 三年分位 25.0% → 18.0%" in task.reason
        assert task.due_at is None
        payload = kernel._task_json(task)
        assert payload["source"] == "valuation_signal"
        assert payload["source_label"] == "估值信号"
        row = db.scalars(select(AgentTaskTrigger)).one()
        assert (row.rule, row.outcome, row.task_id) == (
            "valuation_signal",
            "created",
            task.id,
        )
        assert row.event_ref == f"alert:{alert_id}"
        assert row.target == f"deep_research:{security_id}"


def test_price_trigger_creates_task(patched) -> None:
    factory, settings = patched
    _set_since(factory, NOW - timedelta(hours=1))
    with factory() as db:
        security = _security(db)
        event = _add_trigger_event(
            db,
            security.id,
            created_at=NOW - timedelta(minutes=5),
            fingerprint="evt-abc",
            trigger_id=7,
        )
        db.commit()
        event_id = event.id
    summary = task_router.scan(settings, now=NOW)
    assert summary["created"] == 1
    with factory() as db:
        task = db.scalars(select(AgentTask)).one()
        assert task.priority == 50
        assert task.source == "price_trigger"
        assert task.fingerprint == "price_trigger:7:evt-abc"
        assert task.title == "深度研究：贵州茅台（到价触发）"
        assert "到价事件触发：[到价] 贵州茅台：1380.00 触发 1400.00" in task.reason
        row = db.scalars(select(AgentTaskTrigger)).one()
        assert row.rule == "price_trigger"
        assert row.event_ref == f"trigger_event:{event_id}"
        assert row.outcome == "created"


def test_same_fingerprint_is_processed_once(patched) -> None:
    factory, settings = patched
    _set_since(factory, NOW - timedelta(hours=1))
    with factory() as db:
        security = _security(db)
        _add_alert(
            db,
            security.id,
            created_at=NOW - timedelta(minutes=5),
            fingerprint="sig-dup",
        )
        db.commit()
    assert task_router.scan(settings, now=NOW)["created"] == 1
    with factory() as db:
        task = db.scalars(select(AgentTask)).one()
        task.status = "done"
        task.finished_at = NOW
        db.commit()
    again = task_router.scan(settings, now=NOW + timedelta(minutes=1))
    assert again["seen"] == 1
    assert again["created"] == 0
    with factory() as db:
        assert len(db.scalars(select(AgentTask)).all()) == 1
        assert len(db.scalars(select(AgentTaskTrigger)).all()) == 1


def test_active_task_marks_duplicate(patched) -> None:
    factory, settings = patched
    _set_since(factory, NOW - timedelta(hours=1))
    with factory() as db:
        security = _security(db)
        existing = kernel.create_task(
            db,
            title="模型排的深研",
            kind="deep_research",
            reason="模型安排",
            payload={"security_id": security.id},
            due_at=NOW + timedelta(hours=1),
            created_by="agent",
        )
        _add_alert(
            db,
            security.id,
            created_at=NOW - timedelta(minutes=5),
            fingerprint="sig-dup2",
        )
        db.commit()
        existing_id = existing.id
    summary = task_router.scan(settings, now=NOW)
    assert summary["duplicate"] == 1
    assert summary["created"] == 0
    with factory() as db:
        assert len(db.scalars(select(AgentTask)).all()) == 1
        row = db.scalars(select(AgentTaskTrigger)).one()
        assert row.outcome == "duplicate"
        assert row.task_id == existing_id
        assert f"#{existing_id}" in row.detail


def test_done_task_cooldown_blocks_until_expired(patched) -> None:
    factory, settings = patched
    _set_since(factory, NOW - timedelta(hours=1))
    with factory() as db:
        security = _security(db)
        done = kernel.create_task(
            db,
            title="刚做完的深研",
            kind="deep_research",
            payload={"security_id": security.id},
            created_by="agent",
        )
        done.status = "done"
        done.created_at = NOW - timedelta(days=3)
        _add_alert(
            db,
            security.id,
            created_at=NOW - timedelta(minutes=5),
            fingerprint="sig-cd",
        )
        db.commit()
        done_id = done.id
    summary = task_router.scan(settings, now=NOW)
    assert summary["cooldown"] == 1
    assert summary["created"] == 0
    with factory() as db:
        row = db.scalars(select(AgentTaskTrigger)).one()
        assert row.outcome == "cooldown"
        assert row.task_id == done_id
        assert "7 天内" in row.detail
        _add_trigger_event(
            db,
            security.id,
            created_at=NOW + timedelta(minutes=1),
            fingerprint="evt-later",
        )
        db.commit()
    later = task_router.scan(settings, now=NOW + timedelta(days=8))
    assert later["created"] == 1


@pytest.mark.parametrize("status", ["failed", "dropped"])
def test_failed_or_dropped_task_does_not_block(patched, status: str) -> None:
    factory, settings = patched
    _set_since(factory, NOW - timedelta(hours=1))
    with factory() as db:
        security = _security(db)
        task = kernel.create_task(
            db,
            title="没成的任务",
            kind="deep_research",
            payload={"security_id": security.id},
            created_by="agent",
        )
        task.status = status
        task.created_at = NOW - timedelta(hours=2)
        _add_alert(
            db,
            security.id,
            created_at=NOW - timedelta(minutes=5),
            fingerprint=f"sig-{status}",
        )
        db.commit()
    summary = task_router.scan(settings, now=NOW)
    assert summary["created"] == 1
    assert summary["cooldown"] == 0


def test_acked_announcement_and_checkpoint_events_are_skipped(patched) -> None:
    factory, settings = patched
    _set_since(factory, NOW - timedelta(hours=1))
    fresh = NOW - timedelta(minutes=5)
    with factory() as db:
        security = _security(db)
        acked_alert = _add_alert(db, security.id, created_at=fresh, fingerprint="sig-acked")
        db.add(AlertAck(alert_id=acked_alert.id))
        _add_alert(db, security.id, created_at=fresh, fingerprint="sig-ann", document_id=999)
        _add_alert(db, security.id, created_at=fresh, fingerprint="checkpoint:1:broken")
        acked_event = _add_trigger_event(
            db, security.id, created_at=fresh, fingerprint="evt-acked"
        )
        db.add(TriggerEventAck(event_id=acked_event.id))
        db.commit()
    summary = task_router.scan(settings, now=NOW)
    assert summary["created"] == 0
    with factory() as db:
        assert db.scalars(select(AgentTask)).all() == []
        assert db.scalars(select(AgentTaskTrigger)).all() == []


def test_missing_security_marks_invalid_and_does_not_retry(patched) -> None:
    factory, settings = patched
    _set_since(factory, NOW - timedelta(hours=1))
    with factory() as db:
        _add_alert(db, 99999, created_at=NOW - timedelta(minutes=5), fingerprint="sig-orphan")
        db.commit()
    summary = task_router.scan(settings, now=NOW)
    assert summary["invalid"] == 1
    assert summary["created"] == 0
    again = task_router.scan(settings, now=NOW + timedelta(minutes=1))
    assert again["seen"] == 1
    assert again["invalid"] == 0
    with factory() as db:
        assert db.scalars(select(AgentTask)).all() == []
        row = db.scalars(select(AgentTaskTrigger)).one()
        assert row.outcome == "invalid"
        assert "标的不存在" in row.detail


def test_queue_full_defers_without_recording_fingerprint(patched) -> None:
    factory, settings = patched
    settings = replace(settings, kernel_max_queued_tasks=1)
    _set_since(factory, NOW - timedelta(hours=1))
    with factory() as db:
        security = _security(db)
        filler = kernel.create_task(
            db,
            title="占满队列",
            kind="industry_scan",
            payload={"market": "A"},
            due_at=NOW + timedelta(hours=1),
            created_by="agent",
        )
        _add_alert(
            db,
            security.id,
            created_at=NOW - timedelta(minutes=5),
            fingerprint="sig-full",
        )
        db.commit()
        filler_id = filler.id
    summary = task_router.scan(settings, now=NOW)
    assert summary["deferred"] == 1
    assert summary["created"] == 0
    with factory() as db:
        assert db.scalars(select(AgentTaskTrigger)).all() == []
        filler = db.get(AgentTask, filler_id)
        filler.status = "done"
        db.commit()
    later = task_router.scan(settings, now=NOW + timedelta(minutes=1))
    assert later["created"] == 1


def test_check_routes_event_and_starts_task(patched, monkeypatch) -> None:
    factory, settings = patched
    ran: list[int] = []
    monkeypatch.setattr(kernel, "execute_task", lambda _s, task_id: ran.append(task_id))
    now = kernel._now()
    _set_since(factory, now - timedelta(hours=1))
    with factory() as db:
        security = _security(db)
        _add_alert(
            db,
            security.id,
            created_at=now - timedelta(minutes=5),
            fingerprint="sig-check",
        )
        db.commit()
    result = kernel.check(settings)
    assert result["started_task"] is True
    with factory() as db:
        task = db.scalars(select(AgentTask)).one()
        assert result["task_id"] == task.id
        assert task.source == "valuation_signal"
        assert task.created_by == "router"
        task_id = task.id
    for _ in range(100):
        if ran and not kernel._task_lock.locked():
            break
        time.sleep(0.02)
    assert ran == [task_id]


def test_paused_kernel_does_not_route(patched) -> None:
    factory, settings = patched
    now = kernel._now()
    _set_since(factory, now - timedelta(hours=1))
    with factory() as db:
        security = _security(db)
        _add_alert(
            db,
            security.id,
            created_at=now - timedelta(minutes=5),
            fingerprint="sig-paused",
        )
        db.commit()
        kernel.set_enabled(db, False)
    assert kernel.check(settings)["skipped"] == "paused"
    with factory() as db:
        assert db.scalars(select(AgentTask)).all() == []
        assert db.scalars(select(AgentTaskTrigger)).all() == []


def test_router_error_does_not_block_check(patched, monkeypatch) -> None:
    factory, settings = patched

    def _boom(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(task_router, "scan", _boom)
    with factory() as db:
        state = kernel.load_state(db)
        state["next_wake_at"] = kernel._iso(kernel._now() + timedelta(hours=1))
        kernel.save_state(db, state)
    assert kernel.check(settings)["skipped"] == "sleeping"


def test_agent_task_defaults_source_label(patched) -> None:
    factory, _ = patched
    with factory() as db:
        security = _security(db)
        task = kernel.create_task(
            db,
            kind="deep_research",
            payload={"security_id": security.id},
            created_by="agent",
        )
        assert task.source == "agent"
        assert task.fingerprint == ""
        data = kernel._task_json(task)
        assert data["source"] == "agent"
        assert data["source_label"] == "智能体"


def test_ensure_schema_adds_source_and_fingerprint_to_old_agent_tasks() -> None:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    old_columns = (
        "id INTEGER PRIMARY KEY, title VARCHAR(200), reason TEXT, kind VARCHAR(32), "
        "payload TEXT, status VARCHAR(16), priority INTEGER, created_by VARCHAR(16), "
        "due_at DATETIME, started_at DATETIME, finished_at DATETIME, attempts INTEGER, "
        "result TEXT, run_id INTEGER, created_at DATETIME, updated_at DATETIME"
    )
    with engine.begin() as conn:
        conn.execute(text(f"CREATE TABLE agent_tasks ({old_columns})"))
        conn.execute(
            text(
                "INSERT INTO agent_tasks (title, kind, payload, status) "
                "VALUES ('老任务', 'industry_scan', '{\"market\": \"A\"}', 'done')"
            )
        )
    ensure_schema(engine)
    ensure_schema(engine)
    columns = {column["name"] for column in inspect(engine).get_columns("agent_tasks")}
    assert {"source", "fingerprint"} <= columns
    tables = set(inspect(engine).get_table_names())
    assert "agent_task_triggers" in tables
    with engine.connect() as conn:
        row = conn.execute(text("SELECT source, fingerprint FROM agent_tasks")).one()
    assert row[0] == "agent"
    assert row[1] == ""
