from __future__ import annotations

import io
import re
from dataclasses import dataclass

from pypdf import PdfReader

from stock_agent.observability import EventSink, emit_event

KEYWORDS = {
    "财务": 5,
    "收入": 4,
    "营收": 4,
    "利润": 4,
    "现金流": 5,
    "毛利": 4,
    "资产负债": 5,
    "应收": 3,
    "存货": 3,
    "减值": 4,
    "审计": 5,
    "风险": 4,
    "管理层讨论": 5,
    "关联交易": 4,
    "revenue": 4,
    "profit": 4,
    "cash flow": 5,
    "balance sheet": 5,
    "impairment": 4,
    "audit": 5,
    "risk": 4,
    "management discussion": 5,
}


@dataclass(frozen=True)
class ReportPage:
    page: int
    text: str
    score: int


def _clean(text: str) -> str:
    text = text.replace("\x00", " ")
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def score_page(text: str) -> int:
    lowered = text.lower()
    return sum(weight * lowered.count(keyword) for keyword, weight in KEYWORDS.items())


def read_pdf(pdf_bytes: bytes) -> list[ReportPage]:
    reader = PdfReader(io.BytesIO(pdf_bytes))
    pages: list[ReportPage] = []
    for index, page in enumerate(reader.pages, start=1):
        text = _clean(page.extract_text() or "")
        if text:
            pages.append(ReportPage(index, text, score_page(text)))
    if not pages:
        raise ValueError("PDF 中没有可提取文本；扫描版文件需要先做 OCR。")
    return pages


def build_report_context(
    pages: list[ReportPage],
    max_chars: int = 80_000,
    event_sink: EventSink | None = None,
    document_id: str = "",
) -> str:
    if max_chars < 1:
        raise ValueError("max_chars must be positive")
    first = pages[:8]
    ranked = sorted(pages[8:], key=lambda page: (page.score, len(page.text)), reverse=True)
    selected = {page.page: page for page in first}
    used = sum(len(page.text) for page in first)
    for page in ranked:
        if used >= max_chars:
            break
        selected[page.page] = page
        used += len(page.text)

    blocks: list[str] = []
    included_pages: list[int] = []
    body_was_truncated = False
    remaining = max_chars
    for page in sorted(selected.values(), key=lambda item: item.page):
        header = f"\n\n--- PDF PAGE {page.page} ---\n"
        allowance = remaining - len(header)
        if allowance <= 0:
            break
        body = page.text[:allowance]
        body_was_truncated = body_was_truncated or len(body) < len(page.text)
        blocks.append(header + body)
        included_pages.append(page.page)
        remaining -= len(header) + len(body)
    context = "".join(blocks)
    emit_event(
        event_sink,
        "context_selection",
        "report_pages",
        document_id=document_id,
        selected_pages=included_pages,
        included_chars=len(context),
        max_chars=max_chars,
        truncated=len(included_pages) < len(pages) or body_was_truncated,
    )
    return context
