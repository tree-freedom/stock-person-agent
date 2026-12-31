"""AI 投资助理：只读问答的接口、上下文拼装、会话落库与流式输出。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import APIConnectionError, APIError
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from stock_agent import assistant, assistant_permissions, assistant_tools, research, web
from stock_agent.agent import ArkResearchClient
from stock_agent.config import Settings
from stock_agent.database import (
    Analysis,
    AppSetting,
    AssistantConversation,
    AssistantMessage,
    Base,
    Checkpoint,
    Document,
    MemoryDocument,
    MemoryRevision,
    PriceTrigger,
    Security,
    SecurityUniverse,
    Session,
    UserSetting,
    Watchlist,
    get_db,
)
from stock_agent.models import ResearchReport
from stock_agent.prompts import assistant_system_prompt


@pytest.fixture(autouse=True)
def fake_model(monkeypatch):
    class FakeArkClient:
        pieces: list[str] = [
            "美的集团 PE(TTM) 12.3，处于近三年 35% 分位。",
            "\n- 以上只是数据整理，不构成投资建议。",
        ]
        error: Exception | None = None
        calls: list[dict] = []

        def __init__(
            self, settings, event_sink=None, on_token=None, model=None, effort="", llm=None
        ):
            self.settings = settings
            self.model = model
            self.effort = effort
            self.llm = llm

        def chat_stream(self, system, messages, max_tokens=2400):
            FakeArkClient.calls.append(
                {
                    "model": self.model,
                    "effort": self.effort,
                    "llm": self.llm,
                    "system": system,
                    "messages": messages,
                    "max_tokens": max_tokens,
                }
            )
            yield from FakeArkClient.pieces
            if FakeArkClient.error is not None:
                raise FakeArkClient.error

    monkeypatch.setattr(assistant, "ArkResearchClient", FakeArkClient)
    return FakeArkClient


def _report() -> ResearchReport:
    return ResearchReport.model_validate(
        {
            "company": "美的集团",
            "security_code": "000333",
            "market": "A",
            "industry": "家用电器",
            "sector_template": "consumer",
            "data_as_of": "2026-11-30",
            "one_line_view": "白电现金流稳，估值处于中位。",
            "claim_statement": "若 2027 年净利率维持 10%，估值中枢可回到 15 倍 PE。",
            "research_priority": "medium",
            "business_model": "空调、冰洗和工业技术，多渠道销售。",
            "financial_metrics": [
                {
                    "name": "毛利率",
                    "current_value": "26.8%",
                    "prior_value": "26.1%",
                    "trend": "improving",
                    "interpretation": "原材料回落带动毛利率小幅改善。",
                }
            ],
            "strengths": [
                {"title": "现金流", "analysis": "经营现金流长期高于净利润。", "confidence": "high"}
            ],
            "risks": [
                {
                    "title": "外销波动",
                    "analysis": "海外需求与汇率影响收入。",
                    "confidence": "medium",
                }
            ],
            "governance_and_accounting": [],
            "valuation_view": "PE(TTM) 12.3，近三年 35% 分位，不贵也不便宜。",
            "target_price_status": "resolved",
            "target_price_low": 72.0,
            "target_price_high": 85.0,
            "target_price_basis": "归一化 EPS × 14-16 倍 PE。",
            "invalidation_condition": "毛利率连续两季低于 24%。",
            "valid_until": "2027-04-30",
            "undervaluation_hypotheses": [],
            "value_trap_risks": [
                {
                    "title": "地产拖累",
                    "analysis": "新房交付下滑影响家电需求。",
                    "confidence": "medium",
                }
            ],
            "catalysts": [
                {
                    "title": "以旧换新",
                    "category": "policy",
                    "time_window": "2027 上半年",
                    "impact_path": "补贴拉动内销出货。",
                    "priced_in": "partial",
                    "confirmation_signals": ["内销出货同比转正"],
                    "invalidation_conditions": ["补贴提前退出"],
                    "confidence": "medium",
                }
            ],
            "scenarios": [
                {
                    "name": "bull",
                    "thesis": "外销放量",
                    "assumptions": ["海外渠道扩张"],
                    "signposts": ["外销增速>15%"],
                },
                {
                    "name": "base",
                    "thesis": "稳增长",
                    "assumptions": ["内销持平"],
                    "signposts": ["收入增速 8%"],
                },
                {
                    "name": "bear",
                    "thesis": "需求走弱",
                    "assumptions": ["地产继续下滑"],
                    "signposts": ["收入负增长"],
                },
            ],
            "verification_checklist": ["2026 年报毛利率是否维持 26% 以上"],
            "missing_information": ["分渠道收入拆分"],
            "disclaimer": "不构成投资建议。",
        }
    )


@dataclass
class Desk:
    client: TestClient
    factory: sessionmaker
    engine: object
    settings: Settings
    meidi_id: int
    maotai_id: int
    tencent_id: int


@pytest.fixture
def desk(tmp_path, monkeypatch, fake_model) -> Desk:
    db_path = tmp_path / "assistant.db"
    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    settings = Settings(
        ark_api_key="test-key",
        ark_model="test-model",
        feishu_webhook_url="",
        enable_scheduler=False,
        database_url=f"sqlite:///{db_path}",
        document_dir=tmp_path / "documents",
    )
    settings.ensure_directories()
    monkeypatch.setattr(web, "settings", settings)

    with factory() as session:
        meidi = Security(
            market="A", code="000333", symbol="sz000333", name="美的集团", industry="家电"
        )
        maotai = Security(
            market="A", code="600519", symbol="sh600519", name="贵州茅台", industry="白酒"
        )
        tencent = Security(
            market="HK", code="00700", symbol="hk00700", name="腾讯控股", industry="互联网"
        )
        session.add_all([meidi, maotai, tencent])
        session.flush()
        session.add(Watchlist(security_id=meidi.id, thesis_note="白电龙头，等渠道库存见底"))
        session.add(
            Document(
                security_id=meidi.id,
                doc_type="announcement",
                title="美的集团 2026 年三季报",
                published_at="2026-10-28",
                source_name="巨潮",
                source_url="https://static.example.test/000333-2026q3.pdf",
            )
        )
        analysis = Analysis(
            security_id=meidi.id,
            analysis_type="deep_research",
            version=2,
            model="test-model",
            data_as_of="2026-11-30",
            payload_json=_report().model_dump_json(),
        )
        session.add(analysis)
        session.flush()
        session.add(
            Checkpoint(
                security_id=meidi.id,
                analysis_id=analysis.id,
                version=2,
                kind="confirm",
                text="2026Q3 毛利率回到 27% 以上",
                status="open",
                due_at=datetime(2027, 4, 30, tzinfo=UTC),
            )
        )
        session.add(
            PriceTrigger(
                security_id=meidi.id,
                direction="at_or_below",
                target_price=60.0,
                status="active",
                note="回到 60 以下看一眼",
            )
        )
        session.commit()
        ids = (meidi.id, maotai.id, tencent.id)

    monkeypatch.setattr(
        assistant,
        "security_brief",
        lambda session, security: {
            "as_of": "2026-12-16",
            "last_price": 68.5,
            "market_cap": 520e9,
            "pe_ttm": 12.3,
            "pb": 2.4,
            "return_1y_pct": 8.6,
            "distance_from_52w_high_pct": -12.4,
            "pe_percentile_3y": 35.0,
            "pb_percentile_3y": 40.0,
            "roe_now": 22.9,
            "roe_trend_3y": "stable",
            "documents": 3,
            "latest_document": "2026-10-28",
            "warning": "",
        },
    )
    monkeypatch.setattr(
        assistant,
        "security_financials",
        lambda security: {
            "source": "东财F10",
            "currency": "CNY",
            "report_date": "2026-09-30",
            "report_period": "2026Q3",
            "annual": [
                {
                    "report_date": "2025-12-31",
                    "period": "2025年报",
                    "revenue": 4.0e11,
                    "revenue_yoy_pct": 9.5,
                    "net_profit_parent": 4.0e10,
                    "net_profit_parent_yoy_pct": 11.2,
                    "gross_margin_pct": 26.8,
                    "net_margin_pct": 10.0,
                    "eps": 5.2,
                    "roe_pct": 22.9,
                    "debt_asset_ratio_pct": 61.0,
                }
            ],
            "latest": {
                "report_date": "2026-09-30",
                "period": "2026Q3",
                "revenue": 1.1e11,
                "revenue_yoy_pct": 8.1,
                "net_profit_parent": 1.1e10,
                "net_profit_parent_yoy_pct": 9.4,
                "gross_margin_pct": 26.9,
                "net_margin_pct": 10.0,
                "eps": 1.4,
                "roe_pct": 5.8,
                "debt_asset_ratio_pct": 60.2,
            },
            "warning": "",
        },
    )
    monkeypatch.setattr(
        assistant,
        "positions",
        lambda session: [
            {
                "market": "A",
                "code": "000333",
                "name": "美的集团",
                "shares": 100.0,
                "avg_cost": 55.2,
                "invested": 5520.0,
                "invested_total": 5520.0,
                "market_value": None,
                "first_buy_date": "2026-03-02",
                "last_date": "2026-03-02",
                "note": "",
            }
        ],
    )

    def override_db():
        session: Session = factory()
        try:
            yield session
        finally:
            session.close()

    web.app.dependency_overrides[get_db] = override_db
    try:
        yield Desk(
            client=TestClient(web.app),
            factory=factory,
            engine=engine,
            settings=settings,
            meidi_id=ids[0],
            maotai_id=ids[1],
            tencent_id=ids[2],
        )
    finally:
        web.app.dependency_overrides.pop(get_db, None)


def _events(response) -> list[dict]:
    events: list[dict] = []
    for block in response.text.split("\n\n"):
        block = block.strip()
        if not block:
            continue
        assert block.startswith("data: ")
        events.append(json.loads(block[len("data: ") :]))
    return events


def _payload_of(messages: list[dict]) -> dict:
    content = messages[-1]["content"]
    body = content.split("工作台数据（JSON）：\n", 1)[1]
    body = body.rsplit("\n\n我的问题：", 1)[0]
    return json.loads(body)


def test_chat_streams_and_persists(desk: Desk, fake_model) -> None:
    response = desk.client.post(
        "/api/assistant/chat",
        json={"message": "帮我总结美的集团的最新研报", "security_id": desk.meidi_id},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no"
    events = _events(response)
    assert [event["type"] for event in events] == ["start", "delta", "delta", "done"]
    start = events[0]
    assert start["title"] == "帮我总结美的集团的最新研报"
    assert start["context_label"] == "美的集团"
    assert start["model"] == "test-model"
    assert {
        "行情快照", "最新研报", "财务摘要", "判断清单", "公告",
        "我的自选", "我的持仓", "到价提醒",
    } <= set(start["sources"])
    text = "".join(event["text"] for event in events if event["type"] == "delta")
    assert text == "".join(fake_model.pieces)
    done = events[-1]
    assert done["message_id"] is not None
    assert done["conversation_id"] == start["conversation_id"]
    assert "最新研报" in done["sources"]

    # 模型收到的内容：系统提示词带护栏，用户消息带上下文和工作台数据
    assert len(fake_model.calls) == 1
    call = fake_model.calls[0]
    assert call["model"] == "test-model"
    assert call["max_tokens"] == 2400
    assert "禁止给出任何买入" in call["system"]
    assert "不构成投资建议" in call["system"]
    assert "今天是 " in call["system"]
    assert len(call["messages"]) == 1
    rendered = call["messages"][0]["content"]
    assert "当前页面：美的集团" in rendered
    assert "我的问题：帮我总结美的集团的最新研报" in rendered
    payload = _payload_of(call["messages"])
    stock = payload["securities"][0]
    assert stock["name"] == "美的集团"
    assert stock["brief"]["pe_ttm"] == 12.3
    assert stock["latest_report"]["one_line_view"] == "白电现金流稳，估值处于中位。"
    assert stock["latest_report"]["target_price"]["low"] == 72.0
    assert stock["latest_report"]["scenarios"][0]["name"] == "bull"
    assert stock["financials"]["annual"][0]["gross_margin_pct"] == 26.8
    assert stock["position"]["shares"] == 100.0
    assert stock["triggers"][0]["target_price"] == 60.0
    assert stock["in_watchlist"] is True
    assert stock["recent_documents"][0]["title"] == "美的集团 2026 年三季报"
    assert isinstance(stock["recent_documents"][0]["document_id"], int)
    assert stock["recent_documents"][0]["parsed"] is False
    assert stock["checkpoints"]["items"][0]["text"] == "2026Q3 毛利率回到 27% 以上"
    assert payload["watchlist"]["count"] == 1
    assert payload["positions"][0]["name"] == "美的集团"
    assert payload["active_triggers"][0]["name"] == "美的集团"

    # 会话和消息都落了库
    listing = desk.client.get("/api/assistant/conversations").json()
    assert len(listing["items"]) == 1
    assert listing["items"][0]["id"] == start["conversation_id"]
    assert listing["items"][0]["title"] == "帮我总结美的集团的最新研报"
    assert listing["items"][0]["message_count"] == 2
    assert listing["items"][0]["security_id"] == desk.meidi_id
    assert listing["items"][0]["updated_at"]

    detail = desk.client.get(f"/api/assistant/conversations/{start['conversation_id']}").json()
    assert [message["role"] for message in detail["messages"]] == ["user", "assistant"]
    assert detail["messages"][0]["content"] == "帮我总结美的集团的最新研报"
    assert detail["messages"][1]["content"] == text
    assert detail["messages"][1]["model"] == "test-model"
    assert "最新研报" in detail["messages"][1]["sources"]


def test_follow_up_carries_history_and_security(desk: Desk, fake_model) -> None:
    first = desk.client.post(
        "/api/assistant/chat",
        json={"message": "它现在的估值在什么位置？", "security_id": desk.meidi_id},
    )
    first_events = _events(first)
    conversation_id = first_events[0]["conversation_id"]
    assert first_events[0]["context_label"] == "美的集团"
    first_call = fake_model.calls[0]
    # 问题里没写股票名，靠 security_id 带入上下文
    payload = _payload_of(first_call["messages"])
    assert payload["securities"][0]["name"] == "美的集团"

    second = desk.client.post(
        "/api/assistant/chat",
        json={"message": "那 ROE 呢？", "conversation_id": conversation_id},
    )
    assert second.status_code == 200
    second_events = _events(second)
    assert second_events[0]["conversation_id"] == conversation_id
    assert second_events[0]["context_label"] == "美的集团"
    assert second_events[0]["title"] == "它现在的估值在什么位置？"
    assert len(fake_model.calls) == 2
    messages = fake_model.calls[1]["messages"]
    assert [message["role"] for message in messages] == ["user", "assistant", "user"]
    assert messages[0]["content"] == "它现在的估值在什么位置？"
    assert messages[1]["content"] == "".join(fake_model.pieces)
    assert "我的问题：那 ROE 呢？" in messages[2]["content"]
    assert "22.9" in messages[2]["content"]

    detail = desk.client.get(f"/api/assistant/conversations/{conversation_id}").json()
    assert [message["role"] for message in detail["messages"]] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    listing = desk.client.get("/api/assistant/conversations").json()
    assert len(listing["items"]) == 1
    assert listing["items"][0]["message_count"] == 4


def test_mentioned_stocks_join_context_and_security_follows_page(desk: Desk, fake_model) -> None:
    response = desk.client.post(
        "/api/assistant/chat",
        json={"message": "对比一下贵州茅台和腾讯控股的估值"},
    )
    assert response.status_code == 200
    events = _events(response)
    assert events[0]["context_label"] == "贵州茅台、腾讯控股"
    call = fake_model.calls[0]
    payload = _payload_of(call["messages"])
    assert [stock["name"] for stock in payload["securities"]] == ["贵州茅台", "腾讯控股"]
    assert payload["securities"][0]["latest_report"] is None

    # 在当前个股页上追问另一只票：当前页排前，另一只跟在后面
    response = desk.client.post(
        "/api/assistant/chat",
        json={"message": "和贵州茅台比呢", "security_id": desk.meidi_id},
    )
    assert _events(response)[0]["context_label"] == "美的集团、贵州茅台"

    # 带会话续聊时切到别的个股页：会话的 security_id 跟着更新
    conversation_id = _events(response)[0]["conversation_id"]
    response = desk.client.post(
        "/api/assistant/chat",
        json={
            "message": "那它呢？",
            "conversation_id": conversation_id,
            "security_id": desk.maotai_id,
        },
    )
    assert response.status_code == 200
    assert _events(response)[0]["context_label"] == "贵州茅台"
    detail = desk.client.get(f"/api/assistant/conversations/{conversation_id}").json()
    assert detail["security_id"] == desk.maotai_id


def test_system_prompt_has_guardrails() -> None:
    prompt = assistant_system_prompt("2026-12-17")
    assert "2026-12-17" in prompt
    assert "只依据「工作台数据」" in prompt
    assert "禁止给出任何买入、卖出" in prompt
    assert "不构成投资建议" in prompt
    assert "只读" in prompt
    assert "request_permission" in prompt
    assert "auto_archive_security" in prompt
    assert "add_watchlist" in prompt
    assert "start_research" in prompt
    assert "manage_watchlist" in prompt
    assert "manage_research" in prompt
    assert "manage_triggers" in prompt
    assert "manage_signals" in prompt
    assert "manage_today" in prompt
    assert "manage_checkpoints" in prompt
    assert "manage_memory" in prompt
    assert "manage_reit_valuation" in prompt
    assert "管理估值假设" in prompt
    assert "按假设算的现值区间" in prompt
    assert "按你填的假设算出来的数，不构成投资建议" in prompt
    assert "公募 REIT" in prompt
    assert "到期年可选" in prompt
    assert "收费公路" not in prompt
    assert "read_document" in prompt
    assert "parsed=false" in prompt
    assert "允许，长期有效" in prompt


def test_focus_item_enters_context_and_security_follows(desk: Desk, fake_model) -> None:
    """从今天页「问助理」带进来的推荐 / 计划 / 阻碍进入 today_focus，个股自动带入。"""
    from stock_agent.database import AgentBlocker, AgentPlan, TodayItem
    from stock_agent.today_feed import current_date

    now = datetime.now(UTC)
    with desk.factory() as session:
        plan = AgentPlan(
            security_id=desk.meidi_id,
            title="跟踪美的集团三季报",
            detail="等财报发布后核对毛利率",
            reason="持仓股",
            status="active",
            created_at=now,
            updated_at=now,
        )
        session.add(plan)
        session.flush()
        blocker = AgentBlocker(
            source="system",
            kind="authorization",
            title="缺 iFinD 授权",
            detail="凭据过期",
            action_hint="重新授权",
            fingerprint="system:auth:test",
            status="open",
            created_at=now,
            updated_at=now,
        )
        session.add(blocker)
        session.flush()
        item = TodayItem(
            date=current_date(),
            fingerprint=f"plan:{plan.id}",
            kind="plan",
            security_id=desk.meidi_id,
            ref_type="plan",
            ref_id=plan.id,
            title="跟踪美的集团三季报",
            why="你持仓的美的集团到了三季报节点",
            priority=5,
            payload_json="{}",
            status="active",
            created_at=now,
            updated_at=now,
        )
        session.add(item)
        session.commit()
        item_id, plan_id, blocker_id = item.id, plan.id, blocker.id

    response = desk.client.post(
        "/api/assistant/chat",
        json={
            "message": "这条推荐为什么推给我？",
            "focus_type": "today_item",
            "focus_id": item_id,
        },
    )
    assert response.status_code == 200
    events = _events(response)
    assert events[0]["context_label"] == "今日推荐：跟踪美的集团三季报"
    assert {"今日推荐", "当前计划", "待处理阻碍"} <= set(events[0]["sources"])
    payload = _payload_of(fake_model.calls[-1]["messages"])
    assert payload["today_focus"]["type"] == "today_item"
    assert payload["today_focus"]["why"] == "你持仓的美的集团到了三季报节点"
    assert payload["today_focus"]["security"]["name"] == "美的集团"
    assert payload["securities"][0]["name"] == "美的集团"
    assert payload["today_items"][0]["title"] == "跟踪美的集团三季报"
    assert payload["plans"][0]["title"] == "跟踪美的集团三季报"
    assert payload["blockers"][0]["title"] == "缺 iFinD 授权"

    plan_response = desk.client.post(
        "/api/assistant/chat",
        json={"message": "这个计划到哪一步了？", "focus_type": "plan", "focus_id": plan_id},
    )
    assert _events(plan_response)[0]["context_label"] == "当前计划：跟踪美的集团三季报"
    plan_payload = _payload_of(fake_model.calls[-1]["messages"])
    assert plan_payload["today_focus"]["type"] == "plan"
    assert plan_payload["today_focus"]["detail"] == "等财报发布后核对毛利率"

    blocker_response = desk.client.post(
        "/api/assistant/chat",
        json={
            "message": "这个阻碍怎么处理？",
            "focus_type": "blocker",
            "focus_id": blocker_id,
        },
    )
    assert _events(blocker_response)[0]["context_label"] == "待处理阻碍：缺 iFinD 授权"
    blocker_payload = _payload_of(fake_model.calls[-1]["messages"])
    assert blocker_payload["today_focus"]["type"] == "blocker"
    assert blocker_payload["today_focus"]["action_hint"] == "重新授权"

    # 条目 id 不存在：忽略焦点，按全局回答
    missing = desk.client.post(
        "/api/assistant/chat",
        json={"message": "你好", "focus_type": "today_item", "focus_id": 99999},
    )
    assert _events(missing)[0]["context_label"] == "工作台全局"


def test_missing_api_key_is_rejected(desk: Desk, fake_model, monkeypatch) -> None:
    monkeypatch.setattr(web, "settings", replace(desk.settings, ark_api_key=""))
    response = desk.client.post("/api/assistant/chat", json={"message": "我现在持仓怎么样"})
    assert response.status_code == 400
    assert "ARK_API_KEY" in response.json()["detail"]
    assert desk.client.get("/api/assistant/conversations").json()["items"] == []
    assert fake_model.calls == []


def test_invalid_requests_return_400_or_404(desk: Desk, fake_model) -> None:
    blank = desk.client.post("/api/assistant/chat", json={"message": "   "})
    assert blank.status_code == 400
    assert "不能为空" in blank.json()["detail"]

    too_long = desk.client.post("/api/assistant/chat", json={"message": "长" * 2001})
    assert too_long.status_code == 400
    assert "2000" in too_long.json()["detail"]

    missing = desk.client.post(
        "/api/assistant/chat", json={"message": "你好", "conversation_id": 99999}
    )
    assert missing.status_code == 404
    assert desk.client.get("/api/assistant/conversations/99999").status_code == 404
    assert desk.client.delete("/api/assistant/conversations/99999").status_code == 404
    assert desk.client.get("/api/assistant/conversations").json()["items"] == []
    assert fake_model.calls == []


def test_model_error_keeps_partial_reply(desk: Desk, fake_model) -> None:
    fake_model.pieces = ["只有一半的回答"]
    fake_model.error = RuntimeError("模型调用失败：connection reset")
    response = desk.client.post("/api/assistant/chat", json={"message": "解释一下这只票"})
    events = _events(response)
    assert [event["type"] for event in events] == ["start", "delta", "error", "done"]
    assert events[-2]["detail"] == "模型调用失败：connection reset"
    conversation_id = events[0]["conversation_id"]
    assert events[-1]["message_id"] is not None

    detail = desk.client.get(f"/api/assistant/conversations/{conversation_id}").json()
    assert [message["role"] for message in detail["messages"]] == ["user", "assistant"]
    assert detail["messages"][1]["content"] == "只有一半的回答"

    # 一片都没吐出来就失败：不落空的助理消息，done 不带 message_id
    fake_model.pieces = []
    fake_model.error = RuntimeError("模型调用失败：timeout")
    response = desk.client.post(
        "/api/assistant/chat",
        json={"message": "再试一次", "conversation_id": conversation_id},
    )
    events = _events(response)
    assert [event["type"] for event in events] == ["start", "error", "done"]
    assert events[-1]["message_id"] is None
    detail = desk.client.get(f"/api/assistant/conversations/{conversation_id}").json()
    assert [message["role"] for message in detail["messages"]] == ["user", "assistant", "user"]


def test_delete_conversation_removes_messages(desk: Desk) -> None:
    events = _events(
        desk.client.post("/api/assistant/chat", json={"message": "现在有哪些到价提醒"})
    )
    conversation_id = events[0]["conversation_id"]
    response = desk.client.delete(f"/api/assistant/conversations/{conversation_id}")
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert desk.client.get(f"/api/assistant/conversations/{conversation_id}").status_code == 404
    assert desk.client.get("/api/assistant/conversations").json()["items"] == []
    with desk.factory() as session:
        assert session.scalar(select(func.count()).select_from(AssistantConversation)) == 0
        assert session.scalar(select(func.count()).select_from(AssistantMessage)) == 0


def test_aborted_stream_saves_partial_reply(desk: Desk, fake_model) -> None:
    fake_model.pieces = ["第一段", "第二段"]
    with desk.factory() as session:
        turn = assistant.prepare_chat(
            session, desk.settings, message="说说美的集团", security_id=desk.meidi_id
        )
    stream = assistant.stream_events(desk.settings, turn, desk.engine)
    start = next(stream)
    assert start["type"] == "start"
    delta = next(stream)
    assert delta == {"type": "delta", "text": "第一段"}
    stream.close()
    with desk.factory() as session:
        rows = session.scalars(
            select(AssistantMessage)
            .where(AssistantMessage.conversation_id == turn.conversation_id)
            .order_by(AssistantMessage.id)
        ).all()
        assert [row.role for row in rows] == ["user", "assistant"]
        assert rows[1].content == "第一段"


def test_streaming_saves_incrementally(desk: Desk, fake_model) -> None:
    """生成器停在 yield 上时库里也要有已生成的内容：不能只靠 finally。"""
    fake_model.pieces = ["第一段", "第二段", "第三段"]
    with desk.factory() as session:
        turn = assistant.prepare_chat(
            session, desk.settings, message="讲讲美的集团", security_id=desk.meidi_id
        )
    stream = assistant.stream_events(desk.settings, turn, desk.engine)
    assert next(stream)["type"] == "start"
    assert next(stream) == {"type": "delta", "text": "第一段"}
    assert next(stream) == {"type": "delta", "text": "第二段"}
    with desk.factory() as session:
        rows = session.scalars(
            select(AssistantMessage).where(AssistantMessage.role == "assistant")
        ).all()
        assert [row.content for row in rows] == ["第一段"]
    stream.close()
    with desk.factory() as session:
        rows = session.scalars(
            select(AssistantMessage).where(AssistantMessage.role == "assistant")
        ).all()
        assert [row.content for row in rows] == ["第一段第二段"]


def test_deleted_conversation_leaves_no_orphan_reply(desk: Desk) -> None:
    with desk.factory() as session:
        turn = assistant.prepare_chat(session, desk.settings, message="你好")
        assert assistant.delete_conversation(session, turn.conversation_id)
    assert (
        assistant.save_assistant_message(desk.engine, turn.conversation_id, "答案", [], "m")
        is None
    )
    with desk.factory() as session:
        assert session.scalar(select(func.count()).select_from(AssistantMessage)) == 0


def _chunk(content: str | None, usage: dict | None = None, reasoning: str | None = None):
    delta = SimpleNamespace(content=content)
    if reasoning is not None:
        delta.reasoning_content = reasoning  # type: ignore[attr-defined]
    return SimpleNamespace(
        choices=[] if usage else [SimpleNamespace(delta=delta)],
        usage=SimpleNamespace(model_dump=lambda mode="json": usage) if usage else None,
    )


class _FakeStream:
    def __init__(self, chunks) -> None:
        self._chunks = chunks

    def __iter__(self):
        return iter(self._chunks)


class _FakeCompletions:
    def __init__(self, chunks) -> None:
        self.chunks = chunks
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.chunks, Exception):
            raise self.chunks
        return _FakeStream(self.chunks)


def _client(chunks, effort: str = ""):
    settings = replace(Settings(), ark_api_key="test-key")
    client = ArkResearchClient(settings, model="m", effort=effort)
    completions = _FakeCompletions(chunks)
    client.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))  # type: ignore[assignment]
    return client, completions


def test_ark_chat_stream_yields_only_content_and_forwards_effort() -> None:
    chunks = [
        _chunk("你", reasoning="先想一想"),
        _chunk("好"),
        _chunk(None, usage={"total_tokens": 20}),
    ]
    client, completions = _client(chunks, effort="high")
    pieces = list(
        client.chat_stream("系统提示", [{"role": "user", "content": "问题"}], max_tokens=500)
    )
    assert pieces == ["你", "好"]
    call = completions.calls[0]
    assert call["model"] == "m"
    assert call["stream"] is True
    assert call["stream_options"] == {"include_usage": True}
    assert call["max_tokens"] == 500
    assert call["reasoning_effort"] == "high"
    assert call["messages"] == [
        {"role": "system", "content": "系统提示"},
        {"role": "user", "content": "问题"},
    ]

    plain, plain_calls = _client([_chunk("好")])
    assert list(plain.chat_stream("系统", [{"role": "user", "content": "问题"}])) == ["好"]
    assert "reasoning_effort" not in plain_calls.calls[0]


def test_ark_chat_stream_turns_api_error_into_runtime_error() -> None:
    error = APIConnectionError(request=httpx.Request("POST", "https://ark.example/v1/chat"))
    client, _ = _client(error)
    with pytest.raises(RuntimeError, match="模型调用失败"):
        list(client.chat_stream("系统", [{"role": "user", "content": "问题"}]))


def test_memory_document_joins_context_and_source(desk: Desk, fake_model) -> None:
    saved = desk.client.put(
        "/api/preferences/document", json={"content": "我不碰有色，只买低估值"}
    )
    assert saved.status_code == 200
    response = desk.client.post("/api/assistant/chat", json={"message": "按我的偏好说说"})
    assert response.status_code == 200
    start = _events(response)[0]
    assert "我的记忆" in start["sources"]
    payload = _payload_of(fake_model.calls[-1]["messages"])
    assert "不碰有色" in payload["memory"]


def test_assistant_message_memory_appends_to_document_and_dedups(
    desk: Desk, fake_model
) -> None:
    response = desk.client.post("/api/assistant/chat", json={"message": "帮我看看美的集团"})
    events = _events(response)
    assistant_id = events[-1]["message_id"]
    saved = desk.client.post(
        f"/api/assistant/messages/{assistant_id}/memory", json={"text": "家电只看现金流"}
    )
    assert saved.status_code == 200
    body = saved.json()
    assert body["added"] is True
    assert "家电只看现金流" in body["content"]
    assert body["updated_by"] == "assistant"
    count = body["revision_count"]

    again = desk.client.post(
        f"/api/assistant/messages/{assistant_id}/memory", json={"text": "家电只看现金流"}
    )
    assert again.status_code == 200
    assert again.json()["added"] is False
    assert again.json()["revision_count"] == count
    doc = desk.client.get("/api/preferences/document").json()
    assert "家电只看现金流" in doc["content"]

    # 只能对助理回答记；用户消息 / 不存在 / 空内容都拒绝
    detail = desk.client.get(
        f"/api/assistant/conversations/{events[0]['conversation_id']}"
    ).json()
    user_id = detail["messages"][0]["id"]
    assert (
        desk.client.post(
            f"/api/assistant/messages/{user_id}/memory", json={"text": "x"}
        ).status_code
        == 400
    )
    assert (
        desk.client.post(
            "/api/assistant/messages/99999/memory", json={"text": "x"}
        ).status_code
        == 404
    )
    assert (
        desk.client.post(
            f"/api/assistant/messages/{assistant_id}/memory", json={"text": "  "}
        ).status_code
        == 400
    )



# ---------- 显示优化：结构化来源 / 重答 / 改名


def test_sources_are_structured_with_targets_and_hints(desk: Desk, fake_model) -> None:
    response = desk.client.post(
        "/api/assistant/chat",
        json={"message": "帮我总结美的集团的最新研报", "security_id": desk.meidi_id},
    )
    assert response.status_code == 200
    events = _events(response)
    start, done = events[0], events[-1]
    assert start["source_items"]
    assert start["source_items"] == done["source_items"]
    items = {item["label"]: item for item in start["source_items"]}
    assert items["最新研报"]["target"] == f"/security/{desk.meidi_id}?tab=overview"
    assert items["最新研报"]["security_id"] == desk.meidi_id
    assert items["最新研报"]["hint"]
    assert items["行情快照"]["target"] == f"/security/{desk.meidi_id}?section=quote"
    assert items["财务摘要"]["target"] == f"/security/{desk.meidi_id}?section=financials"
    assert items["判断清单"]["target"] == f"/security/{desk.meidi_id}?tab=thesis"
    assert items["公告"]["target"] == f"/security/{desk.meidi_id}?section=docs"
    assert items["我的持仓"]["target"] == "/me?tab=positions"
    assert items["我的自选"]["target"] == "/me?tab=watchlist"
    assert items["到价提醒"]["target"] == "/me?tab=triggers"
    assert all(item.get("hint") for item in start["source_items"])
    assert [item["label"] for item in start["source_items"]] == start["sources"]
    assert len(start["source_items"]) <= 14

    detail = desk.client.get(
        f"/api/assistant/conversations/{start['conversation_id']}"
    ).json()
    saved = detail["messages"][-1]
    assert saved["source_items"] == start["source_items"]
    with desk.factory() as session:
        row = session.get(AssistantMessage, saved["id"])
        assert row is not None
        stored = json.loads(row.sources_json)
        assert isinstance(stored[0], dict)
        assert next(item for item in stored if item["label"] == "最新研报")["target"]

    # 提到多只票且没指定当前页：来源目标落到第一只（主）股票
    multi = desk.client.post(
        "/api/assistant/chat", json={"message": "对比一下贵州茅台和腾讯控股的估值"}
    )
    multi_items = {item["label"]: item for item in _events(multi)[0]["source_items"]}
    assert multi_items["行情快照"]["target"] == f"/security/{desk.maotai_id}?section=quote"


def test_legacy_string_sources_remain_readable(desk: Desk) -> None:
    with desk.factory() as session:
        conversation = AssistantConversation(title="旧对话", security_id=desk.meidi_id)
        session.add(conversation)
        session.flush()
        session.add_all(
            [
                AssistantMessage(
                    conversation_id=conversation.id,
                    role="user",
                    content="旧问题",
                    sources_json="[]",
                ),
                AssistantMessage(
                    conversation_id=conversation.id,
                    role="assistant",
                    content="旧回答",
                    sources_json=json.dumps(
                        ["最新研报", "我的持仓", "未知来源"], ensure_ascii=False
                    ),
                    model="old-model",
                ),
            ]
        )
        session.commit()
        conversation_id = conversation.id

    detail = desk.client.get(f"/api/assistant/conversations/{conversation_id}").json()
    message = detail["messages"][1]
    assert message["sources"] == ["最新研报", "我的持仓", "未知来源"]
    items = {item["label"]: item for item in message["source_items"]}
    assert items["最新研报"]["hint"]
    # 旧消息没存 security_id，不能瞎跳个股页
    assert "target" not in items["最新研报"]
    assert items["我的持仓"]["target"] == "/me?tab=positions"
    assert items["未知来源"]["hint"] == "本次回答引用的数据来源"


def test_regenerate_overwrites_last_answer_without_new_rows(desk: Desk, fake_model) -> None:
    fake_model.pieces = ["第一轮回答。"]
    first = _events(
        desk.client.post(
            "/api/assistant/chat",
            json={"message": "帮我看看美的集团", "security_id": desk.meidi_id},
        )
    )
    conversation_id = first[0]["conversation_id"]

    fake_model.pieces = ["第二轮旧回答。"]
    second = _events(
        desk.client.post(
            "/api/assistant/chat",
            json={"message": "那估值呢", "conversation_id": conversation_id},
        )
    )
    last_id = second[-1]["message_id"]
    assert last_id is not None

    fake_model.pieces = ["重答后的新内容。", "\n- 只基于工作台数据。"]
    regenerated = desk.client.post(f"/api/assistant/messages/{last_id}/regenerate")
    assert regenerated.status_code == 200
    assert regenerated.headers["content-type"].startswith("text/event-stream")
    events = _events(regenerated)
    assert [event["type"] for event in events] == ["start", "delta", "delta", "done"]
    assert events[0]["conversation_id"] == conversation_id
    assert events[0]["title"] == "帮我看看美的集团"
    assert events[0]["source_items"]
    assert events[-1]["message_id"] == last_id
    assert events[-1]["sources"] and events[-1]["source_items"]

    # 模型收到的是原问题 + 更早的对话历史，不包含要覆盖的旧回答
    call = fake_model.calls[-1]
    roles = [message["role"] for message in call["messages"]]
    assert roles == ["user", "assistant", "user"]
    assert call["messages"][0]["content"] == "帮我看看美的集团"
    assert call["messages"][1]["content"] == "第一轮回答。"
    assert "我的问题：那估值呢" in call["messages"][2]["content"]
    assert all("第二轮旧回答。" not in message["content"] for message in call["messages"])

    detail = desk.client.get(f"/api/assistant/conversations/{conversation_id}").json()
    assert [message["role"] for message in detail["messages"]] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert detail["messages"][-1]["id"] == last_id
    assert detail["messages"][-1]["content"] == "重答后的新内容。\n- 只基于工作台数据。"
    assert detail["messages"][1]["content"] == "第一轮回答。"
    assert detail["message_count"] == 4
    listing = desk.client.get("/api/assistant/conversations").json()
    assert listing["items"][0]["message_count"] == 4


def test_regenerate_rejects_non_last_and_wrong_role(desk: Desk, fake_model) -> None:
    first = _events(desk.client.post("/api/assistant/chat", json={"message": "第一问"}))
    conversation_id = first[0]["conversation_id"]
    first_assistant_id = first[-1]["message_id"]
    _events(
        desk.client.post(
            "/api/assistant/chat",
            json={"message": "第二问", "conversation_id": conversation_id},
        )
    )
    calls_before = len(fake_model.calls)

    stale = desk.client.post(f"/api/assistant/messages/{first_assistant_id}/regenerate")
    assert stale.status_code == 400
    assert "最后一条" in stale.json()["detail"]

    detail = desk.client.get(f"/api/assistant/conversations/{conversation_id}").json()
    user_id = detail["messages"][0]["id"]
    wrong_role = desk.client.post(f"/api/assistant/messages/{user_id}/regenerate")
    assert wrong_role.status_code == 400
    assert "助理回答" in wrong_role.json()["detail"]

    missing = desk.client.post("/api/assistant/messages/99999/regenerate")
    assert missing.status_code == 404
    assert len(fake_model.calls) == calls_before


def test_regenerate_failure_keeps_old_answer_when_nothing_generated(
    desk: Desk, fake_model
) -> None:
    fake_model.pieces = ["原来的回答。"]
    events = _events(desk.client.post("/api/assistant/chat", json={"message": "原问题"}))
    conversation_id = events[0]["conversation_id"]
    message_id = events[-1]["message_id"]
    assert message_id is not None

    fake_model.pieces = []
    fake_model.error = RuntimeError("模型超时")
    response = desk.client.post(f"/api/assistant/messages/{message_id}/regenerate")
    assert response.status_code == 200
    regen_events = _events(response)
    assert [event["type"] for event in regen_events] == ["start", "error", "done"]
    assert regen_events[-1]["message_id"] == message_id
    assert regen_events[-1]["sources"] == []
    assert regen_events[-1]["source_items"] == []

    detail = desk.client.get(f"/api/assistant/conversations/{conversation_id}").json()
    assert detail["message_count"] == 2
    assert detail["messages"][-1]["content"] == "原来的回答。"
    assert detail["messages"][-1]["sources"] == events[-1]["sources"]


def test_regenerate_partial_failure_saves_partial_with_sources(desk: Desk, fake_model) -> None:
    fake_model.pieces = ["原来的回答。"]
    events = _events(
        desk.client.post(
            "/api/assistant/chat",
            json={"message": "看看美的集团", "security_id": desk.meidi_id},
        )
    )
    conversation_id = events[0]["conversation_id"]
    message_id = events[-1]["message_id"]

    fake_model.pieces = ["新回答只写了一半。"]
    fake_model.error = RuntimeError("连接中断")
    regen_events = _events(
        desk.client.post(f"/api/assistant/messages/{message_id}/regenerate")
    )
    assert [event["type"] for event in regen_events] == ["start", "delta", "error", "done"]
    assert regen_events[-1]["message_id"] == message_id
    assert "最新研报" in regen_events[-1]["sources"]
    assert regen_events[-1]["source_items"]

    detail = desk.client.get(f"/api/assistant/conversations/{conversation_id}").json()
    assert detail["messages"][-1]["id"] == message_id
    assert detail["messages"][-1]["content"] == "新回答只写了一半。"
    assert "最新研报" in detail["messages"][-1]["sources"]


def test_rename_conversation_keeps_updated_at_and_validates(desk: Desk, fake_model) -> None:
    events = _events(desk.client.post("/api/assistant/chat", json={"message": "原问题"}))
    conversation_id = events[0]["conversation_id"]
    before = desk.client.get("/api/assistant/conversations").json()["items"][0]

    renamed = desk.client.patch(
        f"/api/assistant/conversations/{conversation_id}",
        json={"title": "  我的新标题  "},
    )
    assert renamed.status_code == 200
    body = renamed.json()
    assert body["title"] == "我的新标题"
    assert body["message_count"] == 2
    assert body["updated_at"] == before["updated_at"]

    listing = desk.client.get("/api/assistant/conversations").json()["items"]
    assert listing[0]["title"] == "我的新标题"
    detail = desk.client.get(f"/api/assistant/conversations/{conversation_id}").json()
    assert detail["title"] == "我的新标题"

    assert (
        desk.client.patch(
            f"/api/assistant/conversations/{conversation_id}", json={"title": "   "}
        ).status_code
        == 400
    )
    too_long = desk.client.patch(
        f"/api/assistant/conversations/{conversation_id}", json={"title": "字" * 61}
    )
    assert too_long.status_code == 400
    assert "60" in too_long.json()["detail"]
    assert (
        desk.client.patch(
            "/api/assistant/conversations/99999", json={"title": "标题"}
        ).status_code
        == 404
    )


def _install_tool_client(
    monkeypatch, scripts: list, stream_pieces: list[str] | None = None
):
    """装一个支持工具调用的假客户端：按脚本回 tool_turn，记录每轮消息与工具清单。"""
    seen: dict[str, list] = {"tool_turns": [], "streams": []}

    class ToolClient:
        def __init__(
            self, settings, event_sink=None, on_token=None, model=None, effort="", llm=None
        ):
            pass

        def tool_turn(self, messages, tools):
            seen["tool_turns"].append({"messages": messages, "tools": tools})
            if not scripts:
                return SimpleNamespace(content="", tool_calls=None)
            return scripts.pop(0)

        def chat_stream(self, system, messages, max_tokens=2400):
            seen["streams"].append({"system": system, "messages": messages})
            yield from (stream_pieces if stream_pieces is not None else ["流式兜底回答"])

    monkeypatch.setattr(assistant, "ArkResearchClient", ToolClient)
    return seen


def _tool_call(name: str, arguments: str = "{}", call_id: str = "call_1"):
    return [
        SimpleNamespace(
            id=call_id, function=SimpleNamespace(name=name, arguments=arguments)
        )
    ]


def test_assistant_tool_loop_fetches_realtime_data(desk: Desk, monkeypatch) -> None:
    """模型先调只读工具查行情/估值，再把工具结果交回模型写正文。"""
    monkeypatch.setattr(
        assistant_tools,
        "security_brief",
        lambda session, security: {
            "as_of": "2026-12-24",
            "last_price": 62.5,
            "pe_ttm": 12.4,
            "pb": 2.4,
            "pb_percentile_3y": 18.0,
            "warning": "",
        },
    )
    seen = _install_tool_client(
        monkeypatch,
        [
            SimpleNamespace(
                content="",
                tool_calls=_tool_call(
                    "get_security_brief", json.dumps({"security_id": desk.meidi_id})
                ),
            ),
            SimpleNamespace(
                content=(
                    "美的集团现价 62.5 元（行情快照，as_of 2026-12-24）。"
                    "以上只是数据整理，不构成投资建议。"
                ),
                tool_calls=None,
            ),
        ],
    )
    response = desk.client.post(
        "/api/assistant/chat",
        json={"message": "美的集团现在现价多少？", "security_id": desk.meidi_id},
    )
    events = _events(response)
    assert [event["type"] for event in events] == ["start", "tool", "delta", "done"]
    assert events[1] == {
        "type": "tool",
        "name": "get_security_brief",
        "label": "行情快照 / 估值 / 研报",
    }
    assert "62.5" in events[2]["text"]
    first = seen["tool_turns"][0]
    assert [tool["function"]["name"] for tool in first["tools"]] == [
        "list_holdings",
        "list_watchlist",
        "list_signals",
        "list_plans",
        "search_securities",
        "get_valuation",
        "scan_industries",
        "get_security_brief",
        "get_security_financials",
        "list_triggers",
        "list_checkpoints",
        "read_document",
        "propose_price_trigger",
        "request_permission",
        "propose_security_registration",
        "add_watchlist",
        "remove_watchlist",
        "update_watchlist_note",
        "start_research",
        "cancel_research",
        "delete_price_trigger",
        "set_price_trigger_status",
        "mark_trigger_event_handled",
        "mark_alert_handled",
        "resolve_blocker",
        "update_today_item",
        "resolve_checkpoint",
        "add_memory_note",
        "propose_memory_correction",
        "list_reit_valuation_profiles",
        "list_reit_valuation_runs",
        "calculate_reit_valuation",
        "save_reit_valuation_profile",
        "delete_reit_valuation_profile",
        "read_research_project",
        "read_research_material",
        "add_research_note",
        "add_research_watch_item",
    ]
    assert first["messages"][0]["role"] == "system"
    second = seen["tool_turns"][1]["messages"]
    tool_message = next(message for message in second if message.get("role") == "tool")
    assert tool_message["tool_call_id"] == "call_1"
    payload = json.loads(tool_message["content"])
    assert payload["last_price"] == 62.5
    assert payload["as_of"] == "2026-12-24"
    assert seen["streams"] == []


def test_assistant_tool_loop_reads_stored_announcement_text(desk: Desk, monkeypatch) -> None:
    """公告正文已在库里时，助理可以直接用 read_document 读原文再回答。"""
    with desk.factory() as session:
        doc = session.scalars(
            select(Document).where(Document.security_id == desk.meidi_id)
        ).first()
        doc.text_content = "董事会将于 2027-01-11 开会审议特别股息，金额未定。"
        session.commit()
        doc_id = doc.id
    seen = _install_tool_client(
        monkeypatch,
        [
            SimpleNamespace(
                content="",
                tool_calls=_tool_call("read_document", json.dumps({"document_id": doc_id})),
            ),
            SimpleNamespace(
                content="根据公告正文，董事会将于 2027-01-11 审议特别股息，金额未定。",
                tool_calls=None,
            ),
        ],
    )
    response = desk.client.post(
        "/api/assistant/chat",
        json={"message": "这份公告说了什么？", "security_id": desk.meidi_id},
    )
    events = _events(response)
    assert [event["type"] for event in events] == ["start", "tool", "delta", "done"]
    assert events[1] == {"type": "tool", "name": "read_document", "label": "读取公告正文"}
    second = seen["tool_turns"][1]["messages"]
    tool_message = next(message for message in second if message.get("role") == "tool")
    payload = json.loads(tool_message["content"])
    assert payload["parsed"] is True
    assert "特别股息" in payload["text"]
    assert "金额未定" in payload["text"]
    assert seen["streams"] == []


def test_assistant_tool_loop_proposes_trigger_without_writing(desk: Desk, monkeypatch) -> None:
    """设提醒：工具只产出建议卡（SSE proposal），用户点确认走既有接口才写库。"""
    _install_tool_client(
        monkeypatch,
        [
            SimpleNamespace(
                content="",
                tool_calls=_tool_call(
                    "propose_price_trigger",
                    json.dumps(
                        {
                            "security_id": desk.meidi_id,
                            "direction": "at_or_below",
                            "target_price": 55.5,
                            "note": "回到我的买点",
                        }
                    ),
                ),
            ),
            SimpleNamespace(
                content="要不要设这个提醒？点卡片上的确认才会创建。",
                tool_calls=None,
            ),
        ],
    )
    response = desk.client.post(
        "/api/assistant/chat",
        json={"message": "美的跌到 55.5 提醒我", "security_id": desk.meidi_id},
    )
    events = _events(response)
    assert [event["type"] for event in events] == [
        "start",
        "tool",
        "proposal",
        "delta",
        "done",
    ]
    proposal = events[2]["proposal"]
    assert proposal["security_id"] == desk.meidi_id
    assert proposal["security_name"] == "美的集团"
    assert proposal["direction"] == "at_or_below"
    assert proposal["target_price"] == 55.5
    assert proposal["note"] == "回到我的买点"
    with desk.factory() as session:
        rows = session.scalars(select(PriceTrigger).order_by(PriceTrigger.id)).all()
        assert [(row.target_price, row.note) for row in rows] == [
            (60.0, "回到 60 以下看一眼")
        ]
    created = desk.client.post(
        "/api/triggers",
        json={
            "security_id": desk.meidi_id,
            "direction": "at_or_below",
            "target_price": 55.5,
            "note": "回到我的买点",
        },
    )
    assert created.status_code == 200
    assert created.json()["target_price"] == 55.5
    with desk.factory() as session:
        assert session.scalar(select(func.count()).select_from(PriceTrigger)) == 2


def test_assistant_tool_loop_is_bounded_and_falls_back_to_stream(desk: Desk, monkeypatch) -> None:
    """工具轮用完还在调工具：停在 MAX_TOOL_ROUNDS 轮，再走不带工具的流式收尾。"""
    scripts = [
        SimpleNamespace(
            content="",
            tool_calls=_tool_call("list_triggers", "{}", f"call_{index}"),
        )
        for index in range(assistant.MAX_TOOL_ROUNDS)
    ]
    seen = _install_tool_client(monkeypatch, scripts)
    response = desk.client.post(
        "/api/assistant/chat", json={"message": "现在有哪些到价提醒"}
    )
    events = _events(response)
    types = [event["type"] for event in events]
    assert types.count("tool") == assistant.MAX_TOOL_ROUNDS
    assert types[-2:] == ["delta", "done"]
    assert events[-2]["text"] == "流式兜底回答"
    assert len(seen["tool_turns"]) == assistant.MAX_TOOL_ROUNDS
    assert len(seen["streams"]) == 1
    assert any(
        message.get("role") == "tool" for message in seen["streams"][0]["messages"]
    )
    # 收尾流式必须明说别再调工具，否则模型会把工具调用写成 DSML 原文
    assert seen["streams"][0]["messages"][-1]["role"] == "user"
    assert "不要再调用任何工具" in seen["streams"][0]["messages"][-1]["content"]


def test_system_prompt_allows_simple_markdown_but_no_tables() -> None:
    prompt = assistant_system_prompt("2026-12-17")
    assert "**加粗**" in prompt
    assert "不要用表格" in prompt
    assert "一级标题" in prompt
    assert "600 字" in prompt
    assert "400 字" not in prompt


def test_assistant_requests_permission_when_security_unarchived(desk: Desk, monkeypatch) -> None:
    """工具报 permission_required → 模型调 request_permission → SSE 出权限申请卡；不写库。"""
    with desk.factory() as session:
        session.add(
            SecurityUniverse(
                market="HK", code="00016", symbol="00016.HK", name="新鸿基地产", industry="未知"
            )
        )
        session.commit()
    seen = _install_tool_client(
        monkeypatch,
        [
            SimpleNamespace(
                content="",
                tool_calls=_tool_call(
                    "get_security_brief",
                    json.dumps({"market": "HK", "code": "00016"}),
                    "call_1",
                ),
            ),
            SimpleNamespace(
                content="",
                tool_calls=_tool_call(
                    "request_permission",
                    json.dumps(
                        {
                            "permission": "auto_archive_security",
                            "reason": "查新鸿基地产需要先补建档",
                        }
                    ),
                    "call_2",
                ),
            ),
            SimpleNamespace(
                content="新鸿基地产在标的池里但还没建档，点卡片上的「允许，长期有效」后我再帮你查。",
                tool_calls=None,
            ),
        ],
    )
    response = desk.client.post(
        "/api/assistant/chat", json={"message": "新鸿基地产现在怎么样"}
    )
    events = _events(response)
    assert [event["type"] for event in events] == [
        "start",
        "tool",
        "tool",
        "permission_request",
        "delta",
        "done",
    ]
    assert events[1]["name"] == "get_security_brief"
    assert events[2] == {"type": "tool", "name": "request_permission", "label": "申请权限"}
    request = events[3]["request"]
    assert request["permission"] == "auto_archive_security"
    assert request["label"] == "自动补建档"
    assert request["description"]
    assert request["reason"] == "查新鸿基地产需要先补建档"
    assert "允许，长期有效" in events[4]["text"]
    with desk.factory() as session:
        assert session.scalars(select(Security).where(Security.code == "00016")).first() is None
        assert session.scalars(select(AppSetting)).all() == []
    # 模型是被第一轮工具结果里的 permission_required 引去申请的
    third = seen["tool_turns"][2]["messages"]
    tool_messages = [message for message in third if message.get("role") == "tool"]
    first_result = json.loads(tool_messages[0]["content"])
    assert first_result["permission_required"] == "auto_archive_security"
    assert first_result["name"] == "新鸿基地产"


def test_assistant_delete_trigger_permission_flow(desk: Desk, monkeypatch) -> None:
    """删到价提醒：没权限先出权限申请卡（不删库）；允许后工具直接删掉指定那条。"""
    with desk.factory() as session:
        trigger = session.scalars(select(PriceTrigger)).first()
        assert trigger is not None
        trigger_id = trigger.id

    _install_tool_client(
        monkeypatch,
        [
            SimpleNamespace(
                content="",
                tool_calls=_tool_call(
                    "delete_price_trigger",
                    json.dumps({"trigger_id": trigger_id}),
                    "call_1",
                ),
            ),
            SimpleNamespace(
                content="",
                tool_calls=_tool_call(
                    "request_permission",
                    json.dumps(
                        {"permission": "manage_triggers", "reason": "删除到价提醒"}
                    ),
                    "call_2",
                ),
            ),
            SimpleNamespace(
                content="删除到价提醒需要先授权，请点卡片上的「允许，长期有效」。",
                tool_calls=None,
            ),
        ],
    )
    response = desk.client.post(
        "/api/assistant/chat", json={"message": "删掉美的集团的到价提醒"}
    )
    assert response.status_code == 200
    events = _events(response)
    assert [event["type"] for event in events] == [
        "start",
        "tool",
        "tool",
        "permission_request",
        "delta",
        "done",
    ]
    assert events[1]["name"] == "delete_price_trigger"
    request = events[3]["request"]
    assert request["permission"] == "manage_triggers"
    assert request["label"] == "管理到价提醒"
    assert request["reason"] == "删除到价提醒"
    with desk.factory() as session:
        assert session.get(PriceTrigger, trigger_id) is not None
        assert session.get(AppSetting, "assistant_perm:manage_triggers") is None
        assert (
            session.scalar(
                select(UserSetting).where(UserSetting.key == "assistant_perm:manage_triggers")
            )
            is None
        )

    granted = desk.client.post(
        "/api/assistant/permissions", json={"permission": "manage_triggers"}
    )
    assert granted.status_code == 200
    _install_tool_client(
        monkeypatch,
        [
            SimpleNamespace(
                content="",
                tool_calls=_tool_call(
                    "delete_price_trigger",
                    json.dumps({"trigger_id": trigger_id}),
                    "call_3",
                ),
            ),
            SimpleNamespace(content="已删掉美的集团的到价提醒。", tool_calls=None),
        ],
    )
    second = desk.client.post(
        "/api/assistant/chat", json={"message": "删掉美的集团的到价提醒"}
    )
    assert second.status_code == 200
    second_events = _events(second)
    assert [event["type"] for event in second_events] == ["start", "tool", "delta", "done"]
    with desk.factory() as session:
        assert session.get(PriceTrigger, trigger_id) is None



def test_assistant_permission_endpoints_grant_list_revoke(desk: Desk) -> None:
    assert desk.client.get("/api/assistant/permissions").json() == {"items": []}
    granted = desk.client.post(
        "/api/assistant/permissions", json={"permission": "add_watchlist"}
    )
    assert granted.status_code == 200
    body = granted.json()
    assert body["permission"] == "add_watchlist"
    assert body["granted"] is True
    assert body["label"] == "加入自选"
    assert body["description"]
    with desk.factory() as session:
        row = session.scalar(
            select(UserSetting).where(UserSetting.key == "assistant_perm:add_watchlist")
        )
        assert row is not None and row.value == body["granted_at"]
    listed = desk.client.get("/api/assistant/permissions").json()
    assert [item["permission"] for item in listed["items"]] == ["add_watchlist"]
    assert listed["items"][0]["granted_at"] == body["granted_at"]
    assert (
        desk.client.post("/api/assistant/permissions", json={"permission": "nope"}).status_code
        == 400
    )
    assert desk.client.delete("/api/assistant/permissions/nope").status_code == 400
    revoked = desk.client.delete("/api/assistant/permissions/add_watchlist")
    assert revoked.status_code == 200
    assert revoked.json() == {"ok": True}
    assert desk.client.get("/api/assistant/permissions").json() == {"items": []}


def test_assistant_with_permission_archives_on_demand(desk: Desk, monkeypatch) -> None:
    """已允许「自动补建档」后：工具直接补建档并返回行情，不再出申请卡。"""
    with desk.factory() as session:
        session.add(
            SecurityUniverse(
                market="HK", code="00016", symbol="00016.HK", name="新鸿基地产", industry="未知"
            )
        )
        session.commit()
    assert (
        desk.client.post(
            "/api/assistant/permissions", json={"permission": "auto_archive_security"}
        ).status_code
        == 200
    )
    monkeypatch.setattr(
        assistant_tools,
        "security_brief",
        lambda session, security: {
            "as_of": "2026-12-24",
            "last_price": 92.4,
            "warning": "",
        },
    )
    _install_tool_client(
        monkeypatch,
        [
            SimpleNamespace(
                content="",
                tool_calls=_tool_call(
                    "get_security_brief",
                    json.dumps({"market": "HK", "code": "00016"}),
                    "call_1",
                ),
            ),
            SimpleNamespace(
                content="新鸿基地产现价 92.4（行情快照，as_of 2026-12-24）。",
                tool_calls=None,
            ),
        ],
    )
    response = desk.client.post(
        "/api/assistant/chat", json={"message": "新鸿基地产现在现价多少"}
    )
    events = _events(response)
    assert [event["type"] for event in events] == ["start", "tool", "delta", "done"]
    assert "92.4" in events[2]["text"]
    with desk.factory() as session:
        created = session.scalars(select(Security).where(Security.code == "00016")).one()
        assert created.name == "新鸿基地产"


def test_assistant_permission_request_on_last_round_still_emits_before_fallback(
    desk: Desk, monkeypatch
) -> None:
    """第 3 轮才调 request_permission：申请卡事件照样下发，随后流式兜底收尾。"""
    with desk.factory() as session:
        session.add(
            SecurityUniverse(
                market="HK", code="00016", symbol="00016.HK", name="新鸿基地产", industry="未知"
            )
        )
        session.commit()
    _install_tool_client(
        monkeypatch,
        [
            SimpleNamespace(
                content="", tool_calls=_tool_call("list_triggers", "{}", "call_1")
            ),
            SimpleNamespace(
                content="",
                tool_calls=_tool_call(
                    "get_security_brief",
                    json.dumps({"market": "HK", "code": "00016"}),
                    "call_2",
                ),
            ),
            SimpleNamespace(
                content="",
                tool_calls=_tool_call(
                    "request_permission",
                    json.dumps(
                        {"permission": "auto_archive_security", "reason": "查新鸿基地产"}
                    ),
                    "call_3",
                ),
            ),
        ],
    )
    response = desk.client.post(
        "/api/assistant/chat", json={"message": "新鸿基地产现在怎么样"}
    )
    events = _events(response)
    assert [event["type"] for event in events] == [
        "start",
        "tool",
        "tool",
        "tool",
        "permission_request",
        "delta",
        "done",
    ]
    assert events[4]["request"]["permission"] == "auto_archive_security"
    assert events[5]["text"] == "流式兜底回答"
    with desk.factory() as session:
        assert session.scalars(select(Security).where(Security.code == "00016")).first() is None
        assert session.scalars(select(AppSetting)).all() == []


def test_assistant_tool_loop_covers_lookup_then_permission_request(
    desk: Desk, monkeypatch
) -> None:
    """「搜两次 → 查详情（无权限）→ 申请权限」要在工具轮预算内走完，不能落到收尾里丢掉申请卡。"""
    with desk.factory() as session:
        session.add(
            SecurityUniverse(
                market="A", code="000002", symbol="000002.SZ", name="万科A", industry="未知"
            )
        )
        session.commit()
    seen = _install_tool_client(
        monkeypatch,
        [
            SimpleNamespace(
                content="",
                tool_calls=_tool_call(
                    "search_securities", json.dumps({"query": "万科A"}), "call_1"
                ),
            ),
            SimpleNamespace(
                content="",
                tool_calls=_tool_call(
                    "search_securities", json.dumps({"query": "000002"}), "call_2"
                ),
            ),
            SimpleNamespace(
                content="",
                tool_calls=_tool_call(
                    "get_security_brief",
                    json.dumps({"market": "A", "code": "000002"}),
                    "call_3",
                ),
            ),
            SimpleNamespace(
                content="",
                tool_calls=_tool_call(
                    "request_permission",
                    json.dumps(
                        {
                            "permission": "auto_archive_security",
                            "reason": "查万科A需要先补建档",
                        }
                    ),
                    "call_4",
                ),
            ),
            SimpleNamespace(
                content="万科A还没建档，点「允许，长期有效」后我再帮你查。",
                tool_calls=None,
            ),
        ],
    )
    response = desk.client.post(
        "/api/assistant/chat", json={"message": "万科A现在怎么样？"}
    )
    events = _events(response)
    types = [event["type"] for event in events]
    assert types.count("tool") == 4
    assert "permission_request" in types
    assert types[-2:] == ["delta", "done"]
    assert seen["streams"] == []


def test_assistant_fallback_stream_filters_split_dsml_markup(
    desk: Desk, monkeypatch
) -> None:
    """收尾流式里模型把工具调用写成 DSML 原文（跨片段切开）时，不能流给用户也不落库。"""
    scripts = [
        SimpleNamespace(
            content="", tool_calls=_tool_call("list_triggers", "{}", f"call_{index}")
        )
        for index in range(assistant.MAX_TOOL_ROUNDS)
    ]
    _install_tool_client(
        monkeypatch,
        scripts,
        stream_pieces=[
            "<｜｜DSML｜｜",
            ' calls>\n<｜｜DSML｜｜ invoke name="request_permission">',
            "</｜｜DSML｜｜ invoke>\n</｜｜DSML｜｜ calls>",
            "现在还没拿到数据，换个问法再试。",
        ],
    )
    response = desk.client.post(
        "/api/assistant/chat", json={"message": "现在有哪些到价提醒"}
    )
    events = _events(response)
    text = "".join(event["text"] for event in events if event["type"] == "delta")
    assert text == "现在还没拿到数据，换个问法再试。"
    assert "DSML" not in text
    with desk.factory() as session:
        saved = session.scalars(
            select(AssistantMessage).where(AssistantMessage.role == "assistant")
        ).all()
        assert [row.content for row in saved] == [text]


def test_assistant_tool_turn_dsml_content_falls_back_to_plain_stream(
    desk: Desk, monkeypatch
) -> None:
    """模型某轮直接把 DSML 工具调用当正文返回：不直出原文，改走带禁工具指令的收尾流式。"""
    dsml = (
        "<｜｜DSML｜｜ calls>\n"
        '<｜｜DSML｜｜ invoke name="request_permission">\n'
        "</｜｜DSML｜｜ invoke>\n"
        "</｜｜DSML｜｜ calls>"
    )
    seen = _install_tool_client(
        monkeypatch,
        [SimpleNamespace(content=dsml, tool_calls=None)],
        stream_pieces=["我先按已有数据说明情况。"],
    )
    response = desk.client.post(
        "/api/assistant/chat", json={"message": "万科A现在怎么样？"}
    )
    events = _events(response)
    text = "".join(event["text"] for event in events if event["type"] == "delta")
    assert text == "我先按已有数据说明情况。"
    assert "DSML" not in text
    assert len(seen["streams"]) == 1
    assert seen["streams"][0]["messages"][-1]["role"] == "user"
    assert "不要再调用任何工具" in seen["streams"][0]["messages"][-1]["content"]
    with desk.factory() as session:
        saved = session.scalars(
            select(AssistantMessage).where(AssistantMessage.role == "assistant")
        ).all()
        assert [row.content for row in saved] == [text]


def test_assistant_uses_assistant_role_profile(
    desk: Desk, tmp_path, monkeypatch, fake_model
) -> None:
    """助理角色指定了档案与模型：实际请求要用那个地址、Key、模型和推理等级。"""
    from stock_agent import app_settings, connections

    settings = replace(
        desk.settings,
        ark_api_key="",
        connections_file=tmp_path / "connections.json",
    )
    monkeypatch.setattr(web, "settings", settings)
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
            "name": "助理专用",
            "base_url": "https://assistant.example.com/v1",
            "model": "assistant-default",
            "api_key": "assistant-key",
        },
        settings,
    )
    assistant_profile_id = created["profiles"][1]["id"]
    with desk.factory() as session:
        app_settings.set_model_roles(
            session,
            {"assistant": {"profile": assistant_profile_id, "model": "assistant-model"}},
            settings,
        )
        app_settings.set_research_effort(session, "high")

    response = desk.client.post("/api/assistant/chat", json={"message": "按我的偏好说说"})

    assert response.status_code == 200
    call = fake_model.calls[-1]
    assert call["model"] == "assistant-model"
    assert call["effort"] == "high"
    assert call["llm"] is not None
    assert call["llm"].profile_id == assistant_profile_id
    assert call["llm"].base_url == "https://assistant.example.com/v1"
    assert call["llm"].api_key == "assistant-key"

def test_assistant_streaming_dsml_wrap_up_survives_unclosed_block(
    desk: Desk, monkeypatch
) -> None:
    """流式工具轮把 DSML 写到一半截断：收尾流式仍要把干净回答吐出来并落库。"""
    dsml = '<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke name="list_triggers">'
    seen = _install_stream_tool_client(
        monkeypatch,
        [
            [
                {"type": "delta", "text": "<｜｜DSML｜｜"},
                {
                    "type": "delta",
                    "text": ' calls>\n<｜｜DSML｜｜ invoke name="list_triggers">',
                },
                {
                    "type": "message",
                    "message": SimpleNamespace(content=dsml, tool_calls=None),
                },
            ]
        ],
        stream_pieces=["现在还没拿到数据，换个问法再试。"],
    )
    response = desk.client.post(
        "/api/assistant/chat", json={"message": "现在有哪些到价提醒"}
    )
    events = _events(response)
    text = "".join(event["text"] for event in events if event["type"] == "delta")
    assert text == "现在还没拿到数据，换个问法再试。"
    assert "DSML" not in text
    assert len(seen["stream_tool_turns"]) == 1
    assert len(seen["streams"]) == 1
    with desk.factory() as session:
        saved = session.scalars(
            select(AssistantMessage).where(AssistantMessage.role == "assistant")
        ).all()
        assert [row.content for row in saved] == ["现在还没拿到数据，换个问法再试。"]


def _install_stream_tool_client(
    monkeypatch,
    rounds: list,
    *,
    retry_content: str | None = None,
    stream_pieces: list[str] | None = None,
):
    """装一个支持流式工具调用的假客户端：按脚本产出 delta / tool_progress / message。"""
    seen: dict[str, list] = {
        "stream_tool_turns": [],
        "streams": [],
        "retries": [],
    }

    class StreamToolClient:
        def __init__(
            self, settings, event_sink=None, on_token=None, model=None, effort="", llm=None
        ):
            pass

        def stream_tool_turn(self, messages, tools, max_tokens=2400):
            seen["stream_tool_turns"].append(
                {
                    "messages": [dict(row) for row in messages],
                    "tools": tools,
                    "max_tokens": max_tokens,
                }
            )
            if not rounds:
                yield {
                    "type": "message",
                    "message": SimpleNamespace(content="", tool_calls=None),
                }
                return
            script = rounds.pop(0)
            if callable(script):
                yield from script()
                return
            yield from script

        def chat_stream(self, system, messages, max_tokens=2400):
            seen["streams"].append({"system": system, "messages": messages})
            yield from (
                stream_pieces if stream_pieces is not None else ["流式兜底回答"]
            )

        def _stream_content_with_retry(self, messages, max_tokens):
            seen["retries"].append(
                {
                    "messages": [dict(row) for row in messages],
                    "max_tokens": max_tokens,
                }
            )
            if retry_content is None:
                raise RuntimeError("没有配置重试兜底内容")
            return retry_content, {}

    monkeypatch.setattr(assistant, "ArkResearchClient", StreamToolClient)
    return seen


def _stream_tool_call_round(
    name: str,
    args: str = "{}",
    call_id: str = "call_1",
    index: int = 0,
    *,
    progress: bool = True,
) -> list[dict]:
    events: list[dict] = []
    if progress:
        events.append({"type": "tool_progress", "name": name, "index": index})
    events.append(
        {
            "type": "message",
            "message": SimpleNamespace(
                content="",
                tool_calls=[
                    SimpleNamespace(
                        index=index,
                        id=call_id,
                        function=SimpleNamespace(name=name, arguments=args),
                    )
                ],
            ),
        }
    )
    return events


def _stream_text_round(pieces: list[str]):
    def script():
        for piece in pieces:
            yield {"type": "delta", "text": piece}
        yield {
            "type": "message",
            "message": SimpleNamespace(content="".join(pieces), tool_calls=None),
        }

    return script


class _BadRequestError(APIError):
    def __init__(self, message: str = "streaming with tools is not supported") -> None:
        super().__init__(
            message,
            request=httpx.Request("POST", "https://fake.example/v1/chat/completions"),
            body=None,
        )
        self.status_code = 400


class _AssistantCompletions:
    """给真实 ArkResearchClient 喂预设响应（流式 / 非流式 / 抛错）。"""

    def __init__(self, responses: list) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _tool_delta_chunk(
    name: str, args: str = "{}", call_id: str = "call_1", index: int = 0
) -> SimpleNamespace:
    delta = SimpleNamespace(
        content=None,
        tool_calls=[
            SimpleNamespace(
                index=index,
                id=call_id,
                function=SimpleNamespace(name=name, arguments=args),
            )
        ],
    )
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)


def test_assistant_streams_tool_call_rounds_and_final_answer_in_order(
    desk: Desk, monkeypatch
) -> None:
    """真流式工具循环：工具名一出现就报进度，最后一轮正文按分片顺序流给前端。"""
    seen = _install_stream_tool_client(
        monkeypatch,
        [
            _stream_tool_call_round("list_triggers", "{}", "call_1"),
            _stream_text_round(["现在有 1 条", "到价提醒，", "目标价 60。"]),
        ],
    )
    response = desk.client.post(
        "/api/assistant/chat", json={"message": "现在有哪些到价提醒"}
    )
    events = _events(response)
    assert [event["type"] for event in events] == [
        "start",
        "tool",
        "delta",
        "delta",
        "delta",
        "done",
    ]
    assert events[1] == {"type": "tool", "name": "list_triggers", "label": "到价提醒"}
    assert "".join(event["text"] for event in events if event["type"] == "delta") == (
        "现在有 1 条到价提醒，目标价 60。"
    )
    assert len(seen["stream_tool_turns"]) == 2
    second_messages = seen["stream_tool_turns"][1]["messages"]
    tool_message = next(message for message in second_messages if message.get("role") == "tool")
    assert "60" in tool_message["content"]
    assert seen["streams"] == []
    detail = desk.client.get(
        f"/api/assistant/conversations/{events[0]['conversation_id']}"
    ).json()
    assert detail["messages"][-1]["content"] == "现在有 1 条到价提醒，目标价 60。"


def test_assistant_uses_real_client_stream_tool_turn(desk: Desk, monkeypatch) -> None:
    from stock_agent.agent import clear_effort_support_cache

    clear_effort_support_cache()
    completions = _AssistantCompletions(
        [
            _FakeStream([_tool_delta_chunk("list_triggers")]),
            _FakeStream([_chunk("现在有 1 条"), _chunk("到价提醒。")]),
        ]
    )

    def factory(*args, **kwargs):
        client = ArkResearchClient(*args, **kwargs)
        client.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        return client

    monkeypatch.setattr(assistant, "ArkResearchClient", factory)
    response = desk.client.post(
        "/api/assistant/chat", json={"message": "现在有哪些到价提醒"}
    )
    events = _events(response)
    assert [event["type"] for event in events] == [
        "start",
        "tool",
        "delta",
        "delta",
        "done",
    ]
    assert events[1]["label"] == "到价提醒"
    assert "".join(event["text"] for event in events if event["type"] == "delta") == (
        "现在有 1 条到价提醒。"
    )
    assert completions.calls[0]["stream"] is True
    assert "tools" in completions.calls[0]
    assert completions.calls[1]["stream"] is True
    assert "tools" in completions.calls[1]


def test_assistant_falls_back_to_non_stream_when_stream_tools_rejected(
    desk: Desk, monkeypatch
) -> None:
    from stock_agent.agent import clear_effort_support_cache

    clear_effort_support_cache()
    tool_message = SimpleNamespace(
        content="",
        tool_calls=[
            SimpleNamespace(
                id="call_1",
                function=SimpleNamespace(name="list_triggers", arguments="{}"),
            )
        ],
    )
    final_message = SimpleNamespace(
        content="回落非流式也能查：现在有 1 条到价提醒。", tool_calls=None
    )
    completions = _AssistantCompletions(
        [
            _BadRequestError(),
            SimpleNamespace(choices=[SimpleNamespace(message=tool_message)]),
            SimpleNamespace(choices=[SimpleNamespace(message=final_message)]),
        ]
    )

    def factory(*args, **kwargs):
        client = ArkResearchClient(*args, **kwargs)
        client.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        return client

    monkeypatch.setattr(assistant, "ArkResearchClient", factory)
    response = desk.client.post(
        "/api/assistant/chat", json={"message": "现在有哪些到价提醒"}
    )
    events = _events(response)
    assert [event["type"] for event in events] == ["start", "tool", "delta", "done"]
    assert events[1]["label"] == "到价提醒"
    assert events[2]["text"] == final_message.content
    assert len(completions.calls) == 3
    assert completions.calls[0]["stream"] is True
    assert "stream" not in completions.calls[1]
    assert "stream" not in completions.calls[2]
    detail = desk.client.get(
        f"/api/assistant/conversations/{events[0]['conversation_id']}"
    ).json()
    assert detail["messages"][-1]["content"] == final_message.content


def test_assistant_tool_round_failure_uses_retry_fallback(desk: Desk, monkeypatch) -> None:
    """工具轮之后失败（还没吐正文）不直接 raise，改走 _stream_content_with_retry。"""

    def failing_round():
        raise RuntimeError("模型调用失败：timeout")
        yield  # pragma: no cover

    seen = _install_stream_tool_client(
        monkeypatch,
        [
            _stream_tool_call_round("list_triggers", "{}", "call_1"),
            failing_round,
        ],
        retry_content="根据查到的数据：现在有 1 条到价提醒。",
    )
    response = desk.client.post(
        "/api/assistant/chat", json={"message": "现在有哪些到价提醒"}
    )
    events = _events(response)
    assert [event["type"] for event in events] == ["start", "tool", "delta", "done"]
    assert events[2]["text"] == "根据查到的数据：现在有 1 条到价提醒。"
    assert len(seen["retries"]) == 1
    retry_messages = seen["retries"][0]["messages"]
    assert any(message.get("role") == "tool" for message in retry_messages)
    assert retry_messages[-1]["role"] == "user"
    assert "不要再调用任何工具" in retry_messages[-1]["content"]
    detail = desk.client.get(
        f"/api/assistant/conversations/{events[0]['conversation_id']}"
    ).json()
    assert detail["messages"][-1]["content"] == "根据查到的数据：现在有 1 条到价提醒。"


def test_assistant_real_client_tool_round_failure_uses_stream_retry(
    desk: Desk, monkeypatch
) -> None:
    from stock_agent.agent import clear_effort_support_cache

    clear_effort_support_cache()
    completions = _AssistantCompletions(
        [
            _FakeStream([_tool_delta_chunk("list_triggers")]),
            APIConnectionError(
                request=httpx.Request("POST", "https://fake.example/v1/chat/completions")
            ),
            _FakeStream([_chunk("兜底"), _chunk("回答")]),
        ]
    )

    def factory(*args, **kwargs):
        client = ArkResearchClient(*args, **kwargs)
        client.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        return client

    monkeypatch.setattr(assistant, "ArkResearchClient", factory)
    response = desk.client.post(
        "/api/assistant/chat", json={"message": "现在有哪些到价提醒"}
    )
    events = _events(response)
    assert [event["type"] for event in events] == ["start", "tool", "delta", "done"]
    assert events[2]["text"] == "兜底回答"
    assert len(completions.calls) == 3
    assert completions.calls[0]["stream"] is True and "tools" in completions.calls[0]
    assert completions.calls[1]["stream"] is True and "tools" in completions.calls[1]
    assert completions.calls[2]["stream"] is True and "tools" not in completions.calls[2]
    assert completions.calls[2]["stream_options"] == {"include_usage": True}


def test_streaming_tool_round_abort_saves_partial_reply(
    desk: Desk, monkeypatch
) -> None:
    _install_stream_tool_client(
        monkeypatch,
        [
            [
                {"type": "delta", "text": "第一段"},
                {"type": "delta", "text": "第二段"},
                {
                    "type": "message",
                    "message": SimpleNamespace(
                        content="第一段第二段", tool_calls=None
                    ),
                },
            ],
        ],
    )
    with desk.factory() as session:
        turn = assistant.prepare_chat(
            session, desk.settings, message="讲讲美的集团", security_id=desk.meidi_id
        )
    stream = assistant.stream_events(desk.settings, turn, desk.engine)
    assert next(stream)["type"] == "start"
    assert next(stream) == {"type": "delta", "text": "第一段"}
    with desk.factory() as session:
        rows = session.scalars(
            select(AssistantMessage).where(AssistantMessage.role == "assistant")
        ).all()
        assert [row.content for row in rows] == ["第一段"]
    assert next(stream) == {"type": "delta", "text": "第二段"}
    stream.close()
    with desk.factory() as session:
        rows = session.scalars(
            select(AssistantMessage).where(AssistantMessage.role == "assistant")
        ).all()
        assert [row.content for row in rows] == ["第一段第二段"]


def test_regenerate_streams_tool_round_and_overwrites_last_answer(
    desk: Desk, fake_model, monkeypatch
) -> None:
    fake_model.pieces = ["原来的回答。"]
    first = _events(
        desk.client.post(
            "/api/assistant/chat",
            json={"message": "现在有哪些到价提醒", "security_id": desk.meidi_id},
        )
    )
    conversation_id = first[0]["conversation_id"]
    message_id = first[-1]["message_id"]
    seen = _install_stream_tool_client(
        monkeypatch,
        [
            _stream_tool_call_round("list_triggers", "{}", "call_1"),
            _stream_text_round(["重答第一段，", "重答第二段。"]),
        ],
    )
    regenerated = desk.client.post(f"/api/assistant/messages/{message_id}/regenerate")
    assert regenerated.status_code == 200
    events = _events(regenerated)
    assert [event["type"] for event in events] == [
        "start",
        "tool",
        "delta",
        "delta",
        "done",
    ]
    assert events[-1]["message_id"] == message_id
    assert "".join(event["text"] for event in events if event["type"] == "delta") == (
        "重答第一段，重答第二段。"
    )
    assert seen["streams"] == []
    detail = desk.client.get(f"/api/assistant/conversations/{conversation_id}").json()
    assert detail["message_count"] == 2
    assert detail["messages"][-1]["id"] == message_id
    assert detail["messages"][-1]["content"] == "重答第一段，重答第二段。"


def test_today_pack_and_tools_hide_stale_model_blocker_when_configured(desk: Desk) -> None:
    from stock_agent import plans
    from stock_agent.database import AgentBlocker

    with desk.factory() as session:
        now = datetime.now(UTC)
        session.add(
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
        session.commit()

        pack, sources = assistant._today_pack(session, desk.settings)
        assert pack["blockers"] == []
        assert "待处理阻碍" not in sources
        context = assistant.build_context(
            session, None, "我现在有什么计划", settings=desk.settings
        )
        assert context["payload"]["blockers"] == []
        assert "待处理阻碍" not in context["sources"]
        turn = assistant.prepare_chat(session, desk.settings, message="我现在有什么阻碍？")
        assert "待处理阻碍" not in turn.sources
        assert "还没有配置研究模型授权" not in turn.messages[-1]["content"]

        tool_filtered = assistant_tools.call(session, "list_plans", {}, settings=desk.settings)
        assert tool_filtered["blockers"] == []
        tool_all = assistant_tools.call(session, "list_plans", {})
        assert [row["title"] for row in tool_all["blockers"]] == [
            "还没有配置研究模型授权"
        ]

        no_key = replace(desk.settings, ark_api_key="")
        stale_pack, stale_sources = assistant._today_pack(session, no_key)
        assert [row["title"] for row in stale_pack["blockers"]] == [
            "还没有配置研究模型授权"
        ]
        assert "待处理阻碍" in stale_sources

def test_assistant_memory_prioritizes_preferences_and_rules(
    desk: Desk, fake_model
) -> None:
    """记忆超过 4000 字时，先读「偏好与纠正」「研究约定」，重点不被截掉。"""
    content = (
        "## 关于我\n\n" + ("长期背景资料" * 1200) + "\n\n"
        "## 偏好与纠正\n\n- 别一上来推票\n\n"
        "## 研究约定\n\n- 只看现金流\n\n"
        "## 不碰什么\n\n- 不碰有色"
    )
    saved = desk.client.put("/api/preferences/document", json={"content": content})
    assert saved.status_code == 200
    response = desk.client.post("/api/assistant/chat", json={"message": "按我的偏好说说"})
    assert response.status_code == 200
    payload = _payload_of(fake_model.calls[-1]["messages"])
    memory = payload["memory"]
    assert len(memory) <= assistant.MEMORY_CONTEXT_CHARS
    assert memory.startswith("## 偏好与纠正")
    assert "别一上来推票" in memory
    assert "只看现金流" in memory
    assert memory.index("## 偏好与纠正") < memory.index("## 研究约定") < memory.index("## 关于我")


def test_assistant_proposes_memory_correction_card_without_writing(
    desk: Desk, monkeypatch, fake_model
) -> None:
    """对话里的纠正只出确认卡（带日期和原话），点确认前不写记忆。"""
    prompt = assistant_system_prompt("2026-12-28")
    assert "propose_memory_correction" in prompt
    assert "确认写入" in prompt
    _install_tool_client(
        monkeypatch,
        [
            SimpleNamespace(
                content="",
                tool_calls=_tool_call(
                    "propose_memory_correction",
                    json.dumps(
                        {
                            "quote": "以后别这样，别一上来就推票",
                            "content": "不要一上来推票",
                        },
                        ensure_ascii=False,
                    ),
                    "call_1",
                ),
            ),
            SimpleNamespace(
                content="点卡片上的「确认写入」才会记进「偏好与纠正」。",
                tool_calls=None,
            ),
        ],
    )
    response = desk.client.post(
        "/api/assistant/chat",
        json={"message": "以后别这样，别一上来就推票"},
    )
    events = _events(response)
    assert [event["type"] for event in events] == [
        "start",
        "tool",
        "proposal",
        "delta",
        "done",
    ]
    proposal = events[2]["proposal"]
    assert proposal["action"] == "correct_memory"
    assert proposal["section"] == "偏好与纠正"
    assert proposal["quote"] == "以后别这样，别一上来就推票"
    assert proposal["content"] == "不要一上来推票"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", proposal["date"])
    with desk.factory() as session:
        assert session.scalars(select(MemoryDocument)).all() == []
        assert session.scalars(select(MemoryRevision)).all() == []

    confirmed = desk.client.post(
        "/api/preferences/document/correction",
        json={
            "quote": proposal["quote"],
            "content": proposal["content"],
            "date": proposal["date"],
        },
    )
    assert confirmed.status_code == 200
    body = confirmed.json()
    assert "## 偏好与纠正" in body["content"]
    assert proposal["quote"] in body["content"]
    assert proposal["date"] in body["content"]
    assert proposal["content"] in body["content"]
    assert body["updated_by"] == "correction"
    with desk.factory() as session:
        revisions = session.scalars(select(MemoryRevision)).all()
        assert any(row.source == "correction" for row in revisions)

# ---------------------------------------------------------------- 研究工作台（批 4）


def _seed_assistant_research(desk: Desk) -> dict:
    with desk.factory() as session:
        project, _created = research.enter_project(session, security_id=desk.meidi_id)
        pid = project["id"]
        material = research.create_material(
            session,
            pid,
            category="financial_report",
            title="美的集团 2025 年年度报告",
            source="东方财富",
            url="https://static.example.test/000333-2025.pdf",
            evidence_level="fact",
            content="【事实】2025 年营业收入 400 亿元，渠道库存同比下降。",
        )
        research.save_note(
            session, pid, content="关注渠道库存与出海毛利率。", summary="初稿"
        )
        research.create_watch_item(
            session, pid, content="看年报里的渠道库存", due_date="2027-01-15"
        )
        return {"project_id": pid, "material_id": material["id"]}


def test_research_context_and_tool_sources_name_material_and_note(
    desk: Desk, monkeypatch
) -> None:
    """工作台数据带上这只票的研究项目；读资料后来源列表写清资料标题与笔记片段。"""
    seeded = _seed_assistant_research(desk)
    seen = _install_tool_client(
        monkeypatch,
        [
            SimpleNamespace(
                content="",
                tool_calls=_tool_call(
                    "read_research_project",
                    json.dumps({"security_id": desk.meidi_id}),
                    "call_1",
                ),
            ),
            SimpleNamespace(
                content="",
                tool_calls=_tool_call(
                    "read_research_material",
                    json.dumps({"material_id": seeded["material_id"]}),
                    "call_2",
                ),
            ),
            SimpleNamespace(
                content="年报写着渠道库存同比下降（资料：美的集团 2025 年年度报告）。",
                tool_calls=None,
            ),
        ],
    )
    response = desk.client.post(
        "/api/assistant/chat",
        json={"message": "帮我读一下美的集团研究项目里的资料和笔记", "security_id": desk.meidi_id},
    )
    assert response.status_code == 200
    events = _events(response)
    assert [event["type"] for event in events] == [
        "start",
        "tool",
        "tool",
        "delta",
        "done",
    ]
    assert [event["label"] for event in events if event["type"] == "tool"] == [
        "读研究项目",
        "读研究资料",
    ]
    start, done = events[0], events[-1]
    first_messages = seen["tool_turns"][0]["messages"]
    user_message = next(m for m in first_messages if m.get("role") == "user")
    payload = _payload_of([user_message])
    pack = payload["research_projects"][0]
    assert pack["security_id"] == desk.meidi_id
    assert pack["materials"][0]["material_id"] == seeded["material_id"]
    assert pack["note"]["excerpt"] == "关注渠道库存与出海毛利率。"
    assert pack["watch_items"][0]["content"] == "看年报里的渠道库存"

    start_items = {item["label"]: item for item in start["source_items"]}
    assert "研究项目：美的集团" in start_items
    assert start_items["研究项目：美的集团"]["target"] == f"/study/{desk.meidi_id}"
    note_label = "笔记：美的集团 · 关注渠道库存与出海毛利率。"
    assert note_label in start_items
    assert start_items[note_label]["target"] == f"/study/{desk.meidi_id}"

    done_items = {item["label"]: item for item in done["source_items"]}
    material_label = "资料：美的集团 2025 年年度报告"
    assert material_label in done_items
    assert done_items[material_label]["target"] == f"/study/{desk.meidi_id}"
    assert "财报 · 事实 · 东方财富" == done_items[material_label]["hint"]
    assert note_label in done_items
    assert note_label in done["sources"]

    # 工具返回的 source_items 不交给模型（从 tool 消息里摘掉）
    second_messages = seen["tool_turns"][1]["messages"]
    tool_message = next(m for m in second_messages if m.get("role") == "tool")
    assert "source_items" not in json.loads(tool_message["content"])
    # 读资料后，下一轮模型能看到原文
    third_messages = seen["tool_turns"][2]["messages"]
    last_tool = [m for m in third_messages if m.get("role") == "tool"][-1]
    assert "渠道库存同比下降" in json.loads(last_tool["content"])["material"]["content"]

    detail = desk.client.get(
        f"/api/assistant/conversations/{start['conversation_id']}"
    ).json()
    saved = detail["messages"][-1]
    assert saved["source_items"] == done["source_items"]
    assert material_label in saved["sources"]


def test_assistant_add_research_note_needs_permission_then_writes(
    desk: Desk, monkeypatch
) -> None:
    seeded = _seed_assistant_research(desk)
    text = "助理结论：渠道库存见底，继续盯出海毛利率。"
    _install_tool_client(
        monkeypatch,
        [
            SimpleNamespace(
                content="",
                tool_calls=_tool_call(
                    "add_research_note",
                    json.dumps({"security_id": desk.meidi_id, "text": text}),
                ),
            ),
            SimpleNamespace(
                content="",
                tool_calls=_tool_call(
                    "request_permission",
                    json.dumps({"permission": "add_research_note", "reason": "记录研究结论"}),
                    "call_2",
                ),
            ),
            SimpleNamespace(content="我再帮你申请「记研究笔记」权限。", tool_calls=None),
        ],
    )
    blocked = desk.client.post(
        "/api/assistant/chat",
        json={"message": f"把结论记进美的集团的研究笔记：{text}", "security_id": desk.meidi_id},
    )
    events = _events(blocked)
    requests = [e["request"] for e in events if e["type"] == "permission_request"]
    assert [item["permission"] for item in requests] == ["add_research_note"]
    assert requests[0]["label"] == "记研究笔记"
    assert requests[0]["reason"]
    with desk.factory() as session:
        note = research.get_note(session, seeded["project_id"])
        assert note["content"] == "关注渠道库存与出海毛利率。"
        assert note["history_count"] == 1
        assert assistant_permissions.has_permission(session, "add_research_note") is False

    with desk.factory() as session:
        assistant_permissions.grant(session, "add_research_note")

    _install_tool_client(
        monkeypatch,
        [
            SimpleNamespace(
                content="",
                tool_calls=_tool_call(
                    "add_research_note",
                    json.dumps(
                        {"security_id": desk.meidi_id, "text": text, "summary": "记下结论"}
                    ),
                    "call_9",
                ),
            ),
            SimpleNamespace(content="已经追加到研究笔记。", tool_calls=None),
        ],
    )
    allowed = desk.client.post(
        "/api/assistant/chat",
        json={"message": f"把结论记进美的集团的研究笔记：{text}", "security_id": desk.meidi_id},
    )
    allowed_events = _events(allowed)
    assert not [e for e in allowed_events if e["type"] == "permission_request"]
    assert [e["name"] for e in allowed_events if e["type"] == "tool"] == ["add_research_note"]
    done = allowed_events[-1]
    labels = [item["label"] for item in done["source_items"]]
    assert "笔记：美的集团 · 助理结论：渠道库存见底，继续盯出…" in labels
    with desk.factory() as session:
        note = research.get_note(session, seeded["project_id"])
        assert text in note["content"]
        assert note["content"].startswith("关注渠道库存与出海毛利率。")
        assert note["history_count"] == 2
        newest = research.list_note_revisions(session, seeded["project_id"])[0]
        assert newest["source"] == "assistant"
        assert newest["summary"] == "记下结论"
