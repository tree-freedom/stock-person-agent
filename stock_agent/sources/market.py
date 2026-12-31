"""行情快照与代码表：交易所名单定成员，新浪备源，东财只加速，腾讯补估值。

踩过的坑：东财限流时不报错，把全表缩成成交额前 2000 只，上游拿到一份
"看起来正常"的残缺数据，标的池静默少一半。所以这里的分工是固定的：

- A 股代码表成员认交易所官方名单（5500+ 只，行数不达标即失败），新浪全表只做备源
- 港股代码表成员仍由新浪全表定（带中文名与行情）；港交所官方名单只有代码和英文名，
  用来做备源与交叉校验，不替换主源
- 东财全表只在行数达标时叠加估值/行业/60 日涨跌幅，永远不许它增删行或兜底成员
- 腾讯负责日线、实时价和估值补齐（批量 60 只一次）
"""

from __future__ import annotations

import bisect
import io
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from stock_agent.models import MarketSnapshot, SecurityCandidate
from stock_agent.sectors import classify_sector
from stock_agent.sources import tencent
from stock_agent.sources.akshare_gate import akshare_gate
from stock_agent.sources.industry import industry_map

logger = logging.getLogger(__name__)


def _ak():
    import akshare as ak

    return ak


def _text(value: Any, default: str = "") -> str:
    if value is None or pd.isna(value):
        return default
    return str(value).strip()


def _float(value: Any) -> float | None:
    try:
        result = float(value)
        return result if result == result else None
    except (TypeError, ValueError):
        return None


def _first(row: pd.Series, *names: str) -> Any:
    for name in names:
        if name in row and not pd.isna(row[name]):
            return row[name]
    return None


def _sina_spot() -> pd.DataFrame:
    """akshare >=1.20.46 把 stock_zh_a_spot 改名为 stock_zh_a_spot_sina，两个名字都试。"""
    ak = _ak()
    fn = getattr(ak, "stock_zh_a_spot_sina", None) or ak.stock_zh_a_spot
    with akshare_gate():
        return fn()


def _sina_hk_spot() -> pd.DataFrame:
    with akshare_gate():
        return _ak().stock_hk_spot_sina()


# 新浪全表正常 5500+ 只、港股 2800+；东财限流时只回成交额前 2000 只，还不报错。
# 2000 恰好是漏斗的取数上限，"行数看着够用"是假象，只能用绝对下限挡。
MIN_A_ROWS = 4000
MIN_HK_ROWS = 2400
# 新浪港股全表正常 2800+；港交所官方名单的 Equity 约 2817 只，但只有代码和英文名，
# 没有中文名/最新价/成交额，所以只做备源与交叉校验，新浪仍是主源。
MIN_HK_SINA_ROWS = 2400
MIN_HK_COVERAGE = 0.95
HKEX_LIST_URL = (
    "https://www.hkex.com.hk/eng/services/trading/securities/securitieslists/"
    "ListOfSecurities.xlsx"
)
HKEX_TIMEOUT = 30
# 漏斗只关心成交额最大的一批；先截断再补估值，腾讯请求从 94 次降到 34 次
FUNNEL_LIMIT = 2000

# 允许被叠加进代码表的列。行业和 60 日涨跌幅只有东财有，其他源补不出来。
LISTING_COLUMNS = (
    "名称",
    "最新价",
    "总市值",
    "市盈率-动态",
    "市净率",
    "换手率",
    "成交额",
    "60日涨跌幅",
    "所属行业",
)


def _strip_prefix(frame: pd.DataFrame, width: int = 6) -> pd.DataFrame:
    """新浪代码带 sh/sz/bj 前缀，去掉后补足位数；成交额统一成数值。"""
    frame = frame.copy()
    frame["代码"] = (
        frame["代码"].astype(str).str.replace(r"^(sh|sz|bj)", "", regex=True).str.zfill(width)
    )
    if "成交额" in frame.columns:
        frame["成交额"] = pd.to_numeric(frame["成交额"], errors="coerce").fillna(0)
    return frame


def _drop_rmb_counter(frame: pd.DataFrame) -> pd.DataFrame:
    """港币柜台的人民币柜台（8xxxx）是同一家公司的重复行，代码表只保留港元柜台。"""
    if frame is None or frame.empty or "代码" not in frame.columns:
        return frame
    codes = frame["代码"].astype(str).str.strip()
    return frame.loc[~codes.str.startswith("8")].reset_index(drop=True)


def _exchange_a_frame() -> pd.DataFrame:
    """交易所官方 A 股名单：成员主源，约 5 秒、5500+ 只。

    akshare 把沪市主板/科创板、深市和北交所三份名单拼在一起，只有 code/name
    两列。单家交易所接口偶尔会静默返回空表，拼出来仍是"非空"的残缺名单，
    所以必须用绝对下限挡住；不达标就抛错，由调用方退回新浪备源。
    """
    ak = _ak()
    fn = getattr(ak, "stock_info_a_code_name", None)
    if fn is None:
        raise RuntimeError("akshare 没有 stock_info_a_code_name 接口")
    clear = getattr(fn, "cache_clear", None)
    with akshare_gate():
        # akshare 内部给这个函数加了 lru_cache；每天同步必须拿最新名单
        if callable(clear):
            clear()
        frame = fn()
    if frame is None or frame.empty:
        raise ValueError("交易所 A 股名单为空")
    rename: dict[str, str] = {}
    for source, target in (
        ("code", "代码"),
        ("证券代码", "代码"),
        ("name", "名称"),
        ("证券简称", "名称"),
    ):
        if source in frame.columns and target not in frame.columns:
            rename[source] = target
    frame = frame.rename(columns=rename)
    if "代码" not in frame.columns or "名称" not in frame.columns:
        raise ValueError(f"交易所 A 股名单缺少代码/名称列：{list(frame.columns)}")
    result = frame[["代码", "名称"]].copy()
    result["代码"] = result["代码"].astype(str).str.strip().str.split(".").str[0]
    result = _strip_prefix(result)
    if len(result) < MIN_A_ROWS:
        raise ValueError(f"交易所 A 股名单只有 {len(result)} 行（正常 ≥{MIN_A_ROWS}）")
    return result


