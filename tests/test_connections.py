"""连接中心：统一存储、通知多渠道分发、模型 / iFinD 优先级与 /api/connections。"""

from __future__ import annotations

import json
import stat
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from stock_agent import app_settings, connections, notifier, web
from stock_agent.agent import ArkResearchClient
from stock_agent.config import Settings


class FakeResponse:
    def __init__(self, payload: dict | None = None, status_code: int = 200) -> None:
        self.payload = payload or {}
        self.status_code = status_code

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self.payload


@pytest.fixture
def conn_settings(tmp_path) -> Settings:
    return replace(
        Settings(),
        ark_api_key="",
        ark_base_url="https://env-llm.example.com/v1",
        ark_model="env-model",
        connections_file=tmp_path / "connections.json",
        feishu_webhook_url="",
        feishu_signing_secret="",
        feishu_credential_file=tmp_path / "feishu.json",
        app_base_url="https://example.com/stock-agent",
    )


def test_store_round_trip_and_permissions(conn_settings: Settings) -> None:
    store = connections.store(conn_settings)
    store.upsert(
        connections.KIND_WECOM_BOT,
        secret={"webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc"},
    )

    path = conn_settings.connections_file
    assert path.exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["wecom_bot"]["secret"]["webhook_url"].endswith("key=abc")

    # 空串不覆盖已有密钥
    store.upsert(connections.KIND_WECOM_BOT, secret={"webhook_url": ""})
    assert connections.get_record(connections.KIND_WECOM_BOT, conn_settings).secret[
        "webhook_url"
    ].endswith("key=abc")

    assert store.remove(connections.KIND_WECOM_BOT) is True
    assert connections.get_record(connections.KIND_WECOM_BOT, conn_settings) is None


def test_public_list_never_leaks_secrets(conn_settings: Settings) -> None:
    connections.save_connection(
        connections.KIND_WECOM_BOT,
        {"webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=secret-value"},
        conn_settings,
    )

    items = {item["kind"]: item for item in connections.list_public(conn_settings)}
    wecom = items[connections.KIND_WECOM_BOT]
    assert wecom["connected"] is True
    assert wecom["source"] == "connection"
    assert wecom["secrets"] == {"webhook_url": True}
    assert "secret-value" not in json.dumps(wecom, ensure_ascii=False)
    assert "secret" not in wecom
    assert set(items) == set(connections.CONNECTION_KINDS)


def test_save_connection_validates(conn_settings: Settings) -> None:
    with pytest.raises(connections.ConnectionConfigError):
        connections.save_connection("nope", {}, conn_settings)
    with pytest.raises(connections.ConnectionConfigError):
        connections.save_connection(connections.KIND_WEBHOOK, {}, conn_settings)
    with pytest.raises(connections.ConnectionConfigError):
        connections.save_connection(
            connections.KIND_WEBHOOK, {"url": "ftp://example.com/hook"}, conn_settings
        )
    with pytest.raises(connections.ConnectionConfigError):
        connections.save_connection(connections.KIND_LLM, {"model": "m"}, conn_settings)


def test_llm_connection_overrides_env_and_falls_back(conn_settings: Settings) -> None:
    assert connections.llm_configured(conn_settings) is False
    assert connections.llm_config(conn_settings).source == "none"

    connections.save_connection(
        connections.KIND_LLM,
        {
            "api_key": "conn-key",
            "base_url": "https://llm.example.com/v1",
            "model": "conn-model",
        },
        conn_settings,
    )
    config = connections.llm_config(conn_settings)
    assert config.source == "connection"
    assert (config.api_key, config.base_url, config.model) == (
        "conn-key",
        "https://llm.example.com/v1",
        "conn-model",
    )
    assert ArkResearchClient(conn_settings).model == "conn-model"

    env_settings = replace(conn_settings, ark_api_key="env-key")
    connections.remove_connection(connections.KIND_LLM, env_settings)
    fallback = connections.llm_config(env_settings)
    assert fallback.source == "env"
    assert (fallback.api_key, fallback.base_url, fallback.model) == (
        "env-key",
        "https://env-llm.example.com/v1",
        "env-model",
    )
    # 测试里常见的 SimpleNamespace 没有 connections_file 字段，也不能炸
    assert connections.llm_configured(SimpleNamespace(ark_api_key="x")) is True
    assert connections.llm_configured(SimpleNamespace(ark_api_key="")) is False


def test_feishu_connection_webhook_overrides_env(conn_settings: Settings) -> None:
    from stock_agent.feishu_integration import integration_status

    env_settings = replace(conn_settings, feishu_webhook_url="https://env.example.com/hook")
    connections.save_connection(
        connections.KIND_FEISHU,
        {"webhook_url": "https://conn.example.com/hook", "signing_secret": "s3cret"},
        env_settings,
    )

    assert connections.feishu_webhook_config(env_settings) == (
        "https://conn.example.com/hook",
        "s3cret",
    )
    assert notifier.FeishuNotifier(env_settings).webhook == "https://conn.example.com/hook"
    assert integration_status(env_settings)["mode"] == "webhook"

    connections.remove_connection(connections.KIND_FEISHU, env_settings)
    assert connections.feishu_webhook_config(env_settings) == (
        "https://env.example.com/hook",
        "",
    )


