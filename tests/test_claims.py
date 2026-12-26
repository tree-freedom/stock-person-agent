"""判断沉淀的测试。

这套东西的价值只有一条：沉淀出来的判断要能被再次用上。所以测试重点不是文案，
而是三件事——同一身份只留一条（幂等）、内容变了要能看出变了什么（版本+历史）、
下一次深研真的带得上既有判断（上下文装配）。
"""

from __future__ import annotations

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent.claims import (
    CATALYST,
    HUMAN,
    THESIS,
    VOID,
    WATCH,
    backfill_claims,
    build_claims,
    claim_evidence,
    claim_json,
    extract_claims,
    list_claims,
    prior_claims,
    sync_sector_claims,
    update_claim,
)
from stock_agent.database import (
    Analysis,
    Base,
    Checkpoint,
    Claim,
    Evidence,
    IndustryPlan,
    Security,
    SecurityIndustry,
)
from stock_agent.models import (
    Catalyst,
    ResearchPoint,
    ResearchReport,
    Scenario,
    ValuationRegression,
)


def _factory() -> sessionmaker:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _catalyst(title: str) -> Catalyst:
    return Catalyst(
        title=title,
        category="需求",
        time_window="未来 1-2 个季度",
        impact_path="渠道补库带动批价回升",
        priced_in="partial",
        confirmation_signals=["批价回到 2700 以上"],
        invalidation_conditions=["批价跌破 2400"],
        confidence="medium",
    )


def _report(**overrides) -> ResearchReport:
    payload = {
        "company": "贵州茅台",
        "security_code": "600519",
        "market": "A",
        "industry": "白酒",
        "sector_template": "consumer",
        "data_as_of": "2026-06-30",
        "one_line_view": "品牌护城河稳固，但需求侧承压，等待批价企稳",
        "research_priority": "medium",
        "business_model": "高端白酒生产与销售",
        "financial_metrics": [],
        "strengths": [],
        "risks": [],
        "governance_and_accounting": [],
        "valuation_view": "当前估值处于历史中枢下沿",
        "target_price_status": "resolved",
        "target_price_low": 1500.0,
        "target_price_high": 1800.0,
        "target_price_basis": "归一化 EPS × 22–26x PE",
        "invalidation_condition": "批价连续两个季度下行且渠道库存上升",
        "valid_until": "2027-06-30",
        "valuation_regression": ValuationRegression(
            mechanism="earnings_growth",
            current_anchor="PE 18x",
            target_anchor="PE 22x",
            path="2027 年归母净利回到 750 亿，对应 22x PE",
            time_window="未来 4-6 个季度",
            milestones=["2026Q3 毛利率回到 35% 以上"],
            invalidation_conditions=["毛利率连续两季低于 30%"],
        ),
        "undervaluation_hypotheses": [
            ResearchPoint(
                title="渠道库存出清",
                analysis="批价企稳说明去库存结束",
                confidence="medium",
                evidence=[
                    {
                        "source_type": "annual_report",
                        "source_title": "贵州茅台 2025 年年度报告",
                        "source_url": "https://example.com/mt-2025.pdf",
                        "page": 42,
                        "statement": "经销商数量净减少 12 家",
                    }
                ],
            )
        ],
        "value_trap_risks": [],
        "catalysts": [_catalyst("春节动销超预期"), _catalyst("直营占比提升")],
        "scenarios": [
            Scenario(
                name="base",
                thesis="收入个位数增长",
                assumptions=["销量持平"],
                signposts=["批价站稳 2600"],
            )
        ],
        "verification_checklist": ["核对中报合同负债"],
        "missing_information": [],
        "disclaimer": "仅供研究",
    }
    payload.update(overrides)
    return ResearchReport.model_validate(payload)


def _seed(session, report: ResearchReport, version: int = 1) -> Analysis:
    analysis = Analysis(
        security_id=session.scalar(select(Security)).id,
        analysis_type="deep_research",
        version=version,
        model="test",
        data_as_of=report.data_as_of,
        payload_json=report.model_dump_json(),
    )
    session.add(analysis)
    session.commit()
    session.refresh(analysis)
    return analysis