def _sina_a_frame() -> pd.DataFrame:
    """新浪 A 股全表：成员备源，约 7 秒、5500+ 只。

    主源交易所名单不可用时才走这里；失败就明确失败（断连/空表），
    不能拿半张表把旧标的标成退市。
    """
    frame = _sina_spot()
    if frame is None or frame.empty:
        raise ValueError("新浪 A 股全表为空")
    frame = _strip_prefix(frame)
    if len(frame) < MIN_A_ROWS:
        raise ValueError(f"新浪 A 股全表只有 {len(frame)} 行（正常 ≥{MIN_A_ROWS}）")
    return frame


def _eastmoney_a_frame() -> pd.DataFrame | None:
    """东财 A 股全表，只作加速路径、只补列。行数不达标就整张丢掉，不许它决定成员。"""
    try:
        with akshare_gate():
            frame = _ak().stock_zh_a_spot_em()
    except Exception as exc:  # noqa: BLE001 - 限流/断连都要能退回去
        logger.warning("东财 A 股全表不可用：%s", exc)
        return None
    rows = 0 if frame is None else len(frame)
    if rows < MIN_A_ROWS:
        logger.warning("东财 A 股全表只有 %s 行（正常 ≥%s），按限流截断丢弃", rows, MIN_A_ROWS)
        return None
    return _strip_prefix(frame)


def _overlay(base: pd.DataFrame, overlay: pd.DataFrame | None) -> pd.DataFrame:
    """按代码把 overlay 的列叠到 base 上，只填空、不增删行。

    "东财降加速路径"就落在这：它可以贡献市值/PE/PB/换手/行业/60 日涨跌幅，
    但成员只由 base 定——overlay 多出来的行一行不要，少掉的行也一行不丢。
    """
    if overlay is None or overlay.empty or base.empty:
        return base
    frame = base.copy()
    source = overlay.drop_duplicates("代码").set_index("代码")
    codes = frame["代码"].astype(str)
    for column in LISTING_COLUMNS:
        if column not in source.columns:
            continue
        if column not in frame.columns:
            frame[column] = None
        missing = frame[column].isna()
        if missing.any():
            frame.loc[missing, column] = codes[missing].map(source[column])
    return frame


# 北交所 2024 年启用 920 号段，更早的是 4/8 开头
BJ_PREFIXES = ("4", "8", "92")


def board_suffix(code: str) -> str | None:
    """按号段判断板块。None 表示不是 A 股股票（B 股、指数等，应该丢掉）。

    不能只看首位：北交所 920 段首位是 9，而沪市 9 开头是 B 股。
    先判 92 再判 9，否则北交所会被当成沪 B 混进来。
    深市公募 REIT 在 180 / 181 号段，必须单独认出来，否则建档会报不支持号段。
    """
    if code.startswith(BJ_PREFIXES):
        return "BJ"
    if code.startswith(("180", "181")):
        return "SZ"
    if code.startswith(("5", "6", "9")):
        return "SH"
    if code.startswith(("0", "3")):
        return "SZ"
    return None


def _tencent_valuation(codes: list[str], market: str = "A") -> dict[str, dict[str, Any]]:
    """按代码批量取估值。腾讯单次 60 只，5500 只约 90 次请求、20 秒内跑完。"""
    if not codes:
        return {}
    symbols = [
        tencent_symbol(SecurityCandidate(market=market, code=code, symbol=code, name=code))
        for code in codes
    ]
    raw = tencent.quotes(symbols)
    return {quote["code"]: quote for quote in raw.values()}


def _fill_valuation(frame: pd.DataFrame, market: str = "A") -> pd.DataFrame:
    """补齐东财给不出的估值字段。东财限流时整张表都没有这些列，不能只补 NaN。"""
    frame = frame.copy().reset_index(drop=True)
    columns = {
        "名称": "name",
        "最新价": "last_price",
        "总市值": "market_cap",
        "市盈率-动态": "pe_ttm",
        "市净率": "pb",
        "换手率": "turnover_pct",
        "成交额": "amount",
    }
    for column in columns:
        if column not in frame.columns:
            frame[column] = None
    codes = frame["代码"].astype(str).tolist()
    valuation = _tencent_valuation(codes, market)
    for index, code in enumerate(codes):
        quote = valuation.get(code) or valuation.get(code.zfill(6 if market == "A" else 5))
        if not quote:
            continue
        for column, key in columns.items():
            value = quote.get(key)
            if value in (None, ""):
                continue
            # 代码表自带的成交额来自新浪全表，保留它（腾讯只在有成交时才有值）
            if column == "成交额" and pd.notna(frame.at[index, column]):
                continue
            if column == "名称" and pd.notna(frame.at[index, column]):
                continue
            frame.at[index, column] = value
    return frame


def _needs_valuation(frame: pd.DataFrame) -> bool:
    if "总市值" not in frame.columns:
        return True
    return frame["总市值"].isna().mean() > 0.5


def _enrich_valuation(frame: pd.DataFrame, market: str = "A") -> tuple[pd.DataFrame, str]:
    """补估值列，返回 (表, 估值来源)。

    东财完整 → 一次请求把市值/PE/PB/换手/行业/60 日涨跌幅全拿到（加速路径）；
    否则 → 腾讯批量 60 只一次补齐（行业和 60 日涨跌幅补不出来）。
    """
    if market == "A":
        overlay = _eastmoney_a_frame()
        if overlay is not None:
            return _overlay(frame, overlay), "eastmoney"
    if _needs_valuation(frame):
        return _fill_valuation(frame, market), "tencent"
    return frame, "listing"


def _a_share_base() -> tuple[pd.DataFrame, str]:
    """A 股成员表 + 来源标记。交易所官方名单优先，整条挂了才退新浪全表。

    东财只负责在完整时叠加列，不再兜底成员：它限流时会安静缩表，连"备源"
    都不能当。主源和备源都失败就抛错，让标的池这轮不同步、旧数据保持不变。
    """
    try:
        return _exchange_a_frame(), "exchange"
    except Exception as exc:  # noqa: BLE001
        logger.warning("交易所 A 股名单不可用（%s），退回新浪全表", exc)
    try:
        return _sina_a_frame(), "sina"
    except Exception as fallback_exc:
        raise fallback_exc from None


def fetch_a_share_listing() -> pd.DataFrame:
    """每次真实拉取，不走缓存。每日标的池同步必须用它，否则拿到的是进程启动时的旧表。

    交易所名单定成员，新浪只做备源；东财只在完整时补列。这里故意不补腾讯估值：
    同步只要代码/名称/行业，为 5500 只股票发 94 次请求没有意义。
    """
    frame, _ = _a_share_base()
    return _overlay(frame, _eastmoney_a_frame())


