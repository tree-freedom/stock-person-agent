"""研究进度落库的测试。

这块最容易坏的两种情况：
1. 进度写不进去就把研究也带崩了（必须吞异常）
2. 进程重启后残留 running，页面永远转圈（必须启动时清）

所以重点测"失败也不影响主流程"和"中断能被收拾掉"，而不是测 UI。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import progress as progress_module
from stock_agent.database import Base, ResearchCancel, ResearchStatus, Security


def _factory() -> sessionmaker:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture()
def db(monkeypatch) -> sessionmaker:
    factory = _factory()
    with factory() as session:
        session.add(
            Security(market="A", code="600519", symbol="sh600519", name="贵州茅台", industry="白酒")
        )
        session.commit()
    monkeypatch.setattr(progress_module, "SessionLocal", factory)
    return factory


def _row(factory: sessionmaker) -> ResearchStatus:
    with factory() as session:
        row = session.scalar(select(ResearchStatus))
        assert row is not None
        return row


def test_advance_records_stage_and_order(db):
    tracker = progress_module.ResearchProgress(1)
    tracker.start()
    tracker.advance("collect", "收集近四年披露")

    with db() as session:
        state = progress_module.read_status(session, 1)

    assert state["running"] is True
    assert state["step"] == 1
    assert state["total"] == len(progress_module.STAGES)
    assert state["stage"] == "下载并解析披露文件"
    assert state["detail"] == "收集近四年披露"
    # 步骤清单由后端给，前端只渲染——顺序错了页面就跟着错
    assert state["steps"] == progress_module.STAGE_LABELS
    assert state["elapsed_seconds"] >= 0


def test_finish_and_fail_are_terminal(db):
    tracker = progress_module.ResearchProgress(1)
    tracker.start()
    tracker.advance("save")
    tracker.finish("研究报告 v2 已生成")

    with db() as session:
        assert progress_module.read_status(session, 1)["status"] == "success"
    assert _row(db).step == len(progress_module.STAGES)

    tracker.fail("模型接口超时")
    with db() as session:
        state = progress_module.read_status(session, 1)
    assert state["status"] == "failed"
    assert state["running"] is False
    assert state["detail"] == "模型接口超时"


def test_note_is_throttled(db):
    """逐份文件的进展最多 1.5 秒写一次：60 份公告逐份写会把 SQLite 打满。"""
    tracker = progress_module.ResearchProgress(1)
    tracker.start()
    tracker.advance("collect")
    tracker.document_note(1, 34, "2023 年年度报告")
    tracker.document_note(2, 34, "2023 年中期报告")

    assert _row(db).detail == "第 1/34 份：2023 年年度报告"


def test_idle_when_never_researched(db):
    with db() as session:
        state = progress_module.read_status(session, 1)
    assert state["status"] == "idle"
    assert state["running"] is False
    assert state["steps"] == progress_module.STAGE_LABELS


def test_stale_running_is_reported_as_stalled(db):
    """容器被 kill 时后台线程不会留下任何收尾，只能靠"多久没动"判断卡死。"""
    tracker = progress_module.ResearchProgress(1)
    tracker.start()
    tracker.advance("collect")
    budget = progress_module.STAGE_BUDGET_SECONDS["collect"]
    with db() as session:
        row = session.scalar(select(ResearchStatus))
        row.updated_at = datetime.now(UTC) - timedelta(seconds=budget + 1)
        session.commit()

    with db() as session:
        state = progress_module.read_status(session, 1)

    assert state["status"] == "stalled"
    assert state["running"] is False  # 不置 False 的话前端会无限轮询
    assert state["stalled"] is True
    assert state["silent_seconds"] > budget


def test_stall_budget_follows_current_stage(db):
    """写研报本来就要好几分钟，不能拿"下载阶段"的短预算误判成卡死。"""
    tracker = progress_module.ResearchProgress(1)
    tracker.start()
    tracker.advance("analyze", "材料交给模型")
    silent = progress_module.STAGE_BUDGET_SECONDS["analyze"] - 30
    with db() as session:
        row = session.scalar(select(ResearchStatus))
        row.updated_at = datetime.now(UTC) - timedelta(seconds=silent)
        session.commit()

    with db() as session:
        state = progress_module.read_status(session, 1)

    assert state["status"] == "running"
    assert state["stall_after_seconds"] == progress_module.STAGE_BUDGET_SECONDS["analyze"]


def test_mark_interrupted_clears_running_rows(db):
    tracker = progress_module.ResearchProgress(1)
    tracker.start()

    assert progress_module.mark_interrupted() == 1
    with db() as session:
        state = progress_module.read_status(session, 1)
    assert state["status"] == "interrupted"
    assert "重启" in state["detail"]


def test_mark_interrupted_clears_cancelling_rows(db):
    """模型调用中途重启会留下永远"正在停止"的行，启动时必须一起清。"""
    progress_module.ResearchProgress(1).start()
    with db() as session:
        session.add(ResearchCancel(security_id=1))
        row = session.scalar(select(ResearchStatus))
        row.status = "cancelling"
        row.detail = "正在停止：当前步骤结束后退出"
        session.commit()

    assert progress_module.mark_interrupted() == 1
    with db() as session:
        state = progress_module.read_status(session, 1)
        assert state["status"] == "interrupted"
        assert state["running"] is False
        assert (
            session.scalar(select(ResearchCancel).where(ResearchCancel.security_id == 1)) is None
        )


def test_write_failure_never_raises(monkeypatch):
    """进度表写失败（锁表、磁盘满）不能把正在跑的研究带崩。"""

    class Boom:
        def __call__(self, *args, **kwargs):
            raise RuntimeError("database is locked")

    monkeypatch.setattr(progress_module, "SessionLocal", Boom())
    tracker = progress_module.ResearchProgress(1)
    tracker.start()
    tracker.advance("collect")
    tracker.finish("假装完成")  # 不抛异常即通过


@pytest.fixture()
def api(monkeypatch):
    """接口层：请求要能看到进度，所以接口和记录器必须连同一个库。"""
    from fastapi.testclient import TestClient

    from stock_agent.database import get_db
    from stock_agent.web import app

    factory = _factory()
    with factory() as session:
        session.add(
            Security(market="HK", code="00001", symbol="hk00001", name="长和", industry="综合")
        )
        session.commit()
    monkeypatch.setattr(progress_module, "SessionLocal", factory)

    session = factory()

    def _override() -> Session:
        return session

    app.dependency_overrides[get_db] = _override
    try:
        yield TestClient(app), factory
    finally:
        app.dependency_overrides.pop(get_db, None)
        session.close()


def test_trigger_writes_running_before_responding(api, monkeypatch):
    """点完按钮必须马上能读到 running，否则页面又回到"点了没反应"。"""
    client, factory = api
    from stock_agent import web

    monkeypatch.setattr(web, "run_research_job", lambda *args, **kwargs: None)

    response = client.post("/api/securities/1/research")
    assert response.status_code == 200

    state = client.get("/api/securities/1/research/status").json()
    assert state["status"] == "running"
    assert state["running"] is True
    assert state["stage"] == "准备"


def test_trigger_rejects_second_run_while_busy(api):
    """重复点会并发跑两份研究：双倍模型费用，两份报告抢同一个版本号。"""
    client, factory = api
    progress_module.ResearchProgress(1).start()

    response = client.post("/api/securities/1/research")
    assert response.status_code == 409
    assert "正在进行" in response.json()["detail"]


def test_status_404_for_unknown_security(api):
    client, _ = api
    assert client.get("/api/securities/999/research/status").status_code == 404


def test_cancel_request_stops_tracker_at_next_checkpoint(db):
    """点暂停后，下载循环要在下一份文件就退出，并落成 cancelled 而不是 failed。"""
    tracker = progress_module.ResearchProgress(1)
    tracker.start()
    tracker.advance("collect")
    with db() as session:
        session.add(ResearchCancel(security_id=1))
        session.commit()

    with db() as session:
        state = progress_module.read_status(session, 1)
    assert state["status"] == "cancelling"
    assert state["running"] is True  # 页面继续轮询，等任务真的退出
    assert state["cancelling"] is True

    with pytest.raises(progress_module.ResearchCancelled):
        tracker.document_note(2, 10, "2024 年年度报告")

    tracker.cancel()
    with db() as session:
        state = progress_module.read_status(session, 1)
    assert state["status"] == "cancelled"
    assert state["running"] is False
    assert "暂停" in state["detail"]


def test_new_run_clears_previous_cancel_request(db):
    """上一轮暂停过，重新开始时不能被那条旧请求立刻再停一次。"""
    progress_module.ResearchProgress(1).start()
    with db() as session:
        session.add(ResearchCancel(security_id=1))
        session.commit()

    progress_module.ResearchProgress(1).start()

    with db() as session:
        assert (
            session.scalar(select(ResearchCancel).where(ResearchCancel.security_id == 1)) is None
        )
        assert progress_module.read_status(session, 1)["status"] == "running"


def test_cancel_endpoint_flags_running_research(api):
    client, _ = api
    progress_module.ResearchProgress(1).start()

    response = client.post("/api/securities/1/research/cancel")
    assert response.status_code == 200
    assert "暂停" in response.json()["message"]

    state = client.get("/api/securities/1/research/status").json()
    assert state["status"] == "cancelling"
    assert state["cancelling"] is True
    assert state["running"] is True

    # 重复点暂停是幂等的，不该报错
    assert client.post("/api/securities/1/research/cancel").status_code == 200


def test_cancel_endpoint_rejects_when_nothing_running(api):
    client, _ = api
    response = client.post("/api/securities/1/research/cancel")
    assert response.status_code == 409
    assert "没有进行中" in response.json()["detail"]
