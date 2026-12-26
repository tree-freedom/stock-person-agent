"""行业归属的落库与回填。

港股行业走东财公司资料的「所属行业」（BELONG_INDUSTRY，一级分类）：
一次能查 25 只、没有额度，两千八百只全市场 113 个请求、约两分钟。
iFinD 的恒生三级更细，但 10 秒一次、200 次/天，只能单独跑少数重点票
（source="ifind"）。

（早期记录：东财港股 F10 的指标表没有行业字段；公司概况那批报表名早期试过
全是 success=false，后来换到 RPT_HKF10_INFO_ORGPROFILE 才有行业。）

回填分两种：
- 一次性全量：hk-backfill --refresh，约两分钟。
- 之后每天只补没落库的（新上市）：通常 0~几只，1 个请求。

每批查完就落库，中途断了重跑会跳过已落库的。

命令行：
    python -m stock_agent.industry_data hk-backfill     # 只补没落库的
    python -m stock_agent.industry_data hk-backfill --refresh   # 重刷全部
    python -m stock_agent.industry_data hk-stats        # 看落库情况
"""

from __future__ import annotations

import argparse
import logging
from typing import Any

from sqlalchemy import and_, func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from stock_agent.database import (
    SecurityIndustry,
    SecurityUniverse,
    SessionLocal,
    init_db,
    utcnow,
)
from stock_agent.screener import current_panel, start_panel_build
from stock_agent.sources import hk, ifind, industry

logger = logging.getLogger(__name__)

MARKET_A = "A"
MARKET_HK = "HK"
SOURCE_IFIND = "ifind"
SOURCE_EASTMONEY = "eastmoney"


def hk_universe_codes(db: Session) -> list[str]:
    """标的池里在市的港股代码（五位补零）。

    标的池每天 08:40 同步一次，这里直接用它，不用再拉一遍行情。
    """
    rows = db.execute(
        select(SecurityUniverse.code).where(
            SecurityUniverse.market == MARKET_HK,
            SecurityUniverse.is_active.is_(True),
        )
    ).all()
    return sorted({str(code) for (code,) in rows if code})


def stored_codes(db: Session, market: str = MARKET_HK) -> set[str]:
    """已经落过库的代码。回填时跳过它们，续跑才不会重复花钱。"""
    rows = db.execute(
        select(SecurityIndustry.code).where(SecurityIndustry.market == market)
    ).all()
    return {str(code) for (code,) in rows}


def _upsert(db: Session, rows: list[dict[str, object]]) -> None:
    """一批一批写进去。SQLite 的 upsert：主键冲突就更新，不冲突就插。"""
    if not rows:
        return
    stmt = sqlite_insert(SecurityIndustry).values(rows)
    db.execute(
        stmt.on_conflict_do_update(
            index_elements=["market", "code"],
            set_={
                "level1": stmt.excluded.level1,
                "level2": stmt.excluded.level2,
                "level3": stmt.excluded.level3,
                "source": stmt.excluded.source,
                "updated_at": utcnow(),
            },
        )
    )
    db.commit()


def _fetch_with_split(codes: list[str], counters: dict[str, int]) -> dict[str, str | None]:
    """一批查不出来就把批次拆成两半各问一次。

    实测 iFinD 对 20 只一批时有约三成的批次会回空响应（同样的代码分两半问就正常），
    所以整批失败不能当成"这批票都没行业"——拆开重问比留到下一轮划算。
    """
    try:
        found = ifind.fetch_hk_industries(codes)
    except ifind.IfindError:
        if len(codes) <= 1:
            counters["unreturned"] += 1
            return {}
        mid = len(codes) // 2
        left = _fetch_with_split(codes[:mid], counters)
        right = _fetch_with_split(codes[mid:], counters)
        return {**left, **right}
    for value in found.values():
        if value:
            counters["mapped"] += 1
        else:
            counters["no_industry"] += 1
    # 响应残缺时少了几只，也要计数：不然统计里会凭空少几只，看不出漏了谁
    counters["unreturned"] += len(codes) - len(found)
    return found


