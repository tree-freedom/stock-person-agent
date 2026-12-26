from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import requests

from stock_agent.doc_types import classify_document
from stock_agent.models import SecurityCandidate

logger = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
}

# 港交所的 prefix.do 偶尔回 200 + 空体：限流或瞬时故障，不是"这只票没公告"。
# 2026-12-04 有 5 只港股同时研究，整批拿到空体，深研全断——重试就能过去。
PREFIX_ATTEMPTS = 3
PREFIX_BACKOFF_SECONDS = 1.5
# 港交所的检索接口没有 offset/page 参数，翻不了页：rowRange 是一次要多少条，
# recordCnt 是这个窗口内的总条数。想要更多只能把 rowRange 调大重取一遍。
# 一次最多要这么多条，防止 recordCnt 异常把响应撑爆。
# 实测抽样十只活跃港股，四年窗口最大的是汇丰控股 2040 条，所以这个上限要够高；
# 真的超了也只截掉最旧的流水账公告（Monthly Return 之类），但要记下来。
HKEX_MAX_ROWS = 5000


@dataclass(frozen=True)
class DisclosureItem:
    title: str
    published_at: str
    source_name: str
    source_url: str
    doc_type: str
    # 港交所给的文档大类（Financial Statements/ESG Information - [Annual Report]），
    # 比标题可靠：派发通知函的标题里也写着 "Annual Report"。
    category: str = ""


class CninfoSource:
    base_url = "https://www.cninfo.com.cn"

    def __init__(self, timeout: float = 20.0) -> None:
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({**HEADERS, "Referer": f"{self.base_url}/"})

    def _identity(self, security: SecurityCandidate) -> tuple[str, str]:
        response = self.session.get(
            f"{self.base_url}/new/information/topSearch/query",
            params={"keyWord": security.code, "maxNum": 10},
            timeout=self.timeout,
        )
        response.raise_for_status()
        for item in response.json():
            if str(item.get("code", "")).zfill(6) == security.code:
                return security.code, str(item.get("orgId", ""))
        raise ValueError(f"巨潮资讯无法识别 {security.code}")

    def list(
        self, security: SecurityCandidate, since: date, page_size: int = 30
    ) -> list[DisclosureItem]:
        code, org_id = self._identity(security)
        items: list[DisclosureItem] = []
        for page_num in range(1, 21):
            response = self.session.post(
                f"{self.base_url}/new/hisAnnouncement/query",
                data={
                    "pageNum": page_num,
                    "pageSize": page_size,
                    "column": "sse" if security.symbol.endswith(".SH") else "szse",
                    "tabName": "fulltext",
                    "plate": "",
                    "stock": f"{code},{org_id}",
                    "searchkey": "",
                    "secid": "",
                    "category": "",
                    "trade": "",
                    "seDate": f"{since.isoformat()}~{date.today().isoformat()}",
                    "sortName": "",
                    "sortType": "",
                    "isHLtitle": "true",
                },
                timeout=self.timeout,
            )
            response.raise_for_status()
            payload = response.json()
            rows = payload.get("announcements") or []
            for row in rows:
                title = re.sub(r"<[^>]+>", "", row.get("announcementTitle", ""))
                adjunct = row.get("adjunctUrl", "")
                if not title or not adjunct:
                    continue
                published = str(row.get("announcementTime", ""))
                if published.isdigit():
                    from datetime import datetime

                    published = datetime.fromtimestamp(int(published) / 1000).date().isoformat()
                items.append(
                    DisclosureItem(
                        title=title,
                        published_at=published[:10],
                        source_name="巨潮资讯",
                        source_url=f"https://static.cninfo.com.cn/{adjunct}",
                        doc_type=classify_document(title),
                    )
                )
            if not payload.get("hasMore") and page_num >= int(payload.get("totalpages") or 1):
                break
        return items


