"""哨兵候选点进个股页：按代码建档，不进自选。

卡片上的票大多不在库里，也没有自选记录——建档只保证个股页能打开，
不能顺手把它变成「我在跟踪的标的」。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from stock_agent import web
from stock_agent.database import Base, Security, SecurityUniverse, Watchlist, get_db


@pytest.fixture()
def client(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'open.db'}",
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
    with factory() as session:
        session.add(
            SecurityUniverse(
                market="A",
                code="000807",
                symbol="000807.SZ",
                name="云铝股份",
                industry="工业金属",
            )
        )
        session.commit()
    yield TestClient(web.app), factory
    web.app.dependency_overrides.clear()


def test_open_creates_security_without_touching_watchlist(client) -> None:
    api, factory = client
    response = api.post("/api/securities/open", json={"market": "A", "code": "000807"})
    assert response.status_code == 200
    body = response.json()
    assert body["symbol"] == "000807.SZ"
    assert body["name"] == "云铝股份"

    with factory() as session:
        security = session.get(Security, body["id"])
        assert security is not None
        # 建档不等于跟踪：自选里不该多出一行
        assert session.scalar(select(Watchlist)) is None


def test_open_is_idempotent(client) -> None:
    api, _ = client
    first = api.post("/api/securities/open", json={"market": "A", "code": "000807"}).json()
    second = api.post("/api/securities/open", json={"market": "A", "code": "000807"}).json()
    assert first["id"] == second["id"]


def test_open_fills_unknown_industry_from_candidate(client) -> None:
    api, factory = client
    body = api.post(
        "/api/securities/open",
        json={"market": "A", "code": "000807", "industry": "工业金属"},
    ).json()
    with factory() as session:
        assert session.get(Security, body["id"]).industry == "工业金属"


def test_open_unknown_code_is_404(client) -> None:
    api, _ = client
    response = api.post("/api/securities/open", json={"market": "A", "code": "999999"})
    assert response.status_code == 404
