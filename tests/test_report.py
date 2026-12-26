from stock_agent.report import ReportPage, build_report_context, score_page


def test_financial_page_scores_higher_than_generic_page() -> None:
    assert score_page("收入 利润 现金流 风险 审计") > score_page("公司发展历程和员工活动")


def test_context_keeps_page_markers_and_budget() -> None:
    pages = [
        ReportPage(page=1, text="封面", score=0),
        ReportPage(page=2, text="收入与利润 " * 50, score=10),
        ReportPage(page=3, text="风险与现金流 " * 50, score=20),
    ]
    context = build_report_context(pages, max_chars=300)
    assert "PDF PAGE 1" in context
    assert len(context) <= 300


def test_context_rejects_invalid_budget() -> None:
    try:
        build_report_context([], max_chars=0)
    except ValueError as exc:
        assert "positive" in str(exc)
    else:
        raise AssertionError("expected ValueError")
