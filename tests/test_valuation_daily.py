"""iFinD 日频估值的测试：切窗、列序、非交易日、整段替换。

最容易写假的四处：
- 列序：同一组指标换个时间问，PE/PB 会换位置，按位置取数会静默张冠李戴；
- 非交易日：iFinD 会回上一交易日的结转值，不剔掉就等于给同一水平加了三次权；
- 缺值：取不到必须是 None，落成 0 会把分位数直接压到最低那一档；
- 写入：同一只票只能有一套口径，后写的短序列不能留下前一次的尾巴。
"""

from __future__ import annotations

import json
from datetime import date

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import valuation_daily
from stock_agent.database import Base, JudgmentSnapshot, ValuationDaily
from stock_agent.sources import ifind


def _factory() -> sessionmaker:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _result(answer: str) -> dict:
    payload = json.dumps({"code": 1, "data": {"answer": answer}}, ensure_ascii=False)
    return {"content": [{"type": "text", "text": payload}]}


def _table(header: str, rows: list[str]) -> str:
    return "\n".join([header, "|---|---|---|---|---|"] + rows)


# ---------------- 切窗 ----------------

def test_chunk_months_covers_range_without_gap():
    chunks = ifind.chunk_months(date(2023, 12, 1), date(2024, 7, 31), 4)
    assert chunks == [
        (date(2023, 12, 1), date(2024, 3, 31)),
        (date(2024, 4, 1), date(2024, 7, 31)),
    ]


def test_chunk_months_is_contiguous():
    chunks = ifind.chunk_months(date(2023, 12, 1), date(2026, 12, 13), 4)
    for earlier, later in zip(chunks, chunks[1:], strict=False):
        assert (earlier[1].toordinal() + 1) == later[0].toordinal()
    assert chunks[0][0] == date(2023, 12, 1)
    assert chunks[-1][1] == date(2026, 12, 13)


def test_default_chunk_stays_under_row_cap():
    # 上限是 100 个自然日：3 个月最多 92 天。改成 4 个月就会静默抽稀
    assert ifind.DAILY_CHUNK_MONTHS == 3
    for lower, upper in ifind.chunk_months(date(2024, 1, 1), date(2026, 12, 31)):
        assert (upper - lower).days + 1 <= 100


def test_chunk_months_clamps_to_end():
    assert ifind.chunk_months(date(2023, 12, 1), date(2023, 12, 10), 4) == [
        (date(2023, 12, 1), date(2023, 12, 10))
    ]


def test_chunk_months_rejects_backwards_range():
    assert ifind.chunk_months(date(2024, 1, 2), date(2024, 1, 1), 4) == []


# ---------------- 代码映射 ----------------

@pytest.mark.parametrize(
    "market,code,expected",
    [
        ("HK", "00696", "0696.HK"),
        ("HK", "01113", "1113.HK"),
        ("HK", "00700", "0700.HK"),
        ("A", "600887", "600887.SH"),
        ("A", "000001", "000001.SZ"),
        ("A", "300033", "300033.SZ"),
        ("A", "830799", "830799.BJ"),
        ("A", "60088", ""),
        ("A", "", ""),
    ],
)
def test_ifind_code(market, code, expected):
    assert ifind.ifind_code(market, code) == expected


# ---------------- 解析 ----------------

def test_parses_pe_and_pb_by_header_not_position():
    # 同一天同一只票，PE/PB 两列换个顺序回来；按位置取数会把 0.94 当成 PE
    answer = _table(
        "|证券代码|日期|市净率PB(MRQ)|市盈率PE(TTM)|",
        ["|0696.HK|20261211|0.9407|9.7082|"],
    )
    rows = ifind.daily_valuation_rows(_result(answer))
    assert rows == [("20261211", 9.7082, 0.9407)]


def test_drops_weekend_rows():
    # 913 行里 262 行是周末结转，按日期剔掉最确定
    answer = _table(
        "|证券代码|日期|市盈率PE(TTM)|市净率PB(MRQ)|",
        [
            "|0696.HK|20261213|9.7082|0.9414|",  # 周日
            "|0696.HK|20261212|9.7082|0.9414|",  # 周六
            "|0696.HK|20261211|9.7082|0.9414|",  # 周五
            "|0696.HK|20261210|9.6873|0.9394|",  # 周四
        ],
    )
    rows = ifind.daily_valuation_rows(_result(answer))
    assert [row[0] for row in rows] == ["20261211", "20261210"]


