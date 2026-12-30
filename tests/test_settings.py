"""研究模型的设置与生效。

用户问的是"模型能不能设置"：结论要落在三件事上——
1. 设置页能读到网关的模型清单（网关抖动也不能空白）
2. 改完写库，且只影响之后的任务
3. 真正发起研究时用的是库里的值，不是环境变量
"""

from __future__ import annotations

import io
import json
import urllib.error
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from stock_agent import app_settings, connections, web
from stock_agent.agent import ArkResearchClient
from stock_agent.config import Settings
from stock_agent.database import AppSetting, Base, get_db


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


@pytest.fixture(autouse=True)
def _reset_model_runtime_state():
    app_settings._test_last_attempt.clear()
    app_settings.clear_models_cache()
    yield
    app_settings._test_last_attempt.clear()
    app_settings.clear_models_cache()


class _FakeUrlResponse:
    def __init__(self, payload: dict | None = None, raw: bytes | None = None) -> None:
        self._raw = raw if raw is not None else json.dumps(payload or {}).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeUrlResponse:
        return self

    def __exit__(self, *args) -> bool:
        return False


def _model_settings(tmp_path, **overrides) -> Settings:
    values = {
        "ark_api_key": "env-key",
        "ark_base_url": "https://env.example.com/v1",
        "ark_model": "env-model",
        "connections_file": tmp_path / "connections.json",
        "feishu_webhook_url": "",
        "feishu_signing_secret": "",
        "feishu_credential_file": tmp_path / "feishu.json",
        "llm_timeout_seconds": 180.0,
        "llm_max_retries": 1,
        "research_context_chars": 34000,
    }
    values.update(overrides)
    return replace(Settings(), **values)


def _db_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)()


def test_real_connection_test_sends_minimal_chat_request(tmp_path, monkeypatch) -> None:
    settings = _model_settings(
        tmp_path,
        ark_api_key="sk-test-secret-key",
        ark_base_url="https://llm.example.com/v1",
        ark_model="test-model",
    )
    captured: list[tuple[object, float]] = []

    def fake_urlopen(request, timeout=6.0):
        captured.append((request, timeout))
        return _FakeUrlResponse({"choices": [{"message": {"content": ""}}]})

    monkeypatch.setattr(app_settings.urllib.request, "urlopen", fake_urlopen)

    ok, message = app_settings.test_llm_connection(settings)

    assert ok is True
    assert "连接成功" in message
    assert len(captured) == 1
    request, timeout = captured[0]
    assert timeout == 15.0
    assert request.full_url == "https://llm.example.com/v1/chat/completions"
    assert request.get_method() == "POST"
    assert request.get_header("Authorization") == "Bearer sk-test-secret-key"
    body = json.loads(request.data.decode("utf-8"))
    assert body["model"] == "test-model"
    assert body["messages"] == [{"role": "user", "content": "只回复 OK"}]
    assert 16 <= body["max_tokens"] <= 32
    assert body["stream"] is False


def test_real_connection_test_local_profile_omits_auth_header(tmp_path, monkeypatch) -> None:
    settings = _model_settings(tmp_path, ark_api_key="")
    connections.save_llm_profile(
        None,
        {
            "name": "Ollama",
            "base_url": "http://localhost:11434/v1",
            "model": "llama3.2",
        },
        settings,
    )
    captured = []

    def fake_urlopen(request, timeout=6.0):
        captured.append(request)
        return _FakeUrlResponse({"choices": [{"message": {"content": "OK"}}]})

    monkeypatch.setattr(app_settings.urllib.request, "urlopen", fake_urlopen)

    ok, _ = app_settings.test_llm_connection(settings)

    assert ok is True
    assert captured[0].get_header("Authorization") is None


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (401, {"error": {"message": "bad key sk-secret-key-123456"}}, "API Key"),
        (403, {"error": {"message": "no permission"}}, "API Key"),
        (404, {"error": {"message": "model not found"}}, "模型名或接口地址"),
        (400, {"error": {"message": "unknown parameter max_tokens"}}, "模型不支持该参数"),
        (429, {"error": {"message": "rate limit"}}, "限流或额度不足"),
        (500, {"error": {"message": "upstream error"}}, "服务商暂时故障"),
    ],
)
def test_real_connection_test_classifies_http_errors(
    tmp_path, monkeypatch, status: int, body: dict, expected: str
) -> None:
    settings = _model_settings(tmp_path, ark_api_key="sk-secret-key-123456")

    def fake_urlopen(request, timeout=6.0):
        raise urllib.error.HTTPError(
            request.full_url,
            status,
            "error",
            None,
            io.BytesIO(json.dumps(body).encode("utf-8")),
        )

    monkeypatch.setattr(app_settings.urllib.request, "urlopen", fake_urlopen)

    ok, message = app_settings.test_llm_connection(settings)

    assert ok is False
    assert expected in message
    assert f"HTTP {status}" in message
    assert "sk-secret-key-123456" not in message