# 场内 ETF 和 B 股不在新浪 A 股全表里，各有自己的节点，量级也比股票小得多。
# 同样只能用绝对下限挡"源返回了残缺表"：ETF 正常 1700+ 只，B 股正常 70+ 只。
MIN_ETF_ROWS = 1200
MIN_B_ROWS = 60
# 公募 REIT 正常 104 只（2026-12-31：沪 71、深 33），少于 80 只判本次源失败。
MIN_REIT_ROWS = 80


def _reit_exchange(code: str) -> str | None:
    """公募 REIT 号段：508 开头在沪市，180 / 181 开头在深市；其余不算 REIT。"""
    if code.startswith("508"):
        return "sh"
    if code.startswith(("180", "181")):
        return "sz"
    return None


def _reit_rows_from_pairs(pairs: list[tuple[str, str]]) -> pd.DataFrame:
    """把 (带前缀代码, 名称) 去重整理成代码表列（与 _exchange_rows 对齐）。"""
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw_code, raw_name in pairs:
        code = str(raw_code or "").strip().lower()
        exchange = code[:2]
        if exchange in ("sh", "sz"):
            digits = code[2:].split(".")[0]
        else:
            digits = code.split(".")[0]
            exchange = _reit_exchange(digits) or ""
        if exchange not in ("sh", "sz") or not digits.isdigit():
            continue
        digits = digits.zfill(6)
        if _reit_exchange(digits) != exchange:
            continue
        name = _text(raw_name)
        if not name:
            continue
        symbol = f"{exchange}{digits}"
        if symbol in seen:
            continue
        seen.add(symbol)
        rows.append({"代码": symbol, "名称": name})
    return pd.DataFrame(rows, columns=["代码", "名称"])


def _reit_em_frame() -> pd.DataFrame:
    """天天基金全量基金表筛基金类型精确为 Reits 的代码（主源）。"""
    with akshare_gate():
        frame = _ak().fund_name_em()
    if frame is None or frame.empty:
        raise ValueError("天天基金全量基金表为空")
    if not {"基金代码", "基金简称", "基金类型"} <= set(frame.columns):
        raise ValueError(f"天天基金全量基金表缺少代码/简称/类型列：{list(frame.columns)}")
    kinds = frame["基金类型"].astype(str).str.strip()
    selected = frame.loc[kinds == "Reits", ["基金代码", "基金简称"]]
    result = _reit_rows_from_pairs(
        list(zip(selected["基金代码"].tolist(), selected["基金简称"].tolist(), strict=False))
    )
    if len(result) < MIN_REIT_ROWS:
        raise ValueError(f"天天基金 REIT 只有 {len(result)} 行（正常 ≥{MIN_REIT_ROWS}）")
    return result


def _reit_sina_frame() -> pd.DataFrame:
    """新浪封闭式基金表（备源 / 交叉校验，正常 100 只左右，自带 sh/sz 前缀）。"""
    with akshare_gate():
        frame = _ak().fund_etf_category_sina(symbol="封闭式基金")
    if frame is None or frame.empty:
        raise ValueError("新浪封闭式基金表为空")
    if not {"代码", "名称"} <= set(frame.columns):
        raise ValueError(f"新浪封闭式基金表缺少代码/名称列：{list(frame.columns)}")
    result = _reit_rows_from_pairs(
        list(zip(frame["代码"].tolist(), frame["名称"].tolist(), strict=False))
    )
    if len(result) < MIN_REIT_ROWS:
        raise ValueError(f"新浪封闭式基金表 REIT 只有 {len(result)} 行（正常 ≥{MIN_REIT_ROWS}）")
    return result


def fetch_reit_listing() -> pd.DataFrame:
    """公募 REIT 代码表。天天基金全量基金表当主源（基金类型精确为 Reits），
    新浪封闭式基金表做交叉校验 / 备源；两家行数都按绝对下限挡住残缺表。

    返回列与 _exchange_rows 对齐：代码（带 sh/sz 前缀）+ 名称。
    """
    primary: pd.DataFrame | None = None
    primary_error: Exception | None = None
    try:
        primary = _reit_em_frame()
    except Exception as exc:  # noqa: BLE001 - 主源不可用时退备源
        primary_error = exc
        logger.warning("天天基金 REIT 代码表不可用：%s", exc)
    if primary is not None:
        try:
            backup = _reit_sina_frame()
        except Exception as exc:  # noqa: BLE001 - 备源失败不影响主源
            logger.warning("新浪封闭式基金表不可用（不影响主源）：%s", exc)
        else:
            em_codes = {code[2:] for code in primary["代码"]}
            sina_codes = {code[2:] for code in backup["代码"]}
            only_em = sorted(em_codes - sina_codes)
            only_sina = sorted(sina_codes - em_codes)
            logger.info(
                "REIT 代码表交叉校验：天天基金 %d 只，新浪封闭式基金 %d 只，"
                "仅主源 %d 只、仅备源 %d 只",
                len(em_codes),
                len(sina_codes),
                len(only_em),
                len(only_sina),
            )
            if only_em:
                logger.debug("REIT 交叉校验仅主源有：%s", ",".join(only_em))
        return primary
    try:
        backup = _reit_sina_frame()
    except Exception as backup_error:  # noqa: BLE001 - 两家都失败才报错
        raise backup_error from primary_error
    logger.warning("天天基金 REIT 代码表失败，改用新浪封闭式基金备源（%d 只）", len(backup))
    return backup


def fetch_etf_listing() -> pd.DataFrame:
    """场内 ETF 代码表（约 1700 只）。

    新浪 A 股全表（hs_a 节点）只含股票，场内基金在别的节点上，必须单独拉。
    东财 push2 这条路走不通（会被限流），新浪是唯一成员源、没有第二来源可交叉
    验证——行数下限是这里唯一的防线，源返回残缺表时宁可失败也不能让池子变哑。
    """
    with akshare_gate():
        frame = _ak().fund_etf_category_sina(symbol="ETF基金")
    if frame is None or frame.empty:
        raise ValueError("新浪场内 ETF 全表为空")
    if len(frame) < MIN_ETF_ROWS:
        raise ValueError(f"新浪场内 ETF 全表只有 {len(frame)} 行（正常 ≥{MIN_ETF_ROWS}）")
    return frame


