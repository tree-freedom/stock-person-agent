"""百度股市通的港股估值序列（走 akshare 的 stock_hk_valuation_baidu）。

为什么用它：东财没有港股历史估值表（F10 里 PE_TTM / PB_TTM 的历史列是重复填充的
当前值），iFinD 能逐只取但 10 秒一次、200 次/天，两千多只港股跑不动。
百度股市通给的是三年日频序列，实测 0.14 秒一只、没有额度，全市场六分钟能跑完。

接口实情（写下来免得以后当成官方 API）：
- akshare 打的是 https://finance.baidu.com/opendata，resource_id=51171，
  带 dspName=iphone、client=app —— 是百度 App 图表用的内部数据网关，
  不是公开文档接口，字段和参数随时可能变。
- 返回只有「日期 + 数值」两列，没有 EPS / 币种。

三个必须处理的数据坑：
一、日期是**自然日**不是交易日：近三年 1096 行，周末和假期是把前一天的值抄一遍。
   直接拿去算分位，非交易日会被当成样本重复计数，分位分布就歪了。
   这里用 _dedupe() 把连续重复的点压掉（相邻两天数值一模一样就只留第一天）。
二、period="全部" 只有 600 个点（2002 年起，平均半月一个），是抽稀过的，
   不能拿来算长周期分位。能用的只有「近三年」。
三、负 PE 原样返回（福寿园给的是 -29.85），不在这一层处理 ——
   「负 PE 不是便宜」的剔除规则在 valuation._percentile 里。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import requests

logger = logging.getLogger(__name__)

# 接口同 akshare 的 stock_hk_valuation_baidu，这里自己打是为了能设超时：
# akshare 那层没给 socket 超时，一个挂死的连接会把整轮回填永远卡住
# （实测踩过：两千多只跑了一刻钟一行都没写进去，进程还活着）。
BAIDU_URL = "https://finance.baidu.com/opendata"
RESOURCE_ID = "51171"
TIMEOUT = 20

_LOCAL = threading.local()


def _session() -> requests.Session:
    """每个线程一个会话：requests 的 Session 不是线程安全的。"""
    session = getattr(_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update({"User-Agent": "Mozilla/5.0"})
        _LOCAL.session = session
    return session

# 「全部」是抽稀过的（600 个点），只有近三年是真日频
DEFAULT_PERIOD = "近三年"
PE_INDICATOR = "市盈率(TTM)"
PB_INDICATOR = "市净率"
# 实测 0.14 秒/只；并发 4 路 + 最小间隔，别把对方打疼
WORKERS = 4
MIN_INTERVAL = 0.04
RETRIES = 2

_LOCK = threading.Lock()
_LAST_CALL = [0.0]


def _throttle() -> None:
    with _LOCK:
        gap = time.monotonic() - _LAST_CALL[0]
        if gap < MIN_INTERVAL:
            time.sleep(MIN_INTERVAL - gap)
        _LAST_CALL[0] = time.monotonic()


def _params(code: str, indicator: str, period: str) -> dict[str, str]:
    return {
        "openapi": "1",
        "dspName": "iphone",
        "tn": "tangram",
        "client": "app",
        "query": indicator,
        "code": code,
        "word": "",
        "resource_id": RESOURCE_ID,
        "market": "hk",
        "tag": indicator,
        "chart_select": period,
        "industry_select": "",
        "skip_industry": "1",
        "finClientType": "pc",
    }


def _points(payload: dict) -> list[list]:
    """从百度的多层响应里挖出 [[日期, 数值], ...]。"""
    try:
        body = payload["Result"][0]["DisplayData"]["resultData"]["tplData"]["result"][
            "chartInfo"
        ][0]["body"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(f"百度返回结构和预期不一样：{exc}") from exc
    return body or []


def _raw(code: str, indicator: str, period: str) -> list[tuple[str, float | None]]:
    """一次请求取一个指标。失败重试两次，仍失败抛出去由调用方记账。"""
    last: Exception | None = None
    for attempt in range(RETRIES + 1):
        try:
            _throttle()
            response = _session().get(
                BAIDU_URL, params=_params(code, indicator, period), timeout=TIMEOUT
            )
            response.raise_for_status()
            out: list[tuple[str, float | None]] = []
            for item in _points(response.json()):
                text = str(item[0])[:10] if item else ""
                if not text:
                    continue
                try:
                    number = float(item[1])
                except (TypeError, ValueError, IndexError):
                    number = None
                if number is not None and number != number:  # NaN
                    number = None
                out.append((text, number))
            if not out:
                raise RuntimeError("百度返回了空序列")
            return out
        except Exception as exc:  # noqa: BLE001 - 网络抖动重试
            last = exc
            time.sleep(0.4 * (attempt + 1))
    raise RuntimeError(f"百度估值 {code} {indicator} 取不到：{last}")


def _dedupe(rows: list[tuple[str, float | None]]) -> list[tuple[str, float | None]]:
    """把自然日序列压成「数值真变了」的点。

    百度按自然日给，周末假期抄前一天的值。不压掉的话三年 1096 个点里
    只有约 750 个是真交易日，剩下 350 个重复值会把分位的分母撑大，
    让「当前值排在第几成」偏向反方向。
    压的规则是「和前一个有值的点相同就丢」，不是按星期几判断 ——
    港股的假期不规律，按星期几会误伤。
    """
    out: list[tuple[str, float | None]] = []
    last_value: float | None = None
    for day, value in rows:
        if out and value == last_value:
            continue
        out.append((day, value))
        last_value = value
    return out


def hk_valuation(
    code: str, indicator: str = PE_INDICATOR, period: str = DEFAULT_PERIOD
) -> list[tuple[str, float | None]]:
    """一只港股某个估值指标的日频序列（已去重成真交易日）。"""
    return _dedupe(_raw(code, indicator, period))


def hk_series(
    code: str, period: str = DEFAULT_PERIOD
) -> list[tuple[str, float | None, float | None]]:
    """一只港股的 (日期, PE, PB)。

    两个指标分别请求，再按日期对齐：百度没有一次给多个指标的接口。

    交易日以 PE 序列为准（PE 每天跟着价格动，去重后约等于真交易日数），
    PB 只在这个日期集合上取值，**不按值去重**：百度的 PB 只有两位小数
    （长和三年里一共 26 个取值：0.25 ~ 0.50），按值去重会把大半个序列压没。
    某天没有 PB 就留 None，不拿相邻日期的值填。
    """
    pe_rows = hk_valuation(code, PE_INDICATOR, period)
    pb_map = dict(_raw(code, PB_INDICATOR, period))
    return [(day, pe, pb_map.get(day)) for day, pe in pe_rows]


def fetch_many(
    codes: Sequence[str],
    workers: int = WORKERS,
    progress: Callable[[int, int], None] | None = None,
) -> tuple[dict[str, list[tuple[str, float | None, float | None]]], dict[str, str]]:
    """并发取一批港股的 (日期, PE, PB)。返回 (成功, 失败原因)。"""
    ok: dict[str, list[tuple[str, float | None, float | None]]] = {}
    failed: dict[str, str] = {}
    done = 0
    total = len(codes)
    lock = threading.Lock()

    def work(code: str) -> tuple[str, list | None, str | None]:
        try:
            return code, hk_series(code), None
        except Exception as exc:  # noqa: BLE001 - 单只失败只影响这一只
            return code, None, str(exc)[:200]

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for code, rows, error in pool.map(work, codes):
            with lock:
                done += 1
                if rows:
                    ok[code] = rows
                elif error:
                    failed[code] = error
            if progress and (done % 200 == 0 or done == total):
                progress(done, total)
    return ok, failed


def coverage(code: str) -> dict[str, Any]:
    """体检用：这只票的百度序列有多长。"""
    try:
        rows = hk_series(code)
    except Exception as exc:  # noqa: BLE001
        return {"code": code, "ok": False, "error": str(exc)[:200]}
    return {
        "code": code,
        "ok": bool(rows),
        "points": len(rows),
        "first": rows[0][0] if rows else "",
        "last": rows[-1][0] if rows else "",
    }
