"""入库去重：同一批里出现两次同 URL，不能把整轮研究拖垮。

实际遇到过的故障（长和 00001.HK 连续多轮"上次研究未跑完，可重试"、documents 表 0 行）：
HKEXnews 有若干公告的 FILE_LINK 是共享的 "Documents on Display" 索引页，
四年窗口里出现两条 → 第二次 INSERT 撞 `documents.source_url` 唯一约束 → 整批
commit 回滚。会话是 `autoflush=False`，所以「先查有没有」这一步看不见本批里
刚 add 还没提交的行，必须自己去重。
"""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from stock_agent import documents as documents_module
from stock_agent.config import Settings
from stock_agent.database import Base, Document, Security
from stock_agent.documents import collect_documents
from stock_agent.sources.disclosures import DisclosureItem


def _session() -> Session:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    # 和生产一致：SessionLocal 就是 autoflush=False
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()


def _security(session: Session) -> Security:
    security = Security(market="HK", code="00001", symbol="00001.HK", name="长和")
    session.add(security)
    session.commit()
    return security


def _item(url: str, title: str = "Monthly Return of Equity Issuer") -> DisclosureItem:
    return DisclosureItem(
        title=title,
        published_at="2024-09-24",
        source_name="HKEXnews",
        source_url=url,
        doc_type="announcement",
    )


def test_same_url_in_one_batch_is_stored_once(monkeypatch) -> None:
    session = _session()
    security = _security(session)
    shared = "https://www1.hkexnews.hk/listedco/listconews/sehk/dod/en.html"
    monkeypatch.setattr(
        documents_module,
        "list_disclosures",
        lambda candidate, since: [
            _item(shared, "MAJOR TRANSACTIONS - JOINT VENTURE IN THE UK"),
            _item(shared, "DISPOSAL OF UK POWER NETWORKS"),
            _item("https://www1.hkexnews.hk/listedco/listconews/sehk/2024/0924/a.pdf"),
        ],
    )

    created, warnings = collect_documents(session, Settings(), security, date(2024, 1, 1))

    assert warnings == []
    assert len(created) == 2
    urls = session.scalars(select(Document.source_url)).all()
    assert sorted(urls) == sorted(
        [
            shared,
            "https://www1.hkexnews.hk/listedco/listconews/sehk/2024/0924/a.pdf",
        ]
    )


def test_disclosure_source_failure_degrades_to_warning(monkeypatch) -> None:
    """公告源挂掉不该让整只研究失败。

    行情和财报都是降级处理，只有公告源不是——港交所一限流，整只港股的研究
    就断在第一步。公告是锦上添花，取不到就少一份材料。
    """
    session = _session()
    security = _security(session)

    def boom(candidate, since):
        raise ValueError("HKEXnews 股票检索接口返回空内容")

    monkeypatch.setattr(documents_module, "list_disclosures", boom)

    created, warnings = collect_documents(session, Settings(), security, date(2024, 1, 1))

    assert created == []
    assert len(warnings) == 1
    assert "公告源" in warnings[0]
    # 不能留下半截数据
    assert session.scalars(select(Document)).all() == []


def test_second_run_does_not_duplicate_existing_rows(monkeypatch) -> None:
    session = _session()
    security = _security(session)
    url = "https://www1.hkexnews.hk/listedco/listconews/sehk/2024/0924/a.pdf"
    monkeypatch.setattr(
        documents_module,
        "list_disclosures",
        lambda candidate, since: [_item(url)],
    )

    first, _ = collect_documents(session, Settings(), security, date(2024, 1, 1))
    second, _ = collect_documents(session, Settings(), security, date(2024, 1, 1))

    assert len(first) == 1
    assert second == []
    assert len(session.scalars(select(Document)).all()) == 1


class _DripResponse:
    """模拟"滴流"响应：连接不断、每 chunk 间隔很短，但总量永远到不了头。

    requests 的 timeout 是单次 socket 读的超时，这种响应永远不会触发它——
    港股研究曾在处理第 75 份年报时卡住，线程全 sleep、CPU 0%。
    """

    def __init__(self, chunks: int, delay: float = 0.05) -> None:
        self.chunks = chunks
        self.delay = delay
        self.closed = False

    def __enter__(self) -> _DripResponse:
        return self

    def __exit__(self, *args) -> None:
        self.closed = True

    def raise_for_status(self) -> None: ...

    def iter_content(self, size: int):
        import time

        for _ in range(self.chunks):
            time.sleep(self.delay)
            yield b"%PDF-1.7 " + b"0" * size


class _BulkResponse:
    """模拟一个正常速度的大文件：连接不断、每次给足一个 chunk。"""

    def __init__(self, chunks: int) -> None:
        self.chunks = chunks

    def __enter__(self) -> _BulkResponse:
        return self

    def __exit__(self, *args) -> None: ...

    def raise_for_status(self) -> None: ...

    def iter_content(self, size: int):
        for _ in range(self.chunks):
            yield b"%PDF-1.7 " + b"0" * size


def test_download_rejects_file_over_size_cap(monkeypatch) -> None:
    # 上限现在是常量 MAX_DOCUMENT_BYTES，不再写死 40MB：压到 2MB 验证它真的生效
    monkeypatch.setattr(documents_module, "MAX_DOCUMENT_BYTES", 2 * 1024 * 1024)
    monkeypatch.setattr(
        documents_module.requests,
        "get",
        lambda *a, **kw: _BulkResponse(chunks=60),
    )

    with pytest.raises(ValueError) as excinfo:
        documents_module._download(_item("https://example.com/x.pdf"), Settings(), "00001.HK")
    assert "2MB" in str(excinfo.value)


def test_download_gives_up_after_wall_clock_budget(monkeypatch) -> None:
    import time as _time

    from stock_agent import documents as documents_module

    # 把预算压到 0.2 秒，让测试不用真等 90 秒
    monkeypatch.setattr(documents_module, "DOWNLOAD_BUDGET_SECONDS", 0.2)
    monkeypatch.setattr(
        documents_module.requests,
        "get",
        lambda *a, **kw: _DripResponse(chunks=400, delay=0.01),
    )

    started = _time.monotonic()
    with pytest.raises(TimeoutError) as excinfo:
        documents_module._download(_item("https://example.com/x.pdf"), Settings(), "00001.HK")
    assert "跳" in str(excinfo.value)
    assert _time.monotonic() - started < 5
