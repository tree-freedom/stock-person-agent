"""港股公告取数：接口形态与错误提示。

2026-12 港交所两个坑都在这锁住：

1. prefix.do 不带 callback 回 200 + 空体，必须按 JSONP 解析；
2. titleSearchServlet.do 只认 GET，result 是"字符串里的 JSON 数组"，日期是日/月/年。

之前只测了"空体要说人话"，没测正常路径，所以港股研究一跑就在第一步断。
"""

from __future__ import annotations

import json
from datetime import date

import pytest

from stock_agent.models import SecurityCandidate
from stock_agent.sources.disclosures import HkexSource, _hkex_date


class _Response:
    def __init__(self, text: str = "", payload: dict | None = None) -> None:
        self.text = text
        self._payload = payload

    def raise_for_status(self) -> None: ...

    def json(self) -> dict:
        assert self._payload is not None
        return self._payload


class _Session:
    """按 URL 分流的假会话；只实现 GET——真实接口对 POST 会回 405。"""

    def __init__(self, prefix: _Response, search: _Response | None = None) -> None:
        self.prefix = prefix
        self.search = search
        self.calls: list[tuple[str, dict]] = []

    def get(self, url: str, params: dict | None = None, **kwargs):
        self.calls.append((url, params or {}))
        return self.search if "titleSearchServlet" in url else self.prefix


def _candidate(code: str = "00700") -> SecurityCandidate:
    return SecurityCandidate(
        market="HK", code=code, symbol=f"hk{code}", name="腾讯控股", industry="互联网"
    )


class _SeqSession:
    """按顺序吐出不同响应：用来测"第一页不够、按 recordCnt 重取"。"""

    def __init__(self, responses: list[_Response]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict]] = []

    def get(self, url: str, params: dict | None = None, **kwargs):
        self.calls.append((url, params or {}))
        return self.responses.pop(0) if self.responses else _Response("")


def _hkex_rows(count: int) -> list[dict]:
    return [
        {
            "NEWS_ID": str(1000 + index),
            "TITLE": f"Monthly Return {index}",
            "DATE_TIME": "04/12/2026 18:22",
            "FILE_LINK": f"/listedco/listconews/sehk/2026/1204/doc{index}.pdf",
        }
        for index in range(count)
    ]


def test_hkex_list_refetches_when_record_count_exceeds_first_batch():
    """接口翻不了页，但 recordCnt 给了总数：不够就调大 rowRange 重取一遍。

    港股公告密度很高，腾讯半年就发 100 份，只取 100 份的窗口连年报都装不下——
    公告多的 00700.HK 就曾一份年报都进不了库。
    """
    prefix = _Response('callback({"stockInfo":[{"stockId":7609,"code":"00700"}]});')
    first = _Response(
        payload={"result": json.dumps(_hkex_rows(100)), "recordCnt": 150, "hasNextRow": True}
    )
    second = _Response(
        payload={"result": json.dumps(_hkex_rows(150)), "recordCnt": 150, "hasNextRow": False}
    )
    session = _SeqSession([prefix, first, second])
    source = HkexSource()
    source.session = session
    source.backoff = 0

    items = source.list(_candidate(), since=date(2026, 6, 1))

    assert len(items) == 150
    searches = [params for url, params in session.calls if "titleSearchServlet" in url]
    assert [params["rowRange"] for params in searches] == ["100", "150"]


def test_hkex_list_caps_rows_when_record_count_exceeds_max():
    """recordCnt 大到离谱时按单次上限取，不能把响应撑爆。

    实测抽样里最大的是汇丰控股 2040 条（四年），所以上限给到 5000 才有富余。
    """
    prefix = _Response('callback({"stockInfo":[{"stockId":7609,"code":"00700"}]});')
    first = _Response(
        payload={"result": json.dumps(_hkex_rows(100)), "recordCnt": 6000, "hasNextRow": True}
    )
    second = _Response(
        payload={"result": json.dumps(_hkex_rows(5000)), "recordCnt": 6000, "hasNextRow": True}
    )
    session = _SeqSession([prefix, first, second])
    source = HkexSource()
    source.session = session
    source.backoff = 0

    items = source.list(_candidate(), since=date(2026, 6, 1))

    searches = [params for url, params in session.calls if "titleSearchServlet" in url]
    assert [params["rowRange"] for params in searches] == ["100", "5000"]
    assert len(items) == 5000


def test_hkex_list_does_not_refetch_when_first_batch_is_enough():
    prefix = _Response('callback({"stockInfo":[{"stockId":7609,"code":"00700"}]});')
    body = _Response(
        payload={"result": json.dumps(_hkex_rows(3)), "recordCnt": 3, "hasNextRow": False}
    )
    session = _SeqSession([prefix, body])
    source = HkexSource()
    source.session = session
    source.backoff = 0

    items = source.list(_candidate(), since=date(2026, 6, 1))

    assert len(items) == 3
    searches = [params for url, params in session.calls if "titleSearchServlet" in url]
    assert len(searches) == 1
    assert searches[0]["rowRange"] == "100"