def _db() -> sessionmaker:
    factory = _factory()
    with factory() as session:
        session.add(
            Security(
                market="A",
                code="600519",
                symbol="sh600519",
                name="贵州茅台",
                industry="白酒",
            )
        )
        session.add(
            SecurityIndustry(
                market="A", code="600519", level1="食品饮料", level2="白酒", source="sw"
            )
        )
        session.commit()
    return factory


def test_extracts_one_thesis_and_at_most_three_catalysts():
    report = _report(catalysts=[_catalyst(f"催化剂 {i}") for i in range(5)])
    drafts = extract_claims(report)
    assert [draft.kind for draft in drafts] == [THESIS, CATALYST, CATALYST, CATALYST]
    assert drafts[0].statement == report.one_line_view
    # 低估依据、目标价、回归路径都并进主张，不单独成条
    assert "低估依据" in drafts[0].basis
    assert "回归路径" in drafts[0].basis
    assert drafts[0].mechanism == "earnings_growth"
    assert drafts[0].time_window == "未来 4-6 个季度"


def test_thesis_uses_the_models_own_judgement_when_present():
    """模型显式写的那条判断优先：它要能跨版本成立，不是"较上一版没变"。"""
    factory = _db()
    with factory() as session:
        statement = "2027 年毛利率回到 58% 且 AI 投入见顶，估值中枢可回 22x PE"
        report = _report(claim_statement=statement)
        analysis = _seed(session, report)
        build_claims(session, analysis, report)
        thesis = session.scalar(
            select(Claim).where(Claim.kind == THESIS, Claim.slot == "main")
        )
        assert thesis.statement == "2027 年毛利率回到 58% 且 AI 投入见顶，估值中枢可回 22x PE"


def test_thesis_falls_back_to_one_line_view_for_old_reports():
    """老研报没有这个字段，退回 one_line_view，不能抽不出判断。"""
    factory = _db()
    with factory() as session:
        report = _report()
        assert not report.claim_statement
        analysis = _seed(session, report)
        build_claims(session, analysis, report)
        thesis = session.scalar(
            select(Claim).where(Claim.kind == THESIS, Claim.slot == "main")
        )
        assert thesis.statement == report.one_line_view


def test_build_claims_is_idempotent():
    factory = _db()
    with factory() as session:
        analysis = _seed(session, _report())
        first = build_claims(session, analysis, _report())
        count_first = session.scalar(select(func.count()).select_from(Claim))
        second = build_claims(session, analysis, _report())
        count_second = session.scalar(select(func.count()).select_from(Claim))
        assert count_first == 3
        assert count_second == 3
        assert [row.id for row in first] == [row.id for row in second]
        assert all(row.version == 1 for row in second)


def test_changed_statement_bumps_version_and_keeps_history():
    factory = _db()
    with factory() as session:
        analysis = _seed(session, _report())
        build_claims(session, analysis, _report())
        updated = _report(one_line_view="批价已企稳，判断升级为需求修复")
        build_claims(session, analysis, updated)
        thesis = session.scalar(
            select(Claim).where(Claim.kind == THESIS, Claim.slot == "main")
        )
        assert thesis.version == 2
        assert thesis.statement == "批价已企稳，判断升级为需求修复"
        # 历史版本必须保留结构，前端要读得到旧正文
        payload = claim_json(thesis)
        assert payload["history"][0]["statement"] == "品牌护城河稳固，但需求侧承压，等待批价企稳"
        assert payload["history"][0]["version"] == 1
        # 内容变了就要重新验证，不能把"已兑现"顺延过去
        assert thesis.status == WATCH


def test_catalyst_missing_from_new_report_is_voided():
    factory = _db()
    with factory() as session:
        analysis = _seed(session, _report())
        build_claims(session, analysis, _report())
        build_claims(
            session,
            analysis,
            _report(catalysts=[_catalyst("春节动销超预期")]),
        )
        rows = session.scalars(select(Claim).where(Claim.kind == CATALYST)).all()
        by_title = {row.statement: row for row in rows}
        assert by_title["直营占比提升"].status == VOID
        assert by_title["春节动销超预期"].status == WATCH
        # 作废是"这条判断不再被提起"，不是删除
        assert session.scalar(select(func.count()).select_from(Claim)) == 3


