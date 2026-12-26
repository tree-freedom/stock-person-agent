"""港股行业回填的口径锁：代码映射、缺失存 NULL、续跑不重复花钱。

默认口径是东财一级（BELONG_INDUSTRY），iFinD 恒生三级那条路也留着并在下面锁住。
这里不联网：外部调用用假数据替掉，数据库用内存 SQLite。
"""

from __future__ import annotations

from json import dumps as _dumps

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from stock_agent import industry_data
from stock_agent.database import Base, SecurityIndustry, SecurityUniverse
from stock_agent.industry_data import (
    SOURCE_IFIND,
    backfill_hk_industries,
    hk_industry_stats,
)
from stock_agent.sources import hk, ifind


def _session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _universe(db, codes):
    for code in codes:
        db.add(
            SecurityUniverse(
                market="HK",
                code=code,
                symbol=f"{code}.HK",
                name=f"公司{code}",
                industry="未知",
                is_active=True,
            )
        )
    db.commit()


def test_hk_ifind_code():
    assert ifind.hk_ifind_code("00700") == "0700.HK"
    assert ifind.hk_ifind_code("700") == "0700.HK"
    assert ifind.hk_ifind_code("00001") == "0001.HK"
    assert ifind.hk_ifind_code("") == ""
    assert ifind.normalize_hk_code("0700.HK") == "00700"
    assert ifind.normalize_hk_code("BYDDF.PQ") == ""


def test_fetch_hk_industries_maps_rows_and_nulls(monkeypatch):
    """三行样例：有行业的、行业为空的、只回了美股代码的。"""
    payload = {
        "code": 1,
        "data": {
            "answer": (
                "|证券代码|证券简称|所属恒生行业名称|\n"
                "|---|---|---|\n"
                "|0700.HK|腾讯控股|资讯科技业|\n\n"
                "|证券代码|证券简称|所属恒生行业名称|\n"
                "|---|---|---|\n"
                "|2338.HK|威高股份||\n\n"
                "|证券代码|证券简称|所属恒生行业名称|\n"
                "|---|---|---|\n"
                "|BYDDF.PQ|比亚迪|汽车|"
            )
        },
    }
    monkeypatch.setattr(
        ifind,
        "call",
        lambda *args, **kwargs: {
            "content": [{"type": "text", "text": _dumps(payload, ensure_ascii=False)}]
        },
    )
    result = ifind.fetch_hk_industries(["00700", "02338", "01211"])
    assert result["00700"] == "资讯科技业"
    assert result["02338"] is None, "行业是空就该是 None，不能编一个"
    assert "01211" not in result, "没回应的代码不该出现在结果里"


def test_backfill_only_fetches_missing(monkeypatch):
    """续跑：已经落过的不再查，省额度。"""
    db = _session()
    _universe(db, ["00700", "02338", "01211"])
    db.add(SecurityIndustry(market="HK", code="01211", level1="综合企业", source="ifind"))
    db.commit()

    calls = []

    def fake_fetch(codes):
        calls.append(list(codes))
        return {code: ("资讯科技业" if code == "00700" else None) for code in codes}

    monkeypatch.setattr(ifind, "fetch_hk_industries", fake_fetch)
    stats = backfill_hk_industries(db, source=SOURCE_IFIND)
    assert stats["pending"] == 2
    assert stats["batches"] == 1
    assert calls == [["00700", "02338"]]
    rows = {row.code: row.level1 for row in db.query(SecurityIndustry).all()}
    assert rows["00700"] == "资讯科技业"
    assert rows["02338"] is None, "没归类就是 NULL，不是「未知」"
    assert rows["01211"] == "综合企业"


def test_backfill_refresh_refetches_all(monkeypatch):
    db = _session()
    _universe(db, ["00700", "02338"])
    db.add(SecurityIndustry(market="HK", code="01211", level1="综合企业", source="ifind"))
    db.commit()

    calls = []

    def fake_fetch(codes):
        calls.append(list(codes))
        return {code: "金融业" for code in codes}

    monkeypatch.setattr(ifind, "fetch_hk_industries", fake_fetch)
    stats = backfill_hk_industries(db, refresh=True, source=SOURCE_IFIND)
    assert stats["pending"] == 2
    assert calls == [["00700", "02338"]]