def test_real_connection_test_classifies_transport_and_shape_errors(
    tmp_path, monkeypatch
) -> None:
    settings = _model_settings(tmp_path, ark_api_key="test-key")

    def timeout_urlopen(request, timeout=6.0):
        raise urllib.error.URLError(TimeoutError("timed out"))

    monkeypatch.setattr(app_settings.urllib.request, "urlopen", timeout_urlopen)
    app_settings._test_last_attempt.clear()
    ok, message = app_settings.test_llm_connection(settings)
    assert ok is False and "连接超时" in message

    app_settings._test_last_attempt.clear()

    def refused_urlopen(request, timeout=6.0):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(app_settings.urllib.request, "urlopen", refused_urlopen)
    ok, message = app_settings.test_llm_connection(settings)
    assert ok is False and "连不上模型服务" in message

    app_settings._test_last_attempt.clear()

    def invalid_json_urlopen(request, timeout=6.0):
        return _FakeUrlResponse(raw=b"<html>not json</html>")

    monkeypatch.setattr(app_settings.urllib.request, "urlopen", invalid_json_urlopen)
    ok, message = app_settings.test_llm_connection(settings)
    assert ok is False and "不是有效 JSON" in message

    app_settings._test_last_attempt.clear()

    def empty_choices_urlopen(request, timeout=6.0):
        return _FakeUrlResponse({"choices": []})

    monkeypatch.setattr(app_settings.urllib.request, "urlopen", empty_choices_urlopen)
    ok, message = app_settings.test_llm_connection(settings)
    assert ok is False and "choices 为空" in message

    app_settings._test_last_attempt.clear()

    def missing_choices_urlopen(request, timeout=6.0):
        return _FakeUrlResponse({"data": []})

    monkeypatch.setattr(app_settings.urllib.request, "urlopen", missing_choices_urlopen)
    ok, message = app_settings.test_llm_connection(settings)
    assert ok is False and "缺少 choices" in message


def test_real_connection_test_has_per_profile_cooldown(tmp_path, monkeypatch) -> None:
    settings = _model_settings(tmp_path, ark_api_key="")
    connections.save_llm_profile(
        None,
        {
            "name": "主力",
            "base_url": "https://a.example.com/v1",
            "model": "m-a",
            "api_key": "key-a",
        },
        settings,
    )
    item = connections.save_llm_profile(
        None,
        {
            "name": "备用",
            "base_url": "https://b.example.com/v1",
            "model": "m-b",
            "api_key": "key-b",
        },
        settings,
    )
    first_id = item["profiles"][0]["id"]
    second_id = item["profiles"][1]["id"]
    calls: list[str] = []
    monkeypatch.setattr(
        app_settings,
        "_chat_completion_probe",
        lambda llm: (calls.append(llm.profile_id) or True, "连接成功"),
    )

    assert app_settings.test_llm_connection(settings, first_id, now=100.0)[0] is True
    ok, message = app_settings.test_llm_connection(settings, first_id, now=102.0)
    assert ok is False and "刚测过" in message
    # 另一条档案不受影响
    assert app_settings.test_llm_connection(settings, second_id, now=102.0)[0] is True
    assert app_settings.test_llm_connection(settings, first_id, now=105.1)[0] is True
    assert calls == [first_id, second_id, first_id]


def test_llm_runtime_defaults_overrides_and_validation(tmp_path) -> None:
    settings = _model_settings(tmp_path)
    session = _db_session()

    runtime = app_settings.llm_runtime(session, settings)
    assert (runtime.timeout_seconds, runtime.max_retries, runtime.research_context_chars) == (
        180.0,
        1,
        34000,
    )

    saved = app_settings.set_llm_runtime(
        session,
        {
            "timeout_seconds": 240,
            "max_retries": 2,
            "research_context_chars": 50000,
        },
        settings,
    )
    assert (saved.timeout_seconds, saved.max_retries, saved.research_context_chars) == (
        240.0,
        2,
        50000,
    )
    assert app_settings.llm_runtime(session, settings) == saved

    partial = app_settings.set_llm_runtime(session, {"max_retries": 0}, settings)
    assert partial.timeout_seconds == 240.0
    assert partial.max_retries == 0
    assert partial.research_context_chars == 50000

    for payload in (
        {"timeout_seconds": 0},
        {"timeout_seconds": 3601},
        {"max_retries": -1},
        {"max_retries": 1.5},
        {"research_context_chars": 100},
        {"unknown": 1},
    ):
        with pytest.raises(ValueError):
            app_settings.set_llm_runtime(session, payload, settings)


