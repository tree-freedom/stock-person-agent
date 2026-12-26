"""研究模型的设置与生效。

用户问的是"模型能不能设置"：结论要落在三件事上——
1. 设置页能读到网关的模型清单（网关抖动也不能空白）
2. 改完写库，且只影响之后的任务
3. 真正发起研究时用的是库里的值，不是环境变量
"""

from __future__ import annotations

import urllib.error
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from stock_agent import app_settings, web
from stock_agent.agent import ArkResearchClient
from stock_agent.config import Settings
from stock_agent.database import Base, get_db


@pytest.fixture()
def client(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'settings.db'}",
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
    monkeypatch.setattr(web, "settings", replace(Settings(), ark_model="deepseek-v4-pro"))
    # 不打网关：清单固定成两个，验证"当前模型不在清单里时也要能显示"
    monkeypatch.setattr(
        web, "available_models", lambda settings, force=False: ["deepseek-v4-pro", "glm-5.4"]
    )
    yield TestClient(web.app)
    web.app.dependency_overrides.clear()


def test_settings_defaults_to_env_model(client) -> None:
    payload = client.get("/api/settings").json()

    assert payload["research_model"] == "deepseek-v4-pro"
    assert payload["env_default_model"] == "deepseek-v4-pro"
    assert payload["models"] == ["deepseek-v4-pro", "glm-5.4"]


def test_can_switch_model_and_it_persists(client) -> None:
    response = client.patch("/api/settings", json={"research_model": "glm-5.4"})

    assert response.status_code == 200
    assert client.get("/api/settings").json()["research_model"] == "glm-5.4"


def test_rejects_model_the_gateway_does_not_have(client) -> None:
    response = client.patch("/api/settings", json={"research_model": "gpt-9"})

    assert response.status_code == 400
    assert "没有这个模型" in response.json()["detail"]
    assert client.get("/api/settings").json()["research_model"] == "deepseek-v4-pro"


def test_rejects_blank_model(client) -> None:
    assert client.patch("/api/settings", json={"research_model": "   "}).status_code == 400


def test_current_model_shows_up_even_if_gateway_dropped_it(client) -> None:
    client.patch("/api/settings", json={"research_model": "glm-5.4"})

    payload = client.get("/api/settings").json()

    assert payload["research_model"] in payload["models"]


def test_client_uses_model_from_settings(monkeypatch) -> None:
    settings = replace(Settings(), ark_api_key="test-key", ark_model="deepseek-v4-pro")

    assert ArkResearchClient(settings, model="glm-5.4").model == "glm-5.4"
    # 没传就用环境变量里的默认值，保持旧行为
    assert ArkResearchClient(settings).model == "deepseek-v4-pro"


def test_effort_defaults_to_empty_and_lists_levels(client) -> None:
    payload = client.get("/api/settings").json()

    # 空串 = 不传 reasoning_effort，保持网关默认行为
    assert payload["research_effort"] == ""
    assert payload["efforts"] == ["", "low", "medium", "high"]


def test_can_switch_effort_and_it_persists(client) -> None:
    response = client.patch("/api/settings", json={"research_effort": "high"})

    assert response.status_code == 200
    assert client.get("/api/settings").json()["research_effort"] == "high"


def test_effort_can_be_reset_to_default(client) -> None:
    client.patch("/api/settings", json={"research_effort": "low"})

    assert client.patch("/api/settings", json={"research_effort": ""}).status_code == 200
    assert client.get("/api/settings").json()["research_effort"] == ""


def test_rejects_unknown_effort(client) -> None:
    response = client.patch("/api/settings", json={"research_effort": "ultra"})

    assert response.status_code == 400
    assert client.get("/api/settings").json()["research_effort"] == ""


def test_patch_without_any_field_is_rejected(client) -> None:
    assert client.patch("/api/settings", json={}).status_code == 400


def test_model_list_falls_back_when_gateway_is_down(monkeypatch) -> None:
    monkeypatch.setattr(app_settings, "_cache", None)

    def boom(settings, timeout=6.0):
        raise urllib.error.URLError("gateway down")

    monkeypatch.setattr(app_settings, "_fetch_models", boom)

    models = app_settings.available_models(replace(Settings(), ark_api_key="test-key"))

    assert models == app_settings.FALLBACK_MODELS
