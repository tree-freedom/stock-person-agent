"""行情数据源体检：不只看 HTTP 200，还要校验解析后的内容。

踩过一次：东财限流时 akshare 不抛异常，只返回成交额前 2000 只的精简表。
整条流水线"正常"跑完，标的池悄悄少了一半。只看返回码的探针抓不到这种退化，
所以这里的每项检查都校验行数与关键字段。

检查按兜底链分组，角色决定告警口径：
- primary：权威源。全组都挂才算 down；主源挂了但别的源顶住算 degraded。
- backup：冗余源。它掉线说明没有退路了，算 degraded。
- accelerate：加速源。掉线只是变慢（东财变成腾讯批量补），整体仍是 ok。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from datetime import datetime
from datetime import time as clock_time
from typing import Any
from zoneinfo import ZoneInfo

from stock_agent.sources import market, tencent
from stock_agent.sources.akshare_gate import akshare_gate

logger = logging.getLogger(__name__)

# 一项检查最多等多久；akshare 内部没有超时，卡住时要能自己跳出来
CHECK_TIMEOUT = 60

# 加速源：挂了只是慢一点，不进告警判定
ACCELERATE = "accelerate"


@dataclass(frozen=True)
class SourceCheck:
    key: str
    label: str
    group: str
    role: str  # primary / backup
    runner: Callable[[], str]
    hint: str = ""


def _push2_total(fs: str, minimum: int) -> int:
    """东财全表的单请求轻探。

    不能用 akshare 的 stock_zh_a_spot_em 做探针：那是 70 页翻页，每小时跑一次
    等于自己制造限流。这里只问一页、要 total，能判断"东财还活着、数量没缩水"。
    """
    import requests

    url = (
        "https://push2.eastmoney.com/api/qt/clist/get"
        f"?pn=1&pz=3&po=1&np=1&fltt=2&invt=2&fid=f3&fs={fs}&fields=f12,f14"
    )
    session = requests.Session()
    session.trust_env = False
    response = session.get(
        url,
        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"},
        timeout=10,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("rc") != 0:
        raise ValueError(f"东财返回 rc={payload.get('rc')}")
    total = int((payload.get("data") or {}).get("total") or 0)
    if total < minimum:
        raise ValueError(f"只返回 {total} 只（正常 ≥{minimum}，限流时会缩水）")
    return total


def _eastmoney_spot() -> str:
    return f"{_push2_total('m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23', 4000)} 只"


def _hk_spot() -> str:
    return f"{_push2_total('m:128+t:3,m:128+t:4,m:128+t:1,m:128+t:2', 2000)} 只"


HK_TZ = ZoneInfo("Asia/Hong_Kong")
HK_PREOPEN_START = clock_time(9, 0)
HK_PREOPEN_END = clock_time(9, 30)


def _hk_preopen(now: datetime | None = None) -> bool:
    """港股盘前竞价时段（09:00–09:30）接口只回空表，不是数据源故障。

    每天 09:07 那轮体检正好落在这里，新浪港股全表返回 0 行让 akshare 抛
    Length mismatch，配合东财加速源限流会把「港股代码表」整组误判成 down。
    09:30 开盘后恢复，所以盘前直接跳过这项实时校验。
    """
    current = (now or datetime.now(HK_TZ)).astimezone(HK_TZ).time()
    return HK_PREOPEN_START <= current < HK_PREOPEN_END


def _hk_sina_spot() -> str:
    if _hk_preopen():
        return "港股盘前竞价（09:00–09:30），暂不校验"
    import akshare as ak

    with akshare_gate():
        frame = ak.stock_hk_spot_sina()
    rows = 0 if frame is None else len(frame)
    if rows < 2000:
        raise ValueError(f"只返回 {rows} 行（正常 ≥2000）")
    return f"{rows} 行"


def _hkex_spot() -> str:
    """测港交所官方证券名单（备源/交叉校验）：复用 market 的下载解析与行数校验。"""
    frame = market._hkex_hk_frame()
    return f"{len(frame)} 只"


def _exchange_spot() -> str:
    """测真实主源：交易所官方名单，走 market 同一套取数与行数下限校验。"""
    frame = market._exchange_a_frame()
    return f"{len(frame)} 只"


def _sina_spot() -> str:
    import akshare as ak

    fn = getattr(ak, "stock_zh_a_spot_sina", None) or ak.stock_zh_a_spot
    with akshare_gate():
        frame = fn()
    rows = 0 if frame is None else len(frame)
    if rows < 4000:
        raise ValueError(f"只返回 {rows} 行（正常 ≥4000）")
    return f"{rows} 行"


def _akshare_interface() -> str:
    """零网络成本，专抓接口改名。上次 stock_zh_a_hist -> _em 就是这种坑。"""
    import akshare as ak

    required = (
        "stock_info_a_code_name",
        "stock_zh_a_spot_em",
        "stock_zh_a_spot_sina",
        "stock_hk_spot_em",
        "stock_hk_spot_sina",
        "stock_zh_a_hist_sina",
        "stock_hk_hist_sina",
    )
    missing = [name for name in required if not hasattr(ak, name)]
    if missing:
        raise ValueError(f"缺少接口：{', '.join(missing)}（akshare 升级改名）")
    return f"akshare {getattr(ak, '__version__', '?')}"


def _tencent_quote() -> str:
    quote = tencent.quote("sh600519")
    if not quote.get("name") or not quote.get("last_price"):
        raise ValueError("报价字段不完整")
    return f"{quote['name']} {quote['last_price']}"


def _tencent_kline() -> str:
    frame = tencent.daily_bars("sh600519", days=20)
    if frame is None or len(frame) < 5:
        raise ValueError(f"只返回 {0 if frame is None else len(frame)} 根日线")
    last = frame.iloc[-1]
    if not last["收盘"] or last["收盘"] <= 0:
        raise ValueError("最新收盘价为空")
    return f"{len(frame)} 根，最新 {last['日期']} 收盘 {last['收盘']}"


def _sina_kline() -> str:
    """测的是真实的兜底口，不是我再写一遍调用——否则改名了照样测不出来。

    直接打新浪这一条：腾讯日线挂掉时兜底才生效，测 daily_bars 会先走腾讯，
    腾讯活着就永远测不到兜底口。
    """
    frame = market._sina_daily_bars("sh600519", days=20)
    rows = 0 if frame is None else len(frame)
    if rows < 5:
        raise ValueError(f"只返回 {rows} 根日线")
    return f"{rows} 根"


def _fundamentals_f10() -> str:
    """东财 F10 财报接口：这组接口在另一台机器（datacenter-web），
    不像 push2 那样按小时限流，但仍要确认真能取到完整三表。

    必须绕过缓存，否则体检命中缓存等于没测。
    """
    from stock_agent.models import SecurityCandidate
    from stock_agent.sources import fundamentals

    candidate = SecurityCandidate(
        market="HK", code="00700", symbol="00700.HK", name="腾讯控股"
    )
    data = fundamentals.fetch_financials(
        candidate, last_price=600.0, use_cache=False, allow_stale=False
    )
    if not data:
        raise ValueError("结构化财报取不到")
    annual = data.get("annual") or []
    if len(annual) < 3:
        raise ValueError(f"只取到 {len(annual)} 个年报（正常 ≥3）")
    balance = data.get("balance_sheet") or {}
    if not balance.get("total_assets"):
        raise ValueError("资产负债表字段缺失")
    cash_flow = data.get("cash_flow") or {}
    if not cash_flow.get("operating_cash_flow"):
        raise ValueError("现金流量表字段缺失")
    return f"{len(annual)} 个年报，最新 {annual[0]['report_date']}"


def checks() -> list[SourceCheck]:
    return [
        SourceCheck(
            key="tencent_quote",
            label="腾讯实时报价",
            group="实时报价",
            role="primary",
            runner=_tencent_quote,
        ),
        SourceCheck(
            key="tencent_kline",
            label="腾讯日线",
            group="A股日线",
            role="primary",
            runner=_tencent_kline,
        ),
        SourceCheck(
            key="sina_kline",
            label="新浪日线（兜底）",
            group="A股日线",
            role="backup",
            runner=_sina_kline,
        ),
        SourceCheck(
            key="akshare_interface",
            label="akshare 接口",
            group="依赖接口",
            role="primary",
            runner=_akshare_interface,
        ),
        SourceCheck(
            key="fundamentals_f10",
            label="东财财报 F10",
            group="依赖接口",
            role="backup",
            runner=_fundamentals_f10,
        ),
        SourceCheck(
            key="exchange_spot",
            label="交易所 A 股（主源）",
            group="A股代码表",
            role="primary",
            runner=_exchange_spot,
        ),
        SourceCheck(
            key="sina_spot",
            label="新浪 A 股（备源）",
            group="A股代码表",
            role="backup",
            runner=_sina_spot,
        ),
        SourceCheck(
            key="eastmoney_spot",
            label="东财 A 股（加速）",
            group="A股代码表",
            role=ACCELERATE,
            runner=_eastmoney_spot,
        ),
        SourceCheck(
            key="hk_sina_spot",
            label="新浪港股（主源）",
            group="港股代码表",
            role="primary",
            runner=_hk_sina_spot,
        ),
        SourceCheck(
            key="hkex_spot",
            label="港交所港股（备源）",
            group="港股代码表",
            role="backup",
            runner=_hkex_spot,
        ),
        SourceCheck(
            key="hk_spot",
            label="东财港股（加速）",
            group="港股代码表",
            role=ACCELERATE,
            runner=_hk_spot,
        ),
    ]


def _friendly(exc: Exception) -> str:
    """把异常翻成一眼能懂的一句话——前端只有一行位置放不下 requests 的原始报错。"""
    raw = " ".join(str(exc).split())
    if "接口改名" in raw:
        return "akshare 接口改名了，要更新代码里的接口名"
    if "限流" in raw:
        return "东财限流，等它自己恢复"
    if "timed out" in raw or "超时" in raw:
        return "请求超时"
    if "RemoteDisconnected" in raw or "Connection aborted" in raw:
        return "连接被断开，多半也是限流"
    return f"{type(exc).__name__}: {raw}"[:120]


def _run_one(check: SourceCheck) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        detail = check.runner()
        ok, error = True, ""
    except Exception as exc:  # noqa: BLE001 - 体检要吞掉所有异常并记下来
        logger.warning("datasource %s failed: %s", check.key, exc)
        ok, detail, error = False, "", _friendly(exc)
    return {
        "source": check.key,
        "label": check.label,
        "group": check.group,
        "role": check.role,
        "ok": ok,
        "latency_ms": int((time.perf_counter() - started) * 1000),
        "detail": detail or error,
        "checked_at": None,
    }


def run_checks() -> list[dict[str, Any]]:
    """并发跑全部检查。单项超时只记失败，不阻塞其余项。"""
    items = checks()
    executor = ThreadPoolExecutor(max_workers=len(items), thread_name_prefix="dscheck")
    try:
        futures = {executor.submit(_run_one, item): item for item in items}
        results: list[dict[str, Any]] = []
        for future, item in futures.items():
            try:
                results.append(future.result(timeout=CHECK_TIMEOUT))
            except FutureTimeout:
                results.append(
                    {
                        "source": item.key,
                        "label": item.label,
                        "group": item.group,
                        "role": item.role,
                        "ok": False,
                        "latency_ms": CHECK_TIMEOUT * 1000,
                        "detail": f"超时（>{CHECK_TIMEOUT}s）",
                        "checked_at": None,
                    }
                )
        return results
    finally:
        executor.shutdown(wait=False)


def verdict(results: list[dict[str, Any]]) -> dict[str, Any]:
    """按兜底链分组判定状态。

    - 组内成员源（primary / backup）全部失败 → down：真的没数据了
    - 主源失败、还有成员源在跑 → degraded：正在用次等数据（primary_down）
    - 只有备用/加速源掉线 → ok：出数不受影响，记进 redundancy_lost 让人看得见

    "备用源挂了"刻意不算降级：东财常年被家庭 IP 限流，把它算降级，
    页面会永远挂黄标，真出事时反而看不出差别。加速源（accelerate）只补字段、
    不顶替成员源：它活着也不能把成员源全挂的组判成可用。
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in results:
        groups.setdefault(item["group"], []).append(item)

    down_groups: list[str] = []
    primary_down: list[str] = []
    redundancy_lost: list[str] = []
    for name, items in groups.items():
        alive = [item for item in items if item["ok"] and item["role"] != ACCELERATE]
        if not alive:
            down_groups.append(name)
            continue
        has_primary = any(item["role"] == "primary" for item in items)
        if has_primary and not any(item["role"] == "primary" for item in alive):
            primary_down.append(name)
        elif any(not item["ok"] and item["role"] != ACCELERATE for item in items):
            redundancy_lost.append(name)

    if down_groups:
        status = "down"
    elif primary_down:
        status = "degraded"
    else:
        status = "ok"
    return {
        "status": status,
        "down_groups": down_groups,
        "primary_down": primary_down,
        "redundancy_lost": redundancy_lost,
        "failed": [item["source"] for item in results if not item["ok"]],
    }


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    return {**verdict(results), "sources": results}
