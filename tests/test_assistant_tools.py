"""AI 投资助理工具：只读工具、到价提醒建议与需授权写操作的校验与边界。"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from stock_agent import assistant_permissions, assistant_tools, memory_document
from stock_agent.database import (
    AgentBlocker,
    Alert,
    AlertAck,
    AppSetting,
    Base,
    Checkpoint,
    Document,
    FrameworkEvent,
    PriceTrigger,
    ResearchCancel,
    ResearchStatus,
    Security,
    SecurityUniverse,
    TodayItem,
    TodoFeedback,
    TriggerEvent,
    TriggerEventAck,
    Watchlist,
)


@pytest.fixture()
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as db:
        db.add(
            Security(
                market="HK", code="00016", symbol="00016.HK", name="新鸿基地产", industry="未知"
            )
        )
        db.add(
            SecurityUniverse(
                market="HK", code="00005", symbol="00005.HK", name="汇丰控股", industry="未知"
            )
        )
        db.flush()
        db.add(
            PriceTrigger(
                security_id=1,
                direction="at_or_below",
                target_price=88.0,
                status="active",
                note="到我的观察位",
            )
        )
        db.commit()
        yield db


def test_call_reuses_kernel_readonly_tools_and_rejects_unknown(session) -> None:
    watch = assistant_tools.call(session, "list_watchlist", {})
    assert "error" not in watch
    assert assistant_tools.call(session, "not_a_tool", {}) == {"error": "未知工具：not_a_tool"}


def test_get_security_brief_requires_registered_security(session) -> None:
    missing = assistant_tools.call(
        session, "get_security_brief", {"market": "HK", "code": "09999"}
    )
    assert "没找到" in missing["error"]
    assert "permission_required" not in missing


def test_get_security_brief_returns_fields_and_identity(session, monkeypatch) -> None:
    monkeypatch.setattr(
        assistant_tools,
        "security_brief",
        lambda db, security: {
            "as_of": "2026-12-24",
            "last_price": 92.4,
            "pe_ttm": 9.8,
            "pb": 0.5,
            "pb_percentile_3y": 12.0,
            "roe_now": 6.1,
            "warning": "",
        },
    )
    result = assistant_tools.call(
        session, "get_security_brief", {"market": "HK", "code": "00016"}
    )
    assert result["name"] == "新鸿基地产"
    assert result["last_price"] == 92.4
    assert result["pb_percentile_3y"] == 12.0
    assert result["as_of"] == "2026-12-24"
    assert result["recent_documents"] == []


def test_get_security_brief_lists_recent_documents_with_ids(session, monkeypatch) -> None:
    monkeypatch.setattr(
        assistant_tools, "security_brief", lambda db, security: {"as_of": "2026-12-24"}
    )
    doc = Document(
        security_id=1,
        doc_type="announcement",
        title="NOTICE OF BOARD MEETING",
        published_at="2026-12-24",
        source_name="HKEXnews",
        source_url="https://example.test/a.pdf",
        text_content="Proposed declaration of special dividend.",
    )
    session.add(doc)
    session.commit()
    result = assistant_tools.call(
        session, "get_security_brief", {"market": "HK", "code": "00016"}
    )
    row = result["recent_documents"][0]
    assert row["document_id"] == doc.id
    assert row["title"] == "NOTICE OF BOARD MEETING"
    assert row["parsed"] is True
    assert row["source_url"] == "https://example.test/a.pdf"


def test_read_document_returns_text_and_flags_missing(session) -> None:
    doc = Document(
        security_id=1,
        doc_type="announcement",
        title="NOTICE OF BOARD MEETING",
        published_at="2026-12-24",
        source_name="HKEXnews",
        source_url="https://example.test/a.pdf",
        text_content="  Proposed declaration of special dividend. No amount disclosed.  ",
    )
    blank = Document(
        security_id=1,
        doc_type="announcement",
        title="只有标题的公告",
        published_at="2026-12-23",
        source_name="HKEXnews",
        source_url="https://example.test/b.pdf",
        text_content=None,
    )
    long = Document(
        security_id=1,
        doc_type="announcement",
        title="很长的文档",
        published_at="2026-12-22",
        source_name="HKEXnews",
        source_url="https://example.test/c.pdf",
        text_content="字" * 6100,
    )
    session.add_all([doc, blank, long])
    session.commit()

    got = assistant_tools.call(session, "read_document", {"document_id": doc.id})
    assert got["ok"] is True
    assert got["parsed"] is True
    assert got["document_id"] == doc.id
    assert got["name"] == "新鸿基地产"
    assert got["text"] == "Proposed declaration of special dividend. No amount disclosed."
    assert got["source_url"] == "https://example.test/a.pdf"

    missing_text = assistant_tools.call(session, "read_document", {"document_id": blank.id})
    assert missing_text["ok"] is True
    assert missing_text["parsed"] is False
    assert missing_text["text"] == ""
    assert "还没有正文" in missing_text["message"]
    assert missing_text["source_url"] == "https://example.test/b.pdf"

    clipped = assistant_tools.call(session, "read_document", {"document_id": long.id})
    assert clipped["chars"] == 6100
    assert clipped["truncated"] is True
    assert len(clipped["text"]) == 6000

    unknown = assistant_tools.call(session, "read_document", {"document_id": 9999})
    assert "没找到文档" in unknown["error"]
    bad = assistant_tools.call(session, "read_document", {"document_id": "abc"})
    assert "正整数" in bad["error"]


def test_get_security_financials_turns_errors_into_error(session, monkeypatch) -> None:
    def boom(security):
        raise RuntimeError("财报源超时")

    monkeypatch.setattr(assistant_tools, "security_financials", boom)
    result = assistant_tools.call(
        session, "get_security_financials", {"security_id": 1}
    )
    assert "财务摘要取不到" in result["error"]
    assert "财报源超时" in result["error"]


def test_list_triggers_returns_existing_items(session) -> None:
    result = assistant_tools.call(session, "list_triggers", {})
    assert result["count"] == 1
    row = result["items"][0]
    assert row["name"] == "新鸿基地产"
    assert row["direction"] == "at_or_below"
    assert row["target_price"] == 88.0


def test_propose_price_trigger_validates_without_writing(session) -> None:
    result = assistant_tools.call(
        session,
        "propose_price_trigger",
        {
            "security_id": 1,
            "direction": "at_or_below",
            "target_price": 85.12345,
            "note": "  跌到  我的观察位  ",
        },
    )
    assert result["ok"] is True
    proposal = result["proposal"]
    assert proposal["action"] == "create_trigger"
    assert proposal["security_id"] == 1
    assert proposal["security_name"] == "新鸿基地产"
    assert proposal["direction"] == "at_or_below"
    assert proposal["target_price"] == 85.123
    assert proposal["note"] == "跌到 我的观察位"
    assert "点确认" in result["message"]
    # 只是建议卡，绝不写库
    assert len(session.scalars(select(PriceTrigger)).all()) == 1

    bad_direction = assistant_tools.call(
        session,
        "propose_price_trigger",
        {"security_id": 1, "direction": "buy", "target_price": 80},
    )
    assert "direction" in bad_direction["error"]
    for price in (0, -5, "abc", float("nan"), 2_000_000):
        bad_price = assistant_tools.call(
            session,
            "propose_price_trigger",
            {"security_id": 1, "direction": "at_or_below", "target_price": price},
        )
        assert "target_price" in bad_price["error"]
    missing = assistant_tools.call(
        session,
        "propose_price_trigger",
        {"market": "HK", "code": "09999", "direction": "at_or_above", "target_price": 100},
    )
    assert "没找到" in missing["error"]
    assert len(session.scalars(select(PriceTrigger)).all()) == 1


def test_unregistered_universe_stock_requires_auto_archive_permission(session) -> None:
    result = assistant_tools.call(
        session, "get_security_brief", {"market": "HK", "code": "00005"}
    )
    assert "没找到" in result["error"]
    assert result["permission_required"] == "auto_archive_security"
    assert result["name"] == "汇丰控股"
    # 没权限绝不补建档、也不写权限
    assert session.scalars(select(Security).where(Security.code == "00005")).first() is None
    assert session.scalars(select(AppSetting)).all() == []
    financials = assistant_tools.call(
        session, "get_security_financials", {"market": "HK", "code": "00005"}
    )
    assert financials["permission_required"] == "auto_archive_security"
    valuation = assistant_tools.call(
        session, "get_valuation", {"market": "HK", "code": "00005"}
    )
    assert valuation["permission_required"] == "auto_archive_security"
    # 缺 market + code 只提示先搜索，不引导申请权限
    vague = assistant_tools.call(session, "get_security_brief", {"code": "00005"})
    assert "没找到" in vague["error"]
    assert "permission_required" not in vague


def test_request_permission_returns_card_without_writing(session) -> None:
    result = assistant_tools.call(
        session,
        "request_permission",
        {"permission": "auto_archive_security", "reason": "  查  新鸿基地产  "},
    )
    assert result["ok"] is True
    request = result["permission_request"]
    assert request == {
        "permission": "auto_archive_security",
        "label": "自动补建档",
        "description": assistant_permissions.PERMISSIONS["auto_archive_security"]["description"],
        "reason": "查 新鸿基地产",
    }
    assert "允许，长期有效" in result["message"]
    # 申请只是建议卡，绝不写授权
    assert session.scalars(select(AppSetting)).all() == []
    bad = assistant_tools.call(
        session, "request_permission", {"permission": "nope", "reason": "x"}
    )
    assert "未知权限" in bad["error"]
    # 已授权后不再出申请卡
    assistant_permissions.grant(session, "auto_archive_security")
    already = assistant_tools.call(
        session, "request_permission", {"permission": "auto_archive_security", "reason": "x"}
    )
    assert already["already_granted"] is True
    assert "permission_request" not in already


def test_auto_archive_permission_creates_security_then_reads(session, monkeypatch) -> None:
    monkeypatch.setattr(
        assistant_tools,
        "security_brief",
        lambda db, security: {"as_of": "2026-12-24", "last_price": 68.2, "warning": ""},
    )
    assistant_permissions.grant(session, "auto_archive_security")
    result = assistant_tools.call(
        session, "get_security_brief", {"market": "HK", "code": "00005"}
    )
    assert result["name"] == "汇丰控股"
    assert result["last_price"] == 68.2
    created = session.scalars(select(Security).where(Security.code == "00005")).all()
    assert len(created) == 1
    # 再查命中已建档，不重复创建
    again = assistant_tools.call(
        session, "get_security_brief", {"market": "HK", "code": "00005"}
    )
    assert again["security_id"] == created[0].id
    assert len(session.scalars(select(Security).where(Security.code == "00005")).all()) == 1


def test_auto_archive_permission_applies_to_valuation_and_trigger_proposal(session) -> None:
    assistant_permissions.grant(session, "auto_archive_security")
    valuation = assistant_tools.call(
        session, "get_valuation", {"market": "HK", "code": "00005"}
    )
    assert "没找到" not in valuation.get("error", "")
    assert "还没有估值分位数据" in valuation["error"]
    proposal = assistant_tools.call(
        session,
        "propose_price_trigger",
        {"market": "HK", "code": "00005", "direction": "at_or_below", "target_price": 60},
    )
    assert proposal["ok"] is True
    assert proposal["proposal"]["security_name"] == "汇丰控股"
    assert len(session.scalars(select(Security).where(Security.code == "00005")).all()) == 1


def test_add_watchlist_requires_permission_and_then_writes(session) -> None:
    blocked = assistant_tools.call(
        session, "add_watchlist", {"security_id": 1, "note": "  等  回购  "}
    )
    assert blocked["permission_required"] == "add_watchlist"
    assert "request_permission" in blocked["error"]
    assert session.scalars(select(Watchlist)).all() == []

    assistant_permissions.grant(session, "add_watchlist")
    result = assistant_tools.call(
        session, "add_watchlist", {"security_id": 1, "note": "  等  回购  "}
    )
    assert result["ok"] is True
    assert result["already_in_watchlist"] is False
    assert result["note"] == "等 回购"
    rows = session.scalars(select(Watchlist)).all()
    assert [(row.security_id, row.active, row.thesis_note) for row in rows] == [
        (1, True, "等 回购")
    ]
    again = assistant_tools.call(session, "add_watchlist", {"security_id": 1, "note": ""})
    assert again["already_in_watchlist"] is True
    # 不传理由不会把已有理由清空（沿用 add_to_watchlist 语义）
    assert again["note"] == "等 回购"
    assert len(session.scalars(select(Watchlist)).all()) == 1
    # 未建档但标的池里有：加自选权限本身包含从标的池补建档
    hsbc = assistant_tools.call(
        session, "add_watchlist", {"market": "HK", "code": "00005", "note": "观察"}
    )
    assert hsbc["ok"] is True
    assert hsbc["name"] == "汇丰控股"
    assert len(session.scalars(select(Security).where(Security.code == "00005")).all()) == 1


def test_start_research_requires_permission_and_starts_background(session, monkeypatch) -> None:
    settings = SimpleNamespace(ark_api_key="test-key")
    blocked = assistant_tools.call(
        session, "start_research", {"security_id": 1}, settings=settings
    )
    assert blocked["permission_required"] == "start_research"
    assert "request_permission" in blocked["error"]

    started: list[tuple[int, object]] = []
    monkeypatch.setattr(
        assistant_tools,
        "_start_research_background",
        lambda security_id, cfg: started.append((security_id, cfg)),
    )
    assistant_permissions.grant(session, "start_research")
    # 没配研究模型不发任务
    no_key = assistant_tools.call(
        session,
        "start_research",
        {"security_id": 1},
        settings=SimpleNamespace(ark_api_key=""),
    )
    assert "研究模型" in no_key["error"]
    assert started == []
    ok = assistant_tools.call(session, "start_research", {"security_id": 1}, settings=settings)
    assert ok["ok"] is True
    assert "后台" in ok["message"]
    assert started == [(1, settings)]
    # 未建档但标的池里有：发起研究同样先补建档再启动
    hsbc = assistant_tools.call(
        session, "start_research", {"market": "HK", "code": "00005"}, settings=settings
    )
    assert hsbc["ok"] is True
    assert hsbc["name"] == "汇丰控股"
    hsbc_id = session.scalars(select(Security.id).where(Security.code == "00005")).one()
    assert started == [(1, settings), (hsbc_id, settings)]


def test_start_research_rejects_when_already_running(session, monkeypatch) -> None:
    started: list[int] = []
    monkeypatch.setattr(
        assistant_tools,
        "_start_research_background",
        lambda security_id, cfg: started.append(security_id),
    )
    assistant_permissions.grant(session, "start_research")
    session.add(ResearchStatus(security_id=1, status="running", stage="收集公告"))
    session.commit()
    result = assistant_tools.call(
        session,
        "start_research",
        {"security_id": 1},
        settings=SimpleNamespace(ark_api_key="test-key"),
    )
    assert "正在进行" in result["error"]
    assert "收集公告" in result["error"]
    assert started == []


def test_start_research_background_marks_progress_before_thread(monkeypatch) -> None:
    """真实后台启动胶水：先 ResearchProgress.start() 标 running，再起线程跑研究任务。"""
    calls: list[tuple[str, int]] = []
    done = threading.Event()

    class FakeProgress:
        def __init__(self, security_id: int) -> None:
            self.security_id = security_id

        def start(self) -> None:
            calls.append(("progress", self.security_id))

    def fake_job(cfg, security_id: int) -> None:
        calls.append(("job", security_id))
        done.set()

    monkeypatch.setattr(assistant_tools, "ResearchProgress", FakeProgress)
    monkeypatch.setattr(assistant_tools, "run_research_job", fake_job)
    assistant_tools._start_research_background(7, "cfg")
    assert done.wait(2.0)
    assert calls == [("progress", 7), ("job", 7)]


def test_remove_watchlist_requires_permission_and_pauses_triggers(session) -> None:
    session.add(Watchlist(security_id=1, thesis_note="观察", active=True))
    session.commit()
    blocked = assistant_tools.call(session, "remove_watchlist", {"security_id": 1})
    assert blocked["permission_required"] == "manage_watchlist"
    assert "request_permission" in blocked["error"]
    assert session.scalars(select(Watchlist)).one().active is True
    assert session.get(PriceTrigger, 1).status == "active"

    assistant_permissions.grant(session, "manage_watchlist")
    removed = assistant_tools.call(session, "remove_watchlist", {"security_id": 1})
    assert removed["ok"] is True
    assert removed["already_removed"] is False
    assert removed["paused_triggers"] == 1
    assert "暂停" in removed["message"]
    assert session.scalars(select(Watchlist)).one().active is False
    assert session.get(PriceTrigger, 1).status == "paused"

    again = assistant_tools.call(session, "remove_watchlist", {"security_id": 1})
    assert again["already_removed"] is True
    assert again["paused_triggers"] == 0
    missing = assistant_tools.call(
        session, "remove_watchlist", {"market": "HK", "code": "09999"}
    )
    assert "没找到" in missing["error"]


def test_update_watchlist_note_requires_permission_and_updates(session) -> None:
    session.add(Watchlist(security_id=1, thesis_note="旧理由", active=True))
    session.commit()
    blocked = assistant_tools.call(
        session, "update_watchlist_note", {"security_id": 1, "note": "新理由"}
    )
    assert blocked["permission_required"] == "manage_watchlist"
    assert session.scalars(select(Watchlist)).one().thesis_note == "旧理由"

    assistant_permissions.grant(session, "manage_watchlist")
    updated = assistant_tools.call(
        session, "update_watchlist_note", {"security_id": 1, "note": "  新  理由  "}
    )
    assert updated["ok"] is True
    assert updated["note"] == "新 理由"
    assert session.scalars(select(Watchlist)).one().thesis_note == "新 理由"
    missing_note = assistant_tools.call(
        session, "update_watchlist_note", {"security_id": 1}
    )
    assert "note" in missing_note["error"]
    cleared = assistant_tools.call(
        session, "update_watchlist_note", {"security_id": 1, "note": ""}
    )
    assert cleared["ok"] is True
    assert session.scalars(select(Watchlist)).one().thesis_note == ""
    assistant_tools.call(session, "remove_watchlist", {"security_id": 1})
    not_in = assistant_tools.call(
        session, "update_watchlist_note", {"security_id": 1, "note": "x"}
    )
    assert "不在自选" in not_in["error"]


def test_delete_price_trigger_requires_permission_and_deletes_one(session) -> None:
    second = PriceTrigger(
        security_id=1, direction="at_or_above", target_price=120.0, status="paused", note=""
    )
    session.add(second)
    session.flush()
    event = TriggerEvent(
        trigger_id=1,
        security_id=1,
        fingerprint="fp-del",
        observed_price=80.0,
        target_price=88.0,
        direction="at_or_below",
        title="到价提醒：新鸿基地产",
        body="跌破 88",
    )
    session.add(event)
    session.commit()
    second_id = second.id

    listed = assistant_tools.call(session, "list_triggers", {})
    assert listed["pending_event_count"] == 1
    assert listed["pending_events"][0]["id"] == event.id

    blocked = assistant_tools.call(session, "delete_price_trigger", {"trigger_id": 1})
    assert blocked["permission_required"] == "manage_triggers"
    assert session.get(PriceTrigger, 1) is not None

    assistant_permissions.grant(session, "manage_triggers")
    deleted = assistant_tools.call(session, "delete_price_trigger", {"trigger_id": 1})
    assert deleted["ok"] is True
    assert deleted["name"] == "新鸿基地产"
    assert deleted["target_price"] == 88.0
    assert session.get(PriceTrigger, 1) is None
    assert session.get(PriceTrigger, second_id) is not None
    # 历史到价事件保留（与页面删除一致，读取时兼容 trigger 为空）
    kept = session.get(TriggerEvent, event.id)
    assert kept is not None
    assert kept.trigger is None
    missing = assistant_tools.call(session, "delete_price_trigger", {"trigger_id": 999})
    assert "没找到" in missing["error"]
    bad = assistant_tools.call(session, "delete_price_trigger", {"trigger_id": "abc"})
    assert "trigger_id" in bad["error"]


def test_set_price_trigger_status_and_mark_event_handled(session) -> None:
    event = TriggerEvent(
        trigger_id=1,
        security_id=1,
        fingerprint="fp-handle",
        observed_price=80.0,
        target_price=88.0,
        direction="at_or_below",
        title="到价提醒：新鸿基地产",
        body="跌破 88",
    )
    session.add(event)
    session.commit()

    blocked_status = assistant_tools.call(
        session, "set_price_trigger_status", {"trigger_id": 1, "status": "paused"}
    )
    assert blocked_status["permission_required"] == "manage_triggers"
    blocked_event = assistant_tools.call(
        session, "mark_trigger_event_handled", {"event_id": event.id}
    )
    assert blocked_event["permission_required"] == "manage_triggers"
    assert session.get(PriceTrigger, 1).status == "active"
    assert session.get(TriggerEventAck, event.id) is None

    assistant_permissions.grant(session, "manage_triggers")
    paused = assistant_tools.call(
        session, "set_price_trigger_status", {"trigger_id": 1, "status": "paused"}
    )
    assert paused["ok"] is True
    assert paused["changed"] is True
    assert paused["status"] == "paused"
    assert session.get(PriceTrigger, 1).status == "paused"
    again = assistant_tools.call(
        session, "set_price_trigger_status", {"trigger_id": 1, "status": "paused"}
    )
    assert again["changed"] is False
    resumed = assistant_tools.call(
        session, "set_price_trigger_status", {"trigger_id": 1, "status": "active"}
    )
    assert resumed["changed"] is True
    assert session.get(PriceTrigger, 1).status == "active"
    bad = assistant_tools.call(
        session, "set_price_trigger_status", {"trigger_id": 1, "status": "triggered"}
    )
    assert "status" in bad["error"]
    missing = assistant_tools.call(
        session, "set_price_trigger_status", {"trigger_id": 999, "status": "paused"}
    )
    assert "没找到" in missing["error"]

    handled = assistant_tools.call(
        session, "mark_trigger_event_handled", {"event_id": event.id}
    )
    assert handled["ok"] is True
    assert handled["already"] is False
    assert session.get(TriggerEventAck, event.id) is not None
    assert (
        assistant_tools.call(session, "list_triggers", {})["pending_event_count"] == 0
    )
    assert session.scalars(select(TodoFeedback)).one().action == "handled"
    again_handled = assistant_tools.call(
        session, "mark_trigger_event_handled", {"event_id": event.id}
    )
    assert again_handled["already"] is True
    assert len(session.scalars(select(TodoFeedback)).all()) == 1
    restored = assistant_tools.call(
        session, "mark_trigger_event_handled", {"event_id": event.id, "handled": False}
    )
    assert restored["ok"] is True
    assert session.get(TriggerEventAck, event.id) is None
    assert (
        assistant_tools.call(session, "list_triggers", {})["pending_event_count"] == 1
    )
    restored_again = assistant_tools.call(
        session, "mark_trigger_event_handled", {"event_id": event.id, "handled": False}
    )
    assert restored_again["already"] is True


def test_mark_alert_handled_limits_to_valuation_signals(session) -> None:
    valuation = Alert(
        security_id=1,
        document_id=None,
        fingerprint="sig|valuation|HK|00016|2026-12-26",
        level="info",
        title="估值信号",
        body="PE 分位跌破线",
        sent=False,
    )
    notice = Alert(
        security_id=1,
        document_id=1,
        fingerprint="notice-1",
        level="info",
        title="公告提醒",
        body="公告",
        sent=False,
    )
    checkpoint = Alert(
        security_id=1,
        document_id=None,
        fingerprint="checkpoint:cp-1",
        level="info",
        title="判断点提醒",
        body="判断点",
        sent=False,
    )
    session.add_all([valuation, notice, checkpoint])
    session.commit()

    blocked = assistant_tools.call(
        session, "mark_alert_handled", {"alert_id": valuation.id}
    )
    assert blocked["permission_required"] == "manage_signals"
    assert session.get(AlertAck, valuation.id) is None

    assistant_permissions.grant(session, "manage_signals")
    for wrong in (notice, checkpoint):
        bad = assistant_tools.call(session, "mark_alert_handled", {"alert_id": wrong.id})
        assert "只能处理估值信号" in bad["error"]
        assert session.get(AlertAck, wrong.id) is None
    ok = assistant_tools.call(session, "mark_alert_handled", {"alert_id": valuation.id})
    assert ok["ok"] is True
    assert ok["already"] is False
    assert session.get(AlertAck, valuation.id) is not None
    again = assistant_tools.call(
        session, "mark_alert_handled", {"alert_id": valuation.id}
    )
    assert again["already"] is True
    undone = assistant_tools.call(
        session, "mark_alert_handled", {"alert_id": valuation.id, "handled": False}
    )
    assert undone["ok"] is True
    assert undone["already"] is False
    assert session.get(AlertAck, valuation.id) is None
    missing = assistant_tools.call(session, "mark_alert_handled", {"alert_id": 9999})
    assert "没找到" in missing["error"]


def test_resolve_blocker_and_update_today_item(session) -> None:
    blocker = AgentBlocker(
        source="system",
        kind="authorization",
        title="缺 iFinD 授权",
        detail="凭据过期",
        fingerprint="fp-blocker",
        status="open",
    )
    item = TodayItem(
        date="2026-12-26",
        fingerprint="fp-item",
        kind="plan",
        title="跟踪美的三季报",
        payload_json="{}",
        status="active",
    )
    session.add_all([blocker, item])
    session.commit()
    blocked_b = assistant_tools.call(
        session, "resolve_blocker", {"blocker_id": blocker.id, "status": "done"}
    )
    assert blocked_b["permission_required"] == "manage_today"
    blocked_i = assistant_tools.call(
        session, "update_today_item", {"item_id": item.id, "status": "handled"}
    )
    assert blocked_i["permission_required"] == "manage_today"
    assert session.get(AgentBlocker, blocker.id).status == "open"
    assert session.get(TodayItem, item.id).status == "active"

    assistant_permissions.grant(session, "manage_today")
    done = assistant_tools.call(
        session, "resolve_blocker", {"blocker_id": blocker.id, "status": "done"}
    )
    assert done["ok"] is True
    assert done["already"] is False
    assert done["title"] == "缺 iFinD 授权"
    assert session.get(AgentBlocker, blocker.id).status == "done"
    blocker_feedback = session.scalars(
        select(TodoFeedback).where(TodoFeedback.target_type == "blocker")
    ).one()
    assert blocker_feedback.target_id == blocker.id
    assert blocker_feedback.action == "handled"

    dismissed = assistant_tools.call(
        session, "update_today_item", {"item_id": item.id, "status": "dismissed"}
    )
    assert dismissed["ok"] is True
    assert dismissed["already"] is False
    assert session.get(TodayItem, item.id).status == "dismissed"
    item_feedback = session.scalars(
        select(TodoFeedback).where(TodoFeedback.target_type == "today_item")
    ).one()
    assert item_feedback.action == "dismissed"
    again = assistant_tools.call(
        session, "update_today_item", {"item_id": item.id, "status": "dismissed"}
    )
    assert again["already"] is True
    bad = assistant_tools.call(
        session, "resolve_blocker", {"blocker_id": blocker.id, "status": "open"}
    )
    assert "status" in bad["error"]
    missing_item = assistant_tools.call(
        session, "update_today_item", {"item_id": 999, "status": "handled"}
    )
    assert "不存在" in missing_item["error"]


def test_list_and_resolve_checkpoints(session) -> None:
    row = Checkpoint(
        security_id=1,
        analysis_id=1,
        version=1,
        kind="confirm",
        text="2026Q3 毛利率回到 27% 以上",
        status="open",
    )
    session.add(row)
    session.commit()
    listed = assistant_tools.call(session, "list_checkpoints", {"security_id": 1})
    assert listed["count"] == 1
    assert listed["items"][0]["id"] == row.id
    assert listed["items"][0]["status_label"] == "待验证"
    blocked = assistant_tools.call(
        session, "resolve_checkpoint", {"checkpoint_id": row.id, "status": "confirmed"}
    )
    assert blocked["permission_required"] == "manage_checkpoints"
    assert session.get(Checkpoint, row.id).status == "open"

    assistant_permissions.grant(session, "manage_checkpoints")
    ok = assistant_tools.call(
        session,
        "resolve_checkpoint",
        {"checkpoint_id": row.id, "status": "confirmed", "note": "  三季报  确认  "},
    )
    assert ok["ok"] is True
    assert ok["status_label"] == "已成立"
    assert ok["note"] == "三季报 确认"
    done = session.get(Checkpoint, row.id)
    assert done.status == "confirmed"
    assert done.resolve_note == "三季报 确认"
    assert done.resolved_at is not None
    event = session.scalars(select(FrameworkEvent)).one()
    assert event.kind == "checkpoint_judge"
    assert event.ref_id == row.id
    bad = assistant_tools.call(
        session, "resolve_checkpoint", {"checkpoint_id": row.id, "status": "nope"}
    )
    assert "status" in bad["error"]
    missing = assistant_tools.call(
        session, "resolve_checkpoint", {"checkpoint_id": 999, "status": "broken"}
    )
    assert "没找到" in missing["error"]


def test_add_memory_note_requires_permission_and_appends(session) -> None:
    blocked = assistant_tools.call(session, "add_memory_note", {"text": "我不碰医药"})
    assert blocked["permission_required"] == "manage_memory"
    before = memory_document.get_document(session)["content"]
    assert "我不碰医药" not in before

    assistant_permissions.grant(session, "manage_memory")
    ok = assistant_tools.call(session, "add_memory_note", {"text": "  我  不碰  医药  "})
    assert ok["ok"] is True
    assert ok["added"] is True
    content = memory_document.get_document(session)["content"]
    assert "- 我 不碰 医药" in content
    again = assistant_tools.call(session, "add_memory_note", {"text": "我 不碰 医药"})
    assert again["ok"] is True
    assert again["added"] is False
    assert memory_document.get_document(session)["content"] == content
    empty = assistant_tools.call(session, "add_memory_note", {"text": "   "})
    assert "text" in empty["error"]


def test_cancel_research_requires_permission_and_requests_cancel(session) -> None:
    row = ResearchStatus(security_id=1, status="running", stage="收集公告")
    session.add(row)
    session.commit()
    blocked = assistant_tools.call(session, "cancel_research", {"security_id": 1})
    assert blocked["permission_required"] == "manage_research"
    assert session.get(ResearchStatus, row.id).status == "running"
    assert (
        session.scalar(select(ResearchCancel).where(ResearchCancel.security_id == 1)) is None
    )

    assistant_permissions.grant(session, "manage_research")
    ok = assistant_tools.call(session, "cancel_research", {"security_id": 1})
    assert ok["ok"] is True
    assert ok["already_cancelling"] is False
    assert session.get(ResearchStatus, row.id).status == "cancelling"
    assert (
        session.scalar(select(ResearchCancel).where(ResearchCancel.security_id == 1)) is not None
    )
    again = assistant_tools.call(session, "cancel_research", {"security_id": 1})
    assert again["already_cancelling"] is True

    row.status = "success"
    cancel = session.scalar(select(ResearchCancel).where(ResearchCancel.security_id == 1))
    assert cancel is not None
    session.delete(cancel)
    session.commit()
    none = assistant_tools.call(session, "cancel_research", {"security_id": 1})
    assert "没有进行中的研究" in none["error"]


@pytest.mark.parametrize(
    "name",
    [
        "manage_watchlist",
        "manage_triggers",
        "manage_signals",
        "manage_today",
        "manage_checkpoints",
        "manage_memory",
        "manage_research",
    ],
)
def test_request_permission_cards_for_new_permissions(session, name) -> None:
    result = assistant_tools.call(
        session, "request_permission", {"permission": name, "reason": "测试"}
    )
    assert result["ok"] is True
    assert result["permission_request"]["permission"] == name
    assert (
        result["permission_request"]["label"]
        == assistant_permissions.PERMISSIONS[name]["label"]
    )
    assert session.scalars(select(AppSetting)).all() == []
