"""智能体活动：白名单聚合、静默折叠、产出关联、反馈与手动触发补记。"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from stock_agent import activity as activity_mod
from stock_agent import plans, today_feed, web
from stock_agent.database import (
    ActivityFeedback,
    AgentBlocker,
    AgentPlan,
    Base,
    JobRun,
    MemoryRevision,
    Security,
    TodayItem,
    get_db,
)

NOW = datetime.now(UTC)
THESIS_ZERO_DETAIL = (
    "到期 0 条，到价 0 条，新证据待复核 0 条，AI 判成立 0 条、推翻 0 条，证据不足 0 条。"
)
THESIS_ONE_EXPIRED_DETAIL = (
    "到期 1 条，到价 0 条，新证据待复核 0 条，"
    "AI 判成立 0 条、推翻 0 条，证据不足 0 条。"
)


@pytest.fixture()
def api(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'activity.db'}",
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
    try:
        yield TestClient(web.app), factory
    finally:
        web.app.dependency_overrides.clear()


def _run(
    session,
    job_name: str,
    *,
    status: str = "success",
    detail: str = "",
    minutes_ago: int = 5,
    duration_seconds: int = 4,
) -> JobRun:
    started = NOW - timedelta(minutes=minutes_ago)
    run = JobRun(
        job_name=job_name,
        status=status,
        detail=detail,
        started_at=started,
        finished_at=None if status == "running" else started + timedelta(seconds=duration_seconds),
    )
    session.add(run)
    session.flush()
    return run


def _seed_security(session) -> Security:
    security = Security(
        market="A",
        code="600519",
        symbol="sh600519",
        name="贵州茅台",
        industry="白酒",
        sector_template="general",
    )
    session.add(security)
    session.flush()
    return security


def test_overview_whitelists_agents_and_links_outputs(api) -> None:
    client, factory = api
    with factory() as session:
        sec = _seed_security(session)
        plan_run = _run(
            session,
            "agent_plan",
            detail="已更新计划：新 1 / 改 0 / 归档 0。跟踪贵州茅台",
            minutes_ago=20,
        )
        session.add(
            AgentPlan(
                security_id=sec.id,
                title="跟踪贵州茅台",
                detail="等回踩",
                reason="持仓计划",
                status="active",
                created_at=plan_run.started_at + timedelta(seconds=1),
                updated_at=plan_run.started_at + timedelta(seconds=1),
            )
        )
        session.add(
            AgentBlocker(
                security_id=sec.id,
                kind="info",
                source="plan",
                fingerprint="info:missing-financials",
                title="缺财报数据",
                detail="还没有接入",
                action_hint="",
                status="open",
                created_at=plan_run.started_at + timedelta(seconds=1),
                updated_at=plan_run.started_at + timedelta(seconds=1),
            )
        )
        feed_run = _run(session, "today_feed", detail="已选出 1 条今日推荐", minutes_ago=15)
        session.add(
            TodayItem(
                date="2026-12-23",
                fingerprint="plan:1",
                kind="plan",
                security_id=sec.id,
                title="今日推荐：贵州茅台",
                why="持仓计划",
                priority=2,
                status="active",
                created_at=feed_run.started_at + timedelta(seconds=1),
                updated_at=feed_run.started_at + timedelta(seconds=1),
            )
        )
        mem_run = _run(session, "memory_maintenance", detail="已更新记忆：补了持仓", minutes_ago=10)
        session.add(
            MemoryRevision(
                source="auto",
                summary="补了持仓",
                content="补了持仓",
                created_at=mem_run.started_at + timedelta(seconds=1),
            )
        )
        research_run = _run(
            session, f"deep_research:{sec.id}", detail="深度研究完成", minutes_ago=8
        )
        # 静默轮次 + 基础设施任务都不该出现在默认时间线
        _run(session, "agent_plan", detail="事实没有变化，已跳过", minutes_ago=9)
        _run(session, "notification_dispatch", detail="发送 3 条", minutes_ago=7)
        _run(session, "price_polling", detail="检查 12 个提醒", minutes_ago=6)
        _run(session, "db_backup", detail="备份完成", minutes_ago=4)
        _run(session, "today_feed", status="failed", detail="模型超时", minutes_ago=3)
        _run(session, "signal_scan", status="running", detail="", minutes_ago=1)
        _run(session, "agent_plan", status="cancelled", detail="已暂停", minutes_ago=2)
        session.commit()
        plan_run_id = plan_run.id
        feed_run_id = feed_run.id
        mem_run_id = mem_run.id
        research_run_id = research_run.id
        sec_id = sec.id

    body = client.get("/api/agent-activity?days=7").json()
    kinds = [item["kind"] for item in body["items"]]
    assert "notification_dispatch" not in kinds
    assert "price_polling" not in kinds
    assert "db_backup" not in kinds
    assert "quiet" not in [item["outcome"] for item in body["items"]]
    assert body["summary"]["quiet"] == 1
    assert body["summary"]["failed"] == 1
    assert body["summary"]["running"] == 1
    assert body["summary"]["cancelled"] == 1
    assert body["summary"]["total"] == 8

    items = {item["id"]: item for item in body["items"]}
    plan_item = items[plan_run_id]
    assert plan_item["outcome"] == "active"
    assert plan_item["trigger"] == "scheduled"
    assert plan_item["title"].startswith("已更新计划")
    assert {row["type"] for row in plan_item["outputs"]} == {"plan", "blocker"}
    assert plan_item["output_count"] == 2

    feed_item = items[feed_run_id]
    assert [row["type"] for row in feed_item["outputs"]] == ["today_item"]
    assert feed_item["outputs"][0]["title"] == "今日推荐：贵州茅台"

    mem_item = items[mem_run_id]
    assert [row["type"] for row in mem_item["outputs"]] == ["memory"]
    assert mem_item["outputs"][0]["href"] == "/settings"

    research_item = items[research_run_id]
    assert research_item["kind"] == "deep_research"
    assert research_item["kind_label"] == "深度研究"
    assert research_item["security_id"] == sec_id
    assert research_item["outputs"][0]["href"] == f"/security/{sec_id}"

    # 运行中的轮次不关联产出但会列出来
    running = next(item for item in body["items"] if item["outcome"] == "running")
    assert running["outputs"] == []

    quiet_body = client.get("/api/agent-activity?days=7&include_quiet=true").json()
    assert quiet_body["summary"]["quiet"] == 1
    quiet_items = [item for item in quiet_body["items"] if item["outcome"] == "quiet"]
    assert len(quiet_items) == 1
    assert quiet_items[0]["title"] == "事实没有变化，已跳过"


def test_overview_manual_quiet_run_is_visible_by_default(api) -> None:
    client, factory = api
    with factory() as session:
        manual = _run(session, "agent_plan", detail="手动触发：模型判断无需修改", minutes_ago=3)
        session.commit()
        manual_id = manual.id

    body = client.get("/api/agent-activity?days=7").json()
    item = next(row for row in body["items"] if row["id"] == manual_id)
    assert item["trigger"] == "manual"
    assert item["outcome"] == "quiet"
    # title 去掉「手动触发：」前缀
    assert item["title"] == "模型判断无需修改"
    assert body["summary"]["manual"] == 1


def test_overview_rhythm_statuses(api) -> None:
    client, factory = api
    with factory() as session:
        _run(session, "agent_plan", detail="已更新计划", minutes_ago=10)
        _run(session, "today_feed", detail="已选出 2 条今日推荐", minutes_ago=180)
        _run(session, "thesis_review", status="failed", detail="模型超时", minutes_ago=60)
        _run(session, "signal_scan", detail="未配置模型密钥，跳过", minutes_ago=120)
        _run(session, "deep_research:1", detail="深度研究完成", minutes_ago=90)
        session.commit()

    agents = {row["key"]: row for row in client.get("/api/agent-activity").json()["agents"]}
    assert agents["agent_plan"]["status"] == "ok"
    assert agents["agent_plan"]["status_label"] == "正常"
    assert agents["today_feed"]["status"] == "stale"
    assert agents["today_feed"]["status_label"] == "该跑没跑"
    assert agents["memory_maintenance"]["status"] == "never"
    assert agents["memory_maintenance"]["status_label"] == "还没跑过"
    assert agents["thesis_review"]["status"] == "failed"
    assert agents["thesis_review"]["status_label"] == "最近失败"
    assert agents["signal_scan"]["status"] == "no_key"
    assert agents["signal_scan"]["status_label"] == "未配置模型"
    assert agents["deep_research"]["status"] == "ok"
    assert agents["deep_research"]["status_label"] == "按需运行"


def test_feedback_upsert_and_validation(api) -> None:
    client, factory = api
    with factory() as session:
        run = _run(session, "agent_plan", detail="已更新计划", minutes_ago=5)
        infra = _run(session, "notification_dispatch", detail="发送", minutes_ago=5)
        session.commit()
        run_id = run.id
        infra_id = infra.id

    fit = client.post(f"/api/agent-activity/{run_id}/feedback", json={"verdict": "fit"})
    assert fit.status_code == 200
    assert fit.json()["verdict"] == "fit"
    assert fit.json()["note"] == ""

    unfit = client.post(
        f"/api/agent-activity/{run_id}/feedback",
        json={"verdict": "unfit", "note": "  这条推得太泛了  "},
    )
    assert unfit.status_code == 200
    assert unfit.json()["verdict"] == "unfit"
    assert unfit.json()["note"] == "这条推得太泛了"

    long_note = client.post(
        f"/api/agent-activity/{run_id}/feedback",
        json={"verdict": "unfit", "note": "长" * 260},
    )
    assert len(long_note.json()["note"]) == activity_mod.MAX_NOTE

    with factory() as session:
        rows = list(session.scalars(select(ActivityFeedback)).all())
        assert len(rows) == 1
        assert rows[0].run_id == run_id

    body = client.get("/api/agent-activity").json()
    item = next(row for row in body["items"] if row["id"] == run_id)
    assert item["feedback"]["verdict"] == "unfit"
    assert item["feedback"]["note"] == "长" * activity_mod.MAX_NOTE
    assert body["summary"]["unfit"] == 1
    assert body["summary"]["fit"] == 0

    assert (
        client.post(f"/api/agent-activity/{run_id}/feedback", json={"verdict": "meh"}).status_code
        == 400
    )
    assert (
        client.post(f"/api/agent-activity/{infra_id}/feedback", json={"verdict": "fit"}).status_code
        == 404
    )
    assert (
        client.post("/api/agent-activity/99999/feedback", json={"verdict": "fit"}).status_code
        == 404
    )


def test_manual_refresh_endpoints_record_job_runs(api, monkeypatch) -> None:
    client, factory = api

    monkeypatch.setattr(
        plans,
        "refresh_plans",
        lambda db, **kwargs: {"updated": False, "skipped": "unchanged"},
    )
    monkeypatch.setattr(
        today_feed,
        "refresh_today_feed",
        lambda db, **kwargs: {"updated": True, "skipped": "", "selected": 2, "items": []},
    )
    monkeypatch.setattr(
        web,
        "refresh_memory",
        lambda db, **kwargs: {"updated": False, "skipped": "no-change"},
    )

    assert client.post("/api/plans/refresh").status_code == 200
    assert client.post("/api/today/refresh").status_code == 200
    assert client.post("/api/preferences/document/refresh").status_code == 200

    with factory() as session:
        rows = list(
            session.scalars(select(JobRun).order_by(JobRun.id)).all()
        )
        assert [row.job_name for row in rows] == [
            "agent_plan",
            "today_feed",
            "memory_maintenance",
        ]
        assert all(row.status == "success" for row in rows)
        assert all(row.finished_at is not None for row in rows)
        assert rows[0].detail == "手动触发：事实没有变化，已跳过"
        assert rows[1].detail == "手动触发：已选出 2 条今日推荐"
        assert rows[2].detail == "手动触发：模型判断无需修改"

    items = client.get("/api/agent-activity").json()["items"]
    by_id = {item["id"]: item for item in items}
    assert all(item["trigger"] == "manual" for item in by_id.values())
    assert len(items) == 3

    def boom(*args, **kwargs):
        raise plans.PlanError("模型挂了")

    monkeypatch.setattr(plans, "refresh_plans", boom)
    assert client.post("/api/plans/refresh").status_code == 502
    with factory() as session:
        failed = session.scalars(
            select(JobRun).where(JobRun.job_name == "agent_plan").order_by(JobRun.id.desc())
        ).first()
        assert failed.status == "failed"
        assert failed.detail.startswith("手动触发：")
        assert "模型挂了" in failed.detail
        assert failed.finished_at is not None


def test_manual_refresh_without_key_records_skip(api, monkeypatch) -> None:
    client, factory = api
    monkeypatch.setattr(web, "settings", replace(web.settings, ark_api_key=""))
    response = client.post("/api/plans/refresh")
    assert response.status_code == 409
    with factory() as session:
        row = session.scalars(select(JobRun)).one()
        assert row.job_name == "agent_plan"
        assert row.status == "success"
        assert row.detail.startswith("手动触发：未配置模型密钥")


def test_overview_zero_result_runs_are_quiet(api) -> None:
    client, factory = api
    with factory() as session:
        thesis_zero = _run(
            session,
            "thesis_review",
            detail=THESIS_ZERO_DETAIL,
            minutes_ago=10,
        )
        signal_zero = _run(
            session,
            "signal_scan",
            detail="算出 0 条信号，写入 0 条，飞书发出 0 条。",
            minutes_ago=8,
        )
        thesis_active = _run(
            session,
            "thesis_review",
            detail=THESIS_ONE_EXPIRED_DETAIL,
            minutes_ago=1500,
        )
        signal_failed = _run(
            session,
            "signal_scan",
            status="failed",
            detail="算出 2 条信号，写入 1 条，飞书发出 0 条。\n贵州茅台: 飞书未发送",
            minutes_ago=1400,
        )
        session.commit()
        ids = {
            "thesis_zero": thesis_zero.id,
            "signal_zero": signal_zero.id,
            "thesis_active": thesis_active.id,
            "signal_failed": signal_failed.id,
        }

    default_body = client.get("/api/agent-activity?days=7").json()
    default_ids = {item["id"] for item in default_body["items"]}
    assert ids["thesis_zero"] not in default_ids
    assert ids["signal_zero"] not in default_ids
    assert ids["thesis_active"] in default_ids
    assert ids["signal_failed"] in default_ids
    assert default_body["summary"]["quiet"] == 2
    assert default_body["summary"]["failed"] == 1

    full = client.get("/api/agent-activity?days=7&include_quiet=true").json()
    outcomes = {item["id"]: item["outcome"] for item in full["items"]}
    assert outcomes[ids["thesis_zero"]] == "quiet"
    assert outcomes[ids["signal_zero"]] == "quiet"
    assert outcomes[ids["thesis_active"]] == "active"
    assert outcomes[ids["signal_failed"]] == "failed"


def test_overview_rhythm_ignores_manual_runs(api) -> None:
    client, factory = api
    with factory() as session:
        failed = _run(session, "agent_plan", status="failed", detail="模型挂了", minutes_ago=30)
        manual_busy = _run(
            session,
            "agent_plan",
            detail="手动触发：已有计划任务在进行，本轮跳过",
            minutes_ago=5,
        )
        session.commit()
        failed_id = failed.id

    agents = {row["key"]: row for row in client.get("/api/agent-activity").json()["agents"]}
    plan_agent = agents["agent_plan"]
    assert plan_agent["status"] == "failed"
    assert plan_agent["status_label"] == "最近失败"
    assert plan_agent["last_status"] == "failed"
    body = client.get("/api/agent-activity").json()
    manual_item = next(item for item in body["items"] if item["id"] == manual_busy.id)
    assert manual_item["trigger"] == "manual"
    assert failed_id in [item["id"] for item in body["items"]]  # 失败轮仍在时间线里


def test_manual_quiet_run_does_not_refresh_rhythm_ok(api) -> None:
    client, factory = api
    with factory() as session:
        _run(session, "today_feed", detail="候选没有变化，已跳过", minutes_ago=180)
        _run(session, "today_feed", detail="手动触发：已选出 2 条今日推荐", minutes_ago=6)
        session.commit()
    agents = client.get("/api/agent-activity").json()["agents"]
    agent = next(row for row in agents if row["key"] == "today_feed")
    # 最新一轮是手动成功，但定时那轮已超过 90 分钟 → 仍判该跑没跑
    assert agent["status"] == "stale"
    assert agent["status_label"] == "该跑没跑"
