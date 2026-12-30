"""官方指数对照（自定义指数 A 批）：六条官方指数的点位、区间涨跌与银行 / 四大行权重。

只做官方对照，不含自建指数（B 批另做）。边界：
- 点位、当日涨跌、区间涨跌来自新浪财经（第三方转发），卡片必须写明「点位为第三方转发，
  以指数公司公布为准」；官方指数含四大行，仅作对照。
- 银行 / 四大行权重来自中证指数官网的成分权重表（xls）与恒生指数公司资料表（pdf），
  每条都带截至日期与官网来源链接。中证 500 成分不含四大行，0.00% 是核对过的真实值；
  取不到时是 None，不是 0。
- 缓存分两层：进程内 TTL + official_index_cache 表跨重启保留上次成功值（恒生资料表
  PDF 4MB 左右，冷启动要十几秒，重启后直接用库里的上次成功值）。刷新失败时退回
  上次成功的缓存并在返回里标 cached 与原日期；没有缓存就返回 unavailable（页面显示
  「暂不可用」），绝不用 0 或拿旧日期冒充当前值。
"""

from __future__ import annotations

import bisect
import calendar
import io
import json
import logging
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import requests
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

SINA_QUOTE_URL = "https://hq.sinajs.cn/list={symbol}"
SINA_HEADERS = {
    "Referer": "https://finance.sina.com.cn",
    "User-Agent": "Mozilla/5.0",
}
TENCENT_KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
# 恒生综合指数腾讯日线是旧数据（停在 2011 年），只能走新浪港股指数日线（返回 JS 混淆串，
# 用 py_mini_racer + akshare 的 hk_js_decode 解码，约 0.2 秒；不走 akshare 串行闸，
# 否则后台同步占着闸时会平白超时）。
SINA_HK_KLINE_URL = "https://finance.sina.com.cn/stock/hkstock/{symbol}/klc2_kl.js"
_CSINDEX_WEIGHTS_URL = (
    "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile"
    "/closeweight/{code}closeweight.xls"
)
_HSI_FACTSHEET_URL = (
    "https://www.hsi.com.hk/api/wsit-hsi-ddoc-ea-public-website-proxy/v1/content"
    "/gcs/download?resource=/public-website/webapp/factsheets/zh-cn/{series}.pdf"
)

BIG4_A_CODES = frozenset({"601398", "601288", "601988", "601939"})
BIG4_NAMES = ("建设银行", "工商银行", "中国银行", "农业银行")


@dataclass(frozen=True)
class OfficialIndex:
    market: str
    code: str
    name: str
    sina_symbol: str
    official_url: str
    weights_url: str
    weights_kind: str  # "csindex" | "hsi"
    weights_note: str = ""


OFFICIAL_INDEXES: tuple[OfficialIndex, ...] = (
    OfficialIndex(
        market="A",
        code="000001",
        name="上证指数",
        sina_symbol="sh000001",
        official_url="https://www.csindex.com.cn/#/indices/family/detail?indexCode=000001",
        weights_url=_CSINDEX_WEIGHTS_URL.format(code="000001"),
        weights_kind="csindex",
    ),
    OfficialIndex(
        market="A",
        code="000300",
        name="沪深300",
        sina_symbol="sh000300",
        official_url="https://www.csindex.com.cn/#/indices/family/detail?indexCode=000300",
        weights_url=_CSINDEX_WEIGHTS_URL.format(code="000300"),
        weights_kind="csindex",
    ),
    OfficialIndex(
        market="A",
        code="000905",
        name="中证500",
        sina_symbol="sh000905",
        official_url="https://www.csindex.com.cn/#/indices/family/detail?indexCode=000905",
        weights_url=_CSINDEX_WEIGHTS_URL.format(code="000905"),
        weights_kind="csindex",
    ),
    OfficialIndex(
        market="HK",
        code="HSI",
        name="恒生指数",
        sina_symbol="hkHSI",
        official_url="https://www.hsi.com.hk/eng/indexes/all-indexes/hsi",
        weights_url=_HSI_FACTSHEET_URL.format(series="hsi"),
        weights_kind="hsi",
        weights_note="恒生指数成分不含农业银行",
    ),
    OfficialIndex(
        market="HK",
        code="HSCEI",
        name="恒生中国企业指数",
        sina_symbol="hkHSCEI",
        official_url="https://www.hsi.com.hk/eng/indexes/all-indexes/hscei",
        weights_url=_HSI_FACTSHEET_URL.format(series="hscei"),
        weights_kind="hsi",
    ),
    OfficialIndex(
        market="HK",
        code="HSCI",
        name="恒生综合指数",
        sina_symbol="hkHSCI",
        official_url="https://www.hsi.com.hk/eng/indexes/all-indexes/hsci",
        weights_url=_HSI_FACTSHEET_URL.format(series="hsci"),
        weights_kind="hsi",
        weights_note="资料表只公布前十大成分，农业银行未进前十大；显示值为前十大口径下限",
    ),
)

