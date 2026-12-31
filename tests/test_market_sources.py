"""A 股代码表的路由规则：交易所名单定成员，新浪兜底，东财只允许补列。

这几条测试锁的是东财限流的老问题：它会静默返回成交额前 2000 只，
标的池少一半还显示"同步成功"。只要有人把东财改回成员源或兜底，这里就会红。
"""

from __future__ import annotations

from datetime import date, datetime

import pandas as pd
import pytest

from stock_agent.sources import market


def test_total_shares_derived_from_tencent_quote() -> None:
    """总股本 = 总市值 ÷ 现价；缺任一项都不倒推。"""
    assert market._total_shares({"market_cap": 1_000_000_000, "last_price": 10.0}) == pytest.approx(
        100_000_000
    )
    assert market._total_shares({"market_cap": 1_000_000_000}) is None
    assert market._total_shares({"last_price": 10.0}) is None
    assert market._total_shares({"market_cap": 0, "last_price": 10.0}) is None


def _sina_frame(codes: list[tuple[str, str, float]]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "代码": [code for code, _, _ in codes],
            "名称": [name for _, name, _ in codes],
            "最新价": [10.0 for _ in codes],
            "成交额": [amount for _, _, amount in codes],
        }
    )


def _exchange_frame(codes: list[tuple[str, str]]) -> pd.DataFrame:
    """模拟 _exchange_a_frame() 的返回口径：已经归一化成 代码/名称 两列。"""
    return pd.DataFrame(
        {
            "代码": [code for code, _ in codes],
            "名称": [name for _, name in codes],
        }
    )


def _eastmoney_frame(codes: list[str], **columns) -> pd.DataFrame:
    rows = len(codes)
    data = {"代码": codes}
    for name, value in columns.items():
        data[name] = [value] * rows if not isinstance(value, list) else value
    return pd.DataFrame(data)


def _fake_ak(
    monkeypatch: pytest.MonkeyPatch,
    *,
    em: pd.DataFrame | None = None,
    em_error: bool = False,
    hk: pd.DataFrame | None = None,
    hk_error: bool = False,
    hk_sina: pd.DataFrame | None = None,
    hkex: pd.DataFrame | None = None,
    hkex_error: bool = True,
) -> None:
    class FakeAk:
        def stock_zh_a_spot_em(self):
            if em_error:
                raise RuntimeError("push2 行情服务器断开，IP 被临时限流")
            return em

        def stock_hk_spot_em(self):
            if hk_error:
                raise RuntimeError("push2 行情服务器断开，IP 被临时限流")
            return hk

        def stock_hk_spot_sina(self):
            return hk_sina

    def fake_hkex() -> pd.DataFrame:
        if hkex_error or hkex is None:
            raise ConnectionError("港交所官方名单不可用")
        return hkex

    monkeypatch.setattr(market, "_ak", lambda: FakeAk())
    monkeypatch.setattr(market, "_hkex_hk_frame", fake_hkex)


def test_truncated_eastmoney_cannot_decide_membership(monkeypatch):
    """东财只剩 2000 只时必须整张丢掉，成员完全由交易所名单决定。"""
    truncated = _eastmoney_frame(
        [f"{index:06d}" for index in range(2000)], **{"总市值": 1e10}
    )
    exchange = _exchange_frame(
        [("600519", "贵州茅台"), ("000001", "平安银行"), ("920000", "安徽凤凰")]
    )
    monkeypatch.setattr(market, "_exchange_a_frame", lambda: exchange)
    _fake_ak(monkeypatch, em=truncated)

    frame = market.fetch_a_share_listing()

    assert len(frame) == 3
    assert set(frame["代码"]) == {"600519", "000001", "920000"}
    # 截断表连列都没资格贡献
    assert "总市值" not in frame.columns


def test_complete_eastmoney_only_fills_columns(monkeypatch):
    """东财完整时只做叠列：多出来的代码不许进来，主源的行一行不许少。"""
    codes = [f"{index:06d}" for index in range(4500)]
    codes[:3] = ["600519", "000001", "300750"]
    complete = _eastmoney_frame(
        codes,
        **{
            "名称": ["东财名字"] * 4500,
            "总市值": [2.1e12] * 4500,
            "市盈率-动态": [30.0] * 4500,
            "所属行业": ["食品饮料"] * 4500,
            "60日涨跌幅": [-5.0] * 4500,
        },
    )
    exchange = _exchange_frame(
        [("600519", "贵州茅台"), ("000001", "平安银行"), ("300750", "宁德时代")]
    )
    monkeypatch.setattr(market, "_exchange_a_frame", lambda: exchange)
    _fake_ak(monkeypatch, em=complete)

    frame = market.fetch_a_share_listing()

    assert len(frame) == 3
    assert set(frame["代码"]) == {"600519", "000001", "300750"}
    # 叠加层不能覆盖代码表自己的名称，只能补空
    assert set(frame["名称"]) == {"贵州茅台", "平安银行", "宁德时代"}
    assert frame.loc[frame["代码"] == "600519", "总市值"].iloc[0] == 2.1e12
    assert frame.loc[frame["代码"] == "600519", "所属行业"].iloc[0] == "食品饮料"
    assert frame.loc[frame["代码"] == "600519", "60日涨跌幅"].iloc[0] == -5.0


