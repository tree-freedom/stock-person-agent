from __future__ import annotations

import json
import stat

from stock_agent.config import Settings
from stock_agent.feishu_integration import FeishuCredentials, FeishuCredentialStore
from stock_agent.notifier import FeishuNotifier


class FakeResponse:
    def __init__(self, payload: dict) -> None:
        self.payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self.payload


def test_credential_store_round_trip(tmp_path):
    path = tmp_path / "feishu.json"
    store = FeishuCredentialStore(path)
    credentials = FeishuCredentials(
        app_id="cli_1234567890",
        app_secret="secret",
        open_id="ou_test",
        connected_at="2026-07-19T00:00:00+00:00",
    )

    store.save(credentials)

    assert store.load() == credentials
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    status = store.public_status()
    assert status["connected"] is True
    assert status["app_id"] != credentials.app_id
    assert status["recipient_ready"] is True

    store.remove()
    assert store.load() is None


def test_notifier_uses_scanned_app_credentials(tmp_path, monkeypatch):
    credential_path = tmp_path / "feishu.json"
    FeishuCredentialStore(credential_path).save(
        FeishuCredentials("cli_test", "secret", "ou_receiver")
    )
    settings = Settings(feishu_credential_file=credential_path)
    calls: list[tuple[str, dict]] = []

    def fake_post(url, **kwargs):
        calls.append((url, kwargs))
        if "/auth/v3/" in url:
            return FakeResponse({"code": 0, "tenant_access_token": "token"})
        return FakeResponse({"code": 0})

    monkeypatch.setattr("stock_agent.notifier.requests.post", fake_post)

    assert FeishuNotifier(settings).send("研究提醒", "发现重要公告", "http://local") is True
    assert len(calls) == 2
    assert calls[1][1]["json"]["receive_id"] == "ou_receiver"
    content = json.loads(calls[1][1]["json"]["content"])
    assert "研究提醒" in content["text"]
    assert "http://local" in content["text"]
