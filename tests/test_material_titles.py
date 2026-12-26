"""港股业绩公告为什么进不了库：关键词表和实际标题对不上。

线上表现：腾讯、长和的业绩公告标题都在库里，正文是空的——关键词表只写了
"results announcement"，HKEX 实际标题是 "RESULTS FOR THE YEAR ENDED ..."、
"ANNOUNCEMENT OF RESULTS\nFOR THE SIX MONTHS ..."，一条都命不中，于是系统
判定"不重要"不下载 PDF，模型拿不到盈利数据，目标价自然算不出来。
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from stock_agent import documents as documents_module
from stock_agent.config import Settings
from stock_agent.database import Base, Document, Security
from stock_agent.documents import backfill_material_text, is_material_title


@pytest.mark.parametrize(
    "title",
    [
        "RESULTS FOR THE YEAR ENDED 31 DECEMBER 2025",
        "UNAUDITED RESULTS FOR THE SIX MONTHS ENDED 30 JUNE 2026",
        "ANNOUNCEMENT OF THE RESULTS FOR THE THREE AND NINE MONTHS ENDED 30 SEP",
        "ANNOUNCEMENT OF RESULTS\nFOR THE SIX MONTHS ENDED JUNE 30, 2026",
        "INTERIM RESULTS FOR 2026",
        "ANNOUNCEMENT OF ANNUAL RESULTS FOR THE YEAR ENDED 31 DECEMBER 2025",
        "Announcement of Unaudited Interim Results for the Six Months Ended 30 June 2026",
        "BUSINESS UPDATE IN RELATION TO THE NET PROFIT FOR THE FULL YEAR ENDED 31 DECEMBER 2025",
    ],
)
def test_hk_results_titles_are_material(title: str) -> None:
    assert is_material_title(title) is True


@pytest.mark.parametrize(
    "title",
    [
        "MONTHLY RETURN OF EQUITY ISSUER ON MOVEMENTS",
        "Next Day Disclosure Return",
        "POLL RESULTS OF THE ANNUAL GENERAL MEETING HELD ON 9 JUNE 2026",
        "2025 Environmental, Social and Governance Report",
    ],
)
def test_routine_filings_are_not_material(title: str) -> None:
    # 例行文件不是重大公告：补进来只会变成噪音
    assert is_material_title(title) is False


def _session() -> Session:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()


def _security(session: Session) -> Security:
    security = Security(market="HK", code="00700", symbol="00700.HK", name="腾讯控股")
    session.add(security)
    session.commit()
    return security


def _doc(
    session: Session,
    security: Security,
    title: str,
    text: str | None,
    local_path: str | None = None,
) -> Document:
    doc = Document(
        security_id=security.id,
        doc_type="announcement",
        title=title,
        published_at="2026-11-18",
        source_name="HKEXnews",
        source_url=f"https://example.invalid/{abs(hash(title))}.pdf",
        local_path=local_path,
        text_content=text,
    )
    session.add(doc)
    session.commit()
    return doc


def test_backfill_fills_material_announcement(monkeypatch) -> None:
    session = _session()
    security = _security(session)
    doc = _doc(session, security, "RESULTS FOR THE YEAR ENDED 31 DECEMBER 2025", None)

    monkeypatch.setattr(
        documents_module,
        "_download",
        lambda item, settings, symbol: ("/tmp/x.pdf", "sha", b"%PDF-1.4 fake"),
    )
    monkeypatch.setattr(documents_module, "read_pdf", lambda content: ["page"])
    monkeypatch.setattr(
        documents_module,
        "build_report_context",
        lambda pages, max_chars=0: "净利润 1234 百万元",
    )

    filled, warnings = backfill_material_text(session, Settings(), security)

    assert filled == 1
    assert warnings == []
    session.refresh(doc)
    assert doc.text_content == "净利润 1234 百万元"


def test_backfill_skips_routine_filing(monkeypatch) -> None:
    session = _session()
    security = _security(session)
    _doc(session, security, "MONTHLY RETURN OF EQUITY ISSUER ON MOVEMENTS", None)

    def boom(*args, **kwargs):
        raise AssertionError("例行文件不该触发下载")

    monkeypatch.setattr(documents_module, "_download", boom)

    filled, warnings = backfill_material_text(session, Settings(), security)

    assert filled == 0
    assert warnings == []


def test_backfill_survives_unreadable_pdf(monkeypatch) -> None:
    session = _session()
    security = _security(session)
    _doc(session, security, "RESULTS FOR THE YEAR ENDED 31 DECEMBER 2025", None)

    monkeypatch.setattr(
        documents_module,
        "_download",
        lambda item, settings, symbol: ("/tmp/x.pdf", "sha", b"%PDF-1.4 fake"),
    )

    def boom(content):
        raise ValueError("PDF 中没有可提取文本；扫描版文件需要先做 OCR。")

    monkeypatch.setattr(documents_module, "read_pdf", boom)

    filled, warnings = backfill_material_text(session, Settings(), security)

    # 扫描版只跳过这一份，不能把整轮打断
    assert filled == 0
    assert len(warnings) == 1


def test_backfill_skips_pdf_already_downloaded(monkeypatch) -> None:
    # 采集时已经下过、只是解析不出正文的扫描件：重下还是同样结果，不该再拉一遍
    session = _session()
    security = _security(session)
    doc = _doc(
        session,
        security,
        "RESULTS FOR THE YEAR ENDED 31 DECEMBER 2025",
        None,
        local_path="/data/documents/00700_HK/2026-11-18_abc123.pdf",
    )

    def boom(*args, **kwargs):
        raise AssertionError("已经下过的扫描件不该重复下载")

    monkeypatch.setattr(documents_module, "_download", boom)

    filled, warnings = backfill_material_text(session, Settings(), security)

    assert filled == 0
    assert warnings == []
    session.refresh(doc)
    assert doc.text_content is None


def test_backfill_does_not_redownload_after_scan_failure(monkeypatch) -> None:
    # 自己下到、解析失败的扫描件也要记下 local_path，否则每轮都重拉
    session = _session()
    security = _security(session)
    doc = _doc(session, security, "RESULTS FOR THE YEAR ENDED 31 DECEMBER 2025", None)

    calls: list[str] = []

    def fake_download(item, settings, symbol):
        calls.append(item.title)
        return "/tmp/x.pdf", "sha", b"%PDF-1.4 fake"

    monkeypatch.setattr(documents_module, "_download", fake_download)

    def boom(content):
        raise ValueError("PDF 中没有可提取文本；扫描版文件需要先做 OCR。")

    monkeypatch.setattr(documents_module, "read_pdf", boom)

    filled, _ = backfill_material_text(session, Settings(), security)
    assert filled == 0
    assert len(calls) == 1
    session.refresh(doc)
    assert doc.local_path == "/tmp/x.pdf"

    filled, warnings = backfill_material_text(session, Settings(), security)
    assert filled == 0
    assert warnings == []
    assert len(calls) == 1


def test_backfill_retries_corrupted_pdf(monkeypatch) -> None:
    # 文件坏了（下载被截断）不是扫描版：不能永久标记，下轮还得重试
    from pypdf.errors import PdfStreamError

    session = _session()
    security = _security(session)
    doc = _doc(session, security, "RESULTS FOR THE YEAR ENDED 31 DECEMBER 2025", None)

    calls: list[str] = []

    def fake_download(item, settings, symbol):
        calls.append(item.title)
        return "/tmp/x.pdf", "sha", b"%PDF-1.4 fake"

    def boom(content):
        raise PdfStreamError("Stream has ended unexpectedly")

    monkeypatch.setattr(documents_module, "_download", fake_download)
    monkeypatch.setattr(documents_module, "read_pdf", boom)

    filled, warnings = backfill_material_text(session, Settings(), security)
    assert filled == 0
    assert len(warnings) == 1
    session.refresh(doc)
    assert doc.local_path is None

    backfill_material_text(session, Settings(), security)
    assert len(calls) == 2