def fetch_b_share_listing() -> pd.DataFrame:
    """沪深 B 股代码表（约 70 只）。同样只有新浪一个源，行数下限兜底。"""
    with akshare_gate():
        frame = _ak().stock_zh_b_spot_sina()
    if frame is None or frame.empty:
        raise ValueError("新浪 B 股全表为空")
    if len(frame) < MIN_B_ROWS:
        raise ValueError(f"新浪 B 股全表只有 {len(frame)} 行（正常 ≥{MIN_B_ROWS}）")
    return frame


@lru_cache(maxsize=1)
def a_share_listing() -> pd.DataFrame:
    """全部 A 股代码表，不做成交额筛选，供标的池同步使用。

    不能复用 a_share_universe()：它只保留成交额最大的 2000 只，
    做搜索池会漏掉小市值股票。
    """
    return fetch_a_share_listing()


def _industry_series(frame: pd.DataFrame) -> pd.Series:
    """行业统一用申万一级。

    行业映射拉不到时保留原值（多半是"未知"），不把整列洗成空。
    """
    existing = (
        frame["所属行业"] if "所属行业" in frame.columns else pd.Series("", index=frame.index)
    )
    existing = existing.fillna("").astype(str).str.strip()
    codes = frame["代码"].astype(str).str.zfill(6)
    mapping = industry_map()
    mapped = pd.Series(
        [mapping.get(code, "") for code in codes], index=frame.index, dtype=object
    )
    combined = mapped.where(mapped != "", existing)
    return combined.where(combined != "", "未知")


@lru_cache(maxsize=1)
def a_share_universe() -> pd.DataFrame:
    """漏斗用：成交额前 2000 只 + 估值。

    交易所官方名单只有代码/名称，没有成交额；先借东财完整表补列，东财不可用时
    退到新浪快照或腾讯批量补齐，再截断。先按成交额截断再补估值，是为了把腾讯
    请求压到 34 次；东财完整时一次请求拿全（加速），不完整就走腾讯。
    """
    frame, source = _a_share_base()
    # 漏斗只覆盖沪深主板/创业板/科创板（0/3/6），北交所和 B 股不进来。
    # 这条沿用的是旧漏斗的口径，换源不顺手改标的范围。
    frame = frame[frame["代码"].str[0].isin(["0", "3", "6"])]
    pre_enriched = False
    if "成交额" not in frame.columns:
        overlay = _eastmoney_a_frame()
        if overlay is not None:
            frame = _overlay(frame, overlay)
            if "成交额" in frame.columns:
                source = "eastmoney"
                pre_enriched = True
        if "成交额" not in frame.columns:
            try:
                spot = _sina_a_frame()
            except Exception as exc:  # noqa: BLE001 - 成交额排序源挂了退腾讯
                logger.warning("A 股成交额排序源不可用（%s），改用腾讯批量补齐", exc)
            else:
                frame = _overlay(frame, spot)
            if "成交额" not in frame.columns:
                frame = _fill_valuation(frame, "A")
                source = "tencent"
                pre_enriched = True
    frame = (
        frame.sort_values("成交额", ascending=False)
        .head(FUNNEL_LIMIT)
        .reset_index(drop=True)
    )
    if pre_enriched:
        enriched = frame
    else:
        enriched, source = _enrich_valuation(frame)
    # 东财不可用时这两列没有来源，显式补默认值，别让漏斗把 NaN 当 0 用而不自知
    if "60日涨跌幅" not in enriched.columns:
        enriched["60日涨跌幅"] = 0.0
    enriched["60日涨跌幅"] = pd.to_numeric(
        enriched["60日涨跌幅"], errors="coerce"
    ).fillna(0.0)
    enriched["所属行业"] = _industry_series(enriched)
    logger.info("A 股漏斗快照 %s 行，估值来源 %s", len(enriched), source)
    return enriched[enriched["最新价"].notna()].reset_index(drop=True)


def _eastmoney_hk_frame() -> pd.DataFrame | None:
    """东财港股全表，只作加速路径、叠加估值列；行数不达标就整张丢掉，不许它决定成员。"""
    try:
        with akshare_gate():
            frame = _ak().stock_hk_spot_em()
    except Exception as exc:  # noqa: BLE001
        logger.warning("东财港股全表不可用：%s", exc)
        return None
    rows = 0 if frame is None else len(frame)
    if rows < MIN_HK_ROWS:
        logger.warning("东财港股全表只有 %s 行（正常 ≥%s），判定为截断", rows, MIN_HK_ROWS)
        return None
    return _strip_prefix(frame, width=5)


def _hkex_frame_from_raw(frame: pd.DataFrame) -> pd.DataFrame:
    """把港交所官方证券名单的原始表整理成港股代码表（只取 Equity）。

    官方名单的 Category 混着窝轮、牛熊证、债券、ETF 等，只取 Equity；
    原始列在 Excel 第 3 行（header=2），代码是整数，名称只有英文。
    """
    if frame is None or frame.empty:
        raise ValueError("港交所官方名单为空")
    cleaned = frame.rename(columns={column: str(column).strip() for column in frame.columns})
    required = ("Stock Code", "Name of Securities", "Category")
    missing = [column for column in required if column not in cleaned.columns]
    if missing:
        raise ValueError(f"港交所官方名单缺少列：{', '.join(missing)}")
    categories = cleaned["Category"].astype(str).str.strip().str.casefold()
    equity = cleaned.loc[categories == "equity"]
    if equity.empty:
        raise ValueError("港交所官方名单没有 Equity 记录")
    codes = (
        equity["Stock Code"]
        .astype(str)
        .str.strip()
        .str.replace(r"\.0$", "", regex=True)
        .str.zfill(5)
    )
    names = equity["Name of Securities"].map(_text)
    result = pd.DataFrame({"代码": codes, "名称": names})
    result = result.loc[
        result["代码"].str.isdigit()
        & result["代码"].str.len().eq(5)
        & result["名称"].ne("")
    ]
    result = _drop_rmb_counter(result).drop_duplicates("代码").reset_index(drop=True)
    if len(result) < MIN_HK_ROWS:
        raise ValueError(f"港交所官方名单只有 {len(result)} 只（正常 ≥{MIN_HK_ROWS}）")
    return result


