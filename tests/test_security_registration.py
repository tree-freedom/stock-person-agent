"""标的补登记（批 3）：助手提议 → 主人批准，写库留痕、可撤销、账号边界。

覆盖：
- 新表 security_registration_requests 由 create_all 自动建，不改旧表；
- 助手 propose_security_registration 只插 pending 记录并返回确认卡，不写标的表；
  非主人账号调用被拒绝且不生成可批准记录；没有批准工具、没有长期权限；
- 批准 / 拒绝 / 列表 / 撤销接口全部仅主人（非主人 403，未登录 401）；
- 批准后 securities / security_universe 两表都是 REIT、记录 approved 带人和时间；
  重复批准不重复写；过期或已拒绝的记录不能再批；
- 撤销只对手工补登记的标的有效：池子行停用；有引用的 securities 行保留且不再算 REIT；
  无引用才删；记录 revoked 带撤销人和时间；
- 旧接口 POST /api/reit-valuations/securities 不再能直接登记。
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import sessionmaker

from stock_agent import assistant_tools, auth, auth_routes, database, security_profile, web
from stock_agent.database import (
    AuthUser,
    Document,
    Security,
    SecurityRegistrationRequest,
    SecurityUniverse,
    Watchlist,
    ensure_schema,
    personal_table_names,
    utcnow,
)
from stock_agent.prompts import assistant_system_prompt

OWNER_PASSWORD = "owner-pass-123"
MEMBER_PASSWORD = "member-pass-123"
TESTER_PASSWORD = "tester-pass-123"
BASE_URL = "http://127.0.0.1:8766"


@pytest.fixture
def accounts_env(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'registration.db'}",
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
    security_profile.clear_cache()
    yield SimpleNamespace(engine=engine, factory=factory)
    security_profile.clear_cache()
    engine.dispose()


def _client() -> TestClient:
    return TestClient(web.app, base_url=BASE_URL)


def _login(client: TestClient, username: str, password: str) -> None:
    response = client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text


def _owner_client() -> TestClient:
    client = _client()
    _login(client, "owner", OWNER_PASSWORD)
    return client


def _propose(
    client: TestClient,
    code: str = "508999",
    name: str = "测试公募REIT",
    reason: str = "按募集说明书补登记",
) -> dict:
    response = client.post(
        "/api/securities/registration-requests",
        json={"code": code, "name": name, "reason": reason},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _approve(client: TestClient, request_id: int) -> dict:
    response = client.post(f"/api/securities/registration-requests/{request_id}/approve")
    assert response.status_code == 200, response.text
    return response.json()


def _no_symbol_rows(factory, code: str) -> bool:
    with factory() as db:
        security = db.scalar(select(Security).where(Security.code == code))
        universe = db.scalar(select(SecurityUniverse).where(SecurityUniverse.code == code))
        return security is None and universe is None


def _pending_count(factory) -> int:
    with factory() as db:
        return len(db.scalars(select(SecurityRegistrationRequest)).all())


# ---------------------------------------------------------------- 建表


def test_registration_table_created_without_old_table_changes(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'fresh.db'}",
        connect_args={"check_same_thread": False},
    )
    ensure_schema(engine)
    inspector = inspect(engine)
    names = set(inspector.get_table_names())
    assert "security_registration_requests" in names
    columns = {item["name"] for item in inspector.get_columns("security_registration_requests")}
    assert {
        "code",
        "name",
        "proposed_industry",
        "requester",
        "conversation_id",
        "message_id",
        "reason",
        "status",
        "created_at",
        "expires_at",
        "decided_by",
        "decided_at",
        "security_id",
        "revoked_by",
        "revoked_at",
    } <= columns
    # 表是全局记录（只主人可操作），不混进按账号隔离的个人表
    assert "security_registration_requests" not in personal_table_names()
    engine.dispose()


# ---------------------------------------------------------------- 助手提议工具


def test_propose_tool_only_creates_pending_record_and_card(accounts_env):
    with accounts_env.factory() as db:
        database.bind_user_scope(db, 1)
        result = assistant_tools.call(
            db,
            "propose_security_registration",
            {"code": "508999", "name": "测试公募REIT", "reason": "按招募说明书"},
            context={"conversation_id": 7, "message_id": 9},
        )
        assert result["ok"] is True
        proposal = result["proposal"]
        assert proposal["action"] == "register_security"
        assert proposal["code"] == "508999"
        assert proposal["symbol"] == "508999.SH"
        assert proposal["market"] == "A"
        assert proposal["proposed_industry"] == "REIT"
        assert proposal["name"] == "测试公募REIT"
        assert proposal["reason"] == "按招募说明书"
        assert result["message"].find("确认补登记") >= 0
        assert "不要对用户说已经登记" in result["message"]

    assert _no_symbol_rows(accounts_env.factory, "508999")
    with accounts_env.factory() as db:
        row = db.scalar(select(SecurityRegistrationRequest))
        assert row is not None
        assert row.status == "pending"
        assert row.requester == "owner"
        assert row.requester_user_id == 1
        assert row.conversation_id == 7
        assert row.message_id == 9
        assert row.expires_at - row.created_at == timedelta(hours=24)

    # 重复提议同代码复用原记录，不生成第二张待批准记录
    with accounts_env.factory() as db:
        database.bind_user_scope(db, 1)
        again = assistant_tools.call(
            db,
            "propose_security_registration",
            {"code": "508999", "name": "测试公募REIT"},
        )
        assert again["ok"] is True
        assert again["proposal"]["request_id"] == proposal["request_id"]
    with accounts_env.factory() as db:
        assert len(db.scalars(select(SecurityRegistrationRequest)).all()) == 1
        assert db.scalar(select(SecurityRegistrationRequest)).status == "pending"

    # 代码格式不对、已在标的池里都直接拒绝，不写记录
    with accounts_env.factory() as db:
        database.bind_user_scope(db, 1)
        bad = assistant_tools.call(
            db, "propose_security_registration", {"code": "12345", "name": "短代码"}
        )
        assert "error" in bad
        db.add(
            SecurityUniverse(
                market="A",
                code="508001",
                symbol="508001.SH",
                name="已有REIT",
                industry="REIT",
                pinyin="YY",
                is_active=True,
            )
        )
        db.commit()
        existing = assistant_tools.call(
            db, "propose_security_registration", {"code": "508001", "name": "重复提议"}
        )
        assert "error" in existing and "已在标的池里或已登记" in existing["error"]
    with accounts_env.factory() as db:
        assert len(db.scalars(select(SecurityRegistrationRequest)).all()) == 1


def test_propose_tool_without_name_uses_code_as_temp_name(accounts_env):
    """用户只说「把 508989 补登记成 REIT」没给名称时也能生成确认卡，不卡在追问。"""
    with accounts_env.factory() as db:
        database.bind_user_scope(db, 1)
        result = assistant_tools.call(
            db,
            "propose_security_registration",
            {"code": "508989"},
            context={"conversation_id": 11, "message_id": 12},
        )
        assert result["ok"] is True
        assert result["proposal"]["name"] == "508989"
        assert result["proposal"]["code"] == "508989"
        assert result["proposal"]["request_id"]
    assert _no_symbol_rows(accounts_env.factory, "508989")
    with accounts_env.factory() as db:
        row = db.scalar(
            select(SecurityRegistrationRequest).where(
                SecurityRegistrationRequest.code == "508989"
            )
        )
        assert row is not None and row.status == "pending"
        assert row.name == "508989"


def test_non_owner_assistant_cannot_propose(accounts_env):
    with accounts_env.factory() as db:
        database.bind_user_scope(db, 2)
        result = assistant_tools.call(
            db,
            "propose_security_registration",
            {"code": "508999", "name": "非主人想补登记"},
        )
        assert result.get("forbidden") is True
        assert "只有主人" in result["error"]
    with accounts_env.factory() as db:
        assert db.scalars(select(SecurityRegistrationRequest)).all() == []
    assert _no_symbol_rows(accounts_env.factory, "508999")


def test_assistant_has_propose_but_no_approval_tool_or_new_permission():
    names = {spec["function"]["name"] for spec in assistant_tools.TOOL_SPECS}
    assert "propose_security_registration" in names
    assert not any(
        word in name.lower()
        for name in names | set(assistant_tools._HANDLERS)
        for word in ("approve", "register_reit", "register_security", "revoke_registration")
    )
    from stock_agent import assistant_permissions

    assert all("register" not in key for key in assistant_permissions.PERMISSIONS)


def test_prompt_says_propose_wait_for_card_and_never_claim_registered():
    prompt = assistant_system_prompt("2026-12-31")
    assert "propose_security_registration" in prompt
    assert "确认补登记" in prompt
    assert "绝不能声称已经登记" in prompt
    assert "不需要\n     申请长期权限" in prompt or "不需要" in prompt


# ---------------------------------------------------------------- 接口权限边界


def test_all_registration_endpoints_require_login_and_owner(accounts_env):
    anonymous = _client()
    assert anonymous.get("/api/securities/registration-requests").status_code == 401
    assert (
        anonymous.post(
            "/api/securities/registration-requests",
            json={"code": "508999", "name": "未登录"},
        ).status_code
        == 401
    )
    for suffix in ("approve", "reject", "revoke"):
        assert (
            anonymous.post(
                f"/api/securities/registration-requests/1/{suffix}"
            ).status_code
            == 401
        )

    owner = _owner_client()
    created = _propose(owner, code="508999", name="待批准REIT")
    request_id = created["id"]

    for username, password in (("member", MEMBER_PASSWORD), ("qa", TESTER_PASSWORD)):
        client = _client()
        _login(client, username, password)
        calls = [
            client.get("/api/securities/registration-requests"),
            client.post(
                "/api/securities/registration-requests",
                json={"code": "508998", "name": "非主人提议"},
            ),
            client.post(f"/api/securities/registration-requests/{request_id}/approve"),
            client.post(f"/api/securities/registration-requests/{request_id}/reject"),
            client.post(f"/api/securities/registration-requests/{request_id}/revoke"),
        ]
        for response in calls:
            assert response.status_code == 403, (username, response.status_code, response.text)
            assert response.json()["detail"] == "仅主人可以执行此操作"

    assert _no_symbol_rows(accounts_env.factory, "508999")
    assert _no_symbol_rows(accounts_env.factory, "508998")
    with accounts_env.factory() as db:
        rows = db.scalars(select(SecurityRegistrationRequest)).all()
        assert len(rows) == 1 and rows[0].status == "pending"


# ---------------------------------------------------------------- 批准


def test_owner_approve_writes_both_tables_and_repeat_is_idempotent(accounts_env):
    owner = _owner_client()
    created = _propose(owner, code="508999", name="测试公募REIT")
    request_id = created["id"]
    assert created["status"] == "pending"
    assert _no_symbol_rows(accounts_env.factory, "508999")

    first = _approve(owner, request_id)
    assert first["ok"] is True
    record = first["record"]
    security = first["security"]
    assert record["status"] == "approved"
    assert record["decided_by"] == "owner"
    assert record["decided_at"]
    assert record["security_id"] == security["id"]
    assert security["code"] == "508999"
    assert security["symbol"] == "508999.SH"
    assert security["industry"] == "REIT"

    with accounts_env.factory() as db:
        sec = db.scalar(select(Security).where(Security.code == "508999"))
        uni = db.scalar(select(SecurityUniverse).where(SecurityUniverse.code == "508999"))
        assert sec is not None and sec.industry == "REIT"
        assert uni is not None and uni.industry == "REIT" and uni.is_active is True
        assert uni.pinyin == ""

    # 重复批准：返回同一标的，不重复写
    second = _approve(owner, request_id)
    assert second["security"]["id"] == security["id"]
    assert second["record"]["decided_at"] == record["decided_at"]
    with accounts_env.factory() as db:
        assert len(db.scalars(select(Security).where(Security.code == "508999")).all()) == 1
        assert (
            len(
                db.scalars(
                    select(SecurityUniverse).where(SecurityUniverse.code == "508999")
                ).all()
            )
            == 1
        )

    missing = owner.post("/api/securities/registration-requests/9999/approve")
    assert missing.status_code == 404


def test_rejected_or_expired_request_cannot_be_approved(accounts_env):
    owner = _owner_client()
    rejected = _propose(owner, code="508997", name="会被忽略的REIT")
    response = owner.post(
        f"/api/securities/registration-requests/{rejected['id']}/reject"
    )
    assert response.status_code == 200, response.text
    record = response.json()["record"]
    assert record["status"] == "rejected"
    assert record["decided_by"] == "owner" and record["decided_at"]
    again = owner.post(f"/api/securities/registration-requests/{rejected['id']}/approve")
    assert again.status_code == 409, again.text
    assert _no_symbol_rows(accounts_env.factory, "508997")

    expired = _propose(owner, code="508996", name="会过期的REIT")
    with accounts_env.factory() as db:
        row = db.get(SecurityRegistrationRequest, expired["id"])
        row.expires_at = utcnow() - timedelta(hours=1)
        db.commit()
    response = owner.post(f"/api/securities/registration-requests/{expired['id']}/approve")
    assert response.status_code == 409, response.text
    assert "过期" in response.json()["detail"]
    assert _no_symbol_rows(accounts_env.factory, "508996")
    with accounts_env.factory() as db:
        assert db.get(SecurityRegistrationRequest, expired["id"]).status == "expired"

    # 列表能看到过期状态
    listed = owner.get("/api/securities/registration-requests")
    assert listed.status_code == 200
    items = {item["code"]: item for item in listed.json()["items"]}
    assert items["508996"]["status"] == "expired"
    assert items["508997"]["status"] == "rejected"


def test_approve_failure_keeps_record_pending_and_writes_nothing(accounts_env):
    owner = _owner_client()
    created = _propose(owner, code="508995", name="会被占用的REIT")
    with accounts_env.factory() as db:
        db.add(
            SecurityUniverse(
                market="A",
                code="508995",
                symbol="508995.SH",
                name="突然出现的股票",
                industry="银行",
                pinyin="TRCX",
                is_active=True,
            )
        )
        db.commit()
    response = owner.post(
        f"/api/securities/registration-requests/{created['id']}/approve"
    )
    assert response.status_code == 422, response.text
    assert "不能" in response.json()["detail"]
    with accounts_env.factory() as db:
        row = db.get(SecurityRegistrationRequest, created["id"])
        assert row.status == "pending"
        assert db.scalar(select(Security).where(Security.code == "508995")) is None


# ---------------------------------------------------------------- 撤销


def test_revoke_unreferenced_deletes_security_and_deactivates_universe(accounts_env):
    owner = _owner_client()
    created = _propose(owner, code="508994", name="待撤销REIT")
    approved = _approve(owner, created["id"])
    security_id = approved["security"]["id"]

    response = owner.post(
        f"/api/securities/registration-requests/{created['id']}/revoke"
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    record = body["record"]
    assert record["status"] == "revoked"
    assert record["revoked_by"] == "owner"
    assert record["revoked_at"]
    assert record["decided_by"] == "owner" and record["decided_at"]  # 批准人保留
    assert record["security_id"] is None
    assert body["result"]["security_kept"] is False

    with accounts_env.factory() as db:
        assert db.get(Security, security_id) is None
        uni = db.scalar(select(SecurityUniverse).where(SecurityUniverse.code == "508994"))
        assert uni is not None
        assert uni.is_active is False
        assert uni.industry != "REIT"

    # 再撤销一次幂等，不报错
    again = owner.post(
        f"/api/securities/registration-requests/{created['id']}/revoke"
    )
    assert again.status_code == 200
    assert again.json()["result"]["already_revoked"] is True


def test_revoke_referenced_keeps_security_row_and_breaks_no_history(accounts_env):
    owner = _owner_client()
    created = _propose(owner, code="508993", name="有引用的REIT")
    approved = _approve(owner, created["id"])
    security_id = approved["security"]["id"]

    with accounts_env.factory() as db:
        database.bind_user_scope(db, 1)
        db.add(Watchlist(security_id=security_id, active=True))
        db.add(
            Document(
                security_id=security_id,
                doc_type="announcement",
                title="历史公告",
                published_at="2026-12-31",
                source_name="交易所",
                source_url="https://example.com/508993-announcement",
            )
        )
        db.commit()

    response = owner.post(
        f"/api/securities/registration-requests/{created['id']}/revoke"
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["result"]["security_kept"] is True
    assert "watchlist" in body["result"]["references"]
    assert "documents" in body["result"]["references"]
    assert body["record"]["status"] == "revoked"
    assert body["record"]["security_id"] == security_id

    with accounts_env.factory() as db:
        sec = db.get(Security, security_id)
        assert sec is not None and sec.industry != "REIT"
        uni = db.scalar(select(SecurityUniverse).where(SecurityUniverse.code == "508993"))
        assert uni is not None and uni.is_active is False
        database.bind_user_scope(db, 1)
        assert db.scalar(select(Watchlist).where(Watchlist.security_id == security_id)) is not None
        assert db.scalar(select(Document).where(Document.security_id == security_id)) is not None


def test_revoke_refuses_official_synced_reit(accounts_env):
    owner = _owner_client()
    created = _propose(owner, code="508992", name="官方名单里的REIT")
    _approve(owner, created["id"])
    with accounts_env.factory() as db:
        uni = db.scalar(select(SecurityUniverse).where(SecurityUniverse.code == "508992"))
        uni.pinyin = "GFSD"  # 模拟官方同步行（拼音非空）
        db.commit()
    response = owner.post(
        f"/api/securities/registration-requests/{created['id']}/revoke"
    )
    assert response.status_code == 422, response.text
    assert "官方同步名单" in response.json()["detail"]
    with accounts_env.factory() as db:
        uni = db.scalar(select(SecurityUniverse).where(SecurityUniverse.code == "508992"))
        assert uni.is_active is True
        row = db.get(SecurityRegistrationRequest, created["id"])
        assert row.status == "approved"


def test_revoke_pending_or_rejected_is_conflict(accounts_env):
    owner = _owner_client()
    pending = _propose(owner, code="508991", name="没批准的REIT")
    response = owner.post(
        f"/api/securities/registration-requests/{pending['id']}/revoke"
    )
    assert response.status_code == 409, response.text


def test_repropose_and_reapprove_after_revoke_without_references(accounts_env):
    """无引用撤销（标的行已删）：同一代码可再次提议、批准，两表重新写成 REIT。"""
    owner = _owner_client()
    first = _propose(owner, code="508988", name="撤销后再登记的REIT")
    _approve(owner, first["id"])
    revoked = owner.post(
        f"/api/securities/registration-requests/{first['id']}/revoke"
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["result"]["security_kept"] is False
    with accounts_env.factory() as db:
        uni = db.scalar(select(SecurityUniverse).where(SecurityUniverse.code == "508988"))
        assert uni is not None and uni.is_active is False and uni.industry == "未知"
        assert db.scalar(select(Security).where(Security.code == "508988")) is None

    again = _propose(owner, code="508988", name="撤销后再登记的REIT")
    assert again["id"] != first["id"]
    assert again["status"] == "pending"
    reapproved = _approve(owner, again["id"])
    assert reapproved["record"]["status"] == "approved"
    assert reapproved["record"]["decided_by"] == "owner"
    assert reapproved["security"]["industry"] == "REIT"
    assert reapproved["record"]["security_id"] == reapproved["security"]["id"]

    with accounts_env.factory() as db:
        uni = db.scalar(select(SecurityUniverse).where(SecurityUniverse.code == "508988"))
        assert uni is not None and uni.is_active is True and uni.industry == "REIT"
        sec = db.scalar(select(Security).where(Security.code == "508988"))
        assert sec is not None and sec.industry == "REIT"
        assert db.get(SecurityRegistrationRequest, first["id"]).status == "revoked"
        assert db.get(SecurityRegistrationRequest, first["id"]).security_id is None


def test_repropose_and_reapprove_after_revoke_with_references_reuses_row(accounts_env):
    """有引用撤销（标的行保留、停用、未知）：再次批准在原行上更新并重新启用。"""
    owner = _owner_client()
    first = _propose(owner, code="508987", name="有引用撤销后再登记")
    approved = _approve(owner, first["id"])
    security_id = approved["security"]["id"]
    with accounts_env.factory() as db:
        database.bind_user_scope(db, 1)
        db.add(Watchlist(security_id=security_id, active=True))
        db.commit()

    revoked = owner.post(
        f"/api/securities/registration-requests/{first['id']}/revoke"
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["result"]["security_kept"] is True
    with accounts_env.factory() as db:
        sec = db.get(Security, security_id)
        assert sec is not None and sec.industry == "未知"
        uni = db.scalar(select(SecurityUniverse).where(SecurityUniverse.code == "508987"))
        assert uni is not None and uni.is_active is False and uni.industry == "未知"

    again = _propose(owner, code="508987", name="有引用撤销后再登记")
    assert again["id"] != first["id"]
    assert again["status"] == "pending"
    reapproved = _approve(owner, again["id"])
    assert reapproved["record"]["status"] == "approved"
    assert reapproved["record"]["security_id"] == security_id
    assert reapproved["security"]["id"] == security_id
    assert reapproved["security"]["industry"] == "REIT"

    with accounts_env.factory() as db:
        sec = db.get(Security, security_id)
        assert sec is not None and sec.industry == "REIT"
        assert len(db.scalars(select(Security).where(Security.code == "508987")).all()) == 1
        uni = db.scalar(select(SecurityUniverse).where(SecurityUniverse.code == "508987"))
        assert uni is not None and uni.is_active is True and uni.industry == "REIT"
        database.bind_user_scope(db, 1)
        assert db.scalar(select(Watchlist).where(Watchlist.security_id == security_id)) is not None


def test_active_registered_or_other_industry_still_rejected(accounts_env):
    """启用中、已登记或别的真实行业仍然拒绝重复提议。"""
    owner = _owner_client()
    with accounts_env.factory() as db:
        db.add_all(
            [
                SecurityUniverse(
                    market="A",
                    code="508986",
                    symbol="508986.SH",
                    name="启用中的池子行",
                    industry="未知",
                    pinyin="",
                    is_active=True,
                ),
                SecurityUniverse(
                    market="A",
                    code="508985",
                    symbol="508985.SH",
                    name="停用但别的行业",
                    industry="银行",
                    pinyin="YH",
                    is_active=False,
                ),
                SecurityUniverse(
                    market="A",
                    code="508984",
                    symbol="508984.SH",
                    name="停用但已标REIT",
                    industry="REIT",
                    pinyin="",
                    is_active=False,
                ),
            ]
        )
        db.commit()
    for code in ("508986", "508985", "508984"):
        response = owner.post(
            "/api/securities/registration-requests",
            json={"code": code, "name": "重复提议"},
        )
        assert response.status_code == 422, (code, response.text)
        assert "已在标的池里或已登记" in response.json()["detail"]

    registered = _propose(owner, code="508983", name="已登记REIT")
    _approve(owner, registered["id"])
    response = owner.post(
        "/api/securities/registration-requests",
        json={"code": "508983", "name": "已登记的再提议"},
    )
    assert response.status_code == 422, response.text
    assert "已在标的池里或已登记" in response.json()["detail"]
    with accounts_env.factory() as db:
        assert len(db.scalars(select(SecurityRegistrationRequest)).all()) == 1


def test_list_marks_can_revoke_only_for_manual_approved(accounts_env):
    owner = _owner_client()
    created = _propose(owner, code="508990", name="列表里的REIT")
    _approve(owner, created["id"])
    listed = owner.get("/api/securities/registration-requests").json()["items"]
    item = next(row for row in listed if row["id"] == created["id"])
    assert item["status"] == "approved"
    assert item["can_revoke"] is True
    assert item["decided_by"] == "owner"
    assert item["security_id"] is not None


# ---------------------------------------------------------------- 旧接口停用


def test_old_direct_register_endpoint_is_disabled(accounts_env):
    owner = _owner_client()
    response = owner.post(
        "/api/reit-valuations/securities",
        json={"code": "508989", "name": "绕过确认的REIT"},
    )
    assert response.status_code == 410, response.text
    assert "停用" in response.json()["detail"] and "补登记" in response.json()["detail"]
    assert _no_symbol_rows(accounts_env.factory, "508989")