def test_exchange_failure_falls_back_to_sina_backup(monkeypatch):
    sina = _sina_frame(
        [("sh600519", "贵州茅台", 1e9), ("sz000001", "平安银行", 2e9)]
    )

    def _boom() -> pd.DataFrame:
        raise ConnectionError("交易所名单连接失败")

    monkeypatch.setattr(market, "MIN_A_ROWS", 2)
    monkeypatch.setattr(market, "_exchange_a_frame", _boom)
    monkeypatch.setattr(market, "_sina_spot", lambda: sina)
    _fake_ak(monkeypatch, em_error=True)

    frame = market.fetch_a_share_listing()

    assert set(frame["代码"]) == {"600519", "000001"}


def test_sina_backup_rejects_truncated_table(monkeypatch):
    """备源新浪返回非空残缺表也必须失败，不能据此把名单外的股票标退市。"""
    sina = _sina_frame(
        [("sh600519", "贵州茅台", 1e9), ("sz000001", "平安银行", 2e9)]
    )

    def _boom() -> pd.DataFrame:
        raise ConnectionError("交易所名单连接失败")

    monkeypatch.setattr(market, "_exchange_a_frame", _boom)
    monkeypatch.setattr(market, "_sina_spot", lambda: sina)
    _fake_ak(monkeypatch, em_error=True)

    with pytest.raises(ValueError, match="新浪 A 股全表只有 2 行"):
        market.fetch_a_share_listing()


def test_eastmoney_complete_cannot_replace_exchange_or_sina(monkeypatch):
    """东财只加速，不再兜底成员；主源和备源都挂时宁可直接失败。"""
    complete = _eastmoney_frame(
        [f"{index:06d}" for index in range(4500)], **{"名称": ["样例"] * 4500}
    )

    def _exchange_boom() -> pd.DataFrame:
        raise ConnectionError("交易所名单连接失败")

    def _sina_boom() -> pd.DataFrame:
        raise ConnectionError("新浪连接被重置")

    monkeypatch.setattr(market, "_exchange_a_frame", _exchange_boom)
    monkeypatch.setattr(market, "_sina_spot", _sina_boom)
    _fake_ak(monkeypatch, em=complete)

    with pytest.raises(ConnectionError, match="新浪"):
        market.fetch_a_share_listing()


def test_exchange_primary_survives_eastmoney_failure(monkeypatch):
    """东财加速源挂了只影响估值列，成员照样由交易所名单产出。"""
    exchange = _exchange_frame(
        [("600519", "贵州茅台"), ("000001", "平安银行"), ("300750", "宁德时代")]
    )

    def _boom() -> pd.DataFrame:
        raise ConnectionError("push2 行情服务器断开")

    monkeypatch.setattr(market, "_exchange_a_frame", lambda: exchange)
    monkeypatch.setattr(market, "_sina_spot", _boom)
    _fake_ak(monkeypatch, em_error=True)

    frame = market.fetch_a_share_listing()

    assert len(frame) == 3
    assert set(frame["代码"]) == {"600519", "000001", "300750"}
    assert "总市值" not in frame.columns


def test_both_sources_down_raises(monkeypatch):
    def _exchange_boom() -> pd.DataFrame:
        raise ConnectionError("交易所名单连接失败")

    def _sina_boom() -> pd.DataFrame:
        raise ConnectionError("新浪连接被重置")

    monkeypatch.setattr(market, "_exchange_a_frame", _exchange_boom)
    monkeypatch.setattr(market, "_sina_spot", _sina_boom)
    _fake_ak(monkeypatch, em_error=True)

    with pytest.raises(ConnectionError, match="新浪"):
        market.fetch_a_share_listing()


def test_exchange_listing_reads_official_interface_and_rejects_short_table(monkeypatch):
    """交易所名单接口的列名归一化、akshare 缓存清理与行数下限。"""
    cleared = {"count": 0}

    def full_listing() -> pd.DataFrame:
        codes = [f"{600000 + index:06d}" for index in range(4000)] + [1]
        names = [f"股票{index}" for index in range(4000)] + ["平安银行"]
        return pd.DataFrame({"code": codes, "name": names})

    def clear() -> None:
        cleared["count"] += 1

    full_listing.cache_clear = clear  # type: ignore[attr-defined]

    class FakeAk:
        stock_info_a_code_name = staticmethod(full_listing)

    monkeypatch.setattr(market, "_ak", lambda: FakeAk())

    frame = market._exchange_a_frame()

    assert len(frame) == 4001
    assert list(frame.columns) == ["代码", "名称"]
    assert frame.iloc[-1]["代码"] == "000001"
    assert cleared["count"] == 1

    short_listing = lambda: pd.DataFrame(  # noqa: E731 - 局部假接口
        {"code": ["600519", "000001"], "name": ["贵州茅台", "平安银行"]}
    )
    short_listing.cache_clear = clear  # type: ignore[attr-defined]

    class ShortAk:
        stock_info_a_code_name = staticmethod(short_listing)

    monkeypatch.setattr(market, "_ak", lambda: ShortAk())
    with pytest.raises(ValueError, match="只有 2 行"):
        market._exchange_a_frame()