def _hkex_hk_frame() -> pd.DataFrame:
    """港交所官方证券名单（Equity）：约 2817 只，只有代码和英文名。

    它没有中文名、最新价、成交额和估值，所以只能给新浪港股全表做备源和交叉校验，
    不能直接替换主源；下载/解析失败立即抛错，由调用方决定是否降级。
    """
    response = requests.get(
        HKEX_LIST_URL,
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=HKEX_TIMEOUT,
    )
    response.raise_for_status()
    try:
        raw = pd.read_excel(io.BytesIO(response.content), header=2)
    except Exception as exc:  # noqa: BLE001 - 文件格式变了要转成明确的源失败
        raise ValueError(f"港交所官方名单解析失败：{exc}") from exc
    return _hkex_frame_from_raw(raw)


def _sina_hk_frame() -> pd.DataFrame:
    frame = _sina_hk_spot()
    if frame is None or frame.empty:
        raise ValueError("新浪港股全表为空")
    frame = _strip_prefix(frame, width=5)
    # 兜底源的列名是 中文名称，改名成通用口径，漏斗和标的池都能直接读
    if "中文名称" in frame.columns and "名称" not in frame.columns:
        frame = frame.rename(columns={"中文名称": "名称"})
    frame = _drop_rmb_counter(frame)
    if len(frame) < MIN_HK_SINA_ROWS:
        raise ValueError(f"新浪港股全表只有 {len(frame)} 行（正常 ≥{MIN_HK_SINA_ROWS}）")
    return frame


def _hk_code_set(frame: pd.DataFrame) -> set[str]:
    if frame is None or frame.empty or "代码" not in frame.columns:
        return set()
    return set(frame["代码"].astype(str).str.strip().str.zfill(5))


def fetch_hk_listing() -> pd.DataFrame:
    """港股代码表：新浪定成员（中文名 + 行情），港交所官方名单做备源与交叉校验。

    港交所官方名单只有代码和英文名，缺现有链路依赖的中文名、最新价和成交额，
    直接换主源会让中文搜索和行情兜底退化；因此新浪仍是主源，官方名单只在
    新浪整表不可用时兜底成员，并在两家都可用时核对成员覆盖。东财完整时只叠加
    估值，永远不许它决定成员（PB 只有东财有，缺了继续缺省）。
    """
    try:
        frame = _sina_hk_frame()
    except Exception as exc:  # noqa: BLE001 - 新浪偶发坏 JSON/空表，退官方名单
        try:
            official = _hkex_hk_frame()
        except Exception as official_exc:  # noqa: BLE001
            logger.warning("港交所官方名单也不可用：%s", official_exc)
            raise exc from official_exc
        logger.warning("新浪港股全表不可用（%s），标的池退回港交所官方名单", exc)
        frame = official
    else:
        try:
            official = _hkex_hk_frame()
        except Exception as exc:  # noqa: BLE001 - 交叉校验失败不能挡主源
            logger.warning("港交所官方名单交叉校验不可用：%s", exc)
        else:
            official_codes = _hk_code_set(official)
            sina_codes = _hk_code_set(frame)
            if official_codes:
                missing = official_codes - sina_codes
                extra = sina_codes - official_codes
                coverage = (len(official_codes) - len(missing)) / len(official_codes)
                if coverage < MIN_HK_COVERAGE:
                    logger.warning(
                        "新浪港股全表只覆盖港交所官方名单 %.1f%%（少 %d 只），"
                        "判为残缺，退回官方名单",
                        coverage * 100,
                        len(missing),
                    )
                    frame = official
                else:
                    logger.info(
                        "港股代码表交叉校验：新浪 %d 只，官方 %d 只，缺 %d 只、多 %d 只",
                        len(sina_codes),
                        len(official_codes),
                        len(missing),
                        len(extra),
                    )
    overlay = _eastmoney_hk_frame()
    if overlay is None:
        logger.warning("东财港股全表不可用，港股 PB 继续缺省（不影响代码表成员）")
    return _overlay(frame, overlay)


@lru_cache(maxsize=1)
def hk_share_universe() -> pd.DataFrame:
    return fetch_hk_listing()


def normalize_code(query: str) -> tuple[str | None, str]:
    cleaned = query.strip().upper().replace(".SH", "").replace(".SZ", "").replace(".HK", "")
    if cleaned.isdigit() and len(cleaned) == 6:
        return "A", cleaned
    if cleaned.isdigit() and 1 <= len(cleaned) <= 5:
        return "HK", cleaned.zfill(5)
    return None, cleaned


def resolve_security(query: str) -> list[SecurityCandidate]:
    market_hint, normalized = normalize_code(query)
    candidates: list[SecurityCandidate] = []
    fallback: SecurityCandidate | None = None
    if market_hint == "A":
        suffix = board_suffix(normalized) or "SZ"
        fallback = SecurityCandidate(
            market="A", code=normalized, symbol=f"{normalized}.{suffix}", name=normalized
        )
    elif market_hint == "HK":
        fallback = SecurityCandidate(
            market="HK", code=normalized, symbol=f"{normalized}.HK", name=normalized
        )

    if market_hint in (None, "A"):
        try:
            frame = a_share_universe()
            code_col, name_col = "代码", "名称"
            mask = frame[code_col].astype(str).str.zfill(6).eq(normalized)
            if market_hint is None:
                mask |= (
                    frame[name_col].astype(str).str.contains(normalized, case=False, regex=False)
                )
            for _, row in frame.loc[mask].head(10).iterrows():
                code = _text(row[code_col]).zfill(6)
                name = _text(row[name_col])
                industry = _text(_first(row, "所属行业", "行业"), "未知")
                candidates.append(
                    SecurityCandidate(
                        market="A",
                        code=code,
                        symbol=f"{code}.{board_suffix(code) or 'SZ'}",
                        name=name,
                        industry=industry,
                        sector_template=classify_sector(industry, name),
                    )
                )
        except Exception:
            pass

    if market_hint in (None, "HK"):
        try:
            frame = hk_share_universe()
            code_col, name_col = "代码", "名称"
            normalized_hk = normalized.zfill(5) if normalized.isdigit() else normalized
            mask = frame[code_col].astype(str).str.zfill(5).eq(normalized_hk)
            if market_hint is None:
                mask |= (
                    frame[name_col].astype(str).str.contains(normalized, case=False, regex=False)
                )
            for _, row in frame.loc[mask].head(10).iterrows():
                code = _text(row[code_col]).zfill(5)
                name = _text(row[name_col])
                industry = _text(_first(row, "行业", "所属行业"), "未知")
                candidates.append(
                    SecurityCandidate(
                        market="HK",
                        code=code,
                        symbol=f"{code}.HK",
                        name=name,
                        industry=industry,
                        sector_template=classify_sector(industry, name),
                    )
                )
        except Exception:
            pass
    return candidates or ([fallback] if fallback else [])


