"""应用内账号、访客只读与示例库隔离测试。"""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from stock_agent import assistant, auth, database, demo_seed, web
from stock_agent.config import get_settings
from stock_agent.database import (
    AuthGuestUsage,
    AuthSession,
    AuthUser,
    Security,
    SessionLocal,
    Watchlist,
    ensure_schema,
)


def _sse_events(body: str) -> list[dict]:
    events = []
    for block in body.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))
    return events


@pytest.fixture
def auth_env(tmp_path, monkeypatch):
    real_engine = create_engine(
        f"sqlite:///{tmp_path / 'real.db'}", connect_args={"check_same_thread": False}
    )
    demo_engine = create_engine(
        f"sqlite:///{tmp_path / 'demo.db'}", connect_args={"check_same_thread": False}
    )
    ensure_schema(real_engine)
    ensure_schema(demo_engine)
    assert demo_seed.seed_demo(demo_engine) is True
    assert demo_seed.seed_demo(demo_engine) is False
    real_factory = sessionmaker(bind=real_engine, autoflush=False, expire_on_commit=False)
    demo_factory = sessionmaker(bind=demo_engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(database, "_real_session_factory", real_factory)
    monkeypatch.setattr(database, "_demo_factory", demo_factory)
    monkeypatch.setattr(auth, "auth_enabled", lambda: True)
    with real_factory() as db:
        real_security = Security(
            market="A",
            code="999999",
            symbol="999999.SH",
            name="真实持仓股",
            industry="测试",
            sector_template="general",
        )
        db.add(real_security)
        db.flush()
        db.add(Watchlist(security_id=real_security.id, thesis_note="真实笔记", active=True))
        auth.upsert_owner(db, "owner", "test-pass-123", "站长")
        db.commit()
    return SimpleNamespace(
        real_engine=real_engine,
        demo_engine=demo_engine,
        real_factory=real_factory,
        demo_factory=demo_factory,
    )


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
        "guest": None,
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


def test_sqlite_engine_enables_wal_and_busy_timeout(tmp_path):
    engine = database._create_engine(f"sqlite:///{tmp_path / 'wal.db'}")
    try:
        with engine.connect() as conn:
            assert conn.execute(text("PRAGMA journal_mode")).scalar() == "wal"
            assert int(conn.execute(text("PRAGMA busy_timeout")).scalar() or 0) >= 30000
    finally:
        engine.dispose()


def test_resolve_session_raises_auth_unavailable_on_db_error(monkeypatch):
    class BrokenFactory:
        def __call__(self, *args, **kwargs):
            raise OperationalError("SELECT 1", {}, Exception("database is locked"))

    monkeypatch.setattr(auth, "real_session_factory", lambda: BrokenFactory())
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


def test_owner_login_reads_real_db_and_logout(auth_env):
    client = _client()
    bad = client.post("/api/auth/login", json={"username": "owner", "password": "wrong"})
    assert bad.status_code == 401
    response = client.post(
        "/api/auth/login", json={"username": "owner", "password": "test-pass-123"}
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["authenticated"] is True
    assert payload["user"]["role"] == "owner"
    assert payload["guest"] is None
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie

    dash = client.get("/api/dashboard")
    assert dash.status_code == 200
    assert [row["security"]["name"] for row in dash.json()["watchlist"]] == ["真实持仓股"]

    me = client.get("/api/auth/me").json()
    assert me["user"]["role"] == "owner"

    out = client.post("/api/auth/logout")
    assert out.status_code == 200
    assert client.get("/api/auth/me").json()["authenticated"] is False
    assert client.get("/api/dashboard").status_code == 401
    with auth_env.real_factory() as db:
        assert db.scalar(select(AuthSession)) is None


def test_guest_entry_switches_to_demo_db_and_blocks_writes(auth_env, monkeypatch):
    # 模块级 web.settings 来自 get_settings()，会读本机 .env；固定为无 key / 无飞书 / 无调度。
    monkeypatch.setattr(
        web,
        "settings",
        replace(
            web.settings,
            ark_api_key="",
            feishu_webhook_url="",
            feishu_signing_secret="",
            enable_scheduler=False,
        ),
    )
    client = _client()
    entry = client.get("/guest", follow_redirects=False)
    assert entry.status_code == 302
    assert entry.headers["location"] == "/"
    assert "sa_session=" in entry.headers["set-cookie"]
    assert "sa_guest=" in entry.headers["set-cookie"]

    me = client.get("/api/auth/me").json()
    assert me["user"]["role"] == "guest"
    assert me["guest"] == {"daily_limit": 3, "used": 0, "remaining": 3}

    dash = client.get("/api/dashboard")
    assert dash.status_code == 200
    names = [row["security"]["name"] for row in dash.json()["watchlist"]]
    assert "真实持仓股" not in names
    assert set(names) == {"贵州茅台", "美的集团", "腾讯控股"}
    assert dash.json()["status"] == {
        "ark_configured": False,
        "feishu_configured": False,
        "scheduler_enabled": False,
    }

    notices = client.get("/api/notices")
    assert notices.status_code == 200
    notices_body = notices.json()
    assert {"items", "total", "important_total", "security_count", "securities"} <= set(
        notices_body
    )
    assert all(row["kind"] == "notice" for row in notices_body["items"])

    health = client.get("/api/health")
    assert health.status_code == 200
    assert set(health.json()) == {"status", "ark_configured"}

    for path in (
        "/api/settings",
        "/api/feishu/status",
        "/api/ifind/status",
        "/api/backup",
        "/api/datasource/health",
        "/api/screener/metrics",
        "/api/agent-activity",
        "/api/agent-kernel",
        "/api/assistant/permissions",
    ):
        assert client.get(path).status_code == 403, path

    assert client.post("/api/watchlist", json={"security_id": 1}).status_code == 403
    assert client.patch("/api/alerts/1", json={"handled": True}).status_code == 403
    assert client.patch("/api/trigger-events/1", json={"handled": True}).status_code == 403
    assert client.delete("/api/watchlist/1").status_code == 403
    assert client.patch("/api/settings", json={"research_model": "x"}).status_code == 403
    assert client.get("/api/preferences/document").status_code == 200
    assert client.get("/api/preferences/document/revisions").status_code == 200
    assert client.get("/api/plans").status_code == 200
    assert dash.json()["plans"] == []
    assert dash.json()["blockers"] == []
    assert dash.json()["today_items"] == []
    assert client.put("/api/preferences/document", json={"content": "x"}).status_code == 403
    assert client.post("/api/preferences/document/refresh").status_code == 403
    assert client.post("/api/preferences/document/revisions/1/restore").status_code == 403
    assert client.post("/api/sentinel/scan?market=A").status_code == 403
    assert client.post("/api/agent-activity/1/feedback", json={"verdict": "fit"}).status_code == 403
    assert client.post("/api/agent-kernel/toggle", json={"enabled": False}).status_code == 403
    assert client.post("/api/agent-kernel/wake").status_code == 403
    assert client.post("/api/plans/refresh").status_code == 403
    assert client.post("/api/today/refresh").status_code == 403
    assert client.patch("/api/blockers/1", json={"status": "done"}).status_code == 403
    assert client.patch("/api/today/items/1", json={"status": "handled"}).status_code == 403
    assert (
        client.post(
            "/api/todo/feedback", json={"target_type": "alert", "target_id": 1}
        ).status_code
        == 403
    )
    assert client.post("/api/todo/feedback/1/undo").status_code == 403
    assert client.post("/api/assistant/messages/1/candidate", json={"text": "x"}).status_code == 403
    assert client.post("/api/assistant/messages/1/memory", json={"text": "x"}).status_code == 403
    assert (
        client.post(
            "/api/assistant/permissions", json={"permission": "auto_archive_security"}
        ).status_code
        == 403
    )
    assert client.delete("/api/assistant/permissions/auto_archive_security").status_code == 403

    # 语义上只读的 POST：打开个股页（只写示例库）允许
    opened = client.post("/api/securities/open", json={"market": "A", "code": "000333"})
    assert opened.status_code == 200
    assert opened.json()["name"] == "美的集团"

    # 已登录访客的对话列表初始为空（与真实库隔离）
    convs = client.get("/api/assistant/conversations")
    assert convs.status_code == 200
    assert convs.json() == {"items": []}


def test_guest_direct_session_local_is_scoped_to_demo(auth_env):
    """请求里的直接 SessionLocal() 也必须落示例库，不能因线程池切回真实库。"""
    client = _client()
    assert client.get("/guest", follow_redirects=False).status_code == 302
    mini = FastAPI()
    mini.add_middleware(auth.AuthMiddleware)

    @mini.get("/api/_scope_probe")
    def probe():
        with SessionLocal() as session:
            names = [row.name for row in session.scalars(select(Security)).all()]
        return {"names": names}

    probe_client = TestClient(mini, base_url="http://127.0.0.1:8766")
    probe_client.cookies.update(client.cookies)
    response = probe_client.get("/api/_scope_probe")
    assert response.status_code == 200
    assert "贵州茅台" in response.json()["names"]
    assert "真实持仓股" not in response.json()["names"]


def test_guest_logout_keeps_same_identity_and_daily_quota(auth_env):
    first = _client()
    assert first.get("/guest", follow_redirects=False).status_code == 302
    before = first.get("/api/auth/me").json()
    guest_id = before["user"]["id"]
    guest_name = before["user"]["username"]
    assert before["guest"] == {"daily_limit": 3, "used": 0, "remaining": 3}

    for _ in range(3):
        ok, _reason = auth.consume_guest_assistant(guest_id, get_settings())
        assert ok is True

    # 退出访客只清会话；同浏览器再进访客必须还是同一个访客号，当日额度不清零
    assert first.post("/api/auth/logout").status_code == 200
    assert first.get("/api/auth/me").json()["authenticated"] is False
    relogin = first.post("/api/auth/guest")
    assert relogin.status_code == 200
    after = first.get("/api/auth/me").json()
    assert after["user"]["id"] == guest_id
    assert after["user"]["username"] == guest_name
    assert after["guest"] == {"daily_limit": 3, "used": 3, "remaining": 0}

    # 换一条入口（/guest 直达）再退出重进：仍是同一个访客
    assert first.post("/api/auth/logout").status_code == 200
    assert first.get("/guest", follow_redirects=False).status_code == 302
    assert first.get("/api/auth/me").json()["user"]["id"] == guest_id
    assert first.get("/api/auth/me").json()["guest"]["remaining"] == 0
    with auth_env.real_factory() as db:
        assert len(db.scalars(select(AuthUser).where(AuthUser.role == "guest")).all()) == 1

    # 另一个浏览器（新 cookie jar）仍然是全新访客，有完整 3 次额度
    other = _client()
    assert other.post("/api/auth/guest").status_code == 200
    other_me = other.get("/api/auth/me").json()
    assert other_me["user"]["username"] != guest_name
    assert other_me["guest"] == {"daily_limit": 3, "used": 0, "remaining": 3}


def test_guest_assistant_quota_and_cross_guest_isolation(auth_env, monkeypatch):
    class FakeArkClient:
        calls: list[dict] = []

        def __init__(self, settings, event_sink=None, on_token=None, model=None, effort=""):
            self.model = model

        def chat_stream(self, system, messages, max_tokens=2400):
            FakeArkClient.calls.append({"messages": messages})
            yield "示例回答："
            yield "这是访客演示。"

    monkeypatch.setattr(assistant, "ArkResearchClient", FakeArkClient)
    monkeypatch.setattr(
        web, "settings", replace(web.settings, ark_api_key="test-key")
    )

    guest_a = _client()
    assert guest_a.get("/guest", follow_redirects=False).status_code == 302
    assert guest_a.post("/api/assistant/chat", json={"message": "  "}).status_code == 400
    assert guest_a.get("/api/auth/me").json()["guest"]["remaining"] == 3

    conversation_id = None
    for index in range(3):
        payload = {"message": f"示例问题 {index + 1}"}
        if conversation_id is not None:
            payload["conversation_id"] = conversation_id
        response = guest_a.post("/api/assistant/chat", json=payload)
        assert response.status_code == 200, response.text
        events = _sse_events(response.text)
        start = next(event for event in events if event["type"] == "start")
        done = next(event for event in events if event["type"] == "done")
        assert done["message_id"]
        if conversation_id is None:
            conversation_id = start["conversation_id"]
        assert start["conversation_id"] == conversation_id
        assert guest_a.get("/api/auth/me").json()["guest"]["remaining"] == 2 - index

    fourth = guest_a.post("/api/assistant/chat", json={"message": "第四次"})
    assert fourth.status_code == 429
    assert "每天 3 次" in fourth.json()["detail"]

    # 对话归属：A 的对话只在 A 的列表里
    items_a = guest_a.get("/api/assistant/conversations").json()["items"]
    assert len(items_a) == 1
    assert guest_a.get(f"/api/assistant/conversations/{conversation_id}").status_code == 200
    with auth_env.real_factory() as db:
        assert len(db.scalars(select(AuthUser).where(AuthUser.role == "guest")).all()) == 1

    # 新访客 B 看不到 A 的对话，也不能拿 A 的 conversation_id 续聊
    guest_b = _client()
    assert guest_b.get("/guest", follow_redirects=False).status_code == 302
    with auth_env.demo_factory() as db:
        # 示例库里的对话写着 A 的 user_id，B 过滤不到
        from stock_agent.database import AssistantConversation

        row = db.scalar(select(AssistantConversation))
        assert row is not None and row.user_id is not None
    assert guest_b.get("/api/assistant/conversations").json()["items"] == []
    assert guest_b.get(f"/api/assistant/conversations/{conversation_id}").status_code == 404
    blocked = guest_b.post(
        "/api/assistant/chat",
        json={"message": "续聊试试", "conversation_id": conversation_id},
    )
    assert blocked.status_code == 404
    assert guest_b.get("/api/auth/me").json()["guest"]["remaining"] == 3
    assert guest_b.post("/api/assistant/chat", json={"message": "B 自己的问题"}).status_code == 200

    # 配额记在真实库，按访客分开
    with auth_env.real_factory() as db:
        usage = db.scalars(select(AuthGuestUsage)).all()
        assert sum(row.count for row in usage) == 4
        assert len(usage) == 2


def test_owner_and_guest_conversations_do_not_mix(auth_env, monkeypatch):
    class FakeArkClient:
        def __init__(self, settings, event_sink=None, on_token=None, model=None, effort=""):
            pass

        def chat_stream(self, system, messages, max_tokens=2400):
            yield "回答"

    monkeypatch.setattr(assistant, "ArkResearchClient", FakeArkClient)
    monkeypatch.setattr(web, "settings", replace(web.settings, ark_api_key="test-key"))

    owner = _client()
    assert owner.post(
        "/api/auth/login", json={"username": "owner", "password": "test-pass-123"}
    ).status_code == 200
    response = owner.post("/api/assistant/chat", json={"message": "站长的真实问题"})
    assert response.status_code == 200
    owner_conv_id = _sse_events(response.text)[0]["conversation_id"]
    assert len(owner.get("/api/assistant/conversations").json()["items"]) == 1

    guest = _client()
    assert guest.get("/guest", follow_redirects=False).status_code == 302
    assert guest.get("/api/assistant/conversations").json()["items"] == []
    assert guest.get(f"/api/assistant/conversations/{owner_conv_id}").status_code == 404
    assert owner.get("/api/auth/me").json()["user"]["role"] == "owner"


def test_global_guest_cap_blocks_new_guests(auth_env, monkeypatch):
    class FakeArkClient:
        def __init__(self, settings, event_sink=None, on_token=None, model=None, effort=""):
            pass

        def chat_stream(self, system, messages, max_tokens=2400):
            yield "回答"

    monkeypatch.setattr(assistant, "ArkResearchClient", FakeArkClient)
    monkeypatch.setattr(
        web,
        "settings",
        replace(
            web.settings,
            ark_api_key="test-key",
            guest_assistant_daily_limit=3,
            guest_assistant_global_daily_limit=1,
        ),
    )
    first = _client()
    assert first.get("/guest", follow_redirects=False).status_code == 302
    assert first.post("/api/assistant/chat", json={"message": "第一次"}).status_code == 200
    second = _client()
    assert second.get("/guest", follow_redirects=False).status_code == 302
    blocked = second.post("/api/assistant/chat", json={"message": "第二次"})
    assert blocked.status_code == 429
    assert "今天访客体验" in blocked.json()["detail"]
    assert second.get("/api/auth/me").json()["guest"]["remaining"] == 3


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


def test_auth_disabled_returns_local_owner(auth_env, monkeypatch):
    monkeypatch.setattr(auth, "auth_enabled", lambda: False)
    client = _client()
    me = client.get("/api/auth/me").json()
    assert me["authenticated"] is True
    assert me["auth_enabled"] is False
    assert me["user"]["role"] == "owner"
    assert client.get("/api/dashboard").status_code == 200
    assert client.get("/guest", follow_redirects=False).headers["location"] == "/"



def test_guest_regenerate_uses_quota_and_guards_owner_and_limits(auth_env, monkeypatch):
    class FakeArkClient:
        pieces = ["示例回答一。"]
        calls: list[dict] = []

        def __init__(self, settings, event_sink=None, on_token=None, model=None, effort=""):
            self.model = model

        def chat_stream(self, system, messages, max_tokens=2400):
            FakeArkClient.calls.append({"messages": messages})
            yield from FakeArkClient.pieces

    monkeypatch.setattr(assistant, "ArkResearchClient", FakeArkClient)
    monkeypatch.setattr(web, "settings", replace(web.settings, ark_api_key="test-key"))

    guest_a = _client()
    assert guest_a.get("/guest", follow_redirects=False).status_code == 302
    response = guest_a.post("/api/assistant/chat", json={"message": "第一问"})
    assert response.status_code == 200
    events = _sse_events(response.text)
    done = next(event for event in events if event["type"] == "done")
    conversation_id = events[0]["conversation_id"]
    message_id = done["message_id"]
    assert message_id is not None
    assert guest_a.get("/api/auth/me").json()["guest"]["remaining"] == 2

    # 访客不能改名（PATCH 被只读拦截）
    assert (
        guest_a.patch(
            f"/api/assistant/conversations/{conversation_id}", json={"title": "改名"}
        ).status_code
        == 403
    )
    assert guest_a.get("/api/auth/me").json()["guest"]["remaining"] == 2

    # 另一个访客不能重答 A 的对话，也不能白扣 B 的额度
    guest_b = _client()
    assert guest_b.get("/guest", follow_redirects=False).status_code == 302
    foreign = guest_b.post(f"/api/assistant/messages/{message_id}/regenerate")
    assert foreign.status_code == 404
    assert guest_b.get("/api/auth/me").json()["guest"]["remaining"] == 3

    # 非法目标（用户消息）不扣额度
    detail = guest_a.get(f"/api/assistant/conversations/{conversation_id}").json()
    user_message_id = detail["messages"][0]["id"]
    assert (
        guest_a.post(f"/api/assistant/messages/{user_message_id}/regenerate").status_code
        == 400
    )
    assert guest_a.get("/api/auth/me").json()["guest"]["remaining"] == 2

    # 重答最后一条：扣一次额度、覆盖原消息、会话标题与消息数不变
    FakeArkClient.pieces = ["重答第一部分，", "重答第二部分。"]
    regenerated = guest_a.post(f"/api/assistant/messages/{message_id}/regenerate")
    assert regenerated.status_code == 200
    regen_events = _sse_events(regenerated.text)
    assert regen_events[-1]["message_id"] == message_id
    assert guest_a.get("/api/auth/me").json()["guest"]["remaining"] == 1
    detail = guest_a.get(f"/api/assistant/conversations/{conversation_id}").json()
    assert detail["title"] == "第一问"
    assert [message["role"] for message in detail["messages"]] == ["user", "assistant"]
    assert detail["messages"][-1]["id"] == message_id
    assert detail["messages"][-1]["content"] == "重答第一部分，重答第二部分。"

    # 再问一次把额度用完；之后重答返回 429 且旧回答不变
    FakeArkClient.pieces = ["第二轮回答。"]
    second = guest_a.post(
        "/api/assistant/chat",
        json={"message": "第二问", "conversation_id": conversation_id},
    )
    assert second.status_code == 200
    second_done = next(
        event for event in _sse_events(second.text) if event["type"] == "done"
    )
    assert guest_a.get("/api/auth/me").json()["guest"]["remaining"] == 0
    exhausted = guest_a.post(
        f"/api/assistant/messages/{second_done['message_id']}/regenerate"
    )
    assert exhausted.status_code == 429
    assert "每天 3 次" in exhausted.json()["detail"]
    detail = guest_a.get(f"/api/assistant/conversations/{conversation_id}").json()
    assert detail["messages"][-1]["content"] == "第二轮回答。"
    assert guest_a.get("/api/auth/me").json()["guest"]["remaining"] == 0

    with auth_env.real_factory() as db:
        usage = db.scalars(select(AuthGuestUsage)).all()
        assert sum(row.count for row in usage) == 3
        assert len(usage) == 1
