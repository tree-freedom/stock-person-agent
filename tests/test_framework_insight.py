"""用户框架迭代 4：应用与回看（对照清单 / 90 天回看 / 复盘差距卡 / 熟悉度指标）的测试。

要点：
- 对照清单只给三态 + 事实，不写买卖建议，只读不升版；
- 90 天回看覆盖四层每条规则：引用边界（criteria:1 不误中 criteria:10）、窗口、
  动作事件、例外与无快照样本；
- 复盘差距卡数字可手工核对、FIFO 持仓天数、空数据措辞；
- 四项指标可复算（分子分母 + window_days），纠正率与 correction_stats(days=90) 一致；
- 缺表 / 查询失败降级不 500；lookback 不进 digest、不升版。
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import framework, framework_insight, web
from stock_agent.criteria import list_criteria, seed_defaults, update_criterion
from stock_agent.database import (
    Analysis,
    AssistantConversation,
    AssistantMessage,
    Base,
    Checkpoint,
    FrameworkEvent,
    FrameworkVersion,
    PreferenceNote,
    Security,
    SentinelEcho,
    Trade,
    TrainingRule,
    ValuationMetric,
    get_db,
    utcnow,
)
from stock_agent.models import Evidence, Metric, ResearchReport, ValuationRegression
from stock_agent.preferences import correction_stats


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


def _seed_security(session) -> Security:
    security = Security(
        market="A", code="600519", symbol="sh600519", name="贵州茅台", industry="白酒"
    )
    session.add(security)
    session.commit()
    session.refresh(security)
    return security


def _report(**overrides) -> ResearchReport:
    payload = {
        "company": "贵州茅台",
        "security_code": "600519",
        "market": "A",
        "industry": "白酒",
        "sector_template": "general",
        "data_as_of": "2026-12-16",
        "one_line_view": "现金流稳",
        "research_priority": "medium",
        "business_model": "白酒",
        "financial_metrics": [
            Metric(
                name="营收",
                current_value="100 亿",
                interpretation="稳",
                evidence=[
                    Evidence(
                        source_type="annual_report",
                        source_title="年报",
                        statement="营收 100 亿",
                    )
                ],
            )
        ],
        "strengths": [],
        "risks": [],
        "governance_and_accounting": [],
        "valuation_view": "合理",
        "target_price_status": "resolved",
        "target_price_low": 1500.0,
        "target_price_high": 1800.0,
        "target_price_basis": "DCF",
        "invalidation_condition": "收入连续两季下滑",
        "valid_until": "2027-06-30",
        "valuation_regression": ValuationRegression(
            mechanism="earnings_growth", path="盈利增长带动", time_window="2 年"
        ),
        "undervaluation_hypotheses": [],
        "value_trap_risks": [],
        "catalysts": [],
        "scenarios": [],
        "verification_checklist": [],
        "missing_information": [],
        "disclaimer": "仅供研究，不构成投资建议",
    }
    payload.update(overrides)
    return ResearchReport.model_validate(payload)


def _seed_analysis(session, security: Security, report: ResearchReport, version: int = 1, **kw):
    analysis = Analysis(
        security_id=security.id,
        analysis_type="deep_research",
        version=version,
        model="test",
        data_as_of=report.data_as_of,
        payload_json=report.model_dump_json(),
        **kw,
    )
    session.add(analysis)
    session.commit()
    session.refresh(analysis)
    return analysis


def _checkpoint(session, security: Security, analysis, **kw) -> Checkpoint:
    row = Checkpoint(
        security_id=security.id,
        analysis_id=analysis.id,
        version=analysis.version,
        kind=kw.pop("kind", "target"),
        text=kw.pop("text", "到价"),
        detail="",
        check_type=kw.pop("check_type", "manual"),
        **kw,
    )
    return row


def test_report_checklist_three_states_is_readonly_and_factual(factory, client):
    with factory() as session:
        seed_defaults(session)
        security = _seed_security(session)
        report = _report()
        analysis = _seed_analysis(session, security, report)
        session.add(
            ValuationMetric(
                market="A",
                code="600519",
                pe_now=12.0,
                pb_now=2.0,
                roe_now=15.0,
                pe_percentile_3y=18.0,
                pb_percentile_3y=45.0,
                roe_trend_3y=1.5,
                as_of="2026-12-16",
            )
        )
        session.add_all(
            [
                _checkpoint(session, security, analysis, kind="target", text="到价"),
                _checkpoint(session, security, analysis, kind="catalyst", text="新品"),
            ]
        )
        session.commit()
        result = framework_insight.report_checklist(session, security, report, analysis)
        security_id = security.id
    assert security_id
    assert result["version"] == 1
    selection = {item["id"]: item for item in result["groups"][0]["items"]}
    assert result["groups"][0]["layer"] == "选股口径"
    assert selection["criteria:1"]["verdict"] == "met"
    assert "18%" in selection["criteria:1"]["fact"]
    assert "30%" in selection["criteria:1"]["fact"]
    assert selection["criteria:2"]["verdict"] == "unmet"
    assert "45%" in selection["criteria:2"]["fact"]
    assert selection["criteria:3"]["verdict"] == "met"
    assert selection["criteria:4"]["verdict"] == "met"
    assert selection["criteria:5"]["verdict"] == "missing"
    assert selection["criteria:10"]["verdict"] == "missing"
    research = {item["id"]: item for item in result["groups"][1]["items"]}
    assert result["groups"][1]["layer"] == "研究标准"
    assert research["research:base"]["verdict"] == "met"
    assert "带证据的条目 1 条" in research["research:base"]["fact"]
    assert research["research:target"]["verdict"] == "met"
    assert "1500.00–1800.00" in research["research:target"]["fact"]
    assert research["research:regression"]["verdict"] == "met"
    assert research["research:checkpoints"]["verdict"] == "met"
    assert "2 条检查点" in research["research:checkpoints"]["fact"]
    assert result["summary"] == {"met": 8, "unmet": 1, "missing": 5}
    # 清单只是读：不写框架版本（只读解析也不 flush）
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(FrameworkVersion)) == 0
    all_text = " ".join(
        item["fact"] for group in result["groups"] for item in group["items"]
    )
    for word in ("买入", "卖出", "加仓", "减仓", "目标价建议"):
        assert word not in all_text


def test_report_checklist_unmet_and_missing_states(factory):
    with factory() as session:
        seed_defaults(session)
        security = _seed_security(session)
        report = _report(
            disclaimer="",
            financial_metrics=[],
            target_price_status="unresolved",
            target_price_low=None,
            target_price_high=None,
            target_price_basis="",
            invalidation_condition="",
            valid_until="",
            valuation_regression=None,
        )
        analysis = _seed_analysis(session, security, report)
        result = framework_insight.report_checklist(session, security, report, analysis)
    research = {item["id"]: item for item in result["groups"][1]["items"]}
    assert research["research:base"]["verdict"] == "unmet"
    assert "缺免责声明" in research["research:base"]["fact"]
    assert research["research:target"]["verdict"] == "unmet"
    assert "缺失效条件" in research["research:target"]["fact"]
    assert research["research:regression"]["verdict"] == "met"
    assert "不适用" in research["research:regression"]["fact"]
    assert research["research:checkpoints"]["verdict"] == "missing"
    assert "还没有抽取检查点" in research["research:checkpoints"]["fact"]
    # 估值数据一行都没有：5 条可判口径全是缺数据
    selection = result["groups"][0]["items"]
    by_id = {item["id"]: item for item in selection}
    for cid in (1, 2, 3, 4, 9):
        assert by_id[f"criteria:{cid}"]["verdict"] == "missing"
        assert "估值数据" in by_id[f"criteria:{cid}"]["fact"]
    assert result["summary"] == {"met": 1, "unmet": 2, "missing": 11}


def test_rule_lookback_citation_boundary_window_actions_and_exceptions(factory):
    now = utcnow()
    today = framework_insight._local_date(now)
    with factory() as session:
        seed_defaults(session)
        criteria = {row.tag_key: row for row in list_criteria(session)}
        pe_pct = criteria["pe_pct_low"]
        liquid = criteria["liquid"]
        assert pe_pct.id == 1 and liquid.id == 10
        note = PreferenceNote(
            market="A", code="600519", name="贵州茅台", reason="seen", text="看不懂的不碰",
            source="candidate", active=True,
        )
        rule = TrainingRule(
            text="只在低估值时动手", target="preference", status="adopted"
        )
        session.add_all([note, rule])
        session.flush()
        conversation = AssistantConversation(title="回看")
        session.add(conversation)
        session.flush()
        session.add_all(
            [
                AssistantMessage(
                    conversation_id=conversation.id,
                    role="assistant",
                    content=(
                        f"依据框架 v1 的 criteria:{pe_pct.id}、criteria:{liquid.id}、"
                        f"training:{rule.id} 与 pref:{note.id}，另 criteria:{pe_pct.id}a 不算。"
                    ),
                    created_at=now - timedelta(days=1),
                ),
                AssistantMessage(
                    conversation_id=conversation.id,
                    role="assistant",
                    content=f"旧引用 criteria:{pe_pct.id}",
                    created_at=now - timedelta(days=120),
                ),
                AssistantMessage(
                    conversation_id=conversation.id,
                    role="user",
                    content=f"criteria:{pe_pct.id}",
                    created_at=now - timedelta(days=1),
                ),
            ]
        )
        session.add_all(
            [
                FrameworkEvent(
                    kind="criterion_change", ref_type="criterion", ref_id=pe_pct.id,
                    title="改口径", framework_version=1,
                    created_at=now - timedelta(days=2),
                ),
                FrameworkEvent(
                    kind="criterion_change", ref_type="criterion", ref_id=pe_pct.id,
                    title="旧改口径", framework_version=1,
                    created_at=now - timedelta(days=120),
                ),
                FrameworkEvent(
                    kind="preference_correction", ref_type="pref_note", ref_id=note.id,
                    title="表态", framework_version=1,
                    created_at=now - timedelta(days=2),
                ),
                FrameworkEvent(
                    kind="candidate_adopt", ref_type="framework_candidate", ref_id=7,
                    title="采纳候选", framework_version=1,
                    detail_json=json.dumps({"note_id": note.id}),
                    created_at=now - timedelta(days=3),
                ),
                FrameworkEvent(
                    kind="rule_adopt", ref_type="training_rule", ref_id=rule.id,
                    title="采纳规则", framework_version=1,
                    created_at=now - timedelta(days=2),
                ),
            ]
        )
        new_day = (today - timedelta(days=3)).isoformat()
        old_day = (today - timedelta(days=120)).isoformat()
        session.add_all(
            [
                Trade(
                    market="A", code="600519", name="贵州茅台", side="buy", trade_date=new_day,
                    shares=100, price=10, account="real",
                    context_json=json.dumps({"pe_percentile": 50, "pb_percentile": 10, "pb": 2}),
                ),
                Trade(
                    market="A", code="600519", name="贵州茅台", side="buy", trade_date=new_day,
                    shares=100, price=10, account="real",
                    context_json=json.dumps({"pe_percentile": 10, "pb_percentile": 10, "pb": 2}),
                ),
                Trade(
                    market="A", code="600519", name="贵州茅台", side="sell", trade_date=new_day,
                    shares=100, price=10, account="real",
                    context_json=json.dumps({"pe_percentile": 80}),
                ),
                Trade(
                    market="A", code="600519", name="贵州茅台", side="buy", trade_date=old_day,
                    shares=100, price=10, account="real",
                    context_json=json.dumps({"pe_percentile": 90}),
                ),
            ]
        )
        session.commit()
        result = framework_insight.rule_lookback(session, now)
    assert result["window_days"] == 90
    items = {item["id"]: item for item in result["items"]}
    assert {item["layer"] for item in result["items"]} == {
        "选股口径", "交易纪律", "研究标准", "边界与沟通"
    }
    pe_item = items[f"criteria:{pe_pct.id}"]
    assert pe_item["cited"] == 1
    assert pe_item["actions"] == 1
    assert pe_item["exceptions"] == 1
    assert pe_item["text"] == "近 90 天：被引用 1 次 · 动作 1 次 · 例外 1 次"
    assert items[f"criteria:{liquid.id}"]["cited"] == 1
    pb_pct = items[f"criteria:{criteria['pb_pct_low'].id}"]
    assert pb_pct["exceptions"] == 0
    assert "例外 0 次" in pb_pct["text"]
    pe_low = items[f"criteria:{criteria['pe_low'].id}"]
    assert pe_low["exceptions"] is None
    assert "无快照样本" in pe_low["text"]
    debt = items[f"criteria:{criteria['debt_low'].id}"]
    assert debt["exceptions"] is None
    assert "无快照样本" not in debt["text"]
    assert debt["text"] == "近 90 天：无记录"
    assert items[f"training:{rule.id}"]["actions"] == 1
    assert items[f"pref:{note.id}"]["actions"] == 2
    assert items[f"training:{rule.id}"]["text"] == "近 90 天：被引用 1 次 · 动作 1 次"
    assert items[f"pref:{note.id}"]["text"] == "近 90 天：被引用 1 次 · 动作 2 次"
    assert items["stats:trades"]["text"] == "近 90 天：实盘 3 · 模拟 0"
    assert items["stats:reasons"]["text"] == "近 90 天：带理由标签 0/3 笔"
    assert items["stats:plan"]["text"] == "近 90 天：无记录"
    assert items["research:base"]["text"] == "近 90 天：无记录"
    assert items["research:checkpoints"]["text"] == "近 90 天：无记录"


def test_insight_json_real_facts_use_real_trades_only(factory):
    now = utcnow()
    today = framework_insight._local_date(now)
    with factory() as session:
        empty = framework_insight.insight_json(session, now)["real"]
        assert empty["trade_count"] == 0
        assert empty["closed_count"] == 0
        assert empty["realized_avg_pct"] is None
        assert empty["realized_win_rate"] is None
        session.add_all(
            [
                Trade(
                    market="A", code="600519", name="贵州茅台", side="buy",
                    trade_date=(today - timedelta(days=20)).isoformat(),
                    shares=100, price=10, account="real",
                ),
                Trade(
                    market="A", code="600519", name="贵州茅台", side="sell",
                    trade_date=(today - timedelta(days=5)).isoformat(),
                    shares=100, price=11, account="real",
                ),
                Trade(
                    market="A", code="000001", name="平安银行", side="buy",
                    trade_date=(today - timedelta(days=10)).isoformat(),
                    shares=50, price=10, account="real",
                ),
                Trade(
                    market="A", code="000002", name="万科A", side="buy",
                    trade_date=(today - timedelta(days=10)).isoformat(),
                    shares=50, price=8, account="sim",
                ),
            ]
        )
        session.commit()
        real = framework_insight.insight_json(session, now)["real"]
    assert real["trade_count"] == 3
    assert real["buy_count"] == 2
    assert real["sell_count"] == 1
    assert real["position_count"] == 1
    assert real["first_trade_date"] == (today - timedelta(days=20)).isoformat()
    assert real["last_trade_date"] == (today - timedelta(days=5)).isoformat()
    assert real["closed_count"] == 1
    assert real["holding_days_median"] == 15.0
    assert real["holding_days_max"] == 15
    assert real["realized_avg_pct"] == 10.0
    assert real["realized_win_rate"] == 100.0


def test_gap_card_counts_fifo_holding_and_empty_wording(factory):
    now = utcnow()
    today = framework_insight._local_date(now)
    with factory() as session:
        seed_defaults(session)
        empty = framework_insight.gap_card(session, now)
        assert empty["said"] == {"criteria": 10, "preference_notes": 0, "training_rules": 0}
        assert empty["done"]["trades"] == 0
        assert any("没有交易记录" in line for line in empty["findings"])
        assert "没有带快照的交易，算不了例外" in empty["findings"]
        session.add_all(
            [
                PreferenceNote(text="看不懂的不碰", active=True),
                PreferenceNote(text="停用的不算", active=False),
                TrainingRule(text="只在低估值时动手", target="preference", status="adopted"),
                TrainingRule(text="待确认不算", target="preference", status="pending"),
            ]
        )
        buy_day = (today - timedelta(days=40)).isoformat()
        sell_day = (today - timedelta(days=10)).isoformat()
        session.add_all(
            [
                Trade(
                    market="A", code="600519", name="贵州茅台", side="buy",
                    trade_date=buy_day, shares=100, price=10, account="real",
                    reason_tag="估值便宜", horizon="1 年", invalidation="逻辑变了",
                ),
                Trade(
                    market="A", code="600519", name="贵州茅台", side="sell",
                    trade_date=sell_day, shares=100, price=12, account="real",
                ),
                Trade(
                    market="A", code="000001", name="平安银行", side="buy",
                    trade_date=(today - timedelta(days=30)).isoformat(),
                    shares=50, price=10, account="sim",
                ),
                Trade(
                    market="A", code="600519", name="贵州茅台", side="dividend",
                    trade_date=(today - timedelta(days=20)).isoformat(), account="real",
                ),
                Trade(
                    market="A", code="600519", name="贵州茅台", side="buy",
                    trade_date=(today - timedelta(days=120)).isoformat(),
                    shares=100, price=5, account="real",
                    context_json=json.dumps({"pe_percentile": 90}),
                ),
            ]
        )
        session.commit()
        gap = framework_insight.gap_card(session, now)
        done = gap["done"]
        assert gap["said"] == {"criteria": 10, "preference_notes": 1, "training_rules": 1}
        assert done["trades"] == 4
        assert done["real"] == 3 and done["sim"] == 1
        assert done["judged"] == 3
        assert done["tagged"] == 1
        assert done["horizon_filled"] == 1
        assert done["invalidation_filled"] == 1
        assert done["horizon_fill_rate"] == 33.3
        assert done["invalidation_fill_rate"] == 33.3
        assert done["by_tag"] == [{"tag": "估值便宜", "count": 1}]
        assert done["closed_count"] == 1
        assert done["median_holding_days"] == 30.0
        assert done["exception_sample"] == 0
        assert done["exceptions"] == 0
        assert "没有带快照的交易，算不了例外" in gap["findings"]
        assert any("可判定交易 3 笔，带理由标签 1 笔" in line for line in gap["findings"])
        assert any("计划持有填写 1/3 笔" in line for line in gap["findings"])
        # 加一笔带快照的加仓：4 项口径检查（pe_pct / pb_pct / pe / pb），2 项不满足
        session.add(
            Trade(
                market="A", code="600519", name="贵州茅台", side="add",
                trade_date=(today - timedelta(days=5)).isoformat(),
                shares=100, price=10, account="real",
                context_json=json.dumps(
                    {"pe_percentile": 50, "pb_percentile": 10, "pe_ttm": 20, "pb": 2}
                ),
            )
        )
        session.commit()
        gap2 = framework_insight.gap_card(session, now)
    assert gap2["done"]["exception_sample"] == 4
    assert gap2["done"]["exceptions"] == 2
    assert any("2 项不满足启用的口径" in line for line in gap2["findings"])
    assert "没有带快照的交易，算不了例外" not in gap2["findings"]


def test_familiarity_metrics_are_recomputable(factory, client):
    now = utcnow()
    today = framework_insight._local_date(now)
    with factory() as session:
        seed_defaults(session)
        security = _seed_security(session)
        report = _report()
        analysis = _seed_analysis(session, security, report)
        checks = []
        for index, status in enumerate(("confirmed", "confirmed", "confirmed", "broken")):
            checks.append(
                _checkpoint(
                    session, security, analysis, kind="target", text=f"判定-{index}",
                    status=status, resolved_at=now - timedelta(days=3),
                )
            )
        checks.append(
            _checkpoint(
                session, security, analysis, kind="target", text="窗口外",
                status="confirmed", resolved_at=now - timedelta(days=120),
            )
        )
        checks.append(
            _checkpoint(
                session, security, analysis, kind="catalyst", text="待验证", status="open",
            )
        )
        session.add_all(checks)
        session.add_all(
            [
                SentinelEcho(
                    scan_date=(today - timedelta(days=i)).isoformat(),
                    market="A", code=f"60000{i}", name=f"卡{i}", kind="pushed",
                )
                for i in range(5)
            ]
        )
        session.add_all(
            [
                PreferenceNote(
                    market="A", code="600001", name="卡0", reason="small", text="",
                    source="candidate", created_at=now - timedelta(days=1),
                ),
                PreferenceNote(
                    market="A", code="600002", name="卡1", reason="small", text="",
                    source="candidate", created_at=now - timedelta(days=2),
                ),
                PreferenceNote(
                    market="A", code="600003", name="卡2", reason="other", text="信号上的话",
                    source="signal", created_at=now - timedelta(days=1),
                ),
            ]
        )
        session.add_all(
            [
                FrameworkEvent(
                    kind="suggestion_dismiss", ref_type="framework_suggestion",
                    title="不要", detail_json=json.dumps({"fingerprint": "criteria:liquid:1"}),
                    framework_version=1, created_at=now - timedelta(days=1),
                ),
                FrameworkEvent(
                    kind="suggestion_dismiss", ref_type="framework_suggestion",
                    title="不要", detail_json=json.dumps({"fingerprint": "criteria:liquid:1"}),
                    framework_version=1, created_at=now - timedelta(days=2),
                ),
                FrameworkEvent(
                    kind="suggestion_dismiss", ref_type="framework_suggestion",
                    title="不要", detail_json=json.dumps({"fingerprint": "criteria:liquid:2"}),
                    framework_version=1, created_at=now - timedelta(days=3),
                ),
                FrameworkEvent(
                    kind="rule_dismiss", ref_type="training_rule", ref_id=5,
                    title="不要", framework_version=1, created_at=now - timedelta(days=2),
                ),
                FrameworkEvent(
                    kind="candidate_adopt", ref_type="framework_candidate", ref_id=9,
                    title="采纳", framework_version=1, created_at=now - timedelta(days=1),
                ),
                FrameworkEvent(
                    kind="suggestion_dismiss", ref_type="framework_suggestion",
                    title="旧不要", detail_json=json.dumps({"fingerprint": "criteria:old:1"}),
                    framework_version=1, created_at=now - timedelta(days=120),
                ),
            ]
        )
        session.commit()
        row1 = framework.ensure_framework(session, commit=True)[0]
        v1 = row1.version
        assert v1 == 1
        criteria = {row.tag_key: row for row in list_criteria(session)}
        update_criterion(session, criteria["liquid"].id, value=1e8)
        row2 = framework.ensure_framework(session, commit=True)[0]
        v2 = row2.version
        assert v2 == 2
        conversation = AssistantConversation(title="引用")
        session.add(conversation)
        session.flush()
        cid1 = criteria["pe_pct_low"].id
        cid10 = criteria["liquid"].id
        session.add_all(
            [
                AssistantMessage(
                    conversation_id=conversation.id, role="assistant",
                    content=f"依据我的框架 v{v1} 的 criteria:{cid1} 与 criteria:{cid10}。",
                    created_at=now - timedelta(days=1),
                ),
                AssistantMessage(
                    conversation_id=conversation.id, role="assistant",
                    content=f"按框架 v{v2} 的 criteria:{cid1} 与 pref:999。",
                    created_at=now - timedelta(days=2),
                ),
                AssistantMessage(
                    conversation_id=conversation.id, role="assistant",
                    content=f"框架 v{v1} 的 criteria:{cid1}",
                    created_at=now - timedelta(days=120),
                ),
                AssistantMessage(
                    conversation_id=conversation.id, role="assistant",
                    content=f"框架 v{v2}\ncriteria:{cid1}。",
                    created_at=now - timedelta(days=3),
                ),
            ]
        )
        session.commit()
        metrics = {
            item["key"]: item for item in framework_insight.familiarity(session, now)
        }
        stats = correction_stats(session, days=90)
    calibration = metrics["calibration"]
    assert calibration["rate"] == 75.0
    assert calibration["numerator"] == 3 and calibration["denominator"] == 4
    assert calibration["detail"] == "成立 3 · 推翻 1"
    correction = metrics["correction"]
    assert correction["numerator"] == stats["corrections"] == 2
    assert correction["denominator"] == stats["cards_shown"] == 5
    assert correction["rate"] == stats["correction_rate"] == 40.0
    assert correction["detail"] == "否掉 2 次 · 展示 5 张"
    repeat = metrics["suggestion_repeat"]
    assert repeat["numerator"] == 1 and repeat["denominator"] == 4
    assert repeat["rate"] == 25.0
    assert repeat["detail"] == "同一建议重复 1 次 · 「不要」4 次"
    citation = metrics["citation_accuracy"]
    assert citation["numerator"] == 3 and citation["denominator"] == 4
    assert citation["rate"] == 75.0
    assert citation["detail"] == "引用 4 次 · 有效 3 次"
    assert all(item["window_days"] == 90 for item in metrics.values())


def test_familiarity_metrics_null_without_samples(factory):
    with factory() as session:
        seed_defaults(session)
        metrics = {
            item["key"]: item for item in framework_insight.familiarity(session)
        }
    assert metrics["calibration"]["rate"] is None
    assert metrics["calibration"]["detail"] == "近 90 天还没有判定的判断点"
    assert metrics["correction"]["rate"] is None
    assert metrics["suggestion_repeat"]["rate"] is None
    assert metrics["suggestion_repeat"]["detail"] == "近 90 天还没有「不要」记录"
    assert metrics["citation_accuracy"]["rate"] is None
    assert metrics["citation_accuracy"]["detail"] == "近 90 天还没有引用"


def test_insight_degrades_when_optional_tables_missing(factory, client):
    with factory() as session:
        seed_defaults(session)
        session.execute(text("DROP TABLE framework_events"))
        session.execute(text("DROP TABLE assistant_messages"))
        session.commit()
    with factory() as session:
        result = framework_insight.insight_json(session)
        lookback = framework_insight.rule_lookback(session)
    metrics = {item["key"]: item for item in result["familiarity"]}
    assert metrics["suggestion_repeat"]["rate"] is None
    assert metrics["suggestion_repeat"]["denominator"] == 0
    assert metrics["citation_accuracy"]["rate"] is None
    assert metrics["citation_accuracy"]["denominator"] == 0
    assert lookback["items"]
    item = next(i for i in lookback["items"] if i["id"].startswith("criteria:"))
    assert item["cited"] == 0 and item["actions"] == 0
    assert client.get("/api/framework/insight").status_code == 200
    assert client.get("/api/framework").status_code == 200


def test_api_framework_lookback_insight_and_security_check(factory, client):
    with factory() as session:
        seed_defaults(session)
        security = _seed_security(session)
        security_id = security.id
    empty_detail = client.get(f"/api/securities/{security_id}").json()
    assert empty_detail["framework_check"] is None
    first = client.get("/api/framework").json()
    assert first["version"] == 1
    assert first["lookback"]["window_days"] == 90
    layer_titles = {
        layer["title"] for layer in first["layers"] if layer["items"]
    }
    assert {item["layer"] for item in first["lookback"]["items"]} == layer_titles
    rule_ids = [item["id"] for layer in first["layers"] for item in layer["items"]]
    assert [item["id"] for item in first["lookback"]["items"]] == rule_ids
    second = client.get("/api/framework").json()
    assert second["version"] == first["version"]
    assert second["digest"] == first["digest"]
    with factory() as session:
        row = session.scalars(
            select(FrameworkVersion).order_by(FrameworkVersion.version.desc())
        ).first()
        assert row is not None
        assert "lookback" not in json.loads(row.payload_json)
    with factory() as session:
        security = session.get(Security, security_id)
        report = _report()
        analysis = _seed_analysis(session, security, report)
        session.add(
            ValuationMetric(
                market="A", code="600519", pe_now=12.0, pb_now=2.0,
                pe_percentile_3y=18.0, pb_percentile_3y=45.0, roe_trend_3y=1.5,
                as_of="2026-12-16",
            )
        )
        session.add(
            _checkpoint(session, security, analysis, kind="target", text="到价")
        )
        session.commit()
    detail = client.get(f"/api/securities/{security_id}").json()
    check = detail["framework_check"]
    assert check["version"] == first["version"]
    assert check["summary"] == {"met": 8, "unmet": 1, "missing": 5}
    titles = {item["title"] for group in check["groups"] for item in group["items"]}
    assert "PE 三年分位低" in titles and "目标价必答项" in titles
    again = client.get(f"/api/securities/{security_id}").json()
    assert again["framework_check"]["version"] == check["version"]
    assert client.get("/api/framework").json()["version"] == first["version"]
    insight = client.get("/api/framework/insight").json()
    assert insight["window_days"] == 90
    assert set(insight["gap"]) == {"window_days", "said", "done", "findings"}
    assert [item["key"] for item in insight["familiarity"]] == [
        "calibration", "correction", "suggestion_repeat", "citation_accuracy",
    ]
    assert all(item["window_days"] == 90 for item in insight["familiarity"])
