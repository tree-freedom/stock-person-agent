"""用户框架迭代 2：事件日志、埋点、助理/研报带最近事件、记进框架候选的测试。

要点：
- 关键动作都写 framework_events，每条带当时框架版本号；
- 写事件失败不影响原动作；
- 助理上下文带 framework.recent_events（90 天内、个股优先 + 全局、<=8 条、标题截断）；
- 助理提示词与研报提示词 / payload 带最近事件及「只作背景」约束；
- 「记进框架」只存 framework_candidates 一条 pending，不改真源、不升版，重复点不新增。
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import assistant, framework_events, web
from stock_agent.agent import ArkResearchClient
from stock_agent.config import Settings
from stock_agent.criteria import list_criteria, seed_defaults
from stock_agent.database import (
    Analysis,
    AssistantConversation,
    AssistantMessage,
    Base,
    Checkpoint,
    Criterion,
    FrameworkCandidate,
    FrameworkEvent,
    FrameworkVersion,
    PreferenceNote,
    Security,
    Trade,
    TrainingRule,
    get_db,
    utcnow,
)
from stock_agent.models import MarketSnapshot, SecurityCandidate
from stock_agent.prompts import assistant_system_prompt, research_system_prompt
from stock_agent.training import create_sim_account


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


def _last_event(factory: sessionmaker) -> FrameworkEvent:
    with factory() as session:
        row = session.scalars(
            select(FrameworkEvent).order_by(FrameworkEvent.id.desc()).limit(1)
        ).first()
        assert row is not None
        return row


def test_key_actions_record_events_with_current_version(
    factory: sessionmaker, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    with factory() as session:
        seed_defaults(session)
        security = Security(
            market="A", code="600519", symbol="sh600519", name="贵州茅台", industry="白酒"
        )
        session.add(security)
        session.flush()
        analysis = Analysis(
            security_id=security.id,
            analysis_type="deep_research",
            version=1,
            model="test-model",
            data_as_of="2026-11-30",
            payload_json="{}",
        )
        session.add(analysis)
        session.flush()
        checkpoint = Checkpoint(
            security_id=security.id,
            analysis_id=analysis.id,
            version=1,
            kind="confirm",
            text="毛利率回到 50% 以上",
            status="open",
        )
        note = PreferenceNote(
            market="A",
            code="600519",
            name="贵州茅台",
            reason="unclear",
            text="看不懂的生意不碰",
            active=True,
        )
        session.add_all([checkpoint, note])
        session.commit()
        criterion_id = list_criteria(session)[0].id
        security_id = security.id
        checkpoint_id = checkpoint.id
        note_id = note.id

    # 1) 记一笔实盘交易 → trade_add，带当时版本
    response = client.post(
        "/api/trades",
        json={
            "market": "A",
            "code": "600519",
            "side": "buy",
            "trade_date": "2026-11-01",
            "price": 1400.0,
            "shares": 100.0,
            "name": "贵州茅台",
            "reason_tag": "估值便宜",
        },
    )
    assert response.status_code == 200, response.text
    trade_id = response.json()["id"]
    version = client.get("/api/framework").json()["version"]
    event = _last_event(factory)
    assert event.kind == "trade_add"
    assert event.framework_version == version
    assert event.security_id == security_id
    assert event.ref_type == "trade" and event.ref_id == trade_id
    assert "贵州茅台" in event.title and "买入" in event.title
    assert json.loads(event.detail_json)["side"] == "buy"

    # 2) 改交易 / 删交易
    changed = client.patch(
        f"/api/trades/{trade_id}",
        json={"side": "hold", "trade_date": "2026-11-02", "price": 1410.0, "shares": 100.0},
    )
    assert changed.status_code == 200, changed.text
    event = _last_event(factory)
    assert event.kind == "trade_update" and event.ref_id == trade_id
    assert "改交易" in event.title
    removed = client.delete(f"/api/trades/{trade_id}")
    assert removed.status_code == 200, removed.text
    event = _last_event(factory)
    assert event.kind == "trade_delete" and event.ref_id == trade_id
    assert "删交易" in event.title and "贵州茅台" in event.title

    # 3) 改口径 → 升一版，事件带新版本
    before_version = client.get("/api/framework").json()["version"]
    changed = client.patch(f"/api/criteria/{criterion_id}", json={"value": 25.0})
    assert changed.status_code == 200, changed.text
    after = client.get("/api/framework").json()
    assert after["version"] == before_version + 1
    event = _last_event(factory)
    assert event.kind == "criterion_change"
    assert event.framework_version == after["version"]
    assert event.ref_type == "criterion" and event.ref_id == criterion_id
    assert "改口径" in event.title
    assert json.loads(event.detail_json)["value"] == 25.0

    # 4) 发起研究（后台任务打成空函数，只看事件）
    class _FakeProgress:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def start(self) -> None:
            pass

    monkeypatch.setattr(web, "run_research_job", lambda *args, **kwargs: None)
    monkeypatch.setattr(web, "ResearchProgress", _FakeProgress)
    response = client.post(f"/api/securities/{security_id}/research")
    assert response.status_code == 200, response.text
    event = _last_event(factory)
    assert event.kind == "research_start"
    assert event.security_id == security_id
    assert event.ref_type == "security" and event.ref_id == security_id
    assert "贵州茅台" in event.title
    assert event.framework_version == client.get("/api/framework").json()["version"]

    # 5) 判定判断点
    response = client.patch(
        f"/api/checkpoints/{checkpoint_id}", json={"status": "confirmed", "note": "财报确认"}
    )
    assert response.status_code == 200, response.text
    event = _last_event(factory)
    assert event.kind == "checkpoint_judge"
    assert event.security_id == security_id
    assert event.ref_type == "checkpoint" and event.ref_id == checkpoint_id
    assert "已成立" in event.title

    # 6) 偏好启停
    response = client.patch(f"/api/preferences/notes/{note_id}", json={"active": False})
    assert response.status_code == 200, response.text
    event = _last_event(factory)
    assert event.kind == "preference_active"
    assert "停用偏好" in event.title
    assert json.loads(event.detail_json)["active"] is False

    # 7) 采纳 / 停用训练规则
    with factory() as session:
        pending_rule = TrainingRule(
            text="只在 PE 三年分位低于 30% 时加仓", target="preference", status="pending"
        )
        adopted_rule = TrainingRule(
            text="单票不超过三成", target="preference", status="adopted"
        )
        session.add_all([pending_rule, adopted_rule])
        session.commit()
        pending_id, adopted_id = pending_rule.id, adopted_rule.id
    response = client.post(f"/api/training/rules/{pending_id}/adopt")
    assert response.status_code == 200, response.text
    event = _last_event(factory)
    assert event.kind == "rule_adopt" and event.ref_id == pending_id
    assert "采纳规则" in event.title
    response = client.post(f"/api/training/rules/{adopted_id}/dismiss")
    assert response.status_code == 200, response.text
    event = _last_event(factory)
    assert event.kind == "rule_dismiss" and event.ref_id == adopted_id
    assert "停用已采纳规则" in event.title
    assert json.loads(event.detail_json)["was_adopted"] is True

    # 8) 规则草案（业务函数打桩，只看埋点）
    monkeypatch.setattr(
        web, "draft_rules", lambda db, source="sim": {"rules": [], "generated": 2}
    )
    response = client.post("/api/training/rules/draft")
    assert response.status_code == 200, response.text
    event = _last_event(factory)
    assert event.kind == "rule_draft"
    assert "2 条" in event.title
    assert json.loads(event.detail_json)["generated"] == 2
    assert json.loads(event.detail_json)["source"] == "sim"


def test_sim_order_events_recorded(
    factory: sessionmaker, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import stock_agent.training as training_module

    with factory() as session:
        create_sim_account(session, 100000.0)
    # 不让撮合去拉行情：只验下单 / 改单 / 撤单事件
    monkeypatch.setattr(training_module, "match_pending_orders", lambda *a, **k: None)

    response = client.post(
        "/api/training/orders",
        json={
            "market": "A",
            "code": "600519",
            "name": "贵州茅台",
            "side": "buy",
            "price": 1.0,
            "shares": 100.0,
        },
    )
    assert response.status_code == 200, response.text
    order_id = response.json()["id"]
    event = _last_event(factory)
    assert event.kind == "order_create" and event.ref_id == order_id
    assert "模拟下单" in event.title

    response = client.patch(f"/api/training/orders/{order_id}", json={"price": 1.1})
    assert response.status_code == 200, response.text
    event = _last_event(factory)
    assert event.kind == "order_update" and event.ref_id == order_id
    assert "改模拟委托" in event.title

    cancelled = client.post(f"/api/training/orders/{order_id}/cancel")
    assert cancelled.status_code == 200, cancelled.text
    event = _last_event(factory)
    assert event.kind == "order_cancel" and event.ref_id == order_id
    assert "撤模拟委托" in event.title


def test_event_write_failure_does_not_break_action(
    factory: sessionmaker, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    with factory() as session:
        seed_defaults(session)
        criterion_id = list_criteria(session)[0].id

    def boom(*args, **kwargs):
        raise RuntimeError("event store down")

    monkeypatch.setattr(framework_events, "record_event", boom)
    response = client.post(
        "/api/trades",
        json={
            "market": "A",
            "code": "600519",
            "side": "buy",
            "trade_date": "2026-11-01",
            "price": 1400.0,
            "shares": 100.0,
            "name": "贵州茅台",
        },
    )
    assert response.status_code == 200, response.text
    changed = client.patch(f"/api/criteria/{criterion_id}", json={"value": 25.0})
    assert changed.status_code == 200, changed.text
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(Trade)) == 1
        row = session.get(Criterion, criterion_id)
        assert row is not None and row.value == 25.0
        assert session.scalar(select(func.count()).select_from(FrameworkEvent)) == 0


def test_assistant_context_includes_recent_events(factory: sessionmaker) -> None:
    with factory() as session:
        seed_defaults(session)
        target = Security(market="A", code="600519", symbol="sh600519", name="贵州茅台")
        other = Security(market="A", code="000333", symbol="sz000333", name="美的集团")
        session.add_all([target, other])
        session.commit()
        target_event = framework_events.record_event(
            session,
            "trade_add",
            title="记一笔交易：买入 贵州茅台（实盘）",
            security_id=target.id,
            ref_type="trade",
            ref_id=1,
        )
        global_event = framework_events.record_event(
            session,
            "criterion_change",
            title="改口径：PE 三年分位低" + "说明" * 40,
        )
        other_event = framework_events.record_event(
            session,
            "trade_add",
            title="记一笔交易：买入 美的集团（实盘）",
            security_id=other.id,
            ref_type="trade",
            ref_id=2,
        )
        old = FrameworkEvent(
            kind="trade_add",
            title="很久以前的事件",
            security_id=target.id,
            framework_version=1,
            created_at=utcnow() - timedelta(days=120),
        )
        session.add(old)
        session.commit()
        old_id = old.id

        context = assistant.build_context(session, target.id, "按我的框架和最近动作说说")
        fw = context["payload"]["framework"]
        events = fw["recent_events"]
        ids = [item["id"] for item in events]
        assert target_event in ids and global_event in ids
        assert other_event not in ids and old_id not in ids
        assert all(set(item) == {"id", "kind", "title", "date"} for item in events)
        assert events[0]["id"] == global_event
        assert events[0]["title"].endswith("…")
        assert len(events[0]["title"]) <= framework_events.RECENT_EVENT_TITLE_CHARS + 1
        assert events[1]["date"] == utcnow().astimezone(
            framework_events.BEIJING
        ).date().isoformat()

        # 不传个股时：其他股票的事件也在（全局视角）
        global_ctx = assistant.build_context(session, None, "最近做了什么")
        global_events = global_ctx["payload"]["framework"]["recent_events"]
        assert other_event in [item["id"] for item in global_events]

        # 条数上限 8 条，最近的在前
        for index in range(10):
            framework_events.record_event(
                session, "criterion_change", title=f"全局事件 {index}"
            )
        capped = assistant.build_context(session, None, "最近做了什么")["payload"][
            "framework"
        ]["recent_events"]
        assert len(capped) == framework_events.RECENT_EVENT_LIMIT
        assert capped[0]["title"] == "全局事件 9"
        session.commit()


def test_research_payload_and_prompt_carry_recent_events() -> None:
    settings = replace(Settings(), ark_api_key="test-key")
    client = ArkResearchClient(settings)
    captured: dict[str, str] = {}

    def fake_structured(system: str, user: str, output_type, max_tokens: int = 0):
        captured["system"] = system
        captured["user"] = user
        return None

    client._structured = fake_structured  # type: ignore[method-assign]
    security = SecurityCandidate(
        market="A", code="600519", symbol="600519.SH", name="测试公司"
    )
    market = MarketSnapshot(symbol=security.symbol, currency="CNY", as_of="2026-12-01")
    recent = [
        {
            "id": 7,
            "kind": "trade_add",
            "title": "记一笔交易：买入 贵州茅台（实盘）",
            "date": "2026-12-17",
        }
    ]
    client.deep_research(security, "材料", market, recent_events=recent)
    user = captured["user"]
    start = user.index('{"security"')
    end = user.index("\n\n原始披露材料：")
    payload = json.loads(user[start:end])
    assert payload["recent_framework_events"] == recent
    prompt = research_system_prompt("general", "{}")
    assert "recent_framework_events" in prompt
    assert "只作背景" in prompt
    assert "不是关于这家公司的事实证据" in prompt
    assert "不能写进 evidence" in prompt
    assert "不得编造" in prompt
    assistant_prompt = assistant_system_prompt("2026-12-17")
    assert "framework.recent_events" in assistant_prompt
    assert "事件 #编号" in assistant_prompt


def test_candidate_save_is_pending_and_does_not_change_framework(
    factory: sessionmaker, client: TestClient
) -> None:
    with factory() as session:
        seed_defaults(session)
        conversation = AssistantConversation(title="测试对话")
        session.add(conversation)
        session.flush()
        message = AssistantMessage(
            conversation_id=conversation.id,
            role="assistant",
            content="依据框架 v1 · criteria:1（PE 三年分位低），这只票当前不满足。",
            sources_json='["我的框架 v1"]',
            model="test-model",
        )
        user_message = AssistantMessage(
            conversation_id=conversation.id, role="user", content="按我的框架，这只票缺什么"
        )
        session.add_all([message, user_message])
        session.commit()
        message_id = message.id
        user_message_id = user_message.id
        conversation_id = conversation.id

    before = client.get("/api/framework").json()
    assert before["version"] == 1
    assert before["candidates"] == []
    layers_before = json.dumps(before["layers"], ensure_ascii=False)

    saved = client.post(
        f"/api/assistant/messages/{message_id}/candidate",
        json={"text": "  我只做看得懂的生意，看不懂的不碰  "},
    )
    assert saved.status_code == 200, saved.text
    candidate = saved.json()
    assert candidate["status"] == "pending"
    assert candidate["source"] == "assistant"
    assert candidate["text"] == "我只做看得懂的生意，看不懂的不碰"
    assert candidate["framework_version"] == 1

    after = client.get("/api/framework").json()
    assert after["version"] == before["version"]
    assert after["digest"] == before["digest"]
    assert json.dumps(after["layers"], ensure_ascii=False) == layers_before
    assert [item["id"] for item in after["candidates"]] == [candidate["id"]]

    # 同一条回答重复保存：返回原条，不新增
    again = client.post(
        f"/api/assistant/messages/{message_id}/candidate", json={"text": "换一句话"}
    )
    assert again.status_code == 200, again.text
    assert again.json()["id"] == candidate["id"]
    assert again.json()["text"] == candidate["text"]

    with factory() as session:
        assert session.scalar(select(func.count()).select_from(FrameworkCandidate)) == 1
        assert session.scalar(select(func.count()).select_from(FrameworkVersion)) == 1
        assert session.scalar(select(func.count()).select_from(PreferenceNote)) == 0
        assert session.scalar(select(func.count()).select_from(TrainingRule)) == 0
        events = list(
            session.scalars(
                select(FrameworkEvent).where(FrameworkEvent.kind == "framework_candidate")
            ).all()
        )
        assert len(events) == 1
        assert events[0].ref_id == candidate["id"]
        assert json.loads(events[0].detail_json) == {
            "message_id": message_id,
            "conversation_id": conversation_id,
        }

    assert (
        client.post(
            f"/api/assistant/messages/{message_id}/candidate", json={"text": "   "}
        ).status_code
        == 400
    )
    assert (
        client.post(
            f"/api/assistant/messages/{message_id}/candidate", json={"text": "长" * 301}
        ).status_code
        == 400
    )
    assert (
        client.post("/api/assistant/messages/999999/candidate", json={"text": "x"}).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/assistant/messages/{user_message_id}/candidate", json={"text": "x"}
        ).status_code
        == 400
    )

def test_trade_update_event_when_naive_and_aware_rows_mix(
    factory: sessionmaker, client: TestClient
) -> None:
    """库里旧行是 naive、同会话刚改的行是 aware：比较时间不能抛 TypeError 把事件吞掉。"""
    with factory() as session:
        session.add(
            Trade(
                market="A",
                code="600519",
                name="贵州茅台",
                side="buy",
                trade_date="2026-10-01",
                price=1400.0,
                shares=100.0,
                amount=140000.0,
                reason="历史记录",
                account="real",
            )
        )
        session.commit()

    created = client.post(
        "/api/trades",
        json={
            "market": "A",
            "code": "600519",
            "side": "buy",
            "trade_date": "2026-11-01",
            "price": 1410.0,
            "shares": 100.0,
            "name": "贵州茅台",
        },
    )
    assert created.status_code == 200, created.text
    trade_id = created.json()["id"]

    changed = client.patch(
        f"/api/trades/{trade_id}",
        json={
            "side": "buy",
            "trade_date": "2026-11-02",
            "price": 1415.0,
            "shares": 100.0,
            "reason": "改一笔",
        },
    )
    assert changed.status_code == 200, changed.text
    with factory() as session:
        event = session.scalars(
            select(FrameworkEvent).order_by(FrameworkEvent.id.desc()).limit(1)
        ).first()
        assert event is not None
        assert event.kind == "trade_update" and event.ref_id == trade_id