def backfill_hk_industries(
    db: Session,
    *,
    refresh: bool = False,
    limit: int = 0,
    batch_size: int = hk.PROFILE_CHUNK,
    source: str = SOURCE_EASTMONEY,
) -> dict[str, object]:
    """回填港股的行业。

    默认走东财公司资料的「所属行业」（BELONG_INDUSTRY）：一次能查 25 只，
    全市场几十个请求就够，没有额度限制。代价是只有一级行业名（「软件服务」），
    没有恒生那种三级细分。

    source="ifind" 保留着拿恒生三级，但它 10 秒一次、200 次/天，
    只适合单独跑少数重点票，不能用来刷全市场。

    refresh=False（默认）：只补没落库的，用于日常增量。
    refresh=True：全部重刷，用于一次性建库。
    """
    universe = hk_universe_codes(db)
    known = set() if refresh else stored_codes(db)
    pending = [code for code in universe if code not in known]
    if limit > 0:
        pending = pending[:limit]
    counters = {"mapped": 0, "no_industry": 0, "unreturned": 0}
    stats: dict[str, object] = {
        "universe": len(universe),
        "pending": len(pending),
        "batches": 0,
        "mapped": 0,
        "no_industry": 0,
        "unreturned": 0,
        "stopped": "",
    }
    if not pending:
        return stats
    for start in range(0, len(pending), batch_size):
        chunk = pending[start:start + batch_size]
        if source == SOURCE_IFIND:
            if ifind.daily_remaining() <= 0:
                stats["stopped"] = "今日额度用完"
                logger.warning("港股行业回填停在额度上限：%s", stats)
                break
            industries = _fetch_with_split(chunk, counters)
            batch_source = SOURCE_IFIND
        else:
            found = hk.hk_company_profiles(chunk)
            counters["mapped"] += len(found)
            # 一批里没回来的算「没查着」，留着下一轮再补，不写成没有行业
            counters["unreturned"] += len(chunk) - len(found)
            industries = dict(found)
            batch_source = SOURCE_EASTMONEY
        rows = [
            {
                "market": MARKET_HK,
                "code": code,
                "level1": industries[code],
                "level2": None,
                "level3": None,
                "source": batch_source,
            }
            for code in chunk
            # 没回应的代码不落库：留着下一轮再查，别把"没查着"写成"没有行业"
            if code in industries
        ]
        _upsert(db, rows)
        stats["batches"] = int(stats["batches"]) + 1
    for key, value in counters.items():
        stats[key] = value
    logger.info("港股行业回填：%s", stats)
    return stats


def sync_hk_industries() -> dict[str, object]:
    """给调度器用：只补没落库的（新上市港股）。

    通常 0~几只，1 次调用；没有新股就一次都不调。
    """
    init_db()
    db = SessionLocal()
    try:
        return backfill_hk_industries(db)
    except Exception:  # noqa: BLE001 - 定时任务不该把调度器带崩
        logger.warning("港股行业增量同步失败", exc_info=True)
        return {"error": "同步失败"}
    finally:
        db.close()


def hk_industry_stats(db: Session) -> dict[str, object]:
    """落库情况：总数、有多少没归类、各行业多少只。"""
    total = int(
        db.scalar(
            select(func.count(SecurityIndustry.code)).where(
                SecurityIndustry.market == MARKET_HK
            )
        )
        or 0
    )
    missing = int(
        db.scalar(
            select(func.count(SecurityIndustry.code)).where(
                SecurityIndustry.market == MARKET_HK,
                SecurityIndustry.level1.is_(None),
            )
        )
        or 0
    )
    rows = db.execute(
        select(SecurityIndustry.level1, func.count(SecurityIndustry.code))
        .where(SecurityIndustry.market == MARKET_HK)
        .group_by(SecurityIndustry.level1)
    ).all()
    by_industry = {str(level or "（无行业）"): int(count) for level, count in rows}
    return {"total": total, "missing": missing, "by_industry": by_industry}


