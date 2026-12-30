"""把港股的日频 PE / PB 从百度股市通补进 valuation_daily。

为什么换成日频全市场：分位是「同跟自己比」，样本越多越稳；周频三年 156 个点，
日频三年 700 多个点。原来的顾虑是「全市场日频四百多万行，库撑不住」——
换成百度（去重后只留真交易日）实测约 186 万行 / 100 MB，能接受。

为什么是百度而不是 iFinD：iFinD 10 秒一次、200 次/天，两千多只港股跑不动；
百度 0.14 秒一只、无额度，全市场六分钟跑完。详见 sources/baidu.py 里的接口实情。

为什么不再自己算（收盘价 ÷ EPS）：东财港股 F10 的 EPS 是人民币归一化的，
价格却是港元，相除分子分母不同币种，PE 会高出约 15%。百度给的是它自己算好的
单一口径序列，没有这个问题，也就不再需要币种登记表和中间价折算。

用法：

    python -m stock_agent.valuation_daily                # 全市场港股，整段替换
    python -m stock_agent.valuation_daily --code 00696   # 只跑一只，先验证
    python -m stock_agent.valuation_daily --only-bought  # 只跑买过的票（旧行为）
"""

from __future__ import annotations

import argparse
import logging

from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from stock_agent import evidence
from stock_agent.database import (
    SecurityUniverse,
    SessionLocal,
    ValuationDaily,
    bind_owner_scope,
    init_db,
)
from stock_agent.sources import baidu, hk

logger = logging.getLogger(__name__)

# 证据层算分位用的就是三年，补多了没用
LOOKBACK_DAYS = 365 * 3
MARKET = "HK"
# 一次 executemany 送多少行
BULK_CHUNK = 5000


def buy_codes(db, market: str) -> list[str]:
    """买过的票，同一只只算一次。

    直接复用证据层的取数口径，避免这里和 evidence.py 各写一套 —— 两边一旦
    不一致，「补的票」和「算分位的票」就不是同一批，出了问题查不出来。
    """
    return [row.code for row in evidence.deduped_buy_rows(db, market, evidence.BUY_SOURCES)]


def universe_codes(db) -> list[str]:
    """港股全市场代码。优先用库里的股票池，空了再问新浪要一次。"""
    rows = db.execute(
        select(SecurityUniverse.code).where(SecurityUniverse.market == MARKET)
    ).scalars().all()
    codes = sorted({str(code).zfill(5) for code in rows if code})
    if codes:
        return codes
    frame = hk.hk_universe()
    return sorted({str(code).zfill(5) for code in frame["code"] if code})


def fetch(code: str) -> list[tuple[str, float | None, float | None]]:
    """一只港股的 (日期, PE, PB)。日期已经压成真交易日。"""
    return baidu.hk_series(code)


def store(db, market: str, code: str, rows) -> int:
    """整段先删后插。

    同一只票的序列只允许来自一套口径。中途失败时宁可这只票整段重来，
    也不要让新抓的半段和旧的半段拼在一起 —— 拼出来的分位数看不出问题，但它是错的。
    这条在换源时尤其要紧：库里原来躺着 iFinD 和自算两套口径的旧行。
    """
    db.execute(
        delete(ValuationDaily).where(
            ValuationDaily.market == market, ValuationDaily.code == code
        )
    )
    if not rows:
        return 0
    payload = [
        {"market": market, "code": code, "date": day, "pe": pe, "pb": pb}
        for day, pe, pb in rows
        if day
    ]
    for start in range(0, len(payload), BULK_CHUNK):
        db.execute(sqlite_insert(ValuationDaily), payload[start : start + BULK_CHUNK])
    return len(payload)


def upsert(db, market: str, code: str, rows) -> int:
    """增量写：已有的日期更新，没有的补上。每日刷新用这条。

    每日刷新全市场要写一百多万行，整段先删后插会让库文件反复涨落；
    而换源那一次已经用 store() 整段替换过了，之后不会再有混口径的问题。
    """
    if not rows:
        return 0
    payload = [
        {"market": market, "code": code, "date": day, "pe": pe, "pb": pb}
        for day, pe, pb in rows
        if day
    ]
    statement = sqlite_insert(ValuationDaily)
    statement = statement.on_conflict_do_update(
        index_elements=["market", "code", "date"],
        set_={"pe": statement.excluded.pe, "pb": statement.excluded.pb},
    )
    for start in range(0, len(payload), BULK_CHUNK):
        db.execute(statement, payload[start : start + BULK_CHUNK])
    return len(payload)


def coverage(db, market: str, code: str) -> tuple[int, str | None, str | None]:
    rows = db.execute(
        select(ValuationDaily.date)
        .where(ValuationDaily.market == market, ValuationDaily.code == code)
        .order_by(ValuationDaily.date)
    ).scalars().all()
    if not rows:
        return 0, None, None
    return len(rows), rows[0], rows[-1]


def backfill(
    only_code: str | None = None,
    only_bought: bool = False,
    workers: int = baidu.WORKERS,
    replace: bool = True,
) -> dict:
    """把港股日频 PE/PB 灌进 valuation_daily。

    replace=True 时整段替换（换源那一次必须用它，清掉旧口径的行）；
    日常刷新用 replace=False 走增量。
    """
    init_db()
    summary: dict = {
        "market": MARKET,
        "codes": 0,
        "written": 0,
        "failed": [],
        "points": {},
    }
    with SessionLocal() as db:
        # 个人数据（买过的票）在批 1 统一按主人作用域读取，和别的个人后台任务一致
        bind_owner_scope(db)
        codes = buy_codes(db, MARKET) if only_bought else universe_codes(db)
        if only_code:
            codes = [code for code in codes if code == only_code] or [only_code]

        def progress(done: int, total: int) -> None:
            if done % 200 == 0 or done == total:
                logger.info("港股日频估值 %d/%d", done, total)

        ok, failed = baidu.fetch_many(codes, workers=workers, progress=progress)
        summary["codes"] = len(codes)
        summary["failed"] = [{"code": code, "error": err} for code, err in failed.items()]

        write = store if replace else upsert
        for index, (code, rows) in enumerate(sorted(ok.items()), start=1):
            written = write(db, MARKET, code, rows)
            summary["written"] += written
            summary["points"][code] = len(rows)
            if index % 200 == 0:
                db.commit()
        db.commit()
        # 分位是从这张表算的：灌完必须重算，否则页面上还是旧口径的分位数。
        # 当前值也要单独写一次 —— 它不进样本，由序列最后一点决定。
        from stock_agent.valuation import _recompute, sync_hk_current

        summary["as_of"] = sync_hk_current(db, ok)
        summary["metrics"] = _recompute(db, MARKET)
        db.commit()
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="补港股日频 PE/PB（百度口径）")
    parser.add_argument("--code", help="只跑这一只，用来先验证")
    parser.add_argument("--only-bought", action="store_true", help="只跑买过的票")
    parser.add_argument("--incremental", action="store_true", help="增量写，不清空旧行")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    result = backfill(
        only_code=args.code, only_bought=args.only_bought, replace=not args.incremental
    )
    print({k: v for k, v in result.items() if k != "points"})


if __name__ == "__main__":
    main()