def test_evidence_is_linked_and_deduplicated():
    factory = _db()
    with factory() as session:
        analysis = _seed(session, _report())
        build_claims(session, analysis, _report())
        build_claims(session, analysis, _report())
        thesis = session.scalar(
            select(Claim).where(Claim.kind == THESIS, Claim.slot == "main")
        )
        rows = claim_evidence(session, thesis.id)
        assert len(rows) == 1
        assert rows[0]["source_title"] == "贵州茅台 2025 年年度报告"
        assert rows[0]["page"] == 42
        assert session.scalar(select(func.count()).select_from(Evidence)) == 1


def test_thesis_claim_links_to_the_target_checkpoint():
    """判断要挂到自己的跟踪项上：点开判断就知道什么时候核对。"""
    from stock_agent.thesis import build_checkpoints

    factory = _db()
    with factory() as session:
        analysis = _seed(session, _report())
        build_checkpoints(session, analysis, _report())
        build_claims(session, analysis, _report())
        thesis = session.scalar(
            select(Claim).where(Claim.kind == THESIS, Claim.slot == "main")
        )
        assert thesis.checkpoint_id is not None
        checkpoint = session.get(Checkpoint, thesis.checkpoint_id)
        assert checkpoint.kind == "target"


def test_prior_claims_are_assembled_for_next_research():
    factory = _db()
    with factory() as session:
        analysis = _seed(session, _report())
        build_claims(session, analysis, _report())
        security = session.scalar(select(Security))
        prior = prior_claims(session, security)
        assert prior
        assert prior[0]["scope"] == "个股"
        assert prior[0]["kind"] == "主张"
        assert prior[0]["statement"] == _report().one_line_view
        assert prior[0]["invalidations"]


def test_sector_plan_becomes_a_claim_and_feeds_next_research():
    factory = _db()
    with factory() as session:
        session.add(
            IndustryPlan(
                market="A",
                level1="食品饮料",
                level2="白酒",
                thesis="白酒行业进入去库存尾声，龙头批价领先",
                focus="盯批价和渠道库存",
                status="watch",
            )
        )
        session.commit()
        assert sync_sector_claims(session) == 1
        # 重复同步不能造出第二条
        assert sync_sector_claims(session) == 0
        security = session.scalar(select(Security))
        prior = prior_claims(session, security)
        assert any(item["scope"] == "赛道" for item in prior)


def test_user_edit_marks_claim_as_human_and_bumps_version():
    factory = _db()
    with factory() as session:
        analysis = _seed(session, _report())
        build_claims(session, analysis, _report())
        thesis = session.scalar(
            select(Claim).where(Claim.kind == THESIS, Claim.slot == "main")
        )
        payload = update_claim(
            session,
            thesis.id,
            statement="我改口径：这票我只看批价，不看产能",
            status="validating",
        )
        assert payload["origin"] == HUMAN
        assert payload["version"] == 2
        assert payload["status_label"] == "验证中"
        assert payload["history"]


def test_backfill_claims_covers_latest_report_and_is_idempotent():
    factory = _db()
    with factory() as session:
        _seed(session, _report(one_line_view="第一版判断"), version=1)
        _seed(session, _report(one_line_view="第二版判断"), version=2)
        assert backfill_claims(session) == 3
        assert backfill_claims(session) == 3
        count = session.scalar(select(func.count()).select_from(Claim))
        assert count == 3
        thesis = session.scalar(
            select(Claim).where(Claim.kind == THESIS, Claim.slot == "main")
        )
        # 只取最新一版：不会因为回填造出两条主张
        assert thesis.statement == "第二版判断"


def test_list_claims_filters_by_status_and_scope():
    factory = _db()
    with factory() as session:
        analysis = _seed(session, _report())
        build_claims(session, analysis, _report())
        items = list_claims(session, kind=THESIS)
        assert len(items) == 1
        assert items[0]["security_name"] == "贵州茅台"
        assert items[0]["kind_label"] == "主张"
        assert list_claims(session, status="verified") == []