def test_universe_takes_top_by_amount_and_skips_beijing(monkeypatch):
    sina = _sina_frame(
        [
            ("sh600519", "贵州茅台", 5e9),
            ("sz000001", "平安银行", 9e9),
            ("sz300750", "宁德时代", 1e9),
            ("bj920000", "安徽凤凰", 9.9e9),
        ]
    )
    exchange = _exchange_frame(
        [
            ("600519", "贵州茅台"),
            ("000001", "平安银行"),
            ("300750", "宁德时代"),
            ("920000", "安徽凤凰"),
        ]
    )
    monkeypatch.setattr(market, "MIN_A_ROWS", 1)
    monkeypatch.setattr(market, "_exchange_a_frame", lambda: exchange)
    monkeypatch.setattr(market, "_sina_spot", lambda: sina)
    _fake_ak(monkeypatch, em_error=True)
    monkeypatch.setattr(market, "_fill_valuation", lambda frame, market_kind="A": frame)
    # 行业来自 datacenter（东财另一套 WAF），跟行情源无关，这里直接打桩
    monkeypatch.setattr(
        market,
        "industry_map",
        lambda: {"000001": "银行", "600519": "食品饮料", "300750": "电力设备"},
    )
    market.a_share_universe.cache_clear()
    try:
        frame = market.a_share_universe()
    finally:
        market.a_share_universe.cache_clear()

    assert list(frame["代码"]) == ["000001", "600519", "300750"]
    # 东财不可用时这两列必须给确定的默认值，不能是 NaN
    assert (frame["60日涨跌幅"] == 0.0).all()
    assert frame["所属行业"].tolist() == ["银行", "食品饮料", "电力设备"]


def test_hk_truncated_table_falls_back_to_sina_with_real_names(monkeypatch):
    """港股也是新浪定成员：东财只剩 2000 行时整张丢掉，名称沿用新浪。"""
    sina = pd.DataFrame(
        {
            "代码": ["00001", "00700"],
            "中文名称": ["长和", "腾讯控股"],
            "最新价": [66.4, 380.0],
            "成交额": [1e8, 2e9],
        }
    )
    truncated = _eastmoney_frame(
        [f"{index:05d}" for index in range(2000)], **{"名称": ["x"] * 2000}
    )
    monkeypatch.setattr(market, "MIN_HK_SINA_ROWS", 2)
    _fake_ak(monkeypatch, hk=truncated, hk_sina=sina)

    frame = market.fetch_hk_listing()

    assert len(frame) == 2
    assert "名称" in frame.columns and "中文名称" not in frame.columns
    assert set(frame["名称"]) == {"长和", "腾讯控股"}


def test_hk_complete_eastmoney_overlays_pb(monkeypatch):
    """港股 PB 只有东财有：完整时叠进来，缺了也不许把成员换掉。"""
    sina = pd.DataFrame(
        {"代码": ["00001", "00700"], "中文名称": ["长和", "腾讯控股"], "最新价": [66.4, 380.0]}
    )
    codes = [f"{index:05d}" for index in range(2400)]
    codes[:3] = ["00001", "00700", "09988"]
    pb = [1.0] * 2400
    pb[1] = 4.2
    complete = _eastmoney_frame(
        codes, **{"市净率": pb, "总市值": [1e12] * 2400}
    )
    monkeypatch.setattr(market, "MIN_HK_SINA_ROWS", 2)
    _fake_ak(monkeypatch, hk=complete, hk_sina=sina)

    frame = market.fetch_hk_listing()

    assert list(frame["代码"]) == ["00001", "00700"]
    assert frame.loc[frame["代码"] == "00700", "市净率"].iloc[0] == 4.2


def test_hk_sina_short_table_is_rejected_and_falls_back_to_hkex(monkeypatch):
    """新浪只回个位数行时判为残缺，成员退回港交所官方名单，不能据此标记退市。"""
    sina = pd.DataFrame({"代码": ["00001", "00700"], "中文名称": ["长和", "腾讯控股"]})
    official = pd.DataFrame(
        {
            "代码": ["00001", "00700", "06288"],
            "名称": ["CKH HOLDINGS", "TENCENT", "FAST RETAIL-DRS"],
        }
    )
    _fake_ak(monkeypatch, hk_sina=sina, hkex=official, hkex_error=False)

    frame = market.fetch_hk_listing()

    assert set(frame["代码"]) == {"00001", "00700", "06288"}
    assert set(frame["名称"]) == {"CKH HOLDINGS", "TENCENT", "FAST RETAIL-DRS"}


