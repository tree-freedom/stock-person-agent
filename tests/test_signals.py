"""哨兵信号的测试：线从哪来、什么才叫「刚穿下来」、提醒过就不重复。

重点是那些「看起来像信号、其实不是」的坑：
- 一直便宜的票不该天天提醒（那是噪音）；
- 提醒过的票短期内不该再提醒；
- 线不是我拍的数，是我自己的买入分位中位数；
- 库里没有这只票的记录时不能崩，也不能硬造一条。
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import signals, web
from stock_agent.config import Settings
from stock_agent.database import (
    Alert,
    AlertAck,
    Base,
    Security,
    Trade,
    ValuationSample,
    Watchlist,
    get_db,
)
from stock_agent.signals import (
    compute_valuation_signals,
    my_line,
    pending_signal,
    scan_valuation_signals,
    signal_json,
    signal_why,
)


def _factory() -> sessionmaker:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _security(session, market: str, code: str, name: str = "示例") -> Security:
    row = Security(
        market=market,
        code=code,
        symbol=f"{code}.{'HK' if market == 'HK' else 'SH'}",
        name=name,
    )
    session.add(row)
    session.commit()
    return row


def _weekly_samples(
    session,
    market: str,
    code: str,
    *,
    weeks: int = 52,
    base: float = 10.0,
    step: float = 1.0,
    last: float | None = None,
    end: date | None = None,
) -> None:
    """造一条周频 PE 序列：前 weeks 周一路上涨，最后一周给一个低点。"""
    today = end or date.today()
    start = today - timedelta(weeks=weeks)
    for index in range(weeks):
        session.add(
            ValuationSample(
                market=market,
                code=code,
                date=(start + timedelta(weeks=index)).isoformat(),
                pe=base + step * index,
                pb=1.0 + step * index,
            )
        )
    if last is not None:
        session.add(
            ValuationSample(
                market=market,
                code=code,
                date=today.isoformat(),
                pe=last,
                pb=1.0,
            )
        )
    session.commit()


def _buy(session, market: str, code: str, on: str, price: float = 10.0) -> None:
    session.add(
        Trade(
            market=market,
            code=code,
            name="示例",
            side="buy",
            trade_date=on,
            price=price,
            shares=100,
            amount=price * 100,
            source="manual",
            fingerprint=f"buy-{market}-{code}-{on}",
        )
    )
    session.commit()


def test_crossing_fires_with_facts_only() -> None:
    """穿下来才提醒，标题和正文只放事实。"""
    factory = _factory()
    with factory() as session:
        _security(session, "HK", "00700", "示例科技")
        _weekly_samples(session, "HK", "00700", last=5.0)
        _buy(session, "HK", "00700", (date.today() - timedelta(days=30)).isoformat())
        session.add(
            Watchlist(security_id=1, active=True, added_at=date.today())
        )
        session.commit()

        found = compute_valuation_signals(session, threshold=30.0)
        assert len(found) == 1
        item = found[0]
        assert item["code"] == "00700"
        assert item["percentile"] < 30
        assert item["previous_percentile"] > 30
        assert item["threshold"] == 30.0
        assert "你的线" in item["body"]
        assert "估值样本截至" in item["body"]
        assert "建议" not in item["body"] and "建议" not in item["title"]


def test_already_cheap_keeps_quiet() -> None:
    """一直便宜的票不提醒：噪音比漏报更糟。"""
    factory = _factory()
    with factory() as session:
        _security(session, "HK", "00700")
        # 一路下跌：现在便宜，七天前也便宜 → 不是这次穿下来的
        _weekly_samples(session, "HK", "00700", base=60.0, step=-1.0)
        session.add(Watchlist(security_id=1, active=True, added_at=date.today()))
        session.commit()
        assert compute_valuation_signals(session, threshold=30.0) == []


def test_cooldown_blocks_repeat() -> None:
    """提醒过的票，短期内不再提醒。"""
    factory = _factory()
    with factory() as session:
        _security(session, "HK", "00700")
        _weekly_samples(session, "HK", "00700", last=5.0)
        session.add(Watchlist(security_id=1, active=True, added_at=date.today()))
        session.commit()
        session.add(
            Alert(
                security_id=1,
                document_id=None,
                fingerprint="sig|valuation|HK|00700|earlier",
                level="important",
                title="[估值] 之前的提醒",
                body="上一轮",
            )
        )
        session.commit()
        assert compute_valuation_signals(session, threshold=30.0) == []


def test_checkpoint_alert_does_not_block_valuation_signal() -> None:
    """判断点提醒也挂在 alerts 里（document_id 为空），但不能算成提醒过估值。"""
    factory = _factory()
    with factory() as session:
        _security(session, "HK", "00700")
        _weekly_samples(session, "HK", "00700", last=5.0)
        session.add(Watchlist(security_id=1, active=True, added_at=date.today()))
        session.add(
            Alert(
                security_id=1,
                document_id=None,
                fingerprint="checkpoint:7:broken",
                level="important",
                title="[判断点] 示例科技：判断点被推翻",
                body="正文",
            )
        )
        session.commit()
        assert len(compute_valuation_signals(session, threshold=30.0)) == 1


def test_line_comes_from_my_own_buys() -> None:
    """线是我的买入分位中位数，不是拍脑袋的数。"""
    factory = _factory()
    with factory() as session:
        _security(session, "HK", "00700")
        _security(session, "HK", "00001")
        # 00700 的估值一路下行 → 那天买在低位 → 分位很低
        _weekly_samples(session, "HK", "00700", base=60.0, step=-1.0)
        # 00001 的估值一路上行 → 那天买在高位 → 分位很高
        _weekly_samples(session, "HK", "00001", base=10.0, step=1.0)
        _buy(session, "HK", "00700", (date.today() - timedelta(days=30)).isoformat())
        _buy(session, "HK", "00001", (date.today() - timedelta(days=30)).isoformat())
        line = my_line(session)
        assert line is not None
        assert 0 < line < 100
        # 两只票的分位一低一高，中位数落在中间
        assert 1 < line < 99


def test_missing_security_is_skipped() -> None:
    """没有票记录就跳过：不能硬造一条。"""
    factory = _factory()
    with factory() as session:
        _weekly_samples(session, "HK", "09999", last=5.0)
        assert compute_valuation_signals(session, threshold=30.0) == []


def test_signal_why_is_empty_for_unknown_body() -> None:
    """旧正文解析不出事实行时 why 留空，前端退回原样展示，不硬编一句。"""
    factory = _factory()
    with factory() as session:
        _security(session, "HK", "00700", "示例科技")
        alert = Alert(
            security_id=1,
            document_id=None,
            fingerprint="sig|valuation|HK|00700|legacy",
            level="important",
            title="[估值] 示例科技（00700.HK）",
            body="- 样本不足",
        )
        session.add(alert)
        session.commit()
        assert signal_json(session, alert)["why"] == ""


def test_signal_why_uses_touch_wording_when_equal_to_line() -> None:
    """分位正好落在线上（current == line）说「跌到」而不是「跌破」。"""
    body = (
        "- 触发：PE 三年分位从 35.0% 降到 30.0%\n"
        "- 你的线：30.0%（你历史买入的分位中位数）"
    )
    assert signal_why(body) == (
        "PE 三年分位从 35.0% 降到 30.0%，刚跌到你的线 30.0%（你历史买入的分位中位数）。"
    )


class _FakeNotifier:
    def __init__(self, settings) -> None:
        self.sent: list[tuple[str, str, str | None]] = []

    @property
    def configured(self) -> bool:
        return True

    def send(self, title: str, body: str, link: str | None = None) -> bool:
        self.sent.append((title, body, link))
        return True


def test_scan_writes_alert_sends_one_and_pending() -> None:
    """扫描写一条告警，飞书只推一条，待办能从接口取到。"""
    factory = _factory()
    sent: list[tuple[str, str, str | None]] = []

    class _Notifier:
        def __init__(self, settings) -> None:
            pass

        @property
        def configured(self) -> bool:
            return True

        def send(self, title, body, link=None):
            sent.append((title, body, link))
            return True

    with factory() as session:
        _security(session, "HK", "00700", "示例科技")
        _weekly_samples(session, "HK", "00700", last=5.0)
        session.add(Watchlist(security_id=1, active=True, added_at=date.today()))
        session.commit()

        monkey = pytest.MonkeyPatch()
        monkey.setattr(signals, "SessionLocal", factory)
        monkey.setattr(signals, "build_notifier", _Notifier)
        try:
            detail = scan_valuation_signals(Settings())
        finally:
            monkey.undo()
        assert "写入 1 条" in detail
        assert len(sent) == 1
        assert sent[0][0].startswith("[估值]")

        rows = session.scalars(select(Alert)).all()
        assert len(rows) == 1
        assert rows[0].document_id is None
        assert rows[0].sent is True

        pending = pending_signal(session)
        assert pending is not None
        assert pending["name"] == "示例科技"
        # 待办卡上「为什么提醒你」的人话：从正文事实拼出来，不给建议
        assert "PE 三年分位" in pending["why"]
        assert "刚跌破你的线 30.0%" in pending["why"]
        assert "建议" not in pending["why"]

        session.add(AlertAck(alert_id=rows[0].id))
        session.commit()
        assert pending_signal(session) is None


def test_push_and_todo_point_at_the_same_signal() -> None:
    """飞书推的那条和今天页顶的那条必须是同一只票。"""
    factory = _factory()
    sent: list[tuple[str, str, str | None]] = []

    class _Notifier:
        def __init__(self, settings) -> None:
            pass

        @property
        def configured(self) -> bool:
            return True

        def send(self, title, body, link=None):
            sent.append((title, body, link))
            return True

    with factory() as session:
        _security(session, "HK", "00700", "更便宜的那只")
        _security(session, "HK", "00909", "刚过线的那只")
        # 00700 跌得更深（last 更低 → 分位更低）
        _weekly_samples(session, "HK", "00700", last=1.0)
        _weekly_samples(session, "HK", "00909", last=9.0)
        session.add(Watchlist(security_id=1, active=True, added_at=date.today()))
        session.add(Watchlist(security_id=2, active=True, added_at=date.today()))
        session.commit()

        monkey = pytest.MonkeyPatch()
        monkey.setattr(signals, "SessionLocal", factory)
        monkey.setattr(signals, "build_notifier", _Notifier)
        try:
            scan_valuation_signals(Settings())
        finally:
            monkey.undo()

        assert len(sent) == 1
        pending = pending_signal(session)
        assert pending is not None
        # 飞书和待办指的是同一只票
        assert sent[0][0] == pending["title"]
        assert "更便宜的那只" in sent[0][0]


def test_web_endpoints() -> None:
    """两个接口：取待办、手动扫一次。"""
    factory = _factory()
    with factory() as session:
        web.app.dependency_overrides[get_db] = lambda: session
        monkey = pytest.MonkeyPatch()
        # 扫描要打在测试库上，而且不能真的发飞书
        monkey.setattr(signals, "SessionLocal", factory)
        monkey.setattr(signals, "build_notifier", _FakeNotifier)
        try:
            client = TestClient(web.app)
            pending = client.get("/api/signals/pending")
            assert pending.status_code == 200
            body = pending.json()
            assert body["items"] == []
            # 空待办也要能说清盯的盘子多大，否则空白和坏掉长得一样
            assert set(body["watching"]) == {"total", "holding", "watchlist"}

            scanned = client.post("/api/signals/scan")
            assert scanned.status_code == 200
            assert "detail" in scanned.json()
        finally:
            monkey.undo()
            web.app.dependency_overrides.clear()