"""账户与角色批 2 回归：角色鉴权、管理接口、CLI、系统设置接口仅主人。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from stock_agent import accounts, auth, auth_routes, database, web
from stock_agent.database import AuthSession, AuthUser, ensure_schema

OWNER_PASSWORD = "owner-pass-123"
MEMBER_PASSWORD = "member-pass-123"
TESTER_PASSWORD = "tester-pass-123"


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
                AuthUser(
                    id=4,
                    username="legacy-guest",
                    password_hash=auth.hash_password("guest-pass-123"),
                    role="guest",
                    display_name="旧访客",
                    disabled=True,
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


def test_me_includes_role_for_owner_user_test(accounts_env):
    for username, password, role in (
        ("owner", OWNER_PASSWORD, "owner"),
        ("member", MEMBER_PASSWORD, "user"),
        ("qa", TESTER_PASSWORD, "test"),
    ):
        client = _client()
        payload = _login(client, username, password)
        assert payload["user"]["role"] == role
        me = client.get("/api/auth/me").json()
        assert me["authenticated"] is True
        assert me["user"]["role"] == role


def test_owner_can_list_create_accounts_without_echoing_secrets(accounts_env):
    client = _client()
    _login(client, "owner", OWNER_PASSWORD)

    listed = client.get("/api/admin/users")
    assert listed.status_code == 200
    items = listed.json()["items"]
    assert [item["username"] for item in items] == ["owner", "member", "qa"]
    assert all("legacy-guest" not in item["username"] for item in items)
    text = listed.text
    assert "password" not in text
    assert "scrypt$" not in text

    created = client.post(
        "/api/admin/users",
        json={
            "username": "alice",
            "password": "alice-strong-pass-1",
            "role": "user",
            "display_name": "爱丽丝",
        },
    )
    assert created.status_code == 201, created.text
    payload = created.json()
    assert payload["username"] == "alice"
    assert payload["role"] == "user"
    assert payload["display_name"] == "爱丽丝"
    assert payload["disabled"] is False
    assert "password" not in created.text
    assert "alice-strong-pass-1" not in created.text
    assert "scrypt$" not in created.text

    with accounts_env.factory() as db:
        row = db.scalar(select(AuthUser).where(AuthUser.username == "alice"))
        assert row is not None
        assert row.password_hash != "alice-strong-pass-1"
        assert row.password_hash.startswith("scrypt$")
        assert auth.verify_password("alice-strong-pass-1", row.password_hash) is True

    # 新账号可以登录，且角色随 /api/auth/me 返回
    alice_client = _client()
    login_payload = _login(alice_client, "alice", "alice-strong-pass-1")
    assert login_payload["user"]["role"] == "user"
    assert alice_client.get("/api/dashboard").status_code == 200

    # 可建测试账号
    test_account = client.post(
        "/api/admin/users",
        json={"username": "qa-two", "password": "qa-two-pass-999", "role": "test"},
    )
    assert test_account.status_code == 201
    assert test_account.json()["role"] == "test"
    assert test_account.json()["display_name"] == "qa-two"

    # 重名 409
    duplicate = client.post(
        "/api/admin/users",
        json={"username": "alice", "password": "another-pass-123"},
    )
    assert duplicate.status_code == 409
    assert "已存在" in duplicate.json()["detail"]

    # 不允许建 owner / 非法角色 / 非法用户名 / 短密码
    for body in (
        {"username": "boss2", "password": "boss2-pass-123", "role": "owner"},
        {"username": "boss3", "password": "boss3-pass-123", "role": "admin"},
        {"username": "a", "password": "short-user-pass", "role": "user"},
        {"username": "bad name", "password": "valid-pass-123", "role": "user"},
        {"username": "shortpw", "password": "1234567", "role": "user"},
    ):
        response = client.post("/api/admin/users", json=body)
        assert response.status_code == 400, (body, response.text)


@pytest.mark.parametrize(
    "username,password,role",
    [
        ("member", MEMBER_PASSWORD, "user"),
        ("qa", TESTER_PASSWORD, "test"),
    ],
)
def test_non_owner_gets_403_for_admin_and_system_settings(
    accounts_env, username, password, role
):
    client = _client()
    _login(client, username, password)
    assert client.get("/api/auth/me").json()["user"]["role"] == role

    admin_calls = [
        ("get", "/api/admin/users", None),
        ("post", "/api/admin/users", {"username": "x-user", "password": "x-user-pass-1"}),
        ("patch", "/api/admin/users/2", {"disabled": True}),
        ("post", "/api/admin/users/2/reset-password", {"password": "new-pass-123"}),
    ]
    system_calls = [
        ("get", "/api/settings", None),
        ("patch", "/api/settings", {"research_effort": "high"}),
        ("get", "/api/backup", None),
        ("post", "/api/backup", None),
        ("get", "/api/connections", None),
        ("put", "/api/connections/webhook", {"url": "https://hook.example.com/x"}),
        ("delete", "/api/connections/webhook", None),
        ("post", "/api/connections/llm/profiles", {"name": "x"}),
        ("put", "/api/connections/llm/profiles/env", {"model": "m"}),
        ("delete", "/api/connections/llm/profiles/env", None),
        ("post", "/api/connections/llm/profiles/env/test", None),
        ("post", "/api/connections/webhook/test", None),
        ("get", "/api/feishu/status", None),
        ("post", "/api/feishu/test", None),
        ("post", "/api/feishu/connect", None),
        ("get", "/api/feishu/connect/not-a-session", None),
        ("delete", "/api/feishu/connection", None),
        ("get", "/api/ifind/status", None),
        ("get", "/api/agent-kernel", None),
        ("post", "/api/agent-kernel/toggle", {"enabled": False}),
        ("post", "/api/agent-kernel/wake", None),
        ("post", "/api/securities/universe/sync", None),
        ("get", "/api/datasource/health?live=1", None),
    ]
    for method, path, body in admin_calls + system_calls:
        kwargs = {} if body is None else {"json": body}
        response = getattr(client, method)(path, **kwargs)
        assert response.status_code == 403, (
            role,
            method,
            path,
            response.status_code,
            response.text,
        )
        assert "主人" in response.json()["detail"]

    # 个人页面与个人接口仍可访问
    assert client.get("/api/dashboard").status_code == 200
    assert client.get("/api/datasource/health").status_code in (200, 503)


def test_unauthenticated_admin_live_probe_401_and_gatus_probe_public(accounts_env):
    client = _client()
    assert client.get("/api/admin/users").status_code == 401
    assert client.get("/api/settings").status_code == 401
    assert client.post("/api/securities/universe/sync").status_code == 401
    assert client.get("/api/datasource/health?live=1").status_code == 401
    probe = client.get("/api/datasource/health")
    assert probe.status_code == 503
    assert probe.json()["status"] == "unknown"


def test_owner_still_can_call_system_endpoints(accounts_env):
    client = _client()
    _login(client, "owner", OWNER_PASSWORD)
    assert client.get("/api/settings").status_code == 200
    assert client.get("/api/backup").status_code == 200
    assert client.get("/api/connections").status_code == 200
    assert client.get("/api/agent-kernel").status_code == 200
    assert client.patch("/api/settings", json={"research_effort": "high"}).status_code == 200


def test_disable_and_enable_immediately_revokes_sessions(accounts_env):
    owner = _client()
    _login(owner, "owner", OWNER_PASSWORD)
    member = _client()
    _login(member, "member", MEMBER_PASSWORD)
    assert member.get("/api/dashboard").status_code == 200

    disabled = owner.patch("/api/admin/users/2", json={"disabled": True})
    assert disabled.status_code == 200
    assert disabled.json()["disabled"] is True
    assert "password" not in disabled.text

    # 已有会话立即失效，停用后不能登录
    assert member.get("/api/dashboard").status_code == 401
    assert member.get("/api/auth/me").json()["authenticated"] is False
    with accounts_env.factory() as db:
        assert db.scalar(select(AuthSession).where(AuthSession.user_id == 2)) is None
    auth_routes.reset_login_rate_limit()
    relogin = _client().post(
        "/api/auth/login", json={"username": "member", "password": MEMBER_PASSWORD}
    )
    assert relogin.status_code == 401

    enabled = owner.patch("/api/admin/users/2", json={"disabled": False})
    assert enabled.status_code == 200
    assert enabled.json()["disabled"] is False
    # 旧 cookie 对应的会话已被删除，重新登录才可用
    assert member.get("/api/dashboard").status_code == 401
    fresh = _client()
    _login(fresh, "member", MEMBER_PASSWORD)
    assert fresh.get("/api/dashboard").status_code == 200

    # 主人账号不能被停用 / 改角色，旧 guest 不可被管理接口操作
    assert owner.patch("/api/admin/users/1", json={"disabled": True}).status_code == 400
    assert owner.patch("/api/admin/users/1", json={"role": "test"}).status_code == 400
    assert owner.patch("/api/admin/users/4", json={"disabled": False}).status_code == 404
    assert owner.post(
        "/api/admin/users/4/reset-password", json={"password": "new-pass-123"}
    ).status_code == 404
    assert owner.get("/api/dashboard").status_code == 200


def test_role_change_takes_effect_and_owner_role_is_protected(accounts_env):
    owner = _client()
    _login(owner, "owner", OWNER_PASSWORD)
    member = _client()
    _login(member, "member", MEMBER_PASSWORD)
    assert member.get("/api/admin/users").status_code == 403

    changed = owner.patch("/api/admin/users/2", json={"role": "test"})
    assert changed.status_code == 200
    assert changed.json()["role"] == "test"
    assert "password" not in changed.text

    # 同一条已登录会话下一请求立即按新角色鉴权
    assert member.get("/api/auth/me").json()["user"]["role"] == "test"
    assert member.get("/api/admin/users").status_code == 403
    assert member.get("/api/settings").status_code == 403

    assert owner.patch("/api/admin/users/2", json={"role": "owner"}).status_code == 400
    assert owner.patch("/api/admin/users/2", json={"role": "admin"}).status_code == 400
    assert owner.patch("/api/admin/users/2", json={}).status_code == 400
    assert owner.patch("/api/admin/users/999", json={"role": "user"}).status_code == 404


def test_reset_password_revokes_sessions_and_never_echoes_password(accounts_env):
    owner = _client()
    _login(owner, "owner", OWNER_PASSWORD)
    member = _client()
    _login(member, "member", MEMBER_PASSWORD)

    too_short = owner.post(
        "/api/admin/users/2/reset-password", json={"password": "short"}
    )
    assert too_short.status_code == 400

    reset = owner.post(
        "/api/admin/users/2/reset-password", json={"password": "brand-new-pass-9"}
    )
    assert reset.status_code == 200, reset.text
    assert reset.json()["ok"] is True
    assert "brand-new-pass-9" not in reset.text
    assert "password" not in json.dumps(reset.json()).replace("reset-password", "")

    # 旧会话与旧密码都立即失效，新密码可登录
    assert member.get("/api/dashboard").status_code == 401
    with accounts_env.factory() as db:
        assert db.scalar(select(AuthSession).where(AuthSession.user_id == 2)) is None
    auth_routes.reset_login_rate_limit()
    old_login = _client().post(
        "/api/auth/login", json={"username": "member", "password": MEMBER_PASSWORD}
    )
    assert old_login.status_code == 401
    new_client = _client()
    _login(new_client, "member", "brand-new-pass-9")
    assert new_client.get("/api/auth/me").json()["user"]["role"] == "user"
    with accounts_env.factory() as db:
        assert db.scalar(select(AuthSession).where(AuthSession.user_id == 2)) is not None


def test_admin_api_when_auth_disabled_acts_as_local_owner(accounts_env, monkeypatch):
    monkeypatch.setattr(auth, "auth_enabled", lambda: False)
    client = _client()
    me = client.get("/api/auth/me").json()
    assert me["user"]["role"] == "owner"
    listed = client.get("/api/admin/users")
    assert listed.status_code == 200
    assert any(item["username"] == "owner" for item in listed.json()["items"])
    created = client.post(
        "/api/admin/users",
        json={"username": "local-new", "password": "local-new-pass-1", "role": "test"},
    )
    assert created.status_code == 201
    assert created.json()["role"] == "test"
    assert client.get("/api/settings").status_code == 200


def test_cli_create_list_disable_enable_role_and_reset(accounts_env, capsys):
    assert accounts.main(
        ["create", "cli-user", "--role", "test", "--generate-password"]
    ) == 0
    created = json.loads(capsys.readouterr().out)
    assert created["ok"] is True
    assert created["user"]["role"] == "test"
    generated = created["generated_password"]
    assert len(generated) >= 16
    assert "password_hash" not in json.dumps(created)
    assert auth.authenticate_user("cli-user", generated) is not None

    assert accounts.main(["list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    cli_row = next(item for item in listed["items"] if item["username"] == "cli-user")
    assert cli_row["role"] == "test"
    assert "generated_password" not in json.dumps(listed)
    assert "password_hash" not in json.dumps(listed)
    assert all(item["username"] != "legacy-guest" for item in listed["items"])

    assert accounts.main(["set-role", "cli-user", "--role", "user"]) == 0
    role_payload = json.loads(capsys.readouterr().out)
    assert role_payload["user"]["role"] == "user"

    assert accounts.main(["disable", "cli-user"]) == 0
    assert json.loads(capsys.readouterr().out)["user"]["disabled"] is True
    assert auth.authenticate_user("cli-user", generated) is None

    assert accounts.main(["enable", "cli-user"]) == 0
    assert json.loads(capsys.readouterr().out)["user"]["disabled"] is False
    assert auth.authenticate_user("cli-user", generated) is not None

    assert accounts.main(
        ["reset-password", "cli-user", "--password", "owner-set-pass-789"]
    ) == 0
    reset_payload = json.loads(capsys.readouterr().out)
    assert reset_payload["ok"] is True
    assert "owner-set-pass-789" not in json.dumps(reset_payload)
    assert auth.authenticate_user("cli-user", generated) is None
    assert auth.authenticate_user("cli-user", "owner-set-pass-789") is not None

    # 重复建号与停用主人都拒绝
    assert accounts.main(["create", "cli-user", "--generate-password"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    assert accounts.main(["disable", "owner"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    assert accounts.main(["set-role", "owner", "--role", "test"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
