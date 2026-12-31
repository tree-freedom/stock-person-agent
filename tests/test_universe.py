import pandas as pd
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from stock_agent import universe
from stock_agent.database import Base, SecurityUniverse
from stock_agent.models import SecurityCandidate


def _session() -> Session:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _row(market: str, code: str, symbol: str, name: str, industry: str = "未知") -> dict[str, str]:
    return {
        "market": market,
        "code": code,
        "symbol": symbol,
        "name": name,
        "industry": industry,
    }


def _seed(session: Session) -> None:
    rows = [
        _row("A", "600519", "600519.SH", "贵州茅台", "食品饮料"),
        _row("A", "600036", "600036.SH", "招商银行", "银行"),
        _row("A", "000001", "000001.SZ", "平安银行", "银行"),
        _row("HK", "00700", "00700.HK", "腾讯控股", "互联网"),
    ]
    for row in rows:
        session.add(
            SecurityUniverse(
                market=row["market"],
                code=row["code"],
                symbol=row["symbol"],
                name=row["name"],
                industry=row["industry"],
                pinyin=universe.pinyin_initials(row["name"]),
                is_active=True,
            )
        )
    session.commit()


def test_search_ranks_exact_code_first() -> None:
    session = _session()
    _seed(session)
    items = universe.search_universe(session, "600519")
    assert items and items[0]["symbol"] == "600519.SH"


def test_search_matches_name_and_strips_suffix() -> None:
    session = _session()
    _seed(session)
    assert universe.search_universe(session, "茅台")[0]["code"] == "600519"
    assert universe.search_universe(session, "600036.SH")[0]["code"] == "600036"
    assert universe.search_universe(session, "0700")[0]["code"] == "00700"


def test_search_returns_empty_for_unknown_code() -> None:
    session = _session()
    _seed(session)
    assert universe.search_universe(session, "999999") == []


def test_inactive_symbol_is_not_searchable() -> None:
    session = _session()
    _seed(session)
    target = session.scalar(select(SecurityUniverse).where(SecurityUniverse.code == "600519"))
    target.is_active = False
    session.commit()
    assert universe.search_universe(session, "600519") == []


def test_lookup_rejects_fabricated_candidate() -> None:
    """池子为空时退回实时解析，但名字等于代码的构造候选必须被拒——这就是「标的必须存在」。"""
    session = _session()
    fabricated = SecurityCandidate(
        market="A", code="123456", symbol="123456.SZ", name="123456"
    )
    verified = SecurityCandidate(
        market="A", code="600519", symbol="600519.SH", name="贵州茅台", industry="食品饮料"
    )
    original = universe.resolve_security
    universe.resolve_security = lambda _q: [fabricated, verified]  # type: ignore[assignment]
    try:
        items = universe.lookup(session, "123456")
    finally:
        universe.resolve_security = original  # type: ignore[assignment]
    assert [item["code"] for item in items] == ["600519"]


