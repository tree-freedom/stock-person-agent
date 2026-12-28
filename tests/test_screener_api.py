"""筛选接口的契约：面板没拉好要 202 而不是干等，坏条件要 400。"""

from __future__ import annotations

import time
from dataclasses import replace

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from stock_agent import screener, web
from stock_agent.config import Settings
from stock_agent.database import Base, get_db

_META = {
    "period": "20260930",
    "window_start": "2025-12-10",
    "window_end": "2026-12-10",
    "generated_at": "2026-12-10 20:00",
    "quoted": 2,
}


def _panel() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "code": ["000001", "000002"],
            "name": ["全中", "负债重"],
            "industry": ["半导体", "银行"],
            "net_cash": [100.0, -200.0],
            "pe_ttm": [5.0, 20.0],
            "price": [10.0, 8.0],
            "total_yield_pct": [6.0, 1.0],
        }
    )


_HK_META = {
    "market": "HK",
    "period": "",
    "generated_at": "2026-12-10 20:00",
    "quoted": 2,
}


def _hk_panel() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "code": ["00700", "00883"],
            "name": ["腾讯控股", "中国海洋石油"],
            "pe_ttm": [11.61, 6.29],
            "pb": [2.25, 1.1],
            "roe": [15.03, 14.44],
            "dividend_yield_pct": [1.52, 4.2],
            "market_cap": [3.17e12, 1.02e12],
            "float_cap": [3.17e12, 1.02e12],
            "price": [349.4, 22.5],
            "change_pct": [1.0, 2.0],
            "turnover_pct": [0.16, 0.5],
            "amount": [5.2e10, 2.0e9],
        }
    )


@pytest.fixture()
def client(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'screener.db'}",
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
    monkeypatch.setattr(web, "settings", replace(Settings(), ark_api_key="test-key"))
    monkeypatch.setattr(screener, "_PANEL_CACHE", {})
    monkeypatch.setattr(
        screener,
        "_BUILD",
        {
            market: {"status": "idle", "error": "", "started_at": 0.0}
            for market in screener.MARKETS
        },
    )
    monkeypatch.setattr(screener, "build_panel", lambda: (_panel(), _META))
    monkeypatch.setattr(screener, "build_hk_panel", lambda: (_hk_panel(), _HK_META))
    yield TestClient(web.app)
    web.app.dependency_overrides.clear()


def _with_panel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        screener, "_PANEL_CACHE", {"A": (time.monotonic(), (_panel(), _META))}
    )


def _movers_panel() -> pd.DataFrame:
    """榜单测试用面板：在筛选面板上补行情列，不改筛选用例共用的 _panel。"""
    frame = _panel().copy()
    frame["change_pct"] = [2.5, -1.2]
    frame["amount"] = [1e8, 2e8]
    frame["turnover_pct"] = [1.0, 2.0]
    frame["market_cap"] = [1e10, 2e10]
    frame["dividend_yield_pct"] = [3.0, 4.0]
    return frame


def _with_movers_panel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        screener, "_PANEL_CACHE", {"A": (time.monotonic(), (_movers_panel(), _META))}
    )


def _with_hk_panel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        screener, "_PANEL_CACHE", {"HK": (time.monotonic(), (_hk_panel(), _HK_META))}
    )


def test_metrics_endpoint_lists_the_whole_catalog(client) -> None:
    payload = client.get("/api/screener/metrics").json()

    assert payload["market"] == "A"
    assert [item["key"] for item in payload["metrics"]] == [m.key for m in screener.METRICS]
    assert {item["op"] for item in payload["operators"]} == set(screener.OPERATORS)
    assert payload["defaults"] == screener.DEFAULT_CONDITIONS
    assert payload["default_sort"] == "total_yield_pct"


def test_filter_without_a_panel_returns_202_and_starts_building(client) -> None:
    """第一次打开要拉一分多钟：接口必须立刻回，不能把请求挂到网关超时。"""
    response = client.post("/api/screener/filter", json={"conditions": screener.DEFAULT_CONDITIONS})

    assert response.status_code == 202
    body = response.json()
    assert body["ready"] is False
    assert body["state"]["status"] in {"building", "ready"}
    # 等后台线程收尾，别把面板留给后面的用例
    for _ in range(100):
        if screener.panel_state()["status"] == "ready":
            break
        time.sleep(0.02)