def test_backfill_stops_at_daily_cap(monkeypatch):
    """撞到每日上限就停，不硬试。剩下的明天接着补。"""
    db = _session()
    _universe(db, ["00700", "02338"])

    called = []
    monkeypatch.setattr(ifind, "daily_remaining", lambda: 0)
    monkeypatch.setattr(
        ifind,
        "fetch_hk_industries",
        lambda codes: called.append(codes) or {},
    )
    stats = backfill_hk_industries(db, source=SOURCE_IFIND)
    assert stats["batches"] == 0
    assert called == []
    assert "额度" in str(stats["stopped"])


def test_stats_separates_missing_from_named(monkeypatch):
    db = _session()
    db.add(SecurityIndustry(market="HK", code="00700", level1="资讯科技业", source="ifind"))
    db.add(SecurityIndustry(market="HK", code="02338", level1=None, source="ifind"))
    db.commit()
    stats = hk_industry_stats(db)
    assert stats["total"] == 2
    assert stats["missing"] == 1
    assert stats["by_industry"]["资讯科技业"] == 1
    assert stats["by_industry"]["（无行业）"] == 1


def test_fetch_hk_industries_raises_on_empty_response(monkeypatch):
    """整批一行都没回 = 这次查询没成，不能当成"这批票都没行业"。"""
    payload = {"code": 1, "data": {"answer": "查询结果为空"}}
    monkeypatch.setattr(
        ifind,
        "call",
        lambda *args, **kwargs: {
            "content": [{"type": "text", "text": _dumps(payload, ensure_ascii=False)}]
        },
    )
    with pytest.raises(ifind.IfindError):
        ifind.fetch_hk_industries(["00700", "02338"])


def test_backfill_splits_a_failing_batch(monkeypatch):
    """整批查不出来就拆成两半重问，别把整批标成未归类。"""
    db = _session()
    _universe(db, ["00700", "02338", "01211", "00005"])

    def fake_fetch(codes):
        if len(codes) > 2:
            raise ifind.IfindError("iFinD 对这一批没有返回任何行")
        return {code: "金融业" for code in codes}

    monkeypatch.setattr(ifind, "fetch_hk_industries", fake_fetch)
    stats = backfill_hk_industries(db, batch_size=4, source=SOURCE_IFIND)
    assert stats["mapped"] == 4
    rows = {row.code: row.level1 for row in db.query(SecurityIndustry).all()}
    assert rows == {
        "00700": "金融业",
        "02338": "金融业",
        "01211": "金融业",
        "00005": "金融业",
    }


def test_backfill_leaves_unanswered_codes_out(monkeypatch):
    """一只都查不着的代码就不落库，留给下一轮再查。"""
    db = _session()
    _universe(db, ["00700", "02338"])

    def fake_fetch(codes):
        if "00700" in codes:
            raise ifind.IfindError("空响应")
        return {code: "金融业" for code in codes}

    monkeypatch.setattr(ifind, "fetch_hk_industries", fake_fetch)
    stats = backfill_hk_industries(db, batch_size=2, source=SOURCE_IFIND)
    rows = {row.code: row.level1 for row in db.query(SecurityIndustry).all()}
    assert "00700" not in rows, "没查着的代码不该被写成没行业"
    assert rows["02338"] == "金融业"
    assert stats["unreturned"] == 1, "没回应的也要计数，否则统计里会凭空少几只"


def test_backfill_defaults_to_eastmoney(monkeypatch):
    """默认走东财公司资料：一次查一批，没有额度闸门。"""
    db = _session()
    _universe(db, ["00700", "02338"])
    calls: list[list[str]] = []

    def fake_profiles(codes):
        calls.append(list(codes))
        return {code: "软件服务" for code in codes}

    monkeypatch.setattr(hk, "hk_company_profiles", fake_profiles)
    stats = backfill_hk_industries(db, batch_size=25)
    rows = {row.code: (row.level1, row.source) for row in db.query(SecurityIndustry).all()}
    assert rows == {
        "00700": ("软件服务", "eastmoney"),
        "02338": ("软件服务", "eastmoney"),
    }
    assert calls == [["00700", "02338"]]
    assert stats["mapped"] == 2


