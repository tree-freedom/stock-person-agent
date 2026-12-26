from stock_agent.agent import ArkResearchClient
from stock_agent.models import (
    CrossCheck,
    MarketSnapshot,
    ResearchReport,
    RoleLens,
    SecurityCandidate,
)
from stock_agent.prompts import crosscheck_system_prompt, role_system_prompt


class FakeClient(ArkResearchClient):
    def __init__(self) -> None:  # type: ignore[override]
        self.model = "fake"
        self.event_sink = None

    def _structured(self, system, user, output_type, max_tokens=32_000, **kwargs):  # type: ignore[override]
        if output_type is RoleLens:
            role = next(
                item for item in ("technical", "fundamental", "risk") if item in system
            )
            return RoleLens(role=role, view=f"{role} view", key_signals=["signal"])
        return CrossCheck(resolution="hold target range", conflicts=["risk vs technical"])


def _report() -> ResearchReport:
    return ResearchReport(
        company="测试公司",
        security_code="600519",
        market="A",
        industry="白酒",
        sector_template="general",
        data_as_of="2026-12-01",
        one_line_view="稳健但估值不低",
        research_priority="medium",
        business_model="消费品",
        financial_metrics=[],
        strengths=[],
        risks=[],
        governance_and_accounting=[],
        valuation_view="目标价需复核",
        target_price_status="resolved",
        target_price_low=100,
        target_price_high=120,
        undervaluation_hypotheses=[],
        value_trap_risks=[],
        catalysts=[],
        scenarios=[],
        verification_checklist=[],
        missing_information=[],
        disclaimer="仅研究用途",
    )


def test_role_prompts_are_distinct() -> None:
    technical = role_system_prompt("technical", "{}")
    risk = role_system_prompt("risk", "{}")
    cross = crosscheck_system_prompt("{}")
    assert "价格、成交量" in technical
    assert "证伪路径" in risk
    assert "交叉对账" in cross


def test_multi_role_review_runs_three_roles_and_crosscheck() -> None:
    client = FakeClient()
    security = SecurityCandidate(market="A", code="600519", symbol="600519.SH", name="测试公司")
    market = MarketSnapshot(symbol=security.symbol, currency="CNY", as_of="2026-12-01")
    review = client.multi_role_review(security, "材料", market, _report())
    assert review.technical.role == "technical"
    assert review.fundamental.role == "fundamental"
    assert review.risk.role == "risk"
    assert review.cross_check.resolution == "hold target range"