def test_notifier_fans_out_to_all_enabled_channels(conn_settings: Settings, monkeypatch) -> None:
    connections.save_connection(
        connections.KIND_WECOM_BOT,
        {"webhook_url": "https://wecom.example.com/hook"},
        conn_settings,
    )
    connections.save_connection(
        connections.KIND_WEBHOOK,
        {"url": "https://generic.example.com/hook"},
        conn_settings,
    )
    settings = replace(conn_settings, feishu_webhook_url="https://feishu.example.com/hook")
    calls: list[tuple[str, dict]] = []

    def fake_post(url, **kwargs):
        calls.append((url, kwargs))
        return FakeResponse({"code": 0, "errcode": 0})

    monkeypatch.setattr("stock_agent.notifier.requests.post", fake_post)

    hub = notifier.build_notifier(settings)
    assert hub.configured is True
    assert hub.channel_names == ["feishu", "wecom_bot", "webhook"]
    results = hub.deliver("标题", "正文", "https://example.com/security/1")

    assert [step.ok for step in results] == [True, True, True]
    by_url = {url: kwargs for url, kwargs in calls}
    assert by_url["https://feishu.example.com/hook"]["json"]["msg_type"] == "post"
    wecom = by_url["https://wecom.example.com/hook"]["json"]
    assert wecom["msgtype"] == "markdown"
    assert "标题" in wecom["markdown"]["content"]
    assert "https://example.com/security/1" in wecom["markdown"]["content"]
    generic = by_url["https://generic.example.com/hook"]["json"]
    assert generic == {
        "source": "stock-person-agent",
        "title": "标题",
        "body": "正文",
        "link": "https://example.com/security/1",
    }


def test_notifier_tolerates_one_failing_channel(conn_settings: Settings, monkeypatch) -> None:
    connections.save_connection(
        connections.KIND_WECOM_BOT,
        {"webhook_url": "https://wecom.example.com/hook"},
        conn_settings,
    )
    connections.save_connection(
        connections.KIND_WEBHOOK,
        {"url": "https://generic.example.com/hook"},
        conn_settings,
    )

    def fake_post(url, **kwargs):
        if "wecom" in url:
            raise RuntimeError("企微挂了")
        return FakeResponse({})

    monkeypatch.setattr("stock_agent.notifier.requests.post", fake_post)

    hub = notifier.build_notifier(conn_settings)
    results = hub.deliver("标题", "正文")
    assert [(step.channel, step.ok) for step in results] == [
        ("wecom_bot", False),
        ("webhook", True),
    ]
    assert "企微挂了" in results[0].error
    # 任意一个渠道成功，整条通知就算发送成功
    assert hub.send("标题", "正文") is True


def test_ifind_connection_token_takes_precedence(conn_settings: Settings, monkeypatch) -> None:
    from stock_agent.sources import ifind

    monkeypatch.setattr(ifind, "get_settings", lambda: conn_settings)
    monkeypatch.setattr(ifind.kb, "read_secret", lambda name: "kb-token")

    assert ifind._auth_token() == "kb-token"
    connections.save_connection(
        connections.KIND_IFIND, {"token": "ifind-direct-token"}, conn_settings
    )

    def boom(name):
        raise AssertionError("连接中心填了令牌就不该再读密钥库")

    monkeypatch.setattr(ifind.kb, "read_secret", boom)
    assert connections.ifind_token(conn_settings) == "ifind-direct-token"
    assert ifind._auth_token() == "ifind-direct-token"


def test_api_connections_crud_and_test(conn_settings: Settings, monkeypatch) -> None:
    monkeypatch.setattr(web, "settings", conn_settings)
    monkeypatch.setattr(
        "stock_agent.notifier.requests.post",
        lambda url, **kwargs: FakeResponse({"code": 0, "errcode": 0, "ok": True}),
    )
    monkeypatch.setattr(
        app_settings, "_fetch_models", lambda settings, timeout=6.0: ["conn-model", "other"]
    )
    client = TestClient(web.app)

    listed = client.get("/api/connections")
    assert listed.status_code == 200
    items = {item["kind"]: item for item in listed.json()["items"]}
    assert set(items) == {"feishu", "wecom_bot", "webhook", "llm", "ifind"}
    assert all(item["connected"] is False for item in items.values())

    # 通用 webhook：保存 → 显示已连接 → 测试 → 删除
    saved = client.put("/api/connections/webhook", json={"url": "https://hook.example.com/x"})
    assert saved.status_code == 200
    assert saved.json()["item"]["connected"] is True
    assert client.get("/api/connections").json()["items"][2]["secrets"] == {"url": True}
    tested = client.post("/api/connections/webhook/test")
    assert tested.status_code == 200 and tested.json()["ok"] is True
    deleted = client.delete("/api/connections/webhook")
    assert deleted.status_code == 200 and deleted.json()["item"]["connected"] is False

    # 模型服务：保存后 llm_configured 立刻为真，测试连接走网关清单
    saved_llm = client.put(
        "/api/connections/llm",
        json={"api_key": "k-1", "base_url": "https://llm.example.com/v1", "model": "conn-model"},
    )
    assert saved_llm.status_code == 200
    assert connections.llm_configured(conn_settings) is True
    tested_llm = client.post("/api/connections/llm/test")
    assert tested_llm.status_code == 200
    assert "conn-model" not in tested_llm.json()["message"]
    assert "2 个模型" in tested_llm.json()["message"]
    bad_llm = client.put("/api/connections/llm", json={"base_url": "ftp://bad"})
    assert bad_llm.status_code == 400

    # iFinD：填令牌后可测试（不发真实请求）
    assert client.post("/api/connections/ifind/test").status_code == 400
    assert client.put("/api/connections/ifind", json={"token": "tk-123"}).status_code == 200
    assert client.post("/api/connections/ifind/test").status_code == 200

    assert client.put("/api/connections/unknown", json={}).status_code == 400
    assert client.delete("/api/connections/unknown").status_code == 400
