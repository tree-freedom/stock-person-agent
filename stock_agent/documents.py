from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from datetime import date

import requests
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stock_agent.config import Settings
from stock_agent.database import Document, Security
from stock_agent.doc_types import (
    ACCESSORY_MATERIAL_EXCLUDED,
    classify_title,
    is_distribution_form,
    is_version_variant,
)
from stock_agent.models import SecurityCandidate
from stock_agent.observability import EventSink, emit_event
from stock_agent.report import build_report_context, read_pdf
from stock_agent.repository import find_document_by_url
from stock_agent.sources.disclosures import DisclosureItem, list_disclosures

MATERIAL_KEYWORDS = (
    "年度报告",
    "半年度报告",
    "季度报告",
    "业绩预告",
    "业绩快报",
    "盈利预警",
    "回购",
    "增持",
    "减持",
    "分红",
    "股息",
    "重大合同",
    "收购",
    "出售",
    "重组",
    "停牌",
    "复牌",
    "处罚",
    "调查",
    "诉讼",
    "违约",
    "审计",
    "annual report",
    "interim report",
    "profit warning",
    "results announcement",
    # 港交所的业绩公告标题是这些写法，和 "results announcement" 完全对不上，
    # 一条都命不中 → 系统当成不重要 → 不下载 PDF → 库里只有标题没有正文
    # → 模型拿不到盈利数据 → 算不出目标价。
    "results for the",  # RESULTS FOR THE YEAR ENDED / FOR THE SIX MONTHS ENDED
    "announcement of results",  # ANNOUNCEMENT OF RESULTS FOR THE SIX MONTHS
    "interim results",
    "annual results",
    "unaudited results",
    "preliminary results",
    "profit for the full year",  # BUSINESS UPDATE ... NET PROFIT FOR THE FULL YEAR ENDED
    "repurchase",
    "dividend",
    "inside information",
)

# 连续这么多份下载失败/超时，就认为数据源在限流，止损继续
MAX_CONSECUTIVE_DOWNLOAD_FAILURES = 3
# 单份材料的下载总预算（秒）。requests 的 timeout 只管"单次 socket 读"，
# 遇到滴流响应永远不触发，必须另按墙钟时间兜一层。
# 90 → 180：源限流时实测只有 0.6MB/s，87MB 的公告要 140 秒，90 秒会先撞上。
# 代价是滴流响应现在要耗满 180 秒才放弃（原来 90 秒），连续 3 份就是 9 分钟。
DOWNLOAD_BUDGET_SECONDS = 180
REPORT_DOWNLOAD_BUDGET_SECONDS = 240
# 单份材料的大小上限。线上实测最大的一份是伊利 2025 年度审计报告 87.3MB，
# 100MB 留了 15% 余量。_download 是先攒 chunk 再 join，峰值内存约为文件大小的
# 2 倍（100MB → 200MB），容器没设内存上限、批量研究并发默认 1，够用。
MAX_DOCUMENT_BYTES = 100 * 1024 * 1024


def is_material_title(title: str) -> bool:
    # 港交所标题里常带换行（ANNOUNCEMENT OF RESULTS 换行 FOR THE SIX MONTHS），
    # 不先把空白折成单空格，子串匹配会漏掉整条业绩公告。
    lowered = " ".join(title.lower().split())
    # 派发函不是公司披露的内容本身：标题里带着 "Annual Report"，
    # 不排掉会被当成重大公告，白占一个材料名额。
    if is_distribution_form(title):
        return False
    # 附件（摘要、董事会决议、审计委员会报告…）的正本已经在上下文里了。
    if any(word in lowered for word in ACCESSORY_MATERIAL_EXCLUDED):
        return False
    return any(keyword.lower() in lowered for keyword in MATERIAL_KEYWORDS)


