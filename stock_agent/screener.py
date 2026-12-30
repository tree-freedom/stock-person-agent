"""全市场指标面板 + 条件筛选。

面板（panel）是每只票一行、每个基础指标一列的宽表：一次拉全市场，缓存半小时。
筛选条件在面板上做纯计算，所以改条件秒回，不用重新拉数。

指标目录 METRICS 是筛选条件能用的全部字段。AI 把用户的话翻译成条件时只能落在
这个目录里；目录里没有的指标必须如实说没有，不许硬凑一个近似的。

回购金额的来源不区分用途（注销 / 库存股 / 员工持股），所以回购相关指标是上限。
A 股面板只覆盖沪深：东财的资产负债表宽表本身不含北交所和 B 股。
港股面板走另一条路：东财 push2 的 clist 列表一次给全市场正股的估值和 ROE，
但财报、现金流、分红回购、行业在港股只有单只接口，所以港股目录只有 8 个指标。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

import pandas as pd

from stock_agent.reit_registry import drop_reit_frame
from stock_agent.sources import hk
from stock_agent.sources.akshare_gate import akshare_gate

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 30 * 60
# 报告期行数低于这条就按源截断处理：东财限流时会把全表缩成几千行以内，还不报错
MIN_PERIOD_ROWS = 4000
WINDOW_DAYS = 365
DEFAULT_LIMIT = 200

MARKETS: tuple[str, ...] = ("A", "HK")
MARKET_LABELS = {"A": "A 股", "HK": "港股"}

_SHANGHAI = ZoneInfo("Asia/Shanghai")
# 面板按市场分开缓存：两个市场的股票池、指标、报告期都不同，不能混在一张表里
_PANEL_CACHE: dict[str, tuple[float, tuple[pd.DataFrame, dict[str, Any]]]] = {}
# 可重入：panel_state() 在持锁时也会被 start_panel_build() 调到
_BUILD_LOCK = threading.RLock()
_BUILD: dict[str, dict[str, Any]] = {
    market: {"status": "idle", "error": "", "started_at": 0.0} for market in MARKETS
}
_STAGE: dict[str, str] = {market: "" for market in MARKETS}

# 港股财务指标是逐只取的，落库后放多久算新鲜：过了这个时长重新拉一遍
HK_FUNDAMENTAL_TTL_HOURS = 24


class ScreenSourceError(RuntimeError):
    """数据源给不出能用的全市场数据。"""


@dataclass(frozen=True)
class Metric:
    key: str
    label: str
    group: str
    unit: str
    kind: Literal["number", "text"]
    better: Literal["high", "low", ""]
    desc: str

    def as_dict(self) -> dict[str, str]:
        return {
            "key": self.key,
            "label": self.label,
            "group": self.group,
            "unit": self.unit,
            "kind": self.kind,
            "better": self.better,
            "desc": self.desc,
        }


def _m(key, label, group, unit, better, desc):  # type: ignore[no-untyped-def]
    return Metric(key, label, group, unit, "number", better, desc)


METRICS: tuple[Metric, ...] = (
    _m("pe_ttm", "市盈率(TTM)", "估值", "倍", "low", "总市值 ÷ 归母净利润 TTM，腾讯报价口径"),
    _m("pb", "市净率", "估值", "倍", "low", "总市值 ÷ 净资产，腾讯报价口径"),
    _m(
        "pe_percentile_3y",
        "PE三年分位",
        "估值",
        "%",
        "low",
        "当前市盈率(TTM)在近三年历史分布里的百分位，越低越便宜；亏损股不给分位",
    ),
    _m(
        "pb_percentile_3y",
        "PB三年分位",
        "估值",
        "%",
        "low",
        "当前市净率在近三年历史分布里的百分位，越低越便宜",
    ),
    _m(
        "roe_trend_3y",
        "ROE三年变化",
        "盈利",
        "个百分点",
        "high",
        "最新报告期加权ROE 减 三年前同一季度的加权ROE，正数是三年里变好了",
    ),
    _m("market_cap", "总市值", "估值", "元", "", "总市值"),
    _m("float_cap", "流通市值", "估值", "元", "", "流通市值"),
    _m("net_cash_to_cap_pct", "净现金/市值", "估值", "%", "high", "(货币资金 − 总负债) ÷ 总市值"),

    _m("net_profit_ttm", "归母净利润(TTM)", "盈利", "元", "high", "最近四个季度归母净利润"),
    _m("revenue", "营业总收入", "盈利", "元", "high", "最新报告期累计营业总收入"),
    _m("eps", "每股收益", "盈利", "元", "high", "最新报告期每股收益"),
    _m("bps", "每股净资产", "盈利", "元", "high", "最新报告期每股净资产"),
    _m("roe", "净资产收益率", "盈利", "%", "high", "最新报告期净资产收益率"),
    _m("gross_margin", "销售毛利率", "盈利", "%", "high", "最新报告期销售毛利率"),
    _m("net_margin_pct", "净利率", "盈利", "%", "high", "归母净利润 ÷ 营业总收入"),

    _m("revenue_yoy", "营收同比", "成长", "%", "high", "最新报告期营业总收入同比"),
    _m("profit_yoy", "净利润同比", "成长", "%", "high", "最新报告期归母净利润同比"),

    _m("cash", "货币资金", "财务", "元", "", "资产负债表货币资金，不含理财和交易性金融资产"),
    _m("total_liabilities", "总负债", "财务", "元", "", "资产负债表负债合计"),
    _m("total_assets", "总资产", "财务", "元", "", "资产负债表资产总计"),
    _m("equity", "股东权益", "财务", "元", "", "资产负债表股东权益合计"),
    _m("net_cash", "净现金", "财务", "元", "high", "货币资金 − 总负债"),
    _m("debt_ratio", "资产负债率", "财务", "%", "low", "总负债 ÷ 总资产"),
    _m("inventory", "存货", "财务", "元", "", "资产负债表存货"),
    _m("receivables", "应收账款", "财务", "元", "", "资产负债表应收账款"),

    _m("operating_cash_flow", "经营现金流净额", "现金流", "元", "high", "最新报告期经营现金流净额"),
    _m("investing_cash_flow", "投资现金流净额", "现金流", "元", "", "最新报告期投资现金流净额"),
    _m("financing_cash_flow", "融资现金流净额", "现金流", "元", "", "最新报告期融资现金流净额"),
    _m("ocf_per_share", "每股经营现金流", "现金流", "元", "high", "最新报告期每股经营活动现金流"),

    _m("dividend", "分红总额", "回报", "元", "", "最近 12 个月除权除息的现金分红合计"),
    _m("buyback", "回购金额", "回报", "元", "", "最近 12 个月起始的回购方案已回购金额，不区分用途"),
    _m("dividend_yield_pct", "股息率", "回报", "%", "high", "分红总额 ÷ 总市值"),
    _m("buyback_yield_pct", "回购收益率", "回报", "%", "high", "回购金额 ÷ 总市值"),
    _m("total_yield_pct", "股东回报率", "回报", "%", "high", "(分红总额 + 回购金额) ÷ 总市值"),
    _m("payout_ratio_pct", "派息率", "回报", "%", "", "分红总额 ÷ 归母净利润 TTM"),

    _m("price", "现价", "市场", "元", "", "最新成交价"),
    _m("change_pct", "涨跌幅", "市场", "%", "", "当日涨跌幅"),
    _m("turnover_pct", "换手率", "市场", "%", "", "当日换手率"),
    _m("amount", "成交额", "市场", "元", "", "当日成交额"),

    Metric("industry", "所处行业", "分类", "", "text", "", "业绩报表里的行业分类"),
)
METRIC_BY_KEY = {metric.key: metric for metric in METRICS}

# 港股能拿到的指标分两拨：行情走新浪全市场表，财务指标走东财 datacenter 逐只取
# （落库做增量更新）。净现金、现金流总量、分红回购总量、行业在港股仍然没有全市场
# 数据源，不进目录——宁可少几个指标，也不拿单只接口冒充全市场。
HK_METRICS: tuple[Metric, ...] = (
    _m("pe_ttm", "市盈率(TTM)", "估值", "倍", "low", "总市值 ÷ 归母净利润 TTM，东财 F10 口径"),
    _m("pb", "市净率", "估值", "倍", "low", "总市值 ÷ 净资产，东财 F10 口径"),
    _m(
        "pe_percentile_3y",
        "PE三年分位",
        "估值",
        "%",
        "low",
        "当前市盈率在近三年分布里的百分位，越低越便宜（港股历史 PE 自算）",
    ),
    _m(
        "pb_percentile_3y",
        "PB三年分位",
        "估值",
        "%",
        "low",
        "当前市净率在近三年历史分布里的百分位，越低越便宜",
    ),
    _m(
        "roe_trend_3y",
        "ROE三年变化",
        "盈利",
        "个百分点",
        "high",
        "最新报告期股东权益回报率 减 三年前同一季度的值，正数是三年里变好了",
    ),
    _m("market_cap", "总市值", "估值", "港元", "", "总市值，含 A 股部分"),
    _m("float_cap", "港股市值", "估值", "港元", "", "H 股部分市值，即港股这边的流通市值"),

    _m("roe", "股东权益回报率", "盈利", "%", "high", "各公司最新报告期，不同公司不同期"),
    _m("roa", "总资产回报率", "盈利", "%", "high", "各公司最新报告期"),
    _m("net_margin_pct", "销售净利率", "盈利", "%", "high", "净利润 ÷ 营业总收入"),
    _m("revenue", "营业总收入", "盈利", "报表币种", "high", "最新报告期累计营业总收入"),
    _m("net_profit", "净利润", "盈利", "报表币种", "high", "最新报告期净利润"),
    _m("eps", "每股收益", "盈利", "报表币种", "high", "最新报告期基本每股收益"),
    _m("bps", "每股净资产", "盈利", "报表币种", "high", "最新报告期每股净资产"),

    _m("dividend_yield_pct", "股息率", "回报", "%", "high", "每股股息 TTM ÷ 现价，东财 F10 口径"),
    _m("payout_ratio_pct", "派息比率", "回报", "%", "", "分红 ÷ 净利润"),
    _m(
        "dividend_per_share",
        "每股股息",
        "回报",
        "港元",
        "high",
        "最近 12 个月每股派息，东财 F10 港元口径",
    ),

    _m(
        "ocf_per_share",
        "每股经营现金流",
        "现金流",
        "报表币种",
        "high",
        "最新报告期每股经营活动现金流",
    ),

    _m("price", "现价", "市场", "港元", "", "最新成交价"),
    _m("change_pct", "涨跌幅", "市场", "%", "", "当日涨跌幅"),
    _m("amount", "成交额", "市场", "港元", "", "当日成交额"),
    _m("turnover_pct", "换手率", "市场", "%", "", "成交额 ÷ 港股市值"),

    # 烟蒂股研究口径 B2：来自 B1 的 hk_balance_snapshots / hk_market_snapshots /
    # hk_security_meta。原有 pb 保留不动，自算 PB 用新字段 pb_self。
    _m(
        "pb_self",
        "市净率(自算)",
        "估值",
        "倍",
        "low",
        "总市值 ÷ 归母权益；人民币报表按 HKD/CNY 折算，其他币种不再重复换算",
    ),
    _m(
        "mc_to_ncav",
        "市值/NCAV",
        "估值",
        "倍",
        "low",
        "总市值 ÷ 净流动资产(NCAV)；只在两者都大于 0 时计算",
    ),
    _m(
        "adj_ncav_to_mc",
        "调整后NCAV/市值",
        "估值",
        "倍",
        "high",
        "调整后NCAV ÷ 总市值；大于 1 表示保守折扣后仍高于市值",
    ),

    _m(
        "ncav",
        "净流动资产(NCAV)",
        "资产质量",
        "港元",
        "high",
        "流动资产 − 总负债；金融企业口径不可比",
    ),
    _m(
        "adj_ncav",
        "调整后NCAV",
        "资产质量",
        "港元",
        "high",
        "广义流动资产 + 0.7×(应收+0.5×合同资产) + 0.5×存货 + 0.3×发展中物业 − 总负债",
    ),
    _m("net_cash_strict", "狭义净现金", "净现金", "港元", "high", "现金及等价物 − 债务类合计"),
    _m(
        "net_cash_broad",
        "广义净现金",
        "净现金",
        "港元",
        "high",
        "广义流动资产 − 债务类合计；不含受限现金",
    ),
    _m(
        "net_cash_strict_to_mc",
        "狭义净现金/市值",
        "净现金",
        "倍",
        "high",
        "狭义净现金 ÷ 总市值；大于 1 即狭义净现金超过市值",
    ),
    _m(
        "net_cash_broad_to_mc",
        "广义净现金/市值",
        "净现金",
        "倍",
        "high",
        "广义净现金 ÷ 总市值；大于 1 即广义净现金超过市值",
    ),
    _m(
        "broad_liquid_to_ca",
        "广义流动资产/流动资产",
        "资产质量",
        "%",
        "high",
        "广义流动资产 ÷ 流动资产；不含受限现金",
    ),
    _m("cash_to_ca", "现金及等价物/流动资产", "资产质量", "%", "high", "现金及等价物 ÷ 流动资产"),
    _m("receivables_to_ca", "应收/流动资产", "资产质量", "%", "low", "应收账款 ÷ 流动资产"),
    _m(
        "inventory_property_to_ca",
        "存货+发展中物业/流动资产",
        "资产质量",
        "%",
        "low",
        "（存货 + 发展中物业）÷ 流动资产",
    ),
    _m(
        "related_party_to_ca",
        "应收关联方/流动资产",
        "资产质量",
        "%",
        "low",
        "应收关联方款项 ÷ 流动资产",
    ),

    _m(
        "adt20",
        "20日均成交额",
        "流动性",
        "港元",
        "high",
        "最近 20 个交易日成交额均值；冷启动用腾讯日线 close×volume 近似",
    ),
    _m(
        "stale_days",
        "报告滞后期",
        "数据",
        "天",
        "low",
        "行情快照日期 − 最新报告期；超过 365 天算 stale",
    ),
    _m("listing_years", "上市年数", "数据", "年", "", "按上市日期到面板生成日计算"),
    Metric(
        "market_cap_check",
        "市值校验",
        "数据",
        "",
        "text",
        "low",
        "东财市值与 价格×已发行股本 比值在 0.9–1.1 为 ok，否则 fail/missing",
    ),

    Metric("report_date", "报告期", "数据", "", "text", "", "最新资产负债表报告期（YYYY-MM-DD）"),
    Metric(
        "currency",
        "报表币种",
        "数据",
        "",
        "text",
        "",
        "原始报表币种；只有 CNY 报表再按 HKD/CNY 折算，其余东财已折成港元",
    ),
    Metric("board", "上市板块", "分类", "", "text", "", "港股主板或 GEM"),
    Metric(
        "sector_group",
        "行业分组",
        "分类",
        "",
        "text",
        "",
        "金融 / 地产开发 / 建筑 / 物业管理 / 其他",
    ),
)
HK_METRIC_BY_KEY = {metric.key: metric for metric in HK_METRICS}

_CATALOGS: dict[str, tuple[tuple[Metric, ...], dict[str, Metric]]] = {
    "A": (METRICS, METRIC_BY_KEY),
    "HK": (HK_METRICS, HK_METRIC_BY_KEY),
}


def catalog_of(market: str) -> tuple[tuple[Metric, ...], dict[str, Metric]]:
    """某个市场能用的指标目录。市场名写错直接报错，不默认当 A 股。"""
    try:
        return _CATALOGS[market]
    except KeyError as exc:
        raise ValueError(f"没有「{market}」这个市场") from exc


OPERATORS = ("gt", "gte", "lt", "lte", "eq", "ne", "between", "in")
OPERATOR_LABELS = {
    "gt": ">",
    "gte": "≥",
    "lt": "<",
    "lte": "≤",
    "eq": "=",
    "ne": "≠",
    "between": "介于",
    "in": "属于",
}


def _ak():
    import akshare as ak

    return ak


def _codes(series: pd.Series) -> pd.Series:
    return series.astype(str).str.strip().str.zfill(6)


def _num(series: pd.Series) -> pd.Series:
    return pd.to_numeric(series, errors="coerce")


def _change_pct(price: pd.Series, prev_close: pd.Series) -> pd.Series:
    """当日涨跌幅：正数涨、负数跌；昨收缺失或不大于 0 时留空，不猜。"""
    current = _num(price)
    previous = _num(prev_close)
    valid = previous.where(previous > 0)
    return (current - previous) / valid * 100


def _today() -> date:
    return datetime.now(_SHANGHAI).date()


def _stage(name: str, market: str = "A") -> None:
    """记下正在拉哪一块，给等待中的页面看。"""
    _STAGE[market] = name


def recent_periods(today: date, count: int) -> list[str]:
    """从 today 往前数 count 个报告期，新的在前。"""
    ends = ((12, 31), (9, 30), (6, 30), (3, 31))
    periods: list[str] = []
    year = today.year
    while len(periods) < count:
        for month, day in ends:
            if date(year, month, day) > today:
                continue
            periods.append(f"{year:04d}{month:02d}{day:02d}")
            if len(periods) == count:
                break
        year -= 1
    return periods


def _balance_frame(period: str) -> pd.DataFrame:
    with akshare_gate():
        frame = _ak().stock_zcfz_em(date=period).copy()
    frame["code"] = _codes(frame["股票代码"])
    frame["name"] = frame["股票简称"].astype(str).str.strip()
    frame["cash"] = _num(frame["资产-货币资金"])
    frame["receivables"] = _num(frame["资产-应收账款"])
    frame["inventory"] = _num(frame["资产-存货"])
    frame["total_assets"] = _num(frame["资产-总资产"])
    frame["total_liabilities"] = _num(frame["负债-总负债"])
    frame["equity"] = _num(frame["股东权益合计"])
    frame["debt_ratio"] = _num(frame["资产负债率"])
    return frame.drop_duplicates("code").set_index("code")


def _latest_balance(today: date) -> tuple[str, pd.DataFrame]:
    """最新一期能拿到全表的资产负债表。

    报告期刚结束那几天上游还没发数据，行数不够就退到上一个报告期——
    宁可晚一期，也不拿半张表算净现金。
    """
    for period in recent_periods(today, 6):
        try:
            frame = _balance_frame(period)
        except Exception as exc:  # noqa: BLE001 - 换报告期是这里唯一的出路
            logger.warning("资产负债表 %s 取不到：%s", period, exc)
            continue
        if len(frame) >= MIN_PERIOD_ROWS:
            return period, frame
        logger.warning("资产负债表 %s 只有 %d 行，按源截断处理", period, len(frame))
    raise ScreenSourceError("最近 6 个报告期都取不到完整的资产负债表")


def _yjbb_frame(period: str) -> pd.DataFrame:
    """业绩报表（净利润已核对等于归母净利润）。"""
    with akshare_gate():
        frame = _ak().stock_yjbb_em(date=period).copy()
    frame["code"] = _codes(frame["股票代码"])
    frame["net_profit"] = _num(frame["净利润-净利润"])
    frame["revenue"] = _num(frame["营业总收入-营业总收入"])
    frame["revenue_yoy"] = _num(frame["营业总收入-同比增长"])
    frame["profit_yoy"] = _num(frame["净利润-同比增长"])
    frame["eps"] = _num(frame["每股收益"])
    frame["bps"] = _num(frame["每股净资产"])
    frame["roe"] = _num(frame["净资产收益率"])
    frame["gross_margin"] = _num(frame["销售毛利率"])
    frame["ocf_per_share"] = _num(frame["每股经营现金流量"])
    frame["industry"] = frame["所处行业"].astype(str).str.strip()
    return frame.drop_duplicates("code").set_index("code")


def _ttm_profit(period: str, current: pd.DataFrame) -> pd.Series:
    """归母净利润 TTM。任一条腿缺失就是 NaN，不拿 0 补。"""
    if period.endswith("1231"):
        return current["net_profit"]
    year = int(period[:4])
    annual = _yjbb_frame(f"{year - 1}1231")["net_profit"]
    prior = _yjbb_frame(f"{year - 1}{period[4:]}")["net_profit"]
    index = annual.index.union(current.index).union(prior.index)
    return (
        annual.reindex(index)
        + current["net_profit"].reindex(index)
        - prior.reindex(index)
    )


def _cash_flow_frame(period: str) -> pd.DataFrame:
    with akshare_gate():
        frame = _ak().stock_xjll_em(date=period).copy()
    frame["code"] = _codes(frame["股票代码"])
    frame["operating_cash_flow"] = _num(frame["经营性现金流-现金流量净额"])
    frame["investing_cash_flow"] = _num(frame["投资性现金流-现金流量净额"])
    frame["financing_cash_flow"] = _num(frame["融资性现金流-现金流量净额"])
    return frame.drop_duplicates("code").set_index("code")


def _dividend_frame(today: date, start: date, end: date) -> pd.Series:
    """窗口内到手的现金分红，按代码合计。

    除权除息日落在窗口内才算到手；还没除权的按预案公告日算进来，
    否则刚过董事会、还没到除权日的那批会整批漏掉。
    """
    frames = []
    for period in recent_periods(today, 8):
        with akshare_gate():
            frame = _ak().stock_fhps_em(date=period).copy()
        frame["code"] = _codes(frame["代码"])
        frame["per_10"] = _num(frame["现金分红-现金分红比例"])
        frame["shares"] = _num(frame["总股本"])
        frame["ex_date"] = pd.to_datetime(frame["除权除息日"], errors="coerce")
        frame["plan_date"] = pd.to_datetime(frame["预案公告日"], errors="coerce")
        frame["period"] = period
        frames.append(frame[["code", "per_10", "shares", "ex_date", "plan_date", "period"]])
    dividends = pd.concat(frames, ignore_index=True).dropna(subset=["per_10"])
    dividends["paid_at"] = dividends["ex_date"].fillna(dividends["plan_date"])
    window = dividends[
        (dividends["paid_at"] >= pd.Timestamp(start))
        & (dividends["paid_at"] <= pd.Timestamp(end))
    ]
    window = window.drop_duplicates(["code", "period"]).copy()
    window["dividend"] = window["per_10"] / 10 * window["shares"]
    return window.groupby("code")["dividend"].sum()


def _buyback_frame(start: date, end: date) -> pd.Series:
    """窗口内起始的回购方案已回购金额，按代码合计。"""
    with akshare_gate():
        frame = _ak().stock_repurchase_em().copy()
    frame["code"] = _codes(frame["股票代码"])
    frame["amount"] = _num(frame["已回购金额"])
    frame["started_at"] = pd.to_datetime(frame["回购起始时间"], errors="coerce")
    window = frame[
        (frame["started_at"] >= pd.Timestamp(start))
        & (frame["started_at"] <= pd.Timestamp(end))
        & frame["amount"].notna()
    ]
    return window.groupby("code")["amount"].sum()


def _quotes(codes: list[str]) -> dict[str, dict[str, Any]]:
    """腾讯批量报价，返回 {代码: 报价}。取不到的不进字典，调用方自己认。"""
    from stock_agent.models import SecurityCandidate
    from stock_agent.sources import tencent
    from stock_agent.sources.market import tencent_symbol

    if not codes:
        return {}
    symbols = [
        tencent_symbol(SecurityCandidate(market="A", code=code, symbol=code, name=code))
        for code in codes
    ]
    return {
        str(quote["code"]).strip().zfill(6): quote
        for quote in tencent.quotes(symbols).values()
    }


def _merge_valuation(panel: pd.DataFrame, market: str) -> pd.DataFrame:
    """把估值分位三列并进面板。

    库里还没有分位数据时给空列，不报错：面板照常能筛，只是这三列没数。
    分位是独立模块算好的，冷启动跑完就有。
    """
    from stock_agent.valuation import metric_frame

    columns = ("pe_percentile_3y", "pb_percentile_3y", "roe_trend_3y")
    frame = metric_frame(market)
    if frame.empty:
        for column in columns:
            panel[column] = float("nan")
        return panel
    # 面板会先把目录里的每个指标补成空列，和这里的列名撞上，
    # pandas 会把合并结果改成 xxx_x / xxx_y，原名还是空的。先删掉再合。
    panel = panel.drop(columns=[column for column in columns if column in panel.columns])
    return panel.merge(frame, left_on="code", right_index=True, how="left")


def build_panel(today: date | None = None) -> tuple[pd.DataFrame, dict[str, Any]]:
    """拉全市场数据，合成每只票一行、每个指标一列的宽表。"""
    today = today or _today()
    end = today
    start = today - timedelta(days=WINDOW_DAYS)
    _stage("资产负债表")
    period, balance = _latest_balance(today)
    _stage("业绩报表")
    current = _yjbb_frame(period)
    _stage("现金流")
    cash_flow = _cash_flow_frame(period)
    panel = balance[["name", "cash", "receivables", "inventory", "total_assets",
                    "total_liabilities", "equity", "debt_ratio"]].copy()
    for column in ("revenue", "revenue_yoy", "profit_yoy", "eps", "bps", "roe",
                   "gross_margin", "ocf_per_share", "industry", "net_profit"):
        panel[column] = current[column].reindex(panel.index)
    for column in ("operating_cash_flow", "investing_cash_flow", "financing_cash_flow"):
        panel[column] = cash_flow[column].reindex(panel.index)
    panel["net_profit_ttm"] = _ttm_profit(period, current).reindex(panel.index)
    _stage("分红")
    panel["dividend"] = _dividend_frame(today, start, end).reindex(panel.index).fillna(0.0)
    _stage("回购")
    panel["buyback"] = _buyback_frame(start, end).reindex(panel.index).fillna(0.0)

    _stage("行情")
    quotes = _quotes(panel.index.tolist())
    quote_frame = pd.DataFrame.from_dict(quotes, orient="index")
    for column, key in (
        ("price", "last_price"),
        ("pe_ttm", "pe_ttm"),
        ("pb", "pb"),
        ("market_cap", "market_cap"),
        ("float_cap", "float_cap"),
        ("turnover_pct", "turnover_pct"),
        ("amount", "amount"),
    ):
        panel[column] = _num(quote_frame[key]).reindex(panel.index) if key in quote_frame else None
    # 涨跌幅直接拿现价和昨收算，不额外发请求；缺昨收的票留空，排序时排最后
    prev_close = (
        _num(quote_frame["prev_close"]).reindex(panel.index)
        if "prev_close" in quote_frame
        else pd.Series(float("nan"), index=panel.index)
    )
    panel["change_pct"] = _change_pct(panel["price"], prev_close)

    panel["net_cash"] = panel["cash"] - panel["total_liabilities"]
    panel["net_cash_to_cap_pct"] = panel["net_cash"] / panel["market_cap"] * 100
    panel["net_margin_pct"] = panel["net_profit"] / panel["revenue"] * 100
    panel["dividend_yield_pct"] = panel["dividend"] / panel["market_cap"] * 100
    panel["buyback_yield_pct"] = panel["buyback"] / panel["market_cap"] * 100
    panel["total_yield_pct"] = panel["dividend_yield_pct"] + panel["buyback_yield_pct"]
    panel["payout_ratio_pct"] = panel["dividend"] / panel["net_profit_ttm"] * 100

    panel = panel.reset_index().rename(columns={"index": "code"})
    panel["industry"] = panel["industry"].replace({"nan": "", "None": ""})
    panel = _merge_valuation(panel, "A")
    # 标了 REIT 的标的走「按假设算账」，不进股票筛选面板
    panel = drop_reit_frame(panel, market="A")
    meta = {
        "period": period,
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "generated_at": datetime.now(_SHANGHAI).strftime("%Y-%m-%d %H:%M"),
        "quoted": len(quotes),
    }
    return panel, meta


def _as_utc(value: datetime) -> datetime:
    """sqlite 取出来的时间戳不带时区，按 UTC 算。"""
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _sync_hk_fundamentals(
    codes: list[str], *, force: bool = False
) -> dict[str, dict[str, Any]]:
    """港股财务指标落库 + 增量更新：库里新鲜的直接用，只补缺失和过期的。

    东财 datacenter 逐只给，一次两千多只要几分钟；不落库的话每半小时就要重来一遍，
    慢而且容易把上游打疼。force=True 绕过 24 小时 TTL，给每日定时同步用。
    """
    from stock_agent.database import HKFundamental, SessionLocal

    session = SessionLocal()
    try:
        stored = {
            row.code: (row.payload or {}, row.updated_at)
            for row in session.query(HKFundamental).all()
        }
    finally:
        session.close()
    cutoff = datetime.now(UTC) - timedelta(hours=HK_FUNDAMENTAL_TTL_HOURS)
    fresh: dict[str, dict[str, Any]] = {}
    stale: list[str] = []
    for code in codes:
        payload, updated_at = stored.get(code, ({}, None))
        if (
            not force
            and payload
            and updated_at is not None
            and _as_utc(updated_at) > cutoff
        ):
            fresh[code] = payload
        else:
            stale.append(code)
    if not stale:
        return fresh
    fetched = hk.hk_indicators(
        stale, progress=lambda done, total: _stage(f"港股基本面 {done}/{total}", "HK")
    )
    session = SessionLocal()
    try:
        for code, payload in fetched.items():
            row = session.get(HKFundamental, code)
            if row is None:
                session.add(HKFundamental(code=code, payload=payload))
            else:
                row.payload = payload
                row.updated_at = datetime.now(UTC)
        session.commit()
    finally:
        session.close()
    fresh.update(fetched)
    # 上游偶尔整批取不到（改字段/限流/断网）：保留库里上次的指标，
    # 宁可显示稍旧数据，也别把全市场基本面清空成 0 只。
    for code in stale:
        if code in fresh:
            continue
        payload, _ = stored.get(code, ({}, None))
        if payload:
            fresh[code] = payload
    return fresh


HK_SECTOR_GROUP_LABELS: dict[str, str] = {
    "financial": "金融",
    "property_dev": "地产开发",
    "construction": "建筑",
    "property_mgmt": "物业管理",
    "other": "其他",
}

_HK_BALANCE_FIELDS = (
    "report_date",
    "statement_currency",
    "ncav",
    "adj_ncav",
    "net_cash_strict",
    "net_cash_broad",
    "broad_liquid_to_ca",
    "cash_to_ca",
    "receivables_to_ca",
    "inventory_property_to_ca",
    "related_party_to_ca",
)
_HK_MARKET_FIELDS = (
    "trade_date",
    "market_cap_f10",
    "market_cap_check",
    "pb_self",
    "mc_to_ncav",
    "adt20",
    "adt20_days",
    "report_date_used",
    "stale_days",
)
_HK_META_FIELDS = ("board", "listing_date", "sector_group")


def _empty_hk_snapshot_frames() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    return (
        pd.DataFrame(columns=["code", *_HK_BALANCE_FIELDS]),
        pd.DataFrame(columns=["code", *_HK_MARKET_FIELDS]),
        pd.DataFrame(columns=["code", *_HK_META_FIELDS]),
    )


def _latest_snapshot_frame(
    rows: list[Any],
    fields: tuple[str, ...],
    date_field: str | None = None,
) -> pd.DataFrame:
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        data = dict(row._mapping)
        code = str(data.get("code") or "").strip().zfill(5)
        data["code"] = code
        old = latest.get(code)
        if old is None or (
            date_field is not None
            and str(data.get(date_field) or "") > str(old.get(date_field) or "")
        ):
            latest[code] = data
    if not latest:
        return pd.DataFrame(columns=["code", *fields])
    return pd.DataFrame(list(latest.values()), columns=["code", *fields])


def _load_hk_snapshot_frames() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """读 B1 三张港股快照表的最新行。

    表还没建或库文件不存在时返回空表，旧指标照常可用——B2 的字段是增量能力，
    不该把旧筛选面板一起拖死。
    """
    try:
        from pathlib import Path

        from sqlalchemy import select
        from sqlalchemy.exc import OperationalError, ProgrammingError

        from stock_agent.database import (
            HKBalanceSnapshot,
            HKMarketSnapshot,
            HKSecurityMeta,
            SessionLocal,
            engine,
        )

        db_path = engine.url.database
        if (
            engine.url.get_backend_name() == "sqlite"
            and db_path
            and db_path != ":memory:"
            and not Path(db_path).exists()
        ):
            return _empty_hk_snapshot_frames()
        session = SessionLocal()
        try:
            balance_rows = session.execute(
                select(
                    HKBalanceSnapshot.code,
                    *(getattr(HKBalanceSnapshot, field) for field in _HK_BALANCE_FIELDS),
                )
            ).all()
            market_rows = session.execute(
                select(
                    HKMarketSnapshot.code,
                    *(getattr(HKMarketSnapshot, field) for field in _HK_MARKET_FIELDS),
                )
            ).all()
            meta_rows = session.execute(
                select(
                    HKSecurityMeta.code,
                    *(getattr(HKSecurityMeta, field) for field in _HK_META_FIELDS),
                )
            ).all()
        finally:
            session.close()
    except (OperationalError, ProgrammingError) as exc:
        logger.warning("港股烟蒂快照表暂不可用，B2 指标先留空：%s", exc)
        return _empty_hk_snapshot_frames()
    return (
        _latest_snapshot_frame(balance_rows, _HK_BALANCE_FIELDS, "report_date"),
        _latest_snapshot_frame(market_rows, _HK_MARKET_FIELDS, "trade_date"),
        _latest_snapshot_frame(meta_rows, _HK_META_FIELDS),
    )


def _merge_hk_snapshot_frames(
    frame: pd.DataFrame,
    balances: pd.DataFrame,
    markets: pd.DataFrame,
    metas: pd.DataFrame,
    *,
    as_of: date | None = None,
) -> pd.DataFrame:
    """把 B1 快照的烟蒂口径列并进港股面板，并算交叉比值。"""
    panel = frame.copy()
    panel["code"] = panel["code"].astype(str).str.strip().str.zfill(5)
    fallback_report = (
        panel["report_date"].fillna("").astype(str).str.strip().str.slice(0, 10).tolist()
        if "report_date" in panel.columns
        else [""] * len(panel)
    )
    drop_cols = [
        "report_date",
        "currency",
        "ncav",
        "adj_ncav",
        "net_cash_strict",
        "net_cash_broad",
        "broad_liquid_to_ca",
        "cash_to_ca",
        "receivables_to_ca",
        "inventory_property_to_ca",
        "related_party_to_ca",
        "adj_ncav_to_mc",
        "net_cash_strict_to_mc",
        "net_cash_broad_to_mc",
        "pb_self",
        "mc_to_ncav",
        "adt20",
        "adt20_days",
        "snapshot_report_date",
        "balance_report_date",
        "stale_days",
        "market_cap_check",
        "market_cap_f10",
        "board",
        "listing_date",
        "sector_group",
    ]
    panel = panel.drop(columns=[col for col in drop_cols if col in panel.columns])

    if balances is not None and not balances.empty:
        b = balances.copy()
        for col in _HK_BALANCE_FIELDS:
            if col not in b.columns:
                b[col] = float("nan")
        b["code"] = b["code"].astype(str).str.strip().str.zfill(5)
        b = b[["code", *_HK_BALANCE_FIELDS]].drop_duplicates("code", keep="last")
        b = b.rename(
            columns={
                "report_date": "balance_report_date",
                "statement_currency": "currency",
            }
        )
        panel = panel.merge(b, on="code", how="left")
    if markets is not None and not markets.empty:
        m = markets.copy()
        for col in _HK_MARKET_FIELDS:
            if col not in m.columns:
                m[col] = float("nan")
        m["code"] = m["code"].astype(str).str.strip().str.zfill(5)
        m = m[["code", *_HK_MARKET_FIELDS]].drop_duplicates("code", keep="last")
        m = m.rename(columns={"report_date_used": "snapshot_report_date"})
        panel = panel.merge(m, on="code", how="left")
    if metas is not None and not metas.empty:
        mt = metas.copy()
        for col in _HK_META_FIELDS:
            if col not in mt.columns:
                mt[col] = ""
        mt["code"] = mt["code"].astype(str).str.strip().str.zfill(5)
        mt = mt[["code", *_HK_META_FIELDS]].drop_duplicates("code", keep="last")
        raw_group = mt["sector_group"]
        mt["sector_group"] = raw_group.map(
            lambda value: HK_SECTOR_GROUP_LABELS.get(str(value), str(value))
            if pd.notna(value) and str(value).strip()
            else ""
        )
        panel = panel.merge(mt, on="code", how="left")

    text_cols = (
        "currency",
        "board",
        "listing_date",
        "sector_group",
        "market_cap_check",
        "snapshot_report_date",
        "balance_report_date",
    )
    for col in text_cols:
        if col not in panel.columns:
            panel[col] = ""

    def _text(col: str, limit: int | None = None) -> pd.Series:
        series = panel[col].fillna("").astype(str).str.strip()
        return series.str.slice(0, limit) if limit else series

    snapshot_report = _text("snapshot_report_date", 10)
    balance_report = _text("balance_report_date", 10)
    fund_report = pd.Series(fallback_report, index=panel.index)
    report_date = snapshot_report.where(snapshot_report != "", balance_report)
    panel["report_date"] = report_date.where(report_date != "", fund_report)
    for col in ("currency", "board", "sector_group", "market_cap_check"):
        panel[col] = _text(col)
    panel["listing_date"] = _text("listing_date", 10)

    numeric_cols = (
        "ncav",
        "adj_ncav",
        "net_cash_strict",
        "net_cash_broad",
        "broad_liquid_to_ca",
        "cash_to_ca",
        "receivables_to_ca",
        "inventory_property_to_ca",
        "related_party_to_ca",
        "market_cap_f10",
        "pb_self",
        "mc_to_ncav",
        "adt20",
        "adt20_days",
        "stale_days",
    )
    for col in numeric_cols:
        if col not in panel.columns:
            panel[col] = float("nan")
        panel[col] = pd.to_numeric(panel[col], errors="coerce")
    for col in (
        "broad_liquid_to_ca",
        "cash_to_ca",
        "receivables_to_ca",
        "inventory_property_to_ca",
        "related_party_to_ca",
    ):
        panel[col] = panel[col] * 100

    base_cap = (
        pd.to_numeric(panel["market_cap"], errors="coerce")
        if "market_cap" in panel.columns
        else pd.Series(float("nan"), index=panel.index, dtype="float64")
    )
    cap = panel["market_cap_f10"].where(panel["market_cap_f10"].notna(), base_cap)
    positive_cap = cap.where(cap > 0)
    panel["adj_ncav_to_mc"] = panel["adj_ncav"] / positive_cap
    panel["net_cash_strict_to_mc"] = panel["net_cash_strict"] / positive_cap
    panel["net_cash_broad_to_mc"] = panel["net_cash_broad"] / positive_cap
    # 行情/财务没有市值时用东财 F10 市值补上：预置里的「市值≥1亿」等条件和面板显示要一致。
    panel["market_cap"] = base_cap.where(base_cap.notna(), panel["market_cap_f10"])

    as_of_day = as_of or _today()

    def _listing_years(value: Any) -> float:
        text = "" if value is None else str(value).strip()
        if len(text) < 10:
            return float("nan")
        try:
            listed = date.fromisoformat(text[:10])
        except ValueError:
            return float("nan")
        return (as_of_day - listed).days / 365.25

    panel["listing_years"] = panel["listing_date"].map(_listing_years).astype(float)
    report_dates = pd.to_datetime(panel["report_date"], errors="coerce")
    fallback_stale = (pd.Timestamp(as_of_day) - report_dates).dt.days
    panel["stale_days"] = panel["stale_days"].where(
        panel["stale_days"].notna(), fallback_stale
    )
    return panel


def build_hk_panel() -> tuple[pd.DataFrame, dict[str, Any]]:
    """港股全市场面板：新浪行情 + 东财财务指标 + B1 烟蒂快照。

    财务指标是逐只取的，第一次要几分钟，之后走增量。取不到的股票只有行情没有财务，
    不会被丢掉——面板仍是全市场，只是它那几列空着。B1 三张快照表的字段不联网，
    直接读库；表还没数据时这些列留空，旧筛选指标照常工作。
    """
    _stage("港股行情", "HK")
    universe = hk.hk_universe()
    _stage("港股基本面", "HK")
    fundamentals = _sync_hk_fundamentals(universe["code"].tolist())
    frame = pd.DataFrame.from_dict(fundamentals, orient="index")
    frame.index.name = "code"
    panel = universe.merge(frame.reset_index(), on="code", how="left")
    _stage("港股烟蒂快照", "HK")
    balances, markets, metas = _load_hk_snapshot_frames()
    panel = _merge_hk_snapshot_frames(panel, balances, markets, metas)
    for metric in HK_METRICS:
        if metric.key not in panel.columns:
            panel[metric.key] = "" if metric.kind == "text" else float("nan")
        elif metric.kind == "number":
            panel[metric.key] = pd.to_numeric(panel[metric.key], errors="coerce")
        else:
            panel[metric.key] = panel[metric.key].fillna("").astype(str)
    # 换手率 = 成交额 ÷ 港股市值；没有港股市值就算不出来
    turnover = panel["amount"] / panel["float_cap"] * 100
    panel["turnover_pct"] = turnover.where(
        panel["float_cap"].notna() & (panel["float_cap"] > 0)
    )
    panel = _merge_valuation(panel, "HK")
    panel = drop_reit_frame(panel, market="HK")
    meta = {
        "market": "HK",
        # 港股各公司报告期不同，没有统一报告期，页面不显示这一项
        "period": "",
        "generated_at": datetime.now(_SHANGHAI).strftime("%Y-%m-%d %H:%M"),
        "quoted": int(panel["price"].notna().sum()),
        "fundamentals": int(panel["roe"].notna().sum()),
    }
    return panel, meta


def _build(market: str) -> tuple[pd.DataFrame, dict[str, Any]]:
    return build_hk_panel() if market == "HK" else build_panel()


def _cache_fresh(now: float, market: str = "A") -> bool:
    cached = _PANEL_CACHE.get(market)
    return cached is not None and now - cached[0] < CACHE_TTL_SECONDS


def current_panel(market: str = "A") -> tuple[pd.DataFrame, dict[str, Any]] | None:
    """手上已有的面板（可能已过半小时），没有就是 None。

    筛选走这里：改条件只做纯计算，绝不触发拉数。
    """
    cached = _PANEL_CACHE.get(market)
    return cached[1] if cached is not None else None


def cache_panel(market: str, panel: pd.DataFrame, meta: dict[str, Any]) -> None:
    """把已经建好的面板放进缓存。

    哨兵每天扫完市场时顺手调一次：晚上打开筛选器就不用再等一分钟拉数。
    """
    with _BUILD_LOCK:
        _PANEL_CACHE[market] = (time.monotonic(), (panel, meta))
        _BUILD[market].update(status="idle", error="")


def panel_state(market: str = "A") -> dict[str, Any]:
    """面板状态：idle / building / ready / stale / failed。

    stale 是指面板还在但超过半小时：还能继续筛选，只是数据不是最新的。
    """
    now = time.monotonic()
    build = _BUILD[market]
    with _BUILD_LOCK:
        status, error, started = build["status"], build["error"], build["started_at"]
    if status == "building":
        return {
            "status": "building",
            "stage": _STAGE[market],
            "elapsed": round(now - started, 1),
        }
    cached = _PANEL_CACHE.get(market)
    if cached is not None:
        return {
            "status": "ready" if _cache_fresh(now, market) else "stale",
            "age": int(now - cached[0]),
            **cached[1][1],
        }
    if status == "failed":
        return {"status": "failed", "error": error}
    return {"status": "idle"}


def _build_in_background(market: str) -> None:
    try:
        built = _build(market)
    except Exception as exc:  # noqa: BLE001 - 失败要留在状态里给用户看
        logger.exception("%s 面板拉数失败", MARKET_LABELS[market])
        with _BUILD_LOCK:
            _BUILD[market].update(status="failed", error=str(exc) or type(exc).__name__)
        return
    with _BUILD_LOCK:
        _PANEL_CACHE[market] = (time.monotonic(), built)
        _BUILD[market]["status"] = "idle"


def start_panel_build(refresh: bool = False, market: str = "A") -> dict[str, Any]:
    """后台拉面板，立刻返回状态。正在拉时不重复起线程。"""
    with _BUILD_LOCK:
        build = _BUILD[market]
        if build["status"] == "building" or (
            not refresh and _cache_fresh(time.monotonic(), market)
        ):
            return panel_state(market)
        build.update(status="building", error="", started_at=time.monotonic())
    _stage("", market)
    threading.Thread(
        target=_build_in_background, args=(market,), name=f"screener-panel-{market}", daemon=True
    ).start()
    return panel_state(market)


def get_panel(refresh: bool = False, market: str = "A") -> tuple[pd.DataFrame, dict[str, Any]]:
    """同步取面板（脚本和测试用）。页面走 start_panel_build + current_panel。"""
    if not refresh and _cache_fresh(time.monotonic(), market):
        return _PANEL_CACHE[market][1]
    built = _build(market)
    with _BUILD_LOCK:
        _PANEL_CACHE[market] = (time.monotonic(), built)
        _BUILD[market]["status"] = "idle"
    return built


def _coerce_value(metric: Metric, op: str, value: Any) -> Any:
    """把条件里的值规整成能比较的形态；类型不对就报错，不猜。"""
    if metric.kind == "text":
        if op == "in":
            if not isinstance(value, list) or not value:
                raise ValueError(f"{metric.label} 的「属于」需要给一个非空列表")
            return [str(item).strip() for item in value]
        if op not in ("eq", "ne"):
            raise ValueError(f"{metric.label} 是文字，只能用 = 或 ≠")
        return str(value).strip()
    if op == "between":
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            raise ValueError(f"{metric.label} 的「介于」需要给两个数")
        low, high = float(value[0]), float(value[1])
        if low > high:
            raise ValueError(f"{metric.label} 的「介于」下限不能大于上限")
        return [low, high]
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{metric.label} 的取值必须是数字") from exc


def _clean_condition(condition: dict[str, Any], market: str = "A") -> dict[str, Any]:
    """规整一条条件。指标不在该市场目录里、运算符不合法、取值类型不对都报错，不猜。"""
    key = str(condition.get("metric") or "").strip()
    _, by_key = catalog_of(market)
    metric = by_key.get(key)
    if metric is None:
        # A 股有、港股没有的指标要说清是「港股没有」，否则用户以为是打错字了
        if key in METRIC_BY_KEY and market != "A":
            raise ValueError(f"{MARKET_LABELS[market]}没有「{key}」这个指标")
        raise ValueError(f"没有「{key}」这个指标")
    op = str(condition.get("op") or "").strip()
    if op not in OPERATORS:
        raise ValueError(f"「{metric.label}」的运算符「{op}」不合法")
    return {"metric": key, "op": op, "value": _coerce_value(metric, op, condition.get("value"))}


def validate_conditions(
    conditions: list[dict[str, Any]], market: str = "A"
) -> list[dict[str, Any]]:
    """校验并规整条件列表。"""
    if not conditions:
        raise ValueError("至少要有一条筛选条件")
    cleaned: list[dict[str, Any]] = []
    for index, condition in enumerate(conditions, start=1):
        try:
            cleaned.append(_clean_condition(condition, market))
        except ValueError as exc:
            raise ValueError(f"第 {index} 条：{exc}") from exc
    return cleaned


def sanitize_conditions(
    conditions: list[dict[str, Any]],
    market: str = "A",
) -> tuple[list[dict[str, Any]], list[str]]:
    """逐条过筛：坏条件不抛错，把原因退回来。

    AI 翻译出来的条件走这里：目录里没有的指标、不合法的取值都剔除并说明，
    不能让它们混进筛选，也不能让整次解析失败。
    """
    cleaned: list[dict[str, Any]] = []
    rejected: list[str] = []
    for condition in conditions:
        try:
            cleaned.append(_clean_condition(condition, market))
        except ValueError as exc:
            rejected.append(str(exc))
    return cleaned, rejected


def _jsonable(value: Any) -> Any:
    """面板里是 numpy 标量：进 JSON 前转成 Python 原生类型，NaN 变 None。

    np.float64 是 float 的子类，json 能编码；但 np.int64 不是，
    整列恰好是整数时会直接把接口打成 500。
    """
    if isinstance(value, float):
        return None if value != value else value
    if type(value).__module__.startswith("numpy"):
        return _jsonable(value.item())
    return value


def _mask(panel: pd.DataFrame, condition: dict[str, Any], metric: Metric) -> pd.Series:
    column = panel[metric.key]
    op, value = condition["op"], condition["value"]
    if metric.kind == "text":
        text = column.fillna("").astype(str).str.strip()
        if op == "eq":
            return text == value
        if op == "ne":
            return text != value
        return text.isin(value)
    numeric = pd.to_numeric(column, errors="coerce")
    if op == "gt":
        return numeric > value
    if op == "gte":
        return numeric >= value
    if op == "lt":
        return numeric < value
    if op == "lte":
        return numeric <= value
    if op == "eq":
        return numeric == value
    if op == "ne":
        return numeric != value
    return (numeric >= value[0]) & (numeric <= value[1])


def apply_filters(
    panel: pd.DataFrame,
    conditions: list[dict[str, Any]],
    *,
    logic: Literal["and", "or"] = "and",
    sort: str = "total_yield_pct",
    descending: bool = True,
    limit: int = DEFAULT_LIMIT,
    market: str = "A",
) -> dict[str, Any]:
    """在面板上按条件筛选。纯计算，不碰网络。

    返回命中行和每条条件之后的剩余只数：条件按顺序叠加，
    看得到是哪一条把范围收窄的。
    """
    cleaned = validate_conditions(conditions, market)
    _, by_key = catalog_of(market)
    if sort not in by_key:
        raise ValueError(f"没有「{sort}」这个指标，不能按它排序")
    # 「且」从全真起步逐条收窄；「或」从全假起步逐条放宽，否则第一条就等于没筛
    alive = pd.Series(logic == "and", index=panel.index)
    steps: list[dict[str, Any]] = []
    for condition in cleaned:
        metric = by_key[condition["metric"]]
        hit = _mask(panel, condition, metric)
        alive = (alive & hit) if logic == "and" else (alive | hit)
        steps.append(
            {
                "metric": metric.key,
                "label": metric.label,
                "op": condition["op"],
                "op_label": OPERATOR_LABELS[condition["op"]],
                "value": condition["value"],
                "remaining": int(alive.sum()),
            }
        )
    result = panel[alive]
    if sort in result.columns:
        result = result.sort_values(sort, ascending=not descending, na_position="last")
    total = int(len(result))
    records = result.head(max(1, limit)).to_dict("records")
    for record in records:
        for key, value in list(record.items()):
            record[key] = _jsonable(value)
    return {
        "counts": {"universe": int(len(panel)), "passed": total, "returned": len(records)},
        "steps": steps,
        "items": records,
    }


# 市场榜单：只按一个字段排序看全市场，不跑我的口径命中数与风格分。
# 字段名对应 screener 面板列；方向 ascending=True 表示升序（跌幅榜）。
MOVERS: dict[str, tuple[str, bool]] = {
    "gainers": ("change_pct", False),
    "losers": ("change_pct", True),
    "turnover": ("amount", False),
    "turnover_rate": ("turnover_pct", False),
    "mega_cap": ("market_cap", False),
    "dividend": ("dividend_yield_pct", False),
}
MOVERS_LIMIT_DEFAULT = 100
MOVERS_LIMIT_MAX = 200
MOVER_COLUMNS: tuple[str, ...] = (
    "code",
    "name",
    "industry",
    "price",
    "change_pct",
    "amount",
    "turnover_pct",
    "market_cap",
    "pe_ttm",
    "dividend_yield_pct",
)


def rank_panel(
    frame: pd.DataFrame,
    list_key: str,
    *,
    market: str = "A",
    limit: int = MOVERS_LIMIT_DEFAULT,
) -> dict[str, Any]:
    """按榜单定义给面板排序取前 N 行。纯计算，不碰网络、不跑口径打分。

    空值始终排最后；同等数值保持面板原顺序（稳定排序）。
    """
    if market not in MARKETS:
        raise ValueError(f"没有「{market}」这个市场")
    if list_key not in MOVERS:
        raise ValueError(f"没有「{list_key}」这个榜单")
    field, ascending = MOVERS[list_key]
    sortable = (
        frame
        if field in frame.columns
        else frame.assign(**{field: float("nan")})
    )
    ordered = sortable.sort_values(
        field, ascending=ascending, na_position="last", kind="mergesort"
    )
    take = min(max(int(limit), 1), MOVERS_LIMIT_MAX)
    picked = ordered.head(take)
    columns = [column for column in MOVER_COLUMNS if column in picked.columns]
    if field not in columns and field in picked.columns:
        columns.append(field)
    items: list[dict[str, Any]] = []
    for record in picked[columns].to_dict("records"):
        item = {key: _jsonable(value) for key, value in record.items()}
        item["market"] = market
        items.append(item)
    return {
        "list": list_key,
        "items": items,
        "counts": {"universe": int(len(frame)), "returned": len(items)},
    }


def metric_catalog(market: str = "A") -> list[dict[str, str]]:
    """给前端下拉和 AI 提示词用的指标目录。"""
    return [metric.as_dict() for metric in catalog_of(market)[0]]


# 默认口径 = 内置的价值筛选。PE 那条实际是 0 < PE < 10：亏损股的 PE 是负数，
# 只写「< 10」会把它们一起放进来，所以多一条 PE > 0。页面上可以删掉。
DEFAULT_CONDITIONS: list[dict[str, Any]] = [
    {"metric": "net_cash", "op": "gt", "value": 0},
    {"metric": "pe_ttm", "op": "gt", "value": 0},
    {"metric": "pe_ttm", "op": "lt", "value": 10},
    {"metric": "total_yield_pct", "op": "gt", "value": 5},
]

# 港股没有净现金和回购数据，默认口径落在估值、ROE 和股息率上：
# 亏损股 PE 是负数，所以和 A 股一样多一条 PE > 0。
HK_DEFAULT_CONDITIONS: list[dict[str, Any]] = [
    {"metric": "pe_ttm", "op": "gt", "value": 0},
    {"metric": "pe_ttm", "op": "lt", "value": 10},
    {"metric": "roe", "op": "gt", "value": 10},
    {"metric": "dividend_yield_pct", "op": "gt", "value": 3},
]

# 烟蒂股研究口径预置（B2）：只是可编辑的筛选模板，不覆盖上面的默认条件，
# 也不写进用户的 screen_presets。点一下载入条件后可以继续改，再存成自己的预设。
# 阈值对应研究文档第 4/5 节口径；仅用于事实筛选，不是买入建议。
HK_RESEARCH_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "key": "strict_net_net",
        "name": "严格净净资产",
        "desc": (
            "主板、上市≥3年、非金融/地产开发/建筑/物业管理的其他行业；市值≥1亿港元、"
            "20日均成交额≥100万；市值≤2/3 NCAV 且保守折扣后 NCAV 仍高于市值。"
            "仅作研究筛选，不是买入建议。"
        ),
        "logic": "and",
        "conditions": [
            {"metric": "sector_group", "op": "eq", "value": "其他"},
            {"metric": "board", "op": "eq", "value": "主板"},
            {"metric": "listing_years", "op": "gte", "value": 3},
            {"metric": "market_cap_check", "op": "eq", "value": "ok"},
            {"metric": "stale_days", "op": "lte", "value": 365},
            {"metric": "market_cap", "op": "gte", "value": 1e8},
            {"metric": "adt20", "op": "gte", "value": 1e6},
            {"metric": "mc_to_ncav", "op": "lte", "value": 2 / 3},
            {"metric": "adj_ncav_to_mc", "op": "gt", "value": 1},
        ],
        "sort": "mc_to_ncav",
        "descending": False,
    },
    {
        "key": "net_cash_over_cap",
        "name": "净现金>市值",
        "desc": (
            "非金融、市值校验通过、报告≤365天，且狭义净现金（现金等价物 − 债务类合计）"
            "大于总市值。先看现金能否动用、是否受限/存关联方，仅作研究观察。"
        ),
        "logic": "and",
        "conditions": [
            {"metric": "sector_group", "op": "ne", "value": "金融"},
            {"metric": "market_cap_check", "op": "eq", "value": "ok"},
            {"metric": "stale_days", "op": "lte", "value": 365},
            {"metric": "net_cash_strict_to_mc", "op": "gt", "value": 1},
        ],
        "sort": "net_cash_strict_to_mc",
        "descending": True,
    },
    {
        "key": "wide_deep_value",
        "name": "宽口径深价值",
        "desc": (
            "非金融、市值校验通过、报告≤365天，自算 PB<0.5、狭义净现金>0、股息率≥4%、"
            "市值≥10亿港元、20日均成交额≥200万。高股息可能含一次性，仅作研究观察。"
        ),
        "logic": "and",
        "conditions": [
            {"metric": "sector_group", "op": "ne", "value": "金融"},
            {"metric": "market_cap_check", "op": "eq", "value": "ok"},
            {"metric": "stale_days", "op": "lte", "value": 365},
            {"metric": "pb_self", "op": "lt", "value": 0.5},
            {"metric": "net_cash_strict", "op": "gt", "value": 0},
            {"metric": "dividend_yield_pct", "op": "gte", "value": 4},
            {"metric": "market_cap", "op": "gte", "value": 1e9},
            {"metric": "adt20", "op": "gte", "value": 2e6},
        ],
        "sort": "pb_self",
        "descending": False,
    },
    {
        "key": "risk_watch",
        "name": "风险观察",
        "desc": (
            "主板、上市≥3年、非金融/地产开发/建筑/物业管理的其他行业，市值≥1亿、"
            "20日均成交额≥100万且市值≤2/3 NCAV，但保守折扣后 NCAV 不高于市值；"
            "只作风险观察，不进入严格池。"
        ),
        "logic": "and",
        "conditions": [
            {"metric": "sector_group", "op": "eq", "value": "其他"},
            {"metric": "board", "op": "eq", "value": "主板"},
            {"metric": "listing_years", "op": "gte", "value": 3},
            {"metric": "market_cap_check", "op": "eq", "value": "ok"},
            {"metric": "stale_days", "op": "lte", "value": 365},
            {"metric": "market_cap", "op": "gte", "value": 1e8},
            {"metric": "adt20", "op": "gte", "value": 1e6},
            {"metric": "mc_to_ncav", "op": "lte", "value": 2 / 3},
            {"metric": "adj_ncav_to_mc", "op": "lte", "value": 1},
        ],
        "sort": "mc_to_ncav",
        "descending": False,
    },
)

DEFAULT_SORTS = {"A": "total_yield_pct", "HK": "dividend_yield_pct"}


def default_conditions(market: str = "A") -> list[dict[str, Any]]:
    return HK_DEFAULT_CONDITIONS if market == "HK" else DEFAULT_CONDITIONS


def default_sort(market: str = "A") -> str:
    catalog_of(market)
    return DEFAULT_SORTS[market]


def research_presets(market: str = "A") -> list[dict[str, Any]]:
    """港股烟蒂研究口径预置（可编辑副本）；A 股暂不提供。"""
    _, by_key = catalog_of(market)
    if market != "HK":
        return []
    presets: list[dict[str, Any]] = []
    for item in HK_RESEARCH_PRESETS:
        conditions = validate_conditions(list(item["conditions"]), market)
        sort = str(item["sort"])
        if sort not in by_key:
            raise ValueError(f"预置「{item['name']}」的排序字段「{sort}」不在港股目录里")
        presets.append(
            {
                "key": item["key"],
                "name": item["name"],
                "desc": item["desc"],
                "logic": item["logic"],
                "conditions": conditions,
                "sort": sort,
                "descending": bool(item["descending"]),
            }
        )
    return presets