NOTES = {
    "big4": "官方指数含四大行，仅作对照",
    "quote": "点位为第三方转发，以指数公司公布为准",
}

# 进程内 TTL 缓存 + official_index_cache 表做跨重启缓存；取不到就如实标 unavailable。
# 权重是指数公司月度资料表（页面带截至日期），7 天刷新一次足够，避免每次都等 4MB PDF。
QUOTE_TTL_SECONDS = 60.0
HISTORY_TTL_SECONDS = 6 * 3600.0
WEIGHTS_TTL_SECONDS = 7 * 24 * 3600.0

_LOCK = threading.Lock()
_QUOTE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_HISTORY_CACHE: dict[str, tuple[float, list[tuple[str, float]]]] = {}
_WEIGHTS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def clear_cache() -> None:
    """测试与手动刷新用：清空三路进程内缓存。"""
    with _LOCK:
        _QUOTE_CACHE.clear()
        _HISTORY_CACHE.clear()
        _WEIGHTS_CACHE.clear()


def _session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False
    return session


def _number(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result == result else None


def _normalize_date(raw: Any) -> str:
    if isinstance(raw, float):
        raw = int(raw)
    text = str(raw).strip()
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    match = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})", text)
    if match:
        return (
            f"{int(match.group(1)):04d}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"
        )
    raise ValueError(f"日期格式无法识别：{raw!r}")


def fetch_quote(index: OfficialIndex) -> dict[str, Any]:
    """新浪实时快照（第三方转发）：返回最新点位、昨收算的当日涨跌、行情时间。"""
    response = _session().get(
        SINA_QUOTE_URL.format(symbol=index.sina_symbol),
        headers=SINA_HEADERS,
        timeout=10,
    )
    response.raise_for_status()
    text = response.content.decode("gbk", errors="replace")
    match = re.search(r'="([^"]*)"', text)
    if not match:
        raise ValueError(f"{index.code} 行情为空")
    fields = match.group(1).split(",")
    if index.market == "A":
        if len(fields) < 32:
            raise ValueError(f"{index.code} 行情字段不足")
        prev_close = _number(fields[2])
        last = _number(fields[3])
        day = fields[30].strip()
        clock = fields[31].strip()
    else:
        if len(fields) < 19:
            raise ValueError(f"{index.code} 行情字段不足")
        prev_close = _number(fields[3])
        last = _number(fields[6])
        day = fields[17].strip().replace("/", "-")
        clock = fields[18].strip()
    if last is None or last <= 0:
        raise ValueError(f"{index.code} 最新点位无效")
    change_pct = None
    if prev_close is not None and prev_close > 0:
        change_pct = round((last / prev_close - 1) * 100, 2)
    as_of = f"{day} {clock[:5]}".strip()
    return {
        "last": round(last, 2),
        "change_pct": change_pct,
        "as_of": as_of or None,
        "source": "新浪财经",
    }


def _tencent_history(symbol: str) -> list[tuple[str, float]]:
    response = _session().get(
        TENCENT_KLINE_URL,
        params={"param": f"{symbol},day,,,700,"},
        timeout=15,
    )
    response.raise_for_status()
    payload = response.json()
    block = (payload.get("data") or {}).get(symbol) or {}
    rows = block.get("day") or block.get("qfqday") or []
    series: list[tuple[str, float]] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 3:
            continue
        day = str(row[0])[:10]
        close = _number(row[2])
        if len(day) == 10 and close is not None and close > 0:
            series.append((day, close))
    return series