def _download(item: DisclosureItem, settings: Settings, symbol: str) -> tuple[str, str, bytes]:
    """下载一份材料，并且必须能返回。

    ``timeout`` 是"单次 socket 读"的超时，不是总时长：港交所被连续拉几十份之后
    会变成慢慢吐字节（实测容器里 13MB 的年报能一直卡在 read 里，全场 CPU 0%、
    线程全 sleep），这种"滴流"永远不会触发读取超时，整轮研究就挂在这一份上——
    页面显示"第 75/100 份"然后一直不动。所以自己按墙钟时间卡一个总预算，
    超了就抛出去，由调用方记一条 warning 跳过这份。
    """
    budget = (
        REPORT_DOWNLOAD_BUDGET_SECONDS
        if item.doc_type in ("annual_report", "interim_report")
        else DOWNLOAD_BUDGET_SECONDS
    )
    deadline = time.monotonic() + budget
    chunks: list[bytes] = []
    received = 0
    with requests.get(
        item.source_url,
        headers={"User-Agent": "Mozilla/5.0", "Referer": item.source_url},
        timeout=(10, 20),
        stream=True,
    ) as response:
        response.raise_for_status()
        for chunk in response.iter_content(64 * 1024):
            received += len(chunk)
            if received > MAX_DOCUMENT_BYTES:
                raise ValueError(
                    f"公告文件超过 {MAX_DOCUMENT_BYTES // 1024 // 1024}MB 安全限制"
                )
            chunks.append(chunk)
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"下载超过 {budget} 秒仍未完成（已收 {received // 1024} KB），已跳过"
                )
    content = b"".join(chunks)
    digest = hashlib.sha256(content).hexdigest()
    suffix = ".pdf" if content[:4] == b"%PDF" else ".bin"
    folder = settings.document_dir / symbol.replace(".", "_")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{item.published_at}_{digest[:12]}{suffix}"
    if not path.exists():
        path.write_bytes(content)
    return str(path), digest, content


