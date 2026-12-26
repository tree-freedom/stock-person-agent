"""数据库引擎基础测试。"""

from __future__ import annotations

from sqlalchemy import text

from stock_agent import database


def test_sqlite_engine_enables_wal_and_busy_timeout(tmp_path):
    engine = database._create_engine(f"sqlite:///{tmp_path / 'wal.db'}")
    try:
        with engine.connect() as conn:
            assert conn.execute(text("PRAGMA journal_mode")).scalar() == "wal"
            assert int(conn.execute(text("PRAGMA busy_timeout")).scalar() or 0) >= 30000
    finally:
        engine.dispose()
