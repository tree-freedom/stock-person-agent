from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class Evidence(BaseModel):
    source_type: Literal[
        "annual_report", "interim_report", "announcement", "market_data", "financial_data"
    ]
    source_title: str
    source_url: str | None = None
    page: int | None = None
    statement: str


class Metric(BaseModel):
    name: str
    current_value: str
    prior_value: str | None = None
    trend: Literal["improving", "stable", "deteriorating", "unclear"] = "unclear"
    interpretation: str
    evidence: list[Evidence] = Field(default_factory=list)


class ResearchPoint(BaseModel):
    title: str
    analysis: str
    confidence: Literal["high", "medium", "low"]
    evidence: list[Evidence] = Field(default_factory=list)


class Catalyst(BaseModel):
    title: str
    category: str
    time_window: str
    impact_path: str
    priced_in: Literal["unlikely", "partial", "likely", "unknown"] = "unknown"
    confirmation_signals: list[str]
    invalidation_conditions: list[str]
    confidence: Literal["high", "medium", "low"]
    evidence: list[Evidence] = Field(default_factory=list)


class Scenario(BaseModel):
    name: Literal["bull", "base", "bear"]
    thesis: str
    assumptions: list[str]
    signposts: list[str]


class RoleLens(BaseModel):
    role: Literal["technical", "fundamental", "risk"]
    view: str
    key_signals: list[str] = Field(default_factory=list)
    target_price_low: float | None = None
    target_price_high: float | None = None
    confidence: Literal["high", "medium", "low"] = "medium"
    objection: str = ""


class CrossCheck(BaseModel):
    agreements: list[str] = Field(default_factory=list)
    conflicts: list[str] = Field(default_factory=list)
    resolution: str
    target_price_adjustment: str = ""


class RoleReview(BaseModel):
    technical: RoleLens
    fundamental: RoleLens
    risk: RoleLens
    cross_check: CrossCheck


class ValuationRegression(BaseModel):
    """估值回归路径：从现在走到目标价这段路怎么走、多久走完、走不通的条件。

    target_price_basis 说的是"目标价是怎么算出来的"（算式）；
    这里说的是"靠什么回到合理区间、什么时候到、什么情况下这条路作废"。
    两件事分开写，跟踪的时候才知道该盯哪个变量。
    """

    mechanism: Literal["earnings_growth", "multiple_recovery", "both", "unresolved"] = "unresolved"
    current_anchor: str = ""
    target_anchor: str = ""
    path: str = ""
    time_window: str = ""
    milestones: list[str] = Field(default_factory=list)
    invalidation_conditions: list[str] = Field(default_factory=list)


class ResearchReport(BaseModel):
    company: str
    security_code: str
    market: Literal["A", "HK"]
    industry: str
    sector_template: str
    data_as_of: str
    one_line_view: str
    # 这次研究沉淀下来的那一条判断：要能跨版本成立，所以单独一个字段，
    # 不用 one_line_view 顶替（那句话常常是"较上一版没变"，只在两份报告之间有意义）。
    claim_statement: str = ""
    research_priority: Literal["high", "medium", "low", "insufficient_data"]
    business_model: str
    financial_metrics: list[Metric]
    strengths: list[ResearchPoint]
    risks: list[ResearchPoint]
    governance_and_accounting: list[ResearchPoint]
    valuation_view: str
    target_price_status: Literal["resolved", "unresolved"] = "unresolved"
    target_price_low: float | None = None
    target_price_high: float | None = None
    target_price_basis: str = ""
    invalidation_condition: str = ""
    valid_until: str = ""
    valuation_regression: ValuationRegression | None = None
    undervaluation_hypotheses: list[ResearchPoint]
    value_trap_risks: list[ResearchPoint]
    catalysts: list[Catalyst]
    scenarios: list[Scenario]
    verification_checklist: list[str]
    missing_information: list[str]
    disclaimer: str
    role_review: RoleReview | None = None