def collect_documents(
    session: Session,
    settings: Settings,
    security: Security,
    since: date,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> tuple[list[Document], list[str]]:
    candidate = SecurityCandidate(
        market=security.market,
        code=security.code,
        symbol=security.symbol,
        name=security.name,
        industry=security.industry,
        sector_template=security.sector_template,
    )
    try:
        items = list_disclosures(candidate, since)
    except Exception as exc:  # noqa: BLE001 - 公告源挂了不该让整只研究失败
        # 公告是锦上添花：取不到就少一份材料。行情和财报都是这么降级的，
        # 以前公告源不是——港交所一限流，整只港股的研究就断在第一步。
        return [], [f"公告源取数失败，本轮没有公告材料：{exc}"]
    created: list[Document] = []
    warnings: list[str] = []
    total = len(items)
    # 会话是 autoflush=False：本批已经 add 但还没 commit 的 Document 查不出来，
    # 同一批里出现两次同 URL 就会在 commit 时撞 documents.source_url 的唯一约束，
    # 整批回滚——港股长和就是这么一份材料都没存下的。本批自己去重，别指望 SQL。
    seen_urls: set[str] = set()
    # 连续下载失败就收手：数据源限流时每份都要耗满预算，100 份能磨掉几小时。
    # 已经拿到的材料够写研究了，先把这一轮跑完，比一直卡在"第 N 份"有用。
    consecutive_failures = 0
    for index, item in enumerate(items, start=1):
        # 下载+解析是整条研究里最慢也最安静的一段（几十份 PDF），
        # 逐份回报进度，页面才不会几分钟毫无动静。
        if on_progress is not None:
            on_progress(index, total, item.title)
        if item.source_url in seen_urls:
            continue
        seen_urls.add(item.source_url)
        if find_document_by_url(session, item.source_url):
            continue
        local_path = None
        sha256 = None
        text_content = None
        if item.doc_type != "announcement" or is_material_title(item.title):
            try:
                local_path, sha256, content = _download(item, settings, security.symbol)
                if content[:4] == b"%PDF":
                    pages = read_pdf(content)
                    cap = 35_000 if item.doc_type != "announcement" else 12_000
                    text_content = build_report_context(pages, max_chars=cap)
                consecutive_failures = 0
            except Exception as exc:
                warnings.append(f"{item.title}: {exc}")
                consecutive_failures += 1
                if consecutive_failures >= MAX_CONSECUTIVE_DOWNLOAD_FAILURES:
                    warnings.append(
                        f"连续 {consecutive_failures} 份材料下载失败，提前结束本轮收集"
                        "（数据源可能限流），先用已下载的材料做研究"
                    )
                    break
        document = Document(
            security_id=security.id,
            doc_type=item.doc_type,
            title=item.title,
            published_at=item.published_at,
            source_name=item.source_name,
            source_url=item.source_url,
            local_path=local_path,
            sha256=sha256,
            text_content=text_content,
        )
        session.add(document)
        created.append(document)
    session.commit()
    for document in created:
        session.refresh(document)
    return created, warnings


def backfill_material_text(
    session: Session, settings: Settings, security: Security, limit: int = 8
) -> tuple[int, list[str]]:
    """给已入库但正文为空的重大公告补下载。

    关键词表漏掉的业绩类公告就停在这种状态：库里只有标题和链接，PDF 从没下过。
    采集时按 URL 跳过已存在的记录，所以光改关键词表补不回历史数据，得单独补一轮。
    """
    rows = list(
        session.scalars(
            select(Document)
            .where(
                Document.security_id == security.id,
                Document.doc_type == "announcement",
                (Document.text_content.is_(None)) | (Document.text_content == ""),
            )
            .order_by(Document.published_at.desc())
        )
        .all()
    )
    filled = 0
    # 下到了却解析不出正文的（扫描版 / 压根不是 PDF），把 local_path 记进库，
    # 下一轮就不再重下。不记的话每轮都要把这些文件重新拉一遍：线上那 20 份
    # 盖章扫描的审计报告动辄 30MB，实测加起来一轮要 3 分钟以上。
    marked = 0
    warnings: list[str] = []
    for doc in rows:
        if filled >= limit:
            break
        if not is_material_title(doc.title):
            continue
        # 采集时已经下过、只是没解析出正文的：重下还是同样的结果，直接跳过。
        if doc.local_path:
            continue
        item = DisclosureItem(
            title=doc.title,
            published_at=doc.published_at,
            source_name=doc.source_name,
            source_url=doc.source_url,
            doc_type=doc.doc_type,
        )
        try:
            local_path, sha256, content = _download(item, settings, security.symbol)
        except Exception as exc:  # noqa: BLE001 - 单份下不到就跳过，不拖住整轮
            warnings.append(f"{doc.title}: {exc}")
            continue
        if content[:4] != b"%PDF":
            doc.local_path = local_path
            doc.sha256 = sha256
            marked += 1
            continue
        try:
            # 扫描版 PDF 没有可提取文本，read_pdf 会抛：这份就跳过，别把整轮打断
            pages = read_pdf(content)
            text_content = build_report_context(pages, max_chars=12_000)
        except Exception as exc:  # noqa: BLE001 - 单份解析不了就跳过，不拖住整轮
            warnings.append(f"{doc.title}: {exc}")
            # 只有"读出来了但一个字都没有"（read_pdf 自己抛的 ValueError，即扫描版）
            # 才值得永久标记：重下还是没文本。pypdf 的 PdfReadError / PdfStreamError
            # 是文件本身坏了（下载被截断之类），下轮重试还有机会，别把它焊死。
            if isinstance(exc, ValueError):
                doc.local_path = local_path
                doc.sha256 = sha256
                marked += 1
            continue
        doc.text_content = text_content
        doc.local_path = local_path
        doc.sha256 = sha256
        filled += 1
    if filled or marked:
        session.commit()
    return filled, warnings


def effective_doc_type(doc: Document) -> str:
    """按标题判定文档类型；标题判不出来才用入库时记的类型。

    库里存的老类型是按老规则判的（半年报被判成年报、摘要被判成年报、
    港交所派发函被判成年报），取材时不能信它——不然真年报永远挤不进来。
    """
    guessed = classify_title(doc.title)
    if guessed == "unknown":
        return doc.doc_type
    return guessed


def select_core_documents(
    session: Session, security_id: int, announcement_limit: int = 6
) -> list[Document]:
    """按类型直取核心材料：最新年报 + 最新中期/季报 + 最近的重要公告。

    为什么不能按"最新 N 份"取：公告密度高的票，最新的几十份里根本没有年报。
    线上实测腾讯四年 692 份公告，2025 年报排在第 116 名——按名次取，
    材料躺在库里也进不了模型；按类型取，第 116 名照样是"最新年报"。

    正文为空的不选：模型读不了它，白占一个名额。
    """
    rows = session.execute(
        select(
            Document.id,
            Document.doc_type,
            Document.title,
            Document.published_at,
            (
                Document.text_content.is_not(None)
                & (func.trim(Document.text_content) != "")
            ).label("has_text"),
        )
        .where(Document.security_id == security_id)
        .order_by(Document.published_at.desc(), Document.id.desc())
    ).all()
    annual_candidates: list[tuple[int, str]] = []
    interim_candidates: list[tuple[int, str]] = []
    announcements: list[int] = []
    for doc_id, stored_type, title, _published_at, has_text in rows:
        if not has_text:
            continue
        doc_type = classify_title(title)
        if doc_type == "unknown":
            doc_type = stored_type
        if doc_type == "annual_report":
            annual_candidates.append((doc_id, title))
        elif doc_type in {"interim_report", "quarterly_report"}:
            interim_candidates.append((doc_id, title))
        elif doc_type == "announcement" and is_material_title(title):
            announcements.append(doc_id)

    def pick_main(candidates: list[tuple[int, str]]) -> int | None:
        """同一份报告有多个版本时取主本（英文版、修订版往后排）。"""
        if not candidates:
            return None
        for doc_id, title in candidates:
            if not is_version_variant(title):
                return doc_id
        return candidates[0][0]

    annual = pick_main(annual_candidates)
    interim = pick_main(interim_candidates)
    selected_ids = [doc_id for doc_id in (annual, interim) if doc_id is not None]
    selected_ids.extend(announcements[:announcement_limit])
    if not selected_ids:
        return []
    documents = list(
        session.scalars(select(Document).where(Document.id.in_(selected_ids))).all()
    )
    order = {doc_id: index for index, doc_id in enumerate(selected_ids)}
    documents.sort(key=lambda doc: order.get(doc.id, len(order)))
    return documents

def research_context(
    documents: list[Document],
    max_chars: int = 34_000,
    per_doc_chars: dict[str, int] | None = None,
    event_sink: EventSink | None = None,
) -> str:
    """把选中的公告/财报拼成一份材料。

    预算必须压住：单份年报动辄 3.5 万字，凑到 8 万多字时模型光思考就要四五分钟，
    网关那边静默久了会直接断流（线上伊利股份就是这么挂的），所以按文档类型分档截断。
    """
    caps = per_doc_chars or {
        "annual_report": 16_000,
        "interim_report": 8_000,
        "announcement": 2_200,
    }
    annuals = [
        doc for doc in documents if effective_doc_type(doc) == "annual_report"
    ][:1]
    interim = [
        doc
        for doc in documents
        if effective_doc_type(doc) in {"interim_report", "quarterly_report"}
    ][:1]
    announcements = [
        doc
        for doc in documents
        if effective_doc_type(doc) == "announcement" and is_material_title(doc.title)
    ][:6]
    selected = annuals + interim + announcements
    blocks: list[str] = []
    remaining = max_chars
    trimmed: list[str] = []
    for doc in selected:
        if not doc.text_content:
            continue
        doc_type = effective_doc_type(doc)
        header = (
            f"\n\n=== DOCUMENT: {doc.title} | TYPE: {doc_type} | "
            f"DATE: {doc.published_at} | URL: {doc.source_url} ===\n"
        )
        allowance = min(remaining - len(header), caps.get(doc_type, 3_000))
        if allowance <= 0:
            break
        body = doc.text_content[:allowance]
        if len(body) < len(doc.text_content):
            trimmed.append(doc.title)
        blocks.append(header + body)
        remaining -= len(header) + len(body)
    if not blocks:
        raise ValueError("尚未取得可解析的财报或重大公告文本")
    context = "".join(blocks)
    if trimmed:
        context += (
            f"\n\n=== 说明：以上 {len(trimmed)} 份材料因篇幅限制只保留了开头部分，"
            "未经覆盖的段落请勿臆测 ===\n"
        )
    emit_event(
        event_sink,
        "context_selection",
        "research_documents",
        selected_documents=[
            getattr(doc, "fixture_document_id", doc.source_url)
            for doc in selected
            if doc.text_content
        ],
        included_chars=len(context),
        context_hash=hashlib.sha256(context.encode("utf-8")).hexdigest(),
        max_chars=max_chars,
        truncated=bool(trimmed) or remaining <= 0,
    )
    return context