class EastMoneySource:
    """A 股公告源：东方财富公开接口。

    巨潮 topSearch/query 在 2026-12-02 实测持续返回 500（首页 200，带 UA/Referer
    也一样），整条 A 股研究链第一步就断。改用东财：列表接口按股票代码取公告，
    PDF 直链 https://pdf.dfcfw.com/pdf/H2_<art_code>_1.pdf 实测 200 application/pdf。
    返回结构保持与 CninfoSource 一致，调用方不用改。
    """

    base_url = "https://np-anotice-stock.eastmoney.com/api/security/ann"
    pdf_base = "https://pdf.dfcfw.com/pdf/H2_{art_code}_1.pdf"

    def __init__(self, timeout: float = 20.0) -> None:
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(HEADERS)

    def list(
        self, security: SecurityCandidate, since: date, page_size: int = 30
    ) -> list[DisclosureItem]:
        items: list[DisclosureItem] = []
        for page_index in range(1, 21):
            response = self.session.get(
                self.base_url,
                params={
                    "sr": -1,
                    "page_size": page_size,
                    "page_index": page_index,
                    "ann_type": "A",
                    "client_source": "web",
                    "stock_list": security.code,
                },
                timeout=self.timeout,
            )
            response.raise_for_status()
            rows = (response.json().get("data") or {}).get("list") or []
            if not rows:
                break
            stop = False
            for row in rows:
                title = str(row.get("title") or row.get("title_ch") or "").strip()
                art_code = str(row.get("art_code") or "").strip()
                published = str(row.get("notice_date") or "")[:10]
                if not title or not art_code or not published:
                    continue
                if published < since.isoformat():
                    stop = True
                    continue
                items.append(
                    DisclosureItem(
                        title=title,
                        published_at=published,
                        source_name="东方财富",
                        source_url=self.pdf_base.format(art_code=art_code),
                        doc_type=classify_document(title),
                    )
                )
            if stop or len(rows) < page_size:
                break
        return items


class HkexSource:
    """港股公告源：HKEXnews 公开检索接口。

    2026-12 实测两个坑，都会让整条港股研究链第一步就断：

    1. ``/search/prefix.do`` 不带 callback 时回 200 + 空体（只有 ``\\r\\n``），
       必须按 JSONP 取 ``stockInfo[]``；json.loads 直接报 "Expecting value"。
    2. ``titleSearchServlet.do`` 只接受 GET，POST 回 405；而且 ``result``
       不是数组，是"装在字符串里的 JSON 数组"，字段全大写。
    """

    base_url = "https://www1.hkexnews.hk"

    def __init__(self, timeout: float = 20.0) -> None:
        self.timeout = timeout
        self.backoff = PREFIX_BACKOFF_SECONDS
        self.session = requests.Session()
        self.session.headers.update(
            {**HEADERS, "Referer": f"{self.base_url}/search/titlesearch.xhtml"}
        )

    def _stock_id(self, security: SecurityCandidate) -> str:
        """查这只票在港交所的内部 stockId。

        空响应要重试：港交所限流时回的是 200 + 空体，一次空就判死会让整批港股
        研究断在第一步。接口正常但认不出这只票，是另一回事，直接报错。
        """
        last_error = "返回空内容"
        for attempt in range(PREFIX_ATTEMPTS):
            if attempt:
                time.sleep(self.backoff * attempt)
            try:
                response = self.session.get(
                    f"{self.base_url}/search/prefix.do",
                    params={
                        "callback": "callback",
                        "lang": "EN",
                        "type": "A",
                        "name": security.code,
                        "market": "SEHK",
                    },
                    timeout=self.timeout,
                )
                response.raise_for_status()
                text = response.text.strip()
            except Exception as exc:  # noqa: BLE001 - 网络抖动不该直接判死
                last_error = f"请求失败（{exc}）"
                continue
            if not text:
                last_error = "返回空内容"
                continue
            text = re.sub(r"^[^(]*\(", "", text).rstrip(");").strip()
            try:
                payload: Any = json.loads(text)
            except json.JSONDecodeError:
                last_error = "返回非 JSON 内容"
                continue
            rows = payload if isinstance(payload, list) else (
                payload.get("stockInfo") or payload.get("data") or []
            )
            for row in rows:
                code = str(row.get("code") or row.get("stockCode") or "").zfill(5)
                if code == security.code:
                    stock_id = row.get("stockId") or row.get("id")
                    if stock_id:
                        return str(stock_id)
            raise ValueError(f"HKEXnews 无法识别 {security.code}")
        raise ValueError(
            f"HKEXnews 股票检索接口{last_error}"
            f"（已重试 {PREFIX_ATTEMPTS} 次），本轮无法收集港股公告"
        )

    def _search(
        self, stock_id: str, since: date, row_range: int
    ) -> tuple[list[dict[str, Any]], int]:
        """检索公告列表，返回 (这一批的行, 窗口内总条数)。"""
        response = self.session.get(
            f"{self.base_url}/search/titleSearchServlet.do",
            params={
                "sortDir": "0",
                "sortByOptions": "DateTime",
                "category": "0",
                "market": "SEHK",
                "stockId": stock_id,
                "documentType": "-1",
                "fromDate": since.strftime("%Y%m%d"),
                "toDate": date.today().strftime("%Y%m%d"),
                "title": "",
                "searchType": "0",
                "t1code": "-2",
                "t2Gcode": "-2",
                "t2code": "-2",
                "rowRange": str(row_range),
                "lang": "EN",
            },
            timeout=self.timeout,
        )
        response.raise_for_status()
        payload = response.json()
        rows = payload.get("result") or payload.get("data") or []
        if isinstance(rows, str):
            rows = json.loads(rows)
        try:
            total = int(payload.get("recordCnt") or 0)
        except (TypeError, ValueError):
            total = 0
        return list(rows), total

    def list(
        self, security: SecurityCandidate, since: date, page_size: int = 100
    ) -> list[DisclosureItem]:
        """列公告。

        只取 page_size 条是不够的：港股公告密度很高，腾讯半年就发 100 份，
        100 份的窗口里连年报都装不下——公告多的 00700.HK 就曾一份年报都进不了库，
        而公告少的 01113.HK、00001.HK 因为窗口够宽，年报能留在里头。

        这个接口没有 offset/page 参数，翻不了页；能拿全量的办法是先探一次
        recordCnt（总条数），不够就把 rowRange 调大重取一遍。
        """
        stock_id = self._stock_id(security)
        rows, total = self._search(stock_id, since, page_size)
        if total > len(rows):
            capped = min(total, HKEX_MAX_ROWS)
            rows, _ = self._search(stock_id, since, capped)
            if total > capped:
                logger.warning(
                    "%s 四年窗口有 %d 份公告，超过单次上限 %d，只收了最近的 %d 份",
                    security.symbol,
                    total,
                    capped,
                    capped,
                )
        items: list[DisclosureItem] = []
        for row in rows:
            title = re.sub(
                r"<[^>]+>", "", str(row.get("TITLE") or row.get("title") or "")
            ).strip()
            url = str(
                row.get("FILE_LINK") or row.get("webPath") or row.get("WEB_PATH") or ""
            ).strip()
            published = str(
                row.get("DATE_TIME") or row.get("dateTime") or row.get("date") or ""
            )
            # LONG_TEXT 是港交所自己的文档大类，判类型比标题可靠。
            category = str(row.get("LONG_TEXT") or row.get("long_text") or "")
            if not title or not url:
                continue
            if not url.startswith("http"):
                url = f"{self.base_url}{url}"
            url = _unique_hkex_url(url, str(row.get("NEWS_ID") or ""))
            published_at = _hkex_date(published)
            if published_at and published_at < since.isoformat():
                continue
            items.append(
                DisclosureItem(
                    title=title,
                    published_at=published_at,
                    source_name="HKEXnews",
                    source_url=url,
                    doc_type=classify_document(title, category),
                    category=category,
                )
            )
        return items