def test_hk_sina_bad_json_falls_back_to_hkex_official(monkeypatch):
    """新浪港股偶发坏 JSON 时，用港交所官方名单兜底成员；东财失败不影响。"""
    official = pd.DataFrame(
        {"代码": ["00005", "00700"], "名称": ["HSBC HOLDINGS", "TENCENT"]}
    )

    def _bad_json() -> pd.DataFrame:
        raise ValueError("Expecting value: line 1 column 1 (char 0)")

    monkeypatch.setattr(market, "_sina_hk_spot", _bad_json)
    _fake_ak(monkeypatch, hk_error=True, hkex=official, hkex_error=False)

    frame = market.fetch_hk_listing()

    assert set(frame["代码"]) == {"00005", "00700"}
    assert set(frame["名称"]) == {"HSBC HOLDINGS", "TENCENT"}


def test_hk_both_member_sources_down_cannot_use_eastmoney(monkeypatch):
    """东财完整也不能兜底港股成员：新浪和港交所名单都挂时必须失败。"""
    complete = _eastmoney_frame(
        [f"{index:05d}" for index in range(2400)], **{"市净率": [1.0] * 2400}
    )

    def _sina_boom() -> pd.DataFrame:
        raise ConnectionError("新浪港股坏 JSON")

    monkeypatch.setattr(market, "_sina_hk_spot", _sina_boom)
    _fake_ak(monkeypatch, hk=complete, hkex_error=True)

    with pytest.raises(ConnectionError, match="新浪港股坏 JSON"):
        market.fetch_hk_listing()


def test_hk_eastmoney_failure_keeps_sina_members(monkeypatch):
    """东财港股加速源挂掉只影响估值列，新浪成员与中文名保持完整。"""
    sina = pd.DataFrame(
        {
            "代码": ["00001", "00700"],
            "中文名称": ["长和", "腾讯控股"],
            "最新价": [66.4, 380.0],
        }
    )
    official = pd.DataFrame(
        {"代码": ["00001", "00700"], "名称": ["CKH HOLDINGS", "TENCENT"]}
    )
    monkeypatch.setattr(market, "MIN_HK_SINA_ROWS", 2)
    _fake_ak(monkeypatch, hk_error=True, hk_sina=sina, hkex=official, hkex_error=False)

    frame = market.fetch_hk_listing()

    assert set(frame["代码"]) == {"00001", "00700"}
    assert set(frame["名称"]) == {"长和", "腾讯控股"}
    assert "市净率" not in frame.columns


def test_hk_crosscheck_rejects_shrunken_sina_table(monkeypatch):
    """新浪行数过下限但相对官方名单覆盖不足 95% 时，仍判残缺并退回官方名单。"""
    official = pd.DataFrame(
        {
            "代码": [f"{index:05d}" for index in range(1, 21)],
            "名称": [f"STOCK {index}" for index in range(1, 21)],
        }
    )
    # 只有 16/20 = 80% 覆盖官方名单，另外 4 只是旧代码；行数足够也要判残缺
    sina = pd.DataFrame(
        {
            "代码": [f"{index:05d}" for index in range(1, 17)]
            + [f"{index:05d}" for index in range(30, 34)],
            "中文名称": [f"股票{index}" for index in range(1, 21)],
        }
    )
    monkeypatch.setattr(market, "MIN_HK_SINA_ROWS", 2)
    _fake_ak(monkeypatch, hk_error=True, hk_sina=sina, hkex=official, hkex_error=False)

    frame = market.fetch_hk_listing()

    assert set(frame["代码"]) == set(official["代码"])


def test_hk_crosscheck_allows_small_diff_and_keeps_sina_members(monkeypatch):
    """覆盖达标时保留新浪成员（不把官方名单多出的代码硬塞进来），中文名不变。"""
    official = pd.DataFrame(
        {
            "代码": [f"{index:05d}" for index in range(1, 101)],
            "名称": [f"STOCK {index}" for index in range(1, 101)],
        }
    )
    # 新浪覆盖 96/100 = 96%：正常差异（实测差 10 只 / 2817）允许通过
    sina_codes = [f"{index:05d}" for index in range(1, 97)] + ["09999"]
    sina = pd.DataFrame(
        {
            "代码": sina_codes,
            "中文名称": [f"股票{index}" for index in range(1, len(sina_codes) + 1)],
        }
    )
    monkeypatch.setattr(market, "MIN_HK_SINA_ROWS", 2)
    _fake_ak(monkeypatch, hk_error=True, hk_sina=sina, hkex=official, hkex_error=False)

    frame = market.fetch_hk_listing()

    assert set(frame["代码"]) == set(sina_codes)
    assert frame.loc[frame["代码"] == "00001", "名称"].iloc[0] == "股票1"
    assert "09999" in set(frame["代码"])


