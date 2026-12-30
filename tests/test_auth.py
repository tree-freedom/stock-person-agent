"""单账号登录、会话与未登录拦截测试。"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from stock_agent import auth, auth_routes, database, web
from stock_agent.config import get_settings
from stock_agent.database import AuthSession, Security, Watchlist, ensure_schema


@pytest.fixture
def auth_env(tmp_path, monkeypatch):
    test_engine = create_engine(
        f"sqlite:///{tmp_path / 'test.db'}", connect_args={"check_same_thread": False}
    )
    ensure_schema(test_engine)
    factory = sessionmaker(bind=test_engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(auth, "auth_enabled", lambda: True)
    auth_routes.reset_login_rate_limit()
    with factory() as db:
        security = Security(
            market="A",
            code="999999",
            symbol="999999.SH",
            name="真实持仓股",
            industry="测试",
            sector_template="general",
        )
        db.add(security)
        db.flush()
        db.add(Watchlist(security_id=security.id, thesis_note="真实笔记", active=True))
        auth.upsert_user(db, "tester", "test-pass-123")
        db.commit()
    return SimpleNamespace(engine=test_engine, factory=factory)


def _client() -> TestClient:
    return TestClient(web.app, base_url="http://127.0.0.1:8766")


def test_password_hash_and_verify():
    encoded = auth.hash_password("s3cret-pass")
    assert encoded.startswith("scrypt$")
    assert auth.verify_password("s3cret-pass", encoded) is True
    assert auth.verify_password("wrong", encoded) is False
    assert auth.verify_password("s3cret-pass", "broken") is False


def test_unauthenticated_api_401_but_healthz_public(auth_env):
    client = _client()
    assert client.get("/api/dashboard").status_code == 401
    assert client.get("/api/dashboard").json()["detail"] == "请先登录"
    assert client.get("/api/auth/me").json() == {
        "authenticated": False,
        "auth_enabled": True,
        "user": None,
    }
    assert client.get("/healthz").status_code == 200
    # SPA 外壳与静态资源放行（由前端根据 /api/auth/me 渲染登录页）
    assert client.get("/").status_code in (200, 503)


def test_unauthenticated_datasource_health_is_public_for_gatus(auth_env):
    """Gatus 探针不带 cookie：这个接口不能被鉴权挡成 401，否则每 5 分钟误报一次。"""
    client = _client()
    response = client.get("/api/datasource/health")
    assert response.status_code == 503  # 测试库没有体检记录，按不健康回 503，但已进到业务逻辑
    assert response.json()["status"] == "unknown"


def test_resolve_session_raises_auth_unavailable_on_db_error(monkeypatch):
    class BrokenFactory:
        def __call__(self, *args, **kwargs):
            raise OperationalError("SELECT 1", {}, Exception("database is locked"))

    monkeypatch.setattr(database, "real_session_factory", lambda: BrokenFactory())
    with pytest.raises(auth.AuthUnavailable):
        auth.resolve_session("some-token")


def test_middleware_returns_503_when_session_lookup_unavailable(auth_env, monkeypatch):
    def boom(_token):
        raise auth.AuthUnavailable("会话库暂时不可用")

    monkeypatch.setattr(auth, "resolve_session", boom)
    client = _client()
    response = client.get("/api/dashboard", headers={"Cookie": f"{auth.COOKIE_NAME}=stub"})
    assert response.status_code == 503
    assert response.json()["detail"] == "服务繁忙，请稍后重试"


def test_login_reads_db_and_logout(auth_env):
    client = _client()
    bad = client.post("/api/auth/login", json={"username": "tester", "password": "wrong"})
    assert bad.status_code == 401
    response = client.post(
        "/api/auth/login", json={"username": "tester", "password": "test-pass-123"}
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["authenticated"] is True
    assert payload["auth_enabled"] is True
    assert payload["user"]["username"] == "tester"
    assert "guest" not in payload
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie

    dash = client.get("/api/dashboard")
    assert dash.status_code == 200
    assert [row["security"]["name"] for row in dash.json()["watchlist"]] == ["真实持仓股"]

    me = client.get("/api/auth/me").json()
    assert me["user"]["username"] == "tester"

    out = client.post("/api/auth/logout")
    assert out.status_code == 200
    assert client.get("/api/auth/me").json()["authenticated"] is False
    assert client.get("/api/dashboard").status_code == 401
    with auth_env.factory() as db:
        assert db.scalar(select(AuthSession)) is None


def test_guest_endpoint_is_gone(auth_env):
    """旧的访客登录接口已移除。"""
    client = _client()
    login = client.post(
        "/api/auth/login", json={"username": "tester", "password": "test-pass-123"}
    )
    assert login.status_code == 200
    assert client.post("/api/auth/guest").status_code in (404, 405)


def test_auth_disabled_returns_local_user(auth_env, monkeypatch):
    monkeypatch.setattr(auth, "auth_enabled", lambda: False)
    client = _client()
    me = client.get("/api/auth/me").json()
    assert me == {
        "authenticated": True,
        "auth_enabled": False,
        "user": {"id": 0, "username": "local", "display_name": "本地", "role": "owner"},
    }
    assert client.get("/api/dashboard").status_code == 200
    login = client.post("/api/auth/login", json={"username": "x", "password": "y"})
    assert login.status_code == 400


def test_production_cookie_path_and_secure_flag():
    settings = replace(
        get_settings(),
        app_base_url="https://example.com/stock-agent",
    )
    assert auth.cookie_path(settings) == "/stock-agent"
    assert auth._cookie_secure(settings) is True
    from starlette.responses import JSONResponse

    response = JSONResponse({"ok": True})
    auth.set_session_cookie(response, "token", settings, days=7)
    header = response.headers["set-cookie"].lower()
    assert "path=/stock-agent" in header
    assert "secure" in header
    assert "httponly" in header


def test_login_is_rate_limited_after_repeated_failures(auth_env):
    """同一来源连续输错密码后暂时锁定，返回 429 + Retry-After；重置后恢复。"""
    client = _client()
    for _ in range(auth_routes.LOGIN_MAX_FAILURES):
        bad = client.post("/api/auth/login", json={"username": "tester", "password": "wrong"})
        assert bad.status_code == 401
    blocked = client.post(
        "/api/auth/login", json={"username": "tester", "password": "test-pass-123"}
    )
    assert blocked.status_code == 429
    assert "频繁" in blocked.json()["detail"]
    assert int(blocked.headers["retry-after"]) > 0
    auth_routes.reset_login_rate_limit()
    ok = client.post(
        "/api/auth/login", json={"username": "tester", "password": "test-pass-123"}
    )
    assert ok.status_code == 200


def test_bootstrap_user_creates_account(auth_env):
    """启动时按配置的账号密码创建或更新登录账号。"""
    settings = replace(
        get_settings(),
        auth_enabled=True,
        auth_username="new-user",
        auth_password="new-pass-123",
    )
    auth.bootstrap_user(settings)
    ctx = auth.authenticate_user("new-user", "new-pass-123")
    assert ctx is not None
    assert ctx.username == "new-user"
    assert auth.authenticate_user("new-user", "wrong") is None