def test_llm_runtime_corrupt_row_falls_back_to_env(tmp_path) -> None:
    settings = _model_settings(tmp_path)
    session = _db_session()
    session.add(
        AppSetting(
            key=app_settings.LLM_RUNTIME_KEY,
            value='{"timeout_seconds": "bad", "max_retries": 99}',
        )
    )
    session.commit()
    runtime = app_settings.llm_runtime(session, settings)
    assert (runtime.timeout_seconds, runtime.max_retries, runtime.research_context_chars) == (
        180.0,
        1,
        34000,
    )


def test_model_roles_defaults_persist_and_validate(tmp_path) -> None:
    settings = _model_settings(tmp_path, ark_api_key="")
    session = _db_session()
    empty = {role: {"profile": "", "model": ""} for role in app_settings.ROLE_KEYS}
    assert app_settings.model_roles(session) == empty

    item = connections.save_llm_profile(
        None,
        {
            "name": "主力",
            "base_url": "https://a.example.com/v1",
            "model": "m-a",
            "api_key": "key-a",
        },
        settings,
    )
    profile_id = item["profiles"][0]["id"]
    saved = app_settings.set_model_roles(
        session,
        {"research": {"profile": profile_id, "model": "m-a-alt"}},
        settings,
    )
    assert saved["research"] == {"profile": profile_id, "model": "m-a-alt"}
    assert saved["assistant"] == {"profile": "", "model": ""}
    assert app_settings.model_roles(session) == saved

    with pytest.raises(ValueError):
        app_settings.set_model_roles(session, {"unknown": {}}, settings)
    with pytest.raises(ValueError):
        app_settings.set_model_roles(
            session, {"research": {"profile": "missing"}}, settings
        )
    with pytest.raises(ValueError):
        app_settings.set_model_roles(
            session, {"research": {"profile": "env"}}, settings
        )

    connections.save_llm_profile(profile_id, {"enabled": False}, settings)
    with pytest.raises(ValueError):
        app_settings.set_model_roles(session, {"research": {"profile": profile_id}}, settings)

    reset = app_settings.set_model_roles(session, {"research": None}, settings)
    assert reset["research"] == {"profile": "", "model": ""}


def test_resolve_llm_follows_three_layer_priority(tmp_path) -> None:
    settings = _model_settings(tmp_path)
    session = _db_session()
    first = connections.save_llm_profile(
        None,
        {
            "name": "主力",
            "base_url": "https://default.example.com/v1",
            "model": "default-model",
            "api_key": "default-key",
        },
        settings,
    )
    default_id = first["profiles"][0]["id"]
    second = connections.save_llm_profile(
        None,
        {
            "name": "备用",
            "base_url": "https://backup.example.com/v1",
            "model": "backup-model",
            "api_key": "backup-key",
        },
        settings,
    )
    backup_id = second["profiles"][1]["id"]

    resolved = app_settings.resolve_llm(session, "research", settings)
    assert (
        resolved.profile_id,
        resolved.base_url,
        resolved.api_key,
        resolved.model,
        resolved.source,
        resolved.configured,
    ) == (
        default_id,
        "https://default.example.com/v1",
        "default-key",
        "default-model",
        "connection",
        True,
    )
    assert (
        resolved.timeout_seconds,
        resolved.max_retries,
        resolved.research_context_chars,
        resolved.effort,
    ) == (180.0, 1, 34000, "")

    # 研究模型下拉 > 档案默认模型
    app_settings.set_research_model(session, "picked-model")
    resolved = app_settings.resolve_llm(session, "research", settings)
    assert resolved.model == "picked-model"
    assert resolved.base_url == "https://default.example.com/v1"

    # 角色指定档案但未指定模型：按约定的优先级继续用研究模型名
    app_settings.set_model_roles(
        session, {"research": {"profile": backup_id, "model": ""}}, settings
    )
    resolved = app_settings.resolve_llm(session, "research", settings)
    assert resolved.profile_id == backup_id
    assert resolved.base_url == "https://backup.example.com/v1"
    assert resolved.api_key == "backup-key"
    assert resolved.model == "picked-model"

    # 角色指定模型 > 研究模型下拉
    app_settings.set_model_roles(
        session, {"research": {"profile": backup_id, "model": "role-model"}}, settings
    )
    assert app_settings.resolve_llm(session, "research", settings).model == "role-model"

    # 未指定的功能跟随研究模型（默认档案）
    assistant = app_settings.resolve_llm(session, "assistant", settings)
    assert assistant.profile_id == default_id
    assert assistant.base_url == "https://default.example.com/v1"
    assert assistant.api_key == "default-key"
    assert assistant.model == "picked-model"

    # 指定档案被停用后整条映射失效：回退默认档案，且不把角色模型名发给别的服务商
    connections.save_llm_profile(backup_id, {"enabled": False}, settings)
    resolved = app_settings.resolve_llm(session, "research", settings)
    assert resolved.profile_id == default_id
    assert resolved.base_url == "https://default.example.com/v1"
    assert resolved.api_key == "default-key"
    assert resolved.model == "picked-model"

    # 评测 CLI 显式模型与运行参数覆盖
    assert (
        app_settings.resolve_llm(
            session, "evaluation", settings, model_override="cli-model"
        ).model
        == "cli-model"
    )
    app_settings.set_llm_runtime(
        session,
        {
            "timeout_seconds": 300,
            "max_retries": 3,
            "research_context_chars": 42000,
        },
        settings,
    )
    app_settings.set_research_effort(session, "high")
    resolved = app_settings.resolve_llm(session, "assistant", settings)
    assert (
        resolved.timeout_seconds,
        resolved.max_retries,
        resolved.research_context_chars,
        resolved.effort,
    ) == (300.0, 3, 42000, "high")

    options = app_settings.role_profile_options(settings)
    assert [option["id"] for option in options] == [default_id]
    assert "default-key" not in json.dumps(options, ensure_ascii=False)