def test_hk_sina_frame_drops_rmb_counter_before_row_check(monkeypatch):
    """新浪港股主源里的人民币柜台（8xxxx）与港元柜台重复，先剔除再校验行数。"""
    sina = pd.DataFrame(
        {
            "代码": ["00001", "80700", "00700"],
            "中文名称": ["长和", "腾讯控股-R", "腾讯控股"],
            "最新价": [66.4, 349.5, 349.4],
        }
    )
    monkeypatch.setattr(market, "MIN_HK_SINA_ROWS", 2)
    _fake_ak(monkeypatch, hk_sina=sina)

    frame = market._sina_hk_frame()

    assert list(frame["代码"]) == ["00001", "00700"]
    assert list(frame["名称"]) == ["长和", "腾讯控股"]


def test_hkex_official_list_drops_rmb_counter_before_row_check():
    """港交所官方备源同样剔除 8xxxx，且剔除后不满下限仍要判失败。"""
    rows = [
        {"Stock Code": index, "Name of Securities": f"STOCK {index}", "Category": "Equity"}
        for index in range(1, 2401)
    ]
    rows.append({"Stock Code": 80700, "Name of Securities": "TENCENT-R", "Category": "Equity"})
    parsed = market._hkex_frame_from_raw(pd.DataFrame(rows))
    assert len(parsed) == 2400
    assert "80700" not in set(parsed["代码"])

    short = rows[:2390] + rows[2400:]
    with pytest.raises(ValueError, match="只有 2390 只"):
        market._hkex_frame_from_raw(pd.DataFrame(short))


def test_hkex_official_list_parses_equity_only_and_rejects_short():
    """港交所名单只取 Equity、代码补 5 位、名称取英文；行数不足必须失败。"""
    rows = [
        {"Stock Code": index, "Name of Securities": f"STOCK {index}", "Category": "Equity"}
        for index in range(1, 2401)
    ]
    rows.append(
        {
            "Stock Code": 8500,
            "Name of Securities": "CALLABLE BULL",
            "Category": "Callable Bull/Bear Contracts",
        }
    )
    parsed = market._hkex_frame_from_raw(pd.DataFrame(rows))
    assert len(parsed) == 2400
    assert list(parsed.columns) == ["代码", "名称"]
    assert parsed.iloc[0]["代码"] == "00001"
    assert "CALLABLE BULL" not in set(parsed["名称"])

    short = pd.DataFrame(
        {
            "Stock Code": [5, 700],
            "Name of Securities": ["HSBC HOLDINGS", "TENCENT"],
            "Category": ["Equity", "Equity"],
        }
    )
    with pytest.raises(ValueError, match="只有 2 只"):
        market._hkex_frame_from_raw(short)


def test_hkex_download_reads_workbook_header_and_normalizes(monkeypatch):
    """下载走港交所官方 xlsx，解析按第 3 行表头；解析异常转成明确的源失败。"""
    raw = pd.DataFrame(
        {
            "Stock Code": [5.0, 700.0, 6288.0],
            "Name of Securities": ["HSBC HOLDINGS", "TENCENT", "FAST RETAIL-DRS"],
            "Category": ["Equity", "Equity", "Equity"],
        }
    )
    calls: dict[str, object] = {}

    class FakeResponse:
        content = b"fake-xlsx"

        def raise_for_status(self) -> None:
            calls["raised"] = True

    def fake_get(url: str, **kwargs):
        calls["url"] = url
        calls["kwargs"] = kwargs
        return FakeResponse()

    def fake_read_excel(source, **kwargs):
        calls["read_excel"] = kwargs
        return raw

    monkeypatch.setattr(market, "MIN_HK_ROWS", 2)
    monkeypatch.setattr(market.requests, "get", fake_get)
    monkeypatch.setattr(market.pd, "read_excel", fake_read_excel)

    frame = market._hkex_hk_frame()

    assert list(frame["代码"]) == ["00005", "00700", "06288"]
    assert frame["名称"].tolist() == ["HSBC HOLDINGS", "TENCENT", "FAST RETAIL-DRS"]
    assert calls["url"] == market.HKEX_LIST_URL
    assert calls["read_excel"] == {"header": 2}
    assert calls["raised"] is True


def test_etf_listing_rejects_truncated_table(monkeypatch: pytest.MonkeyPatch) -> None:
    """ETF 没有第二来源可交叉验证，源只回几十行时必须失败，不能让池子悄悄变哑。"""

    class FakeAk:
        def fund_etf_category_sina(self, symbol: str = "") -> pd.DataFrame:
            return pd.DataFrame({"代码": ["sh510300"], "名称": ["沪深300ETF华泰柏瑞"]})

    monkeypatch.setattr(market, "_ak", lambda: FakeAk())
    with pytest.raises(ValueError):
        market.fetch_etf_listing()


