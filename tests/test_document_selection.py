"""选材：按类型直取，不按"最新 N 份"的名次。

实测单只港股四年有 692 份公告，最新年报排在第 116 名——按名次取，
材料躺在库里也进不了模型。
"""

from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from stock_agent.database import Base, Document, Security
from stock_agent.documents import select_core_documents


def _session() -> Session:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()


def _add(
    session: Session,
    security: Security,
    doc_type: str,
    title: str,
    published_at: str,
    text: str | None = "正文内容",
    index: int = 0,
) -> Document:
    document = Document(
        security_id=security.id,
        doc_type=doc_type,
        title=title,
        published_at=published_at,
        source_name="test",
        source_url=f"https://example.com/{index}",
        text_content=text,
    )
    session.add(document)
    return document


def test_annual_report_beyond_the_latest_documents_is_still_selected() -> None:
    session = _session()
    security = Security(market="HK", code="00700", symbol="00700.HK", name="腾讯控股")
    session.add(security)
    session.commit()
    # 120 条公告排在前面，年报排在最后（名次 121）
    for index in range(120):
        _add(
            session,
            security,
            "announcement",
            f"Monthly Return of Equity Issuer {index}",
            f"2026-05-{(index % 28) + 1:02d}",
            index=index,
        )
    # 库里存的是 announcement（按老规则判的类型），标题才是年报
    annual = _add(session, security, "announcement", "ANNUAL REPORT 2025", "2026-04-09", index=900)
    session.commit()

    selected = select_core_documents(session, security.id)

    assert [doc.id for doc in selected] == [annual.id]


def test_half_year_report_takes_the_interim_slot_even_when_stored_as_annual() -> None:
    session = _session()
    security = Security(market="A", code="600519", symbol="600519.SH", name="贵州茅台")
    session.add(security)
    session.commit()
    annual = _add(
        session, security, "annual_report", "贵州茅台2025年年度报告", "2026-03-21", index=1
    )
    # 库里存成 annual_report，实际是半年报
    interim = _add(
        session, security, "annual_report", "贵州茅台2026年半年度报告", "2026-08-15", index=2
    )
    session.commit()

    selected = select_core_documents(session, security.id)

    assert [doc.id for doc in selected] == [annual.id, interim.id]


def test_distribution_form_does_not_take_the_annual_slot() -> None:
    session = _session()
    security = Security(market="HK", code="02319", symbol="02319.HK", name="蒙牛乳业")
    session.add(security)
    session.commit()
    letter = _add(
        session,
        security,
        "annual_report",
        "Notification Letter and Reply Form to Non-registered Shareholders - "
        "Notice of Publication of Annual Report 2025 and other documents",
        "2026-04-27",
        index=1,
    )
    real = _add(session, security, "announcement", "ANNUAL REPORT 2025", "2026-04-27", index=2)
    session.commit()

    selected = select_core_documents(session, security.id)

    assert [doc.id for doc in selected] == [real.id]
    assert letter.id not in {doc.id for doc in selected}


def test_main_version_wins_over_the_english_one() -> None:
    session = _session()
    security = Security(market="A", code="600519", symbol="600519.SH", name="贵州茅台")
    session.add(security)
    session.commit()
    chinese = _add(
        session, security, "annual_report", "贵州茅台2025年年度报告", "2026-04-17", index=1
    )
    # 英文版更新，却不是主本
    english = _add(
        session,
        security,
        "annual_report",
        "贵州茅台2025年年度报告(英文版)",
        "2026-04-20",
        index=2,
    )
    session.commit()

    selected = select_core_documents(session, security.id)

    assert [doc.id for doc in selected] == [chinese.id]
    assert english.id not in {doc.id for doc in selected}


def test_documents_without_text_are_not_selected() -> None:
    session = _session()
    security = Security(market="HK", code="00700", symbol="00700.HK", name="腾讯控股")
    session.add(security)
    session.commit()
    _add(session, security, "annual_report", "ANNUAL REPORT 2025", "2026-04-09", text=None)
    session.commit()

    assert select_core_documents(session, security.id) == []


def test_material_announcements_are_picked_and_accessories_are_not() -> None:
    session = _session()
    security = Security(market="A", code="600519", symbol="600519.SH", name="贵州茅台")
    session.add(security)
    session.commit()
    _add(session, security, "annual_report", "贵州茅台2025年年度报告", "2026-03-21", index=1)
    material = _add(
        session,
        security,
        "announcement",
        "贵州茅台:贵州茅台关于回购股份实施进展的公告",
        "2026-05-08",
        index=2,
    )
    # 摘要：正本已经在上下文里了，不该再占一个名额
    _add(
        session,
        security,
        "announcement",
        "贵州茅台:贵州茅台2025年年度报告摘要",
        "2026-04-17",
        index=3,
    )
    session.commit()

    selected = select_core_documents(session, security.id)

    assert material.id in {doc.id for doc in selected}
    assert all("摘要" not in doc.title for doc in selected)
