"""港股全市场数据。

股票池和行情走新浪（一次一页，全市场翻几十页），财务指标走东财 datacenter 的 F10
接口（逐只取）。不走东财 push2 的行情列表接口：它按出口 IP 限流，拉一次全市场会被
掐掉几个小时，而 datacenter 是另一台机器，实测 8 并发拉 20 只要 1.3 秒，还多给
二十来个指标。

财务指标是逐只取的，所以这一层天生慢：两千多只要几分钟。已经取过的落在库里，
下一次只补新上市的和过期的。
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pandas as pd
import requests

logger = logging.getLogger(__name__)

SINA_HK_URL = (
    "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    "Market_Center.getHKStockData"
)
EM_HK_INDICATOR_URL = "https://datacenter.eastmoney.com/securities/api/data/v1/get"
# 用非 MAX 的全历史指标表：MAX 的 REPORT_DATE 对非 12 月财年公司会错位
# （00016 实际 2026-06-30 却显示 2026-12-31，00018 实际 2026-09-30 却显示 2027-06-30）。
EM_HK_INDICATOR_REPORT = "RPT_HKF10_FN_MAININDICATOR"
# 非 MAX 表已下掉 DIVIDEND_TTM，且其 DPS_HKD 与页面「每股股息TTM(港元)」不是同一口径
# （00398 页面 TTM 0.371，非 MAX 的 DPS_HKD 只有 0.093，季度派息公司会少算）。
# 旧 MAX 表仍提供 DIVIDEND_TTM / DIVI_RATIO(%) / DIVIDEND_RATE(%)，与页面一致，
# 所以股息三项单独从旧表取，报告期和其他指标仍走非 MAX 表。
EM_HK_DIVIDEND_REPORT = "RPT_CUSTOM_HKF10_FN_MAININDICATORMAX"
EM_HK_COLUMNS = (
    "SECURITY_CODE,SECURITY_NAME_ABBR,REPORT_DATE,BASIC_EPS,BPS,"
    "PER_NETCASH_OPERATE,TOTAL_MARKET_CAP,HKSK_MARKET_CAP,OPERATE_INCOME,"
    "NET_PROFIT_RATIO,HOLDER_PROFIT,ROE_AVG,PE_TTM,PB_TTM,ROA"
)
EM_HK_DIVIDEND_COLUMNS = (
    "SECURITY_CODE,REPORT_DATE,DIVIDEND_TTM,DIVI_RATIO,DIVIDEND_RATE"
)
HK_PAGE_SIZE = 60
HK_MAX_PAGES = 80
HK_WORKERS = 8
HK_TIMEOUT = 15

# 东财字段 → 面板里的指标 key
INDICATOR_FIELDS: dict[str, str] = {
    "BASIC_EPS": "eps",
    "BPS": "bps",
    "PER_NETCASH_OPERATE": "ocf_per_share",
    "TOTAL_MARKET_CAP": "market_cap",
    "HKSK_MARKET_CAP": "float_cap",
    "OPERATE_INCOME": "revenue",
    "NET_PROFIT_RATIO": "net_margin_pct",
    "HOLDER_PROFIT": "net_profit",
    "ROE_AVG": "roe",
    "PE_TTM": "pe_ttm",
    "PB_TTM": "pb",
    "ROA": "roa",
}

# 旧 MAX 表的股息字段 → 面板 key；旧表 DIVI_RATIO / DIVIDEND_RATE 已经是百分数
DIVIDEND_FIELDS: dict[str, str] = {
    "DIVIDEND_TTM": "dividend_per_share",
    "DIVI_RATIO": "payout_ratio_pct",
    "DIVIDEND_RATE": "dividend_yield_pct",
}

_LOCAL = threading.local()


def _session() -> requests.Session:
    """每个线程一个会话：requests 的 Session 不是线程安全的。"""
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


def sina_rows_to_frame(rows: list[dict[str, Any]]) -> pd.DataFrame:
    """新浪港股原始行 → 面板用的行情表。

    人民币柜台（代码 8xxxx）是同一家公司的另一个柜台，去掉只留港元柜台，
    否则同一家公司会在结果里占两个位置。
    """
    if not rows:
        raise RuntimeError("新浪港股全市场表是空的")
    frame = pd.DataFrame(rows)
    code = frame["symbol"].astype(str).str.strip().str.zfill(5)
    name = frame["name"].astype(str).str.strip()
    keep = ~code.str.startswith("8")
    tick = (
        frame["ticktime"].astype(str).str.strip()
        if "ticktime" in frame.columns
        else pd.Series([""] * len(frame), index=frame.index)
    )
    trade_date = pd.to_datetime(tick, errors="coerce").dt.strftime("%Y-%m-%d").fillna("")
    return pd.DataFrame(
        {
            "code": code[keep],
            "name": name[keep],
            "price": pd.to_numeric(frame["lasttrade"], errors="coerce")[keep],
            "change_pct": pd.to_numeric(frame["changepercent"], errors="coerce")[keep],
            "volume": pd.to_numeric(frame["volume"], errors="coerce")[keep],
            "amount": pd.to_numeric(frame["amount"], errors="coerce")[keep],
            "trade_date": trade_date[keep],
        }
    ).drop_duplicates("code").reset_index(drop=True)


def hk_universe() -> pd.DataFrame:
    """新浪港股全市场行情表：现价、涨跌幅、成交量、成交额（港元口径）。"""
    session = _session()
    rows: list[dict[str, Any]] = []
    for page in range(1, HK_MAX_PAGES + 1):
        response = session.get(
            SINA_HK_URL,
            params={
                "page": page,
                "num": HK_PAGE_SIZE,
                "sort": "symbol",
                "asc": 1,
                "node": "qbgg_hk",
                "_s_r_a": "init",
            },
            timeout=20,
        )
        response.raise_for_status()
        data = response.json()
        if not data:
            break
        rows.extend(data)
        if len(data) < HK_PAGE_SIZE:
            break
    return sina_rows_to_frame(rows)


def indicator_row_to_dict(
    row: dict[str, Any], dividend_row: dict[str, Any] | None = None
) -> dict[str, Any]:
    """东财 F10 的一行 → 面板里的指标字典。取不到的字段留 None，不填 0。

    row 来自非 MAX 表（报告期准确）；股息三项优先取 dividend_row（旧 MAX 表 TTM 口径）。
    """
    payload: dict[str, Any] = {}
    for source_key, metric_key in INDICATOR_FIELDS.items():
        payload[metric_key] = _number(row.get(source_key))
    dividend_source = dividend_row if dividend_row is not None else row
    for source_key, metric_key in DIVIDEND_FIELDS.items():
        payload[metric_key] = _number(dividend_source.get(source_key))
    payload["report_date"] = str(row.get("REPORT_DATE") or "")
    return payload


def _indicator_row(
    session: requests.Session, report_name: str, columns: str, code: str
) -> dict[str, Any] | None:
    """按报告名取东财 F10 指标的最新一行；没有数据返回 None。"""
    response = session.get(
        EM_HK_INDICATOR_URL,
        params={
            "reportName": report_name,
            "columns": columns,
            "quoteColumns": "",
            "filter": f'(SECUCODE="{code}.HK")',
            "pageNumber": "1",
            "pageSize": "1",
            "sortTypes": "-1",
            "sortColumns": "REPORT_DATE",
            "source": "F10",
            "client": "PC",
        },
        timeout=HK_TIMEOUT,
    )
    response.raise_for_status()
    rows = ((response.json().get("result") or {}).get("data")) or []
    return rows[0] if rows else None


def hk_indicator(code: str) -> dict[str, Any] | None:
    """一只港股的核心指标。取不到返回 None，不抛错——单只缺失不该拖垮整批。"""
    session = _session()
    try:
        row = _indicator_row(session, EM_HK_INDICATOR_REPORT, EM_HK_COLUMNS, code)
        if row is None:
            return None
        dividend_row = _indicator_row(
            session, EM_HK_DIVIDEND_REPORT, EM_HK_DIVIDEND_COLUMNS, code
        )
        if dividend_row is None:
            logger.warning("港股股息指标 %s 取不到：返回为空", code)
            return None
        return indicator_row_to_dict(row, dividend_row)
    except Exception as exc:  # noqa: BLE001 - 单只失败只说明这只没有
        logger.warning("港股指标 %s 取不到：%s", code, exc)
        return None


EM_HK_PROFILE_URL = "https://datacenter.eastmoney.com/securities/api/data/v1/get"
HK_PROFILE_REPORT = "RPT_HKF10_INFO_ORGPROFILE"
HK_PROFILE_COLUMNS = "SECUCODE,SECURITY_CODE,ORG_NAME,BELONG_INDUSTRY"
# 一次查多少只：实测 in 列表能一次回一页，25 只一页刚好
PROFILE_CHUNK = 25


def hk_company_profiles(codes: list[str]) -> dict[str, str]:
    """一批港股的「所属行业」（东财分类，如「软件服务」）。

    为什么不用 iFinD：恒生三级更细，但 iFinD 10 秒一次、200 次/天，
    两千多只港股跑一轮要七小时还超额。东财这份公司资料支持一次查多只，
    全市场几十个请求就够。代价是只有一级行业名，没有恒生那种三级细分。

    取不到行业的票不写进结果，由调用方记成「查了但没有」。
    """
    session = _session()
    result: dict[str, str] = {}
    for start in range(0, len(codes), PROFILE_CHUNK):
        chunk = codes[start : start + PROFILE_CHUNK]
        quoted = ",".join(f'"{code}.HK"' for code in chunk)
        try:
            response = session.get(
                EM_HK_PROFILE_URL,
                params={
                    "reportName": HK_PROFILE_REPORT,
                    "columns": HK_PROFILE_COLUMNS,
                    "quoteColumns": "",
                    "filter": f"(SECUCODE in ({quoted}))",
                    "pageNumber": "1",
                    "pageSize": str(PROFILE_CHUNK * 4),
                    "sortTypes": "",
                    "sortColumns": "",
                    "source": "F10",
                    "client": "PC",
                },
                timeout=HK_TIMEOUT,
            )
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:  # noqa: BLE001 - 一批失败只影响这批
            logger.warning("港股公司资料 %s~%s 取不到：%s", chunk[0], chunk[-1], exc)
            continue
        if payload.get("success") is False:
            logger.warning("港股公司资料取数失败：%s", str(payload.get("message"))[:120])
            continue
        for row in ((payload.get("result") or {}).get("data")) or []:
            secu = str(row.get("SECUCODE") or "").strip()
            code = secu.split(".")[0]
            industry = str(row.get("BELONG_INDUSTRY") or "").strip()
            if code and industry:
                result[code] = industry
    return result


def hk_indicators(
    codes: list[str],
    workers: int = HK_WORKERS,
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, dict[str, Any]]:
    """并发拉一批港股的财务指标，返回 {代码: 指标}。取不到的不在里面。"""
    result: dict[str, dict[str, Any]] = {}
    done = 0

    def work(code: str) -> tuple[str, dict[str, Any] | None]:
        return code, hk_indicator(code)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for code, payload in pool.map(work, codes):
            done += 1
            if payload:
                result[code] = payload
            if progress:
                progress(done, len(codes))
    return result