def test_etf_listing_accepts_full_table(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeAk:
        def fund_etf_category_sina(self, symbol: str = "") -> pd.DataFrame:
            return pd.DataFrame(
                {
                    "代码": [f"sh{510000 + index}" for index in range(1300)],
                    "名称": [f"ETF{index}" for index in range(1300)],
                }
            )

    monkeypatch.setattr(market, "_ak", lambda: FakeAk())
    assert len(market.fetch_etf_listing()) == 1300


def _reit_pairs(count: int = 90) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for index in range(70):
        pairs.append((f"508{index:03d}", f"沪REIT{index}"))
    for index in range(count - 70):
        pairs.append((f"180{index:03d}", f"深REIT{index}"))
    return pairs


def _reit_em_frame() -> pd.DataFrame:
    rows = [
        {"基金代码": code, "基金简称": name, "基金类型": "Reits"}
        for code, name in _reit_pairs(90)
    ]
    rows.append({"基金代码": "600000", "基金简称": "浦发银行", "基金类型": "股票型"})
    return pd.DataFrame(rows)


def _reit_sina_frame(count: int = 90) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "代码": [
                ("sh" if code.startswith("508") else "sz") + code
                for code, _ in _reit_pairs(count)
            ],
            "名称": [name for _, name in _reit_pairs(count)],
        }
    )


def test_reit_listing_uses_eastmoney_primary_and_exact_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeAk:
        def fund_name_em(self) -> pd.DataFrame:
            return _reit_em_frame()

        def fund_etf_category_sina(self, symbol: str = "") -> pd.DataFrame:
            assert symbol == "封闭式基金"
            return _reit_sina_frame(80)

    monkeypatch.setattr(market, "_ak", lambda: FakeAk())
    frame = market.fetch_reit_listing()
    assert len(frame) == 90
    assert set(frame.columns) == {"代码", "名称"}
    symbols = set(frame["代码"])
    assert {"sh508000", "sz180000"} <= symbols
    assert not any(code.endswith("600000") for code in symbols)


def test_reit_listing_falls_back_to_sina_when_eastmoney_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeAk:
        def fund_name_em(self) -> pd.DataFrame:
            raise RuntimeError("天天基金限流")

        def fund_etf_category_sina(self, symbol: str = "") -> pd.DataFrame:
            return _reit_sina_frame(85)

    monkeypatch.setattr(market, "_ak", lambda: FakeAk())
    frame = market.fetch_reit_listing()
    assert len(frame) == 85
    assert "sh508001" in set(frame["代码"])
    assert "sz180001" in set(frame["代码"])


def test_reit_listing_rejects_truncated_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeAk:
        def fund_name_em(self) -> pd.DataFrame:
            return _reit_em_frame().head(10)

        def fund_etf_category_sina(self, symbol: str = "") -> pd.DataFrame:
            return _reit_sina_frame(10)

    monkeypatch.setattr(market, "_ak", lambda: FakeAk())
    with pytest.raises(ValueError):
        market.fetch_reit_listing()


def test_b_share_listing_rejects_empty_table(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeAk:
        def stock_zh_b_spot_sina(self) -> pd.DataFrame:
            return pd.DataFrame()

    monkeypatch.setattr(market, "_ak", lambda: FakeAk())
    with pytest.raises(ValueError):
        market.fetch_b_share_listing()


def test_return_60d_map_computes_from_daily_bars(monkeypatch):
    """60 日涨跌幅用前复权日线算；两个源都取不到的代码不进字典，不假装有数据。"""
    from stock_agent.sources import tencent

    def fake_bars(symbol: str, days: int = 320, timeout: float = 15) -> pd.DataFrame:
        if symbol != "sh600036":
            raise RuntimeError("腾讯日线不可用")
        return pd.DataFrame(
            {
                "日期": pd.date_range(end="2026-12-07", periods=70, freq="D").strftime("%Y-%m-%d"),
                "收盘": [10.0 + index for index in range(70)],
            }
        )

    def boom(symbol: str, days: int = 320) -> pd.DataFrame:
        raise RuntimeError("新浪日线也不可用")

    monkeypatch.setattr(tencent, "daily_bars", fake_bars)
    monkeypatch.setattr(market, "_sina_daily_bars", boom)
    monkeypatch.setattr(market, "latest_closed_trade_date", lambda now=None: date(2026, 12, 7))
    market._RET60_CACHE.clear()

    result = market.return_60d_map(["600036", "000001"], workers=2)

    assert result == {"600036": pytest.approx(315.79)}


def _stub_calendar(monkeypatch, days: list[date]) -> None:
    """把交易日历钉死，不让测试打网络。"""
    monkeypatch.setattr(market, "_TRADE_CALENDAR", (float("inf"), days))


def _at(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=market._SHANGHAI)


def test_anchor_is_today_after_close(monkeypatch):
    """收盘后锚到当天：当天日线已经定稿，可以一直用到次日开盘前。"""
    _stub_calendar(monkeypatch, [date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8)])

    assert market.latest_closed_trade_date(_at(2026, 12, 8, 16, 30)) == date(2026, 12, 8)


