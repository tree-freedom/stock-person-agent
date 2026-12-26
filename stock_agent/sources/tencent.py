"""腾讯行情接口：免鉴权、单次百毫秒级，作为 akshare(东财) 的主用替代。

两个接口：
- ``qt.gtimg.cn/q=<symbols>``                    实时快照，一次可批量 60 只
- ``web.ifzq.gtimg.cn/appstock/app/fqkline/get``  前复权日线

选它做主力不是因为"更快"，而是因为东财那两个接口会限流：
限流时 akshare 不报错，只返回空表或降级成只有 2000 只的精简表，
上游拿到的是一份"看起来正常"的残缺数据。腾讯这里是 404/空就明确失败，
调用方可以立刻退到下一个源。

券码约定与 ``market.tencent_symbol`` 一致：sh600519 / sz000001 / hk00700。
"""

from __future__ import annotations

import time
from collections.abc import Iterable
from typing import Any

import pandas as pd

QUOTE_URL = "https://qt.gtimg.cn/q={symbols}"
KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
MINUTE_URL = "https://web.ifzq.gtimg.cn/appstock/app/minute/query"

# 批量报价单次上限，超过腾讯会截断
BATCH = 60

# qt.gtimg.cn 的字段位置（~ 分隔，0 为市场标识）
_NAME, _CODE, _LAST, _PREV, _OPEN = 1, 2, 3, 4, 5
# A 股五档盘口：买一~买五 9..18、卖一~卖五 19..28（价、量交替）；港股这些位基本是 0
_BID_START, _ASK_START, _DEPTH_LEVELS = 9, 19, 5
_TIME, _HIGH, _LOW, _VOLUME, _AMOUNT = 30, 33, 34, 36, 37
_TURNOVER, _PE, _FLOAT_CAP, _TOTAL_CAP = 38, 39, 44, 45
# 注意：港股该位是英文名，不是市净率，只有 A 股可用
_PB = 46
# 仅 A 股可用：振幅、涨停价、跌停价（港股同位置是别的口径）
_AMPLITUDE, _LIMIT_UP, _LIMIT_DOWN = 43, 47, 48
# 仅 A 股可用：外盘 / 内盘（手）、量比、均价（港股 7 / 8 恒为 0，49 / 51 不是这两个口径）
_OUTER_VOLUME, _INNER_VOLUME = 7, 8
_VOLUME_RATIO, _AVG_PRICE = 49, 51
# 港股专用：52 周最高 / 最低、量比（A 股同位置是跌停价 / 量比 / 委差）
_HK_WEEK52_HIGH, _HK_WEEK52_LOW, _HK_VOLUME_RATIO = 48, 49, 50
# 分时：A 股 15:00 以后是盘后固定价格交易，港股 16:00 以后是收盘竞价，都不进分时图
_MINUTE_CUTOFF = {"A": "1500", "HK": "1600"}
_BAR_COLUMNS = ["日期", "开盘", "收盘", "最高", "最低", "成交量"]


def _session():
    import requests

    session = requests.Session()
    session.trust_env = False
    return session


def _float(value: Any) -> float | None:
    try:
        result = float(value)
        return result if result == result else None
    except (TypeError, ValueError):
        return None


def _field(fields: list[str], index: int) -> str:
    return fields[index] if index < len(fields) else ""


def _positive(value: Any) -> float | None:
    number = _float(value)
    return number if number is not None and number > 0 else None


def _depth_levels(fields: list[str], start: int) -> list[dict[str, float]]:
    """读五档：价、量都大于 0 才算一档（港股该位为 0，会得到空列表）。"""
    levels: list[dict[str, float]] = []
    for offset in range(_DEPTH_LEVELS):
        price = _positive(_field(fields, start + offset * 2))
        volume = _positive(_field(fields, start + offset * 2 + 1))
        if price is None or volume is None:
            continue
        levels.append({"price": price, "volume": volume})
    return levels


def _get(url: str, timeout: float) -> str:
    response = _session().get(url, timeout=timeout)
    response.raise_for_status()
    return response.content.decode("gbk", errors="replace")