def test_drops_carried_forward_non_trading_days():
    # 20260703–0705 是周末/假期结转，成交量 0；留着等于给同一水平加三次权
    answer = _table(
        "|证券代码|日期|市盈率PE(TTM)|市净率PB(MRQ)|成交量|",
        [
            "|0696.HK|20260706|9.2632|0.8351|12000|",
            "|0696.HK|20260705|9.1397|0.824|0|",
            "|0696.HK|20260704|9.1397|0.824|0|",
            "|0696.HK|20260702|9.207|0.8301|9800|",
        ],
    )
    rows = ifind.daily_valuation_rows(_result(answer))
    assert [row[0] for row in rows] == ["20260706", "20260702"]


def test_pb_missing_is_kept_as_none_so_caller_can_retry():
    # 一次问两个指标时 PB 列会整段不见；解析层不能把缺失当 0，交给上层判断要不要补问
    answer = _table(
        "|证券代码|日期|市盈率PE(TTM)|",
        ["|0696.HK|20260707|9.2632|", "|0696.HK|20260706|9.1397|"],
    )
    rows = ifind.daily_valuation_rows(_result(answer))
    assert [row[2] for row in rows] == [None, None]


@pytest.mark.parametrize("raw", ["-", "--", "", "—", "null", "None", "abc"])
def test_missing_values_are_none_not_zero(raw):
    assert ifind._to_float(raw) is None


def test_numeric_value_is_kept():
    assert ifind._to_float("1,234.5") == 1234.5


def test_no_table_returns_empty():
    assert ifind.daily_valuation_rows(_result("iFinD 没查到")) == []


# ---------------- 落库 ----------------

def test_store_replaces_instead_of_appending():
    factory = _factory()
    with factory() as db:
        valuation_daily.store(
            db, "HK", "00696", [("20260101", 10.0, 1.0), ("20260102", 11.0, 1.1)]
        )
        db.commit()
        valuation_daily.store(db, "HK", "00696", [("20260101", 9.0, 0.9)])
        db.commit()
        kept = db.execute(
            select(ValuationDaily.date, ValuationDaily.pe).where(
                ValuationDaily.code == "00696"
            )
        ).all()
    assert kept == [("20260101", 9.0)]


def test_store_does_not_touch_other_codes():
    factory = _factory()
    with factory() as db:
        valuation_daily.store(db, "HK", "00696", [("20260101", 10.0, 1.0)])
        valuation_daily.store(db, "HK", "00001", [("20260101", 20.0, 2.0)])
        db.commit()
        valuation_daily.store(db, "HK", "00696", [("20260101", 9.0, 0.9)])
        db.commit()
        rows = db.execute(select(ValuationDaily.code, ValuationDaily.pe)).all()
    assert sorted(rows) == [("00001", 20.0), ("00696", 9.0)]


# ---------------- 样本口径 ----------------

def _snap(market, code, day, action, source):
    return JudgmentSnapshot(
        market=market,
        code=code,
        name=code,
        event_date=day,
        action=action,
        features_source=source,
        features_json="{}",
    )


def test_buy_codes_reuses_evidence_caliber():
    factory = _factory()
    with factory() as db:
        db.add_all(
            [
                _snap("HK", "00696", "2026-03-26", "buy", "backfill_valuation"),
                _snap("HK", "00696", "2026-07-02", "buy", "backfill_valuation"),
                _snap("HK", "00001", "2026-11-24", "buy", "backfill_valuation"),
                # 卖出不算买过；今天的面板数也不是买入时点
                _snap("HK", "01113", "2025-12-04", "sell", "backfill_valuation"),
                _snap("HK", "06862", "2026-07-03", "buy", "backfill_today"),
            ]
        )
        db.commit()
        codes = valuation_daily.buy_codes(db, "HK")
    assert sorted(codes) == ["00001", "00696"]
