"""备份、告警已处理：这两件事都是"闭环最后一公里"，必须有测试盯着。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from stock_agent import backup as backup_module
from stock_agent.backup import KEEP_BACKUPS, backup_dir, latest_backup, run_backup
from stock_agent.config import Settings
from stock_agent.database import Alert, AlertAck, Base, JobRun, Security


def _session(tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'app.db'}")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)()


def test_backup_writes_consistent_copy_and_rotates(tmp_path, monkeypatch) -> None:
    from dataclasses import replace

    db_file = tmp_path / "stock_agent.db"
    engine = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    session.add(Security(market="A", code="600519", symbol="600519.SH", name="贵州茅台"))
    session.commit()
    session.close()

    monkeypatch.setattr(
        backup_module, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False)
    )
    settings = replace(Settings(), database_url=f"sqlite:///{db_file}")

    result = run_backup(settings)
    assert result["size"] > 0
    assert latest_backup(settings)["count"] == 1

    # 轮转：再多做几份，只留 KEEP_BACKUPS 份
    for _ in range(KEEP_BACKUPS + 2):
        run_backup(settings)
    assert latest_backup(settings)["count"] == KEEP_BACKUPS
    assert len(list(backup_dir(settings).glob("stock_agent-*.db"))) == KEEP_BACKUPS


def test_running_job_rows_are_closed_on_startup(tmp_path, monkeypatch) -> None:
    """进程重启后没有后台线程活着，running 的作业记录必须收尾。

    否则任务历史页会永远挂一条"12 小时前开始、仍在运行"的假任务。
    """
    from stock_agent import progress as progress_module

    engine = create_engine(f"sqlite:///{tmp_path / 'jobs.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(progress_module, "SessionLocal", factory)

    with factory() as session:
        session.add(JobRun(job_name="research_pipeline", status="running", detail=""))
        session.add(JobRun(job_name="price_polling", status="success", detail="命中 0 条"))
        session.commit()

    assert progress_module.mark_interrupted_jobs() == 1
    with factory() as session:
        pipeline = session.scalar(select(JobRun).where(JobRun.job_name == "research_pipeline"))
        assert pipeline is not None
        assert pipeline.status == "failed"
        assert "中断" in pipeline.detail
        assert pipeline.finished_at is not None
        # 已经跑完的不动
        polling = session.scalar(select(JobRun).where(JobRun.job_name == "price_polling"))
        assert polling.status == "success"


def test_alert_handled_flag_round_trips(tmp_path) -> None:
    session = _session(tmp_path)
    security = Security(market="A", code="600519", symbol="600519.SH", name="贵州茅台")
    session.add(security)
    session.commit()
    alert = Alert(
        security_id=security.id,
        fingerprint="fp-1",
        level="critical",
        title="重大合同",
        body="正文",
    )
    session.add(alert)
    session.commit()

    session.add(AlertAck(alert_id=alert.id, handled_at=datetime.now(UTC)))
    session.commit()
    assert session.get(AlertAck, alert.id) is not None

    session.delete(session.get(AlertAck, alert.id))
    session.commit()
    assert session.scalars(select(AlertAck)).all() == []