def _parse_quote_block(block: str, market: str = "A") -> dict[str, Any] | None:
    if "~" not in block:
        return None
    fields = block.split('"')[1].split("~") if block.count('"') >= 2 else []
    if len(fields) <= _PB:
        return None
    price = _float(fields[_LAST])
    if price is None or price <= 0:
        return None
    amount = _float(fields[_AMOUNT])
    return {
        "code": fields[_CODE].strip(),
        "name": fields[_NAME].strip(),
        "last_price": price,
        "prev_close": _float(fields[_PREV]),
        "open": _float(fields[_OPEN]),
        "high": _float(fields[_HIGH]),
        "low": _float(fields[_LOW]),
        "volume": _float(fields[_VOLUME]),
        # A 股成交额单位是万元，港股是元；统一成元
        "amount": (amount * 1e4 if amount is not None and market == "A" else amount),
        # 港股这一位恒为 0（接口不给换手），按取不到处理，别显示成 0.00%
        "turnover_pct": _float(fields[_TURNOVER]) if market == "A" else None,
        "pe_ttm": _float(fields[_PE]),
        # 市值单位是亿元；统一成元（旧代码此处漏乘 1e8，和 akshare 口径对不上）
        "market_cap": (
            _float(fields[_TOTAL_CAP]) * 1e8 if _float(fields[_TOTAL_CAP]) else None
        ),
        "float_cap": (
            _float(fields[_FLOAT_CAP]) * 1e8 if _float(fields[_FLOAT_CAP]) else None
        ),
        "pb": _float(fields[_PB]) if market == "A" else None,
        "amplitude": _positive(_field(fields, _AMPLITUDE)) if market == "A" else None,
        "limit_up": _positive(_field(fields, _LIMIT_UP)) if market == "A" else None,
        "limit_down": _positive(_field(fields, _LIMIT_DOWN)) if market == "A" else None,
        # 仅 A 股：外盘 / 内盘（手）、均价；量比 A 股在 49、港股在 50
        "outer_volume": _float(_field(fields, _OUTER_VOLUME)) if market == "A" else None,
        "inner_volume": _float(_field(fields, _INNER_VOLUME)) if market == "A" else None,
        "volume_ratio": (
            _positive(_field(fields, _HK_VOLUME_RATIO))
            if market == "HK"
            else _positive(_field(fields, _VOLUME_RATIO))
        ),
        "avg_price": _positive(_field(fields, _AVG_PRICE)) if market == "A" else None,
        # 仅港股：52 周最高 / 最低
        "week52_high": _positive(_field(fields, _HK_WEEK52_HIGH)) if market == "HK" else None,
        "week52_low": _positive(_field(fields, _HK_WEEK52_LOW)) if market == "HK" else None,
        "bids": _depth_levels(fields, _BID_START),
        "asks": _depth_levels(fields, _ASK_START),
        "as_of": fields[_TIME].strip(),
    }


def _market_of(symbol: str) -> str:
    # quotes() 批量解析时拿到的是 "v_hk00700" 这种带前缀的键，先剥掉 v_
    bare = symbol[2:] if symbol.startswith("v_") else symbol
    return "HK" if bare.startswith("hk") else "A"


def quote(symbol: str, timeout: float = 10) -> dict[str, Any]:
    """单只实时快照。"""
    text = _get(QUOTE_URL.format(symbols=symbol), timeout)
    block = text.split(";")[0]
    parsed = _parse_quote_block(block, _market_of(symbol))
    if parsed is None:
        raise ValueError(f"{symbol} 行情格式异常")
    return parsed


def quotes(symbols: Iterable[str], timeout: float = 15) -> dict[str, dict[str, Any]]:
    """批量快照，返回 {symbol: quote}。失败的分片直接跳过，不拖垮整批。"""
    wanted = list(dict.fromkeys(symbols))
    result: dict[str, dict[str, Any]] = {}
    for offset in range(0, len(wanted), BATCH):
        batch = wanted[offset : offset + BATCH]
        try:
            text = _get(QUOTE_URL.format(symbols=",".join(batch)), timeout)
        except Exception:
            continue
        for block in text.split(";"):
            if "v_" not in block:
                continue
            head = block.split("=")[0].strip()
            parsed = _parse_quote_block(block, _market_of(head))
            if parsed is not None:
                result[head] = parsed
    return result


