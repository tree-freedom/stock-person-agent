"""估值分位：PE / PB 三年分位 + ROE 三年趋势。

口径（写下来是为了以后能查清楚为什么是这个数）：

- **分位** = 当前 PE（或 PB）在近三年历史样本里的百分位，越低越便宜。
  当前值不进分布，只跟历史比。同一只票今天比昨天贵，分位就往高走。
- **历史样本**：A 股是每周一个交易日（三年约 156 个点，存 valuation_samples）；
  港股是日频（三年约 700 个点，存 valuation_daily，百度股市通口径）。
  两张表口径不同，_recompute 按市场分流，绝不混算。
- **港股为什么不再自算**：原来是「港元收盘价 ÷ 东财 EPS_TTM」，但东财那份 EPS 是
  人民币归一化的（工行 H 的 BPS 和工行 A 一模一样，11.2394），分子分母不同币种，
  PE 高约 15%。现在直接用百度算好的单一口径序列，不再需要币种登记和中间价折算；
  那套登记表、折算函数、修复台账和 sources/fx.py 都已经删掉。
- **PE ≤ 0 的样本剔掉**：亏损股的负 PE 不是「便宜」，混进分布会把分位算歪。
  当前 PE ≤ 0 的票不给分位。
- **ROE 趋势** = 最新报告期加权 ROE − 三年前同一季度末的加权 ROE，单位个百分点。
  必须比同一季度：三季报是九个月的累计 ROE，拿它去比年报，差的是口径不是经营。

四张表：
- valuation_daily：港股历史样本（market, code, date, pe, pb），日频
- valuation_samples：A 股历史样本（market, code, date, pe, pb），周频
- valuation_periods：报告期基本面（A股只有加权 ROE，港股有 EPS_TTM / BPS / ROE）
- valuation_metrics：算好的分位 + 当前值，面板直接读这张
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from stock_agent.database import (
    SessionLocal,
    ValuationDaily,
    ValuationMetric,
    ValuationPeriod,
    ValuationSample,
)
from stock_agent.reit_registry import reit_codes
from stock_agent.sources import baidu as baidu_source
from stock_agent.sources import hk as hk_source
from stock_agent.sources import valuation as valuation_source

logger = logging.getLogger(__name__)

_SHANGHAI = ZoneInfo("Asia/Shanghai")

WINDOW_YEARS = 3
WINDOW_DAYS = WINDOW_YEARS * 365
# 样本数下限：周频样本一年 52 个。上市不满一年不给分位，
# 否则「三年分位」其实是「上市以来分位」，标签会骗人。
MIN_SAMPLES = 52
# 财报期数多久重取一次：新报告期出来要跟上，24 小时足够。两个市场共用。
PERIOD_TTL_HOURS = 24
# A 股每天补几个报告期：年报最晚到次年 4 月底才出，回看一整年（4 期）
# 才能把迟报的年度数据补上。历史季度不会变，不用全量重拉 13 期。
A_PERIOD_LOOKBACK = 4
MARKETS = ("A", "HK")
# 一次 executemany 送多少行：几十万行一次塞进去内存吃不消，切批送
BULK_CHUNK = 5000
# 港股日频回写每多少只提交一次：SQLite 写事务会挡住其他任务的写操作，
# 批太大（原来 200 只约 10 秒）会把通知派发、价格轮询挡到超时。
WRITE_BATCH = 50
# 每批提交后让出一下写锁：SQLite 的 busy 重试不保证排队公平，
# 刷新连续抢锁会让等待中的写入一直等到整轮跑完。
WRITE_YIELD_SECONDS = 0.05


def _today() -> date:
    return datetime.now(_SHANGHAI).date()


def _window_start(today: date) -> date:
    return today - timedelta(days=WINDOW_DAYS)


def _quarter_ends(today: date, count: int) -> list[str]:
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


def _week_key(day: str) -> str:
    parsed = date.fromisoformat(day)
    year, week, _ = parsed.isocalendar()
    return f"{year}-W{week:02d}"


def _weekly(dates: list[str]) -> list[str]:
    """每周留一个：同一 ISO 周里第一个出现的日期。"""
    seen: set[str] = set()
    keep: list[str] = []
    for day in sorted(set(dates)):
        key = _week_key(day)
        if key in seen:
            continue
        seen.add(key)
        keep.append(day)
    return keep


# ---------------------------------------------------------------- 落库


def _upsert(
    session: Session,
    model: Any,
    payload: list[dict[str, Any]],
    index_elements: list[str],
    columns: list[str],
) -> int:
    """批量 upsert。

    不能把几十万行拼成一条多值 INSERT：占位符数 = 列数 × 行数，
    SQLite 有参数上限，直接报 too many SQL variables。
    所以语句只带列名，行走参数绑定（executemany），再按批切。
    """
    if not payload:
        return 0
    statement = sqlite_insert(model)
    if columns:
        statement = statement.on_conflict_do_update(
            index_elements=index_elements,
            set_={column: getattr(statement.excluded, column) for column in columns},
        )
    else:
        # 没有要改的列：这是「登记一下就行」的写（比如修复台账），
        # 撞了就跳过。空 set 会让 SQLAlchemy 直接抛错，不能传空字典。
        statement = statement.on_conflict_do_nothing(index_elements=index_elements)
    for start in range(0, len(payload), BULK_CHUNK):
        session.execute(statement, payload[start : start + BULK_CHUNK])
    return len(payload)


def _store_samples(session: Session, market: str, rows: list[dict[str, Any]]) -> int:
    payload = [
        {
            "market": market,
            "code": row["code"],
            "date": row["date"],
            "pe": row.get("pe"),
            "pb": row.get("pb"),
        }
        for row in rows
        if row.get("code") and row.get("date")
    ]
    return _upsert(
        session,
        ValuationSample,
        payload,
        ["market", "code", "date"],
        ["pe", "pb"],
    )


def _store_periods(session: Session, market: str, periods: dict[str, list[dict]]) -> int:
    if not periods:
        return 0
    payload = []
    for code, rows in periods.items():
        for row in rows:
            if not row.get("report_date"):
                continue
            payload.append(
                {
                    "market": market,
                    "code": code,
                    "report_date": row["report_date"],
                    "eps_ttm": row.get("eps_ttm"),
                    "bps": row.get("bps"),
                    "roe": row.get("roe"),
                    # 必须显式写：_upsert 走 core 语句， ORM 的 onupdate 不生效，
                    # 而 _refresh_hk_periods 的 24 小时 TTL 正是读这一列 ——
                    # 不写就等于 TTL 永远过期，每天白跑一百多个请求。
                    "updated_at": datetime.now(UTC),
                }
            )
    return _upsert(
        session,
        ValuationPeriod,
        payload,
        ["market", "code", "report_date"],
        ["eps_ttm", "bps", "roe", "updated_at"],
    )


def _prune_samples(session: Session, market: str, cutoff: str) -> int:
    result = session.execute(
        delete(ValuationSample).where(
            ValuationSample.market == market, ValuationSample.date < cutoff
        )
    )
    return int(result.rowcount or 0)


# ---------------------------------------------------------------- 计算


def _percentile(history: list[float], current: float | None) -> float | None:
    """当前值在历史分布里的百分位。

    负 PE 先剔掉：亏损股的负市盈率不是「便宜」，混进分布会把分位算歪。
    样本不够一年不给分位——那时它其实是「上市以来分位」，标签会骗人。
    """
    values = [value for value in history if value is not None and value > 0]
    if current is None or current <= 0 or len(values) < MIN_SAMPLES:
        return None
    below = sum(1 for value in values if value <= current)
    return round(below / len(values) * 100, 2)


def _roe_trend(rows: list[tuple[str, float | None]]) -> float | None:
    """最新报告期 ROE − 三年前同一季度的 ROE。

    rows 是 (报告期, ROE)，按报告期升序。同季度找不到就���弃：
    用相邻季度顶替会把口径差当成经营变化。
    """
    usable = [(day, value) for day, value in rows if value is not None]
    if len(usable) < 2:
        return None
    latest_day, latest_value = usable[-1]
    latest = date.fromisoformat(latest_day)
    try:
        target = latest.replace(year=latest.year - 3)
    except ValueError:  # 2 月 29 日
        target = latest.replace(year=latest.year - 3, day=28)
    best: tuple[str, float] | None = None
    best_gap = None
    for day, value in usable:
        if value is None:
            continue
        gap = abs((date.fromisoformat(day) - target).days)
        if gap <= 45 and (best_gap is None or gap < best_gap):
            best, best_gap = (day, value), gap
    if best is None:
        return None
    return round(latest_value - best[1], 2)

def _recompute(session: Session, market: str) -> int:
    """按已落库的样本和报告期，重算分位和 ROE 趋势。"""
    # 港股的历史样本在 valuation_daily（百度口径日频），A 股在 valuation_samples
    # （东财日频估值表，周频抽样）。两张表口径不同，不能混算，所以按市场分流。
    table = "valuation_daily" if market == "HK" else "valuation_samples"
    excluded = reit_codes(session=session, market=market)
    samples = pd.read_sql(
        f"SELECT code, date, pe, pb FROM {table} WHERE market = :market",
        session.connection(),
        params={"market": market},
    )
    metrics = {
        row.code: {
            "pe_now": row.pe_now,
            "pb_now": row.pb_now,
            "as_of": row.as_of,
            "sample_count": row.sample_count,
            "window_start": row.window_start,
            "window_end": row.window_end,
        }
        for row in session.scalars(
            select(ValuationMetric).where(ValuationMetric.market == market)
        ).all()
        if str(row.code) not in excluded
    }
    if not samples.empty:
        for code, group in samples.groupby("code"):
            if str(code) in excluded:
                continue
            entry = metrics.setdefault(code, {"pe_now": None, "pb_now": None, "as_of": ""})
            pe_history = [value for value in group["pe"].dropna().tolist() if value > 0]
            pb_history = [value for value in group["pb"].dropna().tolist() if value > 0]
            entry["pe_percentile_3y"] = _percentile(pe_history, entry["pe_now"])
            entry["pb_percentile_3y"] = _percentile(pb_history, entry["pb_now"])
            entry["sample_count"] = len(pe_history)
            if "date" in group and len(group):
                entry["window_start"] = str(group["date"].min())
                entry["window_end"] = str(group["date"].max())
    periods_rows = session.execute(
        text(
            "SELECT code, report_date, roe FROM valuation_periods "
            "WHERE market = :market AND roe IS NOT NULL"
        ),
        {"market": market},
    ).all()
    roe_by_code: dict[str, list[tuple[str, float | None]]] = {}
    for code, report_date, roe in periods_rows:
        roe_by_code.setdefault(code, []).append((report_date, roe))
    for code, rows in roe_by_code.items():
        if str(code) in excluded:
            continue
        rows.sort()
        entry = metrics.setdefault(code, {"pe_now": None, "pb_now": None, "as_of": ""})
        entry["roe_trend_3y"] = _roe_trend(rows)
        entry["roe_now"] = rows[-1][1]
    if not metrics:
        session.commit()
        if excluded:
            session.execute(
                delete(ValuationMetric).where(
                    ValuationMetric.market == market,
                    ValuationMetric.code.in_(excluded),
                )
            )
            session.commit()
        return 0
    now = datetime.now(UTC)
    payload = []
    for code, entry in metrics.items():
        payload.append(
            {
                "market": market,
                "code": code,
                "pe_now": entry.get("pe_now"),
                "pb_now": entry.get("pb_now"),
                "roe_now": entry.get("roe_now"),
                "pe_percentile_3y": entry.get("pe_percentile_3y"),
                "pb_percentile_3y": entry.get("pb_percentile_3y"),
                "roe_trend_3y": entry.get("roe_trend_3y"),
                "sample_count": int(entry.get("sample_count") or 0),
                "window_start": entry.get("window_start") or "",
                "window_end": entry.get("window_end") or "",
                "as_of": entry.get("as_of") or "",
                "updated_at": now,
            }
        )
    # 上面读样本/算分位可能花几秒。先结束只读事务再写：
    # 否则 WAL 下拿着旧快照升级成写事务会直接撞 SQLITE_BUSY_SNAPSHOT，
    # 也让写锁只覆盖最后这批 upsert。
    session.commit()
    if excluded:
        session.execute(
            delete(ValuationMetric).where(
                ValuationMetric.market == market,
                ValuationMetric.code.in_(excluded),
            )
        )
        session.commit()
    _upsert(
        session,
        ValuationMetric,
        payload,
        ["market", "code"],
        [
            "pe_now",
            "pb_now",
            "roe_now",
            "pe_percentile_3y",
            "pb_percentile_3y",
            "roe_trend_3y",
            "sample_count",
            "window_start",
            "window_end",
            "as_of",
            "updated_at",
        ],
    )
    return len(payload)


# ---------------------------------------------------------------- 冷启动


def bootstrap_a(session: Session, today: date | None = None) -> dict[str, Any]:
    """A股冷启动：三年周频 PE/PB 样本 + 三年各季度的加权 ROE。"""
    today = today or _today()
    cutoff = _window_start(today).isoformat()
    logger.info("A股估值冷启动：取交易日历")
    trade_dates = valuation_source.fetch_a_trade_dates()
    recent = [day for day in trade_dates if day >= cutoff]
    sample_dates = _weekly(recent)
    logger.info("A股估值冷启动：样本日 %d 个", len(sample_dates))
    rows = valuation_source.fetch_a_valuation_rows(sample_dates)
    stored = _store_samples(session, "A", rows)
    logger.info("A股估值冷启动：样本 %d 行", stored)
    # 当前值用最近一个交易日：样本是每周第一个交易日，可能落后几天
    latest = trade_dates[-1] if trade_dates else ""
    if latest:
        current_rows = valuation_source.fetch_a_valuation_rows([latest])
        _set_current(session, "A", current_rows, latest)
    report_dates = _quarter_ends(today, 13)
    roe_rows = valuation_source.fetch_a_roe_rows(report_dates)
    periods: dict[str, list[dict[str, Any]]] = {}
    for row in roe_rows:
        periods.setdefault(row["code"], []).append(
            {"report_date": row["report_date"], "roe": row["roe"]}
        )
    period_count = _store_periods(session, "A", periods)
    _prune_samples(session, "A", cutoff)
    metrics = _recompute(session, "A")
    session.commit()
    return {
        "market": "A",
        "samples": stored,
        "periods": period_count,
        "metrics": metrics,
        "sample_dates": len(sample_dates),
    }


def _store_daily(
    session: Session, code: str, rows: list[tuple[str, float | None, float | None]], replace: bool
) -> int:
    """写一只港股的日频序列。replace=True 时先删这只票的旧行。"""
    if replace:
        session.execute(
            delete(ValuationDaily).where(
                ValuationDaily.market == "HK", ValuationDaily.code == code
            )
        )
    payload = [
        {"market": "HK", "code": code, "date": day, "pe": pe, "pb": pb}
        for day, pe, pb in rows
        if day
    ]
    return _upsert(session, ValuationDaily, payload, ["market", "code", "date"], ["pe", "pb"])


def sync_hk_current(
    session: Session,
    series: dict[str, list[tuple[str, float | None, float | None]]],
) -> str:
    """把每只票最新的一点写成当前值（pe_now / pb_now），返回最新日期。

    分位是「当前值在历史分布里的位置」，当前值不在样本里 —— 它必须单独写。
    旧流程靠每日现价现算，换成日频序列之后，序列的最后一点就是当前值。
    """
    rows: list[dict[str, Any]] = []
    latest = ""
    for code, points in series.items():
        if not points:
            continue
        day, pe, pb = points[-1]
        rows.append({"code": code, "date": day, "pe": pe, "pb": pb})
        if day > latest:
            latest = day
    if rows:
        _set_current(session, "HK", rows, latest)
    return latest


def bootstrap_hk(
    session: Session, today: date | None = None, replace: bool = True
) -> dict[str, Any]:
    """港股冷启动：百度口径的三年日频 PE/PB，默认整段替换。

    为什么整段替换：库里原来躺着两套旧口径（iFinD 的 8 只、以及「收盘价 ÷
    东财 EPS」自算的全市场），同一只票上新旧拼在一起，分位就看不出来是错的。
    换源必须一只一只整段换掉。
    """
    today = today or _today()
    logger.info("港股估值冷启动：取全市场代码")
    universe = hk_source.hk_universe()
    codes = sorted({str(code).zfill(5) for code in universe["code"] if code})
    logger.info("港股估值冷启动：%d 只，走百度估值", len(codes))

    def progress(done: int, total: int) -> None:
        if done % 200 == 0 or done == total:
            logger.info("港股估值冷启动：%d/%d", done, total)

    ok, failed = baidu_source.fetch_many(codes, progress=progress)
    written = 0
    for index, (code, rows) in enumerate(sorted(ok.items()), start=1):
        written += _store_daily(session, code, rows, replace=replace)
        if index % 200 == 0:
            session.commit()
    session.commit()
    as_of = sync_hk_current(session, ok)
    metrics = _recompute(session, "HK")
    session.commit()
    return {
        "market": "HK",
        "codes": len(codes),
        "written": written,
        "failed": len(failed),
        "as_of": as_of,
        "metrics": metrics,
    }


# ---------------------------------------------------------------- 每日刷新


def _set_current(
    session: Session, market: str, rows: list[dict[str, Any]], as_of: str
) -> int:
    """写当前 PE/PB。只动这两列，分位列留给重算时写。"""
    excluded = reit_codes(session=session, market=market)
    payload = [
        {
            "market": market,
            "code": row["code"],
            "pe_now": row.get("pe"),
            "pb_now": row.get("pb"),
            "as_of": as_of,
            "updated_at": datetime.now(UTC),
        }
        for row in rows
        if row.get("code") and str(row.get("code")) not in excluded
    ]
    return _upsert(
        session,
        ValuationMetric,
        payload,
        ["market", "code"],
        ["pe_now", "pb_now", "as_of", "updated_at"],
    )


def _latest_a_trade_date(today: date) -> str | None:
    """A 股最近一个已收盘的交易日。

    用一只票的完整历史当日历：它出现过的日期就是当天的交易日。
    比「今天取不到就往前试一天」省请求，也不用猜节假日。
    """
    dates = valuation_source.fetch_a_trade_dates()
    usable = [day for day in dates if day <= today.isoformat()]
    return usable[-1] if usable else None


def _latest_sample_date(session: Session, market: str) -> str | None:
    return session.scalar(
        select(func.max(ValuationSample.date)).where(ValuationSample.market == market)
    )


def refresh_a(session: Session, today: date | None = None) -> dict[str, Any]:
    """A 股每日刷新：取最新交易日的全市场 PE/PB，重算分位。

    跨周了才补一条历史样本：样本是周频的，平时只更新当前值。
    """
    today = today or _today()
    # 财报期数独立于行情：拿不到交易日也要先把 ROE 补上，
    # 否则节假日连着几天停摆时，新报告期就一直进不来。
    period_rows = _refresh_a_periods(session, today)
    trade_date = _latest_a_trade_date(today)
    if not trade_date:
        return {"market": "A", "skipped": "拿不到交易日", "periods": period_rows}
    rows = valuation_source.fetch_a_valuation_rows([trade_date])
    if not rows:
        return {"market": "A", "skipped": f"{trade_date} 没有数据"}
    current = _set_current(session, "A", rows, trade_date)
    latest_sample = _latest_sample_date(session, "A")
    added = 0
    if latest_sample is None or _week_key(trade_date) != _week_key(latest_sample):
        added = _store_samples(session, "A", rows)
    _prune_samples(session, "A", _window_start(today).isoformat())
    # 先把当前值/样本/清理这个短事务提交，重算的读和计算在只读事务里做，不占写锁
    session.commit()
    metrics = _recompute(session, "A")
    session.commit()
    return {
        "market": "A",
        "trade_date": trade_date,
        "current": current,
        "samples_added": added,
        "periods": period_rows,
        "metrics": metrics,
    }

def _periods_are_fresh(session: Session, market: str) -> bool:
    """这个市场的财报期数是不是刚取过（TTL 内就不用再打外网）。"""
    latest = session.scalar(
        select(func.max(ValuationPeriod.updated_at)).where(
            ValuationPeriod.market == market
        )
    )
    if latest is None:
        return False
    stamp = latest if latest.tzinfo else latest.replace(tzinfo=UTC)
    return stamp > datetime.now(UTC) - timedelta(hours=PERIOD_TTL_HOURS)


def _refresh_a_periods(session: Session, today: date | None = None) -> int:
    """A 股加权 ROE：24 小时内取过就跳过，只回看最近几个报告期。

    A 股这边一个报告期一个请求（上游把多个日期塞进 in 会重复十几倍），
    所以不回看 13 期，只补最近 A_PERIOD_LOOKBACK 期 —— 历史季度不会变，
    新一期出来时它已经在窗口里了。
    """
    if _periods_are_fresh(session, "A"):
        session.commit()
        return 0
    # 先结束只读查询事务，网络请求期间不占任何事务/快照
    session.commit()
    report_dates = _quarter_ends(today or _today(), A_PERIOD_LOOKBACK)
    roe_rows = valuation_source.fetch_a_roe_rows(report_dates)
    if not roe_rows:
        return 0
    periods: dict[str, list[dict[str, Any]]] = {}
    for row in roe_rows:
        periods.setdefault(row["code"], []).append(
            {"report_date": row["report_date"], "roe": row["roe"]}
        )
    stored = _store_periods(session, "A", periods)
    # 写完立刻提交：不能把写锁带到后面的行情网络请求和重算里
    session.commit()
    return stored


def _refresh_hk_periods(session: Session, codes: list[str]) -> int:
    """港股多期财务：24 小时内取过就跳过，新报告期出来自然会被补上。"""
    if _periods_are_fresh(session, "HK"):
        session.commit()
        return 0
    # 先结束只读查询事务，网络请求期间不占任何事务/快照
    session.commit()
    periods = valuation_source.fetch_hk_periods(codes)
    stored = _store_periods(session, "HK", periods)
    # 写完立刻提交：后面还有约 5 分钟的百度网络拉取，
    # 这里不提交就会把 SQLite 写锁一直带过去，别的任务全被挡成 database is locked。
    session.commit()
    return stored


def refresh_hk(session: Session, today: date | None = None) -> dict[str, Any]:
    """港股每日刷新：百度口径日频 → valuation_daily → 重算分位。

    不再自己算 PE：东财港股 F10 的 EPS 是人民币归一化的，价格却是港元，
    相除分子分母不同币种，PE 会高出约 15%（工行 H 的 BPS 和工行 A 一模一样，
    就是人民币原值，实测）。百度给的是它自己算好的单一口径序列，没有这个问题，
    也就不再需要币种登记表和中间价折算。

    百度没有增量接口，只能整段给；所以每天把三年序列拉一遍，再按日增量写库。
    两千多只港股约六分钟，放在收盘后的定时任务里可以接受。
    """
    today = today or _today()
    universe = hk_source.hk_universe()
    codes = sorted({str(code).zfill(5) for code in universe["code"] if code})
    if not codes:
        return {"market": "HK", "skipped": "新浪港股表是空的"}

    # 财报期数（ROE）跟估值不是一条线：新报告期出来才需要重取，内部有 24 小时 TTL，
    # 所以每天调一次，绝大多数时候 0 个请求直接返回。
    period_rows = _refresh_hk_periods(session, codes)

    def progress(done: int, total: int) -> None:
        if done % 200 == 0 or done == total:
            logger.info("港股每日估值 %d/%d", done, total)

    ok, failed = baidu_source.fetch_many(codes, progress=progress)
    written = 0
    for index, (code, rows) in enumerate(sorted(ok.items()), start=1):
        written += _store_daily(session, code, rows, replace=False)
        if index % WRITE_BATCH == 0:
            session.commit()
            time.sleep(WRITE_YIELD_SECONDS)
    session.commit()
    latest = sync_hk_current(session, ok)
    # 当前值写完先提交：重算要读 130 多万行日频样本，不能拿着写锁读
    session.commit()
    metrics = _recompute(session, "HK")
    session.commit()
    return {
        "market": "HK",
        "codes": len(codes),
        "written": written,
        "failed": len(failed),
        "as_of": latest,
        "periods": period_rows,
        "metrics": metrics,
    }


def refresh_valuation(session: Session | None = None) -> dict[str, Any]:
    """每日收盘后刷新两个市场的估值分位。"""
    own = session is None
    db = session or SessionLocal()
    try:
        a = refresh_a(db)
        hk = refresh_hk(db)
    finally:
        if own:
            db.close()
    return {"A": a, "HK": hk}


def bootstrap_valuation(session: Session | None = None) -> dict[str, Any]:
    """冷启动：把两个市场的三年历史样本和报告期基本面拉齐。"""
    own = session is None
    db = session or SessionLocal()
    try:
        a = bootstrap_a(db)
        hk = bootstrap_hk(db)
    finally:
        if own:
            db.close()
    return {"A": a, "HK": hk}


# ---------------------------------------------------------------- 读取

def metric_frame(market: str) -> pd.DataFrame:
    """面板要的三列，按 code 索引。库里没有就返回空表（不是错）。"""
    session = SessionLocal()
    excluded: set[str] = set()
    try:
        rows = session.execute(
            text(
                "SELECT code, pe_percentile_3y, pb_percentile_3y, roe_trend_3y "
                "FROM valuation_metrics WHERE market = :market"
            ),
            {"market": market},
        ).all()
        if rows:
            excluded = reit_codes(session=session, market=market)
    except SQLAlchemyError as exc:
        # 表还没建出来（首次部署、冷启动之前）不该把整个面板拖垮：
        # 这三列空着，其他指标照常筛。
        logger.warning("估值分位读不到（%s）：%s", market, exc)
        rows = []
    finally:
        session.close()
    columns = ["code", "pe_percentile_3y", "pb_percentile_3y", "roe_trend_3y"]
    if rows and excluded:
        rows = [row for row in rows if str(row[0]) not in excluded]
    if not rows:
        return pd.DataFrame(columns=columns[1:], index=pd.Index([], name="code"))
    return pd.DataFrame(rows, columns=columns).set_index("code")
