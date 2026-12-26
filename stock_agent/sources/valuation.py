"""估值历史数据源。

A 股走东财 datacenter 两个报表：
- RPT_VALUEANALYSIS_DET：按交易日给全市场 PE(TTM) / PB(MRQ)。这是「当时的股本 +
  当时的 TTM 盈利」算出来的，不会因为后来送转股而失真，是唯一可用的 A 股历史估值序列。
- RPT_LICO_FN_CPD（业绩报表）：按报告期给全市场加权 ROE。

港股只从这里取财报期数（EPS_TTM / BPS / ROE，东财 F10 多期表），用来算 ROE 三年趋势。
港股的 PE / PB 已经改成百度股市通算好的单一口径序列，见 sources/baidu.py。

为什么放弃自算（这段留着，免得以后又想去自算一遍）：
一、A/H 孪生代码要配对，招行 H 是 03968（03988 是中国银行 H）。配错了不报错，
    只会产出「某只港股三年重估 126%、A 股只涨 45%」这种看着像结论的假数。
二、EPS_TTM / BPS 是**公司报表原币种**，价格却是港元。工行 A 601398 和 H 01398
    同一报告期 BPS 都是 11.2394，就是人民币原值 —— 相除等于分子分母不同币种，
    PE 高约 15%。东财这张表的 CURRENCY 字段恒为 "HKD"（报价币种），判不了报表币种。
三、原来那套要人工登记币种 + 央行中间价折算，还得给折算结果做防重复乘的台账。
    改用百度之后这三样都不需要了，相关代码已删。

东财 F10 多期表里的 PE_TTM / PB_TTM 不能用：历史列是重复填充的当前值
（实测除最近两期外全是同一个数 11.114181575104），拿它算分位只会得到假的分布。
"""


from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterable, Sequence
from typing import Any

import requests

logger = logging.getLogger(__name__)

EM_BASE = "https://datacenter-web.eastmoney.com/api/data/v1/get"
EM_HK_BASE = "https://datacenter.eastmoney.com/securities/api/data/v1/get"

VALUATION_REPORT = "RPT_VALUEANALYSIS_DET"
LICO_REPORT = "RPT_LICO_FN_CPD"
HK_F10_REPORT = "RPT_HKF10_FN_MAININDICATOR"

TIMEOUT = 30
# 一次过滤里塞多少个日期/代码：上游过滤器对 in 列表的长度有上限，
# 50 个日期实测正常，100 个会报「日期格式有误」。取 20 留足余量。
DATE_CHUNK = 20
CODE_CHUNK = 25
_LOCAL = threading.local()


