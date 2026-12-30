"""MVP 主流程的端到端测试。

一条链路：搜索标的 → 加自选 → 触发研究 → 进度落库 → 研报入库 → 自动挂触发器
→ 手动触发器到价 → 生成事件 → 通知派发；外加公告监控、失败重试、退订这些边界。

三条原则：

1. **全部走 HTTP 接口**，断言的是用户在页面上能看到的字段，不是内部函数返回值。
   换实现只要接口不破，测试就不用改。
2. **模型、行情、公告源全部用假对象**：不联网、不花钱、可重复跑。
3. **断言"用户能感知的结果"**：报告出现在自选列表、告警出现在页面上、
   通知从待发送变成已发送。只测字段名不测业务效果是没有意义的。
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from stock_agent import progress as progress_module
from stock_agent import services, triggers, web
from stock_agent.config import Settings
from stock_agent.criteria import seed_defaults
from stock_agent.database import (
    Base,
    Document,
    JobRun,
    Security,
    SecurityUniverse,
    Session,
    get_db,
)
from stock_agent.models import (
    ChangeAssessment,
    Evidence,
    MarketSnapshot,
    ResearchReport,
    SecurityCandidate,
)

DOC_TITLE = "贵州茅台 2025 年年度报告"
DOC_URL = "https://static.example.test/600519-2025.pdf"

# cron/调度器在测试里不启动，但接口层的 settings 仍要有值（ark_model 会写进 analysis）
BASE_SETTINGS = {
    "ark_api_key": "test-key",
    "ark_model": "test-model",
    "feishu_webhook_url": "",
    "multi_role_enabled": False,
    "enable_scheduler": False,
    "app_base_url": "http://testserver",
}


@dataclass
class Flow:
    """一次测试里的应用副本：独立库 + 独立设置 + 可编程的假外部世界。"""

    client: TestClient
    factory: sessionmaker
    settings: Settings
    # 下一次 collect_documents 要落库的材料；调用后清空
    pending_docs: list[dict] = field(default_factory=list)
    # symbol -> 现价；触发器与研报自动挂价都用它
    quotes: dict[str, float] = field(default_factory=dict)
    # 接下来几次调用模型会失败（测失败与重试）
    model_failures: int = 0
    # 最近一次深研时，模型实际收到的既有判断（测沉淀有没有被用上）
    prior_claims_seen: list[dict] = field(default_factory=list)
    # 最近一次深研时，模型实际收到的我的交易画像（测画像有没有被用上）
    trader_profile_seen: dict | None = None
    # 最近一次深研时，模型实际收到的最近事件与我的框架规则
    recent_events_seen: list[dict] = field(default_factory=list)
    my_rules_seen: dict | None = None
    # 指定下一次假研报吐出的行业值（测研究回写，不影响默认流程）
    report_industry: str | None = None

    def seed_universe(self, **overrides) -> SecurityUniverse:
        row = SecurityUniverse(
            **{
                "market": "A",
                "code": "600519",
                "symbol": "sh600519",
                "name": "贵州茅台",
                "pinyin": "gzmt",
                "industry": "白酒",
                "is_active": True,
                **overrides,
            }
        )
        with self.factory() as session:
            session.add(row)
            session.commit()
            session.refresh(row)
            session.expunge(row)
        return row

    def add_watchlist(self, universe_id: int) -> dict:
        response = self.client.post("/api/watchlist", json={"universe_id": universe_id})
        assert response.status_code == 200, response.text
        return response.json()


def _report(candidate: SecurityCandidate, *, target_low: float | None = 1200.0) -> ResearchReport:
    evidence = Evidence(
        source_type="annual_report",
        source_title=DOC_TITLE,
        source_url=DOC_URL,
        page=12,
        statement="营业收入与现金流来自年报第 12 页。",
    )
    resolved = target_low is not None
    return ResearchReport.model_validate(
        {
            "company": candidate.name,
            "security_code": candidate.code,
            "market": candidate.market,
            "industry": candidate.industry,
            "sector_template": candidate.sector_template,
            "data_as_of": "2025-12-31",
            "one_line_view": "护城河稳固，但当前价格只提供有限安全边际。",
            "research_priority": "high",
            "business_model": "生产并销售高端白酒，靠品牌与渠道获取溢价。",
            "financial_metrics": [
                {
                    "name": "营业收入",
                    "current_value": "1,700 亿元",
                    "prior_value": "1,500 亿元",
                    "trend": "improving",
                    "interpretation": "收入仍在增长，但增速放缓。",
                    "evidence": [evidence.model_dump()],
                }
            ],
            "strengths": [
                {
                    "title": "品牌壁垒",
                    "analysis": "高端白酒价格带稳固。",
                    "confidence": "high",
                    "evidence": [evidence.model_dump()],
                }
            ],
            "risks": [
                {
                    "title": "需求波动",
                    "analysis": "宴席与商务需求对宏观敏感。",
                    "confidence": "medium",
                    "evidence": [evidence.model_dump()],
                }
            ],
            "governance_and_accounting": [],
            "valuation_view": "按 20–25 倍 PE 估算，合理区间 1200–1400 元。",
            "target_price_status": "resolved" if resolved else "unresolved",
            "target_price_low": target_low,
            "target_price_high": 1400.0 if resolved else None,
            "target_price_basis": "2026E EPS × 20–25x PE",
            "invalidation_condition": "收入连续两个季度负增长",
            "valid_until": "2026-12-31",
            "undervaluation_hypotheses": [],
            "value_trap_risks": [],
            "catalysts": [
                {
                    "title": "提价",
                    "category": "价格",
                    "time_window": "2026 年内",
                    "impact_path": "出厂价上调直接增厚利润",
                    "priced_in": "partial",
                    "confirmation_signals": ["出厂价公告"],
                    "invalidation_conditions": ["需求下滑导致动销放缓"],
                    "confidence": "medium",
                    "evidence": [evidence.model_dump()],
                }
            ],
            "scenarios": [
                {
                    "name": "bull",
                    "thesis": "提价落地",
                    "assumptions": ["需求稳定"],
                    "signposts": ["批价上行"],
                },
                {
                    "name": "base",
                    "thesis": "稳增长",
                    "assumptions": ["销量持平"],
                    "signposts": ["收入个位数增长"],
                },
                {
                    "name": "bear",
                    "thesis": "需求走弱",
                    "assumptions": ["宴席场景收缩"],
                    "signposts": ["批价下行"],
                },
            ],
            "verification_checklist": ["核对下一期合同负债"],
            "missing_information": [],
            "disclaimer": "仅供研究，不构成投资建议。",
        }
    )


class FakeModelClient:
    """替掉 ArkResearchClient：写研报与公告评估都返回结构完整的假结果。"""

    def __init__(
        self,
        flow: Flow,
        settings: Settings,
        event_sink=None,
        on_token=None,
        model=None,
        effort="",
        llm=None,
    ) -> None:
        self.flow = flow
        self.settings = settings
        self.model = model or settings.ark_model
        self.effort = effort
        self.on_token = on_token

    def deep_research(
        self,
        candidate: SecurityCandidate,
        context: str,
        market: MarketSnapshot,
        previous: ResearchReport | None = None,
        fundamentals: dict | None = None,
        prior_claims: list | None = None,
        trader_profile: dict | None = None,
        recent_events: list | None = None,
        my_rules: dict | None = None,
    ) -> ResearchReport:
        assert context, "研究上下文不能为空：材料没进到模型这一步"
        self.flow.prior_claims_seen = list(prior_claims or [])
        self.flow.trader_profile_seen = trader_profile
        self.flow.recent_events_seen = list(recent_events or [])
        self.flow.my_rules_seen = my_rules
        if self.flow.model_failures:
            self.flow.model_failures -= 1
            raise RuntimeError("模型接口 500")
        report = _report(candidate)
        if self.flow.report_industry is not None:
            report.industry = self.flow.report_industry
        return report

    def assess_change(
        self,
        candidate: SecurityCandidate,
        title: str,
        url: str,
        text: str,
        previous: ResearchReport | None = None,
    ) -> ChangeAssessment:
        return ChangeAssessment(
            materiality="critical",
            event_summary=f"{candidate.name} 发布新公告",
            facts=["公告披露了新增产能"],
            thesis_effect="strengthens",
            thesis_effect_reason="产能扩张支撑中期收入",
            catalyst_updates=[],
            verification_items=["核对投产时间表"],
            evidence=[
                Evidence(
                    source_type="announcement",
                    source_title=title,
                    source_url=url,
                    statement="公告正文",
                )
            ],
        )


class FakeNotifier:
    configured = True

    def __init__(self, settings: Settings | None = None) -> None:
        pass

    def send(self, title: str, body: str, url: str = "") -> bool:
        return True


@pytest.fixture()
def flow(tmp_path, monkeypatch) -> Flow:
    engine = create_engine(
        f"sqlite:///{tmp_path / 'mvp.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    settings = Settings(
        **BASE_SETTINGS,
        database_url=f"sqlite:///{tmp_path / 'mvp.db'}",
        document_dir=tmp_path / "documents",
    )
    settings.ensure_directories()

    # 后台任务自己开会话（不走请求依赖），所以每个模块的 SessionLocal 都要指到测试库
    for module in (services, triggers, progress_module):
        monkeypatch.setattr(module, "SessionLocal", factory)
    monkeypatch.setattr(web, "settings", settings)

    current = Flow(client=TestClient(web.app), factory=factory, settings=settings)

    def fake_collect(session, settings, security, since, on_progress=None):
        created: list[Document] = []
        total = len(current.pending_docs)
        for index, spec in enumerate(current.pending_docs, start=1):
            if on_progress is not None:
                on_progress(index, total, spec["title"])
            # 与真实实现一致：同一 URL 只入库一次（source_url 上有唯一约束）
            if session.scalar(
                select(Document).where(Document.source_url == spec["source_url"])
            ) is not None:
                continue
            document = Document(security_id=security.id, **spec)
            session.add(document)
            created.append(document)
        current.pending_docs.clear()
        session.commit()
        for document in created:
            session.refresh(document)
        return created, []

    def fake_market(candidate: SecurityCandidate) -> MarketSnapshot:
        return MarketSnapshot(
            symbol=candidate.symbol,
            name=candidate.name,
            currency="CNY" if candidate.market == "A" else "HKD",
            as_of="2025-12-31",
            last_price=1500.0,
            market_cap=1.9e12,
            pe_ttm=22.0,
            pb=8.0,
            raw={},
        )

    def fake_quote(candidate: SecurityCandidate):
        price = current.quotes.get(candidate.symbol, 1500.0)
        return price, "2025-12-31"

    monkeypatch.setattr(services, "collect_documents", fake_collect)
    monkeypatch.setattr(services, "fetch_market_snapshot", fake_market)
    # 结构化财报走的是真实的东财接口：不替换掉，每条研究测试都要等它把连接超时等完
    # （实测一条 21 秒，光这一项就占全量的三分之一）。这里给个空返回，
    # 财报本身的行为在 tests/test_fundamentals.py 里单独验，不在这条链路里验。
    monkeypatch.setattr(services, "fetch_financials", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        services,
        "ArkResearchClient",
        lambda s, event_sink=None, on_token=None, model=None, effort="", llm=None: FakeModelClient(
            current, s, event_sink, on_token, model, effort, llm
        ),
    )
    monkeypatch.setattr(triggers, "fetch_quote", fake_quote)

    def override_db():
        session: Session = factory()
        try:
            yield session
        finally:
            session.close()

    web.app.dependency_overrides[get_db] = override_db
    try:
        yield current
    finally:
        web.app.dependency_overrides.pop(get_db, None)


def _annual_report_spec() -> dict:
    return {
        "doc_type": "annual_report",
        "title": DOC_TITLE,
        "published_at": "2025-12-31",
        "source_name": "测试公告源",
        "source_url": DOC_URL,
        "text_content": "营业收入 1700 亿元，同比增长 3%。合同负债 120 亿元。",
    }


def _run_research(flow: Flow, security_id: int) -> dict:
    flow.pending_docs = [_annual_report_spec()]
    response = flow.client.post(f"/api/securities/{security_id}/research")
    assert response.status_code == 200, response.text
    return flow.client.get(f"/api/securities/{security_id}/research/status").json()


# --------------------------------------------------------------------------- #
# 进入主流程：能不能把一只票加进来
# --------------------------------------------------------------------------- #


def test_search_then_add_to_watchlist_shows_up_on_dashboard(flow: Flow) -> None:
    flow.seed_universe()

    search = flow.client.get("/api/securities/search", params={"q": "茅台"}).json()
    assert search["ready"] is True
    assert search["items"][0]["name"] == "贵州茅台"
    assert search["items"][0]["code"] == "600519"

    item = flow.add_watchlist(search["items"][0]["id"])
    assert item["security"]["symbol"] == "sh600519"
    assert item["report"] is None  # 还没研究过

    dashboard = flow.client.get("/api/dashboard").json()
    assert dashboard["metrics"]["watchlist_count"] == 1
    assert dashboard["metrics"]["pending_research_count"] == 1
    assert dashboard["watchlist"][0]["security"]["code"] == "600519"


def test_add_watchlist_rejects_unknown_or_blank_query(flow: Flow) -> None:
    flow.seed_universe()

    unknown = flow.client.post("/api/watchlist", json={"query": "不存在的公司"})
    assert unknown.status_code == 422
    assert "没有找到" in unknown.json()["detail"]

    blank = flow.client.post("/api/watchlist", json={"query": "   "})
    assert blank.status_code == 422


# --------------------------------------------------------------------------- #
# 核心链路：研究 → 报告 → 自动触发器
# --------------------------------------------------------------------------- #


def test_research_produces_report_and_auto_trigger(flow: Flow) -> None:
    security_id = flow.add_watchlist(flow.seed_universe().id)["security"]["id"]

    status = _run_research(flow, security_id)
    assert status["status"] == "success"
    assert status["running"] is False
    assert status["step"] == status["total"] == 6

    detail = flow.client.get(f"/api/securities/{security_id}").json()
    report = detail["report"]
    assert report["one_line_view"].startswith("护城河稳固")
    assert report["target_price_status"] == "resolved"
    assert detail["analysis"]["version"] == 1
    assert [doc["title"] for doc in detail["documents"]] == [DOC_TITLE]
    assert detail["documents"][0]["parsed"] is True

    dashboard = flow.client.get("/api/dashboard").json()
    assert dashboard["metrics"]["report_count"] == 1
    assert dashboard["metrics"]["pending_research_count"] == 0
    assert dashboard["watchlist"][0]["report"]["research_priority"] == "high"

    # 研报给出目标价就必须自动挂一条，否则"方法论"到"能收到提醒"之间是断的
    trigger_list = flow.client.get("/api/triggers").json()["triggers"]
    auto = next(t for t in trigger_list if t["source"] == "report:auto")
    assert auto["target_price"] == 1200.0
    assert auto["status"] == "active"
    assert "1200" in auto["note"]


def test_research_failure_is_visible_and_retry_succeeds(flow: Flow) -> None:
    security_id = flow.add_watchlist(flow.seed_universe().id)["security"]["id"]
    flow.model_failures = 1

    status = _run_research(flow, security_id)
    assert status["status"] == "failed"
    assert status["running"] is False
    assert "模型接口 500" in status["detail"]

    # 失败不能留下半份报告，也不能把股票锁死
    detail = flow.client.get(f"/api/securities/{security_id}").json()
    assert detail["report"] is None

    retry = _run_research(flow, security_id)
    assert retry["status"] == "success"
    assert flow.client.get(f"/api/securities/{security_id}").json()["report"] is not None


def test_research_is_rejected_while_another_run_is_active(flow: Flow) -> None:
    security_id = flow.add_watchlist(flow.seed_universe().id)["security"]["id"]
    progress_module.ResearchProgress(security_id).start()

    response = flow.client.post(f"/api/securities/{security_id}/research")
    assert response.status_code == 409
    assert "正在进行" in response.json()["detail"]


# --------------------------------------------------------------------------- #
# 触发器 → 事件 → 通知
# --------------------------------------------------------------------------- #


def test_price_trigger_fires_event_and_is_sent_after_webhook_configured(
    flow: Flow, monkeypatch
) -> None:
    security_id = flow.add_watchlist(flow.seed_universe().id)["security"]["id"]
    flow.quotes["sh600519"] = 1490.0

    created = flow.client.post(
        "/api/triggers",
        json={
            "security_id": security_id,
            "direction": "at_or_below",
            "target_price": 1500.0,
            "note": "研报目标价下沿",
        },
    )
    assert created.status_code == 200
    assert created.json()["base_price"] == 1490.0

    assert flow.client.post("/api/trigger-poll").status_code == 200

    triggers_payload = flow.client.get("/api/triggers").json()
    assert triggers_payload["triggers"][0]["status"] == "triggered"
    assert len(triggers_payload["events"]) == 1
    event = triggers_payload["events"][0]
    assert event["sent"] is False
    assert "1490.00" in event["body"]
    assert flow.client.get("/api/dashboard").json()["metrics"]["pending_notification_count"] == 1

    # 没配 webhook：事件只能等着，不能假装发过了
    assert flow.client.post("/api/notify-dispatch").status_code == 200
    assert flow.client.get("/api/triggers").json()["events"][0]["sent"] is False

    # 配好 webhook：同一批事件必须被消费掉
    monkeypatch.setattr(triggers, "build_notifier", FakeNotifier)
    assert flow.client.post("/api/notify-dispatch").status_code == 200
    assert flow.client.get("/api/triggers").json()["events"][0]["sent"] is True
    assert flow.client.get("/api/dashboard").json()["metrics"]["pending_notification_count"] == 0


def test_paused_trigger_never_fires_and_can_be_deleted(flow: Flow) -> None:
    security_id = flow.add_watchlist(flow.seed_universe().id)["security"]["id"]
    flow.quotes["sh600519"] = 1400.0

    trigger = flow.client.post(
        "/api/triggers",
        json={"security_id": security_id, "direction": "at_or_below", "target_price": 1500.0},
    ).json()
    paused = flow.client.patch(f"/api/triggers/{trigger['id']}", json={"status": "paused"})
    assert paused.status_code == 200 and paused.json()["status"] == "paused"

    flow.client.post("/api/trigger-poll")
    assert flow.client.get("/api/triggers").json()["events"] == []

    assert flow.client.delete(f"/api/triggers/{trigger['id']}").status_code == 200
    assert flow.client.get("/api/triggers").json()["triggers"] == []


def test_trigger_list_refreshes_current_price_and_distance(flow: Flow) -> None:
    """提醒行的现价 / 距离要随最新行情刷新，不能一直停在建提醒时的价格。"""
    security_id = flow.add_watchlist(flow.seed_universe().id)["security"]["id"]
    flow.quotes["sh600519"] = 1500.0
    created = flow.client.post(
        "/api/triggers",
        json={"security_id": security_id, "direction": "at_or_below", "target_price": 1200.0},
    ).json()
    assert created["base_price"] == 1500.0
    assert created["current_price"] == 1500.0

    # 行情变了：基准价留在建提醒时，列表按最新价现算现价与距离
    flow.quotes["sh600519"] = 1350.0
    assert flow.client.post("/api/trigger-poll").status_code == 200
    listed = flow.client.get("/api/triggers").json()["triggers"][0]
    expected_distance = round((1200.0 / 1350.0 - 1) * 100, 2)
    assert listed["base_price"] == 1500.0
    assert listed["current_price"] == 1350.0
    assert listed["distance_pct"] == expected_distance

    board = flow.client.get("/api/dashboard").json()["triggers"][0]
    assert board["current_price"] == 1350.0
    assert board["distance_pct"] == expected_distance


def test_trigger_list_falls_back_to_base_price_when_quote_fails(
    flow: Flow, monkeypatch
) -> None:
    security_id = flow.add_watchlist(flow.seed_universe().id)["security"]["id"]
    flow.quotes["sh600519"] = 1500.0
    created = flow.client.post(
        "/api/triggers",
        json={"security_id": security_id, "direction": "at_or_below", "target_price": 1200.0},
    ).json()

    def broken(_candidate: SecurityCandidate):
        raise RuntimeError("行情源不可用")

    monkeypatch.setattr(triggers, "fetch_quote", broken)
    listed = flow.client.get("/api/triggers").json()["triggers"][0]
    assert listed["current_price"] == 1500.0
    assert listed["distance_pct"] == created["distance_pct"]


# --------------------------------------------------------------------------- #
# 公告监控 → 告警
# --------------------------------------------------------------------------- #


def test_monitor_turns_material_filing_into_alert(flow: Flow) -> None:
    security_id = flow.add_watchlist(flow.seed_universe().id)["security"]["id"]
    flow.pending_docs = [
        {
            "doc_type": "announcement",
            "title": "关于签订重大合同的公告",
            "published_at": "2025-12-30",
            "source_name": "测试公告源",
            "source_url": "https://static.example.test/600519-capacity.pdf",
            "text_content": "公司签订 50 亿元重大合同，预计 2027 年交付。",
        }
    ]

    assert flow.client.post("/api/monitor").status_code == 200

    dashboard = flow.client.get("/api/dashboard").json()
    assert dashboard["metrics"]["critical_alert_count"] == 1
    alert = dashboard["alerts"][0]
    assert alert["level"] == "critical"
    assert "重大合同" in alert["title"]
    assert "产能扩张" in alert["body"]
    assert alert["source_url"] == "https://static.example.test/600519-capacity.pdf"

    detail = flow.client.get(f"/api/securities/{security_id}").json()
    assert len(detail["changes"]) == 1
    assert detail["changes"][0]["payload"]["thesis_effect"] == "strengthens"


# --------------------------------------------------------------------------- #
# 退订与接口契约
# --------------------------------------------------------------------------- #


def test_removing_from_watchlist_keeps_research_history(flow: Flow) -> None:
    security_id = flow.add_watchlist(flow.seed_universe().id)["security"]["id"]
    _run_research(flow, security_id)

    assert flow.client.delete(f"/api/watchlist/{security_id}").status_code == 200
    dashboard = flow.client.get("/api/dashboard").json()
    assert dashboard["metrics"]["watchlist_count"] == 0
    # 报告是资产，不因为退订就消失
    assert dashboard["metrics"]["report_count"] == 1
    assert flow.client.get(f"/api/securities/{security_id}").json()["report"] is not None


def test_dashboard_and_status_payload_keep_frontend_contract(flow: Flow) -> None:
    """页面直接读这些字段名；改名等于白屏，所以在这里钉死。"""
    security_id = flow.add_watchlist(flow.seed_universe().id)["security"]["id"]
    _run_research(flow, security_id)

    dashboard = flow.client.get("/api/dashboard").json()
    assert set(dashboard) >= {
        "status",
        "metrics",
        "watchlist",
        "alerts",
        "jobs",
        "triggers",
        "trigger_events",
    }
    assert set(dashboard["metrics"]) >= {
        "watchlist_count",
        "report_count",
        "critical_alert_count",
        "pending_research_count",
        "active_trigger_count",
        "trigger_event_count",
        "pending_notification_count",
        "candidate_count",
    }
    item = dashboard["watchlist"][0]
    assert set(item) >= {"id", "security", "thesis_note", "added_at", "last_checked_at", "report"}
    assert set(item["security"]) >= {"id", "market", "code", "symbol", "name", "industry"}

    status = flow.client.get(f"/api/securities/{security_id}/research/status").json()
    assert set(status) >= {
        "status",
        "running",
        "step",
        "total",
        "stage",
        "detail",
        "steps",
        "started_at",
        "updated_at",
        "elapsed_seconds",
        "stalled",
    }
    assert status["steps"] == progress_module.STAGE_LABELS


def test_health_endpoints_answer_for_probes(flow: Flow) -> None:
    body = flow.client.get("/api/health").json()
    assert body["status"] == "ok"
    assert body["ark_configured"] is True
    assert body["feishu_configured"] is False
    assert body["scheduler"] is False

    plain = flow.client.get("/healthz")
    assert plain.status_code == 200
    assert plain.text.startswith("ok")


def test_unsubscribing_pauses_active_triggers(flow: Flow) -> None:
    """退订等于"不再跟踪"，价格提醒必须跟着停，否则用户还在收已删标的的推送。"""
    security_id = flow.add_watchlist(flow.seed_universe().id)["security"]["id"]
    flow.quotes["sh600519"] = 1400.0
    flow.client.post(
        "/api/triggers",
        json={"security_id": security_id, "direction": "at_or_below", "target_price": 1500.0},
    )

    assert flow.client.delete(f"/api/watchlist/{security_id}").status_code == 200

    triggers_payload = flow.client.get("/api/triggers").json()
    assert triggers_payload["triggers"][0]["status"] == "paused"

    flow.client.post("/api/trigger-poll")
    assert flow.client.get("/api/triggers").json()["events"] == []


def test_hk_research_failure_has_readable_reason(flow: Flow, monkeypatch) -> None:
    """港股公告源断掉时，用户要看到"哪个源不可用"，而不是一条永远在转的进度。"""
    hk = flow.seed_universe(
        market="HK", code="00001", symbol="hk00001", name="长和", pinyin="ch", industry="综合"
    )
    security_id = flow.add_watchlist(hk.id)["security"]["id"]

    def broken_collect(*args, **kwargs):
        raise ValueError("HKEXnews 股票检索接口返回空内容（接口已变更或被限流）")

    monkeypatch.setattr(services, "collect_documents", broken_collect)

    status = _run_research(flow, security_id)
    assert status["status"] == "failed"
    assert status["running"] is False
    assert "HKEXnews" in status["detail"]


def test_user_cancel_is_not_reported_as_failure(flow: Flow, monkeypatch) -> None:
    """用户主动暂停不是故障：进度落 cancelled、job 也落 cancelled，页面能直接重开。"""
    universe = flow.seed_universe()
    security_id = flow.add_watchlist(universe.id)["security"]["id"]

    def cancelled(*args, **kwargs):
        raise progress_module.ResearchCancelled("已暂停：用户手动停止")

    monkeypatch.setattr(services, "run_deep_research", cancelled)

    response = flow.client.post(f"/api/securities/{security_id}/research")
    assert response.status_code == 200

    status = flow.client.get(f"/api/securities/{security_id}/research/status").json()
    assert status["status"] == "cancelled"
    assert status["running"] is False
    assert "暂停" in status["detail"]

    with flow.factory() as session:
        run = session.scalar(
            select(JobRun).where(JobRun.job_name == f"deep_research:{security_id}")
        )
        assert run is not None and run.status == "cancelled"


def test_research_backfill_does_not_write_reit_industry(flow: Flow) -> None:
    """研究回写只补普通行业；模型吐出 REIT 类行业不能把标的写成 REIT。"""
    universe = flow.seed_universe(industry="未知")
    security_id = flow.add_watchlist(universe.id)["security"]["id"]
    flow.report_industry = "REITs"
    assert _run_research(flow, security_id)["status"] == "success"
    with flow.factory() as session:
        security = session.get(Security, security_id)
        assert security is not None and security.industry == "未知"

    # 普通行业照常回写，研究回写本身没有被整体关掉
    normal = flow.seed_universe(
        code="600520", symbol="sh600520", name="测试公司", industry="未知"
    )
    normal_id = flow.add_watchlist(normal.id)["security"]["id"]
    flow.report_industry = "专用设备"
    flow.pending_docs = [
        {
            **_annual_report_spec(),
            "source_url": "https://static.example.test/600520-2025.pdf",
        }
    ]
    response = flow.client.post(f"/api/securities/{normal_id}/research")
    assert response.status_code == 200, response.text
    status = flow.client.get(f"/api/securities/{normal_id}/research/status").json()
    assert status["status"] == "success"
    with flow.factory() as session:
        security = session.get(Security, normal_id)
        assert security is not None and security.industry == "专用设备"


def test_research_creates_trackable_checkpoints(flow: Flow) -> None:
    """研报写完必须留下能被跟踪的判断，否则它只是一份文档。"""
    security_id = flow.add_watchlist(flow.seed_universe().id)["security"]["id"]
    assert _run_research(flow, security_id)["status"] == "success"

    thesis = flow.client.get(f"/api/securities/{security_id}/thesis").json()
    assert thesis["version"] == 1
    kinds = {row["kind"] for row in thesis["checkpoints"]}
    assert {"target", "invalidation", "catalyst"} <= kinds
    assert all(row["status"] == "open" for row in thesis["checkpoints"])
    assert thesis["summary"]["open"] == len(thesis["checkpoints"])
    # 看板同一份数据要能读到，否则列表页显示不出"几项待验证"
    dashboard = flow.client.get("/api/dashboard").json()
    row = next(item for item in dashboard["watchlist"] if item["security"]["id"] == security_id)
    assert row["thesis"]["open"] == thesis["summary"]["open"]


def test_research_carries_my_trading_profile(flow: Flow) -> None:
    """我记过什么，研究时必须知道：画像要真的送到模型手里。

    没有交易记录时不带画像（空画像只是噪声）。
    """
    security_id = flow.add_watchlist(flow.seed_universe().id)["security"]["id"]
    assert _run_research(flow, security_id)["status"] == "success"
    assert flow.trader_profile_seen is None

    flow.client.post(
        "/api/trades",
        json={
            "market": "A",
            "code": "600519",
            "side": "buy",
            "trade_date": "2026-03-02",
            "price": 10.0,
            "shares": 1000,
            "reason": "估值分位低",
        },
    )
    assert _run_research(flow, security_id)["status"] == "success"
    profile = flow.trader_profile_seen
    assert profile is not None
    assert profile["features"]["trade_count"] == 1
    # 用户拍板方案 C：原始流水全给模型
    assert profile["trades"][0]["code"] == "600519"


def test_research_carries_my_rules_from_shared_context(flow: Flow) -> None:
    """研报带上的「我的规则」与助理同源；没有规则时不塞空块。"""
    security_id = flow.add_watchlist(flow.seed_universe().id)["security"]["id"]
    assert _run_research(flow, security_id)["status"] == "success"
    assert flow.my_rules_seen is None

    with flow.factory() as session:
        seed_defaults(session)
    assert _run_research(flow, security_id)["status"] == "success"
    rules = flow.my_rules_seen
    assert rules is not None
    assert rules["criteria"]
    assert all(item["id"].startswith("criteria:") for item in rules["criteria"])
    assert all(set(item) == {"id", "label", "detail"} for item in rules["criteria"])
    assert rules["preferences"] == []
    assert rules["training_rules"] == []


def test_research_settles_claims_and_next_run_reviews_them(flow: Flow) -> None:
    """研报写完要留下长期判断，下一次深研必须先把它带去复核。

    这是整套系统的核心闭环：沉淀不是存档，是下一轮研究的输入。
    """
    security_id = flow.add_watchlist(flow.seed_universe().id)["security"]["id"]
    assert _run_research(flow, security_id)["status"] == "success"

    claims = flow.client.get("/api/claims").json()["items"]
    thesis_claim = next(row for row in claims if row["kind"] == "thesis")
    assert thesis_claim["statement"]
    assert thesis_claim["version"] == 1

    # 第二次深研：模型必须收到上一轮沉淀下来的判断
    assert _run_research(flow, security_id)["status"] == "success"
    assert flow.prior_claims_seen
    assert any(
        item["statement"] == thesis_claim["statement"]
        for item in flow.prior_claims_seen
    )

    # 判断跨版本活着：再跑一次不会多出一条主张
    again = flow.client.get("/api/claims").json()["items"]
    assert len([row for row in again if row["kind"] == "thesis"]) == 1

    # 人能直接改判断：改完记成"我改过"，旧版本留在历史里
    response = flow.client.patch(
        f"/api/claims/{thesis_claim['id']}",
        json={"status": "validating", "statement": "我只信批价，不信产能"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["origin"] == "human"
    assert body["version"] == 2
    assert body["history"]


def test_checkpoint_resolution_shows_up_in_review(flow: Flow) -> None:
    """勾掉一条判断，个股页的判断摘要就要能看到命中率。"""
    security_id = flow.add_watchlist(flow.seed_universe().id)["security"]["id"]
    assert _run_research(flow, security_id)["status"] == "success"
    checkpoints = flow.client.get(f"/api/securities/{security_id}/thesis").json()["checkpoints"]
    target = next(row for row in checkpoints if row["kind"] == "target")

    updated = flow.client.patch(
        f"/api/checkpoints/{target['id']}",
        json={"status": "confirmed", "note": "到价"},
    ).json()
    assert updated["status"] == "confirmed"

    summary = flow.client.get(f"/api/securities/{security_id}/thesis").json()["summary"]
    assert summary["hit_rate"] == 100
