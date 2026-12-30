"""数据源体检的状态判定。

这里最容易出错的是"降级"和"不可用"的边界：备用源顶住的时候去报警，
一周之后所有人都会把告警关掉。所以重点测分组判定和过期的处理。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import datasource
from stock_agent.database import Base, DataSourceCheck, SecurityUniverse, get_db
from stock_agent.sources import health
from stock_agent.web import app


def _session() -> Session:
    # TestClient 在别的线程里跑请求，内存库必须共用同一个连接，否则表都看不到
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _result(source: str, group: str, ok: bool, role: str = "primary", label: str = "") -> dict:
    return {
        "source": source,
        "label": label or source,
        "group": group,
        "role": role,
        "ok": ok,
        "latency_ms": 20,
        "detail": "" if ok else "boom",
        "checked_at": None,
    }


def test_all_ok():
    report = health.summarize(
        [
            _result("tencent_quote", "实时报价", True),
            _result("tencent_kline", "A股日线", True),
            _result("akshare_hist", "A股日线", True, role="backup"),
        ]
    )
    assert report["status"] == "ok"
    assert report["failed"] == []


def test_backup_failing_keeps_ok_but_flags_lost_redundancy():
    """备用源挂了不影响出数：状态仍 ok，但要记下来，否则"没退路"没人知道。"""
    report = health.summarize(
        [
            _result("tencent_kline", "A股日线", True),
            _result("akshare_hist", "A股日线", False, role="backup"),
        ]
    )
    assert report["status"] == "ok"
    assert report["down_groups"] == []
    assert report["redundancy_lost"] == ["A股日线"]
    assert report["failed"] == ["akshare_hist"]


def test_whole_group_failing_is_down():
    report = health.summarize(
        [
            _result("exchange_spot", "A股代码表", False),
            _result("sina_spot", "A股代码表", False, role="backup"),
            _result("eastmoney_spot", "A股代码表", False, role=health.ACCELERATE),
        ]
    )
    assert report["status"] == "down"
    assert report["down_groups"] == ["A股代码表"]


def _seed(
    session: Session,
    checked_at: datetime,
    *,
    exchange_ok: bool = True,
    sina_ok: bool = True,
    eastmoney_ok: bool = True,
) -> None:
    rows = [
        ("tencent_quote", "腾讯实时报价", "实时报价", "primary", True),
        ("tencent_kline", "腾讯日线", "A股日线", "primary", True),
        ("exchange_spot", "交易所 A 股（主源）", "A股代码表", "primary", exchange_ok),
        ("sina_spot", "新浪 A 股（备源）", "A股代码表", "backup", sina_ok),
        ("eastmoney_spot", "东财 A 股（加速）", "A股代码表", "accelerate", eastmoney_ok),
    ]
    for source, label, group, role, ok in rows:
        session.add(
            DataSourceCheck(
                source=source,
                label=label,
                group_name=group,
                role=role,
                ok=ok,
                latency_ms=30,
                detail="" if ok else "限流",
                checked_at=checked_at,
            )
        )
    session.commit()


def test_exchange_is_the_primary_code_table_source():
    """路由决策要锁死：A 股交易所名单主源，港股新浪主源 + 港交所名单备源。"""
    roles = {check.key: (check.group, check.role) for check in health.checks()}
    assert roles["exchange_spot"] == ("A股代码表", "primary")
    assert roles["sina_spot"] == ("A股代码表", "backup")
    assert roles["eastmoney_spot"] == ("A股代码表", health.ACCELERATE)
    assert roles["hk_sina_spot"] == ("港股代码表", "primary")
    assert roles["hkex_spot"] == ("港股代码表", "backup")
    assert roles["hk_spot"] == ("港股代码表", health.ACCELERATE)


@pytest.mark.parametrize(
    ("hour", "minute", "expected"),
    [(8, 59, False), (9, 0, True), (9, 29, True), (9, 30, False)],
)
def test_hk_preopen_window(hour, minute, expected):
    now = datetime(2026, 12, 18, hour, minute, tzinfo=health.HK_TZ)
    assert health._hk_preopen(now) is expected


def test_hk_sina_spot_skips_preopen_auction(monkeypatch):
    """每天 09:07 港股还没开盘，新浪只回空表，不能当成数据源挂了。"""
    monkeypatch.setattr(health, "_hk_preopen", lambda: True)
    check = next(item for item in health.checks() if item.key == "hk_sina_spot")
    result = health._run_one(check)
    assert result["ok"] is True
    assert "盘前" in result["detail"]


def test_hkex_spot_probe_uses_official_list(monkeypatch):
    """港交所官方名单体检复用 market 的下载解析，返回 Equity 行数。"""
    monkeypatch.setattr(
        health.market,
        "_hkex_hk_frame",
        lambda: pd.DataFrame({"代码": ["00001", "00700"], "名称": ["CKH", "TENCENT"]}),
    )
    check = next(item for item in health.checks() if item.key == "hkex_spot")
    result = health._run_one(check)
    assert result["ok"] is True
    assert result["detail"] == "2 只"


def test_accelerator_down_keeps_status_ok():
    report = health.summarize(
        [
            _result("exchange_spot", "A股代码表", True),
            _result("sina_spot", "A股代码表", True, role="backup"),
            _result("eastmoney_spot", "A股代码表", False, role=health.ACCELERATE),
        ]
    )
    assert report["status"] == "ok"
    assert report["down_groups"] == []
    assert report["redundancy_lost"] == []


def test_member_sources_down_with_only_accelerator_alive_is_down():
    """东财只叠估值、不顶替成员：交易所和新浪全挂时，东财活着也算不可用。"""
    report = health.summarize(
        [
            _result("exchange_spot", "A股代码表", False),
            _result("sina_spot", "A股代码表", False, role="backup"),
            _result("eastmoney_spot", "A股代码表", True, role=health.ACCELERATE),
        ]
    )
    assert report["status"] == "down"
    assert report["down_groups"] == ["A股代码表"]


def test_primary_down_with_backup_alive_is_degraded():
    report = health.summarize(
        [
            _result("exchange_spot", "A股代码表", False),
            _result("sina_spot", "A股代码表", True, role="backup"),
            _result("eastmoney_spot", "A股代码表", False, role=health.ACCELERATE),
        ]
    )
    assert report["status"] == "degraded"
    assert report["primary_down"] == ["A股代码表"]


def test_hk_primary_down_with_hkex_backup_is_degraded():
    report = health.summarize(
        [
            _result("hk_sina_spot", "港股代码表", False),
            _result("hkex_spot", "港股代码表", True, role="backup"),
            _result("hk_spot", "港股代码表", False, role=health.ACCELERATE),
        ]
    )
    assert report["status"] == "degraded"
    assert report["primary_down"] == ["港股代码表"]
    assert report["down_groups"] == []


def test_hk_member_sources_down_with_only_eastmoney_alive_is_down():
    """东财港股只叠估值、不顶替成员：新浪和港交所名单都挂时算不可用。"""
    report = health.summarize(
        [
            _result("hk_sina_spot", "港股代码表", False),
            _result("hkex_spot", "港股代码表", False, role="backup"),
            _result("hk_spot", "港股代码表", True, role=health.ACCELERATE),
        ]
    )
    assert report["status"] == "down"
    assert report["down_groups"] == ["港股代码表"]


def test_hk_eastmoney_accelerator_down_keeps_status_ok():
    """东财港股加速源挂掉只影响估值，港股成员仍有新浪 + 港交所名单。"""
    report = health.summarize(
        [
            _result("hk_sina_spot", "港股代码表", True),
            _result("hkex_spot", "港股代码表", True, role="backup"),
            _result("hk_spot", "港股代码表", False, role=health.ACCELERATE),
        ]
    )
    assert report["status"] == "ok"
    assert report["down_groups"] == []
    assert report["redundancy_lost"] == []


def test_status_reads_latest_and_marks_degraded():
    session = _session()
    _seed(session, datetime.now(UTC), exchange_ok=False)
    report = datasource.status(session)
    assert report["status"] == "degraded"
    assert report["age_minutes"] == 0
    # 降级要说清是主源挂了、现在靠谁出数，而不是笼统报"降级"
    assert "主源不可用" in report["message"] and "新浪 A 股（备源）" in report["message"]
    # 展示顺序按兜底链，不按数据库返回顺序
    assert [item["source"] for item in report["sources"]][0] == "tencent_quote"
    session.close()


def test_message_names_the_source_now_in_use():
    """实际遇到过：消息把"出错的源"当成"改用的源"，读起来正好相反。"""
    session = _session()
    now = datetime.now(UTC)
    rows = [
        ("exchange_spot", "交易所 A 股（主源）", "A股代码表", "primary", False),
        ("sina_spot", "新浪 A 股（备源）", "A股代码表", "backup", True),
        ("eastmoney_spot", "东财 A 股（加速）", "A股代码表", "accelerate", False),
        ("hk_sina_spot", "新浪港股（主源）", "港股代码表", "primary", False),
        ("hkex_spot", "港交所港股（备源）", "港股代码表", "backup", True),
        ("hk_spot", "东财港股（加速）", "港股代码表", "accelerate", False),
    ]
    for source, label, group, role, ok in rows:
        session.add(
            DataSourceCheck(
                source=source,
                label=label,
                group_name=group,
                role=role,
                ok=ok,
                latency_ms=30,
                detail="",
                checked_at=now,
            )
        )
    session.commit()

    message = datasource.status(session)["message"]

    assert "A股代码表改用新浪 A 股（备源）" in message
    assert "港股代码表改用港交所港股（备源）" in message
    session.close()


def test_accelerator_down_does_not_raise_degraded():
    session = _session()
    _seed(session, datetime.now(UTC), eastmoney_ok=False)
    report = datasource.status(session)
    assert report["status"] == "ok"
    assert report["healthy"] is True
    assert "不影响出数" in report["message"]
    session.close()


def test_stale_probe_data_is_not_ok():
    session = _session()
    _seed(session, datetime.now(UTC) - timedelta(minutes=datasource.STALE_MINUTES + 10))
    report = datasource.status(session)
    assert report["status"] == "stale"
    assert "体检调度可能停了" in report["message"]
    # 过期不等于数据源坏了：还是能出数，只是不该报警
    assert report["healthy"] is True
    session.close()


def test_removed_source_is_not_shown():
    """已经下线的检查项不再展示。

    检查改名或删除后，旧记录还会留在表里（保留 7 天），面板上会出现一个
    永远失败的幽灵项——之前的 akshare_hist 就是这样，它在代码里已经不存在了。
    """
    session = _session()
    now = datetime.now(UTC)
    _seed(session, now)
    session.add(
        DataSourceCheck(
            source="akshare_hist",
            label="akshare 历史行情",
            group_name="A股日线",
            role="backup",
            ok=False,
            latency_ms=30,
            detail="东财限流，等它自己恢复",
            checked_at=now,
        )
    )
    session.commit()

    report = datasource.status(session)

    assert "akshare_hist" not in [item["source"] for item in report["sources"]]
    assert "akshare_hist" not in report["failed"]
    assert "akshare_hist" not in report["message"]
    session.close()


def test_stale_data_with_a_down_group_still_fails(client_with_db):
    """过期不能盖住真故障：整组挂了就算数据旧也要报。

    去掉过期误报的时候差点把 down 判断排到过期后面——
    那样数据一旧，真挂了也会被当成"只是过期"静默掉。
    """
    client, session = client_with_db
    _seed(
        session,
        datetime.now(UTC) - timedelta(hours=6),
        exchange_ok=False,
        sina_ok=False,
        eastmoney_ok=False,
    )
    response = client.get("/api/datasource/health")
    assert response.status_code == 503
    payload = response.json()
    assert payload["down_groups"] == ["A股代码表"]
    assert payload["healthy"] is False


def test_no_records_reports_unknown():
    session = _session()
    report = datasource.status(session)
    assert report["status"] == "unknown"
    assert report["sources"] == []
    session.close()


@pytest.fixture
def client_with_db():
    session = _session()

    def _override() -> Session:
        return session

    app.dependency_overrides[get_db] = _override
    try:
        yield TestClient(app), session
    finally:
        app.dependency_overrides.pop(get_db, None)
        session.close()


def test_endpoint_returns_200_when_degraded(client_with_db):
    client, session = client_with_db
    _seed(session, datetime.now(UTC), exchange_ok=False)
    response = client.get("/api/datasource/health")
    assert response.status_code == 200
    assert response.json()["status"] == "degraded"
    # 探针用这个布尔值判断，降级必须仍然算健康
    assert response.json()["healthy"] is True


def test_endpoint_stays_200_when_exchange_primary_ok_and_push2_down(client_with_db):
    """东财 push2 加速源挂掉不能让 A 股代码表整组判不可用。"""
    client, session = client_with_db
    _seed(session, datetime.now(UTC), sina_ok=False, eastmoney_ok=False)
    response = client.get("/api/datasource/health")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["healthy"] is True
    assert payload["down_groups"] == []
    assert any(
        item["source"] == "exchange_spot" and item["group"] == "A股代码表" and item["ok"]
        for item in payload["sources"]
    )


def test_endpoint_returns_503_when_group_is_down(client_with_db):
    client, session = client_with_db
    now = datetime.now(UTC)
    for source, label, role in (
        ("exchange_spot", "交易所 A 股（主源）", "primary"),
        ("sina_spot", "新浪 A 股（备源）", "backup"),
        ("eastmoney_spot", "东财 A 股（加速）", "accelerate"),
    ):
        session.add(
            DataSourceCheck(
                source=source,
                label=label,
                group_name="A股代码表",
                role=role,
                ok=False,
                latency_ms=0,
                detail="挂了",
                checked_at=now,
            )
        )
    session.commit()
    response = client.get("/api/datasource/health")
    assert response.status_code == 503
    assert response.json()["down_groups"] == ["A股代码表"]
    assert response.json()["healthy"] is False


def test_endpoint_does_not_fail_when_probe_data_is_stale(client_with_db):
    """体检数据过期是"体检调度"的问题，不该让探针报错。

    容器重启一次就把每小时体检往后推最多 60 分钟，连续部署就攒成几个小时的
    空档——过去 7 天报了 7 次，全是误报。真挂了的时候报警没人信，比不报还糟。
    """
    client, session = client_with_db
    _seed(session, datetime.now(UTC) - timedelta(hours=6))
    response = client.get("/api/datasource/health")
    assert response.status_code == 200
    payload = response.json()
    # 状态还是要说清楚是过期，只是不再当成"数据源不可用"
    assert payload["status"] == "stale"
    assert payload["healthy"] is True


def test_probe_and_store_persists_every_source(monkeypatch):
    session = _session()
    monkeypatch.setattr(datasource, "SessionLocal", lambda: session)
    monkeypatch.setattr(datasource, "UNIVERSE_MINIMUM", {"A": 1, "HK": 1})
    for code, market in (("600519", "A"), ("00700", "HK")):
        session.add(
            SecurityUniverse(
                market=market, code=code, symbol=f"{code}.X", name=code, is_active=True
            )
        )
    session.commit()
    monkeypatch.setattr(
        health,
        "run_checks",
        lambda: [
            _result("tencent_quote", "实时报价", True),
            _result("tencent_kline", "A股日线", True),
        ],
    )
    report = datasource.probe_and_store()
    assert report["status"] == "ok"
    stored = datasource.status(session)
    assert {item["source"] for item in stored["sources"]} == {
        "tencent_quote",
        "tencent_kline",
        "universe_size",
    }
    session.close()


def test_universe_check_flags_shrunken_pool():
    session = _session()
    session.add(
        SecurityUniverse(
            market="A", code="600519", symbol="600519.SH", name="贵州茅台", is_active=True
        )
    )
    session.commit()
    row = datasource._universe_check(session)
    assert row["ok"] is False
    assert "A 1" in row["detail"] and "低于" in row["detail"]
    session.close()
