"""投资账本（caishen-mcp）真实格式的导入测试。

重点是那些「看起来像交易、其实不是」的坑：
- 逆回购（R-001 / GC001）在账本里写的是「买入/卖出」，但它不是股票买卖；
- 「派息」是分红，「持仓」是成本价调整，都不该动持仓；
- 流水只有窗口内的买卖，算不出现在的持仓：持仓以券商快照为准；
- 账本没有成交编号，同一天同价同量的两笔只能靠六个字段认。
"""

from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import web
from stock_agent.database import Base, PositionSnapshot, Trade, get_db
from stock_agent.trades import (
    delete_trade,
    import_mcp_positions,
    import_mcp_trades,
    import_trades,
    list_trades,
    parse_mcp_money_history,
    positions,
    record_trade,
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


HK_BUY = {
    "accountType": "3",
    "stockCode": "00700",
    "stockName": "示例科技",
    "entryDate": "2025-11-11",
    "opName": "买入",
    "entryPrice": "300.0000",
    "entryCount": "100",
    "entryMoney": "30000.0000",
    "feeTotal": "0.0000",
    "remark": "看好长期",
}

HK_SELL = {
    "accountType": "3",
    "stockCode": "00700",
    "stockName": "示例科技",
    "entryDate": "2026-03-25",
    "opName": "卖出",
    "entryPrice": "420.0000",
    "entryCount": "40",
    "entryMoney": "16800.0000",
    "feeTotal": "0.0000",
    "remark": "",
}

A_BUY = {
    "accountType": "1",
    "stockCode": "600000",
    "stockName": "示例银行",
    "entryDate": "2026-01-05",
    "opName": "买入",
    "entryPrice": "10.0000",
    "entryCount": "1000",
    "entryMoney": "10000.0000",
    "feeTotal": "5.0200",
    "remark": "",
}

DIVIDEND = {
    "accountType": "3",
    "stockCode": "00700",
    "stockName": "示例科技",
    "entryDate": "2026-06-11",
    "opName": "派息",
    "entryPrice": "",
    "entryCount": "",
    "entryMoney": "150.0000",
    "remark": "每股股息1.5元",
}

POSITION_ADJUST = {
    "accountType": "3",
    "stockCode": "00700",
    "stockName": "示例科技",
    "entryDate": "2025-10-21",
    "opName": "持仓",
    "entryPrice": "310.0000",
    "entryCount": "200",
    "entryMoney": "0.0000",
    "remark": "修改成本价为310; 修改持仓数量为200",
}

REPO_REVERSE = {
    "accountType": "1",
    "stockCode": "131810",
    "stockName": "R-001",
    "entryDate": "2025-06-03",
    "opName": "卖出",
    "entryPrice": "1.4350",
    "entryCount": "330",
    "entryMoney": "33001.3000",
    "remark": "",
}

REPO_TREASURY = {
    "accountType": "1",
    "stockCode": "204001",
    "stockName": "GC001",
    "entryDate": "2025-05-14",
    "opName": "卖出",
    "entryPrice": "1.4500",
    "entryCount": "15",
    "entryMoney": "15000.6000",
    "remark": "",
}

ALL_ROWS = [
    HK_BUY,
    HK_SELL,
    A_BUY,
    DIVIDEND,
    POSITION_ADJUST,
    REPO_REVERSE,
    REPO_TREASURY,
]


def test_maps_account_type_direction_and_fields() -> None:
    """账户分组决定市场，方向只有四种说法，备注就是我的理由。"""
    preview = parse_mcp_money_history(ALL_ROWS)
    rows = {(row["code"], row["trade_date"]): row for row in preview["rows"]}

    hk = rows[("00700", "2025-11-11")]
    assert hk["market"] == "HK"
    assert hk["side"] == "buy"
    assert hk["price"] == 300.0
    assert hk["shares"] == 100.0
    assert hk["amount"] == 30000.0
    assert hk["reason"] == "看好长期"
    assert hk["raw_side"] == "买入"

    a = rows[("600000", "2026-01-05")]
    assert a["market"] == "A"
    assert a["side"] == "buy"


def test_reverse_repo_is_not_a_stock_trade() -> None:
    """R-001 / GC001 写的是买卖，但回购不是股票买卖。"""
    preview = parse_mcp_money_history(ALL_ROWS)
    repos = [row for row in preview["rows"] if row["code"] in {"131810", "204001"}]
    assert len(repos) == 2
    assert all(row["side"] == "other" for row in repos)
    assert all("逆回购" in row["warning"] for row in repos)
    assert preview["counts"].get("other") == 3  # 两只回购 + 一条持仓调整


def test_dividend_and_adjust_do_not_move_position() -> None:
    """派息是分红，持仓是成本价调整：都不该动股数。"""
    factory = _factory()
    with factory() as session:
        import_mcp_trades(session, [DIVIDEND, POSITION_ADJUST])
        assert positions(session) == []


def test_import_is_idempotent() -> None:
    """同一份流水导两次，不会变成两笔。"""
    factory = _factory()
    with factory() as session:
        first = import_mcp_trades(session, ALL_ROWS)
        assert first["inserted"] == 4  # 2 买 + 1 卖 + 1 派息
        assert first["skipped_other"] == 3
        second = import_mcp_trades(session, ALL_ROWS)
        assert second["inserted"] == 0
        assert second["skipped"] == 4


def test_same_day_same_price_same_qty_is_flagged() -> None:
    """账本没有成交编号：同一天同价同量的两笔会被并成一笔，要标出来。"""
    preview = parse_mcp_money_history([HK_BUY, dict(HK_BUY)])
    assert preview["total"] == 2
    assert any("会算成一笔" in warning for warning in preview["warnings"])


def test_snapshot_wins_over_flow() -> None:
    """持仓以券商快照为准：流水窗口外的仓位只有快照知道。"""
    factory = _factory()
    with factory() as session:
        import_mcp_trades(session, [HK_BUY, HK_SELL])
        flow = positions(session)
        assert flow[0]["shares"] == 60.0

        import_mcp_positions(
            session,
            [
                {
                    "stockCode": "00700",
                    "stockName": "示例科技",
                    "holdQuantity": "250",
                    "costPrice": "288.5000",
                    "marketValue": "75000.0000",
                }
            ],
            as_of="2026-12-13",
        )
        book = positions(session)
        assert len(book) == 1
        assert book[0]["shares"] == 250.0
        assert book[0]["avg_cost"] == 288.5
        assert book[0]["market_value"] == 75000.0
        assert book[0]["source"] == "snapshot"


def test_snapshot_of_same_day_overwrites() -> None:
    """同一天再存一次快照，是覆盖不是叠加。"""
    factory = _factory()
    with factory() as session:
        holding = {
            "stockCode": "00700",
            "stockName": "示例科技",
            "holdQuantity": "250",
            "costPrice": "288.5000",
        }
        import_mcp_positions(session, [holding], as_of="2026-12-13")
        import_mcp_positions(session, [holding], as_of="2026-12-13")
        assert len(session.scalars(select(PositionSnapshot)).all()) == 1


def test_manual_trade_survives_the_snapshot() -> None:
    """手动记的交易不能因为有了快照就被吞掉。"""
    factory = _factory()
    with factory() as session:
        import_mcp_trades(session, [HK_BUY])
        import_mcp_positions(
            session,
            [
                {
                    "stockCode": "00700",
                    "stockName": "示例科技",
                    "holdQuantity": "250",
                    "costPrice": "288.5000",
                }
            ],
            as_of="2026-12-13",
        )
        record_trade(
            session,
            market="A",
            code="600001",
            side="buy",
            trade_date="2026-12-12",
            price=10.0,
            shares=1000,
            name="示例银行",
        )
        book = {item["code"]: item for item in positions(session)}
        assert book["600001"]["shares"] == 1000.0
        assert book["600001"]["source"] == "manual"


def test_ledger_code_without_snapshot_holding_is_not_shown() -> None:
    """账本里见过这只票，券商说没持有：那就没有，不能自己冒出来。"""
    factory = _factory()
    with factory() as session:
        import_mcp_trades(session, [HK_BUY, HK_SELL])
        import_mcp_positions(session, [], as_of="2026-12-13")
        assert positions(session) == []


def test_snapshot_market_follows_the_ledger() -> None:
    """市场不能只看代码位数：账本说港股就是港股。"""
    factory = _factory()
    with factory() as session:
        import_mcp_trades(
            session,
            [
                {
                    "accountType": "3",
                    "stockCode": "009999",
                    "stockName": "示例港股",
                    "entryDate": "2026-02-02",
                    "opName": "买入",
                    "entryPrice": "12.0000",
                    "entryCount": "100",
                    "entryMoney": "1200.0000",
                }
            ],
        )
        import_mcp_positions(
            session,
            [
                {
                    "stockCode": "009999",
                    "stockName": "示例港股",
                    "holdQuantity": "100",
                    "costPrice": "12.0000",
                }
            ],
            as_of="2026-12-13",
        )
        book = positions(session)
        assert book[0]["market"] == "HK"


def test_web_api_mcp_preview_import_and_snapshot() -> None:
    """三个接口串起来：先预览，再入库，再存持仓快照。"""
    factory = _factory()
    with factory() as session:
        web.app.dependency_overrides[get_db] = lambda: session
        try:
            client = TestClient(web.app)
            preview = client.post(
                "/api/trades/import/mcp/preview",
                json={"rows": ALL_ROWS},
            )
            assert preview.status_code == 200
            assert preview.json()["total"] == 7
            # 预览不写库
            assert session.scalar(select(Trade)) is None

            imported = client.post(
                "/api/trades/import/mcp",
                json={"rows": ALL_ROWS},
            )
            assert imported.status_code == 200
            assert imported.json()["inserted"] == 4

            snapshot = client.post(
                "/api/positions/import/mcp",
                json={
                    "rows": [
                        {
                            "stockCode": "00700",
                            "stockName": "示例科技",
                            "holdQuantity": "250",
                            "costPrice": "288.5000",
                        }
                    ],
                    "as_of": "2026-12-13",
                },
            )
            assert snapshot.status_code == 200
            assert snapshot.json()["holdings"] == 1

            book = client.get("/api/positions").json()
            assert book["items"][0]["shares"] == 250.0

            profile = client.get("/api/profile").json()
            assert profile["features"]["trade_count"] == 4
        finally:
            web.app.dependency_overrides.clear()


def test_manual_trades_after_snapshot_are_applied_on_top() -> None:
    """快照日之后手动记的买卖叠到持仓上：股数、成本、均价跟着变。"""
    factory = _factory()
    with factory() as session:
        import_mcp_positions(
            session,
            [
                {
                    "stockCode": "00700",
                    "stockName": "示例科技",
                    "holdQuantity": "200",
                    "costPrice": "100.0000",
                }
            ],
            as_of="2026-12-14",
        )
        record_trade(
            session,
            market="HK",
            code="00700",
            side="buy",
            trade_date="2026-12-15",
            price=120.0,
            shares=100,
            name="示例科技",
        )
        book = positions(session)[0]
        assert book["shares"] == 300.0
        assert book["avg_cost"] == 106.667
        assert book["note"] == "含手动交易 1 笔"
        assert book["last_date"] == "2026-12-15"

        record_trade(
            session,
            market="HK",
            code="00700",
            side="sell",
            trade_date="2026-12-16",
            price=130.0,
            shares=50,
        )
        book = positions(session)[0]
        # 卖 50 股按当时均价出成本，均价不变
        assert book["shares"] == 250.0
        assert book["avg_cost"] == 106.667
        assert book["note"] == "含手动交易 2 笔"


def test_manual_trade_on_snapshot_day_is_not_double_counted() -> None:
    """快照当天的手动记录视作已经在快照里：不重复叠加。"""
    factory = _factory()
    with factory() as session:
        import_mcp_positions(
            session,
            [
                {
                    "stockCode": "00700",
                    "stockName": "示例科技",
                    "holdQuantity": "200",
                    "costPrice": "100.0000",
                }
            ],
            as_of="2026-12-14",
        )
        record_trade(
            session,
            market="HK",
            code="00700",
            side="buy",
            trade_date="2026-12-14",
            price=120.0,
            shares=100,
            name="示例科技",
        )
        book = positions(session)[0]
        assert book["shares"] == 200.0
        assert book["note"] == ""
        # 快照当天的成交视作已在快照里：股数、成本、投入三处都不能再叠一遍
        assert book["cost"] == 20000.0
        assert book["invested"] == 20000.0


def test_manual_sell_after_snapshot_can_empty_a_holding() -> None:
    """快照之后手动卖光：持仓里不再显示这只票。"""
    factory = _factory()
    with factory() as session:
        import_mcp_positions(
            session,
            [
                {
                    "stockCode": "00700",
                    "stockName": "示例科技",
                    "holdQuantity": "100",
                    "costPrice": "100.0000",
                }
            ],
            as_of="2026-12-14",
        )
        record_trade(
            session,
            market="HK",
            code="00700",
            side="sell",
            trade_date="2026-12-15",
            price=120.0,
            shares=100,
        )
        assert positions(session) == []


def test_ledger_code_manual_buy_after_snapshot_shows() -> None:
    """账本里卖光、快照里没有的票：快照之后手动买回来要显示。"""
    factory = _factory()
    with factory() as session:
        import_mcp_trades(session, [HK_BUY, HK_SELL])
        import_mcp_positions(session, [], as_of="2026-12-13")
        # 快照之前手动记的不显示：券商说没持有
        record_trade(
            session,
            market="HK",
            code="00700",
            side="buy",
            trade_date="2026-12-12",
            price=300.0,
            shares=100,
        )
        assert positions(session) == []
        # 快照之后手动记的算数
        record_trade(
            session,
            market="HK",
            code="00700",
            side="buy",
            trade_date="2026-12-14",
            price=310.0,
            shares=100,
            name="示例科技",
        )
        book = positions(session)
        assert len(book) == 1
        assert book[0]["shares"] == 100.0
        assert book[0]["name"] == "示例科技"
        assert book[0]["source"] == "manual"
        assert book[0]["note"] == "含手动交易 1 笔"


def test_mcp_import_claims_matching_manual_trade() -> None:
    """投资账本随后同步到同一笔：认领手动记录，不新增、画像不算两遍。"""
    factory = _factory()
    with factory() as session:
        record_trade(
            session,
            market="A",
            code="600000",
            side="buy",
            trade_date="2026-01-05",
            price=10.0,
            shares=1000,
            reason="我自己记的",
        )
        result = import_mcp_trades(session, [A_BUY])
        assert result["inserted"] == 0
        assert result["claimed"] == 1
        rows = list_trades(session)
        assert len(rows) == 1
        assert rows[0]["source"] == "manual+tzzb"
        assert rows[0]["reason"] == "我自己记的"
        # 再导一次：按指纹跳过，不会又认领又新增
        again = import_mcp_trades(session, [A_BUY])
        assert again["inserted"] == 0
        assert again["claimed"] == 0
        assert again["skipped"] == 1
        assert len(list_trades(session)) == 1


def test_csv_import_claims_matching_manual_trade() -> None:
    """CSV 导进来同一笔：认领手动记录，不再多一条。"""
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
            reason="手动一笔",
        )
        data = "\n".join(
            [
                "成交日期,证券代码,证券名称,业务名称,成交价格,成交数量,成交金额,成交编号",
                "2026-03-02,600001,浦发银行,证券买入,10.00,1000,10000.00,D001",
            ]
        ).encode("utf-8")
        result = import_trades(session, data, "flow.csv")
        assert result["inserted"] == 0
        assert result["claimed"] == 1
        rows = list_trades(session)
        assert len(rows) == 1
        assert rows[0]["source"].startswith("manual+csv:")