def tencent_symbol(security: SecurityCandidate) -> str:
    if security.market == "HK":
        return f"hk{security.code}"
    # 北交所走 bj 前缀，别被 9 开头的通用规则误判成沪市
    if security.code.startswith(BJ_PREFIXES):
        return f"bj{security.code}"
    prefix = "sh" if security.code.startswith(("5", "6", "9")) else "sz"
    return f"{prefix}{security.code}"


def fetch_quote(security: SecurityCandidate) -> tuple[float, str]:
    """Lightweight realtime quote: one HTTP call, no proxy, no history download."""
    quote = tencent.retry(lambda: tencent.quote(tencent_symbol(security)))
    price = quote.get("last_price")
    if price is None or price <= 0:
        raise ValueError(f"{security.symbol} 行情价格无效")
    return price, str(quote.get("as_of") or "")


def _total_shares(quote: dict[str, Any]) -> float | None:
    """总股本 = 总市值 ÷ 现价。只在腾讯报价这一路算。

    腾讯的总市值单位是亿元、这里已换算成元，倒推出的股本是准的；
    代码表（新浪/东财）里"总市值"各表单位不一致（有的元、有的亿），
    拿它倒推会差一个数量级，所以只有腾讯这一路敢倒推。
    """
    cap = _float(quote.get("market_cap"))
    price = _float(quote.get("last_price"))
    if not cap or not price or price <= 0:
        return None
    return cap / price


def fetch_market_snapshot_light(security: SecurityCandidate) -> MarketSnapshot:
    """Realtime-only fallback when history endpoints are unavailable."""
    quote = tencent.retry(lambda: tencent.quote(tencent_symbol(security)))
    last = quote.get("last_price")
    if last is None or last <= 0:
        raise ValueError(f"{security.symbol} 行情价格无效")
    return MarketSnapshot(
        symbol=security.symbol,
        name=security.name,
        currency="CNY" if security.market == "A" else "HKD",
        as_of=str(quote.get("as_of") or date.today().isoformat()),
        last_price=last,
        pe_ttm=quote.get("pe_ttm"),
        pb=quote.get("pb"),
        market_cap=quote.get("market_cap"),
        total_shares=_total_shares(quote),
        raw={
            "source": "tencent_quote",
            "day_high": str(quote.get("high") or ""),
            "day_low": str(quote.get("low") or ""),
            "data_warning": "仅实时快照，历史收益率与行业数据未取到",
        },
    )


BAR_COLUMNS = ["日期", "开盘", "收盘", "最高", "最低", "成交量"]


def _sina_daily_bars(symbol: str, days: int = 320, period: str = "day") -> pd.DataFrame:
    """新浪前复权日 / 周 / 月线（经 akshare），列名对齐腾讯日线。

    新浪本来就是成员表的上游，这里不新增站点；复权同样取前复权，
    两边算出来的涨跌幅可以直接比。``days <= 0`` 取上市以来全部（A 股起点写死
    19900101，不按天数反推）；``period`` 取 day / week / month（新浪接口要
    daily / weekly / monthly，在这里映射），周 / 月线由新浪接口用日线合成，
    日期是周期内最后一个交易日。
    """
    ak_period = {"day": "daily", "week": "weekly", "month": "monthly"}.get(period, "daily")
    ak = _ak()
    with akshare_gate():
        if symbol.startswith("hk"):
            fn = getattr(ak, "stock_hk_hist_sina", None)
            if fn is not None:
                frame = fn(symbol=symbol[2:], period=ak_period, adjust="qfq")
            else:
                fn = getattr(ak, "stock_hk_daily", None)
                if fn is None:
                    raise AttributeError("akshare 缺少 stock_hk_hist_sina 接口，版本不兼容")
                frame = fn(symbol=symbol[2:], adjust="qfq")
        else:
            fn = getattr(ak, "stock_zh_a_hist_sina", None)
            if days > 0:
                start = (date.today() - timedelta(days=int(days * 1.6) + 15)).strftime("%Y%m%d")
            else:
                start = "19900101"
            end = date.today().strftime("%Y%m%d")
            if fn is not None:
                frame = fn(
                    symbol=symbol, period=ak_period, start_date=start, end_date=end, adjust="qfq"
                )
            else:
                fn = getattr(ak, "stock_zh_a_daily", None)
                if fn is None:
                    raise AttributeError("akshare 缺少 stock_zh_a_hist_sina 接口，版本不兼容")
                frame = fn(symbol=symbol, start_date=start, end_date=end, adjust="qfq")
    if frame is None or frame.empty:
        return pd.DataFrame(columns=BAR_COLUMNS)
    renamed = frame.rename(
        columns={
            "date": "日期",
            "open": "开盘",
            "close": "收盘",
            "high": "最高",
            "low": "最低",
            "volume": "成交量",
        }
    )
    if "日期" not in renamed.columns:
        raise ValueError(f"新浪日线列名对不上：{list(frame.columns)}")
    renamed["日期"] = pd.to_datetime(renamed["日期"], errors="coerce").dt.strftime("%Y-%m-%d")
    for column in BAR_COLUMNS[1:]:
        renamed[column] = pd.to_numeric(renamed[column], errors="coerce")
    return renamed[BAR_COLUMNS].dropna(subset=["日期"]).reset_index(drop=True)


def sina_history_bars(symbol: str, period: str = "day") -> pd.DataFrame:
    """上市以来全部日 / 周 / 月线（训练页 K 线「全部」用）。

    新浪一次请求就返回全历史；A 股成交量新浪按股、腾讯按手，这里 ÷100 对齐
    页面既有量级（只用于图例 / 量柱相对高度），港股两家都是股，不换算。
    """
    resolved = period if period in ("day", "week", "month") else "day"
    frame = _sina_daily_bars(symbol, days=0, period=resolved)
    if frame is not None and not frame.empty and not symbol.startswith("hk"):
        frame = frame.copy()
        frame["成交量"] = frame["成交量"] / 100.0
    return frame