def _parse_sina_hk_rows(rows: Any) -> list[tuple[str, float]]:
    series: list[tuple[str, float]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        day = str(row.get("date") or "")[:10]
        close = _number(row.get("close"))
        if len(day) == 10 and day[4] == "-" and close is not None and close > 0:
            series.append((day, close))
    return series


def _sina_hk_history(symbol: str) -> list[tuple[str, float]]:
    import py_mini_racer
    from akshare.stock.cons import hk_js_decode

    response = _session().get(
        SINA_HK_KLINE_URL.format(symbol=symbol),
        params={"d": "2023_5_01"},
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=15,
    )
    response.raise_for_status()
    parts = response.text.split("=")
    if len(parts) < 2:
        raise ValueError(f"{symbol} 新浪港股指数日线返回格式异常")
    encoded = parts[1].split(";")[0].replace('"', "")
    context = py_mini_racer.MiniRacer()
    context.eval(hk_js_decode)
    return _parse_sina_hk_rows(context.call("d", encoded))


def fetch_history(index: OfficialIndex) -> list[tuple[str, float]]:
    """指数日线：[(YYYY-MM-DD, 收盘), ...] 升序。

    A 股三条与 HSI / HSCEI 走腾讯日线（直接 JSON，不占 akshare 闸）；
    HSCI 腾讯数据停在 2011 年，走新浪日线。
    """
    if index.code == "HSCI":
        series = _sina_hk_history(index.code)
    else:
        series = _tencent_history(index.sina_symbol)
    if not series:
        raise ValueError(f"{index.code} 日线没有有效数据")
    series.sort()
    return series


def _pick_column(header: list[str], contains: str, *, fallback: int) -> int:
    for index, text in enumerate(header):
        if contains in str(text):
            return index
    return fallback


def _summarize_csindex(header: list[Any], rows: list[list[Any]]) -> dict[str, Any]:
    """从中证成分权重表的表头和行里算：截至日期、银行合计、四大行合计。"""
    texts = [str(cell) for cell in header]
    date_col = _pick_column(texts, "日期", fallback=0)
    code_col = _pick_column(texts, "Constituent Code", fallback=4)
    name_col = 5
    for index, text in enumerate(texts):
        if (
            ("成份券名称" in text or "Constituent Name" in text)
            and "英文" not in text
            and "Eng" not in text
        ):
            name_col = index
            break
    weight_col = _pick_column(texts, "权重", fallback=len(texts) - 1)
    as_of = ""
    bank_weight = 0.0
    big4_weight = 0.0
    big4_found = 0
    for row in rows:
        if len(row) <= max(date_col, code_col, name_col, weight_col):
            continue
        weight = _number(row[weight_col])
        if weight is None:
            continue
        if not as_of:
            try:
                as_of = _normalize_date(row[date_col])
            except ValueError:
                pass
        raw_code = row[code_col]
        if isinstance(raw_code, float):
            code = str(int(raw_code))
        else:
            code = str(raw_code).strip().split(".")[0]
        if code.isdigit():
            code = code.zfill(6)
        name = str(row[name_col]).strip()
        if "银行" in name:
            bank_weight += weight
        if code in BIG4_A_CODES:
            big4_weight += weight
            big4_found += 1
    if not as_of:
        raise ValueError("中证成分权重表缺少日期")
    return {
        "bank_pct": round(bank_weight, 2),
        "big4_pct": round(big4_weight, 2),
        "as_of": as_of,
        "note": "" if big4_found else "成分股中不含四大行",
    }


_HSI_AS_OF_RE = re.compile(r"所有数据截[至⾄]\s*(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日")
_HSI_ROW_RE = re.compile(r"^(\d{4})\s+\S+.*?([0-9]+(?:\.[0-9]+)?)\s*$")


def _parse_hsi_pages(pages: list[str], note: str) -> dict[str, Any]:
    """从恒生资料表 PDF 文本里取截至日期与四大行权重。

    HSCI 资料表还附了其他子指数页，只在第一张出现银行成分的页面（主指数成分表）
    里求和，避免把子指数页的重复权重加进来。
    """
    normalized = [unicodedata.normalize("NFKC", page or "") for page in pages]
    as_of = ""
    for page in normalized:
        match = _HSI_AS_OF_RE.search(page)
        if match:
            as_of = (
                f"{int(match.group(1)):04d}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"
            )
            break
    if not as_of:
        raise ValueError("恒生资料表缺少截至日期")
    for page in normalized:
        found: dict[str, float] = {}
        for line in page.splitlines():
            line = line.strip()
            row = _HSI_ROW_RE.match(line)
            if not row:
                continue
            weight = _number(row.group(2))
            if weight is None or weight <= 0 or weight >= 100:
                continue
            for bank in BIG4_NAMES:
                if bank in line:
                    found[row.group(1)] = weight
                    break
        if found:
            return {
                "bank_pct": None,
                "big4_pct": round(sum(found.values()), 2),
                "as_of": as_of,
                "note": note,
            }
    raise ValueError("恒生资料表未解析到四大行权重")


def fetch_weights(index: OfficialIndex) -> dict[str, Any]:
    """从指数公司官网取最新成分权重（中证 xls / 恒生资料表 pdf）。"""
    response = _session().get(
        index.weights_url,
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=30,
    )
    response.raise_for_status()
    if index.weights_kind == "csindex":
        import xlrd

        book = xlrd.open_workbook(file_contents=response.content)
        sheet = book.sheet_by_index(0)
        header = [sheet.cell_value(0, column) for column in range(sheet.ncols)]
        rows = [
            [sheet.cell_value(row, column) for column in range(sheet.ncols)]
            for row in range(1, sheet.nrows)
        ]
        summary = _summarize_csindex(header, rows)
        source_name = "中证指数官网"
    else:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(response.content))
        pages = [page.extract_text() or "" for page in reader.pages]
        summary = _parse_hsi_pages(pages, index.weights_note)
        source_name = "恒生指数公司资料表"
    return {
        "bank_pct": summary["bank_pct"],
        "big4_pct": summary["big4_pct"],
        "as_of": summary["as_of"],
        "note": summary["note"],
        "source_name": source_name,
        "source_url": index.official_url,
        "data_url": index.weights_url,
    }