def sync_a_industries(db: Session) -> dict[str, object]:
    """把申万行业落库（每天一次）。

    复用 sources.industry 的缓存：那份东财数据本来就要拉（漏斗的「所处行业」列
    用的是它），这里只是把同一份结果拆成三级写进库，不额外发请求。
    """
    levels = industry.industry_levels()
    if not levels:
        return {"skipped": "行业分类没取到"}
    rows = [
        {
            "market": MARKET_A,
            "code": code,
            "level1": level1,
            "level2": level2,
            "level3": level3,
            "source": SOURCE_EASTMONEY,
        }
        for code, (level1, level2, level3) in levels.items()
    ]
    _upsert(db, rows)
    logger.info("申万行业落库 %d 只", len(rows))
    return {"rows": len(rows)}


def sync_a_industries_job() -> dict[str, object]:
    """给调度器用。

    每天一次：申万分类一年才改几次，没必要更勤；更勤也只是多打东财。
    """
    init_db()
    db = SessionLocal()
    try:
        return sync_a_industries(db)
    except Exception:  # noqa: BLE001 - 定时任务不该把调度器带崩
        logger.warning("申万行业同步失败", exc_info=True)
        return {"error": "同步失败"}
    finally:
        db.close()


def _member_codes(db: Session, market: str, level1: str, level2: str = "") -> list[str]:
    """赛道成分股：行业表 ∩ 在市标的池。

    行业表是历史快照，里面留着已退市、没进池子的票（A 股这类有 2381 行）。
    不跟标的池取交集，"成分股 N 只"就会虚高，表格里也会多出永远拉不到指标的票。
    """
    conditions = [
        SecurityIndustry.market == market,
        SecurityIndustry.level1 == level1,
    ]
    if level2:
        conditions.append(SecurityIndustry.level2 == level2)
    rows = db.execute(
        select(SecurityIndustry.code)
        .select_from(SecurityIndustry)
        .join(
            SecurityUniverse,
            and_(
                SecurityUniverse.code == SecurityIndustry.code,
                SecurityUniverse.market == SecurityIndustry.market,
            ),
        )
        .where(*conditions, *_universe_conditions(market))
    ).all()
    return [str(code) for (code,) in rows]


def industry_catalog(db: Session, market: str) -> dict[str, object]:
    """行业清单：有哪些赛道、各有多少成分股、覆盖率多少。

    港股恒生行业还没回填完时，"没落库的只数" 必须显示出来：不然用户会以为
    某个赛道只有这么多票，实际是有一批还没归类。
    """
    rows = db.execute(
        select(
            SecurityIndustry.level1,
            SecurityIndustry.level2,
            func.count(SecurityIndustry.code),
        )
        .select_from(SecurityIndustry)
        .join(
            SecurityUniverse,
            and_(
                SecurityUniverse.code == SecurityIndustry.code,
                SecurityUniverse.market == SecurityIndustry.market,
            ),
        )
        .where(SecurityIndustry.market == market, *_universe_conditions(market))
        .group_by(SecurityIndustry.level1, SecurityIndustry.level2)
    ).all()
    items = [
        {
            "level1": str(level1 or ""),
            "level2": str(level2 or ""),
            "count": int(count),
        }
        for level1, level2, count in rows
    ]
    items.sort(key=lambda item: (-item["count"], item["level1"], item["level2"]))
    conditions = _universe_conditions(market)
    universe = int(
        db.scalar(select(func.count(SecurityUniverse.code)).where(*conditions)) or 0
    )
    # mapped 要按标的池算，不是按表行数：表里还留着已退市、没进池子的票，
    # 拿表行数当覆盖会出现"归类的比在市的还多"这种看不懂的数。
    mapped = int(
        db.scalar(
            select(func.count(SecurityUniverse.code))
            .select_from(SecurityUniverse)
            .join(
                SecurityIndustry,
                and_(
                    SecurityIndustry.code == SecurityUniverse.code,
                    SecurityIndustry.market == market,
                ),
            )
            .where(*conditions)
        )
        or 0
    )
    return {
        "market": market,
        "items": items,
        "coverage": {
            "universe": universe,
            "mapped": mapped,
            "pending": max(0, universe - mapped),
        },
    }