# 腾讯日线连续失败后短时间内不再试：它挂掉时 retry 每次要白等 0.4 秒，
# 漏斗 334 只就是两分钟纯等待。
_TENCENT_KLINE_FAILS = 0
_TENCENT_KLINE_DOWN_UNTIL = 0.0
_TENCENT_KLINE_COOLDOWN = 600.0


def daily_bars(symbol: str, days: int = 320) -> tuple[pd.DataFrame, str]:
    """日线统一入口：腾讯优先，新浪兜底。返回 (表, 实际用的源)。

    踩过两次：
    - 漏斗一次给 334 只发腾讯日线请求、5 秒内打完，腾讯把 fqkline 封了（501），
      报价接口照常。所以日线必须有两个源。
    - 新浪日线不能并发：3 线程跑 30 只直接把容器打成段错误（exit 139）重启。
      所以 return_60d_map 默认单线程。
    """
    global _TENCENT_KLINE_FAILS, _TENCENT_KLINE_DOWN_UNTIL
    if time.monotonic() >= _TENCENT_KLINE_DOWN_UNTIL:
        try:
            bars = tencent.retry(lambda: tencent.daily_bars(symbol, days=days))
            if bars is not None and not bars.empty:
                _TENCENT_KLINE_FAILS = 0
                return bars, "tencent_kline"
        except Exception:  # noqa: BLE001 - 腾讯挂了就退新浪，不让研究链断在这里
            _TENCENT_KLINE_FAILS += 1
            if _TENCENT_KLINE_FAILS >= 3:
                _TENCENT_KLINE_DOWN_UNTIL = time.monotonic() + _TENCENT_KLINE_COOLDOWN
                logger.warning(
                    "腾讯日线连续 %d 次失败，%d 秒内不再尝试",
                    _TENCENT_KLINE_FAILS,
                    int(_TENCENT_KLINE_COOLDOWN),
                )
    return _sina_daily_bars(symbol, days), "sina_kline"


def full_history_bars(symbol: str, period: str = "day") -> tuple[pd.DataFrame, str]:
    """全历史 K 线：新浪一次取全，取不到再退腾讯。

    腾讯 fqkline 单次有上限（A 股日 / 周线约 640 根，月线全历史），只在兜底用；
    日线兜底走 ``daily_bars``（腾讯失败计数 + 冷却，避免又把 fqkline 打封）。
    """
    resolved = period if period in ("day", "week", "month") else "day"
    try:
        frame = sina_history_bars(symbol, resolved)
        if frame is not None and not frame.empty:
            return frame, "sina_kline"
    except Exception as exc:  # noqa: BLE001 - 新浪挂了退腾讯，不让图空着
        logger.info("新浪全历史 %s 线取不到 %s: %s", resolved, symbol, exc)
    if resolved == "day":
        return daily_bars(symbol, 640)
    count = 1000 if resolved == "month" else 640
    return tencent.period_bars(symbol, resolved, count), "tencent_kline"


def _history_frame(security: SecurityCandidate, days: int = 320) -> tuple[pd.DataFrame, str]:
    return daily_bars(tencent_symbol(security), days)


# 交易日历只用来定「最近一个已收盘的交易日」。一年只变一次（临时休市会补录），
# 一天刷一次足够；拉不到就退回北京日期——锚定偏一天只是多打一轮请求，
# 不能因为日历挂了就不给数据。
_SHANGHAI = ZoneInfo("Asia/Shanghai")
# A 股 15:00 收盘，上游发当天日线还要一会儿，16:00 之前不算「已收盘」。
_CLOSE_ANCHOR = dt_time(16, 0)
_TRADE_CALENDAR_TTL = 24 * 3600
_TRADE_CALENDAR_FAILURE_TTL = 300
# (过期时间, 升序交易日)
_TRADE_CALENDAR: tuple[float, list[date]] | None = None


def _trade_calendar() -> list[date]:
    """新浪 A 股交易日历，升序。拉不到返回空列表，调用方自己降级。

    港股不适用：港股假期（复活节、佛诞等）不在 A 股日历里。港股在那些日子
    会被当成交易日锚定，拉不到日线就不写缓存、下次重试——只会多打请求，
    不会算错数。
    """
    global _TRADE_CALENDAR
    now = time.monotonic()
    if _TRADE_CALENDAR and now < _TRADE_CALENDAR[0]:
        return _TRADE_CALENDAR[1]
    days: list[date] = []
    try:
        ak = _ak()
        fn = getattr(ak, "calendar_trade_date_hist_sina", None) or getattr(
            ak, "tool_trade_date_hist_sina", None
        )
        if fn is None:
            raise RuntimeError("akshare 没有交易日历接口")
        with akshare_gate():
            frame = fn()
        days = sorted({value for value in frame["trade_date"] if isinstance(value, date)})
    except Exception as exc:  # noqa: BLE001 - 日历只是加速手段，挂了不能拖垮漏斗
        logger.warning("交易日历拉不到，按北京日期锚定：%s", exc)
    ttl = _TRADE_CALENDAR_TTL if days else _TRADE_CALENDAR_FAILURE_TTL
    _TRADE_CALENDAR = (now + ttl, days)
    return days


def latest_closed_trade_date(now: datetime | None = None) -> date:
    """最近一个已收盘的交易日，60 日涨跌幅按它锚定缓存。

    原来按 date.today() 换键，而容器是 UTC——北京时间每天 08:00 换键，
    周末和节假日照样换，周末重扫一次就白打三百多只日线。锚到交易日之后，
    周末、节假日、同一交易日的盘中都不再重打。
    """
    now = now or datetime.now(_SHANGHAI)
    today = now.date()
    days = _trade_calendar()
    if not days:
        return today
    if days[-1] < today:
        # 日历只排到年底，锚定会永久冻在最后一个交易日上
        logger.warning("交易日历只到 %s，%s 之后按北京日期锚定", days[-1], today)
        return today
    index = bisect.bisect_left(days, today)
    if index == 0:
        return today
    if days[index] == today:
        # 今天开盘：今天还没收盘，用上一个交易日
        return today if now.time() >= _CLOSE_ANCHOR else days[index - 1]
    return days[index - 1]


# 60 日涨跌幅按交易日缓存：日线只在交易日收盘后变一次，同一个锚点下重扫不该再打一轮请求。
_RET60_CACHE: dict[str, tuple[str, float]] = {}


