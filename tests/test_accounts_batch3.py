"""账户与角色批 3 回归：运维/扫描接口仅主人、非主人关闭外发通知。"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from stock_agent import auth, auth_routes, criteria, database, notifier, triggers, web
from stock_agent.database import (
    AuthUser,
    PriceTrigger,
    Security,
    TriggerEvent,
    bind_user_scope,
    ensure_schema,
)

OWNER_PASSWORD = "owner-pass-123"
MEMBER_PASSWORD = "member-pass-123"
TESTER_PASSWORD = "tester-pass-123"

OPS_ENDPOINTS = (
    "/api/trigger-poll",
    "/api/notify-dispatch",
    "/api/monitor",
    "/api/signals/scan",
    "/api/sentinel/scan?market=A&limit=5",
)


@pytest.fixture
def accounts_env(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'accounts.db'}",
        connect_args={"check_same_thread": False},
    )
    ensure_schema(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(database, "_test_default_user_id", None)
    monkeypatch.setattr(auth, "auth_enabled", lambda: True)
    auth_routes.reset_login_rate_limit()
    with factory() as db:
        db.add_all(
            [
                AuthUser(
                    id=1,
                    username="owner",
                    password_hash=auth.hash_password(OWNER_PASSWORD),
                    role="owner",
                    display_name="主人",
                    disabled=False,
                ),
                AuthUser(
                    id=2,
                    username="member",
                    password_hash=auth.hash_password(MEMBER_PASSWORD),
                    role="user",
                    display_name="普通同事",
                    disabled=False,
                ),
                AuthUser(
                    id=3,
                    username="qa",
                    password_hash=auth.hash_password(TESTER_PASSWORD),
                    role="test",
                    display_name="测试账号",
                    disabled=False,
                ),
            ]
        )
        db.commit()
    yield SimpleNamespace(engine=engine, factory=factory)
    engine.dispose()


def _client() -> TestClient:
    return TestClient(web.app, base_url="http://127.0.0.1:8766")


def _login(client: TestClient, username: str, password: str) -> dict:
    response = client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize(
    "username,password,role",
    [
        ("member", MEMBER_PASSWORD, "user"),
        ("qa", TESTER_PASSWORD, "test"),
    ],
)
def test_non_owner_gets_403_for_ops_and_scan_endpoints(
    accounts_env, username, password, role, monkeypatch
):
    called: list[str] = []

    def record(name: str):
        def _fake(*_args, **_kwargs):
            called.append(name)
            return {"started": True, "queued": False}

        return _fake

    for name in (
        "poll_price_triggers",
        "dispatch_notifications",
        "monitor_all",
        "scan_valuation_signals",
        "request_rescan",
    ):
        monkeypatch.setattr(web, name, record(name))

    client = _client()
    _login(client, username, password)
    assert client.get("/api/auth/me").json()["user"]["role"] == role

    for path in OPS_ENDPOINTS:
        response = client.post(path)
        assert response.status_code == 403, (role, path, response.status_code, response.text)
        assert "主人" in response.json()["detail"]
    assert called == []

    # 批 2 已上线的管理接口保持 403，没有被放宽
    assert client.get("/api/settings").status_code == 403
    assert client.get("/api/connections").status_code == 403
    assert client.get("/api/admin/users").status_code == 403
    # 个人页面照常可访问
    assert client.get("/api/dashboard").status_code == 200


def test_unauthenticated_ops_endpoints_return_401(accounts_env):
    client = _client()
    for path in OPS_ENDPOINTS:
        response = client.post(path)
        assert response.status_code == 401, (path, response.status_code, response.text)


def test_owner_can_still_call_ops_and_scan_endpoints(accounts_env, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(web, "poll_price_triggers", lambda settings: calls.append("poll"))
    monkeypatch.setattr(
        web, "dispatch_notifications", lambda settings: calls.append("dispatch")
    )
    monkeypatch.setattr(web, "monitor_all", lambda settings: calls.append("monitor"))
    monkeypatch.setattr(web, "scan_valuation_signals", lambda settings: "扫描完成")
    monkeypatch.setattr(
        web,
        "request_rescan",
        lambda markets, limit=50: {"started": True, "queued": False},
    )

    client = _client()
    _login(client, "owner", OWNER_PASSWORD)
    assert client.post("/api/trigger-poll").status_code == 200
    assert client.post("/api/notify-dispatch").status_code == 200
    assert client.post("/api/monitor").status_code == 200
    scanned = client.post("/api/signals/scan")
    assert scanned.status_code == 200
    assert scanned.json()["detail"] == "扫描完成"
    sentinel = client.post("/api/sentinel/scan?market=A&limit=5")
    assert sentinel.status_code == 200
    assert sentinel.json()["ok"] is True
    assert calls == ["poll", "dispatch", "monitor"]

    # 批 2 已上线的系统接口主人照常可用
    assert client.get("/api/settings").status_code == 200
    assert client.get("/api/connections").status_code == 200


def test_non_owner_criteria_change_saves_without_global_rescan(
    accounts_env, monkeypatch
):
    class _NoThread:
        def __init__(self, *_args, **_kwargs):
            raise AssertionError("非主人不应启动全局重扫线程")

    monkeypatch.setattr(criteria, "threading", SimpleNamespace(Thread=_NoThread))
    client = _client()
    _login(client, "member", MEMBER_PASSWORD)

    items = client.get("/api/criteria").json()["items"]
    assert items
    row = items[0]
    toggled = not row["enabled"]
    updated = client.patch(f"/api/criteria/{row['id']}", json={"enabled": toggled})
    assert updated.status_code == 200, updated.text
    payload = updated.json()
    assert payload["enabled"] is toggled
    assert payload["rescan"] == {"started": False, "queued": False}


def test_owner_criteria_change_still_triggers_global_rescan(accounts_env, monkeypatch):
    starts: list[tuple] = []

    class _RecordingThread:
        def __init__(self, target=None, args=(), daemon=None):
            self.target = target
            self.args = args
            self.daemon = daemon

        def start(self):
            starts.append(self.args)

    monkeypatch.setattr(criteria, "threading", SimpleNamespace(Thread=_RecordingThread))
    client = _client()
    _login(client, "owner", OWNER_PASSWORD)
    try:
        items = client.get("/api/criteria").json()["items"]
        assert items
        row = items[0]
        updated = client.patch(
            f"/api/criteria/{row['id']}", json={"enabled": not row["enabled"]}
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["rescan"] == {"started": True, "queued": False}
        assert len(starts) == 1
    finally:
        with criteria._scan_lock:
            criteria._scan_state.update({"running": False, "pending": None, "error": ""})


def test_notifier_blocks_non_owner_and_allows_owner_or_background(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "auth_enabled", lambda: True)
    sent_calls: list[str] = []

    class _Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"code": 0, "errcode": 0}

    def fake_post(url, **_kwargs):
        sent_calls.append(url)
        return _Response()

    monkeypatch.setattr(notifier.requests, "post", fake_post)
    settings = replace(
        web.settings,
        feishu_webhook_url="https://hook.example.test/feishu",
        feishu_signing_secret="",
        connections_file=tmp_path / "connections.json",
        feishu_credential_file=tmp_path / "feishu.json",
    )
    settings.ensure_directories()

    class _Channel:
        def __init__(self):
            self.calls = 0

        def send(self, title, body, link=None):
            self.calls += 1
            return True

    for role in ("user", "test"):
        token = auth._current_user.set(
            auth.AuthContext(id=9, username="u", display_name="u", role=role)
        )
        try:
            hub = notifier.build_notifier(settings)
            assert hub.configured is False
            assert hub.channel_names == []
            assert hub.send("标题", "正文", "https://example.test") is False
            assert notifier.FeishuNotifier(settings).send("标题", "正文") is False
            assert (
                notifier.WebhookNotifier("https://hook.example.test/w").send(
                    "标题", "正文"
                )
                is False
            )
            channel = _Channel()
            assert notifier.NotificationHub([("fake", channel)]).send("标题", "正文") is False
            assert channel.calls == 0
            assert sent_calls == []
        finally:
            auth._current_user.reset(token)

    owner_ctx = auth.AuthContext(id=1, username="owner", display_name="主人", role="owner")
    for ctx in (owner_ctx, None):
        token = auth._current_user.set(ctx) if ctx is not None else None
        try:
            hub = notifier.build_notifier(settings)
            assert hub.configured is True
            assert hub.channel_names == ["feishu"]
            assert hub.send("标题", "正文", "https://example.test") is True
            assert sent_calls[-1] == "https://hook.example.test/feishu"
            assert (
                notifier.WebhookNotifier("https://hook.example.test/w").send(
                    "标题", "正文"
                )
                is True
            )
            assert sent_calls[-1] == "https://hook.example.test/w"
        finally:
            if token is not None:
                auth._current_user.reset(token)


def test_dispatch_notifications_never_consumes_non_owner_events(accounts_env, monkeypatch):
    factory = accounts_env.factory
    with factory() as db:
        security = Security(
            market="A", code="600519", symbol="sh600519", name="贵州茅台"
        )
        db.add(security)
        db.commit()
        db.refresh(security)

        bind_user_scope(db, 3)
        test_trigger = PriceTrigger(
            security_id=security.id,
            direction="at_or_below",
            target_price=1500.0,
            status="triggered",
        )
        db.add(test_trigger)
        db.commit()
        db.refresh(test_trigger)
        test_event = TriggerEvent(
            trigger_id=test_trigger.id,
            security_id=security.id,
            fingerprint="fp-test",
            observed_price=1490.0,
            target_price=1500.0,
            direction="at_or_below",
            title="测试账号提醒",
            body="测试账号正文",
            sent=False,
        )
        db.add(test_event)
        db.commit()
        db.refresh(test_event)
        test_event_id = test_event.id

        bind_user_scope(db, 1)
        owner_trigger = PriceTrigger(
            security_id=security.id,
            direction="at_or_below",
            target_price=1500.0,
            status="triggered",
        )
        db.add(owner_trigger)
        db.commit()
        db.refresh(owner_trigger)
        owner_event = TriggerEvent(
            trigger_id=owner_trigger.id,
            security_id=security.id,
            fingerprint="fp-owner",
            observed_price=1490.0,
            target_price=1500.0,
            direction="at_or_below",
            title="主人提醒",
            body="主人正文",
            sent=False,
        )
        db.add(owner_event)
        db.commit()
        db.refresh(owner_event)
        owner_event_id = owner_event.id

    class _Notifier:
        configured = True

        def __init__(self):
            self.sent: list[tuple[str, str, str | None]] = []

        def send(self, title: str, body: str, link: str | None = None) -> bool:
            self.sent.append((title, body, link))
            return True

    fake = _Notifier()
    monkeypatch.setattr(triggers, "SessionLocal", factory)
    monkeypatch.setattr(triggers, "build_notifier", lambda settings: fake)

    detail = triggers.dispatch_notifications(web.settings)
    assert "发送 1/1 条事件" in detail
    assert [item[0] for item in fake.sent] == ["主人提醒"]

    with factory() as db:
        bind_user_scope(db, 1)
        owner_row = db.scalar(select(TriggerEvent).where(TriggerEvent.id == owner_event_id))
        assert owner_row is not None and owner_row.sent is True
    with factory() as db:
        bind_user_scope(db, 3)
        test_row = db.scalar(select(TriggerEvent).where(TriggerEvent.id == test_event_id))
        assert test_row is not None and test_row.sent is False