def test_anchor_is_previous_trade_day_before_close(monkeypatch):
    """盘中锚到上一个交易日：今天的日线还没出，用今天的会把昨天的数算成今天的。"""
    _stub_calendar(monkeypatch, [date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8)])

    assert market.latest_closed_trade_date(_at(2026, 12, 8, 10, 0)) == date(2026, 12, 7)


def test_anchor_skips_non_trading_day(monkeypatch):
    """周末锚到周五——这正是原来 date.today() 每周白打两轮请求的地方。"""
    _stub_calendar(monkeypatch, [date(2026, 12, 10), date(2026, 12, 11), date(2026, 12, 15)])

    assert market.latest_closed_trade_date(_at(2026, 12, 12, 11, 0)) == date(2026, 12, 11)


def test_anchor_falls_back_to_shanghai_date_without_calendar(monkeypatch):
    """日历挂了退回北京日期：锚定偏一天只多打一轮请求，不能不给数据。"""
    _stub_calendar(monkeypatch, [])

    assert market.latest_closed_trade_date(_at(2026, 12, 8, 10, 0)) == date(2026, 12, 8)


def test_anchor_does_not_freeze_when_calendar_expired(monkeypatch):
    """日历只排到年底：跨年后锚定不能永久冻在最后一个交易日上。"""
    _stub_calendar(monkeypatch, [date(2026, 12, 31)])

    assert market.latest_closed_trade_date(_at(2027, 1, 5, 10, 0)) == date(2027, 1, 5)


def test_return_60d_map_reuses_cache_within_same_anchor(monkeypatch):
    """同一锚点下重扫不再打请求。"""
    from stock_agent.sources import tencent

    calls: list[str] = []

    def fake_bars(symbol: str, days: int = 320, timeout: float = 15) -> pd.DataFrame:
        calls.append(symbol)
        return pd.DataFrame(
            {
                "日期": pd.date_range(end="2026-12-07", periods=70, freq="D").strftime("%Y-%m-%d"),
                "收盘": [10.0 + index for index in range(70)],
            }
        )

    monkeypatch.setattr(tencent, "daily_bars", fake_bars)
    monkeypatch.setattr(market, "latest_closed_trade_date", lambda now=None: date(2026, 12, 7))
    market._RET60_CACHE.clear()

    first = market.return_60d_map(["600036"], workers=1)
    second = market.return_60d_map(["600036"], workers=1)

    assert first == second
    assert calls == ["sh600036"]


def test_ret60_not_cached_when_bars_lag_anchor(monkeypatch):
    """上游还没发当天的日线：值照用，但不当成锚点那天的数缓存下来。

    缓存键是锚点，一旦把「截至更早那天」的数存成锚点那天，当天再怎么重扫
    都不会重算，漏斗就一直在用昨天的涨跌幅打分。
    """
    from stock_agent.sources import tencent

    def fake_bars(symbol: str, days: int = 320, timeout: float = 15) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "日期": pd.date_range(end="2026-12-07", periods=70, freq="D").strftime("%Y-%m-%d"),
                "收盘": [10.0 + index for index in range(70)],
            }
        )

    monkeypatch.setattr(tencent, "daily_bars", fake_bars)
    monkeypatch.setattr(market, "latest_closed_trade_date", lambda now=None: date(2026, 12, 8))
    market._RET60_CACHE.clear()

    result = market.return_60d_map(["600036"], workers=1)

    assert result == {"600036": pytest.approx(315.79)}
    assert market._RET60_CACHE == {}


def test_ret60_cached_when_bars_reach_anchor(monkeypatch):
    """数据覆盖到锚点那天：照常写缓存。"""
    from stock_agent.sources import tencent

    def fake_bars(symbol: str, days: int = 320, timeout: float = 15) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "日期": pd.date_range(end="2026-12-08", periods=70, freq="D").strftime("%Y-%m-%d"),
                "收盘": [10.0 + index for index in range(70)],
            }
        )

    monkeypatch.setattr(tencent, "daily_bars", fake_bars)
    monkeypatch.setattr(market, "latest_closed_trade_date", lambda now=None: date(2026, 12, 8))
    market._RET60_CACHE.clear()

    market.return_60d_map(["600036"], workers=1)

    assert market._RET60_CACHE["600036"][0] == "2026-12-08"


def test_last_bar_date_accepts_multiple_formats():
    """日期列可能是字符串、date、datetime；认不出来就返回 None（宁可不缓存）。"""
    assert market._last_bar_date(pd.DataFrame({"日期": ["2026-12-07"]})) == date(2026, 12, 7)
    assert market._last_bar_date(pd.DataFrame({"日期": [date(2026, 12, 7)]})) == date(2026, 12, 7)
    assert market._last_bar_date(
        pd.DataFrame({"日期": [datetime(2026, 12, 7, 15, 0)]})
    ) == date(2026, 12, 7)
    assert market._last_bar_date(pd.DataFrame({"日期": ["不是日期"]})) is None
    assert market._last_bar_date(pd.DataFrame({"收盘": [1.0]})) is None


