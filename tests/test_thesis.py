"""判断闭环的测试：从研报抽出跟踪项、到期/到价/新证据的复核、版本差异、复盘。

这些逻辑的价值在于"没人盯着的时候也会动"：到期自己过期、到价自己判成立、
来重大公告自己标待复核。所以测试重点是状态机，不是文案。
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import thesis as thesis_module
from stock_agent.config import Settings
from stock_agent.database import (
    Alert,
    Analysis,
    Base,
    Checkpoint,
    CheckpointJudgment,
    Document,
    Security,
    Watchlist,
)
from stock_agent.models import (
    Catalyst,
    CheckpointVerdict,
    CheckpointVerdictBatch,
    CheckpointVerdictItem,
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
        "undervaluation_hypotheses": [],
        "value_trap_risks": [],
        "catalysts": [
            Catalyst(
                title="春节动销超预期",
                category="需求",
                time_window="未来 1-2 个季度",
                impact_path="渠道补库带动批价回升",
                priced_in="partial",
                confirmation_signals=["批价回到 2700 以上"],
                invalidation_conditions=["批价跌破 2400"],
                confidence="medium",
            )
        ],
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


def _seed(factory, report: ResearchReport, version: int = 1) -> Analysis:
    with factory() as session:
        security = session.scalar(select(Security))
        analysis = Analysis(
            security_id=security.id,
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


@pytest.fixture()
def db(monkeypatch) -> sessionmaker:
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
        session.commit()
    monkeypatch.setattr(thesis_module, "SessionLocal", factory)
    return factory


def test_due_from_window_handles_common_phrases():
    today = date(2026, 1, 1)
    # 取区间上界，宁可多给时间也不提前判死
    assert thesis_module.due_from_window("未来 1-2 个季度", today).date() == (
        today + timedelta(days=182)
    )
    assert thesis_module.due_from_window("3-6 个月", today).date() == (
        today + timedelta(days=180)
    )
    assert thesis_module.due_from_window("半年", today).date() == today + timedelta(days=182)
    assert thesis_module.due_from_window("待审批进度", today) is None


def test_year_in_text_is_a_calendar_year_not_an_offset():
    """实际遇到过："2026年报收入增速"被算成 2026 年后 → 到期日 4052 年。"""
    today = date(2026, 1, 1)

    due = thesis_module.due_from_window("2026年报收入同比增速处于低个位数区间", today)
    assert due is not None and due.date() == date(2026, 12, 31)

    # 年份已过去的，给到次年 4 月底（年报披露宽限）
    old = thesis_module.due_from_window("2024年报毛利率", today)
    assert old is not None and old.date() == date(2025, 4, 30)

    # 荒唐的超长窗口封顶 5 年
    capped = thesis_module.due_from_window("10 年", today)
    assert capped.date() == today + timedelta(days=1825)


def test_multi_year_window_uses_the_farthest_year():
    """窗口写到 2027 年中报，到期日不能停在 2026 年底：否则跟踪项会提前判过期。"""
    today = date(2026, 12, 12)
    due = thesis_module.due_from_window("2026年报至2027年中报兑现前（未来2-3个季度）", today)
    assert due is not None and due.date() == date(2027, 12, 31)

    # 单个年份不受影响
    single = thesis_module.due_from_window("2026年报毛利率", today)
    assert single is not None and single.date() == date(2026, 12, 31)


def test_build_checkpoints_extracts_actionable_items(db):
    report = _report()
    analysis = _seed(db, report)

    with db() as session:
        rows = thesis_module.build_checkpoints(session, analysis, report)

    kinds = {row.kind for row in rows}
    assert {"target", "invalidation", "catalyst", "signpost", "verification"} <= kinds
    target = next(row for row in rows if row.kind == "target")
    assert target.check_type == "price"
    assert target.check_value == 1500.0
    assert target.due_at is not None
    catalyst = next(row for row in rows if row.kind == "catalyst")
    assert catalyst.due_at is not None
    assert "批价回到 2700" in catalyst.detail


def test_regression_path_becomes_a_tracked_checkpoint(db):
    """回归路径必须变成能盯的跟踪项：有时间窗、有到期日、有节点。"""
    report = _report(
        valuation_regression=ValuationRegression(
            mechanism="both",
            current_anchor="PE 18x（近三年 8% 分位）",
            target_anchor="PE 25x",
            path="EPS 从 68 元升到 75 元，PE 从 18x 回到 25x",
            time_window="未来 2-3 个季度",
            milestones=["2026Q3 批价回到 2700 以上", "2026 年报合同负债同比转正"],
            invalidation_conditions=["批价连续两个季度低于 2400"],
        )
    )
    analysis = _seed(db, report)
    with db() as session:
        rows = thesis_module.build_checkpoints(session, analysis, report)

    kinds = [row.kind for row in rows]
    assert "regression" in kinds
    row = next(item for item in rows if item.kind == "regression")
    assert "PE 从 18x 回到 25x" in row.text
    assert "未来 2-3 个季度" in row.detail
    assert row.due_at is not None
    # 清单有条数上限：加了一类回归路径不能把别的挤掉
    assert len(rows) <= thesis_module.MAX_PER_REPORT
    assert {"target", "invalidation", "catalyst", "verification"} <= set(kinds)


def test_unresolved_regression_is_not_tracked(db):
    """路径给不出来的时候不许编一条跟踪项出来。"""
    report = _report(
        valuation_regression=ValuationRegression(mechanism="unresolved", path="")
    )
    analysis = _seed(db, report)
    with db() as session:
        rows = thesis_module.build_checkpoints(session, analysis, report)
    assert "regression" not in {row.kind for row in rows}


def test_old_report_without_regression_still_parses():
    """升级前存的研报没有这个字段，解析不能炸。"""
    payload = _report().model_dump(mode="json")
    payload.pop("valuation_regression", None)
    restored = ResearchReport.model_validate(payload)
    assert restored.valuation_regression is None


def test_new_version_carries_same_items_and_supersedes_rest(db):
    report = _report()
    first = _seed(db, report)
    with db() as session:
        thesis_module.build_checkpoints(session, first, report)

    updated = _report(one_line_view="批价企稳，上调优先级", research_priority="high")
    second = _seed(db, updated, version=2)
    with db() as session:
        thesis_module.build_checkpoints(session, second, updated)
        rows = list(session.scalars(select(Checkpoint)).all())

    # 文字完全一致的目标价条目续到新版本，不重复建
    targets = [row for row in rows if row.kind == "target"]
    assert len(targets) == 1
    assert targets[0].version == 2
    # 新版没再给的条目不能悄悄消失，状态要能解释
    assert all(row.status in {"open", "superseded"} for row in rows)


def test_resolve_checkpoint_marks_terminal_and_clears_review_flag(db):
    report = _report()
    analysis = _seed(db, report)
    with db() as session:
        rows = thesis_module.build_checkpoints(session, analysis, report)
        row = rows[0]
        row.needs_review = True
        session.commit()
        thesis_module.resolve_checkpoint(session, row, "broken", "批价跌到 2300")
        assert row.status == "broken"
        assert row.needs_review is False
        assert row.resolved_at is not None
        with pytest.raises(ValueError):
            thesis_module.resolve_checkpoint(session, row, "whatever")


def test_review_expires_overdue_items(db):
    report = _report(valid_until="2020-01-01", catalysts=[])
    analysis = _seed(db, report)
    with db() as session:
        thesis_module.build_checkpoints(session, analysis, report)
        thesis_module.review_checkpoints()

    with db() as session:
        overdue = session.scalars(select(Checkpoint).where(Checkpoint.status == "expired")).all()
    assert overdue
    assert all("到期" in row.resolve_note for row in overdue)


def test_review_confirms_target_when_price_reaches_it(db, monkeypatch):
    report = _report(catalysts=[], scenarios=[], verification_checklist=[])
    analysis = _seed(db, report)
    with db() as session:
        thesis_module.build_checkpoints(session, analysis, report)

    class _Snapshot:
        last_price = 1480.0

    monkeypatch.setattr(
        "stock_agent.sources.market.fetch_market_snapshot_light",
        lambda _candidate: _Snapshot(),
    )
    thesis_module.review_checkpoints()

    with db() as session:
        target = session.scalar(select(Checkpoint).where(Checkpoint.kind == "target"))
    assert target is not None and target.status == "confirmed"
    assert "1480" in target.resolve_note


def test_review_attaches_material_change_as_evidence(db, monkeypatch):
    report = _report(catalysts=[], scenarios=[], verification_checklist=[])
    analysis = _seed(db, report)
    with db() as session:
        thesis_module.build_checkpoints(session, analysis, report)
        security = session.scalar(select(Security))
        session.add(
            Analysis(
                security_id=security.id,
                analysis_type="change_assessment",
                version=1,
                model="test",
                data_as_of="2026-12-01",
                payload_json=json.dumps(
                    {
                        "materiality": "critical",
                        "event_summary": "公司公告控股股东减持 5%",
                        "thesis_effect": "weakens",
                    },
                    ensure_ascii=False,
                ),
            )
        )
        session.commit()

    class _Snapshot:
        last_price = 1700.0

    monkeypatch.setattr(
        "stock_agent.sources.market.fetch_market_snapshot_light",
        lambda _candidate: _Snapshot(),
    )
    thesis_module.review_checkpoints()

    with db() as session:
        rows = session.scalars(select(Checkpoint).where(Checkpoint.needs_review.is_(True))).all()
    assert rows
    assert "减持" in rows[0].evidence_note


def _seed_evidence(db) -> None:
    """造一条重大公告评估：复核时会被挂到该股所有 open 判断项上。"""
    with db() as session:
        security = session.scalar(select(Security))
        session.add(
            Analysis(
                security_id=security.id,
                analysis_type="change_assessment",
                version=1,
                model="test",
                data_as_of="2026-12-01",
                payload_json=json.dumps(
                    {
                        "materiality": "critical",
                        "event_summary": "公司公告累计回购支付 2.0 亿元",
                        "facts": ["累计支付 199,984,690 元"],
                        "thesis_effect": "unchanged",
                        "thesis_effect_reason": "尚未达到 10 亿元下限",
                    },
                    ensure_ascii=False,
                ),
            )
        )
        session.commit()


_Q3_BODY = (
    "贵州茅台2026年第三季度报告：前三季度营业收入1300亿元，同比增长6.2%；归母净利润600亿元，"
    "同比增长5.1%；合同负债95亿元，较年初下降3亿元；经营活动现金流量净额520亿元。"
    "渠道库存保持稳定，批价维持在2600元附近，直销渠道收入占比继续提升至45%。"
    "管理层在业绩说明会上表示全年目标不变，费用投放节奏与上半年一致。"
    "系列酒收入同比下滑3%，海外收入同比增长12%，所得税费用率基本持平。"
    "公司同时披露了回购进展与中期分红安排，现金流状况良好。"
)

_INVENTORY_BODY = (
    "公司公告渠道库存同比上升15%，批价连续两个季度下行。"
    "公司在投资者关系活动中披露，渠道库存周转天数由45天上升至58天，"
    "批价自二季度以来连续两个季度下跌，经销商打款意愿下降，全年收入目标存在下修风险。"
    "该公告同时说明公司将加大渠道费用投放并放缓发货节奏以稳定批价，"
    "管理层暂未对全年收入目标作出调整，但提示四季度压力较大。"
    "渠道调研显示经销商库存普遍在两个月以上，部分区域出现降价出货，"
    "公司表示将在春节旺季前完成渠道库存的消化，并严格控制发货节奏。"
)

_ANNUAL_BODY = (
    "贵州茅台2026年年度报告：全年营业收入1800亿元，同比增长5.5%；归母净利润820亿元，"
    "同比增长4.8%；每股收益65.6元。批价全年均价2650元，渠道库存周转天数52天。"
    "公司披露全年分红方案每10股派发现金红利300元，并完成回购注销。"
    "管理层在年报中表示行业需求仍处调整期，2027年将重点稳住批价与渠道库存。"
    "全年经营性现金流净额610亿元，货币资金余额充足，资本开支同比下降12%。"
    "分季度看，四季度单季收入增速回落至3.1%，归母净利润同比下降1.2%。"
)


def _seed_document(
    db,
    title: str = "贵州茅台2026年第三季度报告",
    body: str = _Q3_BODY,
) -> None:
    """造一份带正文的新公告：判断项的一手材料。"""
    with db() as session:
        security = session.scalar(select(Security))
        session.add(
            Document(
                security_id=security.id,
                doc_type="quarterly_report",
                title=title,
                published_at=thesis_module.utcnow().date().isoformat(),
                source_name="test",
                source_url=f"https://example.test/{title}",
                text_content=body,
            )
        )
        session.commit()


class _Capture:
    """记下模型被问了哪些判断项、看到了什么证据。"""

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.evidence: list[str] = []


def _fake_client(monkeypatch, verdicts) -> _Capture:
    """替掉模型：按判断项文本返回预设结论，没预设的一律证据不足。"""
    capture = _Capture()

    class _Client:
        def __init__(self, settings, model=None, effort="", llm=None) -> None:
            pass

        def judge_checkpoints(self, items, evidence) -> CheckpointVerdictBatch:
            capture.evidence.append(evidence)
            out = []
            for item in items:
                capture.texts.append(item["判断项"])
                preset = (
                    verdicts.get(item["判断项"]) if isinstance(verdicts, dict) else verdicts
                ) or CheckpointVerdict(verdict="insufficient", reason="证据不足", numbers=[])
                out.append(CheckpointVerdictItem(index=item["index"], **preset.model_dump()))
            return CheckpointVerdictBatch(items=out)

    monkeypatch.setattr("stock_agent.agent.ArkResearchClient", _Client)
    monkeypatch.setattr(
        "stock_agent.sources.market.fetch_market_snapshot_light",
        lambda _candidate: type("S", (), {"last_price": 1700.0})(),
    )
    return capture


def _settings() -> Settings:
    return Settings(ark_api_key="test-key")


def test_ai_judges_every_manual_item_against_new_material(db, monkeypatch):
    report = _report()
    analysis = _seed(db, report)
    with db() as session:
        thesis_module.build_checkpoints(session, analysis, report)
    _seed_document(db)
    capture = _fake_client(
        monkeypatch,
        CheckpointVerdict(
            verdict="confirmed", reason="批价已回到确认信号以上", numbers=["批价 2720 元"]
        ),
    )

    thesis_module.review_checkpoints(_settings())

    with db() as session:
        rows = {row.kind: row for row in session.scalars(select(Checkpoint)).all()}
    # 人工判断项都交给 AI 先判；目标价走价格规则，不问模型
    assert len(capture.texts) == 4
    assert "前三季度营业收入" in capture.evidence[0]
    assert rows["catalyst"].status == "confirmed"
    assert rows["catalyst"].resolve_note.startswith("自动判定：")
    assert "2720" in rows["catalyst"].resolve_note
    assert rows["signpost"].status == "confirmed"
    assert rows["verification"].status == "confirmed"
    # 失效条件不允许被"确认成立"：AI 说成立也不落状态
    assert rows["invalidation"].status == "open"
    assert rows["target"].status == "open"


def test_invalidation_can_only_be_broken(db, monkeypatch):
    """失效条件成立 = 本版逻辑被推翻；"没失效"不该由 AI 说了算。"""
    report = _report()
    analysis = _seed(db, report)
    with db() as session:
        thesis_module.build_checkpoints(session, analysis, report)
    _seed_document(db, body=_INVENTORY_BODY)
    _fake_client(
        monkeypatch,
        {
            "批价连续两个季度下行且渠道库存上升": CheckpointVerdict(
                verdict="broken", reason="公告已披露库存上升", quotes=["渠道库存同比上升 15%"]
            )
        },
    )

    thesis_module.review_checkpoints(_settings())

    with db() as session:
        rows = {row.kind: row for row in session.scalars(select(Checkpoint)).all()}
    assert rows["invalidation"].status == "broken"
    assert "渠道库存" in rows["invalidation"].resolve_note


def test_ai_keeps_item_open_when_evidence_is_insufficient(db, monkeypatch):
    report = _report()
    analysis = _seed(db, report)
    with db() as session:
        thesis_module.build_checkpoints(session, analysis, report)
    _seed_document(db)
    _fake_client(
        monkeypatch,
        CheckpointVerdict(verdict="insufficient", reason="窗口未走完", numbers=[]),
    )

    thesis_module.review_checkpoints(_settings())

    with db() as session:
        rows = {row.kind: row for row in session.scalars(select(Checkpoint)).all()}
        judged = list(session.scalars(select(CheckpointJudgment)).all())
    assert rows["catalyst"].status == "open"
    # 判过没结论也要记一笔：材料不变就不许再问
    assert len(judged) == 4


def test_ai_verdict_without_basis_is_not_applied(db, monkeypatch):
    """拿不出数字、也拿不出原文引用的结论等于在猜，不许写进命中率。"""
    report = _report()
    analysis = _seed(db, report)
    with db() as session:
        thesis_module.build_checkpoints(session, analysis, report)
    _seed_document(db)
    _fake_client(
        monkeypatch,
        CheckpointVerdict(verdict="confirmed", reason="看起来成立", numbers=[], quotes=[]),
    )

    thesis_module.review_checkpoints(_settings())

    with db() as session:
        rows = {row.kind: row for row in session.scalars(select(Checkpoint)).all()}
    assert rows["catalyst"].status == "open"


def test_overdue_item_is_judged_before_it_expires(db, monkeypatch):
    report = _report(valid_until="2020-01-01")
    analysis = _seed(db, report)
    with db() as session:
        thesis_module.build_checkpoints(session, analysis, report)
    _seed_document(db)
    _fake_client(
        monkeypatch,
        CheckpointVerdict(verdict="broken", reason="确认信号未出现", numbers=["批价 2400 元"]),
    )

    thesis_module.review_checkpoints(_settings())

    with db() as session:
        rows = {row.kind: row for row in session.scalars(select(Checkpoint)).all()}
    assert rows["catalyst"].status == "broken"


def test_same_material_is_asked_once_and_new_material_rejudges(db, monkeypatch):
    report = _report()
    analysis = _seed(db, report)
    with db() as session:
        thesis_module.build_checkpoints(session, analysis, report)
    _seed_document(db)
    capture = _fake_client(
        monkeypatch,
        CheckpointVerdict(verdict="insufficient", reason="证据不足", numbers=[]),
    )

    thesis_module.review_checkpoints(_settings())
    first = len(capture.texts)
    thesis_module.review_checkpoints(_settings())

    # 材料没变：同一条不许再送去问模型
    assert first == 4
    assert len(capture.texts) == first

    # 来了新公告：这才值得重判
    _seed_document(db, title="贵州茅台2026年年度报告", body=_ANNUAL_BODY)
    thesis_module.review_checkpoints(_settings())
    assert len(capture.texts) == first * 2


def test_no_material_means_no_model_call(db, monkeypatch):
    """判断项写出来之后一只票的新材料都没有：不问模型，问了也是白问。"""
    report = _report()
    analysis = _seed(db, report)
    with db() as session:
        thesis_module.build_checkpoints(session, analysis, report)
    capture = _fake_client(
        monkeypatch, CheckpointVerdict(verdict="confirmed", reason="x", numbers=["1"])
    )

    thesis_module.review_checkpoints(_settings())
    assert capture.texts == []

    # 来了一份变更评估：这才算新材料
    _seed_evidence(db)
    thesis_module.review_checkpoints(_settings())
    assert len(capture.texts) == 4


def test_auto_judge_is_skipped_without_model_key(db, monkeypatch):
    report = _report()
    analysis = _seed(db, report)
    with db() as session:
        thesis_module.build_checkpoints(session, analysis, report)
    _seed_document(db)
    capture = _fake_client(
        monkeypatch, CheckpointVerdict(verdict="confirmed", reason="x", numbers=["1"])
    )

    thesis_module.review_checkpoints(Settings(ark_api_key=""))

    assert capture.texts == []


def test_watchlist_spaces_computes_upside_from_live_price(db, monkeypatch):
    report = _report()
    analysis = _seed(db, report)
    with db() as session:
        thesis_module.build_checkpoints(session, analysis, report)
        security = session.scalar(select(Security))
        session.add(Watchlist(security_id=security.id, active=True))
        session.commit()

    monkeypatch.setattr(
        "stock_agent.sources.market.fetch_market_snapshot_light",
        lambda _candidate: type("S", (), {"last_price": 1200.0})(),
    )
    thesis_module._CACHE.pop("watchlist_spaces", None)
    with db() as session:
        spaces = thesis_module.watchlist_spaces(session)
    thesis_module._CACHE.pop("watchlist_spaces", None)

    space = spaces[1]
    assert space["status"] == "ok"
    assert space["price"] == 1200.0
    assert space["target_low"] == 1500.0
    assert space["target_high"] == 1800.0
    # 目标区间中值 1650，现价 1200：还有 37.5% 空间
    assert space["upside_pct"] == 37.5


def test_watchlist_spaces_marks_missing_target(db, monkeypatch):
    report = _report(
        target_price_status="unresolved", target_price_low=None, target_price_high=None
    )
    analysis = _seed(db, report)
    with db() as session:
        thesis_module.build_checkpoints(session, analysis, report)
        security = session.scalar(select(Security))
        session.add(Watchlist(security_id=security.id, active=True))
        session.commit()

    monkeypatch.setattr(
        "stock_agent.sources.market.fetch_market_snapshot_light",
        lambda _candidate: type("S", (), {"last_price": 1200.0})(),
    )
    thesis_module._CACHE.pop("watchlist_spaces", None)
    with db() as session:
        spaces = thesis_module.watchlist_spaces(session)
    thesis_module._CACHE.pop("watchlist_spaces", None)

    assert spaces[1]["status"] == "no_target"


def test_summary_counts_and_hit_rate(db):
    report = _report(catalysts=[], scenarios=[], verification_checklist=[])
    analysis = _seed(db, report)
    with db() as session:
        rows = thesis_module.build_checkpoints(session, analysis, report)
        thesis_module.resolve_checkpoint(session, rows[0], "confirmed", "")
        summary = thesis_module.summaries_for(session, [1])[1]

    assert summary["confirmed"] == 1
    assert summary["hit_rate"] == 100
    assert summary["total"] >= 1


def test_diff_reports_flags_target_and_priority_change():
    previous = _report().model_dump(mode="json")
    updated = _report(
        research_priority="high",
        target_price_low=1800.0,
        target_price_high=2100.0,
        one_line_view="批价企稳，上调目标价",
    )
    changes = {row["field"]: row for row in thesis_module.diff_reports(previous, updated)}

    assert changes["research_priority"]["changed"] is True
    assert changes["research_priority"]["after"] == "high"
    assert changes["target"]["changed"] is True
    assert changes["target_delta"]["before"].startswith("+")
    assert changes["valuation_view"]["changed"] is False


def test_repair_due_dates_fixes_absurd_horizon(db, monkeypatch):
    # 固定"今天"：否则 2026 年过完后，2026 年报会被推到 2027 年，断言随日历失效
    class FrozenDate(date):
        @classmethod
        def today(cls) -> date:
            return cls(2026, 6, 30)

    monkeypatch.setattr(thesis_module, "date", FrozenDate)
    with db() as session:
        security = session.scalar(select(Security))
        broken = Checkpoint(
            security_id=security.id,
            analysis_id=1,
            kind="signpost",
            text="2026年报收入同比增速处于低个位数区间",
            due_at=datetime(4052, 7, 31, tzinfo=UTC),
            status="open",
        )
        healthy = Checkpoint(
            security_id=security.id,
            analysis_id=1,
            kind="catalyst",
            text="回购注销持续实施",
            due_at=datetime(2027, 3, 31, tzinfo=UTC),
            status="open",
        )
        session.add_all([broken, healthy])
        session.commit()
        broken_id, healthy_id = broken.id, healthy.id

    with db() as session:
        fixed = thesis_module.repair_due_dates(session)

    assert fixed == 1
    with db() as session:
        assert session.get(Checkpoint, broken_id).due_at.year == 2026
        assert session.get(Checkpoint, healthy_id).due_at.year == 2027


def test_items_without_valid_until_still_get_a_review_deadline(db):
    """模型不给有效期时，跟踪项也必须落一个期限，否则永远不会进复核队列。"""
    report = _report(valid_until="")
    analysis = _seed(db, report)

    with db() as session:
        items = thesis_module.build_checkpoints(session, analysis, report)
        by_kind = {item.kind: item for item in items}

    assert by_kind["catalyst"].due_at is not None  # 催化剂按一个季度兜底
    assert by_kind["signpost"].due_at is not None
    assert by_kind["verification"].due_at is not None
    # 失效条件本来就该一直有效，不给期限
    assert by_kind["invalidation"].due_at is None


def test_repair_fills_missing_due_for_open_items(db):
    with db() as session:
        security = session.scalar(select(Security))
        row = Checkpoint(
            security_id=security.id,
            analysis_id=1,
            kind="verification",
            text="核对中报合同负债",
            due_at=None,
            status="open",
        )
        session.add(row)
        session.commit()
        row_id = row.id

    with db() as session:
        assert thesis_module.repair_due_dates(session) == 1

    with db() as session:
        assert session.get(Checkpoint, row_id).due_at is not None


def test_judgment_verdicts_tells_checked_from_never_asked(db, monkeypatch):
    """界面上要能分开"AI 看过但没结论"和"从没问过"。"""
    report = _report()
    analysis = _seed(db, report)
    with db() as session:
        thesis_module.build_checkpoints(session, analysis, report)
    _seed_document(db)
    _fake_client(
        monkeypatch,
        CheckpointVerdict(verdict="insufficient", reason="证据不足", numbers=[]),
    )

    thesis_module.review_checkpoints(_settings())

    with db() as session:
        rows = list(session.scalars(select(Checkpoint)).all())
        verdicts = thesis_module.judgment_verdicts(session, [row.id for row in rows])
        assert thesis_module.judgment_verdicts(session, []) == {}

    manual = {row.id for row in rows if row.check_type == "manual"}
    assert set(verdicts) == manual
    assert set(verdicts.values()) == {"insufficient"}


def test_judge_prompt_states_the_output_shape():
    """实际遇到过：提示词不写输出结构，模型返回 {"verdicts": [...]}，整批校验失败被吞掉。"""
    from stock_agent.agent import ArkResearchClient

    client = ArkResearchClient(Settings(ark_api_key="test-key"))
    captured: dict[str, str] = {}

    def _fake_structured(system, user, output_type, max_tokens=0):
        captured["system"] = system
        return CheckpointVerdictBatch(items=[])

    client._structured = _fake_structured  # type: ignore[method-assign]
    client.judge_checkpoints(
        [
            {
                "index": 0,
                "kind": "catalyst",
                "判断项": "批价回到 2700",
                "确认信号与时间窗口": "",
                "是否已过到期日": False,
            }
        ],
        "证据",
    )

    assert '"items"' in captured["system"]
    assert '"index"' in captured["system"]


def test_failed_batch_is_reported_not_swallowed(db, monkeypatch):
    """整批调用失败必须出现在任务摘要里：不然看起来像是"判过了、证据不足"。"""
    report = _report()
    analysis = _seed(db, report)
    with db() as session:
        thesis_module.build_checkpoints(session, analysis, report)
    _seed_document(db)

    class _Boom:
        def __init__(self, settings, model=None, effort="", llm=None) -> None:
            pass

        def judge_checkpoints(self, items, evidence):
            raise RuntimeError("模型输出格式不对")

    monkeypatch.setattr("stock_agent.agent.ArkResearchClient", _Boom)
    monkeypatch.setattr(
        "stock_agent.sources.market.fetch_market_snapshot_light",
        lambda _candidate: type("S", (), {"last_price": 1700.0})(),
    )

    detail = thesis_module.review_checkpoints(_settings())

    assert "调用失败" in detail


def _patch_notifier(monkeypatch, *, configured: bool = True, ok: bool = True):
    """替掉飞书通知：记下发了什么，不联网。"""
    sent: list[tuple[str, str, str | None]] = []

    class _Notifier:
        def __init__(self, settings) -> None:
            self.configured = configured

        def send(self, title, body, link=None) -> bool:
            sent.append((title, body, link))
            return ok

    monkeypatch.setattr(thesis_module, "build_notifier", _Notifier)
    return sent


def test_review_creates_todo_alert_when_ai_breaks_checkpoint(db, monkeypatch):
    """AI 判推翻：进今天页待办 + 推飞书，且不能被当成估值信号。"""
    from stock_agent.signals import pending_signal, pending_signals

    report = _report()
    analysis = _seed(db, report)
    with db() as session:
        thesis_module.build_checkpoints(session, analysis, report)
    _seed_document(db, body=_INVENTORY_BODY)
    _fake_client(
        monkeypatch,
        {
            "批价连续两个季度下行且渠道库存上升": CheckpointVerdict(
                verdict="broken", reason="公告已披露库存上升", quotes=["渠道库存同比上升 15%"]
            )
        },
    )
    sent = _patch_notifier(monkeypatch)

    detail = thesis_module.review_checkpoints(_settings())

    with db() as session:
        alerts = list(session.scalars(select(Alert)).all())
        assert len(alerts) == 1
        alert = alerts[0]
        assert alert.fingerprint.startswith("checkpoint:")
        assert alert.document_id is None
        assert "判断点被推翻" in alert.title
        assert "贵州茅台" in alert.title
        assert "渠道库存同比上升 15%" in alert.body
        assert alert.sent is True
        # 估值那一栏与冷却判断都不能把判断点提醒算进去
        assert pending_signals(session) == []
        assert pending_signal(session) is None
    assert len(sent) == 1
    assert sent[0][0] == alert.title
    assert sent[0][2].endswith(f"/security/{alert.security_id}")
    assert "新增待办提醒 1 条" in detail

    # 同一状态只提醒一次：重跑不新增也不重复推
    thesis_module.review_checkpoints(_settings())
    with db() as session:
        assert len(list(session.scalars(select(Alert)).all())) == 1
    assert len(sent) == 1


def test_review_creates_todo_alert_for_expired_checkpoints(db, monkeypatch):
    """到期未验证也进待办；没传 settings 不推飞书，但待办照样落库。"""
    _patch_notifier(monkeypatch)
    report = _report(valid_until="2020-01-01", catalysts=[])
    analysis = _seed(db, report)
    with db() as session:
        thesis_module.build_checkpoints(session, analysis, report)
    monkeypatch.setattr(
        "stock_agent.sources.market.fetch_market_snapshot_light",
        lambda _candidate: type("S", (), {"last_price": 1700.0})(),
    )

    detail = thesis_module.review_checkpoints()

    with db() as session:
        alerts = list(session.scalars(select(Alert)).all())
        expired = list(
            session.scalars(select(Checkpoint).where(Checkpoint.status == "expired")).all()
        )
    assert expired
    assert len(alerts) == len(expired)
    assert all(a.fingerprint.startswith("checkpoint:") for a in alerts)
    assert all(a.fingerprint.endswith(":expired") for a in alerts)
    assert all("到期未验证" in a.title for a in alerts)
    assert all(a.sent is False for a in alerts)
    assert f"新增待办提醒 {len(alerts)} 条" in detail


def test_confirmed_checkpoint_does_not_create_todo_alert(db, monkeypatch):
    """到价判成立是顺风消息，不进待办；只有推翻 / 到期才提醒。"""
    _patch_notifier(monkeypatch)
    report = _report(catalysts=[], scenarios=[], verification_checklist=[])
    analysis = _seed(db, report)
    with db() as session:
        thesis_module.build_checkpoints(session, analysis, report)

    class _Snapshot:
        last_price = 1480.0

    monkeypatch.setattr(
        "stock_agent.sources.market.fetch_market_snapshot_light",
        lambda _candidate: _Snapshot(),
    )
    thesis_module.review_checkpoints()

    with db() as session:
        assert list(session.scalars(select(Alert)).all()) == []
        target = session.scalar(select(Checkpoint).where(Checkpoint.kind == "target"))
    assert target is not None and target.status == "confirmed"