def _cached(
    cache: dict[str, tuple[float, Any]],
    key: str,
    ttl: float,
    fetcher,
) -> tuple[Any, str, bool]:
    now = time.monotonic()
    with _LOCK:
        hit = cache.get(key)
    if hit is not None and now - hit[0] < ttl:
        return hit[1], "ok", False
    try:
        value = fetcher()
    except Exception as exc:  # noqa: BLE001 - 外部源失败要降级，不能把页面打成 500
        logger.warning("官方指数取数失败 %s：%s", key, exc)
        if hit is not None:
            return hit[1], "cached", False
        return None, "unavailable", False
    if not value:
        if hit is not None:
            return hit[1], "cached", False
        return None, "unavailable", False
    with _LOCK:
        cache[key] = (now, value)
    return value, "ok", True


def _minus_months(day: date, months: int) -> date:
    month_index = day.year * 12 + (day.month - 1) - months
    year, month_zero = divmod(month_index, 12)
    month = month_zero + 1
    result_day = min(day.day, calendar.monthrange(year, month)[1])
    return date(year, month, result_day)


def _compute_returns(
    series: list[tuple[str, float]] | None,
    quote: dict[str, Any] | None,
    quote_date: str | None,
) -> dict[str, Any]:
    empty = {
        "status": "unavailable",
        "one_month_pct": None,
        "ytd_pct": None,
        "one_year_pct": None,
        "as_of": None,
    }
    if not series:
        return empty
    points = list(series)
    if quote and quote_date and quote.get("last") is not None:
        last = float(quote["last"])
        if last > 0 and quote_date >= points[-1][0]:
            if quote_date == points[-1][0]:
                points[-1] = (quote_date, last)
            else:
                points.append((quote_date, last))
    latest_date, latest_close = points[-1]
    if latest_close <= 0:
        return empty
    try:
        latest_day = date.fromisoformat(latest_date)
    except ValueError:
        return empty
    dates = [point[0] for point in points]
    closes = [point[1] for point in points]

    def change(target: date) -> float | None:
        index = bisect.bisect_right(dates, target.isoformat()) - 1
        if index < 0:
            return None
        base = closes[index]
        if base <= 0:
            return None
        return round((latest_close / base - 1) * 100, 2)

    return {
        "status": "ok",
        "one_month_pct": change(_minus_months(latest_day, 1)),
        "ytd_pct": change(date(latest_day.year - 1, 12, 31)),
        "one_year_pct": change(_minus_months(latest_day, 12)),
        "as_of": latest_date,
    }