def test_backfill_counts_eastmoney_misses(monkeypatch):
    """东财没回来的票不落库，但要计入 unreturned，别让统计里凭空少几只。"""
    db = _session()
    _universe(db, ["00700", "02338"])
    monkeypatch.setattr(hk, "hk_company_profiles", lambda codes: {"00700": "软件服务"})
    stats = backfill_hk_industries(db, batch_size=25)
    rows = {row.code: row.level1 for row in db.query(SecurityIndustry).all()}
    assert rows == {"00700": "软件服务"}
    assert stats["unreturned"] == 1


def test_candidate_pool_excludes_codes_outside_universe(monkeypatch):
    """行业表里已退市的票不算成分股：拉不到指标，计数也不该算它。"""
    db = _session()
    db.add(SecurityIndustry(market="A", code="600519", level1="食品饮料", source="eastmoney"))
    db.add(SecurityIndustry(market="A", code="000001", level1="食品饮料", source="eastmoney"))
    _a_universe(db, ["600519"])
    frame = pd.DataFrame(
        [
            {
                "code": "600519",
                "name": "贵州茅台",
                "price": 1542.0,
                "pe_percentile_3y": 0.5,
                "pb_percentile_3y": 1.2,
                "roe_trend_3y": -0.3,
            }
        ]
    )
    monkeypatch.setattr(industry_data, "current_panel", lambda market: (frame, {}))
    pool = industry_data.candidate_pool(db, "A", "食品饮料")
    assert pool["members"] == 1
    assert [row["code"] for row in pool["rows"]] == ["600519"]


def test_catalog_reports_coverage():
    """行业清单要说出"还有多少只没归类"，不然用户会以为赛道就这么大。"""
    db = _session()
    _universe(db, ["00700", "02338", "01211"])
    db.add(SecurityIndustry(market="HK", code="00700", level1="资讯科技业", source="ifind"))
    # 已退市、没进标的池的票：不算成分股
    db.add(SecurityIndustry(market="HK", code="09999", level1="资讯科技业", source="ifind"))
    db.commit()
    catalog = industry_data.industry_catalog(db, "HK")
    assert catalog["coverage"] == {"universe": 3, "mapped": 1, "pending": 2}
    assert catalog["items"][0]["level1"] == "资讯科技业"
    assert catalog["items"][0]["count"] == 1


def _a_universe(db, codes):
    for code in codes:
        db.add(
            SecurityUniverse(
                market="A",
                code=code,
                symbol=code,
                name=f"公司{code}",
                industry="未知",
                is_active=True,
            )
        )
    db.commit()


def test_candidate_pool_joins_industry_with_panel(monkeypatch):
    """候选池 = 赛道成分股 ∩ 面板现有指标，按 PE 三年分位从低到高排。"""
    db = _session()
    db.add(SecurityIndustry(market="A", code="600519", level1="食品饮料", source="eastmoney"))
    db.add(SecurityIndustry(market="A", code="000807", level1="有色金属", source="eastmoney"))
    _a_universe(db, ["600519", "000807"])

    frame = pd.DataFrame(
        [
            {
                "code": "600519",
                "name": "贵州茅台",
                "price": 1542.0,
                "pe_percentile_3y": 0.5,
                "pb_percentile_3y": 1.2,
                "roe_trend_3y": -0.3,
            },
            {
                "code": "000807",
                "name": "云铝股份",
                "price": 20.0,
                "pe_percentile_3y": 0.0,
                "pb_percentile_3y": 0.7,
                "roe_trend_3y": 2.1,
            },
        ]
    )
    monkeypatch.setattr(industry_data, "current_panel", lambda market: (frame, {}))
    pool = industry_data.candidate_pool(db, "A", "食品饮料")
    assert pool["status"] == "ready"
    assert pool["members"] == 1
    assert [row["code"] for row in pool["rows"]] == ["600519"]
    assert pool["rows"][0]["name"] == "贵州茅台"


def test_candidate_pool_waits_for_panel(monkeypatch):
    """面板没拉好就回 building，不能同步硬拉（A股首次建面板要一分多钟）。"""
    db = _session()
    db.add(SecurityIndustry(market="A", code="600519", level1="食品饮料", source="eastmoney"))
    _a_universe(db, ["600519"])
    started = []
    monkeypatch.setattr(industry_data, "current_panel", lambda market: None)
    monkeypatch.setattr(
        industry_data,
        "start_panel_build",
        lambda market: started.append(market) or {},
    )
    pool = industry_data.candidate_pool(db, "A", "食品饮料")
    assert pool["status"] == "building"
    assert pool["members"] == 1
    assert started == ["A"]