def _session() -> requests.Session:
    session = getattr(_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update({"User-Agent": "Mozilla/5.0"})
        _LOCAL.session = session
    return session


def _number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if number != number else number


def _date_text(value: Any) -> str:
    return str(value or "")[:10]


def _dashed(day: str) -> str:
    """20260930 → 2026-09-30。

    datacenter 的等值过滤只认带横线的写法，传 20260930 会报
    InputMismatchException，然后整个请求返回空。
    """
    text = str(day).strip()
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text


def _em_rows(
    report: str,
    columns: str,
    filt: str,
    *,
    sort: str,
    page_size: int = 10000,
    max_pages: int = 400,
    base: str = EM_BASE,
    extra: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """datacenter 的一页页取全。返回所有行。

    上游按页给，单页上限随报表不同（估值表 10000 行，业绩报表只有 500 行），
    所以这里不写死页大小，按返回的 pages 数翻完。
    """
    rows: list[dict[str, Any]] = []
    page = 1
    while page <= max_pages:
        params: dict[str, Any] = {
            "reportName": report,
            "columns": columns,
            "filter": filt,
            "pageNumber": page,
            "pageSize": page_size,
            "sortTypes": -1,
            "sortColumns": sort,
            "source": "WEB",
            "client": "WEB",
        }
        if extra:
            params.update(extra)
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                response = _session().get(base, params=params, timeout=TIMEOUT)
                response.raise_for_status()
                payload = response.json()
                break
            except Exception as exc:  # noqa: BLE001 - 网络抖动重试三次
                last_error = exc
                time.sleep(0.6 * (attempt + 1))
        else:
            raise RuntimeError(f"{report} 第 {page} 页取不到：{last_error}")
        if payload.get("success") is False:
            # 上游用 success=false 表达「过滤条件不认」，比如日期少写横线。
            # 这种要当成错误抛出去：悄悄返回空表会让人以为「这只票没有数据」。
            raise RuntimeError(
                f"{report} 取数失败：{(payload.get('message') or '')[:200]}"
            )
        result = payload.get("result") or {}
        rows.extend(result.get("data") or [])
        pages = int(result.get("pages") or 1)
        if page >= pages:
            break
        page += 1
    return rows


def _chunks(items: Sequence[Any], size: int) -> Iterable[list[Any]]:
    for start in range(0, len(items), size):
        yield list(items[start : start + size])


def fetch_a_valuation_rows(dates: Sequence[str]) -> list[dict[str, Any]]:
    """A股：按交易日取全市场 PE(TTM) / PB(MRQ)。

    一行一只票一个交易日。PE 为负或空都原样带回来（亏损股的 PE 是负数，
    算分位时会被剔掉，不能替它填 0）。
    """
    out: list[dict[str, Any]] = []
    for chunk in _chunks(list(dates), DATE_CHUNK):
        quoted = ",".join(f"'{day}'" for day in chunk)
        filt = f"(TRADE_DATE in ({quoted}))"
        for row in _em_rows(
            VALUATION_REPORT,
            "SECURITY_CODE,TRADE_DATE,PE_TTM,PB_MRQ",
            filt,
            sort="TRADE_DATE",
        ):
            code = str(row.get("SECURITY_CODE") or "").strip()
            if not code:
                continue
            out.append(
                {
                    "code": code,
                    "date": _date_text(row.get("TRADE_DATE")),
                    "pe": _number(row.get("PE_TTM")),
                    "pb": _number(row.get("PB_MRQ")),
                }
            )
    return out


def fetch_a_trade_dates(code: str = "600519") -> list[str]:
    """A股交易日历：取一只票的完整历史，它出现过的日期就是当天的交易日。"""
    rows = _em_rows(
        VALUATION_REPORT,
        "SECURITY_CODE,TRADE_DATE,PE_TTM,PB_MRQ",
        f'(SECURITY_CODE="{code}")',
        sort="TRADE_DATE",
    )
    return sorted({_date_text(row.get("TRADE_DATE")) for row in rows if row.get("TRADE_DATE")})


def fetch_a_roe_rows(report_dates: Sequence[str]) -> list[dict[str, Any]]:
    """A股：按报告期取全市场加权 ROE。

    一个报告期一个请求：REPORTDATE 用 in 一次列多个日期时上游会把同一只票
    的行重复十几遍，而且 REPORTDATE 全标成同一个值（实测 13 个日期
    返回 110083 行，去重后只有 6526 个「代码+报告期」组合，
    茅台 13 行全是 2026-03-31）。分开取才是对的。
    """
    out: list[dict[str, Any]] = []
    for day in report_dates:
        filt = f"(REPORTDATE='{_dashed(day)}')"
        for row in _em_rows(
            LICO_REPORT,
            "SECURITY_CODE,REPORTDATE,WEIGHTAVG_ROE",
            filt,
            sort="REPORTDATE",
            page_size=500,
        ):
            code = str(row.get("SECURITY_CODE") or "").strip()
            if not code:
                continue
            out.append(
                {
                    "code": code,
                    "report_date": _date_text(row.get("REPORTDATE")),
                    "roe": _number(row.get("WEIGHTAVG_ROE")),
                }
            )
    return out


def fetch_hk_periods(codes: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
    """港股：一次取一批的多期财务（EPS_TTM / BPS / ROE），按报告期从早到晚排好。

    现在只用里面的 ROE 算三年 ROE 趋势。EPS_TTM / BPS 一起取回来留档：
    分位已经改用百度算好的 PE / PB，这两列不再参与估值计算。
    CURRENCY 字段不要去取 —— 它恒为 "HKD"（报价币种），不是报表币种。
    """
    result: dict[str, list[dict[str, Any]]] = {}
    for chunk in _chunks(list(codes), CODE_CHUNK):
        quoted = ",".join(f'"{code}.HK"' for code in chunk)
        filt = f"(SECUCODE in ({quoted}))"
        rows = _em_rows(
            HK_F10_REPORT,
            "SECUCODE,REPORT_DATE,REPORT_TYPE,EPS_TTM,BPS,ROE_AVG,ROE_YEARLY",
            filt,
            sort="REPORT_DATE",
            page_size=10000,
            base=EM_HK_BASE,
            extra={"source": "F10", "client": "PC"},
        )
        for row in rows:
            secu = str(row.get("SECUCODE") or "").strip()
            code = secu.split(".")[0]
            report_date = _date_text(row.get("REPORT_DATE"))
            if not code or not report_date:
                continue
            result.setdefault(code, []).append(
                {
                    "report_date": report_date,
                    "eps_ttm": _number(row.get("EPS_TTM")),
                    "bps": _number(row.get("BPS")),
                    "roe": _number(row.get("ROE_AVG")),
                    "roe_yearly": _number(row.get("ROE_YEARLY")),
                }
            )
    for rows in result.values():
        rows.sort(key=lambda item: item["report_date"])
    return result
