"""后台任务列表：高频任务不能把其他任务挤掉，深度研究按标的合并成一类。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from stock_agent import web
from stock_agent.database import Base, JobRun, get_db


@pytest.fixture()
def client(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'jobs.db'}",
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
    now = datetime.now(UTC)
    with factory() as session:
        # 通知派发每 30 秒一条：塞 50 条，旧的 limit 200 + 去重写法会被它占满窗口
        for index in range(50):
            session.add(
                JobRun(
                    job_name="notification_dispatch",
                    status="success",
                    detail=f"第 {index} 次",
                    started_at=now - timedelta(minutes=index),
                    finished_at=now - timedelta(minutes=index),
                )
            )
        session.add(
            JobRun(
                job_name="deep_research:1",
                status="success",
                detail="贵州茅台",
                started_at=now - timedelta(hours=3),
                finished_at=now - timedelta(hours=3),
            )
        )
        session.add(
            JobRun(
                job_name="deep_research:2",
                status="failed",
                detail="长和",
                started_at=now - timedelta(hours=2),
                finished_at=now - timedelta(hours=2),
            )
        )
        session.add(
            JobRun(
                job_name="market_scan",
                status="success",
                detail="20 只候选",
                started_at=now - timedelta(hours=1),
                finished_at=now - timedelta(hours=1),
            )
        )
        session.commit()
    yield TestClient(web.app)
    web.app.dependency_overrides.clear()


def test_jobs_keep_one_latest_row_per_kind(client) -> None:
    jobs = client.get("/api/dashboard").json()["jobs"]

    names = [job["job_name"] for job in jobs]
    # 高频任务只留一条，且深度研究两只票合成一条（留最近那只）
    assert names.count("notification_dispatch") == 1
    assert len([name for name in names if name.startswith("deep_research")]) == 1
    assert "market_scan" in names

    dispatch = next(job for job in jobs if job["job_name"] == "notification_dispatch")
    assert dispatch["detail"] == "第 0 次"
    research = next(job for job in jobs if job["job_name"].startswith("deep_research"))
    assert research["job_name"] == "deep_research:2"
    # 按开始时间倒序：最近的排最前
    assert jobs[0]["job_name"] == "notification_dispatch"
