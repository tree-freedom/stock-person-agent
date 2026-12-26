"""统一实时行情缓存：短 TTL 合并、单飞、总预算封顶、失败退避。

单只（/api/training/quote）与自选列表（/api/watchlist）都从这里取价：
- 同一只票 5 秒内只向上游取一次；同一时刻只允许一轮批量调用在飞；
- 每分钟最多 30 批上游请求（每批 60 只），超预算直接返回上次快照；
- 连续拿不到行情时按 30 / 60 / 120 秒退避，期间继续返回旧值（不抛错、不清空）。
"""

from __future__ import annotations

import bisect
import logging
import math
import threading
import time
from collections import deque
from collections.abc import Iterable
from datetime import date, datetime
from datetime import time as dt_time
from typing import Any
from zoneinfo import ZoneInfo

from stock_agent.sources import tencent

logger = logging.getLogger(__name__)

SHANGHAI = ZoneInfo("Asia/Shanghai")

# 行情快照 TTL：合并同一拍内多个页面的请求（个股 10 秒 / 自选 30 秒轮询）。
CACHE_TTL_SECONDS = 5.0
# 失败退避档位（秒），成功后清零。
FAILURE_BACKOFF_SECONDS = (30.0, 60.0, 120.0)
# 全局预算：每分钟最多向腾讯发多少批批量请求（每批 60 只）。
BUDGET_PER_MINUTE = 30
BUDGET_WINDOW_SECONDS = 60.0
_BATCH_SIZE = max(1, int(tencent.BATCH))

# 交易时段（北京时间）：A 股含集合竞价；港股按连续交易时段粗判，不含节假日日历。
_A_WINDOWS = ((dt_time(9, 15), dt_time(11, 30)), (dt_time(13, 0), dt_time(15, 0)))
_HK_WINDOWS = ((dt_time(9, 30), dt_time(12, 0)), (dt_time(13, 0), dt_time(16, 0)))

_LOCK = threading.Lock()
_FETCH_LOCK = threading.Lock()
_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_BUDGET: deque[float] = deque()
_BACKOFF_UNTIL = 0.0
_FAILURES = 0


def _now() -> float:
    return time.monotonic()


def clear_cache() -> None:
    """清空缓存、预算与退避状态（测试与进程重启式重置用）。"""
    global _BACKOFF_UNTIL, _FAILURES
    with _LOCK:
        _CACHE.clear()
        _BUDGET.clear()
        _BACKOFF_UNTIL = 0.0
        _FAILURES = 0


def _normalize(symbols: Iterable[str]) -> list[str]:
    wanted: list[str] = []
    seen: set[str] = set()
    for raw in symbols:
        bare = str(raw or "").strip()
        if bare.startswith("v_"):
            bare = bare[2:]
        if bare and bare not in seen:
            seen.add(bare)
            wanted.append(bare)
    return wanted


def _snapshot_locked(symbols: list[str]) -> dict[str, dict[str, Any]]:
    return {"v_" + symbol: _CACHE[symbol][1] for symbol in symbols if symbol in _CACHE}


def _snapshot(symbols: list[str]) -> dict[str, dict[str, Any]]:
    with _LOCK:
        return _snapshot_locked(symbols)


def _reserve_budget(now: float, cost: int) -> bool:
    """在 _LOCK 内调用：按批次数占用本分钟预算，不够就拒绝。"""
    while _BUDGET and now - _BUDGET[0] >= BUDGET_WINDOW_SECONDS:
        _BUDGET.popleft()
    if len(_BUDGET) + cost > BUDGET_PER_MINUTE:
        return False
    for _ in range(cost):
        _BUDGET.append(now)
    return True


def get_quotes(symbols: Iterable[str]) -> dict[str, dict[str, Any]]:
    """取实时快照，返回 {v_symbol: quote}；取不到的 symbol 不出现。

    缓存里的旧值在失败、退避或超预算时照常返回（页面显示上次价 + 上次时间）。
    """
    global _BACKOFF_UNTIL, _FAILURES
    wanted = _normalize(symbols)
    if not wanted:
        return {}

    now = _now()
    with _LOCK:
        stale = [
            symbol
            for symbol in wanted
            if symbol not in _CACHE or now - _CACHE[symbol][0] >= CACHE_TTL_SECONDS
        ]
    if not stale:
        return _snapshot(wanted)

    with _FETCH_LOCK:
        now = _now()
        with _LOCK:
            stale = [
                symbol
                for symbol in wanted
                if symbol not in _CACHE or now - _CACHE[symbol][0] >= CACHE_TTL_SECONDS
            ]
            if not stale:
                return _snapshot_locked(wanted)
            if now < _BACKOFF_UNTIL:
                return _snapshot_locked(wanted)
            cost = math.ceil(len(stale) / _BATCH_SIZE)
            if not _reserve_budget(now, cost):
                logger.info("行情请求超出每分钟预算，先返回上次快照")
                return _snapshot_locked(wanted)

        raw: dict[str, dict[str, Any]] = {}
        try:
            raw = tencent.quotes(stale) or {}
        except Exception:  # noqa: BLE001 - 行情失败不能拖垮接口
            logger.warning("行情批量取价失败", exc_info=True)
            raw = {}

        fetched_at = _now()
        found = 0
        with _LOCK:
            for symbol in stale:
                quote = raw.get("v_" + symbol) or raw.get(symbol)
                if isinstance(quote, dict) and quote:
                    _CACHE[symbol] = (fetched_at, quote)
                    found += 1
            if found:
                _FAILURES = 0
                _BACKOFF_UNTIL = 0.0
            else:
                _FAILURES += 1
                step = min(_FAILURES - 1, len(FAILURE_BACKOFF_SECONDS) - 1)
                wait = FAILURE_BACKOFF_SECONDS[step]
                _BACKOFF_UNTIL = fetched_at + wait
                logger.warning("行情取不到，退避 %.0f 秒（第 %s 次）", wait, _FAILURES)
            return _snapshot_locked(wanted)


def _in_window(moment: dt_time, windows: tuple[tuple[dt_time, dt_time], ...]) -> bool:
    return any(start <= moment <= end for start, end in windows)


def _a_trade_day(today: date) -> bool:
    """A 股交易日：已有交易日历可用就按日历，拉不到退回工作日。"""
    try:
        from stock_agent.sources.market import _trade_calendar

        days = _trade_calendar()
    except Exception:  # noqa: BLE001 - 日历只是少空转，挂了按工作日
        return True
    if not days or days[-1] < today:
        return True
    index = bisect.bisect_left(days, today)
    return index < len(days) and days[index] == today


def market_open(market: str | None = None, now: datetime | None = None) -> bool:
    """当前是否在交易时段（北京时间）。market 为 A / HK；不传表示任一市场开着。"""
    if now is None:
        current = datetime.now(SHANGHAI)
    elif now.tzinfo is None:
        current = now.replace(tzinfo=SHANGHAI)
    else:
        current = now.astimezone(SHANGHAI)
    if current.weekday() >= 5:
        return False
    moment = current.time()
    key = (market or "").strip().upper()
    if key == "HK":
        return _in_window(moment, _HK_WINDOWS)
    a_open = _in_window(moment, _A_WINDOWS) and _a_trade_day(current.date())
    if key == "A":
        return a_open
    return a_open or _in_window(moment, _HK_WINDOWS)
