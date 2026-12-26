"""文档类型判定。

判错的后果不是"少一个标签"，而是真材料挤不进上下文：年报名额只留一份，
被半年报摘要或港交所派发通知函占掉，模型这一轮就看不到年报。
"""

from __future__ import annotations

from stock_agent.doc_types import classify_document, classify_title, is_distribution_form


def test_half_year_report_is_not_an_annual_report() -> None:
    # "2026年半年度报告"里就含"年度报告"，先判年报会把所有半年报塞进年报名额
    assert classify_title("贵州茅台:贵州茅台2026年半年度报告") == "interim_report"
    assert classify_title("INTERIM REPORT 2026") == "interim_report"


def test_real_annual_report_is_recognised() -> None:
    assert classify_title("贵州茅台:贵州茅台2025年年度报告") == "annual_report"
    assert classify_title("ANNUAL REPORT 2025") == "annual_report"


def test_summary_and_accessories_do_not_take_the_annual_slot() -> None:
    assert classify_title("贵州茅台:贵州茅台2026年半年度报告摘要") == "announcement"
    assert classify_title("平安银行:2023年年度报告补充公告") == "announcement"
    assert classify_title("平安银行:半年报董事会决议公告") == "announcement"
    assert classify_title("贵州茅台:贵州茅台2025年度审计委员会履职情况报告") == "announcement"


def test_hkex_distribution_form_is_not_the_report_itself() -> None:
    title = (
        "Notification Letter and Reply Form to Non-registered Shareholders - "
        "Notice of Publication of Annual Report 2025 and other documents"
    )
    assert classify_title(title) == "announcement"
    assert is_distribution_form(title)


def test_hkex_category_wins_over_title() -> None:
    # 港交所自己标的文档大类，比标题可靠
    assert (
        classify_document(
            "ANNUAL REPORT 2025",
            "Financial Statements/ESG Information - [Annual Report]",
        )
        == "annual_report"
    )
    assert (
        classify_document(
            "INTERIM REPORT 2026",
            "Financial Statements/ESG Information - [Interim/Half-Year Report]",
        )
        == "interim_report"
    )
    assert classify_document("2025年年度报告") == "annual_report"


def test_quarterly_report() -> None:
    assert classify_title("贵州茅台:贵州茅台2026年第三季度报告") == "quarterly_report"
    assert classify_title("平安银行:2026年三季度报告") == "quarterly_report"


def test_plain_announcement_stays_announcement() -> None:
    assert classify_title("Monthly Return of Equity Issuer on Movements in Securities") == (
        "announcement"
    )
    assert classify_title("关于股份回购的公告") == "announcement"


def test_empty_title_is_unknown() -> None:
    assert classify_title("") == "unknown"