def return_60d_map(codes: list[str], workers: int = 1) -> dict[str, float]:
    """用前复权日线算 60 日涨跌幅，返回 {代码: 百分比}。

    日线不支持批量（腾讯多只一起传直接 param error），只能一只一次请求。
    漏斗 2000 只里能过估值/流动性门槛的只有三百多只，所以只给留下来的发请求。

    workers 默认 1（单线程）：踩过两次——6 并发把 334 只在 5 秒内
    打完，腾讯把 fqkline 封了（501）；换成新浪后 3 线程跑 30 只又直接把容器
    打成段错误重启。逐只拉日线这件事本身就脆弱，所以默认串行，宁可慢。

    取不到的代码不进字典，调用方按原来的 0 处理，不假装有数据。

    只有数据覆盖到锚点那天（最近一个已收盘的交易日）的才写缓存。上游在收盘后
    迟迟不发当天日线时，拿到的最后一行还是更早那天——那个数是「截至更早那天」
    的涨跌幅，不能当成锚点那天的数存下来，否则当天再怎么重扫都不会重算。
    这种情况下值照用（差一天不影响打分），只是不缓存，下次扫描重拉。
    停牌股也走同一条路（数据天然停在停牌前），代价是每次扫描多拉几只，
    换来的是复牌后自动更新。
    """
    anchor_date = latest_closed_trade_date()
    anchor = anchor_date.isoformat()
    wanted = [code for code in dict.fromkeys(codes) if code]
    result: dict[str, float] = {}
    pending: list[str] = []
    for code in wanted:
        cached = _RET60_CACHE.get(code)
        if cached and cached[0] == anchor:
            result[code] = cached[1]
        else:
            pending.append(code)
    if not pending:
        return result

    def one(code: str) -> tuple[str, float | None, bool]:
        kind = "HK" if len(code) <= 5 else "A"
        symbol = tencent_symbol(SecurityCandidate(market=kind, code=code, symbol=code, name=code))
        try:
            bars, _ = daily_bars(symbol, days=70)
        except Exception:  # noqa: BLE001 - 单只失败不能拖垮整批
            return code, None, False
        if bars is None or bars.empty:
            return code, None, False
        close = pd.to_numeric(bars["收盘"], errors="coerce").dropna()
        value = _pct_return(close, 60)
        if value is None:
            return code, None, False
        last = _last_bar_date(bars)
        return code, value, last is not None and last >= anchor_date

    fetched = 0
    not_current = 0
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ret60") as pool:
        for code, value, cacheable in pool.map(one, pending):
            if value is None:
                continue
            result[code] = value
            if cacheable:
                _RET60_CACHE[code] = (anchor, value)
            else:
                not_current += 1
            fetched += 1
    missing = len(pending) - fetched
    if missing:
        logger.warning("60 日涨跌幅有 %d/%d 只取不到，按 0 处理", missing, len(pending))
    if not_current:
        logger.warning(
            "锚点 %s 的日线还有 %d 只没覆盖到（上游延迟或停牌），这些不缓存，下次扫描重拉",
            anchor,
            not_current,
        )
    return result


def _last_bar_date(bars: pd.DataFrame) -> date | None:
    """日线最后一行的日期。取不到就返回 None——宁可不缓存，也不赌。"""
    if bars is None or bars.empty or "日期" not in bars.columns:
        return None
    raw = bars["日期"].iloc[-1]
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    try:
        stamp = pd.to_datetime(raw)
    except Exception:  # noqa: BLE001 - 日期格式不认识就不缓存
        return None
    if stamp is None or pd.isna(stamp):
        return None
    return stamp.date()


def _pct_return(close: pd.Series, sessions: int) -> float | None:
    if len(close) <= sessions:
        return None
    start, end = _float(close.iloc[-sessions - 1]), _float(close.iloc[-1])
    if start in (None, 0) or end is None:
        return None
    return round((end / start - 1) * 100, 2)


def fetch_market_snapshot(security: SecurityCandidate) -> MarketSnapshot:
    currency = "CNY" if security.market == "A" else "HKD"
    history, history_source = _history_frame(security)
    if history.empty:
        raise ValueError(f"{security.symbol} 没有可用历史行情")
    close = pd.to_numeric(history["收盘"], errors="coerce").dropna()

    # 估值优先走腾讯快照：一次请求、字段口径稳定；失败才回去翻标的池
    quote: dict[str, Any] = {}
    try:
        quote = tencent.retry(lambda: tencent.quote(tencent_symbol(security)))
    except Exception:
        quote = {}
    latest = pd.Series(dtype=object)
    if not quote:
        try:
            universe = a_share_universe() if security.market == "A" else hk_share_universe()
            width = 6 if security.market == "A" else 5
            matching = universe.loc[
                universe["代码"].astype(str).str.zfill(width) == security.code
            ]
            latest = matching.iloc[0] if not matching.empty else latest
        except Exception:
            pass

    last = _float(quote.get("last_price")) or _float(close.iloc[-1])
    high = _float(close.tail(250).max())

    def pick(quoted: Any, *names: str) -> float | None:
        value = _float(quoted)
        return value if value is not None else _float(_first(latest, *names))

    return MarketSnapshot(
        symbol=security.symbol,
        name=security.name,
        currency=currency,
        as_of=_text(history.iloc[-1].get("日期"), date.today().isoformat()),
        last_price=last,
        market_cap=pick(quote.get("market_cap"), "总市值", "市值"),
        total_shares=_total_shares(quote),
        pe_ttm=pick(quote.get("pe_ttm"), "市盈率-动态", "市盈率(TTM)", "市盈率"),
        pb=pick(quote.get("pb"), "市净率"),
        dividend_yield=_float(_first(latest, "股息率", "股息率TTM")),
        return_1m_pct=_pct_return(close, 21),
        return_3m_pct=_pct_return(close, 63),
        return_1y_pct=_pct_return(close, min(250, max(1, len(close) - 1))),
        distance_from_52w_high_pct=(round((last / high - 1) * 100, 2) if last and high else None),
        raw={
            **(
                {key: _text(value) for key, value in latest.to_dict().items()}
                if not latest.empty
                else {}
            ),
            "history_source": history_source,
            "quote_source": "tencent" if quote else "universe",
            "bars": str(len(close)),
        },
    )
