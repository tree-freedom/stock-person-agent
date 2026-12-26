"""iFinD（同花顺）MCP 数据服务客户端。

为什么走 iFinD 而不是自己拼数据源：赛道筛选要"别人整理好的行业分类"，
东财港股 F10 根本没有行业字段（公司概况那批报表名全是 success=false），
iFinD 的恒生行业分类是现成的。

容器出网能连 api-mcp.51ifind.com:8643（实测 TLS 通）；
凭据从密钥库取（见 `stock_agent.sources.kb`），不落 .env。

额度是硬约束：账号还在试用阶段，问官方也查不到上限。所以客户端自带每日调用硬上限，
超了直接抛错让调用方降级用旧数据，绝不"多试几次看看"。
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from stock_agent import connections
from stock_agent.config import get_settings
from stock_agent.mcp.client import McpClient, McpError
from stock_agent.sources import kb

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 60

# 服务名 → iFinD 的 MCP 路径
SERVERS: dict[str, str] = {
    "stock": "hexin-ifind-ds-stock-mcp",
    "fund": "hexin-ifind-ds-fund-mcp",
    "edb": "hexin-ifind-ds-edb-mcp",
    "news": "hexin-ifind-ds-news-mcp",
    "bond": "hexin-ifind-ds-bond-mcp",
    "global_stock": "hexin-ifind-ds-global-stock-mcp",
    "index": "hexin-ifind-ds-index-mcp",
    "future": "hexin-ifind-ds-futures-mcp",
    "enterprise": "kuaicha-enterprise-mcp",
    "law": "hexin-law-mcp",
    "market": "hexin-ifind-ds-mcp",
    "selfstock": "hexin-ifind-ds-selfstock-mcp",
    "help": "hexin-ifind-ds-help-mcp",
}


class IfindError(McpError):
    """iFinD 调用失败：网络、鉴权、参数、额度上限，都归到这里。"""


class IfindQuotaExceeded(IfindError):
    """当日调用次数用完了。调用方应该降级用旧数据，不要重试。"""


def _server_url(service: str) -> str:
    settings = get_settings()
    if service not in SERVERS:
        raise IfindError(f"没有这个 iFinD 服务：{service}")
    return f"{settings.ifind_mcp_base_url.rstrip('/')}/ds-mcp-servers/{SERVERS[service]}"


def _auth_token() -> str:
    """连接中心里填了令牌就用它；否则回退密钥库。"""
    settings = get_settings()
    token = connections.ifind_token(settings)
    if token:
        return token
    return kb.read_secret(settings.kb_secret_name)


# 传输层统一在 stock_agent.mcp.client；这里只声明 iFinD 自己的差异：
# 裸 token（不带 Bearer）、一个 base URL 下挂 13 个独立会话的子服务、按调用次数计额度。
_client = McpClient(
    label="iFinD",
    # 用 lambda 包一层，别把函数对象钉死在构造时：测试要能替换，运行时也该读最新配置
    url_for=lambda service: _server_url(service),
    token=lambda: _auth_token(),
    auth_header=lambda raw: raw,
    agent_name=lambda: get_settings().ifind_agent_name,
    timeout=TIMEOUT_SECONDS,
    error_cls=IfindError,
    gate=lambda: _consume_call(),
    check_tools=True,
    send_initialized=True,
)


def tools_of(service: str) -> set[str]:
    """某个服务有哪些工具。缓存住，别每次调用都问一遍。"""
    return _client.tools(service)


# ---------------- 每日调用上限 ----------------

_lock = threading.Lock()


def _state_path():
    settings = get_settings()
    return settings.ifind_state_dir / "calls.json"


def _today() -> str:
    settings = get_settings()
    return datetime.now(ZoneInfo(settings.app_timezone)).date().isoformat()


def _read_state() -> dict[str, Any]:
    path = _state_path()
    if not path.exists():
        return {"date": _today(), "count": 0}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"date": _today(), "count": 0}
    if not isinstance(data, dict):
        return {"date": _today(), "count": 0}
    return data


def daily_used() -> int:
    """今天已经用掉多少次。跨天自动归零。"""
    state = _read_state()
    if state.get("date") != _today():
        return 0
    return int(state.get("count") or 0)


def daily_remaining() -> int:
    settings = get_settings()
    return max(0, settings.ifind_daily_call_limit - daily_used())


def _consume_call() -> int:
    """记一次调用。超上限直接抛，不要"再试一次看看"。"""
    settings = get_settings()
    path = _state_path()
    with _lock:
        state = _read_state()
        today = _today()
        count = 0 if state.get("date") != today else int(state.get("count") or 0)
        if count >= settings.ifind_daily_call_limit:
            raise IfindQuotaExceeded(
                f"今天的 iFinD 调用次数用完了（{count}/{settings.ifind_daily_call_limit}）"
            )
        count += 1
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"date": today, "count": count}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    return count


def call(service: str, tool: str, params: dict[str, Any]) -> dict[str, Any]:
    """调一次 iFinD 工具，返回 tools/call 的原始结果。"""
    return _client.call(tool, params, channel=service)


def result_text(result: dict[str, Any]) -> str:
    """把 content 里的文本块拼起来。"""
    return _client.text_of(result)


# ---------------- 表格与数值 ----------------

def parse_md_tables(text: str) -> list[list[dict[str, str]]]:
    """把文本里的 markdown 表格拆成若干张表。一段文字里可能有多张表，不能混成一张。"""
    tables: list[list[dict[str, str]]] = []
    header: list[str] | None = None
    rows: list[dict[str, str]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("|"):
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if header is None:
                header = cells
                continue
            if all(set(c) <= set("-: ") and c for c in cells):
                continue
            rows.append({header[i]: cells[i] for i in range(min(len(header), len(cells)))})
            continue
        if rows:
            tables.append(rows)
        header = None
        rows = []
    if rows:
        tables.append(rows)
    return tables


def parse_md_table(text: str) -> list[dict[str, str]]:
    """第一张表。找不到表就返回空列表。"""
    tables = parse_md_tables(text)
    return tables[0] if tables else []


def result_payload(result: dict[str, Any]) -> dict[str, Any]:
    """把 tools/call 的文本解成外层 JSON。

    iFinD 的真实返回是 {"code":1,"data":{"answer":"表格文本","indicators_params":{...}}}，
    表格躲在 data.answer 这个字符串里，直接对原文找表格是找不到的。
    """
    text = result_text(result)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def tables_of(result: dict[str, Any]) -> list[dict[str, str]]:
    """结果里所有表格的行（多张表按出现顺序接在一起）。"""
    payload = result_payload(result)
    data = payload.get("data")
    if not isinstance(data, dict):
        return []
    rows: list[dict[str, str]] = []
    for value in data.values():
        if isinstance(value, str) and "|" in value:
            for table in parse_md_tables(value):
                rows.extend(table)
    return rows


_AMOUNT_RE = re.compile(r"^([-+]?[\d,]+(?:\.\d+)?)\s*(万亿|亿|万)?$")


def normalize_amount(raw: Any) -> float | None:
    """把"1,325.19亿"这类写法统一成元。取不到就 None，绝不当 0。

    当 0 是最危险的一种错：净现金缺口算成 0，港股一批股票会从"有净现金"翻成"无"。
    """
    if raw is None:
        return None
    text = str(raw).strip().replace(",", "").replace("\u2212", "-")
    if not text or text in {"-", "--", "—", "null", "None"}:
        return None
    match = _AMOUNT_RE.match(text)
    if not match:
        return None
    # 负数是值，不是缺失：净流出写成负的，不能当成"没数据"
    value = float(match.group(1))
    unit = match.group(2)
    if unit == "万亿":
        return value * 1e12
    if unit == "亿":
        return value * 1e8
    if unit == "万":
        return value * 1e4
    return value


# ---------------- 港股恒生行业 ----------------

# 一次查 10 只：实测 20 只一批时有约三成的批次 iFinD 会回空响应（同样的代码分两半问
# 就正常），10 只一批没再出现过空响应。宁可多花一半调用，也不拿空响应污染数据。
HK_BATCH_SIZE = 10
IFIND_HK_SUFFIX = ".HK"


def hk_ifind_code(code: str) -> str:
    """标的池里的港股代码 → iFinD 认的写法：00700 → 0700.HK。

    iFinD 的港股代码是四位前缀；标的池里是五位补零（00700）。两边必须对齐，
    对不上就会查不到值，还容易被误读成"这家没行业"。
    """
    digits = "".join(ch for ch in str(code) if ch.isdigit())
    if not digits:
        return ""
    return f"{int(digits):04d}{IFIND_HK_SUFFIX}"


def normalize_hk_code(raw: str) -> str:
    """iFinD 回的 0700.HK → 00700（标的池用的五位写法）。"""
    digits = "".join(ch for ch in str(raw) if ch.isdigit())
    if not digits:
        return ""
    return str(int(digits)).zfill(5)


def fetch_hk_industries(codes: list[str]) -> dict[str, str | None]:
    """一批港股的恒生一级行业。

    返回 {本地代码: 行业名 或 None}。查不到就是 None（真没归类），
    不能拿"未知"顶替 —— 顶替了就分不出"没归类"和"归到未知类"。

    iFinD 会把同一家公司的多地上市行一起吐出来（比亚迪会多一行 BYDDF.PQ），
    这里只认港股行。
    """
    if not codes:
        return {}
    # iFinD 代码 → 本地代码（00700）。查回来的行要反查回本地代码才落得了库。
    by_local: dict[str, str] = {}
    query_codes: list[str] = []
    for code in codes:
        ifind_code = hk_ifind_code(code)
        if ifind_code:
            query_codes.append(ifind_code)
            by_local[normalize_hk_code(ifind_code)] = str(code)
    # 只放真查到的：没回应的代码不进结果，调用方就知道它还没查到。
    result: dict[str, str | None] = {}
    if not query_codes:
        return result
    query = "、".join(query_codes) + " 恒生行业一级"
    payload = call("global_stock", "global_stock_profile", {"query": query})
    for row in tables_of(payload):
        row_code = ""
        industry: str | None = None
        for key, value in row.items():
            if not row_code and "代码" in key:
                row_code = str(value or "")
            if industry is None and "恒生行业" in key:
                industry = str(value or "").strip() or None
        local = by_local.get(normalize_hk_code(row_code))
        if local:
            result[local] = industry
    if not result:
        # 一行都没回 = 这次查询没成，不是"这批票都没行业"。空响应要是当成没行业，
        # 整批 20 只就会被写成"未归类"，后面再刷也刷不回来。
        raise IfindError(f"iFinD 对这 {len(query_codes)} 只港股没有返回任何行")
    return result


# ---------------- 日频估值（PE / PB） ----------------

# 一次最多问 3 个月：上限是「100 个自然日」，超过就抽稀。
# 实测：1/2/3 个月分别回 29/61/91 行 —— 正好等于区间里的自然日天数（含周末）；
# 4 个月（约 120 天）只回 100 行，按工作日筛完只剩 72 天，等于丢了半个月的日频。
# 3 个月最多 92 天，留 8 天余量。
DAILY_CHUNK_MONTHS = 3
# 两次调用之间至少隔 10 秒：连打是直接 429，而且响应里没有 Retry-After 可依。
DAILY_CALL_INTERVAL = 10.0
_last_daily_call = 0.0
_daily_lock = threading.Lock()


def ifind_code(market: str, code: str) -> str:
    """本地代码 → iFinD 写法。港股 00700 → 0700.HK；A 股 600887 → 600887.SH。

    港股那边已经有 hk_ifind_code，这里是给两个市场统一入口用的：
    调用方不该关心哪个市场要补哪个后缀。
    """
    if market == "HK":
        return hk_ifind_code(code)
    digits = "".join(ch for ch in str(code) if ch.isdigit())
    if len(digits) != 6:
        return ""
    if digits[0] == "6":
        return f"{digits}.SH"
    if digits[0] in {"4", "8"}:
        return f"{digits}.BJ"
    return f"{digits}.SZ"


def _throttle_daily() -> None:
    """把日频估值调用压到 10 秒一次。429 不是偶发，是默认行为。"""
    global _last_daily_call
    with _daily_lock:
        wait = DAILY_CALL_INTERVAL - (time.monotonic() - _last_daily_call)
        if wait > 0:
            time.sleep(wait)
        _last_daily_call = time.monotonic()


def chunk_months(start: date, end: date, months: int = DAILY_CHUNK_MONTHS):
    """把起止日期按自然月切段，切成 [(起, 止)]，止一律是段末。

    不按「N 个交易日」切是因为拿不到交易日历：切出来的段只要不超过 100 行就是好的，
    自然月最省事，跨不跨周末都无所谓。
    """
    if end < start:
        return []
    chunks = []
    cursor = start
    while cursor <= end:
        month_index = cursor.month - 1 + months
        year = cursor.year + month_index // 12
        month = month_index % 12 + 1
        # 段末 = 下个月的 1 号减一天；月末溢出由 calendar 语义兜住（这里用下月 1 号 − 1 天）
        next_first = date(year, month, 1)
        chunk_end = min(next_first - timedelta(days=1), end)
        chunks.append((cursor, chunk_end))
        cursor = chunk_end + timedelta(days=1)
    return chunks


def _cell(row: dict[str, str], *keywords: str) -> str:
    """按表头名字取值。列序靠不住：同一组指标换个时间问，PE/PB 会换位置。"""
    for key, value in row.items():
        if all(word in key for word in keywords):
            return str(value or "").strip()
    return ""


def _to_float(raw: str) -> float | None:
    """取不到就是 None，绝不当 0 —— 0 会让分位数直接错到最低那一档。"""
    text = str(raw or "").strip().replace(",", "")
    if not text or text in {"-", "--", "—", "null", "None"}:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    return value if value == value else None


def _is_weekend(day: str) -> bool:
    try:
        return date(int(day[0:4]), int(day[4:6]), int(day[6:8])).weekday() >= 5
    except (TypeError, ValueError):
        return False


def daily_valuation_rows(result: dict[str, Any]) -> list[tuple[str, float | None, float | None]]:
    """从一次查询结果里取出 (日期, PE, PB)。

    非交易日也会回行，值是上一交易日的结转（20260703–0705 三行完全相同）。
    周末一定不是交易日，直接按日期剔掉 —— 913 行里有 262 行是周末。

    工作日的节假日结转还在（港股一年十几天）。它没法靠数值判断：真·横盘那天
    的 PE/PB 也和前一天一模一样，按「和前一天相同」筛会误删真实数据。
    这些行只是把已有的水平重复了几次，分位数是有序的，影响有限 —— 认这个残差，
    不假装能干净地剔掉。
    """
    rows: list[tuple[str, float | None, float | None]] = []
    for row in tables_of(result):
        day = _cell(row, "日期")
        if not day or _is_weekend(day):
            continue
        rows.append((day, _to_float(_cell(row, "市盈率")), _to_float(_cell(row, "市净率"))))
    return rows


def _call_with_backoff(
    service: str, tool: str, params: dict[str, Any], attempts: int = 3
) -> dict[str, Any]:
    """429 就退避重试。

    限流是默认行为而不是偶发：实测隔 1–2 秒连打必 429，隔 10 秒才稳。
    但稳是概率意义上的，所以真要撞上还得重试 —— 直接把这只票判失败，
    下次补就得整段重来。
    """
    pause = 20.0
    for attempt in range(attempts):
        try:
            return call(service, tool, params)
        except IfindError as exc:
            if "429" not in str(exc) or attempt == attempts - 1:
                raise
            logger.warning("iFinD 限流，%s 秒后重试：%s", int(pause), exc)
            time.sleep(pause)
            pause *= 2
    raise IfindError("iFinD 重试次数用完")


def fetch_daily_valuation(
    market: str, code: str, start: date, end: date
) -> list[tuple[str, float | None, float | None]]:
    """一只票一段区间的日频 PE / PB。按 4 个月切窗逐段问，段间至少隔 10 秒。"""
    symbol = ifind_code(market, code)
    if not symbol:
        raise IfindError(f"认不出的代码：{market} {code}")
    service = "global_stock" if market == "HK" else "stock"
    tool = "global_stock_quotes" if market == "HK" else "get_stock_performance"
    collected: dict[str, tuple[str, float | None, float | None]] = {}
    for lower, upper in chunk_months(start, end):
        window = f"{lower:%Y年%m月%d日}至{upper:%Y年%m月%d日}"
        _throttle_daily()
        result = _call_with_backoff(
            service, tool, {"query": f"{symbol} {window}的市盈率TTM、市净率"}
        )
        chunk = daily_valuation_rows(result)
        # 一次问两个指标时 PB 那一列会整段消失（实测：2024-06~08 三个月
        # 一行 PB 都没有，单独问同一个窗口就有值）。全空就当列被吞了，补问一次。
        if chunk and all(pb is None for _, _, pb in chunk):
            logger.warning("%s %s 这一段的 PB 列没回来，单独补问", symbol, window)
            _throttle_daily()
            retry = _call_with_backoff(
                service, tool, {"query": f"{symbol} {window}的市净率"}
            )
            fixed = {day: pb for day, _, pb in daily_valuation_rows(retry)}
            chunk = [(day, pe, fixed.get(day, pb)) for day, pe, pb in chunk]
        for day, pe, pb in chunk:
            if pe is None and pb is None:
                continue
            collected[day] = (day, pe, pb)
    return [collected[day] for day in sorted(collected)]
