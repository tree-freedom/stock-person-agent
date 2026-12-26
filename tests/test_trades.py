"""决策记录层的测试：流水认得准不准，持仓算得对不对，画像出不出网。

重点是那些「算错了但看起来还挺像」的坑：
- 「买断式回购」被当成买入；
- 卖出数量导成负数，持仓反而变多；
- 送转之后成本和持有天数算歪；
- 同一天同价同量的两笔真实成交被并成一笔；
- stats 口径里夹带了金额。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import web
from stock_agent.database import (
    Base,
    SecurityIndustry,
    Trade,
    ValuationSample,
    ensure_schema,
    get_db,
)
from stock_agent.trades import (
    OUTBOUND_SCOPE,
    TradeImportError,
    TradeNotFound,
    behavior_features,
    delete_trade,
    import_trades,
    latest_profile,
    list_trades,
    parse_broker_file,
    positions,
    profile_payload,
    profile_summary,
    record_trade,
    save_profile_snapshot,
    update_trade,
)


def _factory() -> sessionmaker:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _csv(rows: list[str], *, header: int = 0) -> bytes:
    return "\n".join(rows).encode("utf-8")


HEADER = "成交日期,证券代码,证券名称,业务名称,成交价格,成交数量,成交金额,成交编号"


def test_parse_finds_header_below_preamble() -> None:
    """券商导出前面常有「客户号/姓名」抬头，表头不一定在第一行。"""
    data = _csv(
        [
            "客户号:88888888",
            "姓名:张三",
            "",
            HEADER,
            "2026-03-02,600001,浦发银行,证券买入,10.00,1000,10000.00,D001",
        ]
    )
    preview = parse_broker_file(data, "flow.csv")
    assert preview["header_row"] == 4
    assert preview["missing"] == []
    assert preview["total"] == 1
    row = preview["rows"][0]
    assert row["code"] == "600001"
    assert row["side"] == "buy"
    assert row["price"] == 10.0
    assert row["shares"] == 1000.0
    assert row["deal_id"] == "D001"


def test_non_trade_rows_do_not_move_positions() -> None:
    """「买断式回购」「融券卖出」不是我的买卖，不能当成买入/卖出。"""
    data = _csv(
        [
            HEADER,
            "2026-03-02,204001,逆回购,买断式回购,1.98,1000,1980.00,D001",
            "2026-03-03,600001,浦发银行,融券卖出,10.00,100,1000.00,D002",
            "2026-03-04,600001,浦发银行,银证转账,10.00,100,1000.00,D003",
        ]
    )
    preview = parse_broker_file(data, "flow.csv")
    assert all(row["side"] == "other" for row in preview["rows"])
    assert preview["counts"].get("other") == 3


def test_single_character_side_only_matches_whole_cell() -> None:
    """方向格只有一个「买」字才算买入；「买入委托撤单」不算。"""
    data = _csv(
        [
            HEADER,
            "2026-03-02,600001,浦发银行,买,10.00,100,1000.00,D001",
            "2026-03-03,600001,浦发银行,买入委托,10.00,100,1000.00,D002",
        ]
    )
    preview = parse_broker_file(data, "flow.csv")
    assert preview["rows"][0]["side"] == "buy"
    assert preview["rows"][1]["side"] == "other"


def test_negative_sell_quantity_reduces_position() -> None:
    """有的券商把卖出数量导成负数：持仓必须变少，不能变多。"""
    factory = _factory()
    with factory() as session:
        import_trades(
            session,
            _csv(
                [
                    HEADER,
                    "2026-03-02,600001,浦发银行,证券买入,10.00,1000,10000.00,D001",
                    "2026-03-05,600001,浦发银行,证券卖出,12.00,-400,4800.00,D002",
                ]
            ),
            "flow.csv",
        )
        book = positions(session)
        assert len(book) == 1
        assert book[0]["shares"] == 600.0
        # 成本按移动加权：1000 股 10 元卖掉 400 股 → 剩 6000 元成本、600 股
        assert book[0]["avg_cost"] == 10.0


def test_split_dilutes_cost_and_keeps_holding_days_sane() -> None:
    """送转：股数变多、每股成本摊薄，卖出收益率不能离谱。"""
    factory = _factory()
    with factory() as session:
        import_trades(
            session,
            _csv(
                [
                    HEADER,
                    "2026-03-02,600001,浦发银行,证券买入,10.00,1000,10000.00,D001",
                    "2026-06-02,600001,浦发银行,送股,5.00,1000,0.00,D002",
                    "2026-09-02,600001,浦发银行,证券卖出,6.00,2000,12000.00,D003",
                ]
            ),
            "flow.csv",
        )
        book = positions(session)
        assert book == []  # 全卖光了
        features = behavior_features(session)
        # 送转后成本 5 元，卖 6 元 → 收益 20%
        assert features["realized_avg_pct"] == 20.0


def test_same_day_same_price_fills_stay_separate_with_deal_id() -> None:
    """有成交编号：同一天同价同量的两笔是两笔，不能并成一笔。"""
    factory = _factory()
    with factory() as session:
        result = import_trades(
            session,
            _csv(
                [
                    HEADER,
                    "2026-03-02,600001,浦发银行,证券买入,10.00,100,1000.00,D001",
                    "2026-03-02,600001,浦发银行,证券买入,10.00,100,1000.00,D002",
                ]
            ),
            "flow.csv",
        )
        assert result["inserted"] == 2
        assert len(list_trades(session)) == 2


def test_duplicate_rows_are_reported_and_not_double_counted() -> None:
    """没有成交编号：重复行只算一笔，但要在预览里说出来。"""
    factory = _factory()
    with factory() as session:
        rows = [
            "成交日期,证券代码,证券名称,业务名称,成交价格,成交数量,成交金额",
            "2026-03-02,600001,浦发银行,证券买入,10.00,100,1000.00",
            "2026-03-02,600001,浦发银行,证券买入,10.00,100,1000.00",
        ]
        preview = parse_broker_file(_csv(rows), "flow.csv")
        assert any("完全一样" in text for text in preview["warnings"])
        result = import_trades(session, _csv(rows), "flow.csv")
        assert result["inserted"] == 1
        assert result["skipped"] == 1


def test_same_deal_id_from_another_account_is_kept() -> None:
    """成交编号只在一家账户里唯一：同号但不同代码/日期的两笔都要留着。"""
    factory = _factory()
    with factory() as session:
        result = import_trades(
            session,
            _csv(
                [
                    HEADER,
                    "2026-03-02,600001,浦发银行,证券买入,10.00,100,1000.00,D001",
                    "2026-04-02,600002,浦发银行,证券买入,11.00,100,1100.00,D001",
                ]
            ),
            "flow.csv",
        )
        assert result["inserted"] == 2


def test_import_is_idempotent() -> None:
    """同一份文件导两次，不会变成两倍。"""
    factory = _factory()
    with factory() as session:
        data = _csv(
            [
                HEADER,
                "2026-03-02,600001,浦发银行,证券买入,10.00,1000,10000.00,D001",
            ]
        )
        first = import_trades(session, data, "flow.csv")
        second = import_trades(session, data, "flow.csv")
        assert first["inserted"] == 1
        assert second["inserted"] == 0
        assert second["skipped"] == 1
        assert len(list_trades(session)) == 1


def test_import_rejects_file_without_required_columns() -> None:
    factory = _factory()
    with factory() as session:
        with pytest.raises(TradeImportError):
            import_trades(session, _csv(["日期,价格\n2026-03-02,10.00"]), "flow.csv")


def test_record_trade_normalizes_date_and_rejects_garbage() -> None:
    factory = _factory()
    with factory() as session:
        row = record_trade(
            session,
            market="A",
            code="600001",
            side="buy",
            trade_date="2026/3/2",
            price=10.0,
            shares=100,
        )
        assert row["trade_date"] == "2026-03-02"
        with pytest.raises(TradeImportError):
            record_trade(
                session,
                market="A",
                code="600001",
                side="buy",
                trade_date="下周二",
            )
        with pytest.raises(TradeImportError):
            record_trade(
                session,
                market="A",
                code="  ",
                side="buy",
                trade_date="2026-03-02",
            )  # 代码为空
        with pytest.raises(TradeImportError):
            record_trade(
                session,
                market="A",
                code="600001",
                side="short",
                trade_date="2026-03-02",
            )  # 动作不认识


def test_percentile_only_looks_at_three_years() -> None:
    """买入当天的 PE 分位：只看最近三年，更早的样本不算数。"""
    factory = _factory()
    with factory() as session:
        # 窗口外样本：2022 年，比买入日早四年多
        session.add(
            ValuationSample(market="A", code="600001", date="2022-01-10", pe=0.5, pb=0.1)
        )
        # 窗口内 30 个周频样本，PE 都是 50
        for index in range(30):
            session.add(
                ValuationSample(
                    market="A",
                    code="600001",
                    date=f"2025-{(index % 12) + 1:02d}-{(index % 27) + 1:02d}",
                    pe=50.0,
                    pb=5.0,
                )
            )
        # 买入当天最新的一个样本：PE 只有 5，是窗口里的最低点
        session.add(
            ValuationSample(market="A", code="600001", date="2026-01-10", pe=5.0, pb=0.5)
        )
        session.commit()
        record_trade(
            session,
            market="A",
            code="600001",
            side="buy",
            trade_date="2026-03-02",
            price=10.0,
            shares=1000,
        )
        features = behavior_features(session)
        assert features["pe_percentile_covered"] == 1
        # 窗口内 31 个样本，只有 1 个不高于当前值 → 3.2%
        # 窗口外的 2022 年那个 0.5 若被算进来，会变成 2/32 = 6.3%
        assert features["pe_percentile_median"] == 3.2


def test_stats_scope_carries_no_amount() -> None:
    """stats 口径：没有代码、没有金额。"""
    factory = _factory()
    with factory() as session:
        record_trade(
            session,
            market="A",
            code="600001",
            side="buy",
            trade_date="2026-03-02",
            price=10.0,
            shares=1000,
        )
        payload = profile_payload(session, "stats")
        assert "trades" not in payload
        assert "invested_total" not in payload["features"]


def test_outbound_scope_is_raw_per_user_decision() -> None:
    """用户拍板：原始流水全给模型。"""
    factory = _factory()
    with factory() as session:
        record_trade(
            session,
            market="A",
            code="600001",
            side="buy",
            trade_date="2026-03-02",
            price=10.0,
            shares=1000,
        )
        assert OUTBOUND_SCOPE == "raw"
        payload = profile_payload(session)
        assert payload["trades"][0]["code"] == "600001"
        assert payload["features"]["invested_total"] == 10000.0


def test_profile_summary_only_states_facts() -> None:
    """画像只说事实，不评价我该不该买。"""
    factory = _factory()
    with factory() as session:
        record_trade(
            session,
            market="A",
            code="600001",
            side="buy",
            trade_date="2026-03-02",
            price=10.0,
            shares=1000,
        )
        summary = profile_summary(behavior_features(session))
        assert "1 笔" in summary
        for forbidden in ("该买", "建议", "偏便宜", "应该买"):
            assert forbidden not in summary


def test_import_writes_profile_snapshot() -> None:
    """导入后自动存一份画像：以后能看出我的风格怎么变的。"""
    factory = _factory()
    with factory() as session:
        import_trades(
            session,
            _csv(
                [
                    HEADER,
                    "2026-03-02,600001,浦发银行,证券买入,10.00,1000,10000.00,D001",
                ]
            ),
            "flow.csv",
        )
        snapshot = latest_profile(session)
        assert snapshot is not None
        assert snapshot["trade_count"] == 1
        assert snapshot["model"] == "import"


def test_profile_snapshot_records_features() -> None:
    factory = _factory()
    with factory() as session:
        record_trade(
            session,
            market="A",
            code="600001",
            side="buy",
            trade_date="2026-03-02",
            price=10.0,
            shares=1000,
        )
        snapshot = save_profile_snapshot(session)
        assert snapshot["trade_count"] == 1
        assert "1 笔" in snapshot["summary"]


def test_industry_and_valuation_join_trades() -> None:
    """买入的行业和估值分位能从库里对上。"""
    factory = _factory()
    with factory() as session:
        session.add(
            SecurityIndustry(market="A", code="600001", level1="银行", source="sw")
        )
        for index in range(30):
            session.add(
                ValuationSample(
                    market="A",
                    code="600001",
                    date=f"2025-{(index % 12) + 1:02d}-{(index % 27) + 1:02d}",
                    pe=10.0,
                    pb=1.0,
                )
            )
        session.commit()
        record_trade(
            session,
            market="A",
            code="600001",
            side="buy",
            trade_date="2026-03-02",
            price=10.0,
            shares=1000,
        )
        features = behavior_features(session)
        assert features["industries"] == {"银行": 1}
        assert features["pe_percentile_covered"] == 1


def test_web_api_records_and_lists() -> None:
    factory = _factory()
    with factory() as session:
        web.app.dependency_overrides[get_db] = lambda: session
        try:
            client = TestClient(web.app)
            response = client.post(
                "/api/trades",
                json={
                    "market": "A",
                    "code": "600001",
                    "side": "buy",
                    "trade_date": "2026-03-02",
                    "price": 10.0,
                    "shares": 1000,
                    "reason": "估值分位低",
                },
            )
            assert response.status_code == 200
            assert response.json()["trade_date"] == "2026-03-02"

            listed = client.get("/api/trades").json()
            assert len(listed["items"]) == 1

            book = client.get("/api/positions").json()
            assert book["items"][0]["shares"] == 1000.0

            profile = client.get("/api/profile").json()
            assert profile["features"]["trade_count"] == 1
            assert "1 笔" in profile["summary"]
        finally:
            web.app.dependency_overrides.clear()


def test_web_api_import_preview_then_import() -> None:
    factory = _factory()
    with factory() as session:
        web.app.dependency_overrides[get_db] = lambda: session
        try:
            client = TestClient(web.app)
            data = _csv(
                [
                    HEADER,
                    "2026-03-02,600001,浦发银行,证券买入,10.00,1000,10000.00,D001",
                ]
            )
            preview = client.post(
                "/api/trades/import/preview",
                files={"file": ("flow.csv", data, "text/csv")},
            )
            assert preview.status_code == 200
            assert preview.json()["total"] == 1
            # 预览不写库
            assert session.scalar(select(Trade)) is None

            imported = client.post(
                "/api/trades/import",
                files={"file": ("flow.csv", data, "text/csv")},
            )
            assert imported.status_code == 200
            assert imported.json()["inserted"] == 1
            assert session.scalar(select(Trade)) is not None
        finally:
            web.app.dependency_overrides.clear()


def test_record_trade_keeps_fee_separate_from_amount() -> None:
    """手续费单独记，不摊进成交金额和成本。"""
    factory = _factory()
    with factory() as session:
        row = record_trade(
            session,
            market="A",
            code="600001",
            side="buy",
            trade_date="2026-03-02",
            price=10.0,
            shares=1000,
            fee=5.02,
            reason="试一笔",
        )
        assert row["fee"] == 5.02
        assert row["amount"] == 10000.0
        with pytest.raises(TradeImportError):
            record_trade(
                session,
                market="A",
                code="600001",
                side="buy",
                trade_date="2026-03-02",
                fee=-1,
            )


def test_record_trade_api_accepts_fee() -> None:
    """POST /api/trades 带 fee 能存进去、列表能读回。"""
    factory = _factory()
    with factory() as session:
        web.app.dependency_overrides[get_db] = lambda: session
        try:
            client = TestClient(web.app)
            resp = client.post(
                "/api/trades",
                json={
                    "market": "A",
                    "code": "600001",
                    "side": "buy",
                    "trade_date": "2026-03-02",
                    "price": 10.0,
                    "shares": 100,
                    "fee": 5.02,
                    "reason": "试一笔",
                },
            )
            assert resp.status_code == 200
            assert resp.json()["fee"] == 5.02
            assert resp.json()["amount"] == 1000.0
            listing = client.get("/api/trades").json()["items"]
            assert listing[0]["fee"] == 5.02
        finally:
            web.app.dependency_overrides.clear()


def test_ensure_schema_adds_fee_to_old_trades_table() -> None:
    """老库的 trades 表没有 fee 列：启动时补一次，重复跑不报错。"""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    old_columns = (
        "id INTEGER PRIMARY KEY, market VARCHAR(8), code VARCHAR(16), name VARCHAR(128), "
        "side VARCHAR(16), trade_date VARCHAR(10), price FLOAT, shares FLOAT, "
        "amount FLOAT, reason TEXT, raw_side VARCHAR(32), source VARCHAR(64), "
        "fingerprint VARCHAR(64), created_at DATETIME, updated_at DATETIME"
    )
    with engine.begin() as conn:
        conn.execute(text(f"CREATE TABLE trades ({old_columns})"))
    ensure_schema(engine)
    ensure_schema(engine)
    columns = {column["name"] for column in inspect(engine).get_columns("trades")}
    assert "fee" in columns


def test_update_manual_trade_recomputes_amount_and_fee() -> None:
    """改手动记录：成交金额按新价格 × 股数重算，手续费照旧单独记。"""
    factory = _factory()
    with factory() as session:
        row = record_trade(
            session,
            market="A",
            code="600001",
            side="buy",
            trade_date="2026-03-02",
            price=10.0,
            shares=1000,
            fee=5.0,
            reason="记错了",
            name="浦发银行",
        )
        updated = update_trade(
            session,
            row["id"],
            side="sell",
            trade_date="2026-03-05",
            price=12.5,
            shares=400,
            fee=3.21,
            reason="卖出 400 股",
        )
        assert updated["id"] == row["id"]
        assert updated["market"] == "A"
        assert updated["code"] == "600001"
        assert updated["name"] == "浦发银行"
        assert updated["side"] == "sell"
        assert updated["trade_date"] == "2026-03-05"
        assert updated["price"] == 12.5
        assert updated["shares"] == 400.0
        assert updated["amount"] == 5000.0
        assert updated["fee"] == 3.21
        assert updated["reason"] == "卖出 400 股"
        assert updated["source"] == "manual"
        # 改成持有：价格股数可空，金额跟着空
        held = update_trade(
            session, row["id"], side="hold", trade_date="2026-03-06", fee=None, reason="只是记着"
        )
        assert held["amount"] is None
        assert held["fee"] is None
        assert held["side"] == "hold"
        with pytest.raises(TradeImportError):
            update_trade(session, row["id"], side="buy", trade_date="2026-03-06", fee=-1)
        with pytest.raises(TradeImportError):
            update_trade(session, row["id"], side="乱写", trade_date="2026-03-06")
        with pytest.raises(TradeNotFound):
            update_trade(session, 99999, side="buy", trade_date="2026-03-06")
        with pytest.raises(TradeNotFound):
            delete_trade(session, 99999)


def test_update_and_delete_trade_api_only_manual() -> None:
    """PATCH / DELETE /api/trades/{id}：手动记录能改能删，导入的流水不行。"""
    factory = _factory()
    with factory() as session:
        web.app.dependency_overrides[get_db] = lambda: session
        try:
            client = TestClient(web.app)
            created = client.post(
                "/api/trades",
                json={
                    "market": "A",
                    "code": "600001",
                    "side": "buy",
                    "trade_date": "2026-03-02",
                    "price": 10.0,
                    "shares": 1000,
                    "fee": 5.0,
                    "reason": "手动一笔",
                },
            ).json()
            patched = client.patch(
                f"/api/trades/{created['id']}",
                json={
                    "side": "reduce",
                    "trade_date": "2026-03-03",
                    "price": 11.0,
                    "shares": 500,
                    "fee": 2.5,
                    "reason": "少卖了一半",
                },
            )
            assert patched.status_code == 200
            body = patched.json()
            assert body["side"] == "reduce"
            assert body["shares"] == 500.0
            assert body["amount"] == 5500.0
            assert body["fee"] == 2.5
            assert body["reason"] == "少卖了一半"
            assert client.get("/api/trades").json()["items"][0]["amount"] == 5500.0

            # 导入的流水不能改 / 删
            imported = Trade(
                market="A",
                code="600000",
                name="浦发银行",
                side="buy",
                trade_date="2026-01-05",
                price=10.0,
                shares=1000,
                amount=10000.0,
                reason="",
                source="tzzb",
                fingerprint="fp-imported",
            )
            session.add(imported)
            session.commit()
            resp = client.patch(
                f"/api/trades/{imported.id}",
                json={"side": "sell", "trade_date": "2026-01-06", "price": 9.0, "shares": 100},
            )
            assert resp.status_code == 400
            assert "手动" in resp.json()["detail"]
            resp = client.delete(f"/api/trades/{imported.id}")
            assert resp.status_code == 400
            assert session.get(Trade, imported.id) is not None

            # 不存在 → 404
            assert (
                client.patch(
                    "/api/trades/99999",
                    json={"side": "buy", "trade_date": "2026-03-02"},
                ).status_code
                == 404
            )
            assert client.delete("/api/trades/99999").status_code == 404

            # 删除手动记录：列表、持仓和画像跟着变，再删一次 404
            gone = client.delete(f"/api/trades/{created['id']}")
            assert gone.status_code == 200
            assert gone.json() == {"ok": True}
            assert [row["id"] for row in client.get("/api/trades").json()["items"]] == [imported.id]
            book = client.get("/api/positions").json()["items"]
            assert [item["code"] for item in book] == ["600000"]
            assert client.get("/api/profile").json()["features"]["trade_count"] == 1
            assert client.delete(f"/api/trades/{created['id']}").status_code == 404
        finally:
            web.app.dependency_overrides.clear()