def _bars_frame(rows: list[Any] | None) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame(columns=_BAR_COLUMNS)
    frame = pd.DataFrame([row[:6] for row in rows], columns=_BAR_COLUMNS)
    for column in ("开盘", "收盘", "最高", "最低", "成交量"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame["日期"] = pd.to_datetime(frame["日期"], errors="coerce").dt.strftime("%Y-%m-%d")
    return frame.dropna(subset=["日期"]).reset_index(drop=True)


def daily_bars(symbol: str, days: int = 320, timeout: float = 15) -> pd.DataFrame:
    """前复权日线，列名对齐 akshare 的 stock_zh_a_hist(日期/开盘/收盘/最高/最低/成交量)。"""
    url = KLINE_URL + f"?param={symbol},day,,,{max(days, 1)},qfq"
    response = _session().get(url, timeout=timeout)
    response.raise_for_status()
    payload = response.json()
    block = (payload.get("data") or {}).get(symbol) or {}
    return _bars_frame(block.get("qfqday") or block.get("day") or [])


def period_bars(
    symbol: str, period: str = "week", days: int = 320, timeout: float = 15
) -> pd.DataFrame:
    """前复权周线 / 月线（列名同日线）；只取腾讯，取不到返回空表。"""
    freq = period if period in ("week", "month") else "day"
    url = KLINE_URL + f"?param={symbol},{freq},,,{max(days, 1)},qfq"
    response = _session().get(url, timeout=timeout)
    response.raise_for_status()
    payload = response.json()
    block = (payload.get("data") or {}).get(symbol) or {}
    return _bars_frame(block.get(f"qfq{freq}") or block.get(freq) or [])


def minute_data(symbol: str, market: str = "A", timeout: float = 15) -> dict[str, Any]:
    """当日分时：腾讯分钟数据给的是累计量额，这里拆成每分钟量额并算均价。"""
    url = MINUTE_URL + f"?code={symbol}"
    response = _session().get(url, timeout=timeout)
    response.raise_for_status()
    payload = response.json()
    block = (payload.get("data") or {}).get(symbol) or {}
    inner = block.get("data") or {}
    rows = inner.get("data") or []
    date_text = str(inner.get("date") or "")
    if len(date_text) == 8 and date_text.isdigit():
        date_text = f"{date_text[:4]}-{date_text[4:6]}-{date_text[6:]}"
    qt = (block.get("qt") or {}).get(symbol) or []
    name = str(qt[_NAME]).strip() if isinstance(qt, list) and len(qt) > _NAME else ""
    prev_close = _positive(qt[_PREV]) if isinstance(qt, list) and len(qt) > _PREV else None
    cutoff = _MINUTE_CUTOFF.get(market, "1500")
    unit = 100.0 if market == "A" else 1.0
    points: list[dict[str, Any]] = []
    prev_volume = 0.0
    prev_amount = 0.0
    for row in rows:
        parts = str(row).split()
        if len(parts) < 4:
            continue
        raw_time = parts[0]
        if len(raw_time) != 4 or not raw_time.isdigit() or raw_time > cutoff:
            continue
        price = _positive(parts[1])
        volume = _float(parts[2])
        amount = _float(parts[3])
        if price is None or volume is None or amount is None:
            continue
        cum_volume = max(0.0, volume)
        cum_amount = max(0.0, amount)
        delta_volume = max(0.0, cum_volume - prev_volume)
        delta_amount = max(0.0, cum_amount - prev_amount)
        prev_volume = max(prev_volume, cum_volume)
        prev_amount = max(prev_amount, cum_amount)
        avg = cum_amount / (cum_volume * unit) if cum_volume > 0 else price
        points.append(
            {
                "time": f"{raw_time[:2]}:{raw_time[2:]}",
                "price": round(price, 3),
                "avg": round(avg, 3),
                "volume": round(delta_volume, 2),
                "amount": round(delta_amount, 2),
            }
        )
    return {
        "date": date_text,
        "name": name,
        "prev_close": prev_close,
        "points": points,
    }


def retry(call, attempts: int = 2, pause: float = 0.4):
    """腾讯偶发超时，重试一次比直接切源划算。"""
    last: Exception | None = None
    for index in range(attempts):
        try:
            return call()
        except Exception as exc:  # noqa: BLE001 - 需要吞掉所有网络异常再重试
            last = exc
            if index + 1 < attempts:
                time.sleep(pause)
    raise last  # type: ignore[misc]
