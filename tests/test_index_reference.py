"""官方指数对照（自定义指数 A 批）：接口字段、缺数据降级与缓存日期。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from stock_agent import index_reference, web
from stock_agent.database import Base, OfficialIndexCache, get_db

ALL_CODES = ["000001", "000300", "000905", "HSI", "HSCEI", "HSCI"]


@pytest.fixture(autouse=True)
def clear_index_cache():
    index_reference.clear_cache()
    yield
    index_reference.clear_cache()


def _quote(code: str) -> dict:
    return {
        "last": 100.0,
        "prev_close": 98.0,
        "change_pct": 2.04,
        "as_of": "2026-12-30 15:00:00",
        "source": "新浪财经",
    }


def _history() -> list[tuple[str, float]]:
    return [
        ("2025-12-29", 80.0),
        ("2025-12-30", 81.0),
        ("2025-12-31", 90.0),
        ("2026-11-28", 94.0),
        ("2026-11-30", 95.0),
        ("2026-12-29", 99.0),
    ]


def _weights(code: str) -> dict:
    hk = code in {"HSI", "HSCEI", "HSCI"}
    return {
        "bank_pct": None if hk else 13.32,
        "big4_pct": 13.31 if hk else (0.0 if code == "000905" else 3.08),
        "as_of": "2026-11-30",
        "source_name": "恒生指数公司资料表" if hk else "中证指数官网",
        "source_url": "https://example.test/source/" + code,
        "data_url": "https://example.test/file/" + code,
        "note": "",
    }


def _install(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(index_reference, "fetch_quote", lambda item: _quote(item.code))
    monkeypatch.setattr(index_reference, "fetch_history", lambda item: _history())
    monkeypatch.setattr(index_reference, "fetch_weights", lambda item: _weights(item.code))


def test_snapshot_has_six_official_indexes_and_required_fields(monkeypatch) -> None:
    _install(monkeypatch)

    body = index_reference.snapshot()

    items = body["items"]
    assert [item["code"] for item in items] == ALL_CODES
    assert [item["market"] for item in items] == ["A", "A", "A", "HK", "HK", "HK"]
    assert [item["name"] for item in items] == [
        "上证指数",
        "沪深300",
        "中证500",
        "恒生指数",
        "恒生中国企业指数",
        "恒生综合指数",
    ]
    assert body["notes"] == {
        "big4": "官方指数含四大行，仅作对照",
        "quote": "点位为第三方转发，以指数公司公布为准",
    }
    assert body["generated_at"]
    for item in items:
        assert item["official_url"].startswith("https://")
        assert item["quote"]["status"] == "ok"
        assert item["quote"]["last"] == 100.0
        assert item["quote"]["change_pct"] == 2.04
        assert item["quote"]["as_of"] == "2026-12-30 15:00:00"
        assert item["returns"]["status"] == "ok"
        assert item["returns"]["one_month_pct"] == pytest.approx(5.26)
        assert item["returns"]["ytd_pct"] == pytest.approx(11.11)
        assert item["returns"]["one_year_pct"] == pytest.approx(23.46)
        assert item["weights"]["status"] == "ok"
        assert item["weights"]["as_of"] == "2026-11-30"
        assert item["weights"]["source_url"] == "https://example.test/source/" + item["code"]
        assert item["weights"]["source_name"] in {"中证指数官网", "恒生指数公司资料表"}


def test_real_zero_big4_weight_is_kept_not_treated_as_missing(monkeypatch) -> None:
    _install(monkeypatch)

    body = index_reference.snapshot()
    csi500 = next(item for item in body["items"] if item["code"] == "000905")

    assert csi500["weights"]["status"] == "ok"
    assert csi500["weights"]["big4_pct"] == 0.0
    assert csi500["weights"]["as_of"] == "2026-11-30"


def test_short_history_leaves_missing_periods_null(monkeypatch) -> None:
    _install(monkeypatch)
    monkeypatch.setattr(
        index_reference,
        "fetch_history",
        lambda item: [("2026-07-09", 90.0), ("2026-11-30", 95.0), ("2026-12-29", 99.0)],
    )

    body = index_reference.snapshot()

    hsci = next(item for item in body["items"] if item["code"] == "HSCI")
    assert hsci["returns"]["one_month_pct"] == pytest.approx(5.26)
    assert hsci["returns"]["ytd_pct"] is None
    assert hsci["returns"]["one_year_pct"] is None


def test_quote_failure_degrades_to_unavailable_not_zero(monkeypatch) -> None:
    _install(monkeypatch)

    def failing_quote(item):
        if item.code == "000001":
            raise RuntimeError("sina down")
        return _quote(item.code)

    monkeypatch.setattr(index_reference, "fetch_quote", failing_quote)

    body = index_reference.snapshot()
    sh = next(item for item in body["items"] if item["code"] == "000001")

    assert sh["quote"]["status"] == "unavailable"
    assert sh["quote"]["last"] is None
    assert sh["quote"]["change_pct"] is None
    assert sh["quote"]["as_of"] is None
    # 行情取不到时，历史区间仍用日线算并带自己的日期，不用 0 冒充
    assert sh["returns"]["status"] == "ok"
    assert sh["returns"]["as_of"] == "2026-12-29"


def test_history_failure_leaves_returns_unavailable(monkeypatch) -> None:
    _install(monkeypatch)

    def failing_history(item):
        raise RuntimeError("history down")

    monkeypatch.setattr(index_reference, "fetch_history", failing_history)

    body = index_reference.snapshot()
    item = body["items"][0]

    assert item["quote"]["status"] == "ok"
    assert item["returns"]["status"] == "unavailable"
    assert item["returns"]["one_month_pct"] is None
    assert item["returns"]["ytd_pct"] is None
    assert item["returns"]["one_year_pct"] is None
    assert item["returns"]["as_of"] is None


def test_weights_failure_degrades_to_unavailable_not_zero(monkeypatch) -> None:
    _install(monkeypatch)

    def failing_weights(item):
        if item.code == "000300":
            raise RuntimeError("csindex down")
        return _weights(item.code)

    monkeypatch.setattr(index_reference, "fetch_weights", failing_weights)

    body = index_reference.snapshot()
    csi300 = next(item for item in body["items"] if item["code"] == "000300")

    assert csi300["weights"]["status"] == "unavailable"
    assert csi300["weights"]["bank_pct"] is None
    assert csi300["weights"]["big4_pct"] is None
    assert csi300["weights"]["as_of"] is None
    assert csi300["weights"]["source_url"].startswith("https://www.csindex.com.cn/")


def test_all_sources_down_still_returns_six_items_without_fake_values(monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(index_reference, "fetch_quote", boom)
    monkeypatch.setattr(index_reference, "fetch_history", boom)
    monkeypatch.setattr(index_reference, "fetch_weights", boom)

    body = index_reference.snapshot()

    assert [item["code"] for item in body["items"]] == ALL_CODES
    for item in body["items"]:
        assert item["quote"]["status"] == "unavailable"
        assert item["quote"]["last"] is None
        assert item["returns"]["status"] == "unavailable"
        assert item["returns"]["one_month_pct"] is None
        assert item["weights"]["status"] == "unavailable"
        assert item["weights"]["big4_pct"] is None


def test_stale_quote_cache_is_reused_with_its_own_date(monkeypatch) -> None:
    _install(monkeypatch)
    first = index_reference.snapshot()
    original = next(item for item in first["items"] if item["code"] == "000001")["quote"]

    monkeypatch.setattr(index_reference, "QUOTE_TTL_SECONDS", 0.0)

    def failing_quote(item):
        raise RuntimeError("quote down")

    monkeypatch.setattr(index_reference, "fetch_quote", failing_quote)

    second = index_reference.snapshot()
    cached = next(item for item in second["items"] if item["code"] == "000001")["quote"]

    assert cached["status"] == "cached"
    assert cached["last"] == original["last"]
    assert cached["as_of"] == "2026-12-30 15:00:00"
    assert cached["change_pct"] == original["change_pct"]


def test_stale_weights_cache_is_reused_with_its_own_as_of_date(monkeypatch) -> None:
    _install(monkeypatch)
    index_reference.snapshot()
    monkeypatch.setattr(index_reference, "WEIGHTS_TTL_SECONDS", 0.0)

    def failing_weights(item):
        raise RuntimeError("weights down")

    monkeypatch.setattr(index_reference, "fetch_weights", failing_weights)

    body = index_reference.snapshot()
    cached = next(item for item in body["items"] if item["code"] == "HSI")["weights"]

    assert cached["status"] == "cached"
    assert cached["big4_pct"] == 13.31
    assert cached["as_of"] == "2026-11-30"


def test_csindex_rows_sum_bank_and_big4_weights_and_read_date() -> None:
    header = [
        "日期Date",
        "指数代码 Index Code",
        "指数名称 Index Name",
        "指数英文名称Index Name(Eng)",
        "成份券代码Constituent Code",
        "成份券名称Constituent Name",
        "成份券英文名称Constituent Name(Eng)",
        "交易所Exchange",
        "交易所英文名称Exchange(Eng)",
        "权重(%)weight",
    ]
    rows = [
        [20261130, 1, "上证指数", "SSE Index", 601398, "工商银行", "ICBC", "上", "SSE", 3.899],
        [20261130, 1, "上证指数", "SSE Index", 601288, "农业银行", "ABC", "上", "SSE", 3.944],
        [20261130, 1, "上证指数", "SSE Index", 600000, "浦发银行", "SPDB", "上", "SSE", 0.547],
        [20261130, 1, "上证指数", "SSE Index", 601988, "中国银行", "BOC", "上", "SSE", 2.795],
        [20261130, 1, "上证指数", "SSE Index", 601939, "建设银行", "CCB", "上", "SSE", 0.42],
        [20261130, 1, "上证指数", "SSE Index", 600519, "贵州茅台", "MOUTAI", "上", "SSE", 1.5],
    ]

    summary = index_reference._summarize_csindex(header, rows)

    assert summary["as_of"] == "2026-11-30"
    assert summary["bank_pct"] == pytest.approx(11.61)
    assert summary["big4_pct"] == pytest.approx(11.06)
    assert summary["note"] == ""


def test_csindex_rows_without_big4_report_real_zero_with_note() -> None:
    header = [
        "日期Date",
        "成份券代码Constituent Code",
        "成份券名称Constituent Name",
        "权重(%)weight",
    ]
    rows = [[20261130, 1, "平安银行", 0.5], [20261130, 2, "万科A", 0.3]]

    summary = index_reference._summarize_csindex(header, rows)

    assert summary["bank_pct"] == pytest.approx(0.5)
    assert summary["big4_pct"] == 0.0
    assert "不含四大行" in summary["note"]


def test_hsi_factsheet_parser_reads_date_and_big4_only_from_main_table() -> None:
    pages = [
        "恒⽣指数\n2026年11⽉\n所有数据截⾄2026年11⽉30⽇",
        "成份股 (⾸50位)\n"
        "0939 CNE1000002H1 建设银⾏ ⾦融业 H股 6.36\n"
        "0700 KYG875721634 腾讯控股 资讯科技业 其他香港上市内地公司 7.20\n"
        "1398 CNE1000003G1 ⼯商银⾏ ⾦融业 H股 4.13\n"
        "3988 CNE1000001Z5 中国银⾏ ⾦融业 H股 2.82",
        "别的指数页\n1288 CNE100000Q43 农业银⾏ ⾦融业 1.89\n0999 某银行 ⾦融业 9.99",
    ]

    parsed = index_reference._parse_hsi_pages(pages, note="恒生指数成分不含农业银行")

    assert parsed["as_of"] == "2026-11-30"
    assert parsed["big4_pct"] == pytest.approx(13.31)
    assert parsed["bank_pct"] is None
    assert parsed["note"] == "恒生指数成分不含农业银行"


def test_hsi_factsheet_parser_raises_when_no_bank_rows_found() -> None:
    pages = [
        "所有数据截⾄2026年11⽉30⽇",
        "成份股 (⾸50位)\n0700 KYG875721634 腾讯控股 资讯科技业 7.20",
    ]

    with pytest.raises(ValueError):
        index_reference._parse_hsi_pages(pages, note="")


def test_sina_hk_rows_parser_keeps_only_valid_closes() -> None:
    rows = [
        {"date": "2026-07-09T00:00:00.000Z", "close": 3576.75},
        {"date": "2026-12-30T00:00:00.000Z", "close": "3253.83"},
        {"date": "", "close": 1.0},
        {"date": "2026-12-29", "close": 0},
        {"date": "2026-12-28", "close": None},
        "bad",
    ]

    assert index_reference._parse_sina_hk_rows(rows) == [
        ("2026-07-09", 3576.75),
        ("2026-12-30", 3253.83),
    ]
    assert index_reference._parse_sina_hk_rows(None) == []


def test_hsci_history_uses_sina_instead_of_tencent(monkeypatch) -> None:
    calls: dict[str, str] = {}

    def fake_sina(symbol: str):
        calls["sina"] = symbol
        return [("2026-12-29", 1.0)]

    def fake_tencent(symbol: str):
        calls["tencent"] = symbol
        return [("2026-12-29", 2.0)]

    monkeypatch.setattr(index_reference, "_sina_hk_history", fake_sina)
    monkeypatch.setattr(index_reference, "_tencent_history", fake_tencent)
    hsci = next(item for item in index_reference.OFFICIAL_INDEXES if item.code == "HSCI")
    hsi = next(item for item in index_reference.OFFICIAL_INDEXES if item.code == "HSI")

    assert index_reference.fetch_history(hsci) == [("2026-12-29", 1.0)]
    assert calls == {"sina": "HSCI"}
    assert index_reference.fetch_history(hsi) == [("2026-12-29", 2.0)]
    assert calls == {"sina": "HSCI", "tencent": "hkHSI"}


def test_api_endpoint_returns_indexes_and_degrades_without_500(tmp_path, monkeypatch) -> None:
    engine = create_engine(
        f"sqlite:///{tmp_path / 'indexes.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    def override_db():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    web.app.dependency_overrides[get_db] = override_db
    try:
        _install(monkeypatch)
        client = TestClient(web.app)

        response = client.get("/api/market/official-indexes")

        assert response.status_code == 200
        payload = response.json()
        assert [item["code"] for item in payload["items"]] == ALL_CODES
        assert payload["notes"]["big4"] == "官方指数含四大行，仅作对照"
        assert payload["notes"]["quote"] == "点位为第三方转发，以指数公司公布为准"

        index_reference.clear_cache()
        with factory() as session:
            session.query(OfficialIndexCache).delete()
            session.commit()

        def boom(*args, **kwargs):
            raise RuntimeError("network down")

        monkeypatch.setattr(index_reference, "fetch_quote", boom)
        monkeypatch.setattr(index_reference, "fetch_history", boom)
        monkeypatch.setattr(index_reference, "fetch_weights", boom)

        degraded = client.get("/api/market/official-indexes")
        assert degraded.status_code == 200
        body = degraded.json()
        assert len(body["items"]) == 6
        assert all(item["quote"]["status"] == "unavailable" for item in body["items"])
        assert all(item["weights"]["big4_pct"] is None for item in body["items"])
    finally:
        web.app.dependency_overrides.clear()


def test_cache_table_auto_created_and_survives_restart(tmp_path, monkeypatch) -> None:
    engine = create_engine(
        f"sqlite:///{tmp_path / 'cache.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    _install(monkeypatch)

    with factory() as session:
        first = index_reference.snapshot(db=session)
        assert session.query(OfficialIndexCache).count() == len(ALL_CODES) * 3
    assert first["items"][0]["quote"]["last"] == 100.0

    # 模拟重启：内存缓存清空、外网全部取不到，只靠数据库里的上次成功值
    index_reference.clear_cache()
    monkeypatch.setattr(index_reference, "QUOTE_TTL_SECONDS", 0.0)
    monkeypatch.setattr(index_reference, "HISTORY_TTL_SECONDS", 0.0)
    monkeypatch.setattr(index_reference, "WEIGHTS_TTL_SECONDS", 0.0)

    def boom(*args, **kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(index_reference, "fetch_quote", boom)
    monkeypatch.setattr(index_reference, "fetch_history", boom)
    monkeypatch.setattr(index_reference, "fetch_weights", boom)

    with factory() as session:
        second = index_reference.snapshot(db=session)

    item = second["items"][0]
    assert item["quote"]["status"] == "cached"
    assert item["quote"]["last"] == 100.0
    assert item["quote"]["as_of"] == "2026-12-30 15:00:00"
    assert item["returns"]["status"] == "ok"
    assert item["returns"]["one_month_pct"] == pytest.approx(5.26)
    assert item["weights"]["status"] == "cached"
    assert item["weights"]["as_of"] == "2026-11-30"
