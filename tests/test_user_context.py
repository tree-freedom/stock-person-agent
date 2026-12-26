"""用户框架迭代 5：三处模型共用一份只读用户上下文的测试。

要点：
- user_context.build_user_context 一份来源：framework / insight / actions / focus 形状稳定、
  条数与字数有上限、与 framework_insight / framework_review 同源；
- 最近动作：recent_actions 带一行 detail 摘要（≤80 字），recent_events 4 键形状不变；
- 当前个股 focus：只含自选理由、持仓、该股近 90 天交易，没数据返回 None；
- my_rules：只含 criteria / pref / training 三类，只读不升版；全空返回 None；
- 助理 payload：framework 原形状 + user_context，提示词带事实引用护栏；
- 深研 payload + 提示词带 my_rules（只作我的标准背景，不是证据）；
- 推荐卡 about_me 带 my_recent_90d；
- 缺表 / 查询失败逐块降级，不抛错。
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import (
    assistant,
    brief,
    framework_events,
    framework_insight,
    framework_review,
    user_context,
    web,
)
from stock_agent.agent import ArkResearchClient
from stock_agent.config import Settings
from stock_agent.criteria import seed_defaults
from stock_agent.database import (
    AssistantConversation,
    AssistantMessage,
    Base,
    FrameworkCandidate,
    FrameworkVersion,
    PreferenceNote,
    Security,
    Trade,
    TrainingRule,
    Watchlist,
    get_db,
)
from stock_agent.models import MarketSnapshot, SecurityCandidate
from stock_agent.prompts import (
    assistant_system_prompt,
    candidate_note_system_prompt,
    research_system_prompt,
)

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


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


def _date_days_ago(days: int) -> str:
    """按和 gap_card 同一时区口径算「N 天前」的日期字符串。"""
    today = date.fromisoformat(framework_insight._cutoff_date(NOW)) + timedelta(days=90)
    return (today - timedelta(days=days)).isoformat()


def _seed_security(
    session, *, code: str = "600519", name: str = "贵州茅台", symbol: str = "sh600519"
) -> Security:
    security = Security(
        market="A", code=code, symbol=symbol, name=name, industry="白酒"
    )
    session.add(security)
    session.commit()
    session.refresh(security)
    return security


def _trade(
    session,
    security: Security,
    *,
    days_ago: int,
    side: str = "buy",
    shares: float = 100.0,
    price: float = 10.0,
    reason: str = "",
    reason_tag: str = "",
    horizon: str = "",
    invalidation: str = "",
    account: str = "real",
) -> Trade:
    row = Trade(
        market=security.market,
        code=security.code,
        name=security.name,
        side=side,
        trade_date=_date_days_ago(days_ago),
        price=price,
        shares=shares,
        amount=price * shares,
        reason=reason,
        reason_tag=reason_tag,
        horizon=horizon,
        invalidation=invalidation,
        account=account,
        source="manual",
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def test_user_context_blocks_are_consistent_and_bounded(
    factory: sessionmaker, client: TestClient
) -> None:
    with factory() as session:
        seed_defaults(session)
        security = _seed_security(session)
        other = _seed_security(session, code="000333", name="美的集团", symbol="sz000333")
        session.add(
            Watchlist(
                security_id=security.id,
                thesis_note="白酒龙头，等批价企稳再看",
                active=True,
            )
        )
        session.add(
            PreferenceNote(
                market="A",
                code="000333",
                name="美的集团",
                reason="unclear",
                text="看不懂的生意不碰",
                active=True,
            )
        )
        session.commit()
        _trade(
            session,
            security,
            days_ago=20,
            side="buy",
            shares=100.0,
            price=10.0,
            reason="估值分位低",
            reason_tag="估值低",
            horizon="1 年",
            invalidation="毛利率跌破 20%",
        )
        _trade(
            session,
            security,
            days_ago=10,
            side="add",
            shares=50.0,
            price=11.0,
            reason="跌到区间下沿",
        )
        _trade(session, other, days_ago=5, shares=200.0, price=20.0, reason="别的票")
        _trade(session, security, days_ago=120, shares=10.0, price=9.0, reason="很久以前")
        event_id = framework_events.record_event(
            session,
            "trade_add",
            title="记一笔交易：买入 贵州茅台（实盘）",
            security_id=security.id,
            ref_type="trade",
            ref_id=1,
            detail={
                "account": "real",
                "side": "buy",
                "trade_date": _date_days_ago(20),
                "price": 10.0,
                "shares": 100.0,
                "reason_tag": "",
            },
        )
        for index in range(4):
            session.add(
                FrameworkCandidate(
                    source="assistant",
                    kind="note",
                    text=f"候选 {index}",
                    status="pending",
                )
            )
        session.commit()

        expected_gap = framework_insight.gap_card(session, NOW)
        expected_familiarity = framework_insight.familiarity(session, NOW)
        expected_pending = framework_review.list_suggestions(session, NOW)

        pack = user_context.build_user_context(session, security_id=security.id, now=NOW)
        assert set(pack) == {"window_days", "framework", "insight", "actions", "focus"}
        assert pack["window_days"] == 90

        fw = pack["framework"]
        assert fw["version"] == 1
        assert any(rule["id"].startswith("criteria:") for rule in fw["rules"])
        assert "recent_events" not in fw, "框架上下文包保持原样，最近事件由助理拼"

        insight = pack["insight"]
        assert set(insight) == {"gap", "familiarity", "pending"}
        assert insight["gap"]["said"] == expected_gap["said"]
        assert insight["gap"]["done"] == expected_gap["done"]
        assert insight["gap"]["findings"] == expected_gap["findings"][: user_context.MAX_FINDINGS]
        assert len(insight["gap"]["findings"]) <= user_context.MAX_FINDINGS
        assert insight["familiarity"] == expected_familiarity
        assert [item["id"] for item in insight["pending"]] == [
            item["id"] for item in expected_pending[: user_context.PENDING_LIMIT]
        ]
        assert len(insight["pending"]) == user_context.PENDING_LIMIT
        assert all(
            set(item) == {"id", "source_label", "title"} for item in insight["pending"]
        )

        actions = pack["actions"]
        assert actions[0]["id"] == event_id
        assert actions[0]["detail"] == "实盘 买入 100 股 @10 元"
        assert all(
            set(item) == {"id", "kind", "title", "date", "detail"} for item in actions
        )

        focus = pack["focus"]
        assert focus["security"]["id"] == security.id
        assert focus["thesis_note"] == "白酒龙头，等批价企稳再看"
        assert focus["position"]["shares"] == 160.0
        assert focus["position"]["avg_cost"] is not None
        # 只看该股近 90 天：别的票和 120 天前那笔都不在内，最近的在前
        assert [row["date"] for row in focus["recent_trades"]] == [
            _date_days_ago(10),
            _date_days_ago(20),
        ]
        assert focus["recent_trades"][0]["side"] == "加仓"
        assert focus["recent_trades"][0]["reason"] == "跌到区间下沿"
        assert focus["recent_trades"][1]["reason_tag"] == "估值低"
        assert focus["recent_trades"][1]["horizon"] == "1 年"
        assert focus["recent_trades"][1]["invalidation"] == "毛利率跌破 20%"
        assert all(row["account"] == "实盘" for row in focus["recent_trades"])


def test_event_detail_summary_covers_each_kind() -> None:
    summary = framework_events.event_detail_summary
    assert summary(
        "criterion_change",
        json.dumps(
            {
                "label": "PE 三年分位低",
                "value": 25.0,
                "op": "lte",
                "enabled": True,
                "before": {
                    "metric": "pe_percentile_3y",
                    "op": "lte",
                    "value": 30.0,
                    "enabled": True,
                },
            }
        ),
    ) == "≤ 30% → ≤ 25%"
    assert (
        summary(
            "criterion_change",
            {
                "value": 25.0,
                "op": "lte",
                "enabled": False,
                "before": {
                    "metric": "pe_percentile_3y",
                    "op": "lte",
                    "value": 25.0,
                    "enabled": True,
                },
            },
        )
        == "启用 → 停用"
    )
    assert (
        summary(
            "criterion_change",
            {"value": 25.0, "op": "lte", "enabled": True, "before": None},
        )
        == "设为 ≤ 25"
    )
    assert (
        summary(
            "trade_add",
            {
                "account": "sim",
                "side": "add",
                "trade_date": "2026-12-10",
                "price": 10.25,
                "shares": 100.0,
                "reason_tag": "估值低",
            },
        )
        == "模拟 加仓 100 股 @10.25 元 · 估值低"
    )
    assert (
        summary(
            "trade_delete",
            {"account": "real", "side": "sell", "market": "A", "code": "600519"},
        )
        == "删除交易 实盘 卖出 A600519"
    )
    assert (
        summary("preference_active", {"active": False, "text": "看不懂的行业不碰"})
        == "停用：看不懂的行业不碰"
    )
    assert (
        summary(
            "preference_correction",
            {"reason": "unclear", "reason_label": "行业看不懂", "text": "这个行业我看不懂"},
        )
        == "原因：行业看不懂 · 这个行业我看不懂"
    )
    assert (
        summary("checkpoint_judge", {"status": "confirmed", "kind": "target", "note": "到价了"})
        == "判断点已成立 · 到价了"
    )
    assert summary("research_start", {"market": "A", "code": "600519"}) == "发起研究 A600519"
    assert (
        summary(
            "order_create",
            {"side": "buy", "price": 10.0, "shares": 100.0, "status": "pending"},
        )
        == "买入 100 股 @10 元 挂单中"
    )
    assert (
        summary("order_update", {"price": 9.5, "shares": 200.0, "status": "pending"})
        == "改单 200 股 @9.5 元 挂单中"
    )
    assert summary("order_cancel", {"status": "cancelled"}) == "已撤"
    assert summary("rule_draft", {"generated": 2}) == "生成 2 条草案"
    assert (
        summary("rule_adopt", {"target": "preference", "text": "低分位才看"})
        == "采纳为偏好规则：低分位才看"
    )
    assert (
        summary("rule_adopt", {"target": "criterion", "text": "改更严"})
        == "改口径阈值：改更严"
    )
    assert (
        summary("rule_dismiss", {"was_adopted": True, "text": "旧规则"})
        == "停用已采纳规则：旧规则"
    )
    assert (
        summary("rule_dismiss", {"was_adopted": False, "text": "新草案"})
        == "忽略规则草案：新草案"
    )
    assert summary("candidate_adopt", {"text": "只买龙头"}) == "采纳候选：只买龙头"
    assert summary("candidate_dismiss", {"text": "不买小盘"}) == "不要候选：不买小盘"
    assert (
        summary("framework_candidate", {"message_id": 12, "conversation_id": 3})
        == "会话 #3 · 消息 #12"
    )
    assert (
        summary(
            "suggestion_dismiss",
            {
                "title": "把「小盘」从 50 亿提到 80 亿",
                "cooldown_until": "2027-01-16T12:00:00+08:00",
            },
        )
        == "把「小盘」从 50 亿提到 80 亿 · 冷却到 2027-01-16"
    )
    # 未知 kind 兜底取 text/title/note；空、坏 JSON、超长都安全
    assert summary("custom_kind", {"text": "自由摘要"}) == "自由摘要"
    assert summary("custom_kind", {"title": "标题摘要"}) == "标题摘要"
    assert summary("custom_kind", {"note": "备注摘要"}) == "备注摘要"
    assert summary("custom_kind", {}) == ""
    assert summary("custom_kind", "not-json") == ""
    assert summary("custom_kind", None) == ""
    long_text = summary("custom_kind", {"text": "很长" * 100})
    assert len(long_text) <= framework_events.DETAIL_SUMMARY_CHARS
    assert long_text.endswith("…")


def test_recent_actions_add_detail_without_changing_recent_events(
    factory: sessionmaker,
) -> None:
    with factory() as session:
        first = framework_events.record_event(
            session,
            "criterion_change",
            title="改口径：PE 三年分位低",
            detail={
                "value": 25.0,
                "op": "lte",
                "enabled": True,
                "before": {
                    "metric": "pe_percentile_3y",
                    "op": "lte",
                    "value": 30.0,
                    "enabled": True,
                },
            },
        )
        second = framework_events.record_event(
            session,
            "trade_add",
            title="记一笔交易：买入 贵州茅台（实盘）",
            detail={"account": "real", "side": "buy", "shares": 100.0, "price": 10.0},
        )
        events = framework_events.recent_events(session, limit=8)
        actions = framework_events.recent_actions(session, limit=8)
        assert [row["id"] for row in events] == [second, first]
        assert all(set(row) == {"id", "kind", "title", "date"} for row in events)
        assert [row["id"] for row in actions] == [second, first]
        assert all(
            set(row) == {"id", "kind", "title", "date", "detail"} for row in actions
        )
        assert actions[0]["detail"] == "实盘 买入 100 股 @10 元"
        assert actions[1]["detail"] == "≤ 30% → ≤ 25%"
        assert [row["date"] for row in actions] == [row["date"] for row in events]
        assert [row["title"] for row in actions] == [row["title"] for row in events]
        assert [row["id"] for row in framework_events.recent_actions(session, limit=1)] == [
            second
        ]


def test_focus_is_none_without_my_data_and_caps_recent_trades(
    factory: sessionmaker, client: TestClient
) -> None:
    with factory() as session:
        security = _seed_security(session)
        other = _seed_security(session, code="000333", name="美的集团", symbol="sz000333")
        _trade(session, other, days_ago=3, shares=200.0, price=20.0, reason="别的票")

        # 没有自选理由、没有持仓、没有该股近期交易 → None，不拿别的票凑数
        assert user_context.build_user_context(session, security_id=security.id, now=NOW)[
            "focus"
        ] is None
        assert user_context.build_user_context(session, security_id=None, now=NOW)[
            "focus"
        ] is None
        assert user_context.build_user_context(session, security_id=999999, now=NOW)[
            "focus"
        ] is None

        for index in range(7):
            _trade(session, security, days_ago=index + 1, shares=10.0, price=10.0 + index)
        focus = user_context.build_user_context(session, security_id=security.id, now=NOW)[
            "focus"
        ]
        assert focus is not None
        assert focus["thesis_note"] == ""
        assert focus["position"]["shares"] == 70.0
        assert len(focus["recent_trades"]) == user_context.FOCUS_TRADE_LIMIT
        assert focus["recent_trades"][0]["date"] == _date_days_ago(1)
        assert focus["recent_trades"][-1]["date"] == _date_days_ago(5)
        # 超过 90 天的不进 recent_trades，但仍会算进持仓
        _trade(session, security, days_ago=120, shares=10.0, price=9.0)
        focus = user_context.build_user_context(session, security_id=security.id, now=NOW)[
            "focus"
        ]
        assert len(focus["recent_trades"]) == user_context.FOCUS_TRADE_LIMIT
        assert all(row["date"] != _date_days_ago(120) for row in focus["recent_trades"])
        assert focus["position"]["shares"] == 80.0


def test_my_rules_only_my_three_kinds_and_does_not_bump_version(
    factory: sessionmaker, client: TestClient
) -> None:
    with factory() as session:
        # 没有口径 / 偏好 / 训练规则 → None
        assert user_context.my_rules(session) is None
        seed_defaults(session)
        session.add(
            PreferenceNote(
                market="A",
                code="000333",
                name="美的集团",
                reason="unclear",
                text="看不懂的生意不碰",
                active=True,
            )
        )
        session.add(
            TrainingRule(
                text="只在低分位加仓",
                basis="回测样本",
                target="preference",
                status="adopted",
                decided_at=datetime.now(UTC),
            )
        )
        session.commit()

        rules = user_context.my_rules(session)
        assert rules is not None
        # 记忆文档没保存过时按现有偏好 / 训练规则预填，因此 memory 也在
        assert set(rules) == {"criteria", "preferences", "training_rules", "memory"}
        assert "看不懂的生意不碰" in rules["memory"]
        assert "只在低分位加仓" in rules["memory"]
        assert rules["criteria"]
        assert all(
            set(item) == {"id", "label", "detail"} for item in rules["criteria"]
        )
        assert all(item["id"].startswith("criteria:") for item in rules["criteria"])
        assert all(item["detail"] for item in rules["criteria"])
        assert rules["preferences"] == [
            {"id": rules["preferences"][0]["id"], "text": "看不懂的生意不碰"}
        ]
        assert rules["training_rules"] == [
            {"id": rules["training_rules"][0]["id"], "text": "只在低分位加仓"}
        ]
        # 不含风格画像、交易统计、研究标准
        all_ids = [
            item["id"]
            for key in ("criteria", "preferences", "training_rules")
            for item in rules[key]
        ]
        assert not any(
            item_id.startswith(("style:", "stats:", "research:")) for item_id in all_ids
        )
        # 只读：不建框架版本
        assert session.scalar(select(func.count()).select_from(FrameworkVersion)) == 0


def test_my_rules_includes_saved_memory_document_and_clips(
    factory: sessionmaker,
) -> None:
    from stock_agent.memory_document import save_document

    with factory() as session:
        # 只有记忆文档、没有口径 / 偏好 / 训练规则时也要返回
        save_document(session, "我只看低估值高股息")
        rules = user_context.my_rules(session)
        assert rules is not None
        assert rules["criteria"] == []
        assert rules["preferences"] == []
        assert rules["training_rules"] == []
        assert rules["memory"] == "我只看低估值高股息"

        save_document(session, "长" * (user_context.MY_MEMORY_CHARS + 50))
        clipped = user_context.my_rules(session)["memory"]
        assert len(clipped) == user_context.MY_MEMORY_CHARS
        assert clipped.endswith("…")


def test_assistant_payload_has_framework_and_user_context_from_same_source(
    factory: sessionmaker, client: TestClient
) -> None:
    with factory() as session:
        seed_defaults(session)
        security = _seed_security(session)
        session.add(
            Watchlist(security_id=security.id, thesis_note="自选理由", active=True)
        )
        session.commit()
        _trade(
            session,
            security,
            days_ago=5,
            shares=100.0,
            price=10.0,
            reason="估值分位低",
        )
        event_id = framework_events.record_event(
            session,
            "criterion_change",
            title="改口径：PE 三年分位低",
            detail={
                "label": "PE 三年分位低",
                "value": 25.0,
                "op": "lte",
                "enabled": True,
                "before": {
                    "metric": "pe_percentile_3y",
                    "op": "lte",
                    "value": 30.0,
                    "enabled": True,
                },
            },
        )

        context = assistant.build_context(
            session,
            security.id,
            "近 90 天说的和做的一致吗，校准多少，还待确认什么",
        )
        payload = context["payload"]
        fw = payload["framework"]
        assert fw["version"] == 1
        assert fw["recent_events"]
        assert all(
            set(item) == {"id", "kind", "title", "date"}
            for item in fw["recent_events"]
        )
        assert fw["recent_events"][0]["id"] == event_id

        uc = payload["user_context"]
        assert set(uc) == {"window_days", "insight", "focus", "recent_actions"}
        assert uc["window_days"] == 90
        assert uc["recent_actions"][0]["id"] == event_id
        assert uc["recent_actions"][0]["detail"] == "≤ 30% → ≤ 25%"
        assert uc["insight"]["gap"] is not None
        assert len(uc["insight"]["gap"]["findings"]) <= user_context.MAX_FINDINGS
        assert len(uc["insight"]["familiarity"]) == 4
        assert isinstance(uc["insight"]["pending"], list)
        assert uc["focus"]["thesis_note"] == "自选理由"
        assert uc["focus"]["recent_trades"][0]["reason"] == "估值分位低"

        assert "我的框架 v1" in context["sources"]
        assert "近 90 天差距与熟悉度" in context["sources"]

        # 同源：框架 rules 里的 criteria 与研报 my_rules 的口径完全一致
        rules = user_context.my_rules(session)
        fw_criteria = [
            (rule["id"], rule["title"])
            for rule in fw["rules"]
            if rule["id"].startswith("criteria:")
        ]
        my_criteria = [
            (item["id"], item["label"]) for item in rules["criteria"]
        ]
        assert fw_criteria == my_criteria

        prompt = assistant_system_prompt("2026-12-17")
        assert "framework.recent_events" in prompt
        assert "事件 #编号" in prompt
        assert "user_context.insight" in prompt
        assert "user_context.focus" in prompt
        assert "user_context.recent_actions" in prompt
        assert "不得编造" in prompt
        # 仍然禁止买卖建议
        assert "禁止给出任何买入" in prompt


def test_research_payload_and_prompt_carry_my_rules() -> None:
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
    rules = {
        "criteria": [{"id": "criteria:1", "label": "PE 三年分位低", "detail": "≤ 30%"}],
        "preferences": [{"id": "pref:1", "text": "看不懂的生意不碰"}],
        "training_rules": [{"id": "training:1", "text": "只在低分位加仓"}],
    }
    client.deep_research(security, "材料", market, my_rules=rules)
    user = captured["user"]
    start = user.index('{"security"')
    end = user.index("\n\n原始披露材料：")
    payload = json.loads(user[start:end])
    assert payload["my_rules"] == rules
    system = captured["system"]
    assert "my_rules" in system
    assert "不是关于这家公司的" in system
    assert "不能写进 evidence" in system
    assert "不得编造" in system
    assert "不得改动 research_priority" in system
    assert "my_rules" not in research_system_prompt("general", "{}")
    assert "my_rules" in research_system_prompt("general", "{}", with_rules=True)

    # 没有规则时不塞空 my_rules，提示词也不带这段护栏
    client.deep_research(security, "材料", market)
    user = captured["user"]
    start = user.index('{"security"')
    end = user.index("\n\n原始披露材料：")
    payload = json.loads(user[start:end])
    assert "my_rules" not in payload
    assert "my_rules" not in captured["system"]


def test_brief_context_contains_recent_90d_findings(
    factory: sessionmaker, client: TestClient
) -> None:
    with factory() as session:
        seed_defaults(session)
        context = brief.my_context(session)
        assert "my_recent_90d" in context
        assert isinstance(context["my_recent_90d"], list)
        assert context["my_recent_90d"] == user_context.gap_findings(session)
        assert len(context["my_recent_90d"]) <= user_context.MAX_FINDINGS
        assert context["my_recent_90d"], "没有交易时差距卡也要给出可核对的结论"
        assert "买卖建议" in context["rules"]
        prompt = candidate_note_system_prompt("{}")
        assert "my_recent_90d" in prompt
        assert "不得编造" in prompt


def test_build_user_context_degrades_when_tables_missing(client: TestClient) -> None:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE framework_events"))
        conn.execute(text("DROP TABLE assistant_messages"))
    with factory() as session:
        seed_defaults(session)
        security = _seed_security(session)
        _trade(session, security, days_ago=5, shares=100.0, price=10.0, reason="估值分位低")

        pack = user_context.build_user_context(session, security_id=security.id, now=NOW)
        assert pack["window_days"] == 90
        assert pack["actions"] == []
        assert pack["framework"] is not None
        assert pack["framework"]["version"] == 1
        assert set(pack["insight"]) == {"gap", "familiarity", "pending"}
        assert pack["focus"] is not None
        assert pack["focus"]["recent_trades"][0]["reason"] == "估值分位低"
        assert isinstance(user_context.gap_findings(session, now=NOW), list)


def test_prepare_chat_keeps_message_when_context_tables_missing(
    client: TestClient,
) -> None:
    """上下文取数降级触发 rollback 时，不能把新会话和用户消息一起回滚掉。"""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE framework_events"))
        conn.execute(text("DROP TABLE framework_candidates"))
    settings = replace(
        Settings(),
        ark_api_key="test-key",
        feishu_webhook_url="",
        enable_scheduler=False,
    )
    question = "近 90 天说的和做的一致吗"
    with factory() as session:
        seed_defaults(session)
        security = _seed_security(session)
        turn = assistant.prepare_chat(
            session, settings, message=question, security_id=security.id
        )
        assert "user_context" in turn.messages[-1]["content"]
        assert "我的框架 v1" in turn.sources
        conversation_id = turn.conversation_id
        message_id = turn.user_message_id
    with factory() as session:
        conversation = session.get(AssistantConversation, conversation_id)
        message = session.get(AssistantMessage, message_id)
        assert conversation is not None
        assert conversation.title == question[:24]
        assert message is not None and message.content == question
