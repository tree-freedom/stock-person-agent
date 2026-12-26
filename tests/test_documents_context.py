"""材料预算：给模型的上下文必须被压住，否则模型思考几分钟后被网关断流。"""

from __future__ import annotations

import pytest

from stock_agent.database import Document
from stock_agent.documents import research_context


def _doc(doc_type: str, size: int, title: str = "", index: int = 0) -> Document:
    return Document(
        security_id=1,
        doc_type=doc_type,
        title=title or f"{doc_type}-{index}",
        source_url=f"https://example.com/{doc_type}/{index}",
        text_content="甲" * size,
        published_at=None,
    )


def test_context_respects_total_budget() -> None:
    documents = [_doc("annual_report", 35_000, index=1)] + [
        _doc("announcement", 30_000, title="重大合同公告", index=i) for i in range(8)
    ]

    context = research_context(documents, max_chars=34_000)

    assert len(context) <= 34_000 + 200  # 允许末尾说明文字
    assert "=== DOCUMENT" in context


def test_single_document_is_capped_by_type() -> None:
    context = research_context([_doc("annual_report", 35_000)], max_chars=100_000)

    # 年报单份上限 16000 字，剩下的不塞给模型
    assert context.count("甲") == 16_000
    assert "只保留了开头部分" in context


def test_only_latest_annual_and_one_interim_are_used() -> None:
    documents = [
        _doc("annual_report", 1_000, index=1),
        _doc("annual_report", 1_000, index=2),
        _doc("interim_report", 1_000, index=3),
        _doc("quarterly_report", 1_000, index=4),
    ]

    context = research_context(documents, max_chars=100_000)

    assert context.count("=== DOCUMENT") == 2
    assert "annual_report-1" in context
    assert "annual_report-2" not in context


def test_no_usable_text_raises() -> None:
    with pytest.raises(ValueError):
        research_context([_doc("announcement", 0, title="无正文公告")])
