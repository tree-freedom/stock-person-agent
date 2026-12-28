"""结构化财报数据源：东方财富 F10（经 akshare）。

目标价要"能复算"，就得有能直接进公式的字段：每股收益、每股净资产、净负债、
资本开支、经营现金流。这些数字散在几十页年报里，而 PDF 正文又被截断，
模型多半拿不全，于是只能填 unresolved。

这里把东财的财务指标表和三大报表拉下来，归一成一组能直接复算的结构。

口径约定（都是踩过的坑）：
- 港股走东财 F10 长表（项目名称/金额），代码是 5 位补零：01113 是长实集团，
  00013 是和黄医药——填错会拿到别家公司的财报还不报错。
- A 股走东财 F10 宽表（英文字段名），代码带 SH/SZ 前缀。
- 报表币种可能是人民币/港元/美元，交易币种恒为 HKD（A 股 CNY）。
  交付给模型的金额一律换算成交易币种，模型只需按同币种算目标价。
- 东财 F10（datacenter-web）与行情（push2）是两台机器：F10 连续 20 次
  调用 3 秒跑完、不限流；行情接口才会限流。所以这个模块只碰 F10。

三类风险分别处理：
- akshare 升级会改接口名（stock_zh_a_hist -> stock_zh_a_hist_em 那种，老名字
  直接删掉）。所有调用走探测式包装，接口没了立刻抛 AkshareInterfaceMissing，
  体检页显示"接口改名"，不让它悄悄变成"目标价未定"。
- 源临时故障（限流/超时）时读磁盘上次的缓存兜底，并在数据里标明是哪天的
  缓存，不拿旧财报算出一个看起来很确定的目标价。
- 银行/保险的报表结构和一般企业不是一回事：存款是经营性负债不是债，
  "货币资金"这一栏根本不存在。银行不给净负债和 EV，改用 PB/ROE 口径。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import requests

from stock_agent.models import SecurityCandidate
from stock_agent.sources.akshare_gate import akshare_gate
from stock_agent.sources.market import board_suffix

logger = logging.getLogger(__name__)

# 财报数据一天只变一次，同一轮研究里别重复拉
CACHE_TTL_SECONDS = 6 * 3600
# 财报口径变了就加一版：旧缓存里的 USD/SGD 金额可能是重复换算的错数，读到时直接作废
CACHE_SCHEMA_VERSION = 2
# 整份财报的取数预算（秒）。akshare 没有超时，东财卡住就会把研究挂死，
# 超时后放弃这份财务数据，研报照常出。
FETCH_BUDGET_SECONDS = 150
# 源故障时的兜底缓存目录：数据落盘，源恢复后被新数据覆盖
CACHE_DIR = Path(os.getenv("FUNDAMENTALS_CACHE_DIR", "./data/fundamentals"))

_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}
_cache_lock = threading.Lock()

TRADING_CURRENCY = {"A": "CNY", "HK": "HKD"}

# 央行中间价表按"100 外币 = X 人民币"给出
_FX_COLUMNS = {"USD": "美元", "HKD": "港元", "EUR": "欧元", "JPY": "日元"}

# 东财港股表的币种字段是中文名（人民币/港元/美元），A 股是英文代码（CNY）。
# 不统一成 ISO 代码，汇率查不到，换算会整片变 null——而且不报错，最难查。
_CURRENCY_ALIASES = {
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
    "泰国铢": "THB",
    "英镑": "GBP",
    "CNY": "CNY",
    "HKD": "HKD",
    "USD": "USD",
    "EUR": "EUR",
    "JPY": "JPY",
    "SGD": "SGD",
    "MYR": "MYR",
    "CAD": "CAD",
    "MOP": "MOP",
    "AUD": "AUD",
    "THB": "THB",
    "GBP": "GBP",
}
_CURRENCY_NAMES = {
    "CNY": "人民币",
    "HKD": "港元",
    "USD": "美元",
    "EUR": "欧元",
    "JPY": "日元",
    "SGD": "新加坡元",
    "MYR": "马来西亚林吉特",
    "CAD": "加拿大元",
    "MOP": "澳门元",
    "AUD": "澳大利亚元",
    "THB": "泰铢",
    "GBP": "英镑",
}

# 东财港股报告期类型码
_HK_PERIOD_NAMES = {"001": "年报", "002": "中报", "003": "一季报", "004": "三季报"}

# 港股资产负债表：项目名称 → 字段。债务类用求和（不同公司叫法不同），
# 其余用首个命中值。
_HK_BALANCE_DEBT = {
    "short_term_debt": ("短期贷款", "贷款及垫款(流动)", "短期借贷", "银行借款(流动)"),
    "long_term_debt": ("长期贷款", "长期借贷", "银行借款(非流动)"),
    "lease_debt": ("融资租赁负债(非流动)", "融资租赁负债", "租赁负债"),
}
# 这些是银行/保险才有的科目，一般企业没有。
# 银行的第一行不是"现金及等价物"而是"库存现金及短期资金"，
# 债务也不是"贷款"而是"已发行债券"——按一般企业的口径取会把净债务算反。
_HK_BALANCE_BANK = {
    "cash_and_equivalents": (
        "库存现金及短期资金",
        "现金及银行结余",
        "现金及现金等价物",
        "现金及等价物",
    ),
    "accept_deposit": ("客户存款", "存款及同业款项"),
    "loan_advance": ("客户贷款及其他款项", "客户贷款及垫款净额"),
    "issued_bonds": ("已发行债券",),
    "interbank_deposit": ("银行同业及其他金融机构存款(负债)", "同业存款"),
}
_HK_BALANCE_PICK = {
    "cash_and_equivalents": ("现金及等价物", "现金及现金等价物", "现金及银行结余"),
    "restricted_cash": ("受限制存款及现金", "受限制银行存款"),
    "total_assets": ("总资产",),
    "total_liabilities": ("总负债",),
    "equity_parent": ("股东权益", "本公司拥有人应占权益", "母公司权益"),
    "minority_interest": ("少数股东权益", "非控股权益"),
    "inventory": ("存货",),
    "receivables": ("应收帐款", "应收账款", "应收贸易账款"),
    "goodwill": ("商誉",),
    "investment_property": ("投资物业",),
    "development_property": ("发展中及待售物业", "发展中的物业"),
    "joint_venture_equity": ("合营公司权益",),
    "associate_equity": ("联营公司权益",),
}
# 保险/非银没有"短期贷款/长期贷款"，只有笼统的"借款"
_HK_BALANCE_LOAN_FALLBACK = ("借款", "已发行债券")
_HK_CASHFLOW = {
    "operating_cash_flow": ("经营业务现金净额", "经营活动现金流量净额"),
    "capex": ("购建固定资产", "购置物业厂房及设备", "购置固定资产"),
    "investing_cash_flow": ("投资业务现金净额", "投资活动现金流量净额"),
    "financing_cash_flow": ("融资业务现金净额", "融资活动现金流量净额"),
    "dividends_paid": ("已付股息(融资)", "已付股息", "派付股息"),
    "net_cash_change": ("现金净额",),
    "ending_cash": ("期末现金",),
}
_HK_INCOME = {
    "revenue": ("营业额", "营运收入", "收入"),
    "cost_of_sales": ("销售成本",),
    "gross_profit": ("毛利",),
    "operating_profit": ("经营溢利", "营业利润"),
    "finance_cost": ("融资成本",),
    "pretax_profit": ("除税前溢利",),
    "tax": ("税项",),
    "net_profit_parent": ("股东应占溢利", "本公司拥有人应占溢利"),
    "minority_profit": ("少数股东损益", "非控股权益应占溢利"),
}

# 新浪 A 股关键指标：指标名 → 统一字段名。
# 只取"关键指标"这一层：估值锚（每股收益/每股净资产/ROE/负债率）全在里面，
# 但没有资产负债表和现金流量表，所以降级时只能走 PE / PB 路径。
_SINA_METRICS = {
    "revenue": ("营业总收入",),
    "revenue_yoy_pct": ("营业总收入增长率",),
    "net_profit_parent": ("归母净利润",),
    "net_profit_parent_yoy_pct": ("归属母公司净利润增长率",),
    "net_profit_parent_deducted": ("扣非净利润",),
    "gross_margin_pct": ("毛利率",),
    "net_margin_pct": ("销售净利率",),
    "eps": ("基本每股收益",),
    "bps": ("每股净资产",),
    "roe_pct": ("净资产收益率(ROE)",),
    "roic_pct": ("投入资本回报率",),
    "ocf_per_share": ("每股经营现金流",),
    "operating_cash_flow": ("经营现金流量净额",),
    "debt_asset_ratio_pct": ("资产负债率",),
    "current_ratio": ("流动比率",),
    "equity_parent": ("股东权益合计(净资产)",),
    "goodwill": ("商誉",),
    "equity_multiplier": ("权益乘数",),
}
_SINA_PERIOD_NAMES = {"1231": "年报", "0331": "一季报", "0630": "中报", "0930": "三季报"}

# A 股宽表字段名 → 统一字段名
_A_BALANCE = {
    "cash_and_equivalents": ("MONETARYFUNDS",),
    "total_assets": ("TOTAL_ASSETS",),
    "total_liabilities": ("TOTAL_LIABILITIES",),
    "equity_parent": ("TOTAL_PARENT_EQUITY",),
    "minority_interest": ("MINORITY_EQUITY",),
    "inventory": ("INVENTORY",),
    "receivables": ("ACCOUNTS_RECE", "NOTE_ACCOUNTS_RECE"),
    "goodwill": ("GOODWILL",),
    "fixed_asset": ("FIXED_ASSET",),
    "investment_property": ("INVEST_REALESTATE",),
    "total_current_assets": ("TOTAL_CURRENT_ASSETS",),
    "total_current_liabilities": ("TOTAL_CURRENT_LIAB",),
}
_A_BALANCE_DEBT = {
    "short_term_debt": ("SHORT_LOAN", "SHORT_BOND_PAYABLE"),
    "long_term_debt": ("LONG_LOAN", "BOND_PAYABLE"),
    "current_portion_debt": ("NONCURRENT_LIAB_1YEAR",),
    "lease_debt": ("LEASE_LIAB",),
}
# 银行专有：一般企业的"货币资金"对银行是空的，银行的钱在"现金及存放中央银行款项"
_A_BALANCE_BANK = {
    "cash_and_equivalents": ("CASH_DEPOSIT_PBC", "MONETARYFUNDS"),
    "accept_deposit": ("ACCEPT_DEPOSIT",),
    "loan_advance": ("LOAN_ADVANCE",),
    "interbank_deposit": ("DEPOSIT_INTERBANK",),
}
_A_CASHFLOW = {
    "operating_cash_flow": ("NETCASH_OPERATE",),
    "capex": ("CONSTRUCT_LONG_ASSET",),
    "investing_cash_flow": ("NETCASH_INVEST",),
    "financing_cash_flow": ("NETCASH_FINANCE",),
    "dividends_paid": ("ASSIGN_DIVIDEND_PORFIT",),
    "ending_cash": ("END_CASH_EQUIVALENTS", "END_CASH"),
}

# 银行/保险的报表结构不是一般企业那套：存款是经营性负债，不是债。
# 给它们算"净负债=有息债务-现金"会把结论算反，所以整段口径换掉。
BANK_PROFILE_NOTE = (
    "银行/保险类报表：存款与同业负债是经营性负债，不适用净负债与 EV 口径。"
    "请改用 PB、ROE、股息率、资本充足率与资产质量来判断，"
    "不要拿这里的 total_assets 减 total_liabilities 当企业净债务。"
)


# 新浪关键指标里没有银行专属科目（平安银行和伊利拿到的 80 个指标完全一样），
# 所以降级时认银行只能靠名字 + 杠杆倍数。
_BANK_NAME_HINTS = ("银行", "农商", "农信", "信用社")


def _looks_like_bank(name: str, period: dict[str, Any]) -> bool:
    """靠名字和杠杆倍数认银行：银行的权益乘数在 10 以上，一般企业 2-4。"""
    if any(hint in (name or "") for hint in _BANK_NAME_HINTS):
        return True
    ratio = period.get("debt_asset_ratio_pct")
    multiplier = period.get("equity_multiplier")
    return bool(ratio and multiplier and ratio >= 85 and multiplier >= 8)


class AkshareInterfaceMissing(RuntimeError):
    """akshare 接口不存在。

    akshare 升级会把老接口直接删掉（不是 warning），如果不区分对待，
    上层只会当成"这次没取到"，研究照常跑、目标价悄悄变回未定。
    这种故障必须原样冒出来，让人去改代码里的接口名。
    """

    def __init__(self, name: str, version: str, candidates: list[str] | None = None):
        self.name = name
        self.version = version
        hint = f"；可能是 {', '.join(candidates)}" if candidates else ""
        super().__init__(f"akshare {version} 没有 {name} 接口（akshare 接口改名了{hint}）")


def _ak():
    import akshare as ak

    return ak


def _ak_call(name: str, **kwargs):
    """按名字取 akshare 接口并调用；接口不存在就明确报改名。"""
    ak = _ak()
    fn = getattr(ak, name, None)
    if fn is None:
        raise AkshareInterfaceMissing(
            name, getattr(ak, "__version__", "?"), _rename_candidates(ak, name)
        )
    with akshare_gate():
        return fn(**kwargs)


def _rename_candidates(ak, name: str) -> list[str]:
    """接口没了，给几个可能的新名字，省得人自己翻 akshare 文档。"""
    words = [word for word in name.split("_") if len(word) > 2]
    hits = [
        attr
        for attr in dir(ak)
        if not attr.startswith("_") and attr != name and attr.startswith("stock")
        and sum(1 for word in words if word in attr) >= max(2, len(words) - 1)
    ]
    return sorted(hits)[:5]


def _text(value: Any, default: str = "") -> str:
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return default
    return str(value).strip()


def _float(value: Any) -> float | None:
    try:
        result = float(value)
        return result if result == result else None
    except (TypeError, ValueError):
        return None


def _currency(value: Any, default: str = "CNY") -> str:
    """东财的币种字段可能是中文名，统一成 ISO 代码。"""
    text = _text(value)
    if not text:
        return default
    return _CURRENCY_ALIASES.get(text, default)


def _hk_amount_currency(reporting_currency: str) -> str:
    """东财港股金额的列示币种：人民币报表保留 CNY，其他币种都已折算为港元。"""
    return "CNY" if reporting_currency == "CNY" else "HKD"


def _first(row: pd.Series, *names: str) -> Any:
    for name in names:
        if name in row and not pd.isna(row[name]):
            return row[name]
    return None


# ---------------------------------------------------------------- 汇率


def _fx_cache_path() -> Path:
    return CACHE_DIR / "fx.json"


def fx_rates() -> tuple[dict[str, float], str]:
    """返回 {币种: 1 个该币种值多少人民币} 和中间价日期。

    央行中间价是"100 外币 = X 人民币"，要除以 100 才是单位汇率。

    汇率是整份财报的前提：它挂了，所有跨币种换算都做不了，整份财报跟着废。
    所以汇率自己也要有缓存兜底——中间价一天才动一次，用昨天的完全够。
    """
    try:
        frame = _ak_call("fx_central_parity_safe")
        columns = [column for column in _FX_COLUMNS.values() if column in frame.columns]
        if columns:
            frame = frame.dropna(subset=columns)
        latest = frame.iloc[-1]
        rates = {"CNY": 1.0}
        for code, column in _FX_COLUMNS.items():
            value = _float(latest.get(column))
            if value:
                rates[code] = value / 100.0
        date = _text(latest.get("日期"))
    except Exception as exc:  # noqa: BLE001 - 汇率取不到就用缓存里的中间价
        cached = _read_fx_cache()
        if cached is None:
            raise
        logger.warning("汇率中间价取不到（%s），用 %s 的缓存汇率", exc, cached[1])
        return cached
    _write_fx_cache(rates, date)
    return rates, date


# 汇率中间价最多可信几天：中间价一天只动一次，
# 超过一周说明源或缓存都该看一眼了
FX_STALE_DAYS = 7


def _fx_stale_note(stamp_text: str) -> str:
    """中间价日期太旧就说一句，别拿一个月前的汇率算目标价还不吭声。"""
    try:
        stamp = datetime.strptime(stamp_text, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return ""
    days = (date.today() - stamp).days
    if days <= FX_STALE_DAYS:
        return ""
    return f"汇率中间价是 {stamp_text} 的，已经 {days} 天没更新，请核对后再用。"


def _load_fx() -> dict[str, Any]:
    """拿汇率中间价；拿不到就记下原因，不在这里抛。

    汇率只有一件事必需：报表币种和交易币种不一样时要换算。
    A 股人民币报表、港股港元报表本来就不需要汇率，为它把整份财报拖垮
    不划算。所以这里只把失败原因记下来，由调用方看"这次到底要不要换算"
    再决定放不放行。
    """
    try:
        rates, stamp = fx_rates()
    except Exception as exc:  # noqa: BLE001 - 汇率是可选增强，不该拖垮财报
        logger.warning("汇率中间价取不到：%s", exc)
        return {
            "rates": {},
            "date": "",
            "error": f"{type(exc).__name__}: {exc}",
            "stale_note": "",
        }
    return {
        "rates": rates,
        "date": stamp,
        "error": "",
        "stale_note": _fx_stale_note(stamp),
    }


def _write_fx_cache(rates: dict[str, float], date: str) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _fx_cache_path().write_text(
            json.dumps({"rates": rates, "date": date}, ensure_ascii=False), encoding="utf-8"
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("汇率缓存写入失败：%s", exc)


def _read_fx_cache() -> tuple[dict[str, float], str] | None:
    path = _fx_cache_path()
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        rates = payload.get("rates")
        if isinstance(rates, dict) and rates:
            return {str(k): float(v) for k, v in rates.items()}, str(payload.get("date") or "")
    except Exception as exc:  # noqa: BLE001
        logger.warning("汇率缓存读取失败：%s", exc)
    return None


def _convert(
    value: float | None, from_currency: str, to_currency: str, rates: dict[str, float]
) -> float | None:
    if value is None:
        return None
    if from_currency == to_currency:
        return value
    rate_from = rates.get(from_currency)
    rate_to = rates.get(to_currency)
    if not rate_from or not rate_to:
        return None
    return value * rate_from / rate_to


# ---------------------------------------------------------------- 取数


def _hk_statement(code: str, indicator: str, period: str = "报告期") -> pd.DataFrame:
    frame = _ak_call(
        "stock_financial_hk_report_em", symbol=code, indicator=indicator, period=period
    )
    if frame is None or frame.empty:
        return pd.DataFrame()
    frame = frame.copy()
    frame["报告期"] = pd.to_datetime(frame["报告期"], errors="coerce")
    return frame.dropna(subset=["报告期"]).sort_values("报告期")


def _latest_statement_row(frame: pd.DataFrame) -> pd.Series | None:
    if frame.empty:
        return None
    latest_date = frame["报告期"].max()
    rows = frame[frame["报告期"] == latest_date]
    return rows.iloc[0] if not rows.empty else None


def _hk_pick(frame: pd.DataFrame, mapping: dict[str, tuple[str, ...]]) -> dict[str, float]:
    """港股长表取值：同一字段多个候选名，取首个命中的。

    营业额和营运收入在东财长表里指向同一个数，不能相加，所以这里不做求和。
    """
    result: dict[str, float] = {}
    if frame.empty:
        return result
    names = frame["项目名称"].astype(str).tolist()
    amounts = frame["金额"].tolist()
    for field, candidates in mapping.items():
        for index, name in enumerate(names):
            if name in candidates:
                value = _float(amounts[index])
                if value is not None:
                    result[field] = value
                    break
    return result


def _hk_sum(frame: pd.DataFrame, mapping: dict[str, tuple[str, ...]]) -> dict[str, float]:
    """港股长表求和：债务类科目不同公司叫法不同，同一公司可能同时有两条。"""
    result: dict[str, float] = {}
    if frame.empty:
        return result
    names = frame["项目名称"].astype(str).tolist()
    amounts = frame["金额"].tolist()
    for field, candidates in mapping.items():
        total = 0.0
        found = False
        for index, name in enumerate(names):
            if name in candidates:
                value = _float(amounts[index])
                if value is not None:
                    total += value
                    found = True
        if found:
            result[field] = total
    return result


def _a_pick(frame: pd.DataFrame, mapping: dict[str, tuple[str, ...]]) -> dict[str, float]:
    result: dict[str, float] = {}
    if frame.empty:
        return result
    row = frame.iloc[0]
    for field, candidates in mapping.items():
        value = _float(_first(row, *candidates))
        if value is not None:
            result[field] = value
    return result


def _a_sum(frame: pd.DataFrame, mapping: dict[str, tuple[str, ...]]) -> dict[str, float]:
    result: dict[str, float] = {}
    if frame.empty:
        return result
    row = frame.iloc[0]
    for field, candidates in mapping.items():
        total = 0.0
        found = False
        for name in candidates:
            value = _float(row.get(name))
            if value is not None:
                total += value
                found = True
        if found:
            result[field] = total
    return result


def _a_report_frame(frame: pd.DataFrame) -> pd.DataFrame:
    if frame is None or frame.empty:
        return pd.DataFrame()
    frame = frame.copy()
    frame["REPORT_DATE"] = pd.to_datetime(frame["REPORT_DATE"], errors="coerce")
    return frame.dropna(subset=["REPORT_DATE"]).sort_values("REPORT_DATE")


def _hk_indicator_item(row: Any, currency: str = "") -> dict[str, Any] | None:
    """港股主要指标单行 → 统一结构（F10 直连全量与 akshare 兜底共用同一套字段）。"""
    date = pd.to_datetime(row.get("REPORT_DATE"), errors="coerce")
    if pd.isna(date):
        return None
    return {
        "report_date": date.strftime("%Y-%m-%d"),
        "period": _HK_PERIOD_NAMES.get(_text(row.get("DATE_TYPE_CODE")), "报告期"),
        "currency": currency or _currency(row.get("CURRENCY")),
        "revenue": _float(row.get("OPERATE_INCOME")),
        "revenue_yoy_pct": _float(row.get("OPERATE_INCOME_YOY")),
        "gross_profit": _float(row.get("GROSS_PROFIT")),
        "gross_margin_pct": _float(row.get("GROSS_PROFIT_RATIO")),
        "net_profit_parent": _float(row.get("HOLDER_PROFIT")),
        "net_profit_parent_yoy_pct": _float(row.get("HOLDER_PROFIT_YOY")),
        "net_margin_pct": _float(row.get("NET_PROFIT_RATIO")),
        "eps": _float(row.get("BASIC_EPS")),
        "eps_ttm": _float(row.get("EPS_TTM")),
        "bps": _float(row.get("BPS")),
        "roe_pct": _float(row.get("ROE_AVG")),
        "roic_pct": _float(row.get("ROIC_YEARLY")),
        "ocf_per_share": _float(row.get("PER_NETCASH_OPERATE")),
        "debt_asset_ratio_pct": _float(row.get("DEBT_ASSET_RATIO")),
        "current_ratio": _float(row.get("CURRENT_RATIO")),
        "tax_rate_pct": _float(row.get("TAX_EBT")),
    }


def _hk_period_rows(code: str) -> list[dict[str, Any]]:
    """港股：年度表 + 报告期表合并成按报告期倒序的指标列表（akshare 封装写死 9 期，只作兜底）。"""
    rows: dict[str, dict[str, Any]] = {}
    for indicator in ("年度", "报告期"):
        try:
            frame = _ak_call(
                "stock_financial_hk_analysis_indicator_em", symbol=code, indicator=indicator
            )
        except AkshareInterfaceMissing:
            raise
        except Exception as exc:  # noqa: BLE001 - 单个表取不到不影响其它表
            logger.warning("港股指标表 %s 取不到：%s", indicator, exc)
            continue
        if frame is None or frame.empty:
            continue
        for _, row in frame.iterrows():
            item = _hk_indicator_item(row)
            if item is not None:
                rows[item["report_date"]] = item
    return sorted(rows.values(), key=lambda item: item["report_date"], reverse=True)


# 东财 F10（datacenter-web）直连：akshare 的港股主要指标封装里写死 pageSize=9，
# 只有绕开它按同一个 F10 接口翻页取，才能拿到全部年度 / 报告期（腾讯 2001 起 25 年）。
EM_F10_URL = "https://datacenter.eastmoney.com/securities/api/data/v1/get"
EM_F10_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer": "https://emweb.securities.eastmoney.com/",
}
EM_F10_TIMEOUT_SECONDS = 15
EM_F10_PAGE_SIZE = "200"
EM_F10_MAX_PAGES = 10


def _em_f10_json(params: dict[str, Any]) -> dict[str, Any]:
    """向东财 F10 datacenter 发一次只读请求（测试里可替换）。"""
    response = requests.get(
        EM_F10_URL, params=params, headers=EM_F10_HEADERS, timeout=EM_F10_TIMEOUT_SECONDS
    )
    response.raise_for_status()
    payload = response.json()
    return payload if isinstance(payload, dict) else {}


def _hk_currency_map(code: str) -> dict[str, str]:
    """港股报告期 → 报表币种。东财指标行的 CURRENCY 字段不可靠，
    要按「报告列表」逐期映射（跟 akshare 的 _get_hk_financial_currency_map 同口径）。"""
    params = {
        "reportName": "RPT_CUSTOM_HKSK_APPFN_CASHFLOW_SUMMARY",
        "columns": "SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,START_DATE,REPORT_DATE,"
        "FISCAL_YEAR,CURRENCY,ACCOUNT_STANDARD,REPORT_TYPE",
        "quoteColumns": "",
        "filter": f'(SECUCODE="{code}.HK")',
        "source": "F10",
        "client": "PC",
        "pageNumber": "1",
        "pageSize": EM_F10_PAGE_SIZE,
    }
    try:
        payload = _em_f10_json(params)
    except Exception as exc:  # noqa: BLE001 - 币种映射拿不到就用行内 CURRENCY 兜底
        logger.warning("%s 港股报表币种列表取不到：%s", code, exc)
        return {}
    result = payload.get("result")
    data = result.get("data") if isinstance(result, dict) else None
    first = data[0] if isinstance(data, list) and data else None
    report_list = first.get("REPORT_LIST") if isinstance(first, dict) else None
    mapping: dict[str, str] = {}
    for item in report_list or []:
        if not isinstance(item, dict):
            continue
        day = _text(item.get("REPORT_DATE"))[:10]
        currency = _currency(item.get("CURRENCY"), "")
        if day and currency:
            mapping[day] = currency
    return mapping


def _hk_indicator_rows_all(code: str) -> tuple[list[dict[str, Any]], str]:
    """港股主要指标全历史（直连东财 F10 翻页取全）。

    直连失败、或报表币种列表为空（指标行内 CURRENCY 不可靠）都退回 akshare 近 9 期并给 warning。
    """
    try:
        currencies = _hk_currency_map(code)
        if not currencies:
            raise RuntimeError("港股报表币种列表为空")
        rows: dict[str, dict[str, Any]] = {}
        page = 1
        while page <= EM_F10_MAX_PAGES:
            params = {
                "reportName": "RPT_HKF10_FN_MAININDICATOR",
                "columns": "HKF10_FN_MAININDICATOR",
                "quoteColumns": "",
                "pageNumber": str(page),
                "pageSize": EM_F10_PAGE_SIZE,
                "sortTypes": "-1",
                "sortColumns": "STD_REPORT_DATE",
                "source": "F10",
                "client": "PC",
                "filter": f'(SECUCODE="{code}.HK")',
            }
            payload = _em_f10_json(params)
            result = payload.get("result")
            chunk = result.get("data") if isinstance(result, dict) else None
            if not isinstance(chunk, list) or not chunk:
                break
            for raw in chunk:
                if not isinstance(raw, dict):
                    continue
                day = _text(raw.get("REPORT_DATE"))[:10]
                currency = currencies.get(day, "")
                if not currency:
                    # 最新期常不在报表列表里：回退到该日期之前最近一期的原始币种
                    earlier = [known for known in currencies if known < day]
                    if earlier:
                        currency = currencies[max(earlier)]
                item = _hk_indicator_item(raw, currency)
                if item is not None:
                    rows[item["report_date"]] = item
            total_raw = result.get("count") if isinstance(result, dict) else None
            try:
                total = int(total_raw)
            except (TypeError, ValueError):
                total = 0
            if total <= 0 or len(rows) >= total:
                break
            page += 1
        if rows:
            return sorted(rows.values(), key=lambda item: item["report_date"], reverse=True), ""
        logger.warning("%s 港股指标全量返回为空，退回 akshare（近 9 期）", code)
    except Exception as exc:  # noqa: BLE001 - 直连失败退 akshare，不拖垮页面
        logger.warning("%s 港股指标全量取不到：%s", code, exc)
    fallback = _hk_period_rows(code)
    warning = "港股主要指标全历史取不到，仅显示近 9 期" if fallback else ""
    return fallback, warning


def _a_period_rows(symbol: str) -> list[dict[str, Any]]:
    """A 股：按报告期指标表。"""
    frame = _ak_call("stock_financial_analysis_indicator_em", symbol=symbol, indicator="按报告期")
    if frame is None or frame.empty:
        return []
    rows: list[dict[str, Any]] = []
    for _, row in frame.iterrows():
        date = pd.to_datetime(row.get("REPORT_DATE"), errors="coerce")
        if pd.isna(date):
            continue
        rows.append(
            {
                "report_date": date.strftime("%Y-%m-%d"),
                "period": _text(row.get("REPORT_DATE_NAME"), "报告期"),
                "currency": _currency(row.get("CURRENCY")),
                "revenue": _float(row.get("TOTALOPERATEREVE")),
                "revenue_yoy_pct": _float(row.get("TOTALOPERATEREVETZ")),
                "net_profit_parent": _float(row.get("PARENTNETPROFIT")),
                "net_profit_parent_yoy_pct": _float(row.get("PARENTNETPROFITTZ")),
                "net_profit_parent_deducted": _float(row.get("KCFJCXSYJLR")),
                "net_margin_pct": _float(row.get("XSJLL")),
                "gross_margin_pct": _float(row.get("XSMLL")),
                "eps": _float(row.get("EPSJB")),
                "bps": _float(row.get("BPS")),
                "roe_pct": _float(row.get("ROEJQ")),
                "roic_pct": _float(row.get("ROIC")),
                "ocf_per_share": _float(row.get("MGJYXJJE")),
                "debt_asset_ratio_pct": _float(row.get("ZCFZL")),
                "current_ratio": _float(row.get("LD")),
                "interest_debt_ratio_pct": _float(row.get("INTEREST_DEBT_RATIO")),
            }
        )
    rows.sort(key=lambda item: item["report_date"], reverse=True)
    return rows


def _derive_shares(period: dict[str, Any]) -> float | None:
    """用「归母净利 ÷ 每股收益」倒推股本。

    资产负债表里的"股本"是面值口径（港股常常是美元面值），
    跟股数不是一个东西，拿它算每股指标必然错位。
    """
    profit = period.get("net_profit_parent")
    eps = period.get("eps")
    if not profit or not eps:
        return None
    return profit / eps


def _to_trading_period(
    period: dict[str, Any],
    trading_currency: str,
    rates: dict[str, float],
    *,
    hk_amounts: bool = False,
) -> dict[str, Any]:
    """把一个报告期的金额换算成交易币种。"""
    reporting_currency = period.get("currency") or "CNY"
    source = _hk_amount_currency(reporting_currency) if hk_amounts else reporting_currency
    converted = dict(period)
    for key in ("revenue", "gross_profit", "net_profit_parent", "net_profit_parent_deducted"):
        converted[key] = _convert(period.get(key), source, trading_currency, rates)
    # 每股收益按币种整体换算：股价在交易币种，EPS 必须在同一币种才能乘 PE
    converted["eps"] = _convert(period.get("eps"), source, trading_currency, rates)
    converted["eps_ttm"] = _convert(period.get("eps_ttm"), source, trading_currency, rates)
    converted["bps"] = _convert(period.get("bps"), source, trading_currency, rates)
    converted["ocf_per_share"] = _convert(
        period.get("ocf_per_share"), source, trading_currency, rates
    )
    converted["reporting_currency"] = reporting_currency
    converted["currency"] = trading_currency
    converted["implied_shares"] = _derive_shares(period)
    return converted


def _to_trading_money(
    block: dict[str, Any],
    reporting_currency: str,
    trading_currency: str,
    rates: dict[str, float],
    *,
    hk_amounts: bool = False,
) -> dict[str, Any]:
    source = _hk_amount_currency(reporting_currency) if hk_amounts else reporting_currency
    converted = dict(block)
    for key in list(block):
        if key in ("report_date", "currency", "reporting_currency", "net_debt_to_equity_pct"):
            continue
        converted[key] = _convert(block[key], source, trading_currency, rates)
    converted["reporting_currency"] = reporting_currency
    converted["currency"] = trading_currency
    return converted


def _hk_financials(code: str, trading_currency: str, rates: dict[str, float]) -> dict[str, Any]:
    periods = _hk_period_rows(code)
    if not periods:
        raise RuntimeError("东财港股指标表为空")
    reporting_currency = periods[0].get("currency") or "CNY"

    balance: dict[str, Any] = {}
    cash_flow: dict[str, Any] = {}
    income: dict[str, Any] = {}
    warnings: list[str] = []
    balance_names: list[str] = []
    latest_frame = pd.DataFrame()
    balance_frame = pd.DataFrame()
    for indicator, mapping, picker in (
        ("资产负债表", _HK_BALANCE_PICK, _hk_pick),
        ("资产负债表", _HK_BALANCE_DEBT, _hk_sum),
        ("现金流量表", _HK_CASHFLOW, _hk_pick),
        ("利润表", _HK_INCOME, _hk_pick),
    ):
        try:
            frame = _hk_statement(code, indicator)
        except AkshareInterfaceMissing:
            raise
        except Exception as exc:  # noqa: BLE001 - 单张表取不到就少一块
            warnings.append(f"{indicator}取不到：{exc}")
            continue
        row = _latest_statement_row(frame)
        if row is None:
            warnings.append(f"{indicator}没有可用报告期")
            continue
        latest_frame = frame[frame["报告期"] == row["报告期"]]
        values = picker(latest_frame, mapping)
        if indicator == "资产负债表":
            balance_frame = latest_frame
        if indicator == "资产负债表":
            balance.update(values)
            balance["report_date"] = pd.Timestamp(row["报告期"]).strftime("%Y-%m-%d")
            balance_names = latest_frame["项目名称"].astype(str).tolist()
        elif indicator == "现金流量表":
            cash_flow.update(values)
            cash_flow["report_date"] = pd.Timestamp(row["报告期"]).strftime("%Y-%m-%d")
        else:
            income.update(values)
            income["report_date"] = pd.Timestamp(row["报告期"]).strftime("%Y-%m-%d")

    # 银行：第一行不是"现金及等价物"而是"库存现金及短期资金"，
    # 债务也不是"贷款"而是"已发行债券"。按一般企业的口径取会把净债务算反。
    bank_like = "客户存款" in balance_names
    if bank_like:
        balance.update(_hk_pick(balance_frame, _HK_BALANCE_BANK))
        warnings.append(BANK_PROFILE_NOTE)
    else:
        debt = (balance.get("short_term_debt") or 0) + (balance.get("long_term_debt") or 0)
        lease = balance.get("lease_debt") or 0
        if not debt and not balance_frame.empty:
            # 保险/非银没有"短期贷款/长期贷款"，只有笼统的"借款"或"已发行债券"
            fallback = _hk_pick(balance_frame, {"_loan": _HK_BALANCE_LOAN_FALLBACK})
            debt = sum(fallback.values())
        cash = balance.get("cash_and_equivalents") or 0
        balance["total_debt"] = debt + lease
        balance["net_debt"] = balance["total_debt"] - cash
        equity = balance.get("equity_parent")
        balance["net_debt_to_equity_pct"] = (
            round(balance["net_debt"] / equity * 100, 2) if equity else None
        )

    capex = cash_flow.get("capex")
    if capex is not None:
        cash_flow["capex"] = abs(capex)
    ocf = cash_flow.get("operating_cash_flow")
    if ocf is not None and cash_flow.get("capex") is not None:
        cash_flow["free_cash_flow"] = ocf - cash_flow["capex"]

    converted_periods = [
        _to_trading_period(item, trading_currency, rates, hk_amounts=True) for item in periods
    ]
    annual = [item for item in converted_periods if item["period"] == "年报"][:6]
    latest = converted_periods[0] if converted_periods else None
    return {
        "annual": annual,
        "latest_period": latest,
        "balance_sheet": _to_trading_money(
            balance, reporting_currency, trading_currency, rates, hk_amounts=True
        ),
        "cash_flow": _to_trading_money(
            cash_flow, reporting_currency, trading_currency, rates, hk_amounts=True
        ),
        "income_latest": _to_trading_money(
            income, reporting_currency, trading_currency, rates, hk_amounts=True
        ),
        "profile": "bank_like" if bank_like else "corporate",
        "warnings": warnings,
    }


def _a_financials(code: str, trading_currency: str, rates: dict[str, float]) -> dict[str, Any]:
    suffix = board_suffix(code)
    if not suffix:
        raise ValueError(f"{code} 不像 A 股代码")
    symbol = f"{suffix}{code}"
    periods = _a_period_rows(f"{code}.{suffix}")
    if not periods:
        raise RuntimeError("东财 A 股指标表为空")
    reporting_currency = periods[0].get("currency") or "CNY"

    balance: dict[str, Any] = {}
    cash_flow: dict[str, Any] = {}
    warnings: list[str] = []
    balance_row: pd.Series | None = None
    for statement, mapping, picker in (
        ("balance", _A_BALANCE, _a_pick),
        ("balance", _A_BALANCE_DEBT, _a_sum),
        ("cash", _A_CASHFLOW, _a_pick),
    ):
        try:
            if statement == "balance":
                frame = _a_report_frame(
                    _ak_call("stock_balance_sheet_by_report_em", symbol=symbol)
                )
            else:
                frame = _a_report_frame(
                    _ak_call("stock_cash_flow_sheet_by_report_em", symbol=symbol)
                )
        except AkshareInterfaceMissing:
            raise
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"{statement}表取不到：{exc}")
            continue
        if frame.empty:
            warnings.append(f"{statement}表没有可用报告期")
            continue
        latest = frame.iloc[-1]
        values = picker(frame.iloc[[len(frame) - 1]], mapping)
        if statement == "balance":
            balance.update(values)
            balance["report_date"] = pd.Timestamp(latest["REPORT_DATE"]).strftime("%Y-%m-%d")
            balance_row = latest
        else:
            cash_flow.update(values)
            cash_flow["report_date"] = pd.Timestamp(latest["REPORT_DATE"]).strftime("%Y-%m-%d")

    # 银行：一般企业那套"货币资金/短期借款"根本不存在，
    # 硬套会把存款当债、把现金当零，净负债直接算反。
    bank_like = balance_row is not None and _float(balance_row.get("ACCEPT_DEPOSIT")) is not None
    if bank_like:
        bank_values = _a_pick(
            pd.DataFrame([balance_row]) if balance_row is not None else pd.DataFrame(),
            _A_BALANCE_BANK,
        )
        balance.update(bank_values)
        warnings.append(BANK_PROFILE_NOTE)
    else:
        debt = (
            (balance.get("short_term_debt") or 0)
            + (balance.get("long_term_debt") or 0)
            + (balance.get("current_portion_debt") or 0)
        )
        lease = balance.get("lease_debt") or 0
        cash = balance.get("cash_and_equivalents") or 0
        balance["total_debt"] = debt + lease
        balance["net_debt"] = balance["total_debt"] - cash
        equity = balance.get("equity_parent")
        balance["net_debt_to_equity_pct"] = (
            round(balance["net_debt"] / equity * 100, 2) if equity else None
        )

    capex = cash_flow.get("capex")
    if capex is not None:
        cash_flow["capex"] = abs(capex)
    ocf = cash_flow.get("operating_cash_flow")
    if ocf is not None and cash_flow.get("capex") is not None:
        cash_flow["free_cash_flow"] = ocf - cash_flow["capex"]

    converted_periods = [_to_trading_period(item, trading_currency, rates) for item in periods]
    annual = [item for item in converted_periods if "年报" in item["period"]][:6]
    latest = converted_periods[0] if converted_periods else None
    return {
        "annual": annual,
        "latest_period": latest,
        "balance_sheet": _to_trading_money(balance, reporting_currency, trading_currency, rates),
        "cash_flow": _to_trading_money(cash_flow, reporting_currency, trading_currency, rates),
        "income_latest": {},
        "profile": "bank_like" if bank_like else "corporate",
        "warnings": warnings,
    }


def _sina_financials(
    code: str, trading_currency: str, rates: dict[str, float], name: str = ""
) -> dict[str, Any]:
    """新浪 A 股关键指标：东财取不到时的备源。

    只有关键指标这一层，没有三表——所以降级后模型只能走 PE / PB 路径，
    不能估净负债或自由现金流。这一点必须写进 warnings，不能让模型以为
    "没有净负债=净负债是零"。
    """
    frame = _ak_call("stock_financial_abstract", symbol=code)
    if frame is None or frame.empty:
        raise ValueError("新浪 A 股关键指标表为空")
    # 同一个指标在"常用指标/每股指标/盈利能力"等分组里会重复出现，
    # 不去重的话 set_index 之后取值会拿到一个 Series，后面全崩。
    frame = frame.drop_duplicates(subset=["指标"], keep="first").set_index("指标")
    period_cols = sorted(
        [str(col) for col in frame.columns if str(col).isdigit() and len(str(col)) == 8],
        reverse=True,
    )
    if not period_cols:
        raise ValueError("新浪关键指标表里没有报告期列")

    def read(metric_names: tuple[str, ...], column: str) -> float | None:
        for metric in metric_names:
            if metric in frame.index:
                value = _float(frame.loc[metric, column])
                if value is not None:
                    return value
        return None

    def build(column: str) -> dict[str, Any]:
        suffix = column[4:]
        period = {
            "report_date": f"{column[:4]}-{column[4:6]}-{column[6:]}",
            "period": _SINA_PERIOD_NAMES.get(suffix, "报告期"),
            "currency": "CNY",
        }
        for field, metric_names in _SINA_METRICS.items():
            period[field] = read(metric_names, column)
        return period

    periods = [build(column) for column in period_cols]
    annual = [item for item in periods if item["period"] == "年报"][:6]
    latest = periods[0]
    warnings = [
        "本次财务数据来自新浪关键指标，没有资产负债表和现金流量表："
        "只能走 PE / PB 路径，不要估算净负债、EV 或自由现金流。"
    ]
    bank_like = _looks_like_bank(name, latest)
    if bank_like:
        warnings.append(BANK_PROFILE_NOTE)
    return {
        "source": "新浪财经 关键指标（akshare）",
        "annual": [_to_trading_period(item, trading_currency, rates) for item in annual],
        "latest_period": _to_trading_period(latest, trading_currency, rates),
        "balance_sheet": {},
        "cash_flow": {},
        "income_latest": {},
        "profile": "bank_like" if bank_like else "corporate",
        "warnings": warnings,
    }


# ---------------------------------------------------------------- 财务摘要（全量三表）

# 新浪三大报表的元信息列，不是科目
_SINA_META_COLUMNS = frozenset(
    ("报告日", "数据源", "是否审计", "公告日期", "币种", "类型", "更新日期")
)
# 新浪宽表里有些列整列为空，它们其实是分节标题（流动资产 / 流动负债 / 三大活动现金流）
_SINA_SECTIONS = {
    "income": frozenset(),
    "balance": frozenset(
        ("资产", "流动资产", "非流动资产", "流动负债", "非流动负债", "负债", "所有者权益")
    ),
    "cash": frozenset(
        ("经营活动产生的现金流量", "投资活动产生的现金流量", "筹资活动产生的现金流量")
    ),
}
_SINA_STATEMENTS = (
    ("income", "利润表"),
    ("balance", "资产负债表"),
    ("cash", "现金流量表"),
)
_HK_STATEMENTS = (
    ("income", "利润表"),
    ("balance", "资产负债表"),
    ("cash", "现金流量表"),
)

# 主要指标分组（同花顺 F10 口径）：值一律取源字段，同比也用源字段，不自己差分
_A_INDICATOR_GROUPS = (
    (
        "成长能力",
        (
            ("revenue", "营业总收入", "money", "revenue_yoy_pct"),
            ("net_profit_parent", "归母净利润", "money", "net_profit_parent_yoy_pct"),
            (
                "net_profit_parent_deducted",
                "扣非净利润",
                "money",
                "net_profit_parent_deducted_yoy_pct",
            ),
        ),
    ),
    (
        "每股指标",
        (
            ("eps", "每股收益", "num2", None),
            ("bps", "每股净资产", "num2", None),
            ("per_share_capital_reserve", "每股资本公积金", "num2", None),
            ("per_share_undistributed_profit", "每股未分配利润", "num2", None),
            ("ocf_per_share", "每股经营现金流", "num2", None),
        ),
    ),
    (
        "盈利能力",
        (
            ("gross_margin_pct", "销售毛利率", "pct", None),
            ("net_margin_pct", "销售净利率", "pct", None),
            ("roe_pct", "ROE(加权)", "pct", None),
            ("roe_diluted_pct", "ROE(摊薄)", "pct", None),
            ("roic_pct", "ROIC", "pct", None),
        ),
    ),
    (
        "运营能力",
        (
            ("operating_cycle_days", "营业周期(天)", "num1", None),
            ("inventory_turnover_days", "存货周转天数(天)", "num1", None),
            ("inventory_turnover", "存货周转率(次)", "num2", None),
            ("receivable_turnover_days", "应收账款周转天数(天)", "num1", None),
        ),
    ),
    (
        "偿债能力",
        (
            ("current_ratio", "流动比率", "num2", None),
            ("quick_ratio", "速动比率", "num2", None),
            ("guard_speed_ratio", "保守速动比率", "num2", None),
            ("equity_ratio", "产权比率", "num2", None),
            ("debt_asset_ratio_pct", "资产负债率", "pct", None),
        ),
    ),
)
# 港股源字段少：没有扣非、每股公积金 / 未分配利润、周转天数，多一个毛利
_HK_INDICATOR_GROUPS = (
    (
        "成长能力",
        (
            ("revenue", "营业总收入", "money", "revenue_yoy_pct"),
            ("net_profit_parent", "归母净利润", "money", "net_profit_parent_yoy_pct"),
            ("gross_profit", "毛利", "money", None),
        ),
    ),
    (
        "每股指标",
        (
            ("eps", "每股收益", "num2", None),
            ("bps", "每股净资产", "num2", None),
            ("ocf_per_share", "每股经营现金流", "num2", None),
        ),
    ),
    (
        "盈利能力",
        (
            ("gross_margin_pct", "销售毛利率", "pct", None),
            ("net_margin_pct", "销售净利率", "pct", None),
            ("roe_pct", "ROE", "pct", None),
            ("roic_pct", "ROIC", "pct", None),
        ),
    ),
    (
        "偿债能力",
        (
            ("current_ratio", "流动比率", "num2", None),
            ("debt_asset_ratio_pct", "资产负债率", "pct", None),
        ),
    ),
)


def _r2(value: float | None) -> float | None:
    return None if value is None else round(value, 2)


def _a_indicator_rows(symbol: str) -> list[dict[str, Any]]:
    """A 股主要指标全量行（按报告期，新 → 旧）；比 _a_period_rows 多取同花顺那几组指标。"""
    frame = _ak_call("stock_financial_analysis_indicator_em", symbol=symbol, indicator="按报告期")
    if frame is None or frame.empty:
        return []
    rows: list[dict[str, Any]] = []
    for _, row in frame.iterrows():
        date = pd.to_datetime(row.get("REPORT_DATE"), errors="coerce")
        if pd.isna(date):
            continue
        rows.append(
            {
                "report_date": date.strftime("%Y-%m-%d"),
                "period": _text(row.get("REPORT_DATE_NAME"), "报告期"),
                "currency": _currency(row.get("CURRENCY")),
                "revenue": _float(row.get("TOTALOPERATEREVE")),
                "revenue_yoy_pct": _float(row.get("TOTALOPERATEREVETZ")),
                "net_profit_parent": _float(row.get("PARENTNETPROFIT")),
                "net_profit_parent_yoy_pct": _float(row.get("PARENTNETPROFITTZ")),
                "net_profit_parent_deducted": _float(row.get("KCFJCXSYJLR")),
                "net_profit_parent_deducted_yoy_pct": _float(row.get("KCFJCXSYJLRTZ")),
                "gross_margin_pct": _float(row.get("XSMLL")),
                "net_margin_pct": _float(row.get("XSJLL")),
                "eps": _float(row.get("EPSJB")),
                "bps": _float(row.get("BPS")),
                "per_share_capital_reserve": _float(row.get("MGZBGJ")),
                "per_share_undistributed_profit": _float(row.get("MGWFPLR")),
                "ocf_per_share": _float(row.get("MGJYXJJE")),
                "roe_pct": _float(row.get("ROEJQ")),
                "roe_diluted_pct": _float(row.get("ROEKCJQ")),
                "roic_pct": _float(row.get("ROIC")),
                "operating_cycle_days": _float(row.get("OPERATE_CYCLE")),
                "inventory_turnover_days": _float(row.get("CHZZTS")),
                "inventory_turnover": _float(row.get("CHZZL")),
                "receivable_turnover_days": _float(row.get("YSZKZZTS")),
                "current_ratio": _float(row.get("LD")),
                "quick_ratio": _float(row.get("SD")),
                "guard_speed_ratio": _float(row.get("GUARD_SPEED_RATIO")),
                "equity_ratio": _float(row.get("CQBL")),
                "debt_asset_ratio_pct": _float(row.get("ZCFZL")),
            }
        )
    rows.sort(key=lambda item: item["report_date"], reverse=True)
    return rows


def _indicator_groups(
    rows: list[dict[str, Any]],
    specs: tuple[tuple[str, tuple[tuple[str, str, str, str | None], ...]], ...],
) -> list[dict[str, Any]]:
    """把指标行转成按组排好的表：每行带 kind 与逐期 values（顺序同 rows），可选逐期同比。"""
    groups: list[dict[str, Any]] = []
    for title, defs in specs:
        items: list[dict[str, Any]] = []
        for key, label, kind, yoy_key in defs:
            values = [_r2(row.get(key)) for row in rows]
            if all(value is None for value in values):
                continue
            item: dict[str, Any] = {"key": key, "label": label, "kind": kind, "values": values}
            if yoy_key:
                item["yoy"] = [_r2(row.get(yoy_key)) for row in rows]
            items.append(item)
        if items:
            groups.append({"title": title, "rows": items})
    return groups


def _sina_statement_frames(
    code: str, suffix: str
) -> tuple[dict[str, pd.DataFrame | None], list[str]]:
    """新浪三大报表宽表（中文科目）；三张并发，单张失败只少一张。"""
    symbol = f"{suffix.lower()}{code}"

    def fetch(job: tuple[str, str]) -> tuple[str, pd.DataFrame | None, str]:
        key, indicator = job
        try:
            frame = _ak_call("stock_financial_report_sina", symbol=symbol, indicator=indicator)
        except AkshareInterfaceMissing:
            raise
        except Exception as exc:  # noqa: BLE001 - 单张表取不到就少一块
            return key, None, f"{indicator}取不到：{exc}"
        if frame is None or getattr(frame, "empty", True):
            return key, None, f"{indicator}为空"
        return key, frame, ""

    frames: dict[str, pd.DataFrame | None] = {}
    warnings: list[str] = []
    with ThreadPoolExecutor(max_workers=len(_SINA_STATEMENTS)) as pool:
        for key, frame, warning in pool.map(fetch, list(_SINA_STATEMENTS)):
            frames[key] = frame
            if warning:
                warnings.append(warning)
    return frames, warnings


def _drop_empty_sections(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """分节标题后面没有跟着任何科目就丢掉（例如「所有者权益」后面全是空列）。"""
    cleaned: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        if row.get("section"):
            following = rows[index + 1 :]
            if not following or following[0].get("section"):
                continue
        cleaned.append(row)
    return cleaned


def _sina_statement_rows(
    frame: pd.DataFrame | None, dates: list[str], sections: frozenset[str]
) -> list[dict[str, Any]]:
    """新浪宽表 → 表格行（行 = 中文科目，列 = dates 顺序，最新在前）。"""
    if frame is None or getattr(frame, "empty", True) or "报告日" not in frame.columns:
        return []
    marks = frame["报告日"].astype(str).str.replace("-", "", regex=False)
    # 按报告日建一次索引再对齐到 dates：全历史（100+ 期）时逐格 loc 查表会慢到 10 秒
    indexed = frame.set_index(marks)
    indexed = indexed[~indexed.index.duplicated(keep="first")]
    aligned = indexed.reindex([day.replace("-", "") for day in dates])
    rows: list[dict[str, Any]] = []
    for column in frame.columns:
        name = str(column)
        if name in _SINA_META_COLUMNS:
            continue
        series = aligned[column]
        if isinstance(series, pd.DataFrame):
            series = series.iloc[:, 0]
        values = [_float(raw) for raw in series.tolist()]
        if all(value is None for value in values):
            if name in sections:
                rows.append({"label": name, "kind": "money", "values": [], "section": True})
            continue
        rows.append(
            {
                "label": name,
                "kind": "num2" if "每股" in name else "money",
                "values": [None if value is None else round(value, 2) for value in values],
                "section": False,
            }
        )
    return _drop_empty_sections(rows)


def _hk_statement_frames(
    code: str,
) -> tuple[dict[str, dict[str, pd.DataFrame | None]], list[str]]:
    """港股三大报表：年度 / 报告期 两套长表（项目名称 / 金额），六次并发取。"""
    jobs = [
        (kind, key, indicator, period)
        for kind, period in (("annual", "年度"), ("report", "报告期"))
        for key, indicator in _HK_STATEMENTS
    ]

    def fetch(
        job: tuple[str, str, str, str],
    ) -> tuple[str, str, pd.DataFrame | None, str]:
        kind, key, indicator, period = job
        try:
            frame = _hk_statement(code, indicator, period=period)
        except AkshareInterfaceMissing:
            raise
        except Exception as exc:  # noqa: BLE001 - 单张表取不到就少一块
            return kind, key, None, f"{indicator}（{period}）取不到：{exc}"
        if frame is None or getattr(frame, "empty", True):
            return kind, key, None, f"{indicator}（{period}）为空"
        return kind, key, frame, ""

    frames: dict[str, dict[str, pd.DataFrame | None]] = {"annual": {}, "report": {}}
    warnings: list[str] = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        for kind, key, frame, warning in pool.map(fetch, jobs):
            frames[kind][key] = frame
            if warning:
                warnings.append(warning)
    return frames, warnings


def _hk_statement_rows(
    frame: pd.DataFrame | None,
    dates: list[str],
    reporting_currency: str,
    trading_currency: str,
    rates: dict[str, float],
) -> list[dict[str, Any]]:
    """港股长表 → 表格行：科目按首次出现顺序排，金额换算成交易币种。"""
    if frame is None or getattr(frame, "empty", True):
        return []
    if "报告期" not in frame.columns or "项目名称" not in frame.columns:
        return []
    work = frame.copy()
    work["_day"] = pd.to_datetime(work["报告期"], errors="coerce").dt.strftime("%Y-%m-%d")
    work = work[work["_day"].isin(set(dates))]
    if work.empty:
        return []
    # 按科目代码排：东财长表里同一报告期的行序不稳定（sort_values 不保序），
    # 代码顺序才是利润表 / 资产负债表 / 现金流量表的正常阅读顺序
    if "项目代码" in work.columns:
        work = work.assign(_code=work["项目代码"].astype(str)).sort_values(
            ["_code"], kind="mergesort"
        )
    order: list[str] = []
    lookup: dict[tuple[str, str], float] = {}
    for _, row in work.iterrows():
        name = _text(row.get("项目名称"))
        if not name:
            continue
        day = str(row["_day"])
        if name not in order:
            order.append(name)
        value = _float(row.get("金额"))
        if value is not None and (name, day) not in lookup:
            lookup[(name, day)] = value
    amount_currency = _hk_amount_currency(reporting_currency)
    rows: list[dict[str, Any]] = []
    for name in order:
        values = [lookup.get((name, day)) for day in dates]
        if all(value is None for value in values):
            continue
        converted = [
            _convert(value, amount_currency, trading_currency, rates) for value in values
        ]
        rows.append(
            {
                "label": name,
                "kind": "num2" if "每股" in name else "money",
                "values": [None if value is None else round(value, 2) for value in converted],
                "section": False,
            }
        )
    return rows


def _detail_view(
    rows: list[dict[str, Any]],
    specs: tuple[tuple[str, tuple[tuple[str, str, str, str | None], ...]], ...],
    statements: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    return {
        "metrics": rows,
        "indicator_groups": _indicator_groups(rows, specs),
        "statements": statements,
    }


def _a_detail(code: str) -> dict[str, Any]:
    suffix = board_suffix(code)
    if not suffix:
        raise ValueError(f"{code} 不像 A 股代码")
    rows = _a_indicator_rows(f"{code}.{suffix}")
    if not rows:
        raise RuntimeError("东财 A 股指标表为空")
    frames, warnings = _sina_statement_frames(code, suffix)
    views: dict[str, Any] = {}
    for kind, picked in (
        ("annual", [row for row in rows if row["report_date"].endswith("12-31")]),
        ("report", rows),
    ):
        if not picked:
            continue
        dates = [str(row["report_date"]) for row in picked]
        statements = {
            key: _sina_statement_rows(frames.get(key), dates, _SINA_SECTIONS[key])
            for key, _ in _SINA_STATEMENTS
        }
        views[kind] = _detail_view(picked, _A_INDICATOR_GROUPS, statements)
    return {
        "source": "新浪财经 三大报表 + 东方财富 F10 主要指标（akshare）",
        "annual": views.get("annual"),
        "report": views.get("report"),
        "warning": "；".join(warnings),
    }


def _hk_detail(code: str, trading_currency: str) -> dict[str, Any]:
    rows, indicator_warning = _hk_indicator_rows_all(code)
    if not rows:
        raise RuntimeError("东财港股指标表为空")
    reporting_currency = rows[0].get("currency") or "CNY"
    amount_currency = _hk_amount_currency(reporting_currency)
    rates = _load_fx().get("rates") or {}
    warnings: list[str] = [indicator_warning] if indicator_warning else []
    if amount_currency != trading_currency and not (
        rates.get(amount_currency) and rates.get(trading_currency)
    ):
        warnings.append("汇率中间价取不到，报表金额未换算")
    converted = [
        _to_trading_period(row, trading_currency, rates, hk_amounts=True) for row in rows
    ]
    frames, statement_warnings = _hk_statement_frames(code)
    warnings.extend(statement_warnings)
    views: dict[str, Any] = {}
    for kind, picked in (
        ("annual", [row for row in converted if row.get("period") == "年报"]),
        ("report", converted),
    ):
        if not picked:
            continue
        dates = [str(row["report_date"]) for row in picked]
        statements = {
            key: _hk_statement_rows(
                frames.get(kind, {}).get(key),
                dates,
                reporting_currency,
                trading_currency,
                rates,
            )
            for key, _ in _HK_STATEMENTS
        }
        views[kind] = _detail_view(picked, _HK_INDICATOR_GROUPS, statements)
    return {
        "source": "东方财富 F10 港股三大报表 + 主要指标（akshare）",
        "annual": views.get("annual"),
        "report": views.get("report"),
        "warning": "；".join(warnings),
    }


def fetch_financial_detail(candidate: SecurityCandidate) -> dict[str, Any]:
    """个股页「财务摘要」明细：主要指标分组表 + 三大报表全量（年度 / 报告期）。

    独立于 fetch_financials：研报链路只用核心字段，不背全量三表的取数开销。
    返回 annual / report 两个视图，取上市以来全部期数（不再截近 6 期），
    列顺序都是 最新 → 最旧，与 metrics 对齐。
    """
    trading_currency = TRADING_CURRENCY.get(candidate.market, "CNY")
    # 与 fetch_financials 同样给取数预算：三表源挂了不能把整张 /financials 一起拖死
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        if candidate.market == "HK":
            future = pool.submit(_hk_detail, candidate.code, trading_currency)
        else:
            future = pool.submit(_a_detail, candidate.code)
        try:
            return future.result(timeout=FETCH_BUDGET_SECONDS)
        except FutureTimeout:
            raise TimeoutError(
                f"财务明细取数超过 {FETCH_BUDGET_SECONDS} 秒仍未完成"
            ) from None
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


# ---------------------------------------------------------------- 组装


def _price_anchor(
    periods: list[dict[str, Any]],
    balance: dict[str, Any],
    last_price: float | None,
    trading_currency: str,
    total_shares: float | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """把现价和财务数据接成可复算的估值锚。

    股本用「行情总市值 ÷ 现价」倒推，不用「归母净利 ÷ 每股收益」：
    银行的归母净利里含优先股/永续债股东那一份，每股收益却是普通股口径，
    一除就多算股本——平安银行多算 6%，市值和 EV 跟着偏。
    这也让 price_anchor.market_cap 和 market_snapshot.market_cap 是同一个数，
    报告里不会再冒出第二个市值。

    返回 (估值锚, 口径提示)。
    """
    anchor: dict[str, Any] = {"trading_currency": trading_currency, "last_price": last_price}
    notes: list[str] = []
    annual = [item for item in periods if item.get("period") == "年报"]
    base = annual[0] if annual else (periods[0] if periods else None)
    if base is None:
        return anchor, notes
    derived = base.get("implied_shares")
    shares = total_shares if total_shares and total_shares > 0 else None
    if shares:
        anchor["shares"] = shares
        anchor["shares_source"] = "行情总市值 ÷ 现价（腾讯实时市值）"
        if derived and abs(derived - shares) / shares > 0.02:
            diff = abs(derived - shares) / shares * 100
            anchor["shares_from_profit_over_eps"] = derived
            anchor["shares_note"] = (
                f"归母净利÷每股收益倒推的股本是 {derived:,.0f} 股，与总市值倒推的 "
                f"{shares:,.0f} 股差 {diff:.1f}%（银行有优先股/永续债时前者偏大）。"
                "市值与 EV 一律用 shares。"
            )
            notes.append(anchor["shares_note"])
    elif derived:
        shares = derived
        anchor["shares"] = derived
        anchor["shares_source"] = "归母净利 ÷ 每股收益（估算，本次没有行情总市值可校验）"
    eps = base.get("eps")
    bps = base.get("bps")
    if last_price and eps:
        anchor["pe_on_latest_annual_eps"] = round(last_price / eps, 2)
    if last_price and bps:
        anchor["pb_on_latest_bps"] = round(last_price / bps, 2)
    anchor["eps_basis"] = f"{base.get('report_date')} 年报每股收益"
    if shares and last_price:
        anchor["market_cap"] = last_price * shares
        # 「亿」这个数直接算好给模型：让它自己把元换算成亿，
        # 换错一位就是十倍（平安银行曾被写成 234 亿，实际 2342 亿）
        anchor["market_cap_yi"] = round(anchor["market_cap"] / 1e8, 2)
    net_debt = balance.get("net_debt")
    if net_debt is not None and shares and last_price:
        anchor["ev"] = anchor["market_cap"] + net_debt
        anchor["ev_over_annual_net_profit"] = (
            round(anchor["ev"] / base["net_profit_parent"], 2)
            if base.get("net_profit_parent")
            else None
        )
    return anchor, notes


def _fetch_core(candidate: SecurityCandidate) -> dict[str, Any]:
    """真正去源上取一次，取回归一后的财务数据。"""
    trading_currency = TRADING_CURRENCY.get(candidate.market, "CNY")
    fx = _load_fx()
    rates, fx_date = fx["rates"], fx["date"]
    if candidate.market == "HK":
        data = _hk_financials(candidate.code, trading_currency, rates)
    else:
        try:
            data = _a_financials(candidate.code, trading_currency, rates)
        except AkshareInterfaceMissing:
            raise
        except Exception as exc:  # noqa: BLE001 - 东财挂了切新浪，不是最终失败
            logger.warning("%s 东财 A 股财报不可用，切新浪关键指标：%s", candidate.symbol, exc)
            data = _sina_financials(candidate.code, trading_currency, rates, candidate.name)
            data["warnings"].append(f"东财财报源不可用（{exc}），本次数据来自新浪关键指标。")
    latest_period = data.get("latest_period") or {}
    reporting_currency = latest_period.get("reporting_currency")
    if not reporting_currency:
        # 报表币种都拿不到，就没法确认要不要换算，不能赌一把
        raise RuntimeError("拿不到报表币种，无法确认汇率换算口径")
    amount_currency = (
        _hk_amount_currency(reporting_currency)
        if candidate.market == "HK"
        else reporting_currency
    )
    if amount_currency != trading_currency and not (
        rates.get(amount_currency) and rates.get(trading_currency)
    ):
        # 只有真的要换算、却换不了时才拦下来。_convert 本身在缺汇率时返回
        # None（宁可空着也不给错数），但整份财报因此没有意义，不如说清楚。
        raise RuntimeError(
            f"汇率中间价取不到（{fx['error'] or '未知原因'}），"
            f"无法把 {reporting_currency} 报表换算成 {trading_currency}"
        )
    fx_warnings: list[str] = []
    if fx["error"]:
        fx_warnings.append(
            f"汇率中间价取不到（{fx['error']}），本次报表金额与交易币种一致，未做汇率换算。"
        )
    if fx["stale_note"]:
        fx_warnings.append(fx["stale_note"])
    return {
        "source": data.get("source", "东方财富 F10（akshare）"),
        "reporting_currency": reporting_currency,
        "trading_currency": trading_currency,
        "fx_date": fx_date,
        "fx_warnings": fx_warnings,
        "rates": rates,
        "annual": data["annual"],
        "latest_period": latest_period,
        "balance_sheet": data["balance_sheet"],
        "cash_flow": data["cash_flow"],
        "income_latest": data.get("income_latest") or {},
        "profile": data.get("profile", "corporate"),
        "warnings": data.get("warnings", []),
    }


def _compose(
    core: dict[str, Any],
    last_price: float | None,
    stale_note: str = "",
    total_shares: float | None = None,
) -> dict[str, Any]:
    """把归一后的财务数据组装成给模型的载荷。"""
    trading_currency = core.get("trading_currency", "CNY")
    reporting_currency = core.get("reporting_currency", "CNY")
    rates = core.get("rates") or {}
    amount_currency = (
        _hk_amount_currency(reporting_currency)
        if trading_currency == "HKD"
        else reporting_currency
    )
    trading_name = _CURRENCY_NAMES.get(trading_currency, trading_currency)
    reporting_name = _CURRENCY_NAMES.get(reporting_currency, reporting_currency)
    if amount_currency != trading_currency and rates:
        rate = rates.get(amount_currency, 1.0) / rates.get(trading_currency, 1.0)
        note = (
            f"以下金额与每股指标均已换算成交易币种 {trading_name}"
            f"（原始报表币种 {reporting_name}，"
            f"1 {amount_currency} = {round(rate, 6)} {trading_currency}，"
            f"央行中间价 {core.get('fx_date', '')}）。"
            "PDF 原文里的金额是报表币种，与此处相差一个汇率倍数，属正常换算。"
        )
    elif reporting_currency != trading_currency:
        if amount_currency == trading_currency:
            note = (
                f"以下金额与每股指标均为交易币种 {trading_name}"
                f"（原始报表币种 {reporting_name}，"
                "东财港股非人民币报表金额已按港元列示，未按报表币种重复换算）。"
            )
        else:
            note = (
                f"以下金额与每股指标均为交易币种 {trading_name}"
                f"（原始报表币种 {reporting_name}，本次未做汇率换算）。"
            )
    else:
        note = (
            f"以下金额与每股指标均为交易币种 {trading_name}"
            f"（原始报表币种 {reporting_name}，本次未做汇率换算）。"
        )
    if core.get("profile") == "bank_like":
        note += " " + BANK_PROFILE_NOTE
    warnings = list(core.get("warnings") or [])
    warnings.extend(core.get("fx_warnings") or [])
    if stale_note:
        note += " " + stale_note
        warnings.append(stale_note)
    latest_period = core.get("latest_period") or {}
    all_periods = list(core.get("annual") or [])
    if latest_period:
        all_periods.append(latest_period)
    anchor, anchor_notes = _price_anchor(
        all_periods,
        core.get("balance_sheet") or {},
        last_price,
        trading_currency,
        total_shares,
    )
    warnings.extend(anchor_notes)
    return {
        "source": core.get("source", "东方财富 F10（akshare）"),
        "fetched_at": time.strftime("%Y-%m-%d"),
        "reporting_currency": reporting_currency,
        "trading_currency": trading_currency,
        "profile": core.get("profile", "corporate"),
        "currency_note": note,
        "annual": core.get("annual") or [],
        "latest_period": latest_period or None,
        "balance_sheet": core.get("balance_sheet") or {},
        "cash_flow": core.get("cash_flow") or {},
        "income_latest": core.get("income_latest") or {},
        "price_anchor": anchor,
        "stale": bool(stale_note),
        "warnings": warnings,
    }


# ---------------------------------------------------------------- 磁盘缓存


def _cache_path(candidate: SecurityCandidate) -> Path:
    return CACHE_DIR / f"{candidate.market}_{candidate.code}.json"


def _write_cache(candidate: SecurityCandidate, core: dict[str, Any]) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": CACHE_SCHEMA_VERSION,
            "fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "core": core,
        }
        _cache_path(candidate).write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
    except Exception as exc:  # noqa: BLE001 - 缓存写不了不是致命故障
        logger.warning("%s 财报缓存写入失败：%s", candidate.symbol, exc)


def _read_cache(candidate: SecurityCandidate) -> tuple[dict[str, Any], str] | None:
    path = _cache_path(candidate)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("schema_version") != CACHE_SCHEMA_VERSION:
            logger.info("%s 财报缓存版本过旧，忽略旧口径缓存", candidate.symbol)
            return None
        core = payload.get("core")
        if not isinstance(core, dict):
            return None
        return core, str(payload.get("fetched_at") or "")
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s 财报缓存读取失败：%s", candidate.symbol, exc)
        return None


def fetch_financials(
    candidate: SecurityCandidate,
    last_price: float | None = None,
    total_shares: float | None = None,
    use_cache: bool = True,
    allow_stale: bool = True,
) -> dict[str, Any] | None:
    """取一只标的的结构化财务数据；取不到就返回 None，不抛。

    财报取不到不该让整轮研究失败——模型手里还有 PDF 材料，
    只是目标价可能算不出来而已。

    allow_stale=False 用于数据源体检：体检要报告源的真实状态，
    不能拿磁盘缓存把"源挂了"这件事盖过去。

    akshare 接口改名属于硬故障，直接往上抛：那种情况必须让人改代码，
    不能悄悄变成"目标价未定"。

    内存里只缓存财务本体（不含价格），每次都按当下的现价重新算 PE/PB/市值；
    缓存整个成品的话，6 小时内重跑研究会拿旧价算出的倍数冒充新数据。
    """
    key = f"{CACHE_SCHEMA_VERSION}:{candidate.market}:{candidate.code}"
    now = time.monotonic()
    core: dict[str, Any] | None = None
    stale_note = ""
    with _cache_lock:
        cached = _cache.get(key)
        if use_cache and cached and now - cached[0] < CACHE_TTL_SECONDS:
            core = cached[1]

    if core is None:
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            future = pool.submit(_fetch_core, candidate)
            try:
                core = future.result(timeout=FETCH_BUDGET_SECONDS)
            except FutureTimeout:
                raise TimeoutError(
                    f"财报取数超过 {FETCH_BUDGET_SECONDS} 秒仍未完成"
                ) from None
            except AkshareInterfaceMissing:
                raise
            except Exception as exc:  # noqa: BLE001 - 取不到就少一块，不拖垮研究
                logger.warning("%s 结构化财报取不到：%s", candidate.symbol, exc)
                if not allow_stale:
                    raise
                stored = _read_cache(candidate)
                if stored is None:
                    return None
                core, fetched_at = stored
                stale_note = (
                    f"本次财报源取数失败（{exc}），以下用的是 {fetched_at} 的缓存数据，"
                    "可能不是最新，请在报告里说明这一点。"
                )
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        if core is None:
            return None
        if not stale_note:
            _write_cache(candidate, core)
            with _cache_lock:
                _cache[key] = (time.monotonic(), core)

    return _compose(core, last_price, stale_note, total_shares)