def test_empty_prefix_body_raises_readable_error():
    source = HkexSource()
    source.session = _Session(_Response("\r\n"))
    source.backoff = 0

    with pytest.raises(ValueError) as excinfo:
        source._stock_id(_candidate())

    message = str(excinfo.value)
    assert "HKEXnews" in message and "空内容" in message
    # 不要把 JSON 解析器的原话抛给用户
    assert "Expecting value" not in message


def test_empty_prefix_body_is_retried_before_giving_up():
    """港交所限流回 200 + 空体：重试过了才放弃。

    2026-12-04 五只港股同时研究，整批拿到空体，深研全断在第一步。
    """
    session = _Session(_Response("\r\n"))
    source = HkexSource()
    source.session = session
    source.backoff = 0

    with pytest.raises(ValueError):
        source._stock_id(_candidate())

    assert len(session.calls) == 3


def test_prefix_recovers_when_a_later_attempt_returns_data():
    """第一次空、第二次有货 → 照常拿到 stockId。"""

    class _SeqSession:
        def __init__(self, responses: list[_Response]) -> None:
            self.responses = list(responses)
            self.calls: list[tuple[str, dict]] = []

        def get(self, url: str, params: dict | None = None, **kwargs):
            self.calls.append((url, params or {}))
            return self.responses.pop(0) if self.responses else _Response("")

    body = 'callback({"more":"1","stockInfo":[{"stockId":7609,"code":"00700","name":"TENCENT"}]});'
    session = _SeqSession([_Response("\r\n"), _Response(body)])
    source = HkexSource()
    source.session = session
    source.backoff = 0

    assert source._stock_id(_candidate()) == "7609"
    assert len(session.calls) == 2


def test_prefix_uses_jsonp_callback_and_returns_stock_id():
    body = 'callback({"more":"1","stockInfo":[{"stockId":7609,"code":"00700","name":"TENCENT"}]});'
    session = _Session(_Response(body))
    source = HkexSource()
    source.session = session

    assert source._stock_id(_candidate()) == "7609"
    # 不带 callback 时接口回空体，这个参数不能丢
    assert session.calls[0][1]["callback"] == "callback"
    assert session.calls[0][1]["name"] == "00700"


def test_title_search_parses_stringified_result_and_hkex_date():
    rows = [
        {
            "NEWS_ID": "12443275",
            "TITLE": "Monthly Return of Equity Issuer",
            "DATE_TIME": "04/12/2026 18:22",
            "FILE_LINK": "/listedco/listconews/sehk/2026/1204/2026120401692.pdf",
        }
    ]
    payload = {"result": json.dumps(rows), "hasNextRow": False, "recordCnt": 1}
    source = HkexSource()
    prefix = 'callback({"stockInfo":[{"stockId":7609,"code":"00700"}]});'
    session = _Session(_Response(prefix), _Response(payload=payload))
    source.session = session

    items = source.list(_candidate(), since=date(2026, 6, 1))

    assert len(items) == 1
    assert items[0].title == "Monthly Return of Equity Issuer"
    assert items[0].published_at == "2026-12-04"
    assert items[0].source_url.startswith("https://www1.hkexnews.hk/listedco/")
    # GET 带日期区间，不是 POST
    assert session.calls[1][1]["fromDate"] == "20260601"


def test_hkex_date_converts_day_month_year():
    assert _hkex_date("04/12/2026 18:22") == "2026-12-04"
    assert _hkex_date("2026-12-04") == "2026-12-04"


def test_documents_on_display_rows_get_unique_urls():
    """DOD 行共用同一个索引页 URL，不加工就会撞 source_url 唯一约束。"""
    rows = [
        {
            "NEWS_ID": "12096276",
            "TITLE": "CONNECTED TRANSACTION - DISPOSAL OF UK POWER NETWORKS",
            "DATE_TIME": "08/04/2026 07:09",
            "FILE_LINK": "/listedco/listconews/sehk/dod/en.html",
        },
        {
            "NEWS_ID": "11304226",
            "TITLE": "MAJOR TRANSACTIONS - JOINT VENTURE IN THE UK",
            "DATE_TIME": "24/09/2024 07:25",
            "FILE_LINK": "/listedco/listconews/sehk/dod/en.html",
        },
        {
            "NEWS_ID": "12443275",
            "TITLE": "Monthly Return of Equity Issuer",
            "DATE_TIME": "04/12/2026 18:22",
            "FILE_LINK": "/listedco/listconews/sehk/2026/1204/2026120401692.pdf",
        },
    ]
    payload = {"result": rows, "hasNextRow": False, "recordCnt": 3}
    source = HkexSource()
    prefix = 'callback({"stockInfo":[{"stockId":1,"code":"00001"}]});'
    source.session = _Session(_Response(prefix), _Response(payload=payload))

    items = source.list(_candidate("00001"), since=date(2024, 1, 1))

    urls = [item.source_url for item in items]
    assert len(urls) == len(set(urls)) == 3
    assert urls[0].endswith("dod/en.html#news-12096276")
    assert urls[1].endswith("dod/en.html#news-11304226")
    # 正常的 PDF 链接不加后缀
    assert urls[2].endswith("2026120401692.pdf")