def test_daily_bars_falls_back_to_sina(monkeypatch):
    """腾讯日线挂掉时退新浪，列名口径保持一致——2026-12-08 腾讯被封就是靠这条。"""
    from stock_agent.sources import tencent

    def boom(symbol: str, days: int = 320, timeout: float = 15) -> pd.DataFrame:
        raise RuntimeError("腾讯日线 501")

    def fake_sina(symbol: str, days: int = 320) -> pd.DataFrame:
        return pd.DataFrame({"日期": ["2026-12-07"], "收盘": [42.44]})

    monkeypatch.setattr(tencent, "daily_bars", boom)
    monkeypatch.setattr(market, "_sina_daily_bars", fake_sina)

    bars, source = market.daily_bars("sh600036", days=70)

    assert source == "sina_kline"
    assert bars["收盘"].iloc[-1] == 42.44


def test_sina_history_bars_requests_full_history_and_normalizes_lots(monkeypatch):
    """全历史 K 线：新浪一次取全（日 / 周 / 月都传 period，起点写死 19900101）；
    A 股成交量新浪按股、腾讯按手，全历史口径 ÷100 对齐，港股不换算。"""
    calls: list[tuple] = []

    class FakeAk:
        def stock_zh_a_hist_sina(
            self,
            symbol: str = "",
            period: str = "daily",
            start_date: str = "",
            end_date: str = "",
            adjust: str = "",
        ) -> pd.DataFrame:
            calls.append(("A", symbol, period, start_date, adjust))
            return pd.DataFrame(
                {
                    "date": [date(2026, 12, 14), date(2026, 12, 15)],
                    "open": [10.0, 10.6],
                    "high": [10.8, 11.2],
                    "low": [9.9, 10.4],
                    "close": [10.5, 11.0],
                    "volume": [100000.0, 200000.0],
                }
            )

        def stock_hk_hist_sina(
            self, symbol: str = "", period: str = "daily", adjust: str = ""
        ) -> pd.DataFrame:
            calls.append(("HK", symbol, period, adjust))
            return pd.DataFrame(
                {
                    "date": [date(2026, 12, 15)],
                    "open": [345.0],
                    "high": [348.0],
                    "low": [343.0],
                    "close": [345.4],
                    "volume": [5000.0],
                }
            )

    monkeypatch.setattr(market, "_ak", lambda: FakeAk())

    weekly = market.sina_history_bars("sh600519", "week")
    assert calls[0] == ("A", "sh600519", "weekly", "19900101", "qfq")
    assert list(weekly.columns) == market.BAR_COLUMNS
    assert weekly["日期"].tolist() == ["2026-12-14", "2026-12-15"]
    assert weekly["成交量"].tolist() == [1000.0, 2000.0]

    hk = market.sina_history_bars("hk00700", "month")
    assert calls[1] == ("HK", "00700", "monthly", "qfq")
    assert hk["成交量"].tolist() == [5000.0]


def test_full_history_bars_falls_back_to_tencent(monkeypatch):
    """新浪全历史取不到时退腾讯：日线仍走 daily_bars（保留失败冷却），周 / 月线走 period_bars。"""
    calls: list[tuple] = []

    def fake_sina(symbol: str, period: str = "day") -> pd.DataFrame:
        raise RuntimeError("新浪全历史挂了")

    def fake_daily(symbol: str, days: int = 320):
        calls.append(("day", symbol, days))
        return pd.DataFrame({"日期": ["2026-12-15"], "收盘": [11.0]}), "tencent_kline"

    def fake_period(symbol: str, period: str = "week", days: int = 320) -> pd.DataFrame:
        calls.append((period, symbol, days))
        return pd.DataFrame({"日期": ["2026-12-15"], "收盘": [11.0]})

    monkeypatch.setattr(market, "sina_history_bars", fake_sina)
    monkeypatch.setattr(market, "daily_bars", fake_daily)
    monkeypatch.setattr(market.tencent, "period_bars", fake_period)

    day_frame, day_source = market.full_history_bars("sh600519", "day")
    assert day_source == "tencent_kline"
    assert day_frame["收盘"].tolist() == [11.0]
    week_frame, week_source = market.full_history_bars("sh600519", "week")
    assert week_source == "tencent_kline"
    assert week_frame["收盘"].tolist() == [11.0]
    month_frame, month_source = market.full_history_bars("hk00700", "month")
    assert month_source == "tencent_kline"
    assert month_frame["收盘"].tolist() == [11.0]
    assert calls == [
        ("day", "sh600519", 640),
        ("week", "sh600519", 640),
        ("month", "hk00700", 1000),
    ]