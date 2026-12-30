"""训练场专项测试：模拟账户、真实 A 股轻规则、实盘隔离、小结与规则草案。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import brief, signals, style, training, web
from stock_agent.config import Settings
from stock_agent.criteria import list_criteria, seed_defaults
from stock_agent.database import (
    ACCOUNT_REAL,
    ACCOUNT_SIM,
    Base,
    Criterion,
    JudgmentSnapshot,
    SimOrder,
    Trade,
    ensure_schema,
    get_db,
)
from stock_agent.models import TrainingRuleDraft, TrainingRuleDraftBatch
from stock_agent.trades import (
    TradeImportError,
    _claim_manual_trade,
    behavior_features,
    import_trades,
    positions,
    record_trade,
)
from stock_agent.training import (
    DEFAULT_BUY_FEE_RATE,
    DEFAULT_SELL_FEE_RATE,
    REASON_TAGS,
    TrainingError,
    account_summary,
    create_sim_account,
    record_sim_trade,
    training_summary,
)


def _factory() -> sessionmaker:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _ago(days: int) -> str:
    return (date.today() - timedelta(days=days)).isoformat()


def _today() -> str:
    return date.today().isoformat()


def _buy(
    session,
    code: str = "600519",
    *,
    day: str | None = None,
    price: float = 100.0,
    shares: float = 100,
    tag: str = "估值便宜",
    market: str = "A",
    name: str = "贵州茅台",
    **extra,
):
    return record_sim_trade(
        session,
        market=market,
        code=code,
        side="buy",
        trade_date=day or _ago(3),
        price=price,
        shares=shares,
        reason="试一笔",
        name=name,
        reason_tag=tag,
        **extra,
    )


def _client(session) -> TestClient:
    web.app.dependency_overrides[get_db] = lambda: session
    return TestClient(web.app)


def _seed_real_sample(session) -> None:
    """20 笔实盘操作、8 只票，都不带理由标签；4 笔卖出按 FIFO 配对赚 20%。"""
    for i in range(8):
        code = f"60010{i}"
        for days_ago in (40, 30):
            session.add(
                Trade(
                    market="A",
                    code=code,
                    name=f"实盘票{i}",
                    side="buy",
                    trade_date=_ago(days_ago),
                    price=10.0,
                    shares=100,
                    amount=1000.0,
                    account=ACCOUNT_REAL,
                )
            )
    for i in range(4):
        session.add(
            Trade(
                market="A",
                code=f"60010{i}",
                name=f"实盘票{i}",
                side="sell",
                trade_date=_ago(10),
                price=12.0,
                shares=100,
                amount=1200.0,
                account=ACCOUNT_REAL,
            )
        )
    session.commit()


def test_ensure_schema_adds_training_columns_and_tables() -> None:
    """老库的 trades 缺 5 列：启动补齐，老记录默认 real；新表自动建出来。"""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    old_columns = (
        "id INTEGER PRIMARY KEY, market VARCHAR(8), code VARCHAR(16), name VARCHAR(128), "
        "side VARCHAR(16), trade_date VARCHAR(10), price FLOAT, shares FLOAT, "
        "amount FLOAT, fee FLOAT, reason TEXT, raw_side VARCHAR(32), source VARCHAR(64), "
        "fingerprint VARCHAR(64), created_at DATETIME, updated_at DATETIME"
    )
    with engine.begin() as conn:
        conn.execute(text(f"CREATE TABLE trades ({old_columns})"))
        conn.execute(
            text(
                "INSERT INTO trades (market, code, name, side, trade_date, price, shares, "
                "amount, reason, source, fingerprint) VALUES "
                "('A', '600001', '浦发银行', 'buy', '2026-03-02', 10.0, 1000, 10000.0, '', "
                "'manual', '')"
            )
        )
    ensure_schema(engine)
    ensure_schema(engine)
    columns = {column["name"] for column in inspect(engine).get_columns("trades")}
    assert {"fee", "account", "reason_tag", "horizon", "invalidation", "context_json"} <= columns
    tables = set(inspect(engine).get_table_names())
    assert {"sim_accounts", "training_rules", "sim_orders"} <= tables
    with engine.connect() as conn:
        account = conn.execute(text("SELECT account FROM trades")).scalar_one()
    assert account == ACCOUNT_REAL


def test_ensure_schema_adds_source_to_old_training_rules() -> None:
    """老库的 training_rules 没有 source 列：启动补上，老规则默认 sim。"""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE training_rules (id INTEGER PRIMARY KEY, text TEXT, basis TEXT, "
                "target VARCHAR(16), criterion_id INTEGER, suggested_value FLOAT, "
                "evidence_json TEXT, status VARCHAR(16), created_at DATETIME, "
                "decided_at DATETIME)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO training_rules (text, basis, target, status) "
                "VALUES ('旧草案', '', 'preference', 'pending')"
            )
        )
    ensure_schema(engine)
    ensure_schema(engine)
    columns = {column["name"] for column in inspect(engine).get_columns("training_rules")}
    assert "source" in columns
    with engine.connect() as conn:
        source = conn.execute(text("SELECT source FROM training_rules")).scalar_one()
    assert source == "sim"


def test_create_account_and_empty_summary_api() -> None:
    factory = _factory()
    with factory() as session:
        client = _client(session)
        try:
            before = client.get("/api/training/account").json()
            assert before["exists"] is False
            assert before["default_initial_cash"] == 1000000.0
            assert before["reason_tags"] == list(REASON_TAGS)
            assert client.get("/api/training/summary").json()["exists"] is False

            created = client.post("/api/training/account", json={"initial_cash": 500000})
            assert created.status_code == 200
            body = created.json()
            assert body["exists"] is True
            assert body["initial_cash"] == 500000.0
            assert body["cash"] == 500000.0
            assert body["total_assets"] == 500000.0
            assert body["positions"] == []
            assert body["day_pnl"] == 0.0
            assert body["buy_fee_rate"] == DEFAULT_BUY_FEE_RATE
            assert body["sell_fee_rate"] == DEFAULT_SELL_FEE_RATE

            again = client.post("/api/training/account", json={"initial_cash": 1})
            assert again.status_code == 409
            assert "初始资金" in again.json()["detail"]
        finally:
            web.app.dependency_overrides.clear()
    with factory() as session:
        with pytest.raises(TrainingError):
            create_sim_account(session, -5)


def test_sim_buy_fee_cash_positions_and_validation_api() -> None:
    factory = _factory()
    with factory() as session:
        create_sim_account(session, 100000)
        client = _client(session)
        try:
            payload = {
                "account": "sim",
                "market": "A",
                "code": "600519",
                "name": "贵州茅台",
                "side": "buy",
                "trade_date": _today(),
                "price": 100.0,
                "shares": 100,
                "reason": "试一笔",
                "reason_tag": "估值便宜",
                "horizon": "3 个月",
                "invalidation": "跌 20%",
            }
            resp = client.post("/api/trades", json=payload)
            assert resp.status_code == 200
            trade = resp.json()
            assert trade["account"] == ACCOUNT_SIM
            assert trade["amount"] == 10000.0
            assert trade["fee"] == 2.5
            assert trade["reason_tag"] == "估值便宜"
            assert trade["horizon"] == "3 个月"
            assert trade["invalidation"] == "跌 20%"
            assert trade["context"]["fetched_at"]
            assert "price" in trade["context"]

            summary = client.get("/api/training/account").json()
            assert summary["cash"] == 89997.5
            assert summary["position_value"] == 10000.0
            assert summary["total_assets"] == 99997.5
            assert summary["cumulative_pnl"] == -2.5
            assert summary["position_ratio"] == pytest.approx(10.0, abs=0.01)
            assert summary["trade_count"] == 1
            assert summary["position_count"] == 1
            position = summary["positions"][0]
            assert position["code"] == "600519"
            assert position["shares"] == 100.0
            assert position["available"] == 0.0
            assert position["avg_cost"] == 100.0

            # A 股 100 股整数倍
            bad_lot = {**payload, "shares": 150}
            resp = client.post("/api/trades", json=bad_lot)
            assert resp.status_code == 400
            assert "100 股" in resp.json()["detail"]
            # 资金不足
            too_much = {**payload, "shares": 2000}
            resp = client.post("/api/trades", json=too_much)
            assert resp.status_code == 400
            assert "资金不足" in resp.json()["detail"]
            # 理由标签必选且要在固定 14 个里
            assert client.post("/api/trades", json={**payload, "reason_tag": ""}).status_code == 400
            assert (
                client.post("/api/trades", json={**payload, "reason_tag": "随便写"}).status_code
                == 400
            )
            # 日期不能晚于今天
            future = (date.today() + timedelta(days=1)).isoformat()
            late = client.post("/api/trades", json={**payload, "trade_date": future})
            assert late.status_code == 400
            # 模拟记录不写实盘判断快照
            assert session.scalar(select(func.count()).select_from(JudgmentSnapshot)) == 0
        finally:
            web.app.dependency_overrides.clear()


def test_a_share_t_plus_one_and_hk_t_zero() -> None:
    factory = _factory()
    with factory() as session:
        create_sim_account(session, 1000000)
        _buy(session, day=_ago(1), price=100.0, shares=100)
        _buy(session, day=_today(), price=110.0, shares=100)
        summary = account_summary(session)
        position = summary["positions"][0]
        assert position["shares"] == 200.0
        assert position["available"] == 100.0

        # 当日买入的 100 股不可卖：卖 200 被拦，提示可卖 100
        with pytest.raises(TradeImportError) as exc:
            record_sim_trade(
                session,
                market="A",
                code="600519",
                side="sell",
                trade_date=_today(),
                price=120.0,
                shares=200,
                reason_tag="止盈",
            )
        assert "超过可卖 100" in str(exc.value)
        assert "T+1" in str(exc.value)

        sold = record_sim_trade(
            session,
            market="A",
            code="600519",
            side="sell",
            trade_date=_today(),
            price=120.0,
            shares=100,
            reason_tag="止盈",
        )
        assert sold["fee"] == round(12000 * 0.00075, 2)
        summary = account_summary(session)
        assert summary["positions"][0]["shares"] == 100.0
        assert summary["positions"][0]["available"] == 0.0

        # 港股 1 股起、T+0：当日买当日卖可以
        bought = record_sim_trade(
            session,
            market="HK",
            code="00700",
            side="buy",
            trade_date=_today(),
            price=300.0,
            shares=50,
            name="腾讯控股",
            reason_tag="看懂了业务",
        )
        assert bought["fee"] == round(15000 * 0.00025, 2)
        hk_sold = record_sim_trade(
            session,
            market="HK",
            code="00700",
            side="sell",
            trade_date=_today(),
            price=310.0,
            shares=50,
            reason_tag="止盈",
        )
        assert hk_sold["fee"] == round(15500 * 0.00075, 2)
        assert all(item["code"] != "00700" for item in account_summary(session)["positions"])
        with pytest.raises(TradeImportError):
            record_sim_trade(
                session,
                market="HK",
                code="00700",
                side="buy",
                trade_date=_today(),
                price=300.0,
                shares=0.5,
                reason_tag="看懂了业务",
            )


def test_update_and_delete_replay_validation() -> None:
    factory = _factory()
    with factory() as session:
        create_sim_account(session, 200000)
        buy = _buy(session, day=_ago(5), price=100.0, shares=100)
        sell = record_sim_trade(
            session,
            market="A",
            code="600519",
            side="sell",
            trade_date=_ago(2),
            price=120.0,
            shares=100,
            reason_tag="止盈",
        )
        assert sell["fee"] == 9.0

        # 删掉唯一的买入会让后面的卖出变成无持仓 → 拒绝，行还在
        with pytest.raises(TradeImportError) as exc:
            training.delete_sim_trade(session, buy["id"])
        assert "持仓不足" in str(exc.value)
        assert session.get(Trade, buy["id"]) is not None

        # 改价格导致买入时点资金不够 → 拒绝
        with pytest.raises(TradeImportError) as exc:
            training.update_sim_trade(
                session,
                buy["id"],
                side="buy",
                trade_date=_ago(5),
                price=205.0,
                shares=1000,
                reason="改错了",
                reason_tag="估值便宜",
            )
        assert "资金不足" in str(exc.value)
        assert session.get(Trade, buy["id"]).price == 100.0

        # 改超出可卖 → 拒绝
        with pytest.raises(TradeImportError):
            training.update_sim_trade(
                session,
                sell["id"],
                side="sell",
                trade_date=_ago(2),
                price=120.0,
                shares=200,
                reason="止盈",
                reason_tag="止盈",
            )

        # 合法修改：手续费按新价重算，理由标签可改
        updated = training.update_sim_trade(
            session,
            sell["id"],
            side="sell",
            trade_date=_ago(2),
            price=130.0,
            shares=100,
            reason="卖晚了",
            reason_tag="逻辑变了",
            horizon="",
            invalidation="",
        )
        assert updated["amount"] == 13000.0
        assert updated["fee"] == round(13000 * 0.00075, 2)
        assert updated["reason_tag"] == "逻辑变了"
        with pytest.raises(TradeImportError):
            training.update_sim_trade(
                session,
                sell["id"],
                side="sell",
                trade_date=_ago(2),
                price=130.0,
                shares=100,
                reason_tag="乱写",
            )

        # 删除卖出合法，持仓回来
        assert training.delete_sim_trade(session, sell["id"]) == {"ok": True}
        summary = account_summary(session)
        assert summary["positions"][0]["shares"] == 100.0
        assert summary["cash"] == round(200000 - 10000 - 2.5, 2)


def test_sim_records_never_pollute_real_account() -> None:
    factory = _factory()
    with factory() as session:
        create_sim_account(session, 1000000)
        _buy(session, code="600519", name="贵州茅台")
        _buy(session, code="000001", name="平安银行", market="A")
        record_trade(
            session,
            market="A",
            code="600036",
            name="招商银行",
            side="buy",
            trade_date="2026-03-02",
            price=30.0,
            shares=1000,
            fee=5.0,
            reason="实盘一笔",
        )
        client = _client(session)
        try:
            real_list = client.get("/api/trades").json()["items"]
            assert [row["code"] for row in real_list] == ["600036"]
            assert real_list[0]["account"] == ACCOUNT_REAL
            sim_list = client.get("/api/trades?account=sim").json()["items"]
            assert {row["code"] for row in sim_list} == {"600519", "000001"}
            assert client.get("/api/trades?account=bad").status_code == 400
            assert [item["code"] for item in client.get("/api/positions").json()["items"]] == [
                "600036"
            ]
            profile = client.get("/api/profile").json()
            assert profile["features"]["trade_count"] == 1
            assert profile["features"]["position_count"] == 1
        finally:
            web.app.dependency_overrides.clear()

        features = behavior_features(session)
        assert features["trade_count"] == 1
        book = positions(session)
        assert [item["code"] for item in book] == ["600036"]
        context = brief.my_context(session)
        assert [item["name"] for item in context["i_bought"]] == ["招商银行"]
        assert ("A", "600519") not in style.my_codes(session)
        assert ("A", "600519") not in signals.my_buy_dates(session)
        # 导入认领手动记录时排除 sim
        claimed = _claim_manual_trade(
            session,
            {
                "market": "A",
                "code": "600519",
                "trade_date": _ago(3),
                "side": "buy",
                "price": 100.0,
                "shares": 100,
            },
            "csv:test",
            "fp-sim-should-not-claim",
        )
        assert claimed is False
        sim_rows = session.scalars(select(Trade).where(Trade.account == ACCOUNT_SIM)).all()
        assert all(row.source == "manual" and not row.fingerprint for row in sim_rows)

        # CSV 导入同一条模拟记录：不认领 sim，另记一笔实盘
        csv_data = (
            "成交日期,证券代码,证券名称,业务名称,成交价格,成交数量,成交金额\n"
            f"{_ago(3)},600519,贵州茅台,证券买入,100.00,100,10000.00\n"
        ).encode()
        result = import_trades(session, csv_data, "flow.csv")
        assert result["inserted"] == 1
        assert result["claimed"] == 0
        assert session.scalar(
            select(func.count()).select_from(Trade).where(Trade.account == ACCOUNT_SIM)
        ) == 2


def _seed_sample(session) -> None:
    create_sim_account(session, 10000000)
    codes = ["600001", "600002", "600003", "600004", "600005", "600006", "600007", "600008"]
    for index, code in enumerate(codes):
        _buy(
            session,
            code=code,
            day=_ago(20),
            price=10.0,
            shares=100,
            tag=REASON_TAGS[index % len(REASON_TAGS)],
            name=f"样本票{index}",
            horizon="1 个月" if index % 2 == 0 else "",
            invalidation="跌破成本" if index < 4 else "",
        )
    # 两只已平仓：FIFO 持有 10 天
    for code in codes[:2]:
        record_sim_trade(
            session,
            market="A",
            code=code,
            side="sell",
            trade_date=_ago(10),
            price=11.0,
            shares=100,
            name="样本票",
            reason_tag="止盈",
        )
    for index, code in enumerate(codes):
        _buy(
            session,
            code=code,
            day=_ago(5),
            price=10.0,
            shares=100,
            tag=REASON_TAGS[index % len(REASON_TAGS)],
            name=f"样本票{index}",
        )
    for index, code in enumerate(codes[:2]):
        record_sim_trade(
            session,
            market="A",
            code=code,
            side="hold",
            trade_date=_ago(2),
            price=10.0,
            shares=100,
            reason="先拿着",
            reason_tag="拿着等验证" if index == 0 else "其他",
        )


def test_summary_stats_and_sample_progress() -> None:
    factory = _factory()
    with factory() as session:
        create_sim_account(session, 1000000)
        _buy(session)
        early = training_summary(session)
        assert early["sample"]["trades"] == 1
        assert early["sample"]["stocks"] == 1
        assert early["sample"]["ready"] is False
    factory = _factory()
    with factory() as session:
        _seed_sample(session)
        summary = training_summary(session)
        assert summary["sample"] == {
            "trades": 20,
            "stocks": 8,
            "trade_target": 20,
            "stock_target": 8,
            "ready": True,
        }
        assert summary["total"] == 20
        assert sum(item["count"] for item in summary["by_tag"]) == 20
        assert all(item["enough"] == (item["count"] >= 3) for item in summary["by_tag"])
        # 已平仓：两笔卖出各配 10 天
        assert summary["closed"]["count"] == 2
        assert summary["closed"]["avg_holding_days"] == 10.0
        assert summary["closed"]["median_holding_days"] == 10.0
        # 计划持有 4 笔 / 失效条件 4 笔（20 笔里各占 20%）
        assert summary["horizon_filled"] == 4
        assert summary["horizon_fill_rate"] == 20.0
        assert summary["invalidation_filled"] == 4
        assert summary["invalidation_fill_rate"] == 20.0


def test_rules_draft_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = _factory()
    with factory() as session:
        client = _client(session)
        try:
            create_sim_account(session, 1000000)
            _buy(session)
            # 样本不够 → 400
            resp = client.post("/api/training/rules/draft")
            assert resp.status_code == 400
            assert "样本还不够" in resp.json()["detail"]
        finally:
            web.app.dependency_overrides.clear()

    factory = _factory()
    with factory() as session:
        _seed_sample(session)
        seed_defaults(session)
        criterion = next(row for row in list_criteria(session) if row.value is not None)
        target_value = round(float(criterion.value) + 10, 2)
        captured: dict[str, dict] = {}

        class FakeClient:
            def __init__(self, settings, model=None, effort="", llm=None):
                self.model = model

            def draft_training_rules(self, payload):
                captured["payload"] = payload
                return TrainingRuleDraftBatch(
                    rules=[
                        TrainingRuleDraft(
                            text="把口径阈值放宽一点",
                            basis="止损标签出现 3 次",
                            target="criterion",
                            criterion_id=criterion.id,
                            suggested_value=target_value,
                            evidence=["止损 3 次"],
                        ),
                        TrainingRuleDraft(
                            text="看不懂的别加仓",
                            basis="手痒试试的仓位集中",
                            target="preference",
                            evidence=["手痒试试 2 次"],
                        ),
                        TrainingRuleDraft(
                            text="不存在的口径",
                            basis="乱写",
                            target="criterion",
                            criterion_id=999999,
                            suggested_value=1.0,
                        ),
                        TrainingRuleDraft(
                            text="重复的偏好",
                            basis="重复",
                            target="preference",
                        ),
                        TrainingRuleDraft(
                            text="重复的偏好",
                            basis="重复",
                            target="preference",
                        ),
                    ]
                )

        monkeypatch.setattr(
            training, "get_settings", lambda: replace(Settings(), ark_api_key="")
        )
        client = _client(session)
        try:
            assert client.post("/api/training/rules/draft").status_code == 409

            monkeypatch.setattr(
                training, "get_settings", lambda: replace(Settings(), ark_api_key="test-key")
            )
            monkeypatch.setattr("stock_agent.agent.ArkResearchClient", FakeClient)
            resp = client.post("/api/training/rules/draft")
            assert resp.status_code == 200
            body = resp.json()
            assert body["generated"] == 3
            assert len(body["pending"]) == 3
            texts = [item["text"] for item in body["pending"]]
            assert "把口径阈值放宽一点" in texts
            assert "看不懂的别加仓" in texts
            assert "不存在的口径" not in texts
            assert texts.count("重复的偏好") == 1

            # 发给模型的内容不含代码、股价、金额、资金和初始资金
            dump = repr(captured["payload"])
            assert "600001" not in dump
            assert "样本票" not in dump
            assert "10,000,000" not in dump
            assert "10000000" not in dump
            assert "资金" not in dump and "金额" not in dump and "初始" not in dump
            for forbidden in ("cash", "price", "amount", "initial_cash"):
                assert forbidden not in captured["payload"]
            assert captured["payload"]["记录"]
            assert set(captured["payload"]["记录"][0]) == {
                "日期",
                "动作",
                "理由标签",
                "理由",
                "PE分位桶",
                "持有天数",
                "计划持有",
                "失效条件",
            }
            sell_record = next(
                item for item in captured["payload"]["记录"] if item["动作"] == "卖出"
            )
            assert sell_record["持有天数"] == 10.0

            criterion_rule = next(
                item for item in body["pending"] if item["target"] == "criterion"
            )
            preference_rule = next(
                item for item in body["pending"] if item["target"] == "preference"
            )

            # 采纳口径规则：改阈值 + 触发重扫
            rescans: list[tuple[str, ...]] = []

            def fake_rescan(markets=("A", "HK"), limit=50, scan_date=""):
                rescans.append(tuple(markets))
                return {"started": True, "queued": False}

            monkeypatch.setattr(web, "request_rescan", fake_rescan)
            adopted = client.post(f"/api/training/rules/{criterion_rule['id']}/adopt")
            assert adopted.status_code == 200
            adopted_body = adopted.json()
            assert adopted_body["status"] == "adopted"
            assert adopted_body["rescan"]["started"] is True
            assert rescans == [("A", "HK")]
            assert session.get(Criterion, criterion.id).value == target_value
            again_adopt = client.post(f"/api/training/rules/{criterion_rule['id']}/adopt")
            assert again_adopt.status_code == 400

            # 采纳偏好规则：进偏好档案与初判上下文，不改打分
            profile = client.post(f"/api/training/rules/{preference_rule['id']}/adopt")
            assert profile.status_code == 200
            assert profile.json()["status"] == "adopted"
            prefs = client.get("/api/preferences/profile").json()
            assert [item["text"] for item in prefs["training_rules"]] == ["看不懂的别加仓"]
            context = brief.my_context(session)
            assert context["my_training_rules"][0]["text"] == "看不懂的别加仓"

            # 已确认的偏好规则可以停用（不删），停用后不再进档案
            stopped = client.post(f"/api/training/rules/{preference_rule['id']}/dismiss")
            assert stopped.status_code == 200
            assert stopped.json()["status"] == "dismissed"
            assert client.get("/api/preferences/profile").json()["training_rules"] == []
            assert session.get(training.TrainingRule, preference_rule["id"]) is not None

            # 已改过的口径阈值不能在这里停用
            stop_criterion = client.post(f"/api/training/rules/{criterion_rule['id']}/dismiss")
            assert stop_criterion.status_code == 400

            # 不要的规则下次不再重复提：再起草时模型给同样的内容会被过滤掉
            class RepeatClient(FakeClient):
                def draft_training_rules(self, payload):
                    captured["payload2"] = payload
                    return TrainingRuleDraftBatch(
                        rules=[
                            TrainingRuleDraft(
                                text="把口径阈值放宽一点",
                                basis="重复",
                                target="criterion",
                                criterion_id=criterion.id,
                                suggested_value=target_value,
                            ),
                            TrainingRuleDraft(
                                text="看不懂的别加仓",
                                basis="重复",
                                target="preference",
                            ),
                        ]
                    )

            monkeypatch.setattr("stock_agent.agent.ArkResearchClient", RepeatClient)
            again = client.post("/api/training/rules/draft")
            assert again.status_code == 200
            assert again.json()["generated"] == 0
            assert again.json()["pending"] == []
            assert len(again.json()["dismissed"]) == 1
            assert len(again.json()["adopted"]) == 1

            # 不存在的规则 404
            assert client.post("/api/training/rules/99999/adopt").status_code == 404
            assert client.post("/api/training/rules/99999/dismiss").status_code == 404
        finally:
            web.app.dependency_overrides.clear()


def test_real_rules_draft_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    """实盘复盘助手：不用模拟账户、不要求理由标签、payload 脱敏、只替换同来源草案。"""
    factory = _factory()
    with factory() as session:
        client = _client(session)
        try:
            seed_defaults(session)
            session.add(
                Trade(
                    market="A",
                    code="600519",
                    name="贵州茅台",
                    side="buy",
                    trade_date=_ago(5),
                    price=10.0,
                    shares=100,
                    account=ACCOUNT_REAL,
                )
            )
            session.commit()
            # 实盘样本不够 → 400；不需要先建模拟账户
            resp = client.post("/api/training/rules/draft?source=real")
            assert resp.status_code == 400
            assert "实盘样本还不够" in resp.json()["detail"]
            # 没建模拟账户也能读实盘草案列表
            empty = client.get("/api/training/rules?source=real")
            assert empty.status_code == 200
            assert empty.json() == {"pending": [], "adopted": [], "dismissed": []}
        finally:
            web.app.dependency_overrides.clear()

    factory = _factory()
    with factory() as session:
        seed_defaults(session)
        _seed_real_sample(session)
        sim_pending = training.TrainingRule(
            text="模拟里留下来的旧草案", target="preference", status="pending", source="sim"
        )
        real_pending = training.TrainingRule(
            text="实盘里要被替换的旧草案", target="preference", status="pending", source="real"
        )
        session.add_all([sim_pending, real_pending])
        session.commit()
        sim_pending_id = sim_pending.id
        captured: dict[str, dict] = {}

        class FakeClient:
            def __init__(self, settings, model=None, effort="", llm=None):
                self.model = model

            def draft_training_rules(self, payload):
                captured["payload"] = payload
                return TrainingRuleDraftBatch(
                    rules=[
                        TrainingRuleDraft(
                            text="实盘卖出大多拿满一个月",
                            basis="已配对卖出 4 笔，持有中位 30 天",
                            target="preference",
                            evidence=["4 笔卖出中位持有 30 天"],
                        ),
                        TrainingRuleDraft(
                            text="实盘偏好别追高",
                            basis="已实现平均收益 20%",
                            target="preference",
                            evidence=["胜率 100%"],
                        ),
                    ]
                )

        monkeypatch.setattr(
            training, "get_settings", lambda: replace(Settings(), ark_api_key="test-key")
        )
        monkeypatch.setattr("stock_agent.agent.ArkResearchClient", FakeClient)
        client = _client(session)
        try:
            # 实盘数据不会漏进模拟草案：模拟入口仍要求先建户
            sim_draft = client.post("/api/training/rules/draft?source=sim")
            assert sim_draft.status_code == 400
            assert "模拟账户" in sim_draft.json()["detail"]

            resp = client.post("/api/training/rules/draft?source=real")
            assert resp.status_code == 200
            body = resp.json()
            assert body["generated"] == 2
            assert body["pending"] and all(item["source"] == "real" for item in body["pending"])
            assert "实盘卖出大多拿满一个月" in [item["text"] for item in body["pending"]]
            assert all(item["text"] != "实盘里要被替换的旧草案" for item in body["pending"])

            payload = captured["payload"]
            assert payload["数据来源"] == "实盘"
            assert payload["样本进度"]["trades"] == 20
            assert payload["样本进度"]["stocks"] == 8
            assert payload["样本进度"]["ready"] is True
            stats = payload["实盘统计"]
            assert stats["交易笔数"] == 20
            assert stats["买入笔数"] == 16
            assert stats["卖出笔数"] == 4
            assert stats["当前持仓"] == 8
            assert stats["已配对卖出"] == 4
            assert stats["已实现平均收益"] == 20.0
            assert stats["已实现胜率"] == 100.0
            assert stats["持有天数中位"] == 30.0
            dump = repr(payload)
            assert "600100" not in dump and "实盘票" not in dump
            assert "资金" not in dump and "金额" not in dump and "初始" not in dump
            for forbidden in ("cash", "price", "amount", "initial_cash"):
                assert forbidden not in payload
            assert set(payload["记录"][0]) == {
                "日期",
                "动作",
                "理由标签",
                "理由",
                "PE分位桶",
                "持有天数",
                "计划持有",
                "失效条件",
            }

            # 只替换同来源的 pending：模拟那条还在
            session.expire_all()
            assert session.get(training.TrainingRule, sim_pending_id) is not None
            sim_view = client.get("/api/training/rules?source=sim").json()
            assert [item["id"] for item in sim_view["pending"]] == [sim_pending_id]
            real_view = client.get("/api/training/rules?source=real").json()
            assert {item["source"] for item in real_view["pending"]} == {"real"}
            default_view = client.get("/api/training/rules").json()
            assert [item["id"] for item in default_view["pending"]] == [sim_pending_id]
            all_view = training.list_rules(session)
            assert {item["source"] for item in all_view["pending"]} == {"sim", "real"}

            # 无效来源 400
            assert client.get("/api/training/rules?source=foo").status_code == 400
            assert client.post("/api/training/rules/draft?source=foo").status_code == 400
        finally:
            web.app.dependency_overrides.clear()


def test_quote_endpoint_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = _factory()
    with factory() as session:
        client = _client(session)
        try:
            monkeypatch.setattr(
                training.tencent,
                "quotes",
                lambda symbols: {
                    "v_sh600519": {
                        "name": "贵州茅台",
                        "last_price": 1680.0,
                        "prev_close": 1660.0,
                        "as_of": "20261215150000",
                    }
                },
            )
            body = client.get("/api/training/quote?market=A&code=600519").json()
            assert body["name"] == "贵州茅台"
            assert body["price"] == 1680.0
            assert body["prev_close"] == 1660.0
            assert body["change_pct"] == pytest.approx(1.2, abs=0.01)
            assert isinstance(body["market_open"], bool)
            hk = client.get("/api/training/quote?market=HK&code=700").json()
            assert hk["code"] == "00700"
            monkeypatch.setattr(training.tencent, "quotes", lambda symbols: {})
            training.live_quotes.clear_cache()
            missing = client.get("/api/training/quote?market=A&code=600519").json()
            assert missing["price"] is None
            assert missing["change_pct"] is None
            assert client.get("/api/training/quote?code=").status_code == 400
        finally:
            web.app.dependency_overrides.clear()


def test_lookup_quote_passes_extra_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        training.tencent,
        "quotes",
        lambda symbols: {
            "v_sh600519": {
                "name": "贵州茅台",
                "last_price": 1500.0,
                "prev_close": 1490.0,
                "volume_ratio": 1.04,
                "avg_price": 1502.5,
                "outer_volume": 12000.0,
                "inner_volume": 8000.0,
                "float_cap": 1.2e12,
                "week52_high": None,
                "week52_low": None,
            }
        },
    )
    body = training.lookup_quote(None, "A", "600519")  # type: ignore[arg-type]
    assert body["volume_ratio"] == 1.04
    assert body["avg_price"] == 1502.5
    assert body["outer_volume"] == 12000.0
    assert body["inner_volume"] == 8000.0
    assert body["float_cap"] == pytest.approx(1.2e12)
    assert body["week52_high"] is None
    assert body["week52_low"] is None

    monkeypatch.setattr(
        training.tencent,
        "quotes",
        lambda symbols: {
            "v_hk00700": {
                "name": "腾讯控股",
                "last_price": 341.8,
                "volume_ratio": 0.75,
                "week52_high": 633.7,
                "week52_low": 333.0,
            }
        },
    )
    hk = training.lookup_quote(None, "HK", "700")  # type: ignore[arg-type]
    assert hk["volume_ratio"] == 0.75
    assert hk["week52_high"] == 633.7
    assert hk["week52_low"] == 333.0
    assert hk["avg_price"] is None
    assert hk["outer_volume"] is None


def test_rule_draft_errors_and_adopt_preference_only() -> None:
    """别把模型返回的非法 target 当口径改；adopted 的口径不能在这里停用。"""
    factory = _factory()
    with factory() as session:
        _seed_sample(session)
        seed_defaults(session)
        row = training.TrainingRule(
            text="其实是一条偏好",
            basis="",
            target="criterion",
            criterion_id=None,
            suggested_value=None,
            status="pending",
        )
        session.add(row)
        session.commit()
        with pytest.raises(training.TrainingRuleError):
            training.adopt_rule(session, row.id)
        row.status = "adopted"
        session.commit()
        with pytest.raises(training.TrainingRuleError):
            training.dismiss_rule(session, row.id)
        with pytest.raises(training.TrainingRuleError):
            training.dismiss_rule(session, row.id)


def test_account_summary_reads_prefixed_quotes(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = _factory()
    with factory() as session:
        create_sim_account(session, 1000000)
        _buy(session, "600519", day=_ago(3), price=1600.0, shares=100)
        monkeypatch.setattr(
            training.tencent,
            "quotes",
            lambda symbols: {
                "v_sh600519": {
                    "name": "贵州茅台",
                    "last_price": 1680.0,
                    "prev_close": 1660.0,
                }
            },
        )
        training.live_quotes.clear_cache()
        body = account_summary(session)
        position = body["positions"][0]
        assert position["price"] == 1680.0
        assert position["prev_close"] == 1660.0
        assert position["market_value"] == 168000.0
        assert position["day_pnl"] == 2000.0
        assert body["missing_quotes"] == 0


def test_kline_endpoint_normalizes_caches_and_handles_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pandas as pd

    from stock_agent.sources import market as market_source

    factory = _factory()
    training._KLINE_CACHE.clear()
    with factory() as session:
        client = _client(session)
        calls: list[tuple[str, int]] = []

        def fake_bars(symbol: str, days: int = 320):
            calls.append((symbol, days))
            frame = pd.DataFrame(
                [
                    {
                        "日期": "2026-12-14",
                        "开盘": "10.0",
                        "收盘": "10.5",
                        "最高": "10.8",
                        "最低": "9.9",
                        "成交量": "1000",
                    },
                    {
                        "日期": "2026-12-15",
                        "开盘": "10.6",
                        "收盘": "11.0",
                        "最高": "11.2",
                        "最低": "10.4",
                        "成交量": "2000",
                    },
                ]
            )
            return frame, "tencent_kline"

        monkeypatch.setattr(market_source, "daily_bars", fake_bars)
        try:
            body = client.get("/api/training/kline?market=A&code=600519&days=120").json()
            assert body["market"] == "A"
            assert body["code"] == "600519"
            assert body["days"] == 120
            assert body["source"] == "tencent_kline"
            assert body["as_of"] == "2026-12-15"
            assert body["error"] is False
            assert len(body["bars"]) == 2
            assert body["bars"][1] == {
                "date": "2026-12-15",
                "open": 10.6,
                "close": 11.0,
                "high": 11.2,
                "low": 10.4,
                "volume": 2000.0,
            }
            # 第二次命中缓存，不再打行情源
            again = client.get("/api/training/kline?market=A&code=600519&days=120").json()
            assert again["bars"] == body["bars"]
            assert calls == [("sh600519", 120)]
            # days 收敛到 20..320；港股补 0 到 5 位
            client.get("/api/training/kline?market=A&code=600519&days=9999")
            hk = client.get("/api/training/kline?market=HK&code=700&days=1").json()
            assert hk["code"] == "00700"
            assert hk["days"] == 20
            assert calls[1] == ("sh600519", 320)
            assert calls[2] == ("hk00700", 20)

            def boom(symbol: str, days: int = 320):
                raise RuntimeError("network down")

            training._KLINE_CACHE.clear()
            monkeypatch.setattr(market_source, "daily_bars", boom)
            empty = client.get("/api/training/kline?market=A&code=000001").json()
            assert empty["bars"] == []
            assert empty["source"] == ""
            assert empty["as_of"] == ""
            assert empty["error"] is True
            # 取数异常不写缓存：源恢复后立即再请求必须重新回源（不再命中旧失败缓存）
            calls_before_retry = len(calls)
            monkeypatch.setattr(market_source, "daily_bars", fake_bars)
            recovered = client.get("/api/training/kline?market=A&code=000001").json()
            assert len(calls) == calls_before_retry + 1
            assert calls[-1] == ("sz000001", 250)
            assert recovered["error"] is False
            assert len(recovered["bars"]) == 2
            assert recovered["bars"] == body["bars"]
            # 恢复成功后按正常 TTL 缓存：同一 key 再请求不重复打源
            cached_recovered = client.get("/api/training/kline?market=A&code=000001").json()
            assert cached_recovered["bars"] == recovered["bars"]
            assert len(calls) == calls_before_retry + 1
            # 源正常但空表仍按短 TTL 缓存：第二次命中空表缓存、不重复打源
            def empty_bars(symbol: str, days: int = 320):
                calls.append((symbol, days))
                return pd.DataFrame(), "tencent_kline"

            monkeypatch.setattr(market_source, "daily_bars", empty_bars)
            blank = client.get("/api/training/kline?market=A&code=600000").json()
            assert blank["bars"] == []
            assert blank["error"] is False
            calls_before_blank_cached = len(calls)
            blank_again = client.get("/api/training/kline?market=A&code=600000").json()
            assert blank_again["bars"] == []
            assert blank_again["error"] is False
            assert len(calls) == calls_before_blank_cached
            assert client.get("/api/training/kline?code=").status_code == 400
        finally:
            web.app.dependency_overrides.clear()
            training._KLINE_CACHE.clear()


def test_kline_full_history_zero_days_bypasses_clamp_and_caches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """days<=0 = 上市以来全部：不收敛到 20..320，日 / 周 / 月各走全历史入口并按周期缓存。"""
    import pandas as pd

    from stock_agent.sources import market as market_source

    factory = _factory()
    training._KLINE_CACHE.clear()
    with factory() as session:
        client = _client(session)
        calls: list[tuple[str, str]] = []

        def fake_full(symbol: str, period: str = "day"):
            calls.append((symbol, period))
            frame = pd.DataFrame(
                [
                    {
                        "日期": "2001-08-27",
                        "开盘": "10.0",
                        "收盘": "10.5",
                        "最高": "10.8",
                        "最低": "9.9",
                        "成交量": "1000",
                    },
                    {
                        "日期": "2026-12-15",
                        "开盘": "10.6",
                        "收盘": "11.0",
                        "最高": "11.2",
                        "最低": "10.4",
                        "成交量": "2000",
                    },
                ]
            )
            return frame, "sina_kline"

        monkeypatch.setattr(market_source, "full_history_bars", fake_full)
        try:
            body = client.get("/api/training/kline?market=A&code=600519&days=0&period=day").json()
            assert body["days"] == 0
            assert body["period"] == "day"
            assert body["source"] == "sina_kline"
            assert [bar["date"] for bar in body["bars"]] == ["2001-08-27", "2026-12-15"]
            assert body["as_of"] == "2026-12-15"
            assert body["error"] is False
            # 负数同样当全部，共用 days=0 的缓存（不重复打源）
            negative = client.get(
                "/api/training/kline?market=A&code=600519&days=-3&period=day"
            ).json()
            assert negative["days"] == 0
            assert negative["bars"] == body["bars"]
            # 周 / 月也走同一条全历史入口，各按周期缓存
            client.get("/api/training/kline?market=A&code=600519&days=0&period=week")
            client.get("/api/training/kline?market=A&code=600519&days=0&period=month")
            again = client.get("/api/training/kline?market=A&code=600519&days=0&period=day").json()
            assert again["bars"] == body["bars"]
            assert calls == [("sh600519", "day"), ("sh600519", "week"), ("sh600519", "month")]

            def boom(symbol: str, period: str = "day"):
                raise RuntimeError("全历史挂了")

            training._KLINE_CACHE.clear()
            monkeypatch.setattr(market_source, "full_history_bars", boom)
            empty = client.get("/api/training/kline?market=HK&code=700&days=0&period=month").json()
            assert empty["bars"] == []
            assert empty["source"] == ""
            assert empty["days"] == 0
            assert empty["error"] is True

            def empty_frame(symbol: str, period: str = "day"):
                return pd.DataFrame(), "sina_kline"

            training._KLINE_CACHE.clear()
            monkeypatch.setattr(market_source, "full_history_bars", empty_frame)
            blank = client.get("/api/training/kline?market=A&code=600519&days=0&period=day").json()
            assert blank["bars"] == []
            assert blank["error"] is False
        finally:
            web.app.dependency_overrides.clear()
            training._KLINE_CACHE.clear()


def test_quote_includes_summary_fields_and_depth(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = _factory()
    with factory() as session:
        client = _client(session)
        try:
            monkeypatch.setattr(
                training.tencent,
                "quotes",
                lambda symbols: {
                    "v_sh600519": {
                        "name": "贵州茅台",
                        "last_price": 1525.0,
                        "prev_close": 1539.8,
                        "open": 1535.8,
                        "high": 1558.73,
                        "low": 1520.9,
                        "volume": 36887.0,
                        "amount": 5667197701.0,
                        "turnover_pct": 0.3,
                        "amplitude": 2.46,
                        "limit_up": 1693.78,
                        "limit_down": 1385.82,
                        "bids": [{"price": 1525.0, "volume": 22.0}],
                        "asks": [{"price": 1525.2, "volume": 2.0}],
                        "as_of": "20261215161444",
                    }
                },
            )
            body = client.get("/api/training/quote?market=A&code=600519").json()
            assert body["price"] == 1525.0
            assert body["open"] == 1535.8
            assert body["high"] == 1558.73
            assert body["low"] == 1520.9
            assert body["volume"] == 36887.0
            assert body["amount"] == pytest.approx(5667197701.0)
            assert body["turnover_pct"] == 0.3
            assert body["amplitude"] == 2.46
            assert body["limit_up"] == 1693.78
            assert body["limit_down"] == 1385.82
            assert body["bids"] == [{"price": 1525.0, "volume": 22.0}]
            assert body["asks"] == [{"price": 1525.2, "volume": 2.0}]
            monkeypatch.setattr(training.tencent, "quotes", lambda symbols: {})
            training.live_quotes.clear_cache()
            missing = client.get("/api/training/quote?market=A&code=600519").json()
            assert missing["price"] is None
            assert missing["open"] is None
            assert missing["amplitude"] is None
            assert missing["limit_up"] is None
            assert missing["bids"] == []
            assert missing["asks"] == []
        finally:
            web.app.dependency_overrides.clear()


def test_kline_week_month_and_minute_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    import pandas as pd

    from stock_agent.sources import market as market_source

    factory = _factory()
    training._KLINE_CACHE.clear()
    training._MINUTE_CACHE.clear()
    with factory() as session:
        client = _client(session)
        calls: list[tuple[str, str, int]] = []

        def sample_frame():
            return pd.DataFrame(
                [
                    {
                        "日期": "2026-12-11",
                        "开盘": "10.0",
                        "收盘": "11.0",
                        "最高": "12.0",
                        "最低": "9.0",
                        "成交量": "500",
                    }
                ]
            )

        def fake_period(symbol: str, period: str = "week", days: int = 320):
            calls.append((symbol, period, days))
            return sample_frame()

        def fake_day(symbol: str, days: int = 320):
            calls.append((symbol, "day", days))
            return sample_frame(), "tencent_kline"

        def fake_minute(symbol: str, market: str = "A"):
            calls.append((symbol, "minute", 0))
            return {
                "date": "2026-12-15",
                "name": "",
                "prev_close": 10.5,
                "points": [
                    {
                        "time": "09:30",
                        "price": 10.6,
                        "avg": 10.6,
                        "volume": 100.0,
                        "amount": 1060.0,
                    }
                ],
            }

        monkeypatch.setattr(training.tencent, "period_bars", fake_period)
        monkeypatch.setattr(training.tencent, "minute_data", fake_minute)
        monkeypatch.setattr(market_source, "daily_bars", fake_day)
        try:
            week_url = "/api/training/kline?market=A&code=600519&days=120&period=week"
            week = client.get(week_url).json()
            assert week["period"] == "week"
            assert week["source"] == "tencent_kline"
            assert week["as_of"] == "2026-12-11"
            assert week["bars"][0]["close"] == 11.0
            assert calls[0] == ("sh600519", "week", 120)
            again = client.get(week_url).json()
            assert again["bars"] == week["bars"]
            assert len(calls) == 1
            bad_url = "/api/training/kline?market=A&code=600519&days=60&period=quarter"
            bad = client.get(bad_url).json()
            assert bad["period"] == "day"
            assert calls[1] == ("sh600519", "day", 60)
            minute = client.get("/api/training/minute?market=A&code=600519").json()
            assert minute["source"] == "tencent_minute"
            assert minute["date"] == "2026-12-15"
            assert minute["prev_close"] == 10.5
            assert minute["points"][0]["time"] == "09:30"
            assert minute["error"] is False
            assert calls[2] == ("sh600519", "minute", 0)
            cached_minute = client.get("/api/training/minute?market=A&code=600519").json()
            assert cached_minute["points"] == minute["points"]
            assert len(calls) == 3

            def boom_period(symbol: str, period: str = "week", days: int = 320):
                raise RuntimeError("network down")

            def boom_minute(symbol: str, market: str = "A"):
                raise RuntimeError("network down")

            monkeypatch.setattr(training.tencent, "period_bars", boom_period)
            monkeypatch.setattr(training.tencent, "minute_data", boom_minute)
            training._KLINE_CACHE.clear()
            training._MINUTE_CACHE.clear()
            empty_month = client.get("/api/training/kline?market=A&code=000001&period=month").json()
            assert empty_month["period"] == "month"
            assert empty_month["bars"] == []
            assert empty_month["source"] == ""
            assert empty_month["error"] is True
            failed_minute = client.get("/api/training/minute?market=A&code=000001").json()
            assert failed_minute["points"] == []
            assert failed_minute["source"] == ""
            assert failed_minute["prev_close"] is None
            assert failed_minute["error"] is True
            # 取数异常不写缓存：源恢复后立即再请求必须重新回源（不再命中旧失败缓存）
            calls_before_minute_retry = len(calls)
            monkeypatch.setattr(training.tencent, "minute_data", fake_minute)
            recovered_minute = client.get("/api/training/minute?market=A&code=000001").json()
            assert len(calls) == calls_before_minute_retry + 1
            assert calls[-1] == ("sz000001", "minute", 0)
            assert recovered_minute["error"] is False
            assert recovered_minute["source"] == "tencent_minute"
            assert recovered_minute["points"][0]["time"] == "09:30"
            # 恢复成功后按正常 TTL 缓存：同一 key 再请求不重复打源
            cached_recovered_minute = client.get(
                "/api/training/minute?market=A&code=000001"
            ).json()
            assert cached_recovered_minute["points"] == recovered_minute["points"]
            assert len(calls) == calls_before_minute_retry + 1
            # 月K 同理：异常不写缓存、恢复后立即回源，随后命中成功缓存
            calls_before_month_retry = len(calls)
            monkeypatch.setattr(training.tencent, "period_bars", fake_period)
            recovered_month = client.get(
                "/api/training/kline?market=A&code=000001&period=month"
            ).json()
            assert len(calls) == calls_before_month_retry + 1
            assert calls[-1] == ("sz000001", "month", 250)
            assert recovered_month["period"] == "month"
            assert recovered_month["error"] is False
            assert len(recovered_month["bars"]) == 1
            cached_recovered_month = client.get(
                "/api/training/kline?market=A&code=000001&period=month"
            ).json()
            assert cached_recovered_month["bars"] == recovered_month["bars"]
            assert len(calls) == calls_before_month_retry + 1

            def empty_minute_data(symbol: str, market: str = "A"):
                calls.append((symbol, "minute", 0))
                return {"date": "", "name": "", "prev_close": None, "points": []}

            monkeypatch.setattr(training.tencent, "minute_data", empty_minute_data)
            training._MINUTE_CACHE.clear()
            calls_before_blank = len(calls)
            blank_minute = client.get("/api/training/minute?market=A&code=000001").json()
            assert blank_minute["points"] == []
            assert blank_minute["source"] == ""
            assert blank_minute["prev_close"] is None
            assert blank_minute["error"] is False
            assert len(calls) == calls_before_blank + 1
            # 源正常空表仍按短 TTL 缓存：第二次命中空表缓存、不重复打源
            blank_minute_again = client.get("/api/training/minute?market=A&code=000001").json()
            assert blank_minute_again["points"] == []
            assert blank_minute_again["error"] is False
            assert len(calls) == calls_before_blank + 1
            assert client.get("/api/training/minute?code=").status_code == 400
        finally:
            web.app.dependency_overrides.clear()
            training._KLINE_CACHE.clear()
            training._MINUTE_CACHE.clear()


def _stub_quotes(monkeypatch: pytest.MonkeyPatch, price_by_symbol: dict[str, float]) -> None:
    from stock_agent import live_quotes

    live_quotes.clear_cache()

    def fake(symbols):
        out: dict[str, dict[str, object]] = {}
        for symbol in symbols:
            price = price_by_symbol.get(symbol)
            if price is not None:
                out["v_" + symbol] = {"name": "", "last_price": price, "prev_close": price}
        return out

    monkeypatch.setattr(training.tencent, "quotes", fake)


def test_limit_order_pending_freeze_cancel_and_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """限价买单：挂单冻结资金、挤不动冻结、字段校验、撤单释放、行情挂了先挂单。"""
    factory = _factory()
    with factory() as session:
        create_sim_account(session, 100000)
        _stub_quotes(monkeypatch, {"sh600519": 10.0})
        client = _client(session)
        try:
            payload = {
                "market": "A",
                "code": "600519",
                "name": "贵州茅台",
                "side": "buy",
                "price": 9.0,
                "shares": 100,
                "reason_tag": "估值便宜",
                "horizon": "3 个月",
                "invalidation": "跌破 8 元",
            }
            resp = client.post("/api/training/orders", json=payload)
            assert resp.status_code == 200
            order = resp.json()
            assert order["status"] == "pending"
            assert order["side"] == "buy"
            assert order["price"] == 9.0
            assert order["shares"] == 100.0
            assert order["filled_price"] is None
            assert order["order_date"] == _today()
            assert order["reason_tag"] == "估值便宜"
            assert order["horizon"] == "3 个月"
            assert order["invalidation"] == "跌破 8 元"

            summary = client.get("/api/training/account").json()
            frozen = round(900.0, 2) + round(900.0 * DEFAULT_BUY_FEE_RATE, 2)
            assert summary["cash"] == 100000.0
            assert summary["frozen_cash"] == frozen
            assert summary["available_cash"] == round(100000.0 - frozen, 2)
            assert summary["pending_order_count"] == 1

            # 有挂单冻结时，成交流水不能把冻结资金挤掉
            nearly_all = {
                "account": "sim",
                "market": "A",
                "code": "600519",
                "name": "贵州茅台",
                "side": "buy",
                "trade_date": _today(),
                "price": 99.5,
                "shares": 1000,
                "reason": "",
                "reason_tag": "估值便宜",
            }
            blocked = client.post("/api/trades", json=nearly_all)
            assert blocked.status_code == 400
            assert "挂单冻结资金不够" in blocked.json()["detail"]

            # 再下一笔超出可用资金的委托也被拦
            over = client.post(
                "/api/training/orders", json={**payload, "price": 99.5, "shares": 1000}
            )
            assert over.status_code == 400
            assert "挂单冻结资金不够" in over.json()["detail"]

            # 字段校验
            bad_lot = client.post("/api/training/orders", json={**payload, "shares": 150})
            assert bad_lot.status_code == 400
            assert "100 股" in bad_lot.json()["detail"]
            assert (
                client.post(
                    "/api/training/orders", json={**payload, "reason_tag": "随便写"}
                ).status_code
                == 400
            )
            assert (
                client.post("/api/training/orders", json={**payload, "side": "hold"}).status_code
                == 400
            )
            assert (
                client.post("/api/training/orders", json={**payload, "price": 0}).status_code
                == 400
            )

            # 撤单释放冻结
            cancelled = client.post(f"/api/training/orders/{order['id']}/cancel")
            assert cancelled.status_code == 200
            assert cancelled.json()["status"] == "cancelled"
            summary = client.get("/api/training/account").json()
            assert summary["frozen_cash"] == 0.0
            assert summary["available_cash"] == 100000.0
            assert summary["pending_order_count"] == 0
            assert client.post(f"/api/training/orders/{order['id']}/cancel").status_code == 400
            assert (
                client.patch(
                    f"/api/training/orders/{order['id']}", json={"price": 9.5}
                ).status_code
                == 400
            )
            assert client.post("/api/training/orders/99999/cancel").status_code == 404
            assert (
                client.patch("/api/training/orders/99999", json={"price": 9.5}).status_code == 404
            )

            # 行情取不到时先挂单，不报错
            def boom(symbols):
                raise RuntimeError("network down")

            monkeypatch.setattr(training.tencent, "quotes", boom)
            training.live_quotes.clear_cache()
            offline = client.post("/api/training/orders", json={**payload, "price": 8.8})
            assert offline.status_code == 200
            assert offline.json()["status"] == "pending"
            offline_id = offline.json()["id"]
            assert client.post(f"/api/training/orders/{offline_id}/cancel").status_code == 200
        finally:
            web.app.dependency_overrides.clear()


def test_limit_order_fills_on_quote_and_freezes_shares(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """限价卖单：冻结可卖、行情触及按现价成交、写成交（source=sim_order）并解冻。"""
    factory = _factory()
    with factory() as session:
        create_sim_account(session, 100000)
        _buy(session, "600519", day=_ago(3), price=10.0, shares=200)
        _stub_quotes(monkeypatch, {"sh600519": 11.0})
        client = _client(session)
        try:
            payload = {
                "market": "A",
                "code": "600519",
                "name": "贵州茅台",
                "side": "sell",
                "price": 12.0,
                "shares": 100,
                "reason_tag": "止盈",
            }
            created = client.post("/api/training/orders", json=payload)
            assert created.status_code == 200
            order = created.json()
            assert order["status"] == "pending"

            summary = client.get("/api/training/account").json()
            assert summary["positions"][0]["available"] == 100.0
            assert summary["frozen_cash"] == 0.0
            assert summary["pending_order_count"] == 1

            # 挂单冻结 100 股后，不能再手动卖 200 股（只剩 100 可卖）
            with pytest.raises(TradeImportError) as exc:
                record_sim_trade(
                    session,
                    market="A",
                    code="600519",
                    side="sell",
                    trade_date=_today(),
                    price=11.0,
                    shares=200,
                    reason_tag="止盈",
                )
            assert "挂单卖出" in str(exc.value)
            assert "冻结可卖不足" in str(exc.value)

            # 行情涨到 12.2：轮询委托列表触发成交，成交价按现价 12.2
            _stub_quotes(monkeypatch, {"sh600519": 12.2})
            listed = client.get("/api/training/orders").json()["items"]
            filled = next(item for item in listed if item["id"] == order["id"])
            assert filled["status"] == "filled"
            assert filled["filled_price"] == 12.2
            assert filled["trade_id"] is not None

            trades = client.get("/api/trades?account=sim").json()["items"]
            trade = next(item for item in trades if item["id"] == filled["trade_id"])
            assert trade["source"] == "sim_order"
            assert trade["side"] == "reduce"
            assert trade["price"] == 12.2
            assert trade["shares"] == 100.0
            assert trade["amount"] == 1220.0
            assert trade["fee"] == round(12.2 * 100 * DEFAULT_SELL_FEE_RATE, 2)
            assert trade["reason_tag"] == "止盈"

            summary = client.get("/api/training/account").json()
            assert summary["positions"][0]["shares"] == 100.0
            assert summary["positions"][0]["available"] == 100.0
            assert summary["pending_order_count"] == 0
            assert summary["frozen_cash"] == 0.0
            assert summary["available_cash"] == summary["cash"]

            # 委托成交不能在成交表里直接改 / 删
            deleted = client.delete(f"/api/trades/{trade['id']}")
            assert deleted.status_code == 400
            assert "委托成交不能" in deleted.json()["detail"]

            # 买：现价 9.0 ≤ 限价 9.5，下单即按现价 9.0 成交（有持仓 → add）
            _stub_quotes(monkeypatch, {"sh600519": 9.0})
            bargain = client.post(
                "/api/training/orders",
                json={
                    "market": "A",
                    "code": "600519",
                    "name": "贵州茅台",
                    "side": "buy",
                    "price": 9.5,
                    "shares": 100,
                    "reason_tag": "摊低成本",
                },
            )
            assert bargain.status_code == 200
            bought = bargain.json()
            assert bought["status"] == "filled"
            assert bought["filled_price"] == 9.0
            buy_trade = next(
                item
                for item in client.get("/api/trades?account=sim").json()["items"]
                if item["id"] == bought["trade_id"]
            )
            assert buy_trade["side"] == "add"
            assert buy_trade["price"] == 9.0
            assert buy_trade["amount"] == 900.0
            assert buy_trade["source"] == "sim_order"

            # 挂 8.8 限价：行情 9.0 时先挂着；quote 刷新到 8.7 时顺手撮合成交
            _stub_quotes(monkeypatch, {"sh600519": 9.0})
            waiting = client.post(
                "/api/training/orders",
                json={
                    **payload,
                    "side": "buy",
                    "price": 8.8,
                    "shares": 100,
                    "reason_tag": "估值便宜",
                },
            ).json()
            assert waiting["status"] == "pending"
            _stub_quotes(monkeypatch, {"sh600519": 8.7})
            quote = client.get("/api/training/quote?market=A&code=600519").json()
            assert quote["price"] == 8.7
            orders = client.get("/api/training/orders").json()["items"]
            done = next(item for item in orders if item["id"] == waiting["id"])
            assert done["status"] == "filled"
            assert done["filled_price"] == 8.7
        finally:
            web.app.dependency_overrides.clear()


def test_order_modify_expiry_and_hk_sell(monkeypatch: pytest.MonkeyPatch) -> None:
    """改单重算冻结并可直接触发成交；当日有效过期释放；港股卖单冻结 50 股。"""
    factory = _factory()
    with factory() as session:
        create_sim_account(session, 1000000)
        _buy(session, "00700", day=_ago(2), price=300.0, shares=100, market="HK", name="腾讯控股")
        _stub_quotes(monkeypatch, {"sh600519": 10.0, "hk00700": 310.0})
        client = _client(session)
        try:
            base = {
                "market": "A",
                "code": "600519",
                "name": "贵州茅台",
                "side": "buy",
                "price": 9.0,
                "shares": 100,
                "reason_tag": "估值便宜",
            }
            first = client.post("/api/training/orders", json=base).json()
            patched = client.patch(
                f"/api/training/orders/{first['id']}", json={"price": 9.2, "shares": 200}
            )
            assert patched.status_code == 200
            assert patched.json()["price"] == 9.2
            assert patched.json()["shares"] == 200.0
            assert patched.json()["status"] == "pending"
            summary = client.get("/api/training/account").json()
            assert summary["frozen_cash"] == round(9.2 * 200, 2) + round(
                9.2 * 200 * DEFAULT_BUY_FEE_RATE, 2
            )
            # 改单校验：A 股 100 股整数倍
            bad_edit = client.patch(
                f"/api/training/orders/{first['id']}", json={"shares": 150}
            )
            assert bad_edit.status_code == 400
            # 改到现价以上：立即按现价 10.0 成交
            hit = client.patch(f"/api/training/orders/{first['id']}", json={"price": 10.5})
            assert hit.status_code == 200
            assert hit.json()["status"] == "filled"
            assert hit.json()["filled_price"] == 10.0
            # 已成交的不能改 / 撤
            late_edit = client.patch(
                f"/api/training/orders/{first['id']}", json={"price": 11.0}
            )
            assert late_edit.status_code == 400
            assert client.post(f"/api/training/orders/{first['id']}/cancel").status_code == 400

            # 当日有效：昨天的挂单读取时标成已过期并释放冻结
            stale = client.post("/api/training/orders", json={**base, "price": 8.0}).json()
            assert stale["status"] == "pending"
            row = session.get(SimOrder, stale["id"])
            assert row is not None
            row.order_date = _ago(1)
            session.commit()
            listed = client.get("/api/training/orders").json()["items"]
            expired = next(item for item in listed if item["id"] == stale["id"])
            assert expired["status"] == "expired"
            summary = client.get("/api/training/account").json()
            assert summary["frozen_cash"] == 0.0
            assert summary["pending_order_count"] == 0

            # 港股：卖出挂单冻结 50 股；改低限价触发成交（T+0，按现价 310 成交）
            sell = client.post(
                "/api/training/orders",
                json={
                    "market": "HK",
                    "code": "00700",
                    "name": "腾讯控股",
                    "side": "sell",
                    "price": 320.0,
                    "shares": 50,
                    "reason_tag": "止盈",
                },
            ).json()
            assert sell["status"] == "pending"
            summary = client.get("/api/training/account").json()
            hk_pos = next(item for item in summary["positions"] if item["code"] == "00700")
            assert hk_pos["available"] == 50.0
            modified = client.patch(f"/api/training/orders/{sell['id']}", json={"price": 305.0})
            assert modified.status_code == 200
            assert modified.json()["status"] == "filled"
            assert modified.json()["filled_price"] == 310.0
            summary = client.get("/api/training/account").json()
            hk_pos = next(item for item in summary["positions"] if item["code"] == "00700")
            assert hk_pos["shares"] == 50.0
            assert hk_pos["available"] == 50.0

            # 没有持仓的票卖单被拦
            empty_sell = client.post(
                "/api/training/orders",
                json={
                    "market": "A",
                    "code": "000001",
                    "side": "sell",
                    "price": 10.0,
                    "shares": 100,
                    "reason_tag": "止盈",
                },
            )
            assert empty_sell.status_code == 400
            assert "挂单卖出" in empty_sell.json()["detail"]
        finally:
            web.app.dependency_overrides.clear()


def test_order_without_reason_tag_can_place_modify_and_fill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """委托不填理由也能挂单、改单、成交；乱填理由仍拦；手动记录仍必选理由。"""
    factory = _factory()
    with factory() as session:
        create_sim_account(session, 1000000)
        _stub_quotes(monkeypatch, {"sh600519": 10.0})
        client = _client(session)
        try:
            placed = client.post(
                "/api/training/orders",
                json={
                    "market": "A",
                    "code": "600519",
                    "name": "贵州茅台",
                    "side": "buy",
                    "price": 9.0,
                    "shares": 100,
                },
            )
            assert placed.status_code == 200
            order = placed.json()
            assert order["status"] == "pending"
            assert order["reason_tag"] == ""

            edited = client.patch(f"/api/training/orders/{order['id']}", json={"price": 9.2})
            assert edited.status_code == 200
            assert edited.json()["reason_tag"] == ""
            assert edited.json()["status"] == "pending"

            _stub_quotes(monkeypatch, {"sh600519": 9.0})
            listed = client.get("/api/training/orders").json()["items"]
            filled = next(item for item in listed if item["id"] == order["id"])
            assert filled["status"] == "filled"
            assert filled["filled_price"] == 9.0
            trade = next(
                item
                for item in client.get("/api/trades?account=sim").json()["items"]
                if item["id"] == filled["trade_id"]
            )
            assert trade["source"] == "sim_order"
            assert trade["reason_tag"] == ""

            bad = client.post(
                "/api/training/orders",
                json={
                    "market": "A",
                    "code": "600519",
                    "side": "buy",
                    "price": 9.0,
                    "shares": 100,
                    "reason_tag": "瞎编的理由",
                },
            )
            assert bad.status_code == 400
            assert "理由标签" in bad.json()["detail"]

            manual = client.post(
                "/api/trades",
                json={
                    "account": "sim",
                    "market": "A",
                    "code": "600519",
                    "name": "贵州茅台",
                    "side": "buy",
                    "trade_date": _today(),
                    "price": 9.0,
                    "shares": 100,
                },
            )
            assert manual.status_code == 400
            assert "理由标签" in manual.json()["detail"]
        finally:
            web.app.dependency_overrides.clear()


def test_rules_draft_uses_rule_draft_role_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """复盘草案角色单独指定档案与模型时，生成规则草案要用解析后的配置。"""
    from stock_agent import app_settings, connections

    settings = replace(
        Settings(),
        ark_api_key="",
        ark_base_url="https://env.example.com/v1",
        ark_model="env-model",
        connections_file=tmp_path / "connections.json",
        feishu_webhook_url="",
        feishu_signing_secret="",
        feishu_credential_file=tmp_path / "feishu.json",
    )
    factory = _factory()
    with factory() as session:
        _seed_sample(session)
        seed_defaults(session)
        connections.save_llm_profile(
            None,
            {
                "name": "主力",
                "base_url": "https://default.example.com/v1",
                "model": "default-model",
                "api_key": "default-key",
            },
            settings,
        )
        created = connections.save_llm_profile(
            None,
            {
                "name": "复盘专用",
                "base_url": "https://rule.example.com/v1",
                "model": "rule-default",
                "api_key": "rule-key",
            },
            settings,
        )
        rule_profile_id = created["profiles"][1]["id"]
        app_settings.set_model_roles(
            session,
            {"rule_draft": {"profile": rule_profile_id, "model": "rule-model"}},
            settings,
        )
        app_settings.set_research_effort(session, "medium")
        captured: dict = {}

        class FakeClient:
            def __init__(self, settings_arg, model=None, effort="", llm=None):
                captured.update(model=model, effort=effort, llm=llm)

            def draft_training_rules(self, payload):
                return TrainingRuleDraftBatch(rules=[])

        monkeypatch.setattr(training, "get_settings", lambda: settings)
        monkeypatch.setattr("stock_agent.agent.ArkResearchClient", FakeClient)

        result = training.draft_rules(session)

    assert result["generated"] == 0
    assert captured["llm"].profile_id == rule_profile_id
    assert captured["llm"].base_url == "https://rule.example.com/v1"
    assert captured["llm"].api_key == "rule-key"
    assert captured["model"] == "rule-model"
    assert captured["effort"] == "medium"