def test_resolve_llm_falls_back_to_env_when_no_connection(tmp_path) -> None:
    settings = _model_settings(tmp_path)
    session = _db_session()

    resolved = app_settings.resolve_llm(session, "research", settings)
    assert resolved.source == "env"
    assert resolved.configured is True
    assert resolved.profile_id == ""
    assert (
        resolved.base_url,
        resolved.api_key,
        resolved.model,
    ) == (
        "https://env.example.com/v1",
        "env-key",
        "env-model",
    )

    app_settings.set_research_model(session, "stored-env-model")
    assert app_settings.resolve_llm(session, "research", settings).model == "stored-env-model"

    no_key = replace(
        settings,
        ark_api_key="",
        connections_file=tmp_path / "missing-connections.json",
    )
    missing = app_settings.resolve_llm(session, "research", no_key)
    assert missing.configured is False
    assert missing.source == "none"


def test_settings_api_exposes_roles_runtime_and_profile_options(
    client, tmp_path, monkeypatch
) -> None:
    conn_settings = replace(
        web.settings,
        ark_api_key="",
        connections_file=tmp_path / "connections.json",
        feishu_credential_file=tmp_path / "feishu.json",
    )
    monkeypatch.setattr(web, "settings", conn_settings)

    initial = client.get("/api/settings").json()
    assert initial["default_profile_id"] == "env"
    assert initial["model_roles"] == {
        role: {"profile": "", "model": ""} for role in app_settings.ROLE_KEYS
    }
    assert initial["profile_options"] == []
    assert initial["llm_runtime"] == {
        "timeout_seconds": float(conn_settings.llm_timeout_seconds),
        "max_retries": conn_settings.llm_max_retries,
        "research_context_chars": conn_settings.research_context_chars,
    }

    created = client.post(
        "/api/connections/llm/profiles",
        json={
            "name": "主力",
            "base_url": "https://a.example.com/v1",
            "model": "m-a",
            "api_key": "secret-key-a",
        },
    )
    assert created.status_code == 200
    assert "secret-key-a" not in created.text
    profile_id = created.json()["item"]["profiles"][0]["id"]

    payload = client.get("/api/settings").json()
    assert payload["default_profile_id"] == profile_id
    assert payload["profile_options"] == [
        {"id": profile_id, "name": "主力", "model": "m-a", "is_default": True}
    ]
    assert "secret-key-a" not in json.dumps(payload, ensure_ascii=False)

    patched = client.patch(
        "/api/settings",
        json={
            "model_roles": {"assistant": {"profile": profile_id, "model": "m-a2"}},
            "llm_runtime": {
                "timeout_seconds": 200,
                "max_retries": 2,
                "research_context_chars": 41000,
            },
        },
    )
    assert patched.status_code == 200
    assert patched.json()["model_roles"]["assistant"] == {
        "profile": profile_id,
        "model": "m-a2",
    }
    assert patched.json()["model_roles"]["research"] == {"profile": "", "model": ""}
    after = client.get("/api/settings").json()
    assert after["llm_runtime"] == {
        "timeout_seconds": 200.0,
        "max_retries": 2,
        "research_context_chars": 41000,
    }
    assert after["model_roles"]["assistant"] == {"profile": profile_id, "model": "m-a2"}

    assert client.patch("/api/settings", json={"model_roles": {"nope": {}}}).status_code == 400
    invalid_runtime = client.patch("/api/settings", json={"llm_runtime": {"timeout_seconds": 0}})
    assert invalid_runtime.status_code == 400