class CheckpointVerdict(BaseModel):
    """agent 对一条判断项的核对结果。

    只有"证据里拿得出依据"才允许 confirmed / broken：数字型判断项给原始数字，
    事件型判断项（失效条件）给证据原文里的句子。两者都拿不出来就是 insufficient，
    由系统留着让人看，不替用户下结论。
    """

    verdict: Literal["confirmed", "broken", "insufficient"]
    reason: str
    numbers: list[str] = Field(default_factory=list)
    quotes: list[str] = Field(default_factory=list)


class CheckpointVerdictItem(CheckpointVerdict):
    """批量核对时的一条：index 对回输入里的第几条。"""

    index: int


class CheckpointVerdictBatch(BaseModel):
    items: list[CheckpointVerdictItem]


class ChangeAssessment(BaseModel):
    materiality: Literal["critical", "important", "routine"]
    event_summary: str
    facts: list[str]
    thesis_effect: Literal["strengthens", "weakens", "mixed", "unchanged", "unknown"]
    thesis_effect_reason: str
    catalyst_updates: list[str]
    verification_items: list[str]
    evidence: list[Evidence]


class MarketSnapshot(BaseModel):
    symbol: str
    name: str | None = None
    currency: str
    as_of: str
    last_price: float | None = None
    market_cap: float | None = None
    total_shares: float | None = None
    pe_ttm: float | None = None
    pb: float | None = None
    dividend_yield: float | None = None
    return_1m_pct: float | None = None
    return_3m_pct: float | None = None
    return_1y_pct: float | None = None
    distance_from_52w_high_pct: float | None = None
    raw: dict[str, Any] = Field(default_factory=dict)


class SecurityCandidate(BaseModel):
    market: Literal["A", "HK"]
    code: str
    symbol: str
    name: str
    industry: str = "未知"
    sector_template: str = "general"


class CandidateNote(BaseModel):
    """推荐卡上那一句话研究结论。

    只写事实和判断依据，不给买卖建议；basis 交代它用了我的哪些信息，
    这样我说「这句不对」时能追到是哪条依据错了。
    """

    sentence: str = ""
    basis: str = ""


class TrainingRuleDraft(BaseModel):
    """训练场规则草案的一条：只描述规律，不给买卖建议。"""

    text: str = ""
    basis: str = ""
    target: Literal["criterion", "preference"] = "preference"
    criterion_id: int | None = None
    suggested_value: float | None = None
    evidence: list[str] = Field(default_factory=list)


class TrainingRuleDraftBatch(BaseModel):
    rules: list[TrainingRuleDraft] = Field(default_factory=list)


class MemoryUpdate(BaseModel):
    """自动整理后的整篇记忆文档：content 是完整新版，change_summary 一句话说明改了什么。"""

    content: str = ""
    change_summary: str = ""


class PlanDraft(BaseModel):
    """模型给出的单条计划：id 为空是新建，带 id 是更新已有计划。"""

    id: int | None = None
    market: str = ""
    code: str = ""
    title: str = ""
    detail: str = ""
    reason: str = ""
    # 不用 Literal：模型偶尔写了别的状态值时不至于整批校验失败，落库前会兜底
    status: str = "active"


class BlockerDraft(BaseModel):
    """模型给出的阻碍（操作意见 / 待补充）：id 为空是新建，带 id 是更新。"""

    id: int | None = None
    market: str = ""
    code: str = ""
    # 不用 Literal：模型偶尔写了 authorization 时在落库前过滤，不让整次刷新失败
    kind: str = "operation"
    title: str = ""
    detail: str = ""
    action_hint: str = ""


class PlanUpdate(BaseModel):
    """一次计划更新的完整结果。"""

    plans: list[PlanDraft] = Field(default_factory=list)
    blockers: list[BlockerDraft] = Field(default_factory=list)
    change_summary: str = ""


class TodayPick(BaseModel):
    """今日推荐里的一条：key 必须来自候选池。"""

    key: str = ""
    why: str = ""
    priority: int = 3


class TodaySelection(BaseModel):
    """模型从候选池里挑出的今日推荐。"""

    items: list[TodayPick] = Field(default_factory=list)
    note: str = ""