def _universe_conditions(market: str) -> list[Any]:
    """标的池里"在市且有行业口径"的只数条件。

    A 股池子里还有 ETF 和 B 股，它们没有申万行业，不算进覆盖率。
    """
    conditions: list[Any] = [
        SecurityUniverse.market == market,
        SecurityUniverse.is_active.is_(True),
    ]
    if market == MARKET_A:
        conditions.append(~SecurityUniverse.industry.in_(("ETF", "B股")))
    return conditions


# 候选池的列：全是面板里已经有的指标，不新造口径
CANDIDATE_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("code", "代码", ""),
    ("name", "名称", ""),
    ("price", "现价", ""),
    ("pe_percentile_3y", "PE三年分位", "%"),
    ("pb_percentile_3y", "PB三年分位", "%"),
    ("roe_trend_3y", "ROE三年变化", "个百分点"),
)


def candidate_pool(
    db: Session,
    market: str,
    level1: str,
    level2: str = "",
    limit: int = 800,
) -> dict[str, object]:
    """候选池：赛道成分股 ∩ 面板现有指标。

    面板没拉好就回 building，并顺手起一次后台构建：A股首次建面板要一分多钟，
    不能让这个接口同步硬拉。
    """
    members = _member_codes(db, market, level1, level2)
    if not members:
        return {"status": "empty", "members": 0, "columns": [], "rows": []}
    panel = current_panel(market)
    if panel is None:
        start_panel_build(market=market)
        return {"status": "building", "members": len(members), "columns": [], "rows": []}

    frame, _meta = panel
    code_col = "code" if "code" in frame.columns else "股票代码"
    name_col = "name" if "name" in frame.columns else "股票简称"
    columns = [
        {"key": key, "label": label, "unit": unit}
        for key, label, unit in CANDIDATE_COLUMNS
        if key in frame.columns or key in (code_col, name_col)
    ]
    subset = frame[frame[code_col].astype(str).isin(members)]
    if "pe_percentile_3y" in subset.columns:
        subset = subset.sort_values("pe_percentile_3y", na_position="last")
    rows = []
    for _, row in subset.head(limit).iterrows():
        entry: dict[str, object] = {}
        for key, _label, _unit in CANDIDATE_COLUMNS:
            source_key = key
            if key == "code":
                source_key = code_col
            elif key == "name":
                source_key = name_col
            if source_key not in subset.columns:
                continue
            value = row[source_key]
            if value is None or (isinstance(value, float) and value != value):
                entry[key] = None
            elif hasattr(value, "item"):
                entry[key] = value.item()
            else:
                entry[key] = value
        rows.append(entry)
    return {
        "status": "ready",
        "market": market,
        "level1": level1,
        "level2": level2,
        "members": len(members),
        "columns": columns,
        "rows": rows,
    }

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="行业归属回填")
    parser.add_argument(
        "command",
        choices=["hk-backfill", "hk-stats", "a-sync", "catalog", "candidates"],
    )
    parser.add_argument("--refresh", action="store_true", help="重刷全部（默认只补没落库的）")
    parser.add_argument("--limit", type=int, default=0, help="最多处理多少只（0 = 不限）")
    parser.add_argument("--market", default="A", choices=["A", "HK"], help="市场")
    parser.add_argument("--level1", default="", help="赛道（catalog/candidates 用）")
    parser.add_argument("--level2", default="", help="二级赛道（candidates 用）")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    init_db()
    db = SessionLocal()
    try:
        if args.command == "hk-stats":
            print(hk_industry_stats(db))
            return 0
        if args.command == "a-sync":
            print(sync_a_industries(db))
            return 0
        if args.command == "catalog":
            print(industry_catalog(db, args.market))
            return 0
        if args.command == "candidates":
            if not args.level1:
                print("要指定 --level1")
                return 1
            print(candidate_pool(db, args.market, args.level1, args.level2, args.limit))
            return 0
        stats = backfill_hk_industries(db, refresh=args.refresh, limit=args.limit)
        print(stats)
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
