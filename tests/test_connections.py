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
    monkeypatch.setattr(
        app_settings,
        "_chat_completion_probe",
        lambda llm: (True, "连接成功，模型已响应"),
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

    # 模型服务：保存后 llm_configured 立刻为真，测试连接走一次真实极小对话
    saved_llm = client.put(
        "/api/connections/llm",
        json={"api_key": "k-1", "base_url": "https://llm.example.com/v1", "model": "conn-model"},
    )
    assert saved_llm.status_code == 200
    assert connections.llm_configured(conn_settings) is True
    tested_llm = client.post("/api/connections/llm/test")
    assert tested_llm.status_code == 200
    assert "模型已响应" in tested_llm.json()["message"]
    assert "k-1" not in tested_llm.json()["message"]
    bad_llm = client.put("/api/connections/llm", json={"base_url": "ftp://bad"})
    assert bad_llm.status_code == 400

    # iFinD：填令牌后可测试（不发真实请求）
    assert client.post("/api/connections/ifind/test").status_code == 400
    assert client.put("/api/connections/ifind", json={"token": "tk-123"}).status_code == 200
    assert client.post("/api/connections/ifind/test").status_code == 200

    assert client.put("/api/connections/unknown", json={}).status_code == 400
    assert client.delete("/api/connections/unknown").status_code == 400


def test_legacy_single_llm_upgrades_to_default_profile(conn_settings: Settings) -> None:
    path = conn_settings.connections_file
    path.write_text(
        json.dumps(
            {
                "llm": {
                    "enabled": True,
                    "config": {
                        "base_url": "https://legacy.example.com/v1",
                        "model": "legacy-model",
                    },
                    "secret": {"api_key": "legacy-secret-key"},
                    "updated_at": "2026-01-01T00:00:00+00:00",
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    profiles = connections.llm_profiles(conn_settings)
    assert len(profiles) == 1
    assert profiles[0].id == connections.LLM_DEFAULT_PROFILE_ID
    assert profiles[0].name == "默认"
    assert profiles[0].base_url == "https://legacy.example.com/v1"
    assert profiles[0].model == "legacy-model"
    assert profiles[0].api_key == "legacy-secret-key"

    item = connections.public_item(connections.KIND_LLM, conn_settings)
    assert [profile["id"] for profile in item["profiles"]] == ["default"]
    assert item["profiles"][0]["is_default"] is True
    assert item["profiles"][0]["secrets"] == {"api_key": True}
    assert "legacy-secret-key" not in json.dumps(item, ensure_ascii=False)
    assert item["env_profile"]["source"] == "env"
    assert item["default_profile_id"] == "default"

    # 旧接口只改模型名：Key 保留，写回同时保留顶层旧字段与 profiles 列表
    connections.save_connection(connections.KIND_LLM, {"model": "legacy-2"}, conn_settings)
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["llm"]["config"]["model"] == "legacy-2"
    assert raw["llm"]["secret"]["api_key"] == "legacy-secret-key"
    assert raw["llm"]["profiles"][0]["config"]["model"] == "legacy-2"
    assert raw["llm"]["profiles"][0]["secret"]["api_key"] == "legacy-secret-key"
    assert len(raw["llm"]["profiles"]) == 1


def test_multiple_llm_profiles_sync_default_and_hide_secrets(
    conn_settings: Settings,
) -> None:
    settings = replace(conn_settings, ark_api_key="env-key")
    connections.save_llm_profile(
        None,
        {
            "name": "主力",
            "base_url": "https://default.example.com/v1",
            "model": "model-a",
            "api_key": "secret-a",
        },
        settings,
    )
    connections.save_llm_profile(
        None,
        {
            "name": "备用",
            "base_url": "https://backup.example.com/v1",
            "model": "model-b",
            "api_key": "secret-b",
        },
        settings,
    )

    item = connections.public_item(connections.KIND_LLM, settings)
    assert [profile["name"] for profile in item["profiles"]] == ["主力", "备用"]
    default_id = item["profiles"][0]["id"]
    backup_id = item["profiles"][1]["id"]
    assert default_id == "default"
    assert backup_id != default_id
    assert item["profiles"][0]["is_default"] is True
    assert item["profiles"][1]["is_default"] is False
    dumped = json.dumps(item, ensure_ascii=False)
    assert "secret-a" not in dumped and "secret-b" not in dumped
    assert item["profiles"][0]["config"]["model"] == "model-a"

    # 另一条档案留空 Key 不覆盖已存密钥
    connections.save_llm_profile(backup_id, {"model": "model-b2", "api_key": ""}, settings)
    assert connections.get_llm_profile(backup_id, settings).api_key == "secret-b"

    # 停用默认档案：下一条启用档案接管默认，顶层旧字段同步成它
    connections.save_llm_profile(default_id, {"enabled": False}, settings)
    raw = json.loads(settings.connections_file.read_text(encoding="utf-8"))
    assert connections.llm_config(settings).profile_id == backup_id
    assert raw["llm"]["config"]["base_url"] == "https://backup.example.com/v1"
    assert raw["llm"]["config"]["model"] == "model-b2"
    assert raw["llm"]["secret"]["api_key"] == "secret-b"
    assert raw["llm"]["enabled"] is True

    # 删除停用的默认档案：剩余档案仍在，顶层旧字段继续指向它
    connections.remove_llm_profile(default_id, settings)
    raw = json.loads(settings.connections_file.read_text(encoding="utf-8"))
    assert [profile["id"] for profile in raw["llm"]["profiles"]] == [backup_id]
    assert raw["llm"]["config"]["base_url"] == "https://backup.example.com/v1"

    # 删完最后一条：回退环境变量
    result = connections.remove_llm_profile(backup_id, settings)
    raw = json.loads(settings.connections_file.read_text(encoding="utf-8"))
    assert "llm" not in raw
    assert connections.llm_config(settings).source == "env"
    assert result["connected"] is True
    assert result["source"] == "env"


def test_local_llm_profile_can_omit_api_key(conn_settings: Settings) -> None:
    settings = replace(conn_settings, ark_api_key="")
    item = connections.save_llm_profile(
        None,
        {
            "name": "本地 Ollama",
            "base_url": "http://localhost:11434/v1",
            "model": "llama3.2",
        },
        settings,
    )
    profile = item["profiles"][0]
    assert profile["connected"] is True
    assert profile["secrets"] == {"api_key": False}
    assert item["connected"] is True
    llm = connections.llm_config(settings)
    assert llm.configured is True
    assert llm.source == "connection"
    assert llm.api_key == ""
    assert llm.base_url == "http://localhost:11434/v1"

    with pytest.raises(connections.ConnectionConfigError):
        connections.save_llm_profile(
            None,
            {
                "name": "远程无 Key",
                "base_url": "https://remote.example.com/v1",
                "model": "remote-model",
            },
            settings,
        )


def test_env_llm_profile_is_virtual_and_does_not_create_file(
    conn_settings: Settings,
) -> None:
    path = conn_settings.connections_file
    assert not path.exists()
    settings = replace(
        conn_settings,
        ark_api_key="env-secret-key",
        ark_base_url="https://env.example.com/v1",
        ark_model="env-model",
    )
    item = connections.public_item(connections.KIND_LLM, settings)
    assert not path.exists()
    assert item["profiles"] == []
    assert item["connected"] is True
    assert item["source"] == "env"
    assert item["detail"] == "来自环境变量 ARK_API_KEY"
    env_profile = item["env_profile"]
    assert env_profile["source"] == "env"
    assert env_profile["connected"] is True
    assert env_profile["is_default"] is True
    assert env_profile["config"] == {
        "base_url": "https://env.example.com/v1",
        "model": "env-model",
    }
    assert env_profile["secrets"] == {"api_key": True}
    assert "env-secret-key" not in json.dumps(item, ensure_ascii=False)

    no_key = connections.public_item(
        connections.KIND_LLM, replace(settings, ark_api_key="")
    )
    assert no_key["connected"] is False
    assert no_key["env_profile"]["connected"] is False
    assert no_key["env_profile"]["is_default"] is True


def test_save_connection_llm_keeps_extra_profiles(conn_settings: Settings) -> None:
    settings = replace(conn_settings, ark_api_key="")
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
    connections.save_llm_profile(
        None,
        {
            "name": "备用",
            "base_url": "https://b.example.com/v1",
            "model": "m-b",
            "api_key": "key-b",
        },
        settings,
    )
    connections.save_connection(connections.KIND_LLM, {"model": "m-a2"}, settings)
    profiles = connections.llm_profiles(settings)
    assert [profile.name for profile in profiles] == ["主力", "备用"]
    assert profiles[0].model == "m-a2"
    assert profiles[1].model == "m-b"
    with pytest.raises(connections.ConnectionConfigError):
        connections.save_llm_profile("env", {"base_url": "https://x.test/v1"}, settings)
    with pytest.raises(connections.ConnectionConfigError):
        connections.remove_llm_profile("env", settings)


def test_api_llm_profiles_crud_and_test(conn_settings: Settings, monkeypatch) -> None:
    monkeypatch.setattr(web, "settings", conn_settings)
    app_settings._test_last_attempt.clear()
    try:
        client = TestClient(web.app)
        created = client.post(
            "/api/connections/llm/profiles",
            json={
                "name": "主力",
                "base_url": "https://a.example.com/v1",
                "model": "m-a",
                "api_key": "key-profile-1",
            },
        )
        assert created.status_code == 200
        body = created.json()["item"]
        assert body["profiles"][0]["name"] == "主力"
        assert body["profiles"][0]["is_default"] is True
        assert "key-profile-1" not in json.dumps(body, ensure_ascii=False)
        profile_id = body["profiles"][0]["id"]

        # 远程地址缺 Key 拒绝；本机 Ollama 免 Key
        missing_key = client.post(
            "/api/connections/llm/profiles",
            json={"name": "远程", "base_url": "https://b.example.com/v1", "model": "m-b"},
        )
        assert missing_key.status_code == 400
        local = client.post(
            "/api/connections/llm/profiles",
            json={"name": "Ollama", "base_url": "http://localhost:11434/v1", "model": "llama3.2"},
        )
        assert local.status_code == 200
        assert local.json()["item"]["profiles"][1]["connected"] is True
        assert local.json()["item"]["profiles"][1]["secrets"] == {"api_key": False}

        calls: list[str] = []
        monkeypatch.setattr(
            app_settings,
            "_chat_completion_probe",
            lambda llm: (calls.append(llm.profile_id) or True, "连接成功，模型已响应"),
        )
        tested = client.post(f"/api/connections/llm/profiles/{profile_id}/test")
        assert tested.status_code == 200
        assert tested.json()["ok"] is True
        assert calls == [profile_id]
        assert client.post("/api/connections/llm/profiles/missing/test").status_code == 400

        updated = client.put(
            f"/api/connections/llm/profiles/{profile_id}",
            json={"name": "主力改名", "model": "m-a2", "api_key": ""},
        )
        assert updated.status_code == 200
        assert connections.get_llm_profile(profile_id, conn_settings).api_key == "key-profile-1"
        assert "key-profile-1" not in json.dumps(updated.json(), ensure_ascii=False)

        deleted = client.delete(f"/api/connections/llm/profiles/{profile_id}")
        assert deleted.status_code == 200
        assert [p["name"] for p in deleted.json()["item"]["profiles"]] == ["Ollama"]
        assert client.delete("/api/connections/llm/profiles/env").status_code == 400
        assert (
            client.put("/api/connections/llm/profiles/missing", json={"model": "m"}).status_code
            == 400
        )
    finally:
        app_settings._test_last_attempt.clear()
