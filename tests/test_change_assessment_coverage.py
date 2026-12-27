"""公告评估不能只认"这轮新入库的那些"。

实际遇到过的坑：深研会先把同一只票的公告收进库，监控轮次再跑时
collect_documents 因为 URL 已存在而跳过它们，于是这些公告永远进不了
评估环节——曾出现 302 份有正文的 material 公告只被评估过 1 份的情况。

这里用探针文档把这件事钉住：预先入库、发布日落在监控窗口内、
且标题是重要公告的文档，监控必须评估它。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from stock_agent import services
from stock_agent.app_settings import MODEL_KEY
from stock_agent.config import Settings
from stock_agent.database import (
    Alert,
    Analysis,
    AppSetting,
    Base,
    Document,
    Security,
    Watchlist,
)


class FakeAssessment:
    materiality = "important"
    event_summary = "回购进展"
    facts = ["累计回购 652 万股"]
    thesis_effect = "unchanged"
    thesis_effect_reason = "回购规模未超计划"
    verification_items = ["核对注销进度"]

    def model_dump_json(self) -> str:
        return '{"event_summary": "回购进展"}'


class FakeClient:
    """只记录被调用了哪些文档，不真的调模型。"""

    def __init__(self) -> None:
        self.seen: list[str] = []

    def assess_change(self, security, title, url, text, previous):  # type: ignore[no-untyped-def]
        self.seen.append(title)
        return FakeAssessment()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'app.db'}")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    session = session_factory()

    security = Security(market="A", code="600519", symbol="600519.SH", name="贵州茅台")
    session.add(security)
    session.commit()
    # 加自选的时间定在 30 天前：没有报告时，评估窗口的起点就是它。
    # 不显式给的话默认是"今天"，窗口会窄到只剩当天公告。
    item = Watchlist(
        security_id=security.id,
        active=True,
        added_at=datetime.now(UTC) - timedelta(days=30),
    )
    session.add(item)
    session.add(AppSetting(key=MODEL_KEY, value="test-model"))
    session.commit()

    client = FakeClient()
    monkeypatch.setattr(
        services,
        "ArkResearchClient",
        lambda settings, model=None, effort="", llm=None: client,
    )
    monkeypatch.setattr(services, "collect_documents", lambda *a, **k: ([], []))
    # 补下载正文会真的去连公告地址：这里不测下载，别让每条用例等连接超时
    monkeypatch.setattr(services, "backfill_material_text", lambda *a, **k: (0, []))
    monkeypatch.setattr(
        services, "build_notifier", lambda settings: type("N", (), {"configured": False})()
    )
    monkeypatch.setattr(services, "latest_report", lambda session, sid: None)
    yield session, item, client
    session.close()


def _document(session, security, title: str, published: str, text: str | None) -> Document:
    doc = Document(
        security_id=security.id,
        doc_type="announcement",
        title=title,
        published_at=published,
        source_name="东方财富",
        source_url=f"https://example.invalid/{title[:20]}",
        text_content=text,
    )
    session.add(doc)
    session.commit()
    return doc


def test_prerecorded_material_document_is_still_assessed(env) -> None:
    """深研预先入库的 material 公告，监控必须评估它。"""
    session, item, client = env
    security = item.security
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    _document(session, security, "贵州茅台:关于股份回购进展公告", yesterday, "正文内容")

    services.monitor_security(session, Settings(ark_api_key="k"), item)

    assert client.seen == ["贵州茅台:关于股份回购进展公告"], "预先入库的公告没有被评估"


def test_assessed_document_is_not_assessed_twice(env) -> None:
    """评估过的公告下一轮不该再评估一次。"""
    session, item, client = env
    security = item.security
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    doc = _document(session, security, "贵州茅台:关于股份回购进展公告", yesterday, "正文内容")
    session.add(
        Analysis(
            security_id=security.id,
            document_id=doc.id,
            analysis_type="change_assessment",
            version=1,
            model="test-model",
            data_as_of=yesterday,
            payload_json="{}",
        )
    )
    session.commit()

    services.monitor_security(session, Settings(ark_api_key="k"), item)

    assert client.seen == [], "评估过的公告被重复评估了"


def test_old_document_outside_window_is_not_assessed(env) -> None:
    """窗口外的老公告不该被翻出来评估——那是深研的材料，不是新变化。"""
    session, item, client = env
    security = item.security
    old = (date.today() - timedelta(days=400)).isoformat()
    _document(session, security, "贵州茅台:关于股份回购进展公告", old, "正文内容")

    services.monitor_security(session, Settings(ark_api_key="k"), item)

    assert client.seen == [], "窗口外的老公告被评估了"


def test_non_material_document_is_not_assessed(env) -> None:
    """例行文件（月报表之类）不该触发评估。"""
    session, item, client = env
    security = item.security
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    _document(session, security, "Monthly Return of Equity Issuer", yesterday, "正文内容")

    services.monitor_security(session, Settings(ark_api_key="k"), item)

    assert client.seen == [], "非 material 公告被评估了"


def test_document_without_text_is_not_assessed(env) -> None:
    """没有正文的公告不评估，也不建假记录。

    以前这里会写一条占位评估并标成 important——那是替模型下结论：
    它其实一个字都没读到，却照样发飞书、进投资逻辑的证据链。
    """
    session, item, client = env
    security = item.security
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    doc = _document(session, security, "贵州茅台:关于股份回购进展公告", yesterday, None)

    services.monitor_security(session, Settings(ark_api_key="k"), item)

    rows = session.query(Analysis).filter(
        Analysis.document_id == doc.id,
        Analysis.analysis_type == "change_assessment",
    ).all()
    assert rows == [], "没有正文的公告写了一条假评估"
    assert client.seen == [], "没有正文却去调了模型"
    assert session.query(Alert).count() == 0, "没有正文却发了一条告警"


def test_document_filled_later_is_assessed_again(env) -> None:
    """正文后来补上了，要能重新排进评估。

    不能被一条"已处理"的记录永久挡住——正文晚到的公告，
    恰恰是最可能改变判断的那种。
    """
    session, item, client = env
    security = item.security
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    doc = _document(session, security, "贵州茅台:关于股份回购进展公告", yesterday, None)

    services.monitor_security(session, Settings(ark_api_key="k"), item)
    assert client.seen == [], "没有正文却被评估了"

    doc.text_content = "正文内容"
    session.commit()
    services.monitor_security(session, Settings(ark_api_key="k"), item)

    assert client.seen == ["贵州茅台:关于股份回购进展公告"], "正文补上后没有被重新评估"


def test_unreadable_material_document_leaves_a_trace(env) -> None:
    """读不出来的重要公告要在任务日志里留个数，不能无声无息地消失。"""
    session, item, client = env
    security = item.security
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    _document(session, security, "贵州茅台:关于股份回购进展公告", yesterday, None)

    _, warnings = services.monitor_security(session, Settings(ark_api_key="k"), item)

    assert any("没有正文" in warning for warning in warnings), "读不出来的公告没有在任务日志里留痕"
    assert client.seen == [], "没有正文却去调了模型"


def test_unreadable_routine_document_is_not_counted(env) -> None:
    """例行文件读不出来不算数——它本来也不参与评估。"""
    session, item, client = env
    security = item.security
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    _document(session, security, "Monthly Return of Equity Issuer", yesterday, None)

    _, warnings = services.monitor_security(session, Settings(ark_api_key="k"), item)

    assert not any("没有正文" in warning for warning in warnings), "例行文件不该计入读不出来的公告"

def test_documents_without_text_do_not_consume_round_budget(env) -> None:
    """读不了的公告不该占掉每轮 5 个评估机会。"""
    session, item, client = env
    security = item.security
    today = date.today().isoformat()
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    # 读不了的这份更新：额度按发布时间倒序分配，它会排在前面
    for index in range(6):
        _document(session, security, f"贵州茅台:关于股份回购进展公告空{index}", today, None)
    for index in range(3):
        _document(
            session, security, f"贵州茅台:关于股份回购进展公告实{index}", yesterday, "正文内容"
        )

    services.monitor_security(session, Settings(ark_api_key="k"), item)

    assert len(client.seen) == 3, "读不了的公告占掉了评估额度"


def test_assess_is_capped_per_round(env) -> None:
    """每轮最多评 ASSESS_PER_ROUND 份，剩下的留到下一轮。

    港股公告改成拉全量之后，第一次监控可能一次收进几百份，全评就是几百次
    模型调用加几百条告警。
    """
    session, item, client = env
    security = item.security
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    for index in range(services.ASSESS_PER_ROUND + 3):
        _document(session, security, f"贵州茅台:关于股份回购进展公告{index}", yesterday, "正文内容")

    services.monitor_security(session, Settings(ark_api_key="k"), item)

    assert len(client.seen) == services.ASSESS_PER_ROUND


def test_non_material_does_not_consume_round_budget(env) -> None:
    """例行文件不评估，也不该占掉本轮的额度。"""
    session, item, client = env
    security = item.security
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    for index in range(6):
        _document(session, security, f"Monthly Return {index} of Equity Issuer", yesterday, "正文")
    for index in range(3):
        _document(session, security, f"贵州茅台:关于股份回购进展公告{index}", yesterday, "正文内容")

    services.monitor_security(session, Settings(ark_api_key="k"), item)

    assert len(client.seen) == 3


def test_newer_announcements_are_assessed_first(env) -> None:
    """额度不够时先评更新的。"""
    session, item, client = env
    security = item.security
    today = date.today().isoformat()
    older = (date.today() - timedelta(days=3)).isoformat()
    for index in range(2):
        _document(session, security, f"贵州茅台:关于股份回购进展公告{index}", today, "正文内容")
    for index in range(4):
        _document(session, security, f"贵州茅台:关于重大合同进展公告{index}", older, "正文内容")

    services.monitor_security(session, Settings(ark_api_key="k"), item)

    assert len(client.seen) == services.ASSESS_PER_ROUND
    assert "贵州茅台:关于股份回购进展公告0" in client.seen
    assert "贵州茅台:关于股份回购进展公告1" in client.seen
    # 同样旧的那 4 份里，最早入库的那份被挤出去
    assert "贵州茅台:关于重大合同进展公告0" not in client.seen


def _previous_report(security_id: int, created_at: datetime) -> Analysis:
    """造一条「上次深研报告」。窗口锚点只看它的创建时间。"""
    report = Analysis(
        security_id=security_id,
        analysis_type="deep_research",
        version=1,
        model="test-model",
        data_as_of="2026-12-01",
        payload_json="{}",
    )
    report.created_at = created_at
    return report


def test_window_starts_at_last_report(env, monkeypatch) -> None:
    """评估窗口的起点是上次报告，不是「最近一天」。

    报告之前的公告本来就是报告的输入材料，不是新事件，再评一遍是浪费模型调用。
    """
    session, item, client = env
    security = item.security
    report = _previous_report(security.id, datetime(2026, 11, 20, 12, 0, tzinfo=UTC))
    monkeypatch.setattr(services, "latest_report", lambda session, sid: (report, None))
    _document(session, security, "贵州茅台:关于股份回购进展公告甲", "2026-12-05", "正文内容")
    _document(session, security, "贵州茅台:关于股份回购进展公告乙", "2026-11-25", "正文内容")

    services.monitor_security(session, Settings(ark_api_key="k"), item)

    assert client.seen == [
        "贵州茅台:关于股份回购进展公告甲",
        "贵州茅台:关于股份回购进展公告乙",
    ], "评估窗口不是从上次报告之后算的"


def test_window_anchor_uses_beijing_date(env, monkeypatch) -> None:
    """锚点按北京日期算，不是 UTC 日期。

    报告时间 2026-12-07 23:30 UTC 就是北京 12-08 上午，锚点必须是 12-08：
    按 UTC 算会退到 12-07，把报告已经覆盖的公告又排进来一遍。
    """
    session, item, client = env
    security = item.security
    report = _previous_report(security.id, datetime(2026, 12, 7, 23, 30, tzinfo=UTC))
    monkeypatch.setattr(services, "latest_report", lambda session, sid: (report, None))
    _document(session, security, "贵州茅台:关于股份回购进展公告甲", "2026-12-08", "正文内容")
    _document(session, security, "贵州茅台:关于股份回购进展公告乙", "2026-12-07", "正文内容")

    services.monitor_security(session, Settings(ark_api_key="k"), item)

    assert client.seen == ["贵州茅台:关于股份回购进展公告甲"], "锚点用了 UTC 日期，北京口径没生效"


def test_window_falls_back_to_added_at_without_report(env) -> None:
    """没有报告的票，从加入自选那天算起。

    加入自选之前的公告没人关心；但加入之后、监控轮次还没跑到的公告不能漏。
    """
    session, item, client = env
    security = item.security
    anchor = item.added_at.replace(tzinfo=UTC).astimezone(ZoneInfo("Asia/Shanghai")).date()
    assert anchor < date.today() - timedelta(days=7), "锚点没有落在旧的 7 天窗口之前，测不出差别"
    inside = (anchor + timedelta(days=5)).isoformat()
    outside = (anchor - timedelta(days=40)).isoformat()
    _document(session, security, "贵州茅台:关于股份回购进展公告甲", inside, "正文内容")
    _document(session, security, "贵州茅台:关于股份回购进展公告乙", outside, "正文内容")

    services.monitor_security(session, Settings(ark_api_key="k"), item)

    assert client.seen == ["贵州茅台:关于股份回购进展公告甲"], "没有报告时锚点没退回加入自选的时间"


def test_monitor_security_uses_research_role_profile(env, tmp_path, monkeypatch) -> None:
    """研究角色单独指定档案与模型时，公告评估要用解析后的配置构造客户端。"""
    from stock_agent import app_settings, connections

    session, item, fake_client = env
    settings = Settings(
        ark_api_key="",
        ark_base_url="https://env.example.com/v1",
        ark_model="env-model",
        connections_file=tmp_path / "connections.json",
        feishu_webhook_url="",
        feishu_signing_secret="",
        feishu_credential_file=tmp_path / "feishu.json",
    )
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
            "name": "研究专用",
            "base_url": "https://research.example.com/v1",
            "model": "research-default",
            "api_key": "research-key",
        },
        settings,
    )
    research_profile_id = created["profiles"][1]["id"]
    app_settings.set_model_roles(
        session,
        {"research": {"profile": research_profile_id, "model": "research-model"}},
        settings,
    )
    app_settings.set_research_effort(session, "low")
    captured: dict = {}

    def fake_constructor(settings_arg, **kwargs):
        captured.update(kwargs)
        return fake_client

    monkeypatch.setattr(services, "ArkResearchClient", fake_constructor)

    services.monitor_security(session, settings, item)

    assert captured["llm"].profile_id == research_profile_id
    assert captured["llm"].base_url == "https://research.example.com/v1"
    assert captured["llm"].api_key == "research-key"
    assert captured["model"] == "research-model"
    assert captured["effort"] == "low"