def test_filter_runs_on_the_cached_panel(client, monkeypatch: pytest.MonkeyPatch) -> None:
    _with_panel(monkeypatch)
    response = client.post("/api/screener/filter", json={"conditions": screener.DEFAULT_CONDITIONS})

    assert response.status_code == 200
    body = response.json()
    assert body["ready"] is True
    assert body["counts"] == {"universe": 2, "passed": 1, "returned": 1}
    assert [item["code"] for item in body["items"]] == ["000001"]
    assert body["period"] == "20260930"
    assert body["state"]["status"] == "ready"


def test_filter_rejects_a_metric_outside_the_catalog(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_panel(monkeypatch)
    response = client.post(
        "/api/screener/filter",
        json={"conditions": [{"metric": "股息率连续三年", "op": "gt", "value": 3}]},
    )

    assert response.status_code == 400
    assert "没有「股息率连续三年」这个指标" in response.json()["detail"]


def test_movers_without_a_panel_returns_202_and_starts_building(client) -> None:
    """榜单和筛选一样：面板没拉好先回 202，不让请求挂到网关超时。"""
    response = client.post("/api/screener/movers", json={"market": "A", "list": "gainers"})

    assert response.status_code == 202
    body = response.json()
    assert body["ready"] is False
    assert body["state"]["status"] in {"building", "ready"}
    for _ in range(100):
        if screener.panel_state()["status"] == "ready":
            break
        time.sleep(0.02)


def test_movers_returns_six_lists_for_both_markets(client, monkeypatch: pytest.MonkeyPatch) -> None:
    _with_movers_panel(monkeypatch)
    expected = {
        "gainers": "000001",
        "losers": "000002",
        "turnover": "000002",
        "turnover_rate": "000002",
        "mega_cap": "000002",
        "dividend": "000002",
    }
    for list_key, top_code in expected.items():
        response = client.post(
            "/api/screener/movers",
            json={"market": "A", "list": list_key, "limit": 1},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["ready"] is True
        assert body["list"] == list_key
        assert body["counts"] == {"universe": 2, "returned": 1}
        assert [item["code"] for item in body["items"]] == [top_code]
        assert body["items"][0]["market"] == "A"
        assert body["generated_at"] == "2026-12-10 20:00"
        assert body["state"]["status"] == "ready"

    _with_hk_panel(monkeypatch)
    hk = client.post("/api/screener/movers", json={"market": "HK", "list": "gainers"})
    assert hk.status_code == 200
    hk_body = hk.json()
    assert hk_body["market"] == "HK"
    assert hk_body["counts"]["universe"] == 2
    assert hk_body["items"][0]["code"] == "00883"
    assert hk_body["items"][0]["market"] == "HK"


def test_movers_filters_st_and_rejects_unknown_list(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    panel = pd.concat(
        [
            _movers_panel(),
            pd.DataFrame(
                [
                    {
                        "code": "000009",
                        "name": "ST退市股",
                        "industry": "其他",
                        "pe_ttm": 1.0,
                        "price": 1.0,
                        "change_pct": 20.0,
                        "amount": 9e8,
                        "turnover_pct": 9.0,
                        "market_cap": 9e10,
                        "dividend_yield_pct": 9.0,
                        "total_yield_pct": 9.0,
                    }
                ]
            ),
        ],
        ignore_index=True,
    )
    monkeypatch.setattr(
        screener, "_PANEL_CACHE", {"A": (time.monotonic(), (panel, _META))}
    )
    response = client.post("/api/screener/movers", json={"market": "A", "list": "gainers"})
    assert response.status_code == 200
    body = response.json()
    assert body["counts"]["universe"] == 2
    assert {item["code"] for item in body["items"]} == {"000001", "000002"}

    bad = client.post("/api/screener/movers", json={"market": "A", "list": "nope"})
    assert bad.status_code == 400
    assert "榜单" in bad.json()["detail"]


def test_filter_still_rejects_empty_conditions(client, monkeypatch: pytest.MonkeyPatch) -> None:
    """榜单不放开筛选的空条件校验：/api/screener/filter 仍然是 400。"""
    _with_panel(monkeypatch)
    response = client.post("/api/screener/filter", json={"conditions": []})
    assert response.status_code == 400
    assert "至少要有一条筛选条件" in response.json()["detail"]


def _preset_body(name: str = "低估值高分红") -> dict:
    return {
        "name": name,
        "conditions": [
            {"metric": "pe_ttm", "op": "lt", "value": 10},
            {"metric": "dividend_yield_pct", "op": "gt", "value": 4},
        ],
        "logic": "and",
        "sort": "dividend_yield_pct",
        "descending": True,
    }


def test_preset_can_be_saved_listed_and_deleted(client) -> None:
    created = client.post("/api/screener/presets", json=_preset_body())

    assert created.status_code == 200
    body = created.json()
    assert body["name"] == "低估值高分红"
    assert body["conditions"] == [
        {"metric": "pe_ttm", "op": "lt", "value": 10.0},
        {"metric": "dividend_yield_pct", "op": "gt", "value": 4.0},
    ]
    assert body["sort"] == "dividend_yield_pct"
    assert body["descending"] is True

    listed = client.get("/api/screener/presets").json()["items"]
    assert [item["name"] for item in listed] == ["低估值高分红"]

    assert client.delete(f"/api/screener/presets/{body['id']}").status_code == 200
    assert client.get("/api/screener/presets").json()["items"] == []
    assert client.delete(f"/api/screener/presets/{body['id']}").status_code == 404


def test_preset_rejects_what_the_filter_would_reject(client) -> None:
    """筛不了的条件也不许存：名字、指标、排序字段都要过同一套校验。"""
    assert client.post("/api/screener/presets", json=_preset_body("   ")).status_code == 400
    assert client.post("/api/screener/presets", json=_preset_body("x" * 41)).status_code == 400

    bad_metric = _preset_body()
    bad_metric["conditions"] = [{"metric": "股息率连续三年", "op": "gt", "value": 3}]
    assert client.post("/api/screener/presets", json=bad_metric).status_code == 400

    bad_sort = _preset_body()
    bad_sort["sort"] = "股息率连续三年"
    assert client.post("/api/screener/presets", json=bad_sort).status_code == 400

    assert client.get("/api/screener/presets").json()["items"] == []


def test_preset_list_is_capped(client) -> None:
    for index in range(web.MAX_PRESETS):
        saved = client.post("/api/screener/presets", json=_preset_body(f"第 {index} 套"))
        assert saved.status_code == 200

    over = client.post("/api/screener/presets", json=_preset_body("多出来的一套"))

    assert over.status_code == 400
    assert f"最多存 {web.MAX_PRESETS} 套" in over.json()["detail"]


def test_hk_metrics_endpoint_only_lists_hk_metrics(client) -> None:
    """港股目录只有 8 个指标，默认条件和默认排序也跟着换。"""
    payload = client.get("/api/screener/metrics?market=HK").json()

    assert payload["market"] == "HK"
    assert [item["key"] for item in payload["metrics"]] == [m.key for m in screener.HK_METRICS]
    assert payload["defaults"] == screener.HK_DEFAULT_CONDITIONS
    assert payload["default_sort"] == "dividend_yield_pct"


def test_hk_filter_runs_on_the_hk_panel(client, monkeypatch: pytest.MonkeyPatch) -> None:
    _with_hk_panel(monkeypatch)
    response = client.post(
        "/api/screener/filter",
        json={
            "market": "HK",
            "conditions": screener.HK_DEFAULT_CONDITIONS,
            "sort": "market_cap",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ready"] is True
    assert [item["code"] for item in body["items"]] == ["00883"]
    # 港股没有统一报告期，这一项是空的，页面不会显示
    assert body["period"] == ""


def test_hk_filter_rejects_an_a_share_metric(client, monkeypatch: pytest.MonkeyPatch) -> None:
    """A 股有、港股没有的指标要报「港股没有」，不能悄悄当成没条件。"""
    _with_hk_panel(monkeypatch)
    response = client.post(
        "/api/screener/filter",
        json={
            "market": "HK",
            "conditions": [{"metric": "net_cash", "op": "gt", "value": 0}],
        },
    )

    assert response.status_code == 400
    assert "港股没有「net_cash」这个指标" in response.json()["detail"]


def test_preset_keeps_its_market(client) -> None:
    """预设记着自己是哪个市场的；A 股指标存不进港股预设；不写市场就是 A 股。"""
    hk_body = {
        **_preset_body("港股低估值"),
        "market": "HK",
        "conditions": [{"metric": "pe_ttm", "op": "lt", "value": 10}],
        "sort": "market_cap",
    }
    created = client.post("/api/screener/presets", json=hk_body)

    assert created.status_code == 200
    assert created.json()["market"] == "HK"

    mixed = {
        **hk_body,
        "name": "混进来的",
        "conditions": [{"metric": "net_cash", "op": "gt", "value": 0}],
    }
    assert client.post("/api/screener/presets", json=mixed).status_code == 400

    plain = client.post("/api/screener/presets", json=_preset_body("默认市场"))
    assert plain.json()["market"] == "A"

def test_filter_carries_my_criteria_hits(client, monkeypatch) -> None:
    """筛出来每一行都要带上：命中我口径里的几条。"""
    client.get("/api/criteria")  # 播种默认口径
    _with_panel(monkeypatch)

    response = client.post(
        "/api/screener/filter",
        json={"conditions": [{"metric": "pe_ttm", "op": "lte", "value": 30}]},
    )

    assert response.status_code == 200
    rows = {row["name"]: (row["score"], row["total"]) for row in response.json()["items"]}
    # 测试面板里能评的只有 PE 和股东回报率两条：全中的那只 2/2，负债重的那只 0/2
    assert rows == {"全中": (2, 2), "负债重": (0, 2)}


def test_min_hits_drops_rows_that_miss_my_criteria(client, monkeypatch) -> None:
    """命中下限：至少命中我几条口径，不够的不给看。"""
    client.get("/api/criteria")
    _with_panel(monkeypatch)

    response = client.post(
        "/api/screener/filter",
        json={
            "conditions": [{"metric": "pe_ttm", "op": "lte", "value": 30}],
            "min_hits": 2,
        },
    )

    assert response.status_code == 200
    assert [row["name"] for row in response.json()["items"]] == ["全中"]


def test_cached_panel_makes_the_filter_ready(client) -> None:
    """扫描时顺手把面板放进缓存：筛选不用再等一分钟拉数。"""
    screener.cache_panel("A", _panel(), _META)

    response = client.post(
        "/api/screener/filter",
        json={"conditions": [{"metric": "pe_ttm", "op": "lte", "value": 30}]},
    )

    assert response.status_code == 200
    assert response.json()["ready"] is True


def test_filter_carries_style_match(client, monkeypatch) -> None:
    """像不像我买过的：和推荐那一路用同一套画像。"""
    _with_panel(monkeypatch)
    monkeypatch.setattr(
        web.style,
        "load_profile",
        lambda db: {
            "samples": [
                {"market": "A", "code": "000001", "name": "我买过的", "pe_ttm": 5.0},
                {"market": "A", "code": "000002", "name": "另一只", "pe_ttm": 8.0},
            ],
            "negatives": [],
        },
    )

    response = client.post(
        "/api/screener/filter",
        json={"conditions": [{"metric": "pe_ttm", "op": "lte", "value": 30}]},
    )

    assert response.status_code == 200
    row = response.json()["items"][0]
    # 这一行本身就在样本里：比出来的只能是「另一只」，不能是自己
    assert row["style_match"] == "另一只"
    assert 0 <= row["style_score"] < 100

def test_hk_metrics_endpoint_exposes_research_presets(client) -> None:
    """港股指标接口下发 4 个可编辑研究预置，A 股不给；旧默认条件和排序不变。"""
    payload = client.get("/api/screener/metrics?market=HK").json()

    assert payload["research_presets"] == screener.research_presets("HK")
    assert [item["name"] for item in payload["research_presets"]] == [
        "严格净净资产",
        "净现金>市值",
        "宽口径深价值",
        "风险观察",
    ]
    assert payload["defaults"] == screener.HK_DEFAULT_CONDITIONS
    assert payload["default_sort"] == "dividend_yield_pct"
    metrics = {item["key"]: item for item in payload["metrics"]}
    assert metrics["pb_self"]["label"] == "市净率(自算)"
    assert metrics["market_cap_check"]["kind"] == "text"

    a_share = client.get("/api/screener/metrics?market=A").json()
    assert a_share["research_presets"] == []
    assert a_share["defaults"] == screener.DEFAULT_CONDITIONS
    assert a_share["default_sort"] == "total_yield_pct"


def test_hk_research_preset_runs_through_filter_api(client, monkeypatch) -> None:
    """预置条件可以从接口直接提交筛选；文字条件、排序、空态和坏运算符都对。"""
    panel = pd.DataFrame(
        [
            {
                "code": "00909",
                "name": "明源云",
                "sector_group": "其他",
                "board": "主板",
                "listing_years": 6.2,
                "market_cap_check": "ok",
                "stale_days": 181.0,
                "market_cap": 1.3e9,
                "adt20": 2.6e6,
                "mc_to_ncav": 0.45,
                "adj_ncav_to_mc": 1.95,
                "net_cash_strict": 1.6e9,
                "net_cash_strict_to_mc": 1.2,
                "pb_self": 0.28,
                "dividend_yield_pct": 13.9,
            },
            {
                "code": "01516",
                "name": "融创服务",
                "sector_group": "物业管理",
                "board": "主板",
                "listing_years": 6.0,
                "market_cap_check": "ok",
                "stale_days": 181.0,
                "market_cap": 1.95e9,
                "adt20": 1.4e6,
                "mc_to_ncav": 0.58,
                "adj_ncav_to_mc": 1.5,
                "net_cash_strict": 1.0,
                "net_cash_strict_to_mc": 0.1,
                "pb_self": 0.32,
                "dividend_yield_pct": 2.0,
            },
        ]
    )
    monkeypatch.setattr(
        screener, "_PANEL_CACHE", {"HK": (time.monotonic(), (panel, _HK_META))}
    )
    presets = {
        item["key"]: item
        for item in client.get("/api/screener/metrics?market=HK").json()["research_presets"]
    }
    strict = presets["strict_net_net"]

    response = client.post(
        "/api/screener/filter",
        json={
            "market": "HK",
            "conditions": strict["conditions"],
            "logic": strict["logic"],
            "sort": strict["sort"],
            "descending": strict["descending"],
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ready"] is True
    assert [item["code"] for item in body["items"]] == ["00909"]
    assert body["counts"]["passed"] == 1
    assert body["steps"][0]["value"] == "其他"
    assert body["steps"][1]["value"] == "主板"
    assert body["steps"][-1]["remaining"] == 1

    empty = client.post(
        "/api/screener/filter",
        json={
            "market": "HK",
            "conditions": [{"metric": "board", "op": "eq", "value": "GEM"}],
            "sort": "mc_to_ncav",
            "descending": False,
        },
    )
    assert empty.status_code == 200
    empty_body = empty.json()
    assert empty_body["counts"] == {"universe": 2, "passed": 0, "returned": 0}
    assert empty_body["items"] == []
    assert empty_body["steps"][0]["remaining"] == 0
    assert empty_body["steps"][0]["value"] == "GEM"

    bad = client.post(
        "/api/screener/filter",
        json={
            "market": "HK",
            "conditions": [{"metric": "board", "op": "gt", "value": "主板"}],
        },
    )
    assert bad.status_code == 400
    assert "是文字，只能用 = 或 ≠" in bad.json()["detail"]
