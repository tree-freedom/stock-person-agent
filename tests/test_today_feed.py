"""今日推荐信息流与条目级助理上下文的测试。

要点：
- 候选池只来自确定性数据（计划、阻碍、未处理告警、到价事件、找股候选）；
- 模型只能从候选池里按 key 选，非法 key / 空 why 丢弃，全是非法 key 报错；
- 同一天按 (date, key) 落库：未选中的 active 过期，handled/dismissed 不重推；
- 候选没变化不调模型；无密钥 / 无候选 / 并发占用跳过；
- 今日推荐 / 计划 / 阻碍进助理上下文，从条目点「问助理」时带 today_focus。
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import assistant, today_feed, web
from stock_agent.config import get_settings
from stock_agent.database import (
    AgentBlocker,
    AgentPlan,
    Alert,
    Base,
    CandidateBrief,
    Document,
    JobRun,
    Security,
    SecurityUniverse,
    SentinelCandidate,
    TodayItem,
    TriggerEvent,
    get_db,
)
from stock_agent.models import TodayPick, TodaySelection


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


class FakeClient:
    def __init__(self, picks=None, note: str = "", error: Exception | None = None) -> None:
        self.picks = picks or []
        self.note = note
        self.error = error
        self.calls: list[dict] = []

    def select_today_items(self, payload: dict) -> TodaySelection:
        self.calls.append(payload)
        if self.error is not None:
            raise self.error
        return TodaySelection(
            items=[
                pick if isinstance(pick, TodayPick) else TodayPick(**pick)
                for pick in self.picks
            ],
            note=self.note,
        )


def _seed_pool(session):
    """一份包含所有候选类型的池子，返回关键 id 与 key。"""
    now = datetime.now(UTC)
    sec = _security(session)
    plan = AgentPlan(
        security_id=sec.id,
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
        title="缺授权",
        detail="未配置模型密钥",
        action_hint="去设置",
        fingerprint="system:auth:test",
        status="open",
        created_at=now,
        updated_at=now,
    )
    session.add(blocker)
    doc = Document(
        security_id=sec.id,
        doc_type="announcement",
        title="美的集团 2026 年三季报",
        published_at="2026-10-28",
        source_name="巨潮",
        source_url="https://static.example.test/000333-2026q3.pdf",
    )
    session.add(doc)
    session.flush()
    notice = Alert(
        security_id=sec.id,
        document_id=doc.id,
        fingerprint="doc:1",
        level="critical",
        title="[紧急] 美的集团 2026 年三季报",
        body="营收同比增长 8%",
        sent=False,
        created_at=now,
    )
    valuation = Alert(
        security_id=sec.id,
        document_id=None,
        fingerprint="valuation:1",
        level="important",
        title="估值进入低估区间",
        body="PE 分位 10%",
        sent=False,
        created_at=now,
    )
    checkpoint_alert = Alert(
        security_id=sec.id,
        document_id=None,
        fingerprint="checkpoint:1",
        level="important",
        title="判断点到期",
        body="毛利率回到 27% 以上",
        sent=False,
        created_at=now,
    )
    event = TriggerEvent(
        trigger_id=1,
        security_id=sec.id,
        fingerprint="trig:1",
        observed_price=60.0,
        target_price=60.0,
        direction="at_or_below",
        title="美的集团到价提醒",
        body="现价 60.00 触发 ≤ 60.00",
        sent=False,
        created_at=now,
    )
    candidate = SentinelCandidate(
        scan_date="2026-12-20",
        market="A",
        code="000333",
        name="美的集团",
        industry="家电",
        rank=1,
        score=5,
        total=6,
        hits_json="[]",
        snapshot_json="{}",
        created_at=now,
    )
    brief = CandidateBrief(
        market="A",
        code="000333",
        name="美的集团",
        sentence="命中 5/6 条口径",
        basis="",
        model="test",
        created_at=now,
        updated_at=now,
    )
    session.add_all([notice, valuation, checkpoint_alert, event, candidate, brief])
    session.commit()
    return {
        "security": sec,
        "plan": plan,
        "blocker": blocker,
        "notice": notice,
        "doc": doc,
        "plan_key": f"plan:{plan.id}",
        "blocker_key": f"blocker:{blocker.id}",
        "notice_key": f"alert:{notice.id}",
        "valuation_key": f"alert:{valuation.id}",
        "checkpoint_key": f"alert:{checkpoint_alert.id}",
        "trigger_key": f"trigger:{event.id}",
        "opportunity_key": "opportunity:A:000333",
    }


def test_collect_pool_covers_all_candidate_kinds() -> None:
    factory = _factory()
    with factory() as session:
        seeded = _seed_pool(session)
        pool = today_feed.collect_pool(session, _settings())
        assert pool["date"] == today_feed.current_date()
        keys = {item["key"] for item in pool["items"]}
        assert {
            seeded["plan_key"],
            seeded["blocker_key"],
            seeded["notice_key"],
            seeded["valuation_key"],
            seeded["checkpoint_key"],
            seeded["trigger_key"],
            seeded["opportunity_key"],
        } <= keys
        by_key = {item["key"]: item for item in pool["items"]}
        assert by_key[seeded["notice_key"]]["payload"]["source_url"] == (
            "https://static.example.test/000333-2026q3.pdf"
        )
        assert (
            by_key[seeded["notice_key"]]["payload"]["document_id"]
            == seeded["notice"].document_id
        )
        assert by_key[seeded["plan_key"]]["kind"] == "plan"
        assert by_key[seeded["blocker_key"]]["kind_label"] == "授权"
        assert by_key[seeded["opportunity_key"]]["security"]["name"] == "美的集团"
        assert today_feed.pool_digest(pool) == today_feed.pool_digest(
            today_feed.collect_pool(session, _settings())
        )


def test_collect_pool_registers_candidate_from_universe() -> None:
    """找股候选还没建档：从标的池补一条 Security，条目带上 security_id。"""
    factory = _factory()
    now = datetime.now(UTC)
    with factory() as session:
        session.add(
            SentinelCandidate(
                scan_date="2026-12-24",
                market="HK",
                code="00016",
                name="新鸿基地产",
                industry="",
                rank=1,
                score=3,
                total=7,
                hits_json="[]",
                snapshot_json="{}",
                created_at=now,
            )
        )
        session.add(
            CandidateBrief(
                market="HK",
                code="00016",
                name="新鸿基地产",
                sentence="PB 0.5 倍对上你的市净率低口径",
                basis="",
                model="test",
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            SecurityUniverse(
                market="HK",
                code="00016",
                symbol="00016.HK",
                name="新鸿基地产",
                pinyin="",
                industry="未知",
                is_active=True,
            )
        )
        session.commit()

        pool = today_feed.collect_pool(session, _settings())
        item = next(row for row in pool["items"] if row["key"] == "opportunity:HK:00016")
        security = session.scalar(
            select(Security).where(Security.market == "HK", Security.code == "00016")
        )
        assert security is not None
        assert security.symbol == "00016.HK"
        assert item["security_id"] == security.id
        assert item["security"]["name"] == "新鸿基地产"
        # 再次拉池不重复建档，摘要稳定
        again = today_feed.collect_pool(session, _settings())
        assert today_feed.pool_digest(pool) == today_feed.pool_digest(again)
        assert (
            len(
                session.scalars(
                    select(Security).where(Security.market == "HK", Security.code == "00016")
                ).all()
            )
            == 1
        )


def test_collect_pool_keeps_candidate_unlinked_when_universe_missing() -> None:
    """标的池里也没有的候选不凭空建档，security_id 保持为空。"""
    factory = _factory()
    now = datetime.now(UTC)
    with factory() as session:
        session.add(
            SentinelCandidate(
                scan_date="2026-12-24",
                market="HK",
                code="09999",
                name="不存在的标的",
                industry="",
                rank=1,
                score=2,
                total=7,
                hits_json="[]",
                snapshot_json="{}",
                created_at=now,
            )
        )
        session.commit()
        pool = today_feed.collect_pool(session, _settings())
        item = next(row for row in pool["items"] if row["key"] == "opportunity:HK:09999")
        assert item["security_id"] is None
        assert session.scalars(select(Security)).all() == []


def test_assistant_focus_pack_registers_candidate_security(monkeypatch) -> None:
    """从没建档的今日推荐点「问助理」：按 payload 市场 + 代码补建档，并拼进个股数据包。"""
    monkeypatch.setattr(
        assistant,
        "security_brief",
        lambda session, security: {"last_price": 92.4, "pb": 0.5, "as_of": "2026-12-24"},
    )
    monkeypatch.setattr(assistant, "security_financials", lambda security: {"annual": []})
    factory = _factory()
    now = datetime.now(UTC)
    with factory() as session:
        session.add(
            SecurityUniverse(
                market="HK",
                code="00016",
                symbol="00016.HK",
                name="新鸿基地产",
                pinyin="",
                industry="未知",
                is_active=True,
            )
        )
        item = TodayItem(
            date=today_feed.current_date(),
            fingerprint="opportunity:HK:00016",
            kind="opportunity",
            security_id=None,
            ref_type="candidate",
            ref_id=None,
            title="新鸿基地产",
            why="PB 0.5 倍对上你的市净率低口径",
            priority=4,
            payload_json=json.dumps(
                {
                    "market": "HK",
                    "code": "00016",
                    "name": "新鸿基地产",
                    "industry": "",
                    "brief": "PB 0.5 倍对上你的市净率低口径，像你手里的长实集团",
                    "score": 3,
                    "total": 7,
                },
                ensure_ascii=False,
            ),
            status="active",
            created_at=now,
            updated_at=now,
        )
        session.add(item)
        session.commit()
        item_id = item.id

        context = assistant.build_context(
            session,
            None,
            "你觉得他目前的点位适合吗？",
            focus_type="today_item",
            focus_id=item_id,
        )
        payload = context["payload"]
        assert payload["today_focus"]["security"]["name"] == "新鸿基地产"
        assert payload["today_focus"]["security"]["symbol"] == "00016.HK"
        assert len(payload["securities"]) == 1
        pack = payload["securities"][0]
        assert pack["code"] == "00016"
        assert pack["brief"]["last_price"] == 92.4
        assert context["securities"] == [pack["id"]]
        # 建档后对话里直接提名字也认得到
        assert [
            row.name for row in assistant.detect_securities(session, "新鸿基地产现在贵吗")
        ] == ["新鸿基地产"]


def test_selects_only_pool_keys_clamps_priority_and_skips_duplicates() -> None:
    factory = _factory()
    settings = _settings()
    with factory() as session:
        seeded = _seed_pool(session)
        client = FakeClient(
            [
                {
                    "key": seeded["plan_key"],
                    "why": "你持仓的美的集团到了三季报节点",
                    "priority": 5,
                },
                {"key": "not-in-pool", "why": "编造的条目", "priority": 3},
                {"key": seeded["plan_key"], "why": "重复条目", "priority": 1},
                {"key": seeded["notice_key"], "why": "   ", "priority": 4},
                {
                    "key": seeded["opportunity_key"],
                    "why": "命中你记忆里的选股口径",
                    "priority": 99,
                },
            ]
        )
        result = today_feed.refresh_today_feed(session, settings=settings, client=client)
        assert result["updated"] is True
        assert result["selected"] == 2
        items = result["items"]
        assert [row["title"] for row in items] == ["跟踪美的集团三季报", "美的集团"]
        assert [row["priority"] for row in items] == [5, 5]
        assert items[0]["kind"] == "plan"
        assert items[0]["why"] == "你持仓的美的集团到了三季报节点"
        assert items[0]["security_name"] == "美的集团"
        assert items[1]["kind_label"] == "机会"
        sent = client.calls[0]
        sent_keys = {row["key"] for row in sent["candidates"]}
        assert seeded["plan_key"] in sent_keys
        assert "not-in-pool" not in sent_keys
        assert sent["date"] == today_feed.current_date()


def test_digest_skip_and_re_activate_handled_items() -> None:
    factory = _factory()
    settings = _settings()
    with factory() as session:
        seeded = _seed_pool(session)
        first_client = FakeClient(
            [
                {"key": seeded["plan_key"], "why": "你的计划", "priority": 5},
                {"key": seeded["notice_key"], "why": "重要公告", "priority": 4},
            ]
        )
        first = today_feed.refresh_today_feed(session, settings=settings, client=first_client)
        assert first["updated"] is True
        assert len(first["items"]) == 2
        plan_item, notice_item = first["items"]

        # 候选池没变：不重复调模型
        second_client = FakeClient([])
        second = today_feed.refresh_today_feed(session, settings=settings, client=second_client)
        assert second["updated"] is False
        assert second["skipped"] == "unchanged"
        assert second_client.calls == []

        # 用户处理了计划条目
        handled = today_feed.update_today_item(session, plan_item["id"], "handled")
        assert handled["status"] == "handled"
        assert handled["handled_at"]
        assert [row["id"] for row in today_feed.list_today_items(session)] == [
            notice_item["id"]
        ]

        # 模型这次只选计划 key：已处理的计划不重推，未选中的公告过期
        only_plan = FakeClient(
            [{"key": seeded["plan_key"], "why": "你的计划", "priority": 5}]
        )
        third = today_feed.refresh_today_feed(
            session, settings=settings, client=only_plan, force=True
        )
        assert third["updated"] is True
        assert third["items"] == []
        assert session.get(TodayItem, notice_item["id"]).status == "expired"
        assert session.get(TodayItem, plan_item["id"]).status == "handled"

        # 再选公告：过期条目可以重新激活
        only_notice = FakeClient(
            [{"key": seeded["notice_key"], "why": "重要公告", "priority": 4}]
        )
        fourth = today_feed.refresh_today_feed(
            session, settings=settings, client=only_notice, force=True
        )
        assert [row["id"] for row in fourth["items"]] == [notice_item["id"]]
        assert session.get(TodayItem, notice_item["id"]).status == "active"


def test_pool_change_updates_digest_and_calls_model_again() -> None:
    factory = _factory()
    settings = _settings()
    with factory() as session:
        seeded = _seed_pool(session)
        first_client = FakeClient(
            [{"key": seeded["plan_key"], "why": "你的计划", "priority": 5}]
        )
        today_feed.refresh_today_feed(session, settings=settings, client=first_client)
        plan = session.get(AgentPlan, seeded["plan"].id)
        plan.title = "跟踪美的集团年报"
        session.commit()
        second_client = FakeClient(
            [{"key": seeded["plan_key"], "why": "计划更新了", "priority": 5}]
        )
        result = today_feed.refresh_today_feed(
            session, settings=settings, client=second_client
        )
        assert result["updated"] is True
        assert len(second_client.calls) == 1
        assert result["items"][0]["title"] == "跟踪美的集团年报"


def test_model_errors_and_all_invalid_keys_raise_and_keep_digest() -> None:
    factory = _factory()
    settings = _settings()
    with factory() as session:
        seeded = _seed_pool(session)
        broken = FakeClient(error=RuntimeError("模型超时"))
        with pytest.raises(today_feed.TodayFeedError, match="生成今日推荐失败"):
            today_feed.refresh_today_feed(
                session, settings=settings, client=broken, force=True
            )
        invalid = FakeClient([{"key": "made-up", "why": "编的", "priority": 3}])
        with pytest.raises(today_feed.TodayFeedError, match="都不在候选池"):
            today_feed.refresh_today_feed(
                session, settings=settings, client=invalid, force=True
            )
        # 失败没有写 digest：下一轮不用 force 也会重新调模型
        valid = FakeClient(
            [{"key": seeded["plan_key"], "why": "你的计划", "priority": 5}]
        )
        result = today_feed.refresh_today_feed(session, settings=settings, client=valid)
        assert result["updated"] is True
        assert len(valid.calls) == 1


def test_no_key_no_candidates_and_busy() -> None:
    factory = _factory()
    with factory() as session:
        seeded = _seed_pool(session)
        no_key = today_feed.refresh_today_feed(session, settings=_settings(key=""))
        assert no_key["updated"] is False
        assert no_key["skipped"] == "no-key"

        assert today_feed._lock.acquire(blocking=False)
        try:
            busy = today_feed.refresh_today_feed(
                session,
                settings=_settings(),
                client=FakeClient(
                    [{"key": seeded["plan_key"], "why": "你的计划", "priority": 5}]
                ),
            )
            assert busy["skipped"] == "busy"
        finally:
            today_feed._lock.release()

    empty_factory = _factory()
    with empty_factory() as session:
        empty = today_feed.refresh_today_feed(
            session, settings=_settings(), client=FakeClient()
        )
        assert empty["updated"] is False
        assert empty["skipped"] == "no-candidates"


def test_update_today_item_validates_status_and_missing_id() -> None:
    factory = _factory()
    with factory() as session:
        with pytest.raises(ValueError):
            today_feed.update_today_item(session, 1, "active")
        with pytest.raises(LookupError):
            today_feed.update_today_item(session, 999, "handled")


def test_scheduled_today_feed_records_job_run(monkeypatch) -> None:
    factory = _factory()
    monkeypatch.setattr(today_feed, "SessionLocal", factory)
    monkeypatch.setattr(
        today_feed,
        "refresh_today_feed",
        lambda db, *, settings=None, force=False, client=None: {
            "updated": True,
            "skipped": "",
            "selected": 3,
            "items": [],
        },
    )
    result = today_feed.run_scheduled_today_feed(_settings())
    assert result["updated"] is True
    with factory() as session:
        run = session.scalars(select(JobRun)).one()
        assert run.job_name == "today_feed"
        assert run.status == "success"
        assert "已选出 3 条" in run.detail


def test_scheduled_today_feed_records_failure_without_raising(monkeypatch) -> None:
    factory = _factory()
    monkeypatch.setattr(today_feed, "SessionLocal", factory)

    def boom(db, *, settings=None, force=False, client=None):
        raise today_feed.TodayFeedError("模型超时")

    monkeypatch.setattr(today_feed, "refresh_today_feed", boom)
    result = today_feed.run_scheduled_today_feed(_settings())
    assert result == {"updated": False, "skipped": "error"}
    with factory() as session:
        run = session.scalars(select(JobRun)).one()
        assert run.job_name == "today_feed"
        assert run.status == "failed"
        assert "模型超时" in run.detail


def test_assistant_context_includes_plans_blockers_and_today_items(monkeypatch) -> None:
    monkeypatch.setattr(assistant, "security_brief", lambda session, security: {})
    monkeypatch.setattr(assistant, "security_financials", lambda security: {})
    factory = _factory()
    settings = _settings()
    with factory() as session:
        seeded = _seed_pool(session)
        client = FakeClient(
            [
                {"key": seeded["plan_key"], "why": "你持仓的美的集团到了三季报节点", "priority": 5},
                {"key": seeded["notice_key"], "why": "自选股出了重要公告", "priority": 4},
            ]
        )
        result = today_feed.refresh_today_feed(session, settings=settings, client=client)
        plan_item = next(row for row in result["items"] if row["kind"] == "plan")

        context = assistant.build_context(
            session,
            None,
            "这条推荐为什么推给我？",
            focus_type="today_item",
            focus_id=plan_item["id"],
        )
        assert context["label"] == "今日推荐：跟踪美的集团三季报"
        payload = context["payload"]
        assert payload["today_focus"]["type"] == "today_item"
        assert payload["today_focus"]["title"] == "跟踪美的集团三季报"
        assert payload["today_focus"]["why"] == "你持仓的美的集团到了三季报节点"
        assert payload["today_focus"]["security"]["name"] == "美的集团"
        assert {row["title"] for row in payload["today_items"]} == {
            "跟踪美的集团三季报",
            "美的集团 2026 年三季报",
        }
        assert [row["title"] for row in payload["plans"]] == ["跟踪美的集团三季报"]
        assert [row["title"] for row in payload["blockers"]] == ["缺授权"]
        assert {"今日推荐", "当前计划", "待处理阻碍"} <= set(context["sources"])
        assert context["securities"] == [seeded["security"].id]

        plan_context = assistant.build_context(
            session,
            None,
            "这个计划到哪一步了？",
            focus_type="plan",
            focus_id=seeded["plan"].id,
        )
        assert plan_context["label"] == "当前计划：跟踪美的集团三季报"
        assert plan_context["payload"]["today_focus"]["type"] == "plan"
        assert plan_context["payload"]["today_focus"]["detail"] == "等财报发布后核对毛利率"
        assert plan_context["securities"] == [seeded["security"].id]

        blocker_context = assistant.build_context(
            session,
            None,
            "这个阻碍怎么处理？",
            focus_type="blocker",
            focus_id=seeded["blocker"].id,
        )
        assert blocker_context["label"] == "待处理阻碍：缺授权"
        assert blocker_context["payload"]["today_focus"]["type"] == "blocker"
        assert blocker_context["payload"]["today_focus"]["action_hint"] == "去设置"

        # 条目 id 不存在：忽略焦点，按全局回答
        missing = assistant.build_context(
            session, None, "你好", focus_type="today_item", focus_id=99999
        )
        assert missing["label"] == "工作台全局"
        assert "today_focus" not in missing["payload"]


@pytest.fixture()
def api_client(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'today.db'}",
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


def test_dashboard_includes_today_feed_plans_blockers_and_metrics(api_client) -> None:
    api, factory = api_client
    day = today_feed.current_date()
    now = datetime.now(UTC)
    with factory() as session:
        sec = _security(session)
        session.add(
            AgentPlan(
                security_id=sec.id,
                title="跟踪美的集团",
                detail="看三季报",
                reason="持仓",
                status="active",
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            AgentBlocker(
                source="system",
                kind="authorization",
                title="缺模型密钥",
                detail="",
                action_hint="去设置",
                fingerprint="system:auth:ark",
                status="open",
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            TodayItem(
                date=day,
                fingerprint="plan:1",
                kind="plan",
                security_id=sec.id,
                ref_type="plan",
                ref_id=1,
                title="跟踪美的集团",
                why="你的持仓计划",
                priority=4,
                payload_json="{}",
                status="active",
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()
    dash = api.get("/api/dashboard").json()
    assert dash["today_date"] == day
    assert [row["title"] for row in dash["plans"]] == ["跟踪美的集团"]
    assert [row["title"] for row in dash["blockers"]] == ["缺模型密钥"]
    assert [row["title"] for row in dash["today_items"]] == ["跟踪美的集团"]
    assert dash["today_items"][0]["why"] == "你的持仓计划"
    assert dash["metrics"]["plan_count"] == 1
    assert dash["metrics"]["blocker_count"] == 1
    assert dash["metrics"]["today_item_count"] == 1


def test_today_api_refresh_and_update_item(api_client, monkeypatch) -> None:
    api, factory = api_client
    monkeypatch.setattr(web, "settings", replace(web.settings, ark_api_key=""))
    missing = api.post("/api/today/refresh")
    assert missing.status_code == 409
    assert "研究模型" in missing.json()["detail"]

    seen: dict = {}

    def fake_refresh(db, *, settings=None, force=False, client=None):
        seen["force"] = force
        return {
            "updated": True,
            "skipped": "",
            "selected": 1,
            "items": [
                {
                    "id": 1,
                    "kind": "plan",
                    "kind_label": "计划",
                    "title": "跟踪美的集团",
                    "why": "你的持仓计划",
                    "status": "active",
                }
            ],
        }

    monkeypatch.setattr(today_feed, "refresh_today_feed", fake_refresh)
    ok = api.post("/api/today/refresh")
    assert ok.status_code == 200
    assert ok.json()["updated"] is True
    assert seen["force"] is True

    def boom(*args, **kwargs):
        raise today_feed.TodayFeedError("模型挂了")

    monkeypatch.setattr(today_feed, "refresh_today_feed", boom)
    assert api.post("/api/today/refresh").status_code == 502

    monkeypatch.setattr(
        today_feed, "refresh_today_feed", lambda *a, **k: {"updated": False, "skipped": "busy"}
    )
    assert api.post("/api/today/refresh").status_code == 409

    now = datetime.now(UTC)
    with factory() as session:
        sec = _security(session)
        item = TodayItem(
            date=today_feed.current_date(),
            fingerprint="plan:9",
            kind="plan",
            security_id=sec.id,
            ref_type="plan",
            ref_id=9,
            title="跟踪美的集团",
            why="你的持仓计划",
            priority=4,
            payload_json="{}",
            status="active",
            created_at=now,
            updated_at=now,
        )
        session.add(item)
        session.commit()
        item_id = item.id

    patched = api.patch(f"/api/today/items/{item_id}", json={"status": "dismissed"})
    assert patched.status_code == 200
    assert patched.json()["status"] == "dismissed"
    assert api.get("/api/dashboard").json()["today_items"] == []
    assert api.patch(f"/api/today/items/{item_id}", json={"status": "bad"}).status_code == 400
    assert api.patch("/api/today/items/9999", json={"status": "handled"}).status_code == 404


def test_plans_list_api_and_assistant_chat_focus_payload(api_client, monkeypatch) -> None:
    """接口层：/api/plans 返回当前计划与阻碍；助理 chat 透传 focus_type/focus_id。"""
    api, factory = api_client
    with factory() as session:
        sec = _security(session)
        plan = AgentPlan(
            security_id=sec.id,
            title="跟踪美的集团",
            detail="看三季报",
            reason="持仓",
            status="active",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        session.add(plan)
        session.commit()
        plan_id = plan.id
    listed = api.get("/api/plans").json()
    assert [row["title"] for row in listed["items"]] == ["跟踪美的集团"]

    captured: dict = {}

    class FakeTurn:
        conversation_id = 1
        title = "问题"
        context_label = "当前计划：跟踪美的集团"
        sources = ["当前计划"]
        model = "test-model"
        effort = ""
        system_prompt = "system"
        messages = [{"role": "user", "content": "x"}]
        user_message_id = 1

    def fake_prepare_chat(session, settings, **kwargs):
        captured.update(kwargs)
        return FakeTurn()

    monkeypatch.setattr(assistant, "prepare_chat", fake_prepare_chat)
    monkeypatch.setattr(
        assistant,
        "stream_events",
        lambda settings, turn, bind: iter(
            [
                {
                    "type": "start",
                    "conversation_id": turn.conversation_id,
                    "title": turn.title,
                    "context_label": turn.context_label,
                    "sources": turn.sources,
                    "model": turn.model,
                },
                {"type": "done", "message_id": 1, "sources": turn.sources},
            ]
        ),
    )
    monkeypatch.setattr(
        web,
        "settings",
        replace(web.settings, ark_api_key="test-key"),
    )
    response = api.post(
        "/api/assistant/chat",
        json={
            "message": "这个计划到哪一步了？",
            "focus_type": "plan",
            "focus_id": plan_id,
        },
    )
    assert response.status_code == 200
    assert captured["focus_type"] == "plan"
    assert captured["focus_id"] == plan_id
    assert captured["security_id"] is None
    assert "当前计划：" in response.text
