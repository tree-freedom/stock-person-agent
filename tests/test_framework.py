"""用户框架 v1：四层只读快照、版本递增与助理引用的测试。

要点：
- 干净库首次 GET 生成 v1，同状态重复请求不升版；
- 改口径 / 停用偏好 / 停用训练规则后升版（digest 变），停用规则不再出现；
- 助理上下文带 framework.version 与规则编号，超限按层截断并提示「完整见我的·框架」；
- 系统提示要求引用「框架 vN · 规则编号（标题）」且不得编造。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import assistant, framework, web
from stock_agent.criteria import list_criteria, seed_defaults, update_criterion
from stock_agent.database import (
    Base,
    FrameworkVersion,
    PreferenceNote,
    StyleProfile,
    Trade,
    TrainingRule,
    get_db,
)
from stock_agent.prompts import assistant_system_prompt
from stock_agent.training import dismiss_rule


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


def _all_rules(data: dict) -> list[dict]:
    return [item for layer in data["layers"] for item in layer["items"]]


def test_clean_db_first_get_creates_v1_and_repeat_keeps_version(
    factory: sessionmaker, client: TestClient
) -> None:
    first = client.get("/api/framework")
    assert first.status_code == 200
    data = first.json()
    assert data["version"] == 1
    assert data["trigger"] == "init"
    assert data["digest"]
    assert data["created_at"]
    assert [layer["title"] for layer in data["layers"]] == [
        "选股口径",
        "交易纪律",
        "研究标准",
        "边界与沟通",
    ]
    assert data["total"] == sum(layer["count"] for layer in data["layers"])
    # 干净库只有静态的研究标准 4 条，全部标系统默认
    research = next(layer for layer in data["layers"] if layer["key"] == "research")
    assert [item["id"] for item in research["items"]] == [
        "research:base",
        "research:target",
        "research:regression",
        "research:checkpoints",
    ]
    assert {item["source"] for item in research["items"]} == {"系统默认"}

    second = client.get("/api/framework").json()
    assert second["version"] == 1
    assert second["digest"] == data["digest"]
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(FrameworkVersion)) == 1


def test_layers_sources_and_version_bumps(factory: sessionmaker, client: TestClient) -> None:
    with factory() as session:
        seed_defaults(session)
        criteria = list(list_criteria(session))
        target = criteria[0]
        disabled = criteria[-1]
        update_criterion(session, disabled.id, enabled=False)
        pref = PreferenceNote(
            market="A",
            code="600519",
            name="贵州茅台",
            reason="unclear",
            text="看不懂的生意不碰",
            active=True,
        )
        stopped = PreferenceNote(
            market="A",
            code="000333",
            name="美的集团",
            reason="small",
            text="太小了，我动不了",
            active=False,
        )
        adopted = TrainingRule(
            text="只在 PE 三年分位低于 30% 时买入",
            target="preference",
            status="adopted",
            decided_at=datetime(2026, 12, 1, tzinfo=UTC),
        )
        dismissed = TrainingRule(
            text="涨了就跑",
            target="preference",
            status="dismissed",
            decided_at=datetime(2026, 12, 1, tzinfo=UTC),
        )
        style = StyleProfile(
            samples_count=2,
            payload_json=json.dumps(
                {"summary": ["PE 15.2 倍", "A股 8 笔"]}, ensure_ascii=False
            ),
            summary="PE 15.2 倍 · A股 8 笔",
        )
        real_trade = Trade(
            market="A",
            code="600519",
            name="贵州茅台",
            side="buy",
            trade_date="2026-11-01",
            price=1400.0,
            shares=100.0,
            amount=140000.0,
            account="real",
            reason_tag="估值便宜",
            horizon="一年",
        )
        sim_trade = Trade(
            market="A",
            code="000333",
            name="美的集团",
            side="sell",
            trade_date="2026-11-02",
            price=70.0,
            shares=100.0,
            amount=7000.0,
            account="sim",
            reason_tag="看懂了业务",
            invalidation="竞争格局恶化",
        )
        session.add_all(
            [pref, stopped, adopted, dismissed, style, real_trade, sim_trade]
        )
        session.commit()
        target_id = target.id
        disabled_id = disabled.id
        pref_id = pref.id
        stopped_id = stopped.id
        adopted_id = adopted.id
        dismissed_id = dismissed.id

    first = client.get("/api/framework").json()
    assert first["version"] == 1
    rules = _all_rules(first)
    ids = {item["id"] for item in rules}
    by_id = {item["id"]: item for item in rules}

    assert f"criteria:{target_id}" in ids
    assert f"criteria:{disabled_id}" not in ids
    assert by_id[f"criteria:{target_id}"]["source"] == "你的口径"
    assert "style:summary" in ids
    assert by_id["style:summary"]["source"] == "从交易学到"
    assert "PE 15.2 倍" in by_id["style:summary"]["detail"]
    assert f"training:{adopted_id}" in ids
    assert f"training:{dismissed_id}" not in ids
    assert by_id[f"training:{adopted_id}"]["source"] == "已采纳"
    assert f"pref:{pref_id}" in ids
    assert f"pref:{stopped_id}" not in ids
    assert by_id[f"pref:{pref_id}"]["detail"] == "看不懂的生意不碰"
    assert by_id["stats:trades"]["detail"] == "实盘 1 笔 · 模拟 1 笔"
    assert "估值便宜 1" in by_id["stats:reasons"]["detail"]
    assert "看懂了业务 1" in by_id["stats:reasons"]["detail"]
    assert by_id["stats:plan"]["detail"] == (
        "计划持有填写率 50.0% · 失效条件填写率 50.0%（带理由 2 笔）"
    )
    research_ids = (
        "research:base",
        "research:target",
        "research:regression",
        "research:checkpoints",
    )
    assert all(by_id[item_id]["source"] == "系统默认" for item_id in research_ids)

    # 改一项口径 → v2，digest 变，详情跟着变
    with factory() as session:
        update_criterion(session, target_id, value=25.0)
    second = client.get("/api/framework").json()
    assert second["version"] == 2
    assert second["digest"] != first["digest"]
    changed = {item["id"]: item for item in _all_rules(second)}
    assert "25" in changed[f"criteria:{target_id}"]["detail"]

    # 停用偏好原话 → v3，不再出现
    with factory() as session:
        pref_row = session.get(PreferenceNote, pref_id)
        assert pref_row is not None
        pref_row.active = False
        session.commit()
    third = client.get("/api/framework").json()
    assert third["version"] == 3
    assert third["digest"] != second["digest"]
    assert f"pref:{pref_id}" not in {item["id"] for item in _all_rules(third)}

    # 停用已采纳训练规则 → v4，不再出现；重复请求不刷版本
    with factory() as session:
        dismiss_rule(session, adopted_id)
    fourth = client.get("/api/framework").json()
    assert fourth["version"] == 4
    assert fourth["digest"] != third["digest"]
    assert f"training:{adopted_id}" not in {item["id"] for item in _all_rules(fourth)}
    fifth = client.get("/api/framework").json()
    assert fifth["version"] == 4
    assert fifth["digest"] == fourth["digest"]
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(FrameworkVersion)) == 4


def test_assistant_context_carries_framework_and_sources(factory: sessionmaker) -> None:
    with factory() as session:
        seed_defaults(session)
        criterion = list_criteria(session)[0]
        note = PreferenceNote(
            market="A",
            code="600519",
            name="贵州茅台",
            reason="unclear",
            text="看不懂的生意不碰",
            active=True,
        )
        session.add(note)
        session.commit()
        note_id = note.id
        context = assistant.build_context(session, None, "按我的框架说说标准")
        fw = context["payload"]["framework"]
        assert fw["version"] == 1
        assert set(fw) == {"version", "rules", "recent_events"}
        rule_ids = {rule["id"] for rule in fw["rules"]}
        assert f"criteria:{criterion.id}" in rule_ids
        assert f"pref:{note_id}" in rule_ids
        assert "research:base" in rule_ids
        assert all(set(rule) == {"id", "layer", "title", "detail"} for rule in fw["rules"])
        assert "我的框架 v1" in context["sources"]
        session.commit()
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(FrameworkVersion)) == 1


def test_context_pack_truncates_by_layer_within_budget(factory: sessionmaker) -> None:
    with factory() as session:
        seed_defaults(session)
        for index in range(45):
            session.add(
                PreferenceNote(
                    market="A",
                    code=f"6000{index:02d}",
                    name=f"票{index}",
                    reason="unclear",
                    text="我的边界原话：看不懂的生意不碰，赚不到认知之外的钱。" * 2,
                    active=True,
                )
            )
        session.commit()
        pack = framework.context_pack(session)
        assert pack["version"] == 1
        assert len(pack["rules"]) <= framework.MAX_CONTEXT_RULES
        assert "完整见我的·框架" in pack.get("note", "")
        ids = {rule["id"] for rule in pack["rules"]}
        assert any(item_id.startswith("criteria:") for item_id in ids)
        assert any(item_id.startswith("pref:") for item_id in ids)
        assert "research:base" in ids
        used = sum(len(rule["title"]) + len(rule["detail"]) for rule in pack["rules"])
        assert used <= framework.MAX_CONTEXT_CHARS
        session.commit()


def test_prompt_requires_framework_citation() -> None:
    prompt = assistant_system_prompt("2026-12-17")
    assert "框架 vN · 规则编号（标题）" in prompt
    assert "不得编造" in prompt
    assert "framework" in prompt