def test_claimed_manual_trade_can_be_edited_and_deleted() -> None:
    """被流水认领过的手动记录仍可改 / 删；删掉后同一笔流水再导会重新入库。"""
    factory = _factory()
    with factory() as session:
        manual = record_trade(
            session,
            market="A",
            code="600001",
            side="buy",
            trade_date="2026-03-02",
            price=10.0,
            shares=1000,
            reason="手动一笔",
        )
        data = "\n".join(
            [
                "成交日期,证券代码,证券名称,业务名称,成交价格,成交数量,成交金额,成交编号",
                "2026-03-02,600001,浦发银行,证券买入,10.00,1000,10000.00,D001",
            ]
        ).encode("utf-8")
        imported = import_trades(session, data, "flow.csv")
        assert imported["claimed"] == 1
        row = list_trades(session)[0]
        assert row["id"] == manual["id"]
        # 改一下：来源与指纹保持，改的是事实
        changed = update_trade(
            session,
            row["id"],
            side="buy",
            trade_date="2026-03-02",
            price=10.0,
            shares=1000,
            fee=5.5,
            reason="补上手续费",
        )
        assert changed["source"].startswith("manual+csv:")
        assert changed["fee"] == 5.5
        assert changed["reason"] == "补上手续费"
        # 同一份流水再导：仍按指纹跳过，不算重复
        again = import_trades(session, data, "flow.csv")
        assert again["inserted"] == 0 and again["claimed"] == 0 and again["skipped"] == 1
        # 删掉后，同一笔流水会重新入库（券商对账单里它还在）
        assert delete_trade(session, row["id"]) == {"ok": True}
        assert list_trades(session) == []
        reimported = import_trades(session, data, "flow.csv")
        assert reimported["inserted"] == 1
        assert reimported["claimed"] == 0
        rows = list_trades(session)
        assert len(rows) == 1
        assert rows[0]["source"].startswith("csv:")