def test_sync_deactivates_delisted_symbol(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _session()
    monkeypatch.setattr(
        universe,
        "_a_share_rows",
        lambda: [_row("A", "600519", "600519.SH", "贵州茅台", "食品饮料")],
    )
    monkeypatch.setattr(universe, "_etf_rows", lambda: [])
    monkeypatch.setattr(universe, "_b_rows", lambda: [])
    monkeypatch.setattr(universe, "_hk_rows", lambda: [])
    first = universe.sync_universe(session)
    assert first["added"] == 1

    monkeypatch.setattr(
        universe,
        "_a_share_rows",
        lambda: [_row("A", "000001", "000001.SZ", "平安银行", "银行")],
    )
    second = universe.sync_universe(session)
    assert second["deactivated"] == 1

    rows = {item.symbol: item for item in session.scalars(select(SecurityUniverse)).all()}
    assert rows["600519.SH"].is_active is False
    assert rows["000001.SZ"].is_active is True


def test_sync_keeps_reit_industry_from_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """REIT 现在是独立一组：行情源带来的 REIT 类行业不再被改写成「未知」。"""
    session = _session()
    monkeypatch.setattr(
        universe,
        "_a_share_rows",
        lambda: [
            _row("A", "508001", "508001.SH", "示例REIT", "REIT"),
            _row("A", "508002", "508002.SH", "示例REIT二号", "房地产投资信托"),
        ],
    )
    monkeypatch.setattr(universe, "_etf_rows", lambda: [])
    monkeypatch.setattr(universe, "_b_rows", lambda: [])
    monkeypatch.setattr(universe, "_hk_rows", lambda: [])
    monkeypatch.setattr(universe, "_reit_rows", lambda: None)
    universe.sync_universe(session)
    rows = {item.symbol: item for item in session.scalars(select(SecurityUniverse)).all()}
    assert rows["508001.SH"].industry == "REIT"
    assert rows["508002.SH"].industry == "房地产投资信托"


def test_sync_keeps_data_when_source_returns_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _session()
    monkeypatch.setattr(
        universe,
        "_a_share_rows",
        lambda: [_row("A", "600519", "600519.SH", "贵州茅台")],
    )
    monkeypatch.setattr(universe, "_etf_rows", lambda: [])
    monkeypatch.setattr(universe, "_b_rows", lambda: [])
    monkeypatch.setattr(universe, "_hk_rows", lambda: [])
    universe.sync_universe(session)

    # None 表示这次拉取失败，不能据此把已有标的全部标记退市
    monkeypatch.setattr(universe, "_a_share_rows", lambda: None)
    monkeypatch.setattr(universe, "_etf_rows", lambda: None)
    monkeypatch.setattr(universe, "_b_rows", lambda: None)
    monkeypatch.setattr(universe, "_hk_rows", lambda: None)
    summary = universe.sync_universe(session)
    assert summary["total"] == 0
    row = session.scalar(select(SecurityUniverse).where(SecurityUniverse.code == "600519"))
    assert row is not None and row.is_active is True


def test_a_share_rows_handles_prefixed_symbols(monkeypatch: pytest.MonkeyPatch) -> None:
    """新浪备源代码带 sh/sz/bj 前缀，必须能正确解析。"""
    import pandas as pd

    frame = pd.DataFrame(
        {
            "代码": ["sh600519", "sz000001", "bj920000"],
            "名称": ["贵州茅台", "平安银行", "北交所样例"],
        }
    )
    monkeypatch.setattr(universe, "fetch_a_share_listing", lambda: frame)
    rows = universe._a_share_rows()
    assert rows is not None
    assert {row["symbol"] for row in rows} == {"600519.SH", "000001.SZ", "920000.BJ"}


def test_hk_failure_does_not_deactivate_hk_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _session()
    monkeypatch.setattr(universe, "_a_share_rows", lambda: [])
    monkeypatch.setattr(universe, "_etf_rows", lambda: [])
    monkeypatch.setattr(universe, "_b_rows", lambda: [])
    monkeypatch.setattr(universe, "_hk_rows", lambda: [_row("HK", "00700", "00700.HK", "腾讯控股")])
    universe.sync_universe(session)

    monkeypatch.setattr(universe, "_hk_rows", lambda: None)
    universe.sync_universe(session)
    row = session.scalar(select(SecurityUniverse).where(SecurityUniverse.code == "00700"))
    assert row is not None and row.is_active is True


def test_hk_rows_returns_none_when_listing_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """新浪坏 JSON + 港交所名单也失败时，港股组返回 None，调用方保留旧数据。"""

    def _boom() -> pd.DataFrame:
        raise ValueError("Expecting value: line 1 column 1 (char 0)")

    monkeypatch.setattr(universe, "fetch_hk_listing", _boom)
    assert universe._hk_rows() is None


def test_hk_rows_accepts_official_english_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """官方备源只有英文名时也能进标的池（代码 / 名称列与既有口径一致）。"""
    frame = pd.DataFrame(
        {"代码": ["00005", "00700"], "名称": ["HSBC HOLDINGS", "TENCENT"]}
    )
    monkeypatch.setattr(universe, "fetch_hk_listing", lambda: frame)

    rows = universe._hk_rows()

    assert rows is not None
    assert {row["symbol"] for row in rows} == {"00005.HK", "00700.HK"}
    assert {row["name"] for row in rows} == {"HSBC HOLDINGS", "TENCENT"}


def test_hk_rows_drops_rmb_counter(monkeypatch: pytest.MonkeyPatch) -> None:
    """标的池再做一层防御过滤，人民币柜台 8xxxx 不进港股标的池。"""
    frame = pd.DataFrame(
        {
            "代码": ["00700", "80700"],
            "名称": ["腾讯控股", "腾讯控股-R"],
        }
    )
    monkeypatch.setattr(universe, "fetch_hk_listing", lambda: frame)

    rows = universe._hk_rows()

    assert rows is not None
    assert {row["symbol"] for row in rows} == {"00700.HK"}


def test_sync_continues_when_hk_source_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """港股组直接抛异常也只跳过该组，旧港股保留启用，A 股 / ETF / B 股照常刷新。"""
    session = _session()
    _seed(session)

    def _hk_boom() -> list[dict[str, str]]:
        raise RuntimeError("港股源抛异常")

    monkeypatch.setattr(
        universe,
        "_a_share_rows",
        lambda: [_row("A", "600519", "600519.SH", "贵州茅台", "食品饮料")],
    )
    monkeypatch.setattr(
        universe,
        "_etf_rows",
        lambda: [_row("A", "561580", "561580.SH", "央企红利ETF华泰柏瑞", "ETF")],
    )
    monkeypatch.setattr(
        universe,
        "_b_rows",
        lambda: [_row("A", "900905", "900905.SH", "老凤祥Ｂ", "B股")],
    )
    monkeypatch.setattr(universe, "_hk_rows", _hk_boom)

    summary = universe.sync_universe(session)

    assert summary["total"] == 3
    rows = {item.symbol: item for item in session.scalars(select(SecurityUniverse)).all()}
    assert rows["00700.HK"].is_active is True
    assert rows["00700.HK"].name == "腾讯控股"
    assert rows["600519.SH"].is_active is True
    assert rows["561580.SH"].is_active is True
    assert rows["900905.SH"].is_active is True


def test_a_share_rows_keeps_beijing_exchange(monkeypatch):
    """北交所 920 段首位是 9，曾经被当成"非 A 股"整批过滤掉，358 只标的被误标退市。"""
    frame = pd.DataFrame(
        {
            "代码": ["600519", "000001", "920985", "bj920986"],
            "名称": ["贵州茅台", "平安银行", "海泰新能", "中科美菱"],
        }
    )
    monkeypatch.setattr(universe, "fetch_a_share_listing", lambda: frame)
    rows = universe._a_share_rows()
    symbols = {row["symbol"] for row in rows}
    assert symbols == {"600519.SH", "000001.SZ", "920985.BJ", "920986.BJ"}


def test_sync_adds_etf_and_b_share_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """场内 ETF 和 B 股进池后，自选股才搜得到它们。"""
    session = _session()
    monkeypatch.setattr(universe, "_a_share_rows", lambda: [])
    monkeypatch.setattr(
        universe,
        "_etf_rows",
        lambda: [_row("A", "561580", "561580.SH", "央企红利ETF华泰柏瑞", "ETF")],
    )
    monkeypatch.setattr(
        universe, "_b_rows", lambda: [_row("A", "900905", "900905.SH", "老凤祥Ｂ", "B股")]
    )
    monkeypatch.setattr(universe, "_hk_rows", lambda: [])
    summary = universe.sync_universe(session)
    assert summary["added"] == 2

    rows = {item.symbol: item for item in session.scalars(select(SecurityUniverse)).all()}
    assert rows["561580.SH"].industry == "ETF"
    assert rows["900905.SH"].industry == "B股"
    assert rows["561580.SH"].is_active is True


def test_group_source_failure_keeps_that_group_active(monkeypatch: pytest.MonkeyPatch) -> None:
    """某组数据源挂掉时，只能停用该组自己——ETF 源失败不该把 ETF 全标退市。"""
    session = _session()
    monkeypatch.setattr(universe, "_a_share_rows", lambda: [])
    monkeypatch.setattr(
        universe,
        "_etf_rows",
        lambda: [_row("A", "561580", "561580.SH", "央企红利ETF华泰柏瑞", "ETF")],
    )
    monkeypatch.setattr(
        universe, "_b_rows", lambda: [_row("A", "900905", "900905.SH", "老凤祥Ｂ", "B股")]
    )
    monkeypatch.setattr(universe, "_hk_rows", lambda: [])
    universe.sync_universe(session)

    # ETF / B 股两个源这次都拉不到，股票源正常
    monkeypatch.setattr(
        universe,
        "_a_share_rows",
        lambda: [_row("A", "600519", "600519.SH", "贵州茅台", "食品饮料")],
    )
    monkeypatch.setattr(universe, "_etf_rows", lambda: None)
    monkeypatch.setattr(universe, "_b_rows", lambda: None)
    universe.sync_universe(session)

    rows = {item.symbol: item for item in session.scalars(select(SecurityUniverse)).all()}
    assert rows["561580.SH"].is_active is True
    assert rows["900905.SH"].is_active is True
    assert rows["600519.SH"].is_active is True


def test_sync_continues_when_etf_or_b_source_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """ETF / B 股辅助函数直接抛异常也只降级该组，不中止整轮同步。"""
    session = _session()
    monkeypatch.setattr(
        universe,
        "_a_share_rows",
        lambda: [_row("A", "600519", "600519.SH", "贵州茅台", "食品饮料")],
    )
    monkeypatch.setattr(
        universe,
        "_hk_rows",
        lambda: [_row("HK", "00700", "00700.HK", "腾讯控股", "互联网")],
    )

    def _boom() -> list[dict[str, str]]:
        raise RuntimeError("源暂时不可用")

    monkeypatch.setattr(universe, "_etf_rows", _boom)
    monkeypatch.setattr(universe, "_b_rows", _boom)

    summary = universe.sync_universe(session)

    assert summary["total"] == 2
    rows = {item.symbol: item for item in session.scalars(select(SecurityUniverse)).all()}
    assert rows["600519.SH"].is_active is True
    assert rows["00700.HK"].is_active is True


def test_sync_continues_when_a_share_source_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 股源抛异常也只跳过股票组，旧股票保留，ETF / B 股照常刷新。"""
    session = _session()
    _seed(session)

    def _boom() -> list[dict[str, str]]:
        raise ConnectionError("交易所和备源都挂了")

    monkeypatch.setattr(universe, "_a_share_rows", _boom)
    monkeypatch.setattr(
        universe,
        "_etf_rows",
        lambda: [_row("A", "561580", "561580.SH", "央企红利ETF华泰柏瑞", "ETF")],
    )
    monkeypatch.setattr(
        universe,
        "_b_rows",
        lambda: [_row("A", "900905", "900905.SH", "老凤祥Ｂ", "B股")],
    )
    monkeypatch.setattr(universe, "_hk_rows", lambda: None)

    summary = universe.sync_universe(session)

    assert summary["added"] == 2
    rows = {item.symbol: item for item in session.scalars(select(SecurityUniverse)).all()}
    assert rows["600519.SH"].is_active is True
    assert rows["00700.HK"].is_active is True
    assert rows["561580.SH"].industry == "ETF"
    assert rows["900905.SH"].industry == "B股"


def test_a_share_rows_returns_none_when_listing_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom() -> pd.DataFrame:
        raise ConnectionError("上游全挂")

    monkeypatch.setattr(universe, "fetch_a_share_listing", _boom)
    assert universe._a_share_rows() is None


def test_exchange_rows_keeps_shenzhen_etf() -> None:
    """深市 ETF 是 15/16/18 开头，board_suffix 那套股票号段规则会把它们整批丢掉。"""
    frame = pd.DataFrame(
        {
            "代码": ["sz159915", "sh510300", "sz200596"],
            "名称": ["创业板ETF易方达", "沪深300ETF华泰柏瑞", "古井贡Ｂ"],
        }
    )
    rows = universe._exchange_rows(frame, "ETF")
    assert {row["symbol"] for row in rows} == {"159915.SZ", "510300.SH", "200596.SZ"}
    assert all(row["market"] == "A" for row in rows)
    assert all(row["industry"] == "ETF" for row in rows)


def _reit_frame(count: int = 90) -> pd.DataFrame:
    codes = ["508001", "180201", "181002"]
    for index in range(count - len(codes)):
        if index < 50:
            codes.append(f"508{index + 200:03d}")
        else:
            codes.append(f"180{index + 100:03d}")
    rows = []
    for code in codes:
        prefix = "sh" if code.startswith("508") else "sz"
        rows.append({"代码": f"{prefix}{code}", "名称": f"REIT{code}"})
    return pd.DataFrame(rows)


def _reit_rows_fixture(count: int = 90) -> list[dict[str, str]]:
    rows = [
        _row("A", "508001", "508001.SH", "浙商沪杭甬REIT", "REIT"),
        _row("A", "180201", "180201.SZ", "平安广州广河REIT", "REIT"),
        _row("A", "181002", "181002.SZ", "华泰华住安住REIT", "REIT"),
    ]
    for index in range(count - len(rows)):
        code = f"508{index + 200:03d}"
        rows.append(_row("A", code, f"{code}.SH", f"REIT{code}", "REIT"))
    return rows[:count]


def test_reit_rows_builds_reit_group_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(universe, "fetch_reit_listing", lambda: _reit_frame(90))
    rows = universe._reit_rows()
    assert rows is not None
    assert len(rows) == 90
    assert all(row["industry"] == "REIT" for row in rows)
    symbols = {row["symbol"] for row in rows}
    assert {"508001.SH", "180201.SZ", "181002.SZ"} <= symbols


def test_reit_rows_rejects_below_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(universe, "fetch_reit_listing", lambda: _reit_frame(90).head(79))
    assert universe._reit_rows() is None


def test_sync_adds_reit_group_and_searches_sh_and_sz(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _session()
    monkeypatch.setattr(universe, "_a_share_rows", lambda: [])
    monkeypatch.setattr(universe, "_etf_rows", lambda: [])
    monkeypatch.setattr(universe, "_b_rows", lambda: [])
    monkeypatch.setattr(universe, "_hk_rows", lambda: [])
    monkeypatch.setattr(universe, "_reit_rows", lambda: _reit_rows_fixture(90))
    summary = universe.sync_universe(session)
    assert summary["added"] == 90

    sh = universe.search_universe(session, "508001")
    assert sh and sh[0]["symbol"] == "508001.SH"
    assert sh[0]["industry"] == "REIT"
    assert sh[0]["reit_type"] == "收费公路"
    sz = universe.search_universe(session, "180201")
    assert sz and sz[0]["symbol"] == "180201.SZ"
    assert sz[0]["reit_type"] == "收费公路"
    sz2 = universe.search_universe(session, "181002")
    assert sz2 and sz2[0]["symbol"] == "181002.SZ"
    assert sz2[0]["reit_type"] == "商业"


def test_sync_reit_below_floor_does_not_deactivate_existing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _session()
    monkeypatch.setattr(universe, "_a_share_rows", lambda: [])
    monkeypatch.setattr(universe, "_etf_rows", lambda: [])
    monkeypatch.setattr(universe, "_b_rows", lambda: [])
    monkeypatch.setattr(universe, "_hk_rows", lambda: [])
    monkeypatch.setattr(universe, "fetch_reit_listing", lambda: _reit_frame(90))
    universe.sync_universe(session)
    assert (
        session.scalar(select(SecurityUniverse).where(SecurityUniverse.code == "508001"))
        is not None
    )

    monkeypatch.setattr(
        universe,
        "_a_share_rows",
        lambda: [_row("A", "600519", "600519.SH", "贵州茅台", "食品饮料")],
    )
    monkeypatch.setattr(universe, "fetch_reit_listing", lambda: _reit_frame(90).head(10))
    universe.sync_universe(session)
    rows = {item.symbol: item for item in session.scalars(select(SecurityUniverse)).all()}
    assert rows["508001.SH"].is_active is True
    assert rows["180201.SZ"].is_active is True
    assert rows["600519.SH"].is_active is True


def test_sync_reit_source_failure_keeps_old_reit_and_other_groups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _session()
    monkeypatch.setattr(universe, "_a_share_rows", lambda: [])
    monkeypatch.setattr(universe, "_etf_rows", lambda: [])
    monkeypatch.setattr(universe, "_b_rows", lambda: [])
    monkeypatch.setattr(universe, "_hk_rows", lambda: [])
    monkeypatch.setattr(universe, "_reit_rows", lambda: _reit_rows_fixture(90))
    universe.sync_universe(session)

    def _boom() -> list[dict[str, str]]:
        raise RuntimeError("REIT 源暂时不可用")

    monkeypatch.setattr(universe, "_reit_rows", _boom)
    monkeypatch.setattr(
        universe,
        "_a_share_rows",
        lambda: [_row("A", "600519", "600519.SH", "贵州茅台", "食品饮料")],
    )
    summary = universe.sync_universe(session)
    assert summary["total"] == 1
    rows = {item.symbol: item for item in session.scalars(select(SecurityUniverse)).all()}
    assert rows["508001.SH"].is_active is True
    assert rows["600519.SH"].is_active is True


def test_sync_deactivates_missing_synced_reit_but_keeps_manual(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _session()
    session.add(
        SecurityUniverse(
            market="A",
            code="508001",
            symbol="508001.SH",
            name="手工登记的REIT",
            industry="REIT",
            pinyin="",
            is_active=True,
        )
    )
    session.add(
        SecurityUniverse(
            market="A",
            code="508002",
            symbol="508002.SH",
            name="同步过的REIT",
            industry="REIT",
            pinyin="tbgdreit",
            is_active=True,
        )
    )
    session.commit()

    monkeypatch.setattr(
        universe,
        "_a_share_rows",
        lambda: [_row("A", "600519", "600519.SH", "贵州茅台", "食品饮料")],
    )
    monkeypatch.setattr(universe, "_etf_rows", lambda: [])
    monkeypatch.setattr(universe, "_b_rows", lambda: [])
    monkeypatch.setattr(universe, "_hk_rows", lambda: [])
    # 源里有 508001（但它是人工登记行，名字不能被覆盖），源里没有 508002
    source_rows = _reit_rows_fixture(90)
    source_rows[0] = _row("A", "508001", "508001.SH", "行情源里的名字", "REIT")
    assert all(row["code"] != "508002" for row in source_rows)
    monkeypatch.setattr(universe, "_reit_rows", lambda: source_rows)
    summary = universe.sync_universe(session)
    rows = {item.symbol: item for item in session.scalars(select(SecurityUniverse)).all()}
    assert rows["508001.SH"].is_active is True
    assert rows["508001.SH"].name == "手工登记的REIT"
    assert rows["508002.SH"].is_active is False
    assert summary["deactivated"] == 1


def test_sync_reit_floor_applies_even_from_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    """同步入口自己再卡一次 80 行下限：加载器给了残缺列表也不停用旧 REIT。"""
    session = _session()
    monkeypatch.setattr(universe, "_a_share_rows", lambda: [])
    monkeypatch.setattr(universe, "_etf_rows", lambda: [])
    monkeypatch.setattr(universe, "_b_rows", lambda: [])
    monkeypatch.setattr(universe, "_hk_rows", lambda: [])
    monkeypatch.setattr(universe, "_reit_rows", lambda: _reit_rows_fixture(90))
    universe.sync_universe(session)

    monkeypatch.setattr(
        universe,
        "_a_share_rows",
        lambda: [_row("A", "600519", "600519.SH", "贵州茅台", "食品饮料")],
    )
    monkeypatch.setattr(universe, "_reit_rows", lambda: _reit_rows_fixture(90)[:5])
    universe.sync_universe(session)
    rows = {item.symbol: item for item in session.scalars(select(SecurityUniverse)).all()}
    assert rows["508001.SH"].is_active is True
    assert rows["180201.SZ"].is_active is True
    assert rows["600519.SH"].is_active is True


def test_sync_keeps_opened_reit_when_source_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """源里暂时没有的已建档 REIT 也不停用。"""
    from stock_agent.database import Security

    session = _session()
    session.add(
        Security(
            market="A",
            code="508003",
            symbol="508003.SH",
            name="中金联东科创REIT",
            industry="REIT",
        )
    )
    session.add(
        SecurityUniverse(
            market="A",
            code="508003",
            symbol="508003.SH",
            name="中金联东科创REIT",
            industry="REIT",
            pinyin="zjlkkcreit",
            is_active=True,
        )
    )
    session.commit()
    monkeypatch.setattr(
        universe,
        "_a_share_rows",
        lambda: [_row("A", "600519", "600519.SH", "贵州茅台", "食品饮料")],
    )
    monkeypatch.setattr(universe, "_etf_rows", lambda: [])
    monkeypatch.setattr(universe, "_b_rows", lambda: [])
    monkeypatch.setattr(universe, "_hk_rows", lambda: [])
    monkeypatch.setattr(universe, "_reit_rows", lambda: _reit_rows_fixture(90))
    universe.sync_universe(session)
    row = session.scalar(select(SecurityUniverse).where(SecurityUniverse.code == "508003"))
    assert row is not None and row.is_active is True


def test_reit_type_table_has_104_rows_and_text_only_hints() -> None:
    from stock_agent.reit_types import REIT_TYPES, reit_type

    assert len(REIT_TYPES) == 104
    assert reit_type("508001") == "收费公路"
    assert reit_type("180201.SZ") == "收费公路"
    assert reit_type("181002") == "商业"
    assert reit_type("508092") == "产业园"
    assert reit_type("999999") == "未分类"
