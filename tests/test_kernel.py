"""常驻智能体内核：任务账本、原生工具调用醒来、行业机会扫描、预算与活动页接入。"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from stock_agent import activity, industry_scan, kernel, kernel_tools, services, web
from stock_agent.config import get_settings
from stock_agent.database import (
    AgentTask,
    Base,
    JobRun,
    Security,
    SecurityIndustry,
    SecurityUniverse,
    ValuationMetric,
    Watchlist,
    get_db,
)

NOW = datetime(2026, 12, 23, 6, 0, tzinfo=UTC)


@pytest.fixture()
def factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'kernel.db'}",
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


def _security(db, *, market="A", code="600519", name="贵州茅台", industry="白酒") -> Security:
    row = Security(
        market=market,
        code=code,
        symbol=("sh" if market == "A" else "hk") + code,
        name=name,
        industry=industry,
        sector_template="general",
    )
    db.add(row)
    db.flush()
    return row


def _seed_industry(
    db,
    *,
    base: int,
    level1: str,
    pe_values: list[float | None],
    roe_values: list[float | None],
) -> None:
    for index, pe in enumerate(pe_values):
        code = f"{base + index:06d}"
        db.add(
            Security(
                market="A",
                code=code,
                symbol=f"sh{code}",
                name=f"{level1}样本{index}",
                industry=level1,
                sector_template="general",
            )
        )
        db.add(SecurityIndustry(market="A", code=code, level1=level1, source="test"))
        db.add(
            ValuationMetric(
                market="A",
                code=code,
                pe_percentile_3y=pe,
                pb_percentile_3y=pe,
                roe_trend_3y=roe_values[index] if index < len(roe_values) else None,
                as_of="2026-12-22",
                sample_count=120,
            )
        )
    db.flush()


class FakeClient:
    """假模型：按顺序吐出预设的 assistant message，并记录每次收到的消息与工具表。"""

    def __init__(self, turns):
        self.turns = list(turns)
        self.calls: list[tuple[list[dict], list[dict]]] = []

    def tool_turn(self, messages, tools):
        self.calls.append(([dict(row) for row in messages], tools))
        turn = self.turns.pop(0)
        if callable(turn):
            return turn(messages)
        return turn


def _tool_call(name: str, args: dict, call_id: str = "call-1"):
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=json.dumps(args, ensure_ascii=False)),
    )


def _msg(tool_calls=None, content=""):
    return SimpleNamespace(tool_calls=tool_calls or [], content=content)


def test_create_task_validates_and_dedupes(patched) -> None:
    factory, _ = patched
    with factory() as db:
        sec = _security(db)
        db.commit()
        task = kernel.create_task(
            db,
            title="研究茅台",
            kind="deep_research",
            reason="估值分位到低位",
            payload={"security_id": sec.id},
        )
        assert task.status == "queued"
        assert json.loads(task.payload) == {"security_id": sec.id}
        with pytest.raises(ValueError, match="已有相同任务"):
            kernel.create_task(db, kind="deep_research", payload={"security_id": sec.id})
        with pytest.raises(ValueError, match="已建档"):
            kernel.create_task(db, kind="deep_research", payload={"market": "A", "code": "000001"})
        with pytest.raises(ValueError, match="任务类型"):
            kernel.create_task(db, kind="trade", payload={})
        scan = kernel.create_task(db, kind="industry_scan", payload={"market": "hk"})
        assert json.loads(scan.payload) == {"market": "HK"}
        assert scan.title == "行业机会扫描（港股）"
        assert kernel.TASK_KIND_LABELS[scan.kind] == "行业机会扫描"


def test_industry_scan_aggregates_and_describes(factory) -> None:
    with factory() as db:
        _seed_industry(
            db,
            base=600001,
            level1="医疗器械",
            pe_values=[10, 15, 20, 25, 35, 50],
            roe_values=[1, 2, 3, -1, 0.5],
        )
        _seed_industry(
            db,
            base=600101,
            level1="白酒",
            pe_values=[70, 75, 80, 85, 90, 95],
            roe_values=[-2, -1, 0, 1, -0.5],
        )
        _seed_industry(db, base=600201, level1="银行", pe_values=[20, 25, 30], roe_values=[1, 2, 3])
        result = industry_scan.scan(db, market="A", limit=5)
        assert result["market_label"] == "A 股"
        assert result["as_of"] == "2026-12-22"
        assert [item["level1"] for item in result["industries"]] == ["医疗器械", "白酒"]
        top = result["industries"][0]
        assert top["valued_count"] == 6
        assert top["median_pe_percentile"] == 22.5
        assert top["cheap_share"] == 0.67
        assert top["median_roe_trend"] == 1.0
        assert top["improving_share"] == 0.8
        assert [pick["code"] for pick in top["picks"]][0] == "600003"
        text = industry_scan.describe(result)
        assert text.startswith("行业机会扫描（A 股，2026-12-22）：医疗器械")
        assert "医疗器械 候选：" in text
        empty = industry_scan.scan(db, market="HK")
        assert empty["industries"] == []
        assert "没有满足门槛" in industry_scan.describe(empty)


def test_industry_scan_uses_universe_names_for_untracked(factory) -> None:
    with factory() as db:
        for index, name in enumerate(["华安证券", "渤海租赁", "建元信托", "国城矿业", "新疆众和"]):
            code = f"{600901 + index:06d}"
            db.add(
                SecurityUniverse(
                    market="A",
                    code=code,
                    symbol=f"sh{code}",
                    name=name,
                    pinyin="",
                    industry="未知",
                    is_active=True,
                )
            )
            db.add(SecurityIndustry(market="A", code=code, level1="非银金融", source="test"))
            db.add(
                ValuationMetric(
                    market="A",
                    code=code,
                    pe_percentile_3y=10 + index,
                    roe_trend_3y=1.0,
                    as_of="2026-12-22",
                    sample_count=120,
                )
            )
        db.add(
            Security(
                market="A",
                code="600902",
                symbol="sh600902",
                name="自定义名称",
                industry="非银金融",
                sector_template="general",
            )
        )
        db.flush()
        result = industry_scan.scan(db, market="A")
        picks = result["industries"][0]["picks"]
        assert [pick["name"] for pick in picks] == ["华安证券", "自定义名称", "建元信托"]
        assert "华安证券 10%" in industry_scan.describe(result)


def test_tools_read_data_and_handle_errors(factory) -> None:
    with factory() as db:
        sec = _security(db)
        db.add(Watchlist(security_id=sec.id, thesis_note="等回踩再买", active=True))
        db.add(
            ValuationMetric(
                market="A",
                code="600519",
                pe_now=22.0,
                pe_percentile_3y=18.0,
                pb_percentile_3y=35.0,
                roe_now=28.5,
                roe_trend_3y=2.2,
                as_of="2026-12-22",
                sample_count=120,
            )
        )
        db.commit()
        watch = kernel_tools.call(db, "list_watchlist", {})
        assert watch["count"] == 1
        assert watch["items"][0]["thesis"] == "等回踩再买"
        found = kernel_tools.call(db, "search_securities", {"query": "茅台"})
        assert found["items"][0]["security_id"] == sec.id
        valuation = kernel_tools.call(db, "get_valuation", {"security_id": sec.id})
        assert valuation["pe_percentile_3y"] == 18.0
        missing = kernel_tools.call(db, "get_valuation", {"market": "A", "code": "000002"})
        assert "error" in missing
        assert kernel_tools.call(db, "search_securities", {"query": " "})["error"]
        assert "未知工具" in kernel_tools.call(db, "drop_database", {})["error"]
        assert kernel_tools.call(db, "list_signals", {})["count"] == 0
        assert kernel_tools.call(db, "list_plans", {}) == {"plans": [], "blockers": []}


def test_wake_schedules_task_and_sets_next_wake(patched) -> None:
    factory, settings = patched
    with factory() as db:
        sec = _security(db)
        db.commit()
        sec_id = sec.id
    client = FakeClient(
        [
            _msg(
                [
                    _tool_call(
                        "schedule_task",
                        {
                            "title": "深度研究：贵州茅台",
                            "kind": "deep_research",
                            "reason": "估值分位到低位",
                            "security_id": sec_id,
                        },
                    )
                ]
            ),
            _msg([_tool_call("finish", {"summary": "给茅台排了深研", "next_wake_minutes": 45})]),
        ]
    )
    result = kernel.wake(settings, now=NOW, client=client)
    assert result["ok"] is True
    assert result["status"] == "success"
    assert result["scheduled"] == ["深度研究：贵州茅台"]
    tools_names = {item["function"]["name"] for item in client.calls[0][1]}
    assert {"scan_industries", "schedule_task", "finish", "get_valuation"} <= tools_names
    assert client.calls[0][0][0]["role"] == "system"
    state_message = json.loads(client.calls[0][0][1]["content"])
    assert "当前时间" in state_message and state_message["每日唤醒上限"] == 3
    with factory() as db:
        task = db.scalars(select(AgentTask)).one()
        assert task.status == "queued"
        assert task.kind == "deep_research"
        assert json.loads(task.payload) == {"security_id": sec_id}
        run = db.scalars(select(JobRun).where(JobRun.job_name == kernel.TICK_JOB)).one()
        assert run.status == "success"
        assert run.detail.startswith("安排 1 件事：深度研究：贵州茅台")
        assert "下次醒来" in run.detail
        state = kernel.load_state(db)
        assert kernel._parse_iso(state["next_wake_at"]) == NOW + timedelta(minutes=45)


def test_wake_quiet_when_nothing_to_do(patched) -> None:
    factory, settings = patched
    client = FakeClient(
        [_msg([_tool_call("finish", {"summary": "信号和计划都没变化", "next_wake_minutes": 500})])]
    )
    result = kernel.wake(settings, now=NOW, client=client)
    assert result["ok"] is True
    assert result["detail"].startswith("本轮无事")
    # 超过上限的间隔被夹回 kernel_max_wake_minutes（240）
    with factory() as db:
        state = kernel.load_state(db)
        assert kernel._parse_iso(state["next_wake_at"]) == NOW + timedelta(minutes=240)
        hidden = activity.overview(db, days=7)
        assert hidden["summary"]["quiet"] == 1
        assert hidden["items"] == []
        full = activity.overview(db, days=7, include_quiet=True)
        item = full["items"][0]
        assert item["kind"] == "agent_tick"
        assert item["kind_label"] == "自主醒来"
        assert item["outcome"] == "quiet"
        assert full["autonomy"]["last_summary"].startswith("本轮无事")
        assert full["autonomy"]["max_wakes_per_day"] == 3
        assert full["autonomy"]["today_wakes"] == 1
        assert full["autonomy"]["status"] == "ok"
        assert full["autonomy"]["status_label"] == "常驻中"


def test_wake_without_key_fails_soft(patched) -> None:
    factory, settings = patched
    no_key = replace(settings, ark_api_key="")
    result = kernel.wake(no_key, now=NOW)
    assert result["ok"] is False
    assert result["status"] == "failed"
    assert "未配置模型密钥" in result["detail"]
    with factory() as db:
        run = db.scalars(select(JobRun).where(JobRun.job_name == kernel.TICK_JOB)).one()
        assert run.status == "failed"
        state = kernel.load_state(db)
        assert kernel._parse_iso(state["next_wake_at"]) == NOW + timedelta(
            minutes=kernel.ERROR_BACKOFF_MINUTES
        )
        autonomy = activity.overview(db, days=7)["autonomy"]
        assert autonomy["status"] == "no_key"
        assert autonomy["status_label"] == "未配置模型"


def test_wake_tool_errors_are_returned_to_model(patched) -> None:
    _, settings = patched
    client = FakeClient(
        [
            _msg(
                [
                    _tool_call(
                        "schedule_task",
                        {
                            "title": "研究不存在的票",
                            "kind": "deep_research",
                            "reason": "测试",
                            "code": "999999",
                        },
                    )
                ]
            ),
            _msg(
                [
                    _tool_call(
                        "finish", {"summary": "没找到这只票，先不排", "next_wake_minutes": 60}
                    )
                ]
            ),
        ]
    )
    result = kernel.wake(settings, now=NOW, client=client)
    assert result["ok"] is True
    assert result["scheduled"] == []
    assert result["detail"].startswith("本轮无事")
    tool_messages = [row for row in client.calls[1][0] if row.get("role") == "tool"]
    assert tool_messages and '"error"' in tool_messages[-1]["content"]


def test_scan_tool_marks_tick_active(patched) -> None:
    factory, settings = patched
    with factory() as db:
        _seed_industry(
            db,
            base=600001,
            level1="医疗器械",
            pe_values=[10, 15, 20, 25, 35, 50],
            roe_values=[1, 2, 3, -1, 0.5],
        )
        db.commit()
    client = FakeClient(
        [
            _msg([_tool_call("scan_industries", {"market": "A", "limit": 3})]),
            _msg(
                [
                    _tool_call(
                        "finish",
                        {"summary": "医疗器械估值分位偏低，先看着", "next_wake_minutes": 120},
                    )
                ]
            ),
        ]
    )
    result = kernel.wake(settings, now=NOW, client=client)
    assert result["ok"] is True
    assert result["detail"].startswith("行业机会扫描完成")
    tool_messages = [row for row in client.calls[1][0] if row.get("role") == "tool"]
    assert "医疗器械" in tool_messages[-1]["content"]
    with factory() as db:
        body = activity.overview(db, days=7)
        assert body["summary"]["active"] == 1
        assert body["summary"]["quiet"] == 0
        assert body["items"][0]["kind"] == "agent_tick"
        assert body["items"][0]["outcome"] == "active"


def test_execute_industry_scan_task(patched) -> None:
    factory, settings = patched
    with factory() as db:
        _seed_industry(
            db,
            base=600001,
            level1="医疗器械",
            pe_values=[10, 15, 20, 25, 35, 50],
            roe_values=[1, 2, 3, -1, 0.5],
        )
        db.commit()
        task = kernel.create_task(db, kind="industry_scan", reason="例行行业扫描")
        task_id = task.id
    result = kernel.execute_task(settings, task_id)
    assert result["ok"] is True
    assert "行业机会扫描（A 股" in result["detail"]
    assert "医疗器械" in result["detail"]
    with factory() as db:
        task = db.get(AgentTask, task_id)
        assert task.status == "done"
        assert "医疗器械" in task.result
        run = db.scalars(select(JobRun).where(JobRun.job_name == kernel.TASK_JOB)).one()
        assert run.status == "success"
        assert run.detail == task.result
        assert task.run_id == run.id
        body = activity.overview(db, days=7)
        item = body["items"][0]
        assert item["kind"] == "agent_task"
        assert item["kind_label"] == "自主任务"
        assert item["outcome"] == "active"
        assert body["autonomy"]["recent_tasks"][0]["title"] == task.title
        assert activity.save_feedback(db, run.id, "fit")["verdict"] == "fit"


def test_execute_deep_research_task(patched, monkeypatch) -> None:
    factory, settings = patched
    calls: list[int] = []

    def fake_research(_settings, security_id: int) -> None:
        calls.append(security_id)
        with factory() as db:
            db.add(
                JobRun(
                    job_name=f"deep_research:{security_id}",
                    status="success",
                    detail="研究报告 v1 已生成",
                    started_at=datetime.now(UTC),
                    finished_at=datetime.now(UTC),
                )
            )
            db.commit()

    monkeypatch.setattr(services, "run_research_job", fake_research)
    with factory() as db:
        sec = _security(db)
        db.commit()
        task = kernel.create_task(
            db, kind="deep_research", reason="用户点过不符合后重排", payload={"security_id": sec.id}
        )
        task_id = task.id
    result = kernel.execute_task(settings, task_id)
    assert result["ok"] is True
    assert calls == [sec.id]
    assert result["detail"] == "自主研究：贵州茅台 已完成——研究报告 v1 已生成"
    with factory() as db:
        done = db.get(AgentTask, task_id)
        assert done.status == "done"
        assert done.title == "深度研究：贵州茅台"
        # 第二次同一只票可以再排（上一条已完成），失败时状态写回 failed
        again = kernel.create_task(db, kind="deep_research", payload={"security_id": sec.id})

        def failing_research(_settings, security_id: int) -> None:
            with factory() as db:
                db.add(
                    JobRun(
                        job_name=f"deep_research:{security_id}",
                        status="failed",
                        detail="模型超时",
                        started_at=datetime.now(UTC),
                        finished_at=datetime.now(UTC),
                    )
                )
                db.commit()

        monkeypatch.setattr(services, "run_research_job", failing_research)
        again_id = again.id
    failed = kernel.execute_task(settings, again_id)
    assert failed["ok"] is False
    assert "失败——模型超时" in failed["detail"]
    with factory() as db:
        row = db.get(AgentTask, again_id)
        assert row.status == "failed"


def test_check_obeys_pause_sleep_budget_and_wake(patched, monkeypatch) -> None:
    factory, settings = patched
    calls: list[str] = []

    def fake_wake(_settings=None, **_kwargs):
        calls.append("wake")
        return {"ok": True}

    monkeypatch.setattr(kernel, "wake", fake_wake)
    with factory() as db:
        kernel.set_enabled(db, False)
    assert kernel.check(settings)["skipped"] == "paused"

    with factory() as db:
        kernel.set_enabled(db, True)
        state = kernel.load_state(db)
        state["next_wake_at"] = kernel._iso(kernel._now() - timedelta(minutes=1))
        kernel.save_state(db, state)
    assert kernel.check(settings) == {"woke": True, "result": {"ok": True}}
    assert calls == ["wake"]

    with factory() as db:
        state = kernel.load_state(db)
        state["next_wake_at"] = kernel._iso(kernel._now() + timedelta(hours=1))
        kernel.save_state(db, state)
    assert kernel.check(settings)["skipped"] == "sleeping"

    now = kernel._now()
    with factory() as db:
        for _ in range(settings.kernel_max_wakes_per_day):
            db.add(
                JobRun(
                    job_name=kernel.TICK_JOB,
                    status="success",
                    detail="本轮无事：没变化",
                    started_at=now,
                    finished_at=now,
                )
            )
        db.commit()
        state = kernel.load_state(db)
        state["next_wake_at"] = kernel._iso(now - timedelta(minutes=1))
        kernel.save_state(db, state)
    assert kernel.check(settings)["skipped"] == "budget"
    assert len(calls) == 1
    with factory() as db:
        state = kernel.load_state(db)
        assert kernel._parse_iso(state["next_wake_at"]) > now
        assert state["wake_reason"] == "今日唤醒预算已用完"


def test_check_starts_due_task_in_background(patched, monkeypatch) -> None:
    factory, settings = patched
    ran: list[int] = []
    monkeypatch.setattr(kernel, "execute_task", lambda _s, task_id: ran.append(task_id))

    with factory() as db:
        _security(db)
        db.commit()
        task = kernel.create_task(
            db, kind="industry_scan", due_at=datetime.now(UTC) - timedelta(seconds=1)
        )
        task_id = task.id
    result = kernel.check(settings)
    assert result["started_task"] is True
    assert result["task_id"] == task_id
    # 等后台线程收尾，避免测试结束时线程还在跑
    import time

    for _ in range(50):
        if ran:
            break
        time.sleep(0.02)
    assert ran == [task_id]
    for _ in range(50):
        if not kernel._task_lock.locked():
            break
        time.sleep(0.02)


def test_recover_interrupted_marks_running_failed(patched) -> None:
    factory, _ = patched
    with factory() as db:
        db.add(
            AgentTask(
                title="跑到一半", kind="industry_scan", status="running", payload='{"market":"A"}'
            )
        )
        db.commit()
    assert kernel.recover_interrupted() == 1
    assert kernel.recover_interrupted() == 0
    with factory() as db:
        row = db.scalars(select(AgentTask)).one()
        assert row.status == "failed"
        assert "服务重启" in row.result
        assert row.finished_at is not None


def test_kernel_endpoints_toggle_wake_and_feedback(patched) -> None:
    factory, settings = patched

    def override_db():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    web.app.dependency_overrides[get_db] = override_db
    client = TestClient(web.app)
    try:
        with factory() as db:
            run = JobRun(
                job_name=kernel.TICK_JOB,
                status="success",
                detail="本轮无事：没变化",
                started_at=datetime.now(UTC),
                finished_at=datetime.now(UTC),
            )
            db.add(run)
            db.commit()
            run_id = run.id

        body = client.get("/api/agent-activity").json()
        assert body["autonomy"]["enabled"] is True
        assert body["autonomy"]["max_wakes_per_day"] == settings.kernel_max_wakes_per_day

        paused = client.post("/api/agent-kernel/toggle", json={"enabled": False}).json()
        assert paused["enabled"] is False
        assert paused["status"] == "paused"
        assert paused["status_label"] == "已暂停"

        resumed = client.post("/api/agent-kernel/toggle", json={"enabled": True}).json()
        assert resumed["enabled"] is True
        assert resumed["wake_reason"] == "恢复常驻"

        woken = client.post("/api/agent-kernel/wake").json()
        assert woken["wake_reason"] == "手动唤醒"
        assert client.get("/api/agent-kernel").json()["enabled"] is True

        with factory() as db:
            state = kernel.load_state(db)
            state["next_wake_at"] = kernel._iso(kernel._now() + timedelta(hours=5))
            kernel.save_state(db, state)
        response = client.post(
            f"/api/agent-activity/{run_id}/feedback",
            json={"verdict": "unfit", "note": "没事别醒这么勤"},
        )
        assert response.status_code == 200
        woken_after = client.get("/api/agent-kernel").json()
        assert woken_after["wake_reason"] == "用户反馈不符合"
        wake_at = kernel._parse_iso(woken_after["next_wake_at"])
        assert wake_at <= kernel._now() + timedelta(seconds=5)

        with factory() as db:
            state = kernel.load_state(db)
            state["next_wake_at"] = kernel._iso(kernel._now() + timedelta(hours=5))
            kernel.save_state(db, state)
        fit = client.post(f"/api/agent-activity/{run_id}/feedback", json={"verdict": "fit"})
        assert fit.status_code == 200
        still_sleeping = client.get("/api/agent-kernel").json()
        still_at = kernel._parse_iso(still_sleeping["next_wake_at"])
        assert still_at > kernel._now() + timedelta(hours=4)
    finally:
        web.app.dependency_overrides.clear()


def test_kernel_list_plans_hides_stale_model_blocker_when_configured(factory) -> None:
    """配置好模型后，内核状态与 list_plans 工具都不再看到旧的「未配置研究模型」阻碍。"""
    from stock_agent import plans
    from stock_agent.database import AgentBlocker

    now = datetime.now(UTC)
    configured = _settings(ark_api_key="test-key")
    no_key = _settings(ark_api_key="")
    with factory() as db:
        db.add(
            AgentBlocker(
                source="system",
                kind="authorization",
                title="还没有配置研究模型授权",
                detail="未配置模型服务",
                action_hint="去设置检查模型配置",
                fingerprint=plans.MODEL_AUTH_FP,
                status="open",
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()
        stale = kernel_tools.call(db, "list_plans", {})
        assert [row["title"] for row in stale["blockers"]] == [
            "还没有配置研究模型授权"
        ]
        filtered = kernel_tools.call(db, "list_plans", {}, settings=configured)
        assert filtered["blockers"] == []
        state = kernel.build_state_payload(db, configured, NOW)
        assert state["未处理阻碍"] == []
        ctx = {"created": [], "inspected": False, "tool_calls": 0}
        executed = kernel._execute_tool(db, "list_plans", {}, ctx, configured)
        assert executed["blockers"] == []
        stale_state = kernel.build_state_payload(db, no_key, NOW)
        assert stale_state["未处理阻碍"] == ["还没有配置研究模型授权"]


def test_b_share_auto_research_off_by_default_and_a_share_unaffected(patched) -> None:
    """B 股自动深研默认关闭：拦在自动排队入口，A 股自动深研照常；开关能恢复。"""
    factory, settings = patched
    assert settings.enable_b_share_auto_research is False
    with factory() as db:
        a_share = _security(db, code="600519", name="贵州茅台")
        b_share = _security(db, code="900905", name="老凤祥Ｂ", industry="B股")
        db.commit()
        with pytest.raises(ValueError, match="B 股自动深研已关闭"):
            kernel.create_task(
                db, kind="deep_research", payload={"security_id": b_share.id}, settings=settings
            )
        a_task = kernel.create_task(
            db, kind="deep_research", payload={"security_id": a_share.id}, settings=settings
        )
        assert a_task.status == "queued"
        enabled = replace(settings, enable_b_share_auto_research=True)
        b_task = kernel.create_task(
            db, kind="deep_research", payload={"security_id": b_share.id}, settings=enabled
        )
        assert b_task.status == "queued"


def test_b_share_task_already_queued_is_skipped_when_switch_off(
    patched, monkeypatch
) -> None:
    factory, settings = patched
    calls: list[int] = []
    monkeypatch.setattr(
        services, "run_research_job", lambda _settings, security_id: calls.append(security_id)
    )
    with factory() as db:
        b_share = _security(db, code="200596", name="古井贡Ｂ", industry="B股")
        db.commit()
        task = kernel.create_task(
            db,
            kind="deep_research",
            payload={"security_id": b_share.id},
            settings=replace(settings, enable_b_share_auto_research=True),
        )
        task_id = task.id
    result = kernel.execute_task(settings, task_id)
    assert result["ok"] is False
    assert "B 股自动深研已关闭" in result["detail"]
    assert calls == []
    with factory() as db:
        row = db.get(AgentTask, task_id)
        assert row.status == "failed"
        assert "B 股自动深研已关闭" in row.result
