"""研究工作台批 5 回归：回写与复核提醒。

覆盖：
- 研报请求带上当前账号研究项目的资料与笔记摘要（真实拼进模型请求），其他账号的项目数据不出现；
- 「要盯的事」一键转个股页判断点：幂等、跨账号 404、没有研报时也能在个股页判断清单看到；
- 复核提醒到期判定：要盯的事到期（今天/昨天算、明天不算）、到了下次复核日（今天算、明天不算）、
  失效条件被触发（broken / expired）进 alerts；重复跑不重复建；
- 今天页「知道了」「不用了」两种处理走统一待办反馈：写 AlertAck、留日志、可留原话；
- 后台按账号逐个跑，非主人账号不发外部通知（飞书等）；
- 计划事实与仪表盘能读到当前账号自己的研究项目，别的账号看不到。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from stock_agent import (
    auth,
    auth_routes,
    database,
    research,
    research_reminders,
    services,
    today_feed,
    trades,
    web,
)
from stock_agent.agent import ArkResearchClient
from stock_agent.app_settings import ResolvedLlm
from stock_agent.config import Settings
from stock_agent.database import (
    Alert,
    AlertAck,
    Analysis,
    AuthUser,
    Checkpoint,
    Document,
    PreferenceNote,
    Security,
    TodoFeedback,
    bind_user_scope,
    ensure_schema,
)
from stock_agent.models import (
    MarketSnapshot,
    ResearchReport,
    SecurityCandidate,
)

OWNER_PASSWORD = "owner-pass-123"
MEMBER_PASSWORD = "member-pass-123"


@pytest.fixture
def batch5_env(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'batch5.db'}",
        connect_args={"check_same_thread": False},
    )
    ensure_schema(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(research_reminders, "SessionLocal", factory)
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


def _scoped(env: SimpleNamespace, user_id: int):
    session = env.factory()
    bind_user_scope(session, user_id)
    return session


def _seed_project(
    env: SimpleNamespace,
    *,
    user_id: int,
    security_id: int = 1,
    material_title: str,
    material_content: str,
    note: str,
    next_review_date: str | None = None,
) -> int:
    with _scoped(env, user_id) as session:
        project, _ = research.enter_project(
            session, security_id=security_id, next_review_date=next_review_date
        )
        pid = int(project["id"])
        research.create_material(
            session,
            pid,
            category="financial_report",
            title=material_title,
            source="东方财富",
            url="https://example.com/report.pdf",
            evidence_level="fact",
            content=material_content,
        )
        research.save_note(session, pid, content=note, summary="预置笔记")
        return pid


def _report(candidate: SecurityCandidate) -> ResearchReport:
    return ResearchReport.model_validate(
        {
            "company": candidate.name,
            "security_code": candidate.code,
            "market": candidate.market,
            "industry": candidate.industry,
            "sector_template": candidate.sector_template,
            "data_as_of": "2025-12-31",
            "one_line_view": "公路车流稳定，关注分派率与特许经营期。",
            "research_priority": "medium",
            "business_model": "收费公路 REIT，收入来自通行费。",
            "financial_metrics": [],
            "strengths": [],
            "risks": [],
            "governance_and_accounting": [],
            "valuation_view": "按可分配金额分派率估算。",
            "target_price_status": "unresolved",
            "target_price_low": None,
            "target_price_high": None,
            "target_price_basis": "",
            "invalidation_condition": "通行费收入连续两个季度下滑",
            "valid_until": "2026-12-31",
            "undervaluation_hypotheses": [],
            "value_trap_risks": [],
            "catalysts": [],
            "scenarios": [
                {
                    "name": "base",
                    "thesis": "车流稳定",
                    "assumptions": ["路段不变"],
                    "signposts": ["年报披露"],
                }
            ],
            "verification_checklist": [],
            "missing_information": [],
            "disclaimer": "仅供研究，不构成投资建议。",
        }
    )


def test_report_request_includes_own_project_materials_and_note(batch5_env):
    _seed_project(
        batch5_env,
        user_id=1,
        material_title="主人资料：508001 年报摘要",
        material_content="【事实】2025 年通行费收入 12.34 亿元。",
        note="主人笔记：分红率按除权日口径核对。",
        next_review_date="2027-03-31",
    )
    _seed_project(
        batch5_env,
        user_id=1,
        security_id=2,
        material_title="主人另一只票资料",
        material_content="白酒库存周转",
        note="主人另一只票笔记",
    )
    _seed_project(
        batch5_env,
        user_id=2,
        material_title="成员私有资料：绝不该进主人请求",
        material_content="【事实】成员自己的内容 999 万。",
        note="成员私有笔记：独有暗号 MEMBER-ONLY-NOTE。",
    )

    with _scoped(batch5_env, 1) as session:
        ctx = research.report_context(session, 1)
        assert ctx is not None
        assert "truncated" not in ctx
        assert [m["title"] for m in ctx["materials"]] == ["主人资料：508001 年报摘要"]
        assert "12.34 亿元" in ctx["materials"][0]["excerpt"]
        assert "分红率按除权日口径核对" in ctx["note_excerpt"]
        text = __import__("json").dumps(ctx, ensure_ascii=False)
        assert "成员私有" not in text
        assert "MEMBER-ONLY-NOTE" not in text
        # 没有项目的票返回 None
        assert research.report_context(session, 999) is None

    with _scoped(batch5_env, 2) as session:
        member_ctx = research.report_context(session, 1)
        assert member_ctx is not None
        member_text = __import__("json").dumps(member_ctx, ensure_ascii=False)
        assert "成员私有资料" in member_text
        assert "MEMBER-ONLY-NOTE" in member_text
        assert "主人资料" not in member_text

    # 真实拼进模型请求：capture _structured 的 system / user
    owner_ctx = None
    with _scoped(batch5_env, 1) as session:
        owner_ctx = research.report_context(session, 1)
    assert owner_ctx is not None
    candidate = SecurityCandidate(
        market="A",
        code="508001",
        symbol="508001.SH",
        name="浙商沪杭甬REIT",
        industry="REIT",
        sector_template="reit",
    )
    market = MarketSnapshot(
        symbol="508001.SH",
        name="浙商沪杭甬REIT",
        currency="CNY",
        as_of="2026-12-31",
        last_price=3.2,
        raw={},
    )
    captured: dict[str, str] = {}

    def fake_structured(system: str, user: str, output_type, max_tokens: int = 0):
        captured["system"] = system
        captured["user"] = user
        raise RuntimeError("stop after capture")

    client = ArkResearchClient(Settings(ark_api_key="test-key"), model="test-model")
    client._structured = fake_structured  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="stop after capture"):
        client.deep_research(candidate, "原始披露材料正文", market, research_project=owner_ctx)
    assert "主人资料：508001 年报摘要" in captured["user"]
    assert "分红率按除权日口径核对" in captured["user"]
    assert "research_project" in captured["user"]
    assert "研究工作台背景" in captured["system"]
    assert "成员私有" not in captured["user"]
    assert "MEMBER-ONLY-NOTE" not in captured["user"]


def test_run_deep_research_passes_own_project_context_only(batch5_env, monkeypatch):
    _seed_project(
        batch5_env,
        user_id=1,
        material_title="主人资料：508001 年报摘要",
        material_content="【事实】2025 年通行费收入 12.34 亿元。",
        note="主人笔记：分红率按除权日口径核对。",
    )
    _seed_project(
        batch5_env,
        user_id=2,
        material_title="成员私有资料",
        material_content="成员内容",
        note="MEMBER-ONLY-NOTE",
    )
    seen: list[dict] = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def deep_research(
            self,
            candidate,
            context,
            market,
            previous_report=None,
            fundamentals=None,
            **kwargs,
        ):
            seen.append(dict(kwargs))
            return _report(candidate)

    monkeypatch.setattr(services, "ArkResearchClient", FakeClient)
    monkeypatch.setattr(services, "collect_documents", lambda *a, **k: ([], []))
    monkeypatch.setattr(services, "backfill_material_text", lambda *a, **k: (0, []))
    monkeypatch.setattr(services, "select_core_documents", lambda *a, **k: [])
    monkeypatch.setattr(
        services,
        "research_context",
        lambda *a, **k: "原始披露材料：通行费收入 12.34 亿元。",
    )
    monkeypatch.setattr(
        services,
        "fetch_market_snapshot",
        lambda candidate: MarketSnapshot(
            symbol=candidate.symbol,
            name=candidate.name,
            currency="CNY",
            as_of="2026-12-31",
            last_price=3.2,
            raw={},
        ),
    )
    monkeypatch.setattr(services, "fetch_financials", lambda *a, **k: None)
    monkeypatch.setattr(
        services,
        "resolve_llm",
        lambda *a, **k: ResolvedLlm(
            role="research",
            api_key="test-key",
            base_url="http://127.0.0.1:1",
            model="test-model",
            source="env",
            profile_id="",
            profile_name="",
            configured=True,
            timeout_seconds=5,
            max_retries=0,
            research_context_chars=2000,
            effort="",
        ),
    )
    settings = Settings(ark_api_key="test-key")

    with _scoped(batch5_env, 1) as session:
        services.run_deep_research(session, settings, 1)
        owner_project = research.report_context(session, 1)
        assert owner_project is not None
        assert owner_project["status"] == "concluded"
        assert owner_project["next_review_date"] == "2026-12-31"
    assert seen and "research_project" in seen[-1]
    owner_text = __import__("json").dumps(seen[-1]["research_project"], ensure_ascii=False)
    assert "主人资料：508001 年报摘要" in owner_text
    assert "分红率按除权日口径核对" in owner_text
    assert "成员私有" not in owner_text
    assert "MEMBER-ONLY-NOTE" not in owner_text

    with _scoped(batch5_env, 2) as session:
        services.run_deep_research(session, settings, 1)
    member_text = __import__("json").dumps(seen[-1]["research_project"], ensure_ascii=False)
    assert "成员私有资料" in member_text
    assert "MEMBER-ONLY-NOTE" in member_text
    assert "主人资料" not in member_text


def test_watch_item_convert_is_idempotent_scoped_and_visible_in_thesis(batch5_env):
    owner = _owner_client()
    member = _member_client()
    project = owner.post("/api/research/projects", json={"security_id": 1}).json()
    pid = project["id"]
    item = owner.post(
        f"/api/research/projects/{pid}/watch-items",
        json={"content": "核对 2026 年分红公告口径", "due_date": "2027-03-31"},
    ).json()
    assert item["converted_to_checkpoint"] is False

    # 跨账号不能转别人的要盯的事
    assert member.post(f"/api/research/watch-items/{item['id']}/convert").status_code == 404
    # 也没法通过自己的项目看到别人的要盯的事
    member_project = member.post("/api/research/projects", json={"security_id": 1}).json()
    member_watch = member.get(
        f"/api/research/projects/{member_project['id']}/watch-items"
    ).json()
    assert member_watch["total"] == 0

    first = owner.post(f"/api/research/watch-items/{item['id']}/convert")
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["created"] is True
    assert body["watch_item"]["converted_to_checkpoint"] is True
    cp_id = body["checkpoint"]["id"]
    assert body["watch_item"]["checkpoint_id"] == cp_id
    assert body["checkpoint"]["kind"] == "verification"
    assert body["checkpoint"]["due_at"].startswith("2027-03-31")

    again = owner.post(f"/api/research/watch-items/{item['id']}/convert").json()
    assert again["created"] is False
    assert again["checkpoint"]["id"] == cp_id

    # 没有研报也能在个股页判断清单里看到（个股页 /api/securities/{id}/thesis）
    thesis = owner.get("/api/securities/1/thesis")
    assert thesis.status_code == 200, thesis.text
    rows = thesis.json()["checkpoints"]
    assert [row["id"] for row in rows].count(cp_id) == 1
    assert rows[0]["text"] == "核对 2026 年分红公告口径"
    assert rows[0]["kind_label"] == "验证项"
    # 别的账号看不到这只票的判断点
    member_rows = member.get("/api/securities/1/thesis").json()["checkpoints"]
    assert all(row["id"] != cp_id for row in member_rows)


def _seed_reminder_data(env: SimpleNamespace, user_id: int, security_id: int = 1) -> dict:
    project_id = _seed_project(
        env,
        user_id=user_id,
        security_id=security_id,
        material_title=f"资料-{user_id}",
        material_content="内容",
        note="笔记",
        next_review_date="2026-12-31",
    )
    with _scoped(env, user_id) as session:
        due_today = research.create_watch_item(
            session, project_id, content="今天到期的事", due_date="2026-12-31"
        )
        due_yesterday = research.create_watch_item(
            session, project_id, content="昨天到期的事", due_date="2026-12-30"
        )
        due_tomorrow = research.create_watch_item(
            session, project_id, content="明天才到期的事", due_date="2027-01-01"
        )
        converted = research.create_watch_item(
            session, project_id, content="已转判断点的事", due_date="2026-12-31"
        )
        research.convert_watch_item_to_checkpoint(session, converted["id"])
        analysis = Analysis(
            security_id=security_id,
            analysis_type="deep_research",
            version=1,
            model="test-model",
            data_as_of="2026-12-31",
            payload_json="{}",
        )
        session.add(analysis)
        session.flush()
        broken = Checkpoint(
            security_id=security_id,
            analysis_id=analysis.id,
            version=1,
            kind="invalidation",
            text="通行费收入连续两个季度下滑",
            status="broken",
            resolve_note="已连续两季下滑",
        )
        expired = Checkpoint(
            security_id=security_id,
            analysis_id=analysis.id,
            version=1,
            kind="invalidation",
            text="另一条到期未验证的失效条件",
            status="expired",
            resolve_note="到期仍未验证",
        )
        session.add_all([broken, expired])
        session.commit()
        return {
            "project_id": project_id,
            "due_today_id": due_today["id"],
            "due_yesterday_id": due_yesterday["id"],
            "due_tomorrow_id": due_tomorrow["id"],
            "converted_id": converted["id"],
            "broken_id": broken.id,
            "expired_id": expired.id,
        }


def test_reminder_due_rules_idempotent_and_accounts_isolated(batch5_env):
    owner_seed = _seed_reminder_data(batch5_env, 1)
    with _scoped(batch5_env, 2) as session:
        member_project, _ = research.enter_project(session, security_id=1)
        member_item = research.create_watch_item(
            session, member_project["id"], content="成员到期的事", due_date="2026-12-31"
        )

    today = date(2026, 12, 31)
    with _scoped(batch5_env, 1) as session:
        result = research_reminders.sync_research_reminders(session, today=today)
        # 要盯到期 2（今天 + 昨天）、复核日 1、失效条件 2；明天到期 & 已转判断点的不生成
        assert result["watch"] == 2
        assert result["review"] == 1
        assert result["invalidation"] == 2
        assert result["created"] == 5
        alerts = list(session.scalars(select(Alert).order_by(Alert.id)).all())
        assert all(row.user_id == 1 for row in alerts)
        fingerprints = {row.fingerprint for row in alerts}
        assert f"research:watch:{owner_seed['due_today_id']}:2026-12-31" in fingerprints
        assert f"research:watch:{owner_seed['due_yesterday_id']}:2026-12-30" in fingerprints
        assert f"research:watch:{owner_seed['due_tomorrow_id']}:2027-01-01" not in fingerprints
        assert f"research:watch:{owner_seed['converted_id']}:2026-12-31" not in fingerprints
        assert f"research:review:{owner_seed['project_id']}:2026-12-31" in fingerprints
        assert f"checkpoint:{owner_seed['broken_id']}:broken" in fingerprints
        assert f"checkpoint:{owner_seed['expired_id']}:expired" in fingerprints
        # 提醒内容写清是哪只票、为什么提醒
        titles = [row.title for row in alerts]
        assert any("浙商沪杭甬REIT" in title and "要盯的事到期" in title for title in titles)
        assert any("浙商沪杭甬REIT" in title and "到了下次复核日" in title for title in titles)
        assert any("判断点被推翻" in title for title in titles)
        assert any("判断点到期未验证" in title for title in titles)

        again = research_reminders.sync_research_reminders(session, today=today)
        assert again["created"] == 0
        assert len(list(session.scalars(select(Alert)).all())) == 5

    with _scoped(batch5_env, 2) as session:
        member_result = research_reminders.sync_research_reminders(session, today=today)
        assert member_result["watch"] == 1
        member_alerts = list(session.scalars(select(Alert)).all())
        assert [row.user_id for row in member_alerts] == [2]
        assert member_alerts[0].fingerprint == f"research:watch:{member_item['id']}:2026-12-31"
        # 主人只看到自己的提醒
    with _scoped(batch5_env, 1) as session:
        assert all(row.user_id == 1 for row in session.scalars(select(Alert)).all())


def test_reminder_acknowledge_and_dismiss_via_todo_feedback(batch5_env):
    _seed_reminder_data(batch5_env, 1)
    with _scoped(batch5_env, 1) as session:
        research_reminders.sync_research_reminders(session, today=date(2026, 12, 31))
        alerts = list(session.scalars(select(Alert).order_by(Alert.id)).all())
        assert len(alerts) == 5
        watch_alert = next(row for row in alerts if row.fingerprint.startswith("research:watch:"))
        review_alert = next(row for row in alerts if row.fingerprint.startswith("research:review:"))
        watch_id, review_id = watch_alert.id, review_alert.id

    owner = _owner_client()
    dash = owner.get("/api/dashboard").json()
    research_cards = [
        row for row in dash["alerts"] if row["kind"] == "research" and not row["handled"]
    ]
    research_ids = {row["id"] for row in research_cards}
    assert watch_id in research_ids and review_id in research_ids
    assert len(research_ids) == 3  # 两条要盯到期 + 一条复核日
    other_watch_ids = [
        row["id"]
        for row in dash["alerts"]
        if row["kind"] == "research"
        and not row["handled"]
        and row["id"] not in (watch_id, review_id)
    ]
    for extra_id in other_watch_ids:
        ack_extra = owner.post(
            "/api/todo/feedback",
            json={"target_type": "alert", "target_id": extra_id, "action": "handled"},
        )
        assert ack_extra.status_code == 200, ack_extra.text

    # 知道了：写 AlertAck + 待办反馈日志，今天页不再出现未处理卡片
    handled = owner.post(
        "/api/todo/feedback",
        json={"target_type": "alert", "target_id": watch_id, "action": "handled"},
    )
    assert handled.status_code == 200, handled.text
    handled_body = handled.json()
    assert handled_body["target_kind"] == "research"
    assert handled_body["action"] == "handled"
    with _scoped(batch5_env, 1) as session:
        assert session.get(AlertAck, watch_id) is not None
        feedback = session.get(TodoFeedback, handled_body["id"])
        assert feedback.target_kind == "research"
        assert feedback.user_id == 1
        # 处理过后再跑同步不会重复建同一条提醒
        research_reminders.sync_research_reminders(session, today=date(2026, 12, 31))

    # 不用了：同样写 AlertAck，带原因与原话时追加偏好原话
    dismissed = owner.post(
        "/api/todo/feedback",
        json={
            "target_type": "alert",
            "target_id": review_id,
            "action": "dismissed",
            "reason": "later",
            "text": "这个月先不提醒复核",
        },
    )
    assert dismissed.status_code == 200, dismissed.text
    dismissed_body = dismissed.json()
    assert dismissed_body["target_kind"] == "research"
    assert dismissed_body["action"] == "dismissed"
    assert dismissed_body["reason"] == "later"
    assert dismissed_body["note_id"] is not None
    with _scoped(batch5_env, 1) as session:
        assert session.get(AlertAck, review_id) is not None
        note = session.get(PreferenceNote, dismissed_body["note_id"])
        assert note.text == "这个月先不提醒复核"
        assert note.source == "todo"

    dash_after = owner.get("/api/dashboard").json()
    remaining = [
        row["id"]
        for row in dash_after["alerts"]
        if row["kind"] == "research" and not row["handled"]
    ]
    assert remaining == []
    # 其他账号拿不到这条提醒（404）
    member = _member_client()
    denied = member.post(
        "/api/todo/feedback",
        json={"target_type": "alert", "target_id": review_id, "action": "handled"},
    )
    assert denied.status_code == 404


def test_background_reminders_notify_owner_only(batch5_env, monkeypatch):
    _seed_reminder_data(batch5_env, 1)
    with _scoped(batch5_env, 2) as session:
        member_project, _ = research.enter_project(session, security_id=1)
        research.create_watch_item(
            session, member_project["id"], content="成员到期提醒", due_date="2026-12-30"
        )

    sent_titles: list[str] = []

    class FakeNotifier:
        configured = True

        def send(self, title, body, link=None):
            sent_titles.append(title)
            return True

    monkeypatch.setattr(research_reminders, "build_notifier", lambda settings: FakeNotifier())
    # 固定"今天"为 2026-12-31，避免依赖运行日期
    monkeypatch.setattr(research_reminders, "beijing_today", lambda: date(2026, 12, 31))
    result = research_reminders.run_research_reminders(Settings(ark_api_key=""))
    assert result["users"] >= 2
    assert result["created"] >= 6
    # 只有主人账号的提醒发了外部通知
    assert sent_titles
    assert not any("成员" in title for title in sent_titles)
    assert any("研究复核" in title for title in sent_titles)
    with _scoped(batch5_env, 1) as session:
        owner_alerts = list(
            session.scalars(
                select(Alert).where(
                    Alert.fingerprint.like("research:%")
                    | Alert.fingerprint.like("checkpoint:%")
                )
            ).all()
        )
        assert owner_alerts and all(row.user_id == 1 for row in owner_alerts)
        assert all(row.sent for row in owner_alerts)
    with _scoped(batch5_env, 2) as session:
        member_alerts = list(
            session.scalars(
                select(Alert).where(
                    Alert.fingerprint.like("research:%")
                    | Alert.fingerprint.like("checkpoint:%")
                )
            ).all()
        )
        assert member_alerts and all(row.user_id == 2 for row in member_alerts)
        assert all(row.sent is False for row in member_alerts)


def test_plans_facts_and_dashboard_read_own_research_projects(batch5_env):
    _seed_project(
        batch5_env,
        user_id=1,
        material_title="主人资料",
        material_content="内容",
        note="主人笔记",
        next_review_date="2027-03-31",
    )
    with _scoped(batch5_env, 2) as session:
        member_project, _ = research.enter_project(session, security_id=1)
        research.create_watch_item(
            session, member_project["id"], content="成员自己要盯的事", due_date="2027-01-15"
        )

    from stock_agent import plans

    with _scoped(batch5_env, 1) as session:
        facts = plans.collect_plan_facts(session, Settings(ark_api_key=""))
        projects = facts["research_projects"]
        assert len(projects) == 1
        assert projects[0]["code"] == "508001"
        assert projects[0]["name"] == "浙商沪杭甬REIT"
        assert projects[0]["next_review_date"] == "2027-03-31"
        assert projects[0]["watch_items"] == 0

    with _scoped(batch5_env, 2) as session:
        facts = plans.collect_plan_facts(session, Settings(ark_api_key=""))
        projects = facts["research_projects"]
        assert len(projects) == 1
        assert projects[0]["watch_items"] == 1

    owner = _owner_client()
    member = _member_client()
    owner_dash = owner.get("/api/dashboard").json()
    assert len(owner_dash["research_projects"]) == 1
    assert owner_dash["research_projects"][0]["security"]["name"] == "浙商沪杭甬REIT"
    member_dash = member.get("/api/dashboard").json()
    assert len(member_dash["research_projects"]) == 1
    assert member_dash["research_projects"][0]["counts"]["watch_items"] == 1


def test_pending_signals_exclude_research_reminders(batch5_env):
    """研究复核提醒不进估值信号接口和任务路由，否则今天页同一张卡片会出现两次。"""
    _seed_reminder_data(batch5_env, 1)
    with _scoped(batch5_env, 1) as session:
        research_reminders.sync_research_reminders(session, today=date(2026, 12, 31))

    from stock_agent import signals, task_router

    with _scoped(batch5_env, 1) as session:
        research_ids = {
            row.id
            for row in session.scalars(
                select(Alert).where(
                    Alert.fingerprint.like("research:%")
                    | Alert.fingerprint.like("checkpoint:%")
                )
            ).all()
        }
        assert len(research_ids) == 5
        # 只有研究复核 / 判断点提醒、没有估值信号时，待处理信号必须为空
        assert signals.pending_signals(session) == []
        assert signals.pending_signal(session) is None
        # 研究提醒不占用估值信号的冷却期
        assert signals._in_cooldown(session, 1, days=30) is False
        since = datetime.now(UTC) - timedelta(days=1)
        assert task_router._valuation_events(session, since) == []

    owner = _owner_client()
    pending = owner.get("/api/signals/pending").json()["items"]
    assert [row for row in pending if row["id"] in research_ids] == []
    # 今天页仍然保留研究复核提醒卡，但只算研究复核，估值信号为 0
    dash = owner.get("/api/dashboard").json()
    assert len([row for row in dash["alerts"] if row["kind"] == "research"]) == 3
    assert len([row for row in dash["alerts"] if row["kind"] == "checkpoint"]) == 2

def test_watch_placeholder_analysis_not_counted_as_research(batch5_env):
    """转判断点建的 research_watch 占位不算「出过研报」，只有 deep_research 才计入。"""
    owner = _owner_client()
    project = owner.post("/api/research/projects", json={"security_id": 1}).json()
    item = owner.post(
        f"/api/research/projects/{project['id']}/watch-items",
        json={"content": "转判断点占位不算研报", "due_date": "2027-03-31"},
    ).json()
    converted = owner.post(f"/api/research/watch-items/{item['id']}/convert")
    assert converted.status_code == 200, converted.text
    with _scoped(batch5_env, 1) as session:
        placeholders = list(
            session.scalars(
                select(Analysis).where(Analysis.analysis_type == "research_watch")
            ).all()
        )
        assert len(placeholders) == 1
        assert trades._research_map(session) == {}
        session.add(
            Analysis(
                security_id=1,
                analysis_type="deep_research",
                version=1,
                model="test-model",
                data_as_of="2026-12-31",
                payload_json="{}",
            )
        )
        session.commit()
        mapped = trades._research_map(session)
        assert list(mapped) == [("A", "508001")]
        assert len(mapped[("A", "508001")]) == 1


def test_today_feed_pool_excludes_research_reminders(batch5_env):
    """研究复核提醒只在今天/待办卡出现，不能进今日推荐候选池。"""
    _seed_reminder_data(batch5_env, 1)
    with _scoped(batch5_env, 1) as session:
        research_reminders.sync_research_reminders(session, today=date(2026, 12, 31))
        research_ids = [
            row.id
            for row in session.scalars(select(Alert)).all()
            if (row.fingerprint or "").startswith("research:")
        ]
        assert len(research_ids) == 3
        pool = today_feed.collect_pool(session, Settings(ark_api_key=""))
        keys = {item["key"] for item in pool["items"]}
        assert not ({f"alert:{alert_id}" for alert_id in research_ids} & keys)
        assert all(item["kind"] != "research" for item in pool["items"])


def test_report_context_caps_total_json_length(batch5_env):
    """资料和笔记都很长时，背景 JSON 必须真正封顶在 max_chars 内。"""
    with _scoped(batch5_env, 1) as session:
        project, _ = research.enter_project(
            session, security_id=1, next_review_date="2027-03-31"
        )
        pid = int(project["id"])
        long_text = "通行费收入与分派率核对。" * 100
        for index in range(20):
            research.create_material(
                session,
                pid,
                category="financial_report",
                title=f"超长资料 {index}",
                source="东方财富",
                url="https://example.com/report.pdf",
                evidence_level="fact",
                content=long_text,
            )
        research.save_note(
            session, pid, content="很长的笔记：" + ("核对口径。" * 3998), summary="长笔记"
        )
        ctx = research.report_context(session, 1)
        assert ctx is not None
        assert ctx["truncated"] is True
        assert ctx["materials"]
        encoded = __import__("json").dumps(ctx, ensure_ascii=False, default=str)
        assert len(encoded) <= research.REPORT_CONTEXT_MAX_CHARS
        small = research.report_context(session, 1, max_chars=1000)
        assert small is not None
        small_encoded = __import__("json").dumps(small, ensure_ascii=False, default=str)
        assert len(small_encoded) <= 1000


def test_reminders_cleared_when_due_or_review_changes_or_target_deleted(batch5_env):
    """改到期日/复核日、删要盯的事/项目后旧未处理提醒作废，别的账号不受影响。"""
    owner_seed = _seed_reminder_data(batch5_env, 1)
    with _scoped(batch5_env, 2) as session:
        member_project, _ = research.enter_project(
            session, security_id=1, next_review_date="2026-12-31"
        )
        member_pid = int(member_project["id"])
        member_item = research.create_watch_item(
            session, member_pid, content="成员到期的事", due_date="2026-12-31"
        )
        member_watch_id = int(member_item["id"])
    today = date(2026, 12, 31)

    with _scoped(batch5_env, 1) as session:
        research_reminders.sync_research_reminders(session, today=today)
    with _scoped(batch5_env, 2) as session:
        research_reminders.sync_research_reminders(session, today=today)

    def _owner_fps() -> set[str]:
        with _scoped(batch5_env, 1) as session:
            return {
                row.fingerprint
                for row in session.scalars(select(Alert)).all()
                if (row.fingerprint or "").startswith("research:")
            }

    def _member_fps() -> set[str]:
        with _scoped(batch5_env, 2) as session:
            return {
                row.fingerprint
                for row in session.scalars(select(Alert)).all()
                if (row.fingerprint or "").startswith("research:")
            }

    assert len(_owner_fps()) == 3
    assert {
        f"research:watch:{member_watch_id}:2026-12-31",
        f"research:review:{member_pid}:2026-12-31",
    } <= _member_fps()

    # 改到期日：旧日期的未处理提醒作废，重跑也不按旧日期再生成
    with _scoped(batch5_env, 1) as session:
        research.update_watch_item(
            session, owner_seed["due_yesterday_id"], {"due_date": "2027-01-05"}
        )
    assert f"research:watch:{owner_seed['due_yesterday_id']}:2026-12-30" not in _owner_fps()
    with _scoped(batch5_env, 1) as session:
        research_reminders.sync_research_reminders(session, today=today)
    assert f"research:watch:{owner_seed['due_yesterday_id']}:2026-12-30" not in _owner_fps()

    # 删除要盯的事：对应提醒一并消失
    with _scoped(batch5_env, 1) as session:
        research.delete_watch_item(session, owner_seed["due_today_id"])
    assert not any(
        fp.startswith(f"research:watch:{owner_seed['due_today_id']}:")
        for fp in _owner_fps()
    )

    # 改复核日：旧复核提醒作废
    with _scoped(batch5_env, 1) as session:
        research.update_project(
            session, owner_seed["project_id"], {"next_review_date": "2027-02-01"}
        )
    assert (
        f"research:review:{owner_seed['project_id']}:2026-12-31" not in _owner_fps()
    )

    # 重跑研报把复核日改成新日期：旧复核提醒作废
    with _scoped(batch5_env, 1) as session:
        research.update_project(
            session, owner_seed["project_id"], {"next_review_date": "2026-12-31"}
        )
        research_reminders.sync_research_reminders(session, today=today)
        fps = {row.fingerprint for row in session.scalars(select(Alert)).all()}
        assert f"research:review:{owner_seed['project_id']}:2026-12-31" in fps
    with _scoped(batch5_env, 1) as session:
        research.mark_project_researched(session, 1, next_review_date="2027-03-31")
    assert (
        f"research:review:{owner_seed['project_id']}:2026-12-31" not in _owner_fps()
    )

    # 删除项目：复核提醒和要盯到期提醒一起清掉
    with _scoped(batch5_env, 1) as session:
        new_item = research.create_watch_item(
            session, owner_seed["project_id"], content="删项目前的提醒", due_date="2026-12-31"
        )
        new_item_id = int(new_item["id"])
    with _scoped(batch5_env, 1) as session:
        research_reminders.sync_research_reminders(session, today=today)
        fps = {row.fingerprint for row in session.scalars(select(Alert)).all()}
        assert f"research:watch:{new_item_id}:2026-12-31" in fps
    with _scoped(batch5_env, 1) as session:
        research.delete_project(session, owner_seed["project_id"])
        leftover = [
            row.fingerprint
            for row in session.scalars(select(Alert)).all()
            if (row.fingerprint or "").startswith("research:")
        ]
        assert leftover == []
    # 成员账号的提醒不受主人侧删除/改期影响
    assert {
        f"research:watch:{member_watch_id}:2026-12-31",
        f"research:review:{member_pid}:2026-12-31",
    } <= _member_fps()
