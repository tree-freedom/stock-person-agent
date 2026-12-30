"""东财港股 F10 批量取数与解析（烟蒂股策略数据底座 B1）。

覆盖五份报表：
- RPT_HKF10_FN_MAININDICATOR 主要指标（不用 MAX：MAX 的 REPORT_DATE 对非 12 月
  财年公司会错位，见 B1a）
- RPT_HKF10_FN_BALANCE_PC 资产负债表（按报告期 + 代码批量）
- RPT_CUSTOM_HKSK_APPFN_CASHFLOW_SUMMARY 报告列表（原始报表币种 + 年报日期，
  只能单只查）
- RPT_HKF10_INFO_ORGPROFILE 公司资料（行业、审计师、主营业务、年结日）
- RPT_HKF10_INFO_SECURITYINFO 证券资料（证券类型、板块、上市日期、港股通）

这里只做取数和把原始行解析成统一字段；派生指标、落库、调度入口在
stock_agent/hk_fundamentals.py。

注意两个已经踩过的坑：
1. 东财港股主要指标的 CURRENCY 字段恒为 HKD，不能拿来判断报表币种，必须走报告列表。
2. 港股资产负债表按日期过滤时只能用 REPORT_DATE='YYYY-MM-DD'，写成 in (...) 会报错。
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import requests

logger = logging.getLogger(__name__)

EM_F10_URL = "https://datacenter.eastmoney.com/securities/api/data/v1/get"
EM_F10_TIMEOUT = 15
EM_F10_RETRIES = 3
INDICATOR_BATCH = 30
BALANCE_BATCH = 25
PROFILE_BATCH = 25
INDICATOR_PAGE_SIZE = "1000"
BALANCE_PAGE_SIZE = "2000"
INDICATOR_MAX_PAGES = 20
BALANCE_MAX_PAGES = 10

INDICATOR_REPORT = "RPT_HKF10_FN_MAININDICATOR"
BALANCE_REPORT = "RPT_HKF10_FN_BALANCE_PC"
REPORT_LIST_REPORT = "RPT_CUSTOM_HKSK_APPFN_CASHFLOW_SUMMARY"
ORG_PROFILE_REPORT = "RPT_HKF10_INFO_ORGPROFILE"
SECURITY_INFO_REPORT = "RPT_HKF10_INFO_SECURITYINFO"

INDICATOR_COLUMNS = (
    "SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,REPORT_DATE,DATE_TYPE_CODE,REPORT_TYPE,"
    "CURRENCY,BPS,BASIC_EPS,EPS_TTM,ROE_AVG,ROA,OPERATE_INCOME,HOLDER_PROFIT,"
    "TOTAL_ASSETS,TOTAL_LIABILITIES,TOTAL_PARENT_EQUITY,CURRENT_RATIO,DEBT_ASSET_RATIO,"
    "ISSUED_COMMON_SHARES,HK_COMMON_SHARES,TOTAL_MARKET_CAP,HKSK_MARKET_CAP,PE_TTM,PB_TTM,"
    "DIVIDEND_RATE,DIVI_RATIO,NETCASH_OPERATE"
)
BALANCE_COLUMNS = (
    "SECUCODE,SECURITY_CODE,REPORT_DATE,DATE_TYPE_CODE,STD_ITEM_CODE,STD_ITEM_NAME,AMOUNT"
)
REPORT_LIST_COLUMNS = (
    "SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,START_DATE,REPORT_DATE,FISCAL_YEAR,"
    "CURRENCY,ACCOUNT_STANDARD,REPORT_TYPE"
)
ORG_PROFILE_COLUMNS = (
    "SECUCODE,SECURITY_CODE,ORG_NAME,BELONG_INDUSTRY,LISTING_DATE,REG_PLACE,ACCOUNT_FIRM,"
    "MAIN_BUSINESS,ORG_TYPE,CURRENCY,YEAR_SETTLE_DAY,EMP_NUM"
)
SECURITY_INFO_COLUMNS = (
    "SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,SECURITY_TYPE,LISTING_DATE,BOARD,"
    "GANGGUTONGBIAODISHEN,GANGGUTONGBIAODIHU,TRADE_UNIT"
)

# 报告列表里的币种是中文名（或已经是 ISO 代码），统一成 ISO
CURRENCY_ALIASES: dict[str, str] = {
    "人民币": "CNY",
    "人民币元": "CNY",
    "港元": "HKD",
    "港币": "HKD",
    "美元": "USD",
    "欧元": "EUR",
    "日元": "JPY",
    "新加坡元": "SGD",
    "马来西亚林吉特": "MYR",
    "加拿大元": "CAD",
    "澳门元": "MOP",
    "澳大利亚元": "AUD",
    "泰铢": "THB",
    "泰国铢": "THB",
    "英镑": "GBP",
}

_LOCAL = threading.local()


def _session() -> requests.Session:
    """每个线程一个会话：requests.Session 不是线程安全的。"""
    session = getattr(_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update({"User-Agent": "Mozilla/5.0"})
        _LOCAL.session = session
    return session


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if number != number else number


def _code(row: dict[str, Any]) -> str:
    raw = row.get("SECURITY_CODE")
    if not raw:
        raw = str(row.get("SECUCODE") or "").split(".")[0]
    text = str(raw or "").strip()
    if not text:
        return ""
    return text.zfill(5) if text.isdigit() else text


def _date_text(value: Any) -> str:
    text = str(value or "").strip()
    return text[:10] if len(text) >= 10 else text


def currency_code(value: Any) -> str:
    """东财中文币种 → ISO 代码；已经是 ISO 的直接返回；认不出返回空串。"""
    text = str(value or "").strip()
    if not text:
        return ""
    mapped = CURRENCY_ALIASES.get(text)
    if mapped:
        return mapped
    upper = text.upper()
    return upper if len(upper) == 3 and upper.isalpha() else ""


def _quoted(codes: list[str]) -> str:
    return ",".join(f'"{code}.HK"' for code in codes)


def indicator_params(codes: list[str], page: int = 1) -> dict[str, str]:
    return {
        "reportName": INDICATOR_REPORT,
        "columns": INDICATOR_COLUMNS,
        "quoteColumns": "",
        "filter": f"(SECUCODE in ({_quoted(codes)}))",
        "pageNumber": str(page),
        "pageSize": INDICATOR_PAGE_SIZE,
        "sortTypes": "-1",
        "sortColumns": "REPORT_DATE",
        "source": "F10",
        "client": "PC",
    }


def balance_params(report_date: str, codes: list[str], page: int = 1) -> dict[str, str]:
    return {
        "reportName": BALANCE_REPORT,
        "columns": BALANCE_COLUMNS,
        "quoteColumns": "",
        "filter": f"(SECUCODE in ({_quoted(codes)}))(REPORT_DATE='{report_date}')",
        "pageNumber": str(page),
        "pageSize": BALANCE_PAGE_SIZE,
        "sortTypes": "1",
        "sortColumns": "STD_ITEM_CODE",
        "source": "F10",
        "client": "PC",
    }


def report_list_params(code: str) -> dict[str, str]:
    return {
        "reportName": REPORT_LIST_REPORT,
        "columns": REPORT_LIST_COLUMNS,
        "quoteColumns": "",
        "filter": f'(SECUCODE="{code}.HK")',
        "pageNumber": "1",
        "pageSize": "200",
        "source": "F10",
        "client": "PC",
    }


def org_profile_params(codes: list[str]) -> dict[str, str]:
    return {
        "reportName": ORG_PROFILE_REPORT,
        "columns": ORG_PROFILE_COLUMNS,
        "quoteColumns": "",
        "filter": f"(SECUCODE in ({_quoted(codes)}))",
        "pageNumber": "1",
        "pageSize": str(max(len(codes) * 4, 25)),
        "sortTypes": "",
        "sortColumns": "",
        "source": "F10",
        "client": "PC",
    }


def security_info_params(codes: list[str]) -> dict[str, str]:
    return {
        "reportName": SECURITY_INFO_REPORT,
        "columns": SECURITY_INFO_COLUMNS,
        "quoteColumns": "",
        "filter": f"(SECUCODE in ({_quoted(codes)}))",
        "pageNumber": "1",
        "pageSize": str(max(len(codes) * 4, 25)),
        "sortTypes": "",
        "sortColumns": "",
        "source": "F10",
        "client": "PC",
    }


def _get_json(session: requests.Session, params: dict[str, str]) -> dict[str, Any]:
    """发一次东财 F10 只读请求，网络错/业务错重试；最终失败抛错。"""
    last: Exception | None = None
    for attempt in range(EM_F10_RETRIES):
        try:
            response = session.get(EM_F10_URL, params=params, timeout=EM_F10_TIMEOUT)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise RuntimeError("东财返回不是 JSON 对象")
            if payload.get("success") is False and payload.get("code") not in (0, None):
                raise RuntimeError(str(payload.get("message") or "success=false")[:120])
            return payload
        except Exception as exc:  # noqa: BLE001 - 统一重试
            last = exc
            if attempt + 1 < EM_F10_RETRIES:
                time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(f"东财 F10 请求失败：{last}")


def indicator_record(row: dict[str, Any]) -> dict[str, Any]:
    """一行主要指标 → 统一字段。取不到的一律留 None，不填 0。"""
    return {
        "code": _code(row),
        "name": str(row.get("SECURITY_NAME_ABBR") or "").strip(),
        "report_date": _date_text(row.get("REPORT_DATE")),
        "report_type": str(row.get("REPORT_TYPE") or "").strip(),
        "issued_shares": _num(row.get("ISSUED_COMMON_SHARES")),
        "hk_shares": _num(row.get("HK_COMMON_SHARES")),
        "market_cap": _num(row.get("TOTAL_MARKET_CAP")),
        "float_market_cap": _num(row.get("HKSK_MARKET_CAP")),
        "pb_f10": _num(row.get("PB_TTM")),
        "pe_f10": _num(row.get("PE_TTM")),
        "roe": _num(row.get("ROE_AVG")),
        "roa": _num(row.get("ROA")),
        "dividend_yield": _num(row.get("DIVIDEND_RATE")),
        "revenue": _num(row.get("OPERATE_INCOME")),
        "net_profit": _num(row.get("HOLDER_PROFIT")),
        "total_assets": _num(row.get("TOTAL_ASSETS")),
        "total_liabilities": _num(row.get("TOTAL_LIABILITIES")),
        "equity": _num(row.get("TOTAL_PARENT_EQUITY")),
        "bps": _num(row.get("BPS")),
        "eps": _num(row.get("BASIC_EPS")),
        "eps_ttm": _num(row.get("EPS_TTM")),
        "current_ratio": _num(row.get("CURRENT_RATIO")),
        "debt_asset_ratio": _num(row.get("DEBT_ASSET_RATIO")),
        "ocf_per_share": _num(row.get("NETCASH_OPERATE")),
    }


def parse_indicator_rows(
    rows: list[dict[str, Any]], today: str | None = None
) -> dict[str, dict[str, Any]]:
    """从主要指标原始行里挑每只票「不晚于 today 的最新一期」。"""
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        record = indicator_record(row)
        code = record["code"]
        report_date = record["report_date"]
        if not code or not report_date:
            continue
        if today and report_date > today:
            continue
        current = latest.get(code)
        if current is None or report_date > current["report_date"]:
            latest[code] = record
    return latest


def fetch_indicators(
    codes: list[str],
    *,
    today: str | None = None,
    workers: int = 4,
) -> dict[str, dict[str, Any]]:
    """批量拉主要指标，返回 {代码: 最新一期}。每只只取一条，翻页看到齐就停。"""
    if not codes:
        return {}
    chunks = [codes[i : i + INDICATOR_BATCH] for i in range(0, len(codes), INDICATOR_BATCH)]

    def work(chunk: list[str]) -> dict[str, dict[str, Any]]:
        session = _session()
        found: dict[str, dict[str, Any]] = {}
        page = 1
        while page <= INDICATOR_MAX_PAGES:
            payload = _get_json(session, indicator_params(chunk, page))
            result = payload.get("result") or {}
            data = result.get("data") if isinstance(result, dict) else None
            rows = data if isinstance(data, list) else []
            if not rows:
                break
            found.update(parse_indicator_rows(rows, today=today))
            if all(code in found for code in chunk):
                break
            try:
                pages = int(result.get("pages") or 1)
            except (TypeError, ValueError):
                pages = 1
            if page >= pages:
                break
            page += 1
        return found

    merged: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=max(workers, 1)) as pool:
        for part in pool.map(work, chunks):
            merged.update(part)
    return merged


def normalize_report_list(items: Any) -> list[dict[str, str]]:
    """报告列表原始项 → [{report_date, report_type, currency, ...}]。"""
    out: list[dict[str, str]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        report_date = _date_text(item.get("REPORT_DATE"))
        if not report_date:
            continue
        out.append(
            {
                "report_date": report_date,
                "report_type": str(item.get("REPORT_TYPE") or "").strip(),
                "currency": currency_code(item.get("CURRENCY")),
                "currency_raw": str(item.get("CURRENCY") or "").strip(),
                "fiscal_year": str(item.get("FISCAL_YEAR") or "").strip(),
                "start_date": _date_text(item.get("START_DATE")),
            }
        )
    return out


def parse_report_list_payload(payload: dict[str, Any]) -> list[dict[str, str]]:
    """报表列表接口的响应 → 归一化后的报告期列表。"""
    result = payload.get("result")
    data = result.get("data") if isinstance(result, dict) else None
    first = data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else None
    if first is None:
        return []
    return normalize_report_list(first.get("REPORT_LIST"))


def fetch_report_lists(codes: list[str], *, workers: int = 8) -> dict[str, list[dict[str, str]]]:
    """逐只拉报告列表（接口不支持批量）。

    单只失败跳过并记日志，不拖垮整轮；调用方看到 key 缺失就知道这只没取到。
    """
    if not codes:
        return {}

    def work(code: str) -> tuple[str, list[dict[str, str]] | None]:
        try:
            payload = _get_json(_session(), report_list_params(code))
        except Exception as exc:  # noqa: BLE001 - 单只失败留到下一轮
            logger.warning("港股报告列表 %s 取不到：%s", code, exc)
            return code, None
        return code, parse_report_list_payload(payload)

    out: dict[str, list[dict[str, str]]] = {}
    with ThreadPoolExecutor(max_workers=max(workers, 1)) as pool:
        for code, items in pool.map(work, codes):
            if items is not None:
                out[code] = items
    return out


def parse_balance_rows(
    rows: list[dict[str, Any]],
) -> dict[str, dict[str, dict[str, dict[str, Any]]]]:
    """资产负债表原始行 → {代码: {报告期: {科目代码: {name, amount}}}}。

    原始项全部保留（amount 可能是 None，派生计算时按缺失处理，不当成 0）；
    同一科目重复出现时，有效数值优先，不让后到的空值覆盖。
    """
    out: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = _code(row)
        report_date = _date_text(row.get("REPORT_DATE"))
        item_code = str(row.get("STD_ITEM_CODE") or "").strip()
        if not code or not report_date or not item_code:
            continue
        name = str(row.get("STD_ITEM_NAME") or "").strip()
        amount = _num(row.get("AMOUNT"))
        bucket = out.setdefault(code, {}).setdefault(report_date, {})
        existing = bucket.get(item_code)
        if existing is not None and existing.get("amount") is not None and amount is None:
            if name and not existing.get("name"):
                existing["name"] = name
            continue
        bucket[item_code] = {
            "name": name or (existing or {}).get("name", ""),
            "amount": amount,
        }
    return out


def fetch_balances(
    date_groups: dict[str, list[str]],
    *,
    workers: int = 4,
    failures: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, dict[str, dict[str, Any]]]]:
    """按报告期分组批量拉资产负债表，合并成 {代码: {报告期: {科目: {...}}}}。

    单个报告期/批次请求失败或首页返回空数据时，跳过该批次并记入 failures
    （{report_date, codes, reason}），不拖垮其它批次，也不落半成品数据。
    """
    jobs: list[tuple[str, list[str]]] = []
    for report_date, codes in date_groups.items():
        unique = sorted(set(codes))
        for start in range(0, len(unique), BALANCE_BATCH):
            jobs.append((report_date, unique[start : start + BALANCE_BATCH]))
    if not jobs:
        return {}

    def work(job: tuple[str, list[str]]) -> dict[str, dict[str, dict[str, dict[str, Any]]]]:
        report_date, chunk = job
        try:
            session = _session()
            merged: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
            page = 1
            while page <= BALANCE_MAX_PAGES:
                payload = _get_json(session, balance_params(report_date, chunk, page))
                result = payload.get("result") or {}
                data = result.get("data") if isinstance(result, dict) else None
                rows = data if isinstance(data, list) else []
                if not rows:
                    if page == 1:
                        raise RuntimeError("返回数据为空")
                    break
                part = parse_balance_rows(rows)
                for code, dates in part.items():
                    target = merged.setdefault(code, {})
                    for day, items in dates.items():
                        target.setdefault(day, {}).update(items)
                try:
                    pages = int(result.get("pages") or 1)
                except (TypeError, ValueError):
                    pages = 1
                if page >= pages:
                    break
                page += 1
            return merged
        except Exception as exc:  # noqa: BLE001 - 单批次失败保留旧快照
            reason = str(exc) or exc.__class__.__name__
            logger.warning(
                "港股资产负债表 %s 有 %d 只取不到：%s",
                report_date,
                len(chunk),
                reason,
            )
            if failures is not None:
                failures.append(
                    {
                        "report_date": report_date,
                        "codes": list(chunk),
                        "reason": reason,
                    }
                )
            return {}

    out: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
    with ThreadPoolExecutor(max_workers=max(workers, 1)) as pool:
        for part in pool.map(work, jobs):
            for code, dates in part.items():
                target = out.setdefault(code, {})
                for day, items in dates.items():
                    target.setdefault(day, {}).update(items)
    return out


def parse_org_profiles(rows: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = _code(row)
        if not code:
            continue
        out[code] = {
            "org_name": str(row.get("ORG_NAME") or "").strip(),
            "industry_l1": str(row.get("BELONG_INDUSTRY") or "").strip(),
            "auditor": str(row.get("ACCOUNT_FIRM") or "").strip(),
            "main_business": str(row.get("MAIN_BUSINESS") or "").strip(),
            "fiscal_year_end": str(row.get("YEAR_SETTLE_DAY") or "").strip(),
            "org_type": str(row.get("ORG_TYPE") or "").strip(),
            "listing_date": _date_text(row.get("LISTING_DATE")),
            "currency": str(row.get("CURRENCY") or "").strip(),
        }
    return out


def parse_security_profiles(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = _code(row)
        if not code:
            continue
        raw_board = str(row.get("BOARD") or "").strip()
        board = "GEM" if raw_board in {"创业板", "GEM"} else raw_board
        connect = (
            str(row.get("GANGGUTONGBIAODISHEN") or "").strip() == "是"
            or str(row.get("GANGGUTONGBIAODIHU") or "").strip() == "是"
        )
        trade_unit = _num(row.get("TRADE_UNIT"))
        out[code] = {
            "name": str(row.get("SECURITY_NAME_ABBR") or "").strip(),
            "security_type": str(row.get("SECURITY_TYPE") or "").strip(),
            "listing_date": _date_text(row.get("LISTING_DATE")),
            "board": board,
            "connect": connect,
            "trade_unit": int(trade_unit) if trade_unit is not None else None,
        }
    return out


def fetch_org_profiles(codes: list[str], *, workers: int = 4) -> dict[str, dict[str, str]]:
    if not codes:
        return {}
    chunks = [codes[i : i + PROFILE_BATCH] for i in range(0, len(codes), PROFILE_BATCH)]

    def work(chunk: list[str]) -> dict[str, dict[str, str]]:
        payload = _get_json(_session(), org_profile_params(chunk))
        result = payload.get("result") or {}
        data = result.get("data") if isinstance(result, dict) else None
        rows = data if isinstance(data, list) else []
        return parse_org_profiles(rows)

    out: dict[str, dict[str, str]] = {}
    with ThreadPoolExecutor(max_workers=max(workers, 1)) as pool:
        for part in pool.map(work, chunks):
            out.update(part)
    return out


def fetch_security_profiles(
    codes: list[str], *, workers: int = 4
) -> dict[str, dict[str, Any]]:
    if not codes:
        return {}
    chunks = [codes[i : i + PROFILE_BATCH] for i in range(0, len(codes), PROFILE_BATCH)]

    def work(chunk: list[str]) -> dict[str, dict[str, Any]]:
        payload = _get_json(_session(), security_info_params(chunk))
        result = payload.get("result") or {}
        data = result.get("data") if isinstance(result, dict) else None
        rows = data if isinstance(data, list) else []
        return parse_security_profiles(rows)

    out: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=max(workers, 1)) as pool:
        for part in pool.map(work, chunks):
            out.update(part)
    return out
