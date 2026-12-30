"""计划引擎与阻碍的测试。

要点：
- 系统授权阻碍由确定性检查产生（缺模型密钥、数据源整组挂了、iFinD 额度/凭据）；
  问题恢复后自动关闭；用户点掉后 24 小时内不重复提醒；
- 模型只能产 operation / info 阻碍，操作意见必须写「由你确认、系统不会自动下单」；
  模型不再返回的旧操作意见自动关闭，用户处理过的 24 小时冷却；
- 计划整批更新：旧 active 不返回就归档 dropped；模型空输出不清空已有计划；
  事实摘要没变时不调模型；
- 无密钥 / 并发占用 / 模型异常都不丢已有计划；定时任务写 job_runs 且不抛异常。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import plans, web
from stock_agent.config import get_settings
from stock_agent.database import (
    AgentBlocker,
    AgentPlan,
    AppSetting,
    Base,
    JobRun,
    Security,
    get_db,
)
from stock_agent.models import BlockerDraft, PlanDraft, PlanUpdate


def _factory() -> sessionmaker:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _settings(*, key: str = "test-key"):
    return replace(
        get_settings(),
        ark_api_key=key,
        feishu_webhook_url="",
        kb_mcp_token_file=Path("/tmp/no-such-kb-mcp-token-file"),
    )


def _security(
    session, *, market: str = "A", code: str = "000333", name: str = "美的集团"
) -> Security:
    row = Security(
        market=market,
        code=code,
        symbol=("sz" if market == "A" else "hk") + code,
        name=name,
        industry="家电",
        sector_template="general",
    )
    session.add(row)
    session.commit()
    return row


@pytest.fixture(autouse=True)
def isolated_system_checks(monkeypatch):
    """默认把与外部环境有关的两项检查固定住，需要时在用例里再覆盖。"""
    monkeypatch.delenv("KB_MCP_TOKEN", raising=False)
    from stock_agent import datasource
    from stock_agent.sources import ifind

    monkeypatch.setattr(
        datasource,
        "status",
        lambda db: {"status": "unknown", "down_groups": [], "message": ""},
    )
    monkeypatch.setattr(ifind, "daily_remaining", lambda: 50)


class FakeClient:
    def __init__(
        self,
        plans_out=None,
        blockers_out=None,
        summary: str = "计划更新",
        error: Exception | None = None,
        on_call=None,
    ) -> None:
        self.plans = plans_out or []
        self.blockers = blockers_out or []
        self.summary = summary
        self.error = error
        self.on_call = on_call
        self.calls: list[dict] = []

    def update_plans(self, payload: dict) -> PlanUpdate:
        self.calls.append(payload)
        if self.on_call is not None:
            self.on_call(payload)
        if self.error is not None:
            raise self.error
        return PlanUpdate(
            plans=[
                row if isinstance(row, PlanDraft) else PlanDraft(**row)
                for row in self.plans
            ],
            blockers=[
                row if isinstance(row, BlockerDraft) else BlockerDraft(**row)
                for row in self.blockers
            ],
            change_summary=self.summary,
        )


def test_missing_key_creates_authorization_blocker_and_clears_after_key() -> None:
    factory = _factory()
    with factory() as session:
        _security(session)
        no_key = _settings(key="")
        result = plans.refresh_plans(session, settings=no_key)
        assert result["updated"] is False
        assert result["skipped"] == "no-key"
        assert len(result["blockers"]) == 1
        blocker = result["blockers"][0]
        assert blocker["kind"] == "authorization"
        assert blocker["source"] == "system"
        assert "研究模型" in blocker["title"]
        assert blocker["status"] == "open"

        client = FakeClient(
            [
                {
                    "market": "A",
                    "code": "000333",
                    "title": "跟踪美的集团财报",
                    "detail": "等三季报发布后核对毛利率",
                    "reason": "持仓股",
                }
            ]
        )
        result = plans.refresh_plans(session, settings=_settings(), client=client)
        assert result["updated"] is True
        assert result["plans"][0]["title"] == "跟踪美的集团财报"
        assert result["plans"][0]["security_name"] == "美的集团"
        assert result["blockers"] == []
        assert result["stats"]["plans_created"] == 1
        row = session.scalars(select(AgentBlocker)).one()
        assert row.status == "done"
        assert row.resolved_at is not None


def test_plan_create_update_drop_and_digest_skip() -> None:
    factory = _factory()
    settings = _settings()
    with factory() as session:
        _security(session)
        client = FakeClient(
            [
                {
                    "market": "A",
                    "code": "000333",
                    "title": "计划一",
                    "detail": "看财报",
                    "reason": "自选",
                }
            ]
        )
        first = plans.refresh_plans(session, settings=settings, client=client)
        assert first["updated"] is True
        assert len(first["plans"]) == 1
        plan_id = first["plans"][0]["id"]
        assert first["plans"][0]["title"] == "计划一"
        payload = client.calls[0]
        assert "memory" in payload and "facts" in payload
        assert payload["current_plans"] == []
        assert payload["open_blockers"] == []
        assert "today" in payload

        # 事实没变：不再调模型
        second = plans.refresh_plans(session, settings=settings, client=client)
        assert second["updated"] is False
        assert second["skipped"] == "unchanged"
        assert len(client.calls) == 1

        updated = FakeClient(
            [
                {
                    "id": plan_id,
                    "market": "A",
                    "code": "000333",
                    "title": "计划一（更新）",
                    "detail": "等公告",
                    "reason": "更新",
                }
            ]
        )
        third = plans.refresh_plans(session, settings=settings, client=updated, force=True)
        assert third["updated"] is True
        assert third["stats"]["plans_updated"] == 1
        assert third["plans"][0]["id"] == plan_id
        assert third["plans"][0]["title"] == "计划一（更新）"

        # 模型返回完整列表：没被返回的旧 active 归档 dropped
        drop_client = FakeClient(
            [
                {
                    "market": "A",
                    "code": "000333",
                    "title": "计划二",
                    "detail": "新计划",
                    "reason": "新事实",
                }
            ]
        )
        fourth = plans.refresh_plans(
            session, settings=settings, client=drop_client, force=True
        )
        assert fourth["updated"] is True
        assert fourth["stats"]["plans_created"] == 1
        assert fourth["stats"]["plans_dropped"] == 1
        assert [row["title"] for row in plans.list_plans(session)] == ["计划二"]
        dropped = session.get(AgentPlan, plan_id)
        assert dropped.status == "dropped"


def test_unknown_security_and_unknown_ids_are_ignored() -> None:
    factory = _factory()
    with factory() as session:
        _security(session)
        client = FakeClient(
            plans_out=[
                {"id": 999, "title": "不存在的旧计划", "market": "A", "code": "000333"},
                {"title": "未知股票计划", "market": "A", "code": "999999"},
                {"market": "A", "code": "000333", "title": "有效计划"},
            ],
            blockers_out=[
                {
                    "market": "A",
                    "code": "999999",
                    "kind": "operation",
                    "title": "未知公司阻碍",
                },
                {"kind": "authorization", "title": "模型不能产授权阻碍"},
                {
                    "market": "A",
                    "code": "000333",
                    "kind": "info",
                    "title": "缺公告正文",
                    "detail": "公告没有正文",
                    "action_hint": "补下载公告",
                },
            ],
        )
        result = plans.refresh_plans(session, settings=_settings(), client=client)
        assert result["stats"]["plans_created"] == 1
        assert [row["title"] for row in result["plans"]] == ["有效计划"]
        assert [row["title"] for row in result["blockers"]] == ["缺公告正文"]
        assert result["blockers"][0]["kind"] == "info"
        assert result["blockers"][0]["plan_id"] == result["plans"][0]["id"]


def test_candidate_only_stock_from_facts_is_allowed() -> None:
    """找股候选里出现、但还没建档为 Security 的股票，模型可以挂计划 / 阻碍（不凭空造）。"""
    from stock_agent.database import SentinelCandidate

    factory = _factory()
    with factory() as session:
        now = datetime.now(UTC)
        session.add(
            SentinelCandidate(
                scan_date="2026-12-20",
                market="HK",
                code="00189",
                name="东岳集团",
                industry="化工",
                rank=1,
                score=7,
                total=7,
                hits_json="[]",
                snapshot_json="{}",
                created_at=now,
            )
        )
        session.commit()
        client = FakeClient(
            plans_out=[
                {
                    "market": "HK",
                    "code": "00189",
                    "title": "东岳集团：核对低估值与 ROE 回升",
                    "detail": "看年报",
                    "reason": "候选命中记忆口径",
                }
            ],
            blockers_out=[
                {
                    "market": "HK",
                    "code": "00189",
                    "kind": "operation",
                    "title": "东岳集团是否发起深度研究",
                    "detail": "候选命中口径，由你确认，系统不会自动下单。",
                    "action_hint": "确认是否发起研究",
                },
                {
                    "market": "HK",
                    "code": "99999",
                    "kind": "operation",
                    "title": "编造的股票",
                },
            ],
        )
        result = plans.refresh_plans(session, settings=_settings(), client=client)
        assert result["stats"]["plans_created"] == 1
        assert result["plans"][0]["security_id"] is None
        assert result["plans"][0]["title"] == "东岳集团：核对低估值与 ROE 回升"
        assert [row["title"] for row in result["blockers"]] == ["东岳集团是否发起深度研究"]
        assert result["blockers"][0]["security_id"] is None


def test_empty_model_output_keeps_plans_and_marks_no_change() -> None:
    factory = _factory()
    settings = _settings()
    with factory() as session:
        _security(session)
        plans.refresh_plans(
            session,
            settings=settings,
            client=FakeClient(
                [{"market": "A", "code": "000333", "title": "原计划"}]
            ),
        )
        result = plans.refresh_plans(
            session, settings=settings, client=FakeClient([], []), force=True
        )
        assert result["updated"] is False
        assert result["skipped"] == "no-change"
        assert [row["title"] for row in result["plans"]] == ["原计划"]

        again_client = FakeClient([], [])
        again = plans.refresh_plans(session, settings=settings, client=again_client)
        assert again["skipped"] == "unchanged"
        assert again_client.calls == []


def test_model_error_raises_plan_error_and_keeps_existing() -> None:
    factory = _factory()
    settings = _settings()
    with factory() as session:
        _security(session)
        plans.refresh_plans(
            session,
            settings=settings,
            client=FakeClient(
                [{"market": "A", "code": "000333", "title": "原计划"}]
            ),
        )
        broken = FakeClient(error=RuntimeError("模型超时"))
        with pytest.raises(plans.PlanError, match="生成计划失败"):
            plans.refresh_plans(
                session, settings=settings, client=broken, force=True
            )
        assert [row["title"] for row in plans.list_plans(session)] == ["原计划"]


def test_refresh_busy_when_lock_is_held() -> None:
    factory = _factory()
    with factory() as session:
        assert plans._lock.acquire(blocking=False)
        try:
            result = plans.refresh_plans(
                session, settings=_settings(), client=FakeClient()
            )
            assert result["updated"] is False
            assert result["skipped"] == "busy"
        finally:
            plans._lock.release()


def test_operation_blocker_cooldown_reopen_and_auto_close() -> None:
    factory = _factory()
    settings = _settings()
    draft_plan = {"market": "A", "code": "000333", "title": "跟踪美的集团"}
    draft_blocker = {
        "market": "A",
        "code": "000333",
        "kind": "operation",
        "title": "确认是否设到价提醒",
        "detail": "现价接近你之前记的位置；由你确认，系统不会自动下单。",
        "action_hint": "到个股页确认是否设提醒",
    }
    with factory() as session:
        _security(session)
        result = plans.refresh_plans(
            session,
            settings=settings,
            client=FakeClient([draft_plan], [draft_blocker]),
        )
        assert len(result["blockers"]) == 1
        blocker = result["blockers"][0]
        assert blocker["kind"] == "operation"
        assert blocker["source"] == "agent"
        assert blocker["plan_id"] == result["plans"][0]["id"]
        assert "不会自动下单" in blocker["detail"]

        resolved = plans.resolve_blocker(session, blocker["id"], "done")
        assert resolved["status"] == "done"
        assert resolved["resolved_at"]

        # 冷却期（24 小时）内模型再次提出同一条：不重新打开
        plans.refresh_plans(
            session,
            settings=settings,
            client=FakeClient([draft_plan], [draft_blocker]),
            force=True,
        )
        assert plans.list_open_blockers(session) == []
        row = session.get(AgentBlocker, blocker["id"])
        assert row.status == "done"

        # 冷却期过了：问题还在，重新打开
        row.resolved_at = datetime.now(UTC) - timedelta(hours=25)
        session.commit()
        plans.refresh_plans(
            session,
            settings=settings,
            client=FakeClient([draft_plan], [draft_blocker]),
            force=True,
        )
        assert [item["id"] for item in plans.list_open_blockers(session)] == [
            blocker["id"]
        ]

        # 模型不再返回：自动关闭
        plans.refresh_plans(
            session,
            settings=settings,
            client=FakeClient([draft_plan], []),
            force=True,
        )
        assert plans.list_open_blockers(session) == []
        assert session.get(AgentBlocker, blocker["id"]).status == "done"


def test_resolve_blocker_validates_status_and_missing_id() -> None:
    factory = _factory()
    with factory() as session:
        with pytest.raises(ValueError):
            plans.resolve_blocker(session, 1, "open")
        with pytest.raises(LookupError):
            plans.resolve_blocker(session, 404, "done")


def test_datasource_and_ifind_quota_blockers_sync(monkeypatch) -> None:
    factory = _factory()
    settings = _settings()
    from stock_agent import datasource
    from stock_agent.sources import ifind

    monkeypatch.setattr(
        datasource,
        "status",
        lambda db: {
            "status": "down",
            "down_groups": ["report", "announcement"],
            "message": "数据源不可用：report、announcement",
        },
    )
    monkeypatch.setattr(ifind, "daily_remaining", lambda: 0)
    with factory() as session:
        drafts, _throttled = plans.collect_system_blockers(session, settings)
        by_fp = {row["fingerprint"]: row for row in drafts}
        assert any(key.startswith("system:info:datasource:") for key in by_fp)
        assert "system:auth:ifind-quota" in by_fp
        assert any("数据源不可用" in row["title"] for row in drafts)
        assert any("额度已用完" in row["title"] for row in drafts)

        plans._sync_system_blockers(session, settings)
        open_rows = plans.list_open_blockers(session)
        assert len(open_rows) == 2
        assert {row["kind"] for row in open_rows} == {"info", "authorization"}

        # 数据源恢复、额度恢复：系统阻碍自动关闭
        monkeypatch.setattr(
            datasource, "status", lambda db: {"status": "ok", "down_groups": [], "message": ""}
        )
        monkeypatch.setattr(ifind, "daily_remaining", lambda: 10)
        plans._sync_system_blockers(session, settings)
        assert plans.list_open_blockers(session) == []


def test_user_resolved_system_blocker_returns_after_a_day(monkeypatch) -> None:
    factory = _factory()
    settings = _settings(key="")
    with factory() as session:
        plans._sync_system_blockers(session, settings)
        row = session.scalars(select(AgentBlocker)).one()
        assert row.fingerprint == "system:auth:ark"
        plans.resolve_blocker(session, row.id, "done")

        plans._sync_system_blockers(session, settings)
        session.refresh(row)
        assert row.status == "done"  # 24 小时内不重复提醒

        row.resolved_at = datetime.now(UTC) - timedelta(hours=25)
        session.commit()
        plans._sync_system_blockers(session, settings)
        session.refresh(row)
        assert row.status == "open"


def test_ifind_credential_probe_is_throttled_and_keeps_blocker(tmp_path, monkeypatch) -> None:
    token_file = tmp_path / "kb.env"
    token_file.write_text("KB_MCP_TOKEN=x", encoding="utf-8")
    settings = replace(_settings(), kb_mcp_token_file=token_file)
    calls: list[str] = []
    from stock_agent.sources import kb

    def fake_status(name: str) -> dict:
        calls.append(name)
        return {"error": "token 过期", "has_value": False}

    monkeypatch.setattr(kb, "secret_status", fake_status)
    factory = _factory()
    with factory() as session:
        plans._sync_system_blockers(session, settings)
        rows = session.scalars(select(AgentBlocker)).all()
        assert [row.fingerprint for row in rows] == [plans.IFIND_CRED_FP]
        assert rows[0].status == "open"
        assert calls == [settings.kb_secret_name]

        # 6 小时内再同步：不重新探测，也不因为「这轮没结论」把阻碍关掉
        drafts, throttled = plans.collect_system_blockers(session, settings)
        assert throttled is True
        assert drafts == []
        plans._sync_system_blockers(session, settings)
        rows = session.scalars(select(AgentBlocker)).all()
        assert [row.fingerprint for row in rows] == [plans.IFIND_CRED_FP]
        assert rows[0].status == "open"
        assert calls == [settings.kb_secret_name]

        # 节流窗口过了，这次凭据正常：旧阻碍关闭
        probe = session.get(AppSetting, plans.IFIND_CRED_PROBE_KEY)
        probe.value = (datetime.now(UTC) - timedelta(hours=7)).isoformat()
        session.commit()
        monkeypatch.setattr(kb, "secret_status", lambda name: {"has_value": True})
        plans._sync_system_blockers(session, settings)
        assert plans.list_open_blockers(session) == []
        assert len(calls) == 1


def test_ifind_credential_probe_skips_without_token_file(monkeypatch) -> None:
    calls: list[str] = []
    from stock_agent.sources import kb

    monkeypatch.setattr(
        kb, "secret_status", lambda name: calls.append(name) or {"has_value": False}
    )
    factory = _factory()
    with factory() as session:
        drafts, probed = plans.collect_system_blockers(session, _settings())
        assert probed is False
        assert not any(row["fingerprint"] == plans.IFIND_CRED_FP for row in drafts)
        assert calls == []


def test_scheduled_plans_records_job_run(monkeypatch) -> None:
    factory = _factory()
    monkeypatch.setattr(plans, "SessionLocal", factory)

    def fake_refresh(db, *, settings=None, force=False, client=None):
        return {
            "updated": True,
            "skipped": "",
            "change_summary": "补了一条计划",
            "stats": {"plans_created": 1, "plans_updated": 0, "plans_dropped": 0},
            "plans": [],
            "blockers": [],
        }

    monkeypatch.setattr(plans, "refresh_plans", fake_refresh)
    result = plans.run_scheduled_plans(_settings())
    assert result["updated"] is True
    with factory() as session:
        run = session.scalars(select(JobRun)).one()
        assert run.job_name == "agent_plan"
        assert run.status == "success"
        assert "已更新计划" in run.detail
        assert "补了一条计划" in run.detail
        assert run.finished_at is not None


def test_scheduled_plans_records_failure_without_raising(monkeypatch) -> None:
    factory = _factory()
    monkeypatch.setattr(plans, "SessionLocal", factory)

    def boom(db, *, settings=None, force=False, client=None):
        raise plans.PlanError("模型超时")

    monkeypatch.setattr(plans, "refresh_plans", boom)
    result = plans.run_scheduled_plans(_settings())
    assert result == {"updated": False, "skipped": "error"}
    with factory() as session:
        run = session.scalars(select(JobRun)).one()
        assert run.job_name == "agent_plan"
        assert run.status == "failed"
        assert "模型超时" in run.detail


@pytest.fixture()
def api_client(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'plans.db'}",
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


def test_plans_api_refresh_and_resolve_blocker(api_client, monkeypatch) -> None:
    api, factory = api_client
    with factory() as session:
        _security(session)
    monkeypatch.setattr(web, "settings", replace(web.settings, ark_api_key=""))
    missing = api.post("/api/plans/refresh")
    assert missing.status_code == 409
    assert "研究模型" in missing.json()["detail"]
    with factory() as session:
        blocker_id = session.scalars(select(AgentBlocker)).one().id

    listed = api.get("/api/plans")
    assert listed.status_code == 200
    body = listed.json()
    assert body["items"] == []
    assert [row["id"] for row in body["blockers"]] == [blocker_id]

    resolved = api.patch(f"/api/blockers/{blocker_id}", json={"status": "done"})
    assert resolved.status_code == 200
    assert resolved.json()["status"] == "done"
    assert api.get("/api/plans").json()["blockers"] == []
    assert api.patch(f"/api/blockers/{blocker_id}", json={"status": "bad"}).status_code == 400
    assert api.patch("/api/blockers/9999", json={"status": "done"}).status_code == 404


def test_plans_refresh_api_returns_result_and_handles_errors(api_client, monkeypatch) -> None:
    api, _factory = api_client
    seen: dict = {}

    def fake_refresh(db, *, settings=None, force=False, client=None):
        seen["force"] = force
        return {
            "updated": True,
            "skipped": "",
            "change_summary": "新增计划",
            "stats": {"plans_created": 1},
            "plans": [{"id": 1, "title": "计划"}],
            "blockers": [],
        }

    monkeypatch.setattr(plans, "refresh_plans", fake_refresh)
    response = api.post("/api/plans/refresh")
    assert response.status_code == 200
    body = response.json()
    assert body["updated"] is True
    assert body["plans"][0]["title"] == "计划"
    assert seen["force"] is True

    def boom(*args, **kwargs):
        raise plans.PlanError("模型挂了")

    monkeypatch.setattr(plans, "refresh_plans", boom)
    assert api.post("/api/plans/refresh").status_code == 502

    monkeypatch.setattr(
        plans, "refresh_plans", lambda *a, **k: {"updated": False, "skipped": "busy"}
    )
    assert api.post("/api/plans/refresh").status_code == 409


def test_configured_model_hides_stale_authorization_blocker(tmp_path, monkeypatch) -> None:
    """配置好模型服务后，旧的「还没有配置研究模型授权」阻碍卡不再返回给页面。"""
    factory = _factory()
    with factory() as session:
        plans._sync_system_blockers(session, _settings(key=""))
        rows = plans.list_open_blockers(session)
        assert [row["title"] for row in rows] == ["还没有配置研究模型授权"]

        configured = replace(
            _settings(key="test-key"),
            connections_file=tmp_path / "connections.json",
        )
        assert plans.list_open_blockers(session, configured) == []
        assert [
            row["title"] for row in plans.list_open_blockers(session, _settings(key=""))
        ] == ["还没有配置研究模型授权"]

        web.app.dependency_overrides[get_db] = lambda: session
        try:
            monkeypatch.setattr(web, "settings", configured)
            api = TestClient(web.app)
            assert api.get("/api/plans").json()["blockers"] == []
            assert api.get("/api/dashboard").json()["blockers"] == []
            assert api.get("/api/dashboard").json()["metrics"]["blocker_count"] == 0

            monkeypatch.setattr(web, "settings", _settings(key=""))
            unconfigured = TestClient(web.app)
            titles = [
                item["title"] for item in unconfigured.get("/api/plans").json()["blockers"]
            ]
            assert titles == ["还没有配置研究模型授权"]
        finally:
            web.app.dependency_overrides.clear()


def test_refresh_busy_and_no_key_branches_filter_stale_model_blocker() -> None:
    """配置好模型后，忙碌分支和没配模型分支的返回都按当前 settings 过滤旧阻碍。"""
    from stock_agent.database import AgentBlocker

    factory = _factory()
    with factory() as session:
        session.add(
            AgentBlocker(
                source="system",
                kind="authorization",
                title="还没有配置研究模型授权",
                detail="未配置模型服务",
                action_hint="去设置检查模型配置",
                fingerprint=plans.MODEL_AUTH_FP,
                status="open",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
        session.commit()
        assert plans._lock.acquire(blocking=False)
        try:
            busy = plans.refresh_plans(
                session, settings=_settings(key="test-key"), client=FakeClient()
            )
        finally:
            plans._lock.release()
        assert busy["skipped"] == "busy"
        assert busy["blockers"] == []

        no_key = plans.refresh_plans(
            session, settings=_settings(key=""), client=None
        )
        assert no_key["skipped"] == "no-key"
        assert [row["title"] for row in no_key["blockers"]] == [
            "还没有配置研究模型授权"
        ]