def _build_item(index: OfficialIndex) -> tuple[dict[str, Any], list[tuple[str, str, Any]]]:
    quote_data, quote_status, quote_refreshed = _cached(
        _QUOTE_CACHE, index.code, QUOTE_TTL_SECONDS, lambda: fetch_quote(index)
    )
    history_data, history_status, history_refreshed = _cached(
        _HISTORY_CACHE, index.code, HISTORY_TTL_SECONDS, lambda: fetch_history(index)
    )
    weights_data, weights_status, weights_refreshed = _cached(
        _WEIGHTS_CACHE, index.code, WEIGHTS_TTL_SECONDS, lambda: fetch_weights(index)
    )
    changed: list[tuple[str, str, Any]] = []
    if quote_refreshed and quote_data:
        changed.append(("quote", index.code, quote_data))
    if history_refreshed and history_data:
        changed.append(("history", index.code, history_data))
    if weights_refreshed and weights_data:
        changed.append(("weights", index.code, weights_data))
    quote = {
        "status": quote_status,
        "last": quote_data["last"] if quote_data else None,
        "change_pct": quote_data.get("change_pct") if quote_data else None,
        "as_of": quote_data.get("as_of") if quote_data else None,
        "source": "新浪财经",
    }
    quote_date = None
    if quote_data and quote_data.get("as_of"):
        quote_date = str(quote_data["as_of"])[:10]
    returns = _compute_returns(
        history_data if history_status != "unavailable" else None,
        quote_data,
        quote_date,
    )
    default_source = "中证指数官网" if index.weights_kind == "csindex" else "恒生指数公司资料表"
    weights = {
        "status": weights_status,
        "bank_pct": weights_data.get("bank_pct") if weights_data else None,
        "big4_pct": weights_data.get("big4_pct") if weights_data else None,
        "as_of": weights_data.get("as_of") if weights_data else None,
        "source_name": (weights_data.get("source_name") if weights_data else "") or default_source,
        "source_url": (
            (weights_data.get("source_url") if weights_data else "") or index.official_url
        ),
        "data_url": (weights_data.get("data_url") if weights_data else "") or index.weights_url,
        "note": (weights_data.get("note") if weights_data else "") or index.weights_note,
    }
    return (
        {
            "market": index.market,
            "code": index.code,
            "name": index.name,
            "symbol": index.sina_symbol,
            "official_url": index.official_url,
            "quote": quote,
            "returns": returns,
            "weights": weights,
        },
        changed,
    )


def _hydrate_from_db(db: Session) -> None:
    """把上次成功取到的缓存装回内存（保留原始抓取时间，用于 TTL 与降级）。"""
    if db is None:
        return
    try:
        from stock_agent.database import OfficialIndexCache

        rows = db.query(OfficialIndexCache).all()
    except Exception as exc:  # noqa: BLE001 - 缓存读失败不影响主流程
        logger.warning("读取官方指数缓存失败：%s", exc)
        return
    known_codes = {index.code for index in OFFICIAL_INDEXES}
    now_mono = time.monotonic()
    now_utc = datetime.now(UTC)
    with _LOCK:
        for row in rows:
            try:
                kind, code = str(row.cache_key).split(":", 1)
                if code not in known_codes or kind not in {"quote", "history", "weights"}:
                    continue
                payload = json.loads(row.payload_json)
                stored = row.stored_at
                if stored.tzinfo is None:
                    stored = stored.replace(tzinfo=UTC)
                age = max(0.0, (now_utc - stored).total_seconds())
                stored_mono = now_mono - age
                if kind == "history":
                    if not isinstance(payload, list) or not payload:
                        continue
                    value: Any = [(str(pair[0]), float(pair[1])) for pair in payload]
                    cache = _HISTORY_CACHE
                elif kind == "quote":
                    if not isinstance(payload, dict):
                        continue
                    value = payload
                    cache = _QUOTE_CACHE
                else:
                    if not isinstance(payload, dict):
                        continue
                    value = payload
                    cache = _WEIGHTS_CACHE
                current = cache.get(code)
                if current is None or current[0] < stored_mono:
                    cache[code] = (stored_mono, value)
            except Exception:  # noqa: BLE001 - 单条坏缓存跳过
                continue


def _persist_changed(db: Session | None, changed: list[tuple[str, str, Any]]) -> None:
    if db is None or not changed:
        return
    try:
        from stock_agent.database import OfficialIndexCache

        now = datetime.now(UTC)
        for kind, code, value in changed:
            key = f"{kind}:{code}"
            payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            row = db.get(OfficialIndexCache, key)
            if row is None:
                db.add(OfficialIndexCache(cache_key=key, payload_json=payload, stored_at=now))
            else:
                row.payload_json = payload
                row.stored_at = now
        db.commit()
    except Exception as exc:  # noqa: BLE001 - 缓存写失败不影响返回
        logger.warning("写入官方指数缓存失败：%s", exc)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass


def snapshot(db: Session | None = None) -> dict[str, Any]:
    """六条官方指数的对照快照；任何单条取数失败都只把该字段标 unavailable。"""
    _hydrate_from_db(db)
    with ThreadPoolExecutor(max_workers=len(OFFICIAL_INDEXES)) as pool:
        built = list(pool.map(_build_item, OFFICIAL_INDEXES))
    items = [item for item, _ in built]
    changed = [entry for _, entries in built for entry in entries]
    _persist_changed(db, changed)
    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "notes": dict(NOTES),
        "items": items,
    }