def _unique_hkex_url(url: str, news_id: str) -> str:
    """给"共享落地页"的链接补一个唯一后缀。

    有一部分公告的 FILE_LINK 是 ``listedco/listconews/sehk/dod/en.html``——它
    不是某一份文件，而是该公告下几十份 "Documents on Display" 的索引页（实测
    长和一条披露挂 192 份）。同一只股票四年窗口里出现两条，URL 就完全相同；
    ``documents.source_url`` 是唯一列，第二条会让整批入库回滚，这只港股因此
    一份材料都没有、研究永远起不来。加 ``#news-<NEWS_ID>`` 既保持可点（同一页
    面），又让每条记录有自己的身份。
    """
    if "/dod/" in url and news_id and "#" not in url:
        return f"{url}#news-{news_id}"
    return url


def _hkex_date(value: str) -> str:
    """HKEX 的 DATE_TIME 是 ``04/12/2026 18:22``（日/月/年），不能直接切片。"""
    match = re.match(r"(\d{2})/(\d{2})/(\d{4})", value.strip())
    if match:
        return f"{match.group(3)}-{match.group(2)}-{match.group(1)}"
    return value.strip()[:10]


def list_disclosures(
    security: SecurityCandidate, since: date | None = None
) -> list[DisclosureItem]:
    since = since or date.today() - timedelta(days=180)
    source = EastMoneySource() if security.market == "A" else HkexSource()
    return source.list(security, since)
