"""公募 REIT 估值接口（批 2）回归：存取、账号隔离、非法输入、缺项、历史留痕。

覆盖：
- 启动建表：reit_valuation_profiles / reit_valuation_runs 自动建好并按账号隔离；
- 手工登记 REIT：508001 -> 508001.SH，行业标 REIT；
- 508001 示例模板标明「调研假设、非事实、可改」，载入后数字存进用户自己的方案；
- 假设方案查 / 存 / 删与版本号；
- 不保存的试算返回「按假设算的现值区间」+ 不构成投资建议，并留计算快照；
- 缺项时返回还缺哪几项，不编现金流、到期年或买入价；
- 跨账号访问按 id 一律 404；
- REIT 从股票筛选、同业对比、PE 分位里排除。
"""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.orm import sessionmaker

from stock_agent import (
    auth,
    auth_routes,
    database,
    security_profile,
    universe,
    valuation,
    web,
)
from stock_agent.database import (
    AuthUser,
    ReitValuationProfile,
    ReitValuationRun,
    Security,
    SecurityIndustry,
    SecurityUniverse,
    ValuationMetric,
    ValuationSample,
    ensure_schema,
    personal_table_names,
)
from stock_agent.reit_registry import is_reit_like, reit_codes

OWNER_PASSWORD = "owner-pass-123"
MEMBER_PASSWORD = "member-pass-123"
TESTER_PASSWORD = "tester-pass-123"

YEARS = [2027, 2028, 2029, 2030, 2031]
NEUTRAL_CASHFLOWS = [1.08, 0.73, 0.73, 0.58, 0.58]
EXAMPLE_NAMES = ["基准", "乐观", "中性", "悲观", "极端"]


def _neutral_scenario(name: str = "中性") -> dict[str, object]:
    return {
        "name": name,
        "years": list(YEARS),
        "cashflows": list(NEUTRAL_CASHFLOWS),
        "terminal_value": 0.0,
    }


def _sources() -> dict[str, object]:
    return {
        "maturity_year": {"kind": "manual", "note": "手填"},
        "scenarios": {
            "kind": "announcement",
            "title": "关于公募 REIT 的年度报告",
            "url": "https://example.com/announcement",
        },
        "default_buy_price": {"kind": "quote", "as_of": "2026-12-30 15:00"},
    }


def _profile_body(security_id: int, **overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "name": "我的方案",
        "security_id": security_id,
        "maturity_year": 2031,
        "scenarios": [_neutral_scenario()],
        "discount_rate_low": 7.0,
        "discount_rate_high": 9.0,
        "default_buy_price": 3.65,
        "sources": _sources(),
    }
    body.update(overrides)
    return body


@pytest.fixture
def accounts_env(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'reit.db'}",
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
    return TestClient(web.app, base_url="http://127.0.0.1:8766")


def _login(client: TestClient, username: str, password: str) -> None:
    response = client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text


def _register_reit(
    client: TestClient, code: str = "508001", name: str = "浙商沪杭甬REIT"
) -> dict:
    """统一走「提议 → 主人批准」：先建待批准记录，再批准写两张标的表。"""
    proposed = client.post(
        "/api/securities/registration-requests",
        json={"code": code, "name": name, "reason": "测试补登记"},
    )
    assert proposed.status_code == 201, proposed.text
    request_id = proposed.json()["id"]
    response = client.post(
        f"/api/securities/registration-requests/{request_id}/approve"
    )
    assert response.status_code == 200, response.text
    return response.json()["security"]


def _register_reit_as_owner(
    code: str = "508001", name: str = "浙商沪杭甬REIT"
) -> dict:
    """手工登记 REIT 仅主人可调用；其他账号测试里用独立主人客户端先登记好标的。"""
    owner = _client()
    _login(owner, "owner", OWNER_PASSWORD)
    return _register_reit(owner, code=code, name=name)


def _save_profile(client: TestClient, security_id: int, **overrides: object) -> dict:
    response = client.post(
        "/api/reit-valuations/profiles",
        json=_profile_body(security_id, **overrides),
    )
    assert response.status_code == 201, response.text
    return response.json()


# ---------------------------------------------------------------- 建表与账号隔离


def test_new_tables_are_created_with_user_scope(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'fresh.db'}",
        connect_args={"check_same_thread": False},
    )
    ensure_schema(engine)
    inspector = inspect(engine)
    names = set(inspector.get_table_names())
    assert {"reit_valuation_profiles", "reit_valuation_runs"} <= names
    for table in ("reit_valuation_profiles", "reit_valuation_runs"):
        columns = {column["name"] for column in inspector.get_columns(table)}
        assert "user_id" in columns
    assert {
        "reit_valuation_profiles",
        "reit_valuation_runs",
    } <= set(personal_table_names())
    engine.dispose()


def test_ensure_schema_adds_optional_maturity_column_keeping_old_rows(tmp_path):
    """老库 maturity_year 必填：补一列可空的新列，旧行数据原样保留。"""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'legacy.db'}",
        connect_args={"check_same_thread": False},
    )
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE reit_valuation_profiles ("
                "id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, "
                "security_id INTEGER NOT NULL, name VARCHAR(128) NOT NULL, "
                "maturity_year INTEGER NOT NULL, scenarios_json TEXT NOT NULL, "
                "discount_rate_low FLOAT NOT NULL, discount_rate_high FLOAT NOT NULL, "
                "default_buy_price FLOAT, sources_json TEXT NOT NULL, "
                "version INTEGER NOT NULL, created_at DATETIME NOT NULL, "
                "updated_at DATETIME NOT NULL)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO reit_valuation_profiles "
                "(id, user_id, security_id, name, maturity_year, scenarios_json, "
                "discount_rate_low, discount_rate_high, default_buy_price, sources_json, "
                "version, created_at, updated_at) VALUES "
                "(1, 1, 1, '老方案', 2031, '[]', 7.0, 9.0, 3.65, '{}', 1, "
                "'2026-12-30 12:00:00', '2026-12-30 12:00:00')"
            )
        )
    ensure_schema(engine)
    columns = {item["name"] for item in inspect(engine).get_columns("reit_valuation_profiles")}
    assert "maturity_year_optional" in columns
    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT maturity_year, maturity_year_optional "
                "FROM reit_valuation_profiles WHERE id = 1"
            )
        ).one()
    assert row[0] == 2031
    assert row[1] is None
    # 重复启动不报错、不重复补列
    ensure_schema(engine)
    engine.dispose()


def test_endpoints_require_login(accounts_env):
    client = _client()
    calls = [
        ("get", "/api/reit-valuations/profiles", None),
        ("post", "/api/reit-valuations/profiles", {}),
        ("post", "/api/reit-valuations/calculate", {}),
        ("get", "/api/reit-valuations/runs", None),
        ("post", "/api/reit-valuations/securities", {"code": "508001", "name": "x"}),
        ("get", "/api/reit-valuations/example", None),
    ]
    for method, path, body in calls:
        call = getattr(client, method)
        response = call(path, json=body) if body is not None else call(path)
        assert response.status_code == 401, (path, response.status_code, response.text)


# ---------------------------------------------------------------- 手工登记与示例


def test_manual_register_reit_builds_symbol_and_marks_industry(accounts_env):
    client = _client()
    _login(client, "owner", OWNER_PASSWORD)

    security = _register_reit(client, code="508001", name="浙商沪杭甬REIT")
    assert security == {
        "id": security["id"],
        "market": "A",
        "code": "508001",
        "symbol": "508001.SH",
        "name": "浙商沪杭甬REIT",
        "industry": "REIT",
    }

    # 带前缀 / 后缀也能认：再提议同一代码（已登记）被拒绝，不会重复写
    again = client.post(
        "/api/securities/registration-requests",
        json={"code": "sh508001", "name": "浙商沪杭甬REIT"},
    )
    assert again.status_code == 422, again.text
    assert "不能" in again.json()["detail"]

    with accounts_env.factory() as db:
        sec = db.get(Security, security["id"])
        assert sec is not None and sec.industry == "REIT"
        row = db.scalar(select(SecurityUniverse).where(SecurityUniverse.code == "508001"))
        assert row is not None and row.symbol == "508001.SH" and row.industry == "REIT"

    # 非法代码 / 空名称明确报错
    assert (
        client.post(
            "/api/securities/registration-requests",
            json={"code": "12345", "name": "短代码"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/securities/registration-requests",
            json={"code": "508001", "name": "  "},
        ).status_code
        == 422
    )

    # 已有正经股票行业的代码不允许改成 REIT
    with accounts_env.factory() as db:
        db.add(
            Security(
                market="A",
                code="600000",
                symbol="600000.SH",
                name="浦发银行",
                industry="银行",
                sector_template="bank",
            )
        )
        db.commit()
    conflict = client.post(
        "/api/securities/registration-requests",
        json={"code": "600000", "name": "想改成 REIT"},
    )
    assert conflict.status_code == 422
    assert "不能" in conflict.json()["detail"]


def test_manual_register_reit_is_owner_only(accounts_env):
    """手工登记 REIT 仅主人可调用：普通账号和测试账号 403，且不会建出标的。"""
    for username, password in (("member", MEMBER_PASSWORD), ("qa", TESTER_PASSWORD)):
        client = _client()
        _login(client, username, password)
        response = client.post(
            "/api/reit-valuations/securities",
            json={"code": "508001", "name": "想登记的 REIT"},
        )
        assert response.status_code == 403, response.text
        assert response.json()["detail"] == "仅主人可以执行此操作"
    with accounts_env.factory() as db:
        assert db.scalar(select(Security).where(Security.code == "508001")) is None
        assert (
            db.scalar(select(SecurityUniverse).where(SecurityUniverse.code == "508001"))
            is None
        )


def test_universe_sync_does_not_overwrite_manual_reit(accounts_env, monkeypatch):
    client = _client()
    _login(client, "member", MEMBER_PASSWORD)
    _register_reit_as_owner()

    # 模拟行情代码表把 508001 当 ETF、600001 当股票返回
    monkeypatch.setattr(
        universe,
        "_a_share_rows",
        lambda: [
            {
                "market": "A",
                "code": "600001",
                "symbol": "600001.SH",
                "name": "普通股票",
                "industry": "公路",
            }
        ],
    )
    monkeypatch.setattr(
        universe,
        "_etf_rows",
        lambda: [
            {
                "market": "A",
                "code": "508001",
                "symbol": "508001.SH",
                "name": "行情源里的基金名",
                "industry": "ETF",
            }
        ],
    )
    monkeypatch.setattr(universe, "_b_rows", lambda: [])
    monkeypatch.setattr(universe, "_hk_rows", lambda: [])
    with accounts_env.factory() as db:
        universe.sync_universe(db)
        row = db.scalar(
            select(SecurityUniverse).where(SecurityUniverse.code == "508001")
        )
        assert row is not None
        assert row.industry == "REIT"
        assert row.name == "浙商沪杭甬REIT"
        assert row.is_active is True


def test_example_508001_template_marked_and_load_saves_into_profile(accounts_env):
    client = _client()
    _login(client, "member", MEMBER_PASSWORD)

    template = client.get("/api/reit-valuations/example")
    assert template.status_code == 200
    payload = template.json()
    assert payload["notice"] == "调研假设、非事实、可改"
    assert payload["security"]["symbol"] == "508001.SH"
    assert payload["security"]["industry"] == "REIT"
    assert [item["name"] for item in payload["scenarios"]] == EXAMPLE_NAMES
    assert len(payload["scenarios"]) == 5
    for item in payload["scenarios"]:
        assert item["years"] == YEARS
    assert "调研假设、非事实、可改" in payload["sources"]["scenarios"]["note"]
    assert payload["result_name"] == "按假设算的现值区间"
    assert "不构成投资建议" in payload["disclaimer"]

    # 508001 未登记时只有主人能登记；先由主人登记好，非主人再载入示例
    _register_reit_as_owner()
    loaded = client.post("/api/reit-valuations/example/load", json={})
    assert loaded.status_code == 201, loaded.text
    profile = loaded.json()
    assert profile["security"]["symbol"] == "508001.SH"
    assert profile["maturity_year"] == 2031
    assert profile["version"] == 1
    assert profile["scenarios"] == payload["scenarios"]
    assert "调研假设、非事实、可改" in profile["sources"]["scenarios"]["note"]

    # 数字真的存进了用户的方案里：改一个现金流后能读出改后的值
    updated = copy.deepcopy(profile["scenarios"])
    updated[2]["cashflows"][0] = 0.99
    response = client.put(
        f"/api/reit-valuations/profiles/{profile['id']}",
        json={"scenarios": updated},
    )
    assert response.status_code == 200, response.text
    assert response.json()["scenarios"][2]["cashflows"][0] == 0.99
    assert response.json()["version"] == 2

    with accounts_env.factory() as db:
        database.bind_user_scope(db, 2)
        rows = db.scalars(select(ReitValuationProfile)).all()
        assert len(rows) == 1
        assert "0.99" in rows[0].scenarios_json


def test_example_load_never_auto_registers_reit(accounts_env):
    """508001 未登记时载入示例一律被拒且不产生登记；登记好之后才能只建方案。"""
    for username, password in (
        ("owner", OWNER_PASSWORD),
        ("member", MEMBER_PASSWORD),
        ("qa", TESTER_PASSWORD),
    ):
        client = _client()
        _login(client, username, password)
        response = client.post("/api/reit-valuations/example/load", json={})
        assert response.status_code == 422, response.text
        detail = response.json()["detail"]
        assert "508001" in detail and "还没登记" in detail
        assert "收费公路" not in detail and "公募 REIT" in detail
    with accounts_env.factory() as db:
        assert db.scalar(select(Security).where(Security.code == "508001")) is None
        assert (
            db.scalar(
                select(SecurityUniverse).where(SecurityUniverse.code == "508001")
            )
            is None
        )
    for user_id in (1, 2, 3):
        with accounts_env.factory() as db:
            database.bind_user_scope(db, user_id)
            assert db.scalars(select(ReitValuationProfile)).all() == []

    # 主人手工登记 508001 之后，载入示例只创建当前账号自己的方案
    owner = _client()
    _login(owner, "owner", OWNER_PASSWORD)
    _register_reit(owner, code="508001", name="浙商沪杭甬REIT")
    owner_loaded = owner.post("/api/reit-valuations/example/load", json={})
    assert owner_loaded.status_code == 201, owner_loaded.text
    assert owner_loaded.json()["security"]["industry"] == "REIT"

    member = _client()
    _login(member, "member", MEMBER_PASSWORD)
    loaded = member.post("/api/reit-valuations/example/load", json={})
    assert loaded.status_code == 201, loaded.text
    profile = loaded.json()
    assert profile["security"]["symbol"] == "508001.SH"
    assert profile["version"] == 1
    with accounts_env.factory() as db:
        database.bind_user_scope(db, 2)
        assert len(db.scalars(select(ReitValuationProfile)).all()) == 1
    with accounts_env.factory() as db:
        database.bind_user_scope(db, 3)
        assert db.scalars(select(ReitValuationProfile)).all() == []


def test_open_security_cannot_register_reit_for_non_owner(accounts_env):
    """非主人经 /api/securities/open 传 REIT 类行业不能把标的登记成 REIT。"""
    with accounts_env.factory() as db:
        db.add(
            SecurityUniverse(
                market="A",
                code="508001",
                symbol="508001.SH",
                name="浙商沪杭甬REIT",
                industry="未知",
                is_active=True,
            )
        )
        db.commit()

    member = _client()
    _login(member, "member", MEMBER_PASSWORD)
    for industry in ("REIT", " reit ", "REITs", "房地产投资信托", "不动产投资信托"):
        response = member.post(
            "/api/securities/open",
            json={"market": "A", "code": "508001", "industry": industry},
        )
        assert response.status_code == 200, response.text
        with accounts_env.factory() as db:
            security = db.scalar(select(Security).where(Security.code == "508001"))
            assert security is not None
            assert security.industry == "未知"
            assert not is_reit_like(security.industry)
    security_id = response.json()["id"]

    # 建档后仍不能当 REIT 保存方案或试算
    create = member.post(
        "/api/reit-valuations/profiles", json=_profile_body(security_id)
    )
    assert create.status_code == 422, create.text
    assert "REIT" in create.json()["detail"]
    calc = member.post(
        "/api/reit-valuations/calculate", json=_profile_body(security_id)
    )
    assert calc.status_code == 422, calc.text
    assert "REIT" in calc.json()["detail"]
    by_code = member.post(
        "/api/reit-valuations/calculate",
        json={
            "code": "508001",
            "maturity_year": 2031,
            "scenarios": [_neutral_scenario()],
        },
    )
    assert by_code.status_code == 422
    assert "REIT" in by_code.json()["detail"]

    # 508001 已在标的池里（行业未知）：提议补登记同样被拒绝，不能绕过池子重复登记
    owner = _client()
    _login(owner, "owner", OWNER_PASSWORD)
    blocked = owner.post(
        "/api/securities/registration-requests",
        json={"code": "508001", "name": "浙商沪杭甬REIT"},
    )
    assert blocked.status_code == 422, blocked.text
    assert "已在标的池里或已登记" in blocked.json()["detail"]

    # 主人对不在池子里的代码走「提议 → 批准」仍正常写入两张表
    registered = _register_reit(owner, code="508999", name="测试公募REIT")
    assert registered["industry"] == "REIT"
    with accounts_env.factory() as db:
        security = db.scalar(select(Security).where(Security.code == "508999"))
        universe_row = db.scalar(
            select(SecurityUniverse).where(SecurityUniverse.code == "508999")
        )
        assert security is not None and security.industry == "REIT"
        assert universe_row is not None and universe_row.industry == "REIT"
        # 508001 仍是原来的非 REIT 行
        only = db.scalar(select(Security).where(Security.code == "508001"))
        assert only is not None and only.industry != "REIT"


def test_watchlist_ignores_reit_industry_from_polluted_universe(accounts_env):
    """标的池里被污染成 REITs 的行，非主人加自选建档时也不能写成 REIT。"""
    with accounts_env.factory() as db:
        row = SecurityUniverse(
            market="A",
            code="508003",
            symbol="508003.SH",
            name="污染候选REIT",
            industry="REITs",
            is_active=True,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        universe_id = row.id

    member = _client()
    _login(member, "member", MEMBER_PASSWORD)
    added = member.post("/api/watchlist", json={"universe_id": universe_id})
    assert added.status_code == 200, added.text
    security_id = added.json()["security"]["id"]
    with accounts_env.factory() as db:
        security = db.get(Security, security_id)
        assert security is not None
        assert security.industry == "未知"
        assert not is_reit_like(security.industry)

    calc = member.post(
        "/api/reit-valuations/calculate", json=_profile_body(security_id)
    )
    assert calc.status_code == 422, calc.text
    assert "REIT" in calc.json()["detail"]


def test_half_registered_reit_is_not_treated_as_registered(accounts_env):
    """只写了一张表（Security=REIT、标的池缺行）不算已登记，估值接口与 reit_codes 同口径。"""
    with accounts_env.factory() as db:
        row = Security(
            market="A",
            code="508005",
            symbol="508005.SH",
            name="半登记REIT",
            industry="REIT",
        )
        db.add(row)
        db.commit()
        security_id = row.id
        assert "508005" not in reit_codes(session=db, market="A")

    member = _client()
    _login(member, "member", MEMBER_PASSWORD)
    create = member.post(
        "/api/reit-valuations/profiles", json=_profile_body(security_id)
    )
    assert create.status_code == 422, create.text
    assert "还没登记" in create.json()["detail"]
    calc = member.post(
        "/api/reit-valuations/calculate", json=_profile_body(security_id)
    )
    assert calc.status_code == 422, calc.text
    assert "还没登记" in calc.json()["detail"]
    by_code = member.post(
        "/api/reit-valuations/calculate",
        json={
            "code": "508005",
            "maturity_year": 2031,
            "scenarios": [_neutral_scenario()],
        },
    )
    assert by_code.status_code == 422
    assert "还没登记" in by_code.json()["detail"]


# ---------------------------------------------------------------- 方案存取与隔离


def test_profile_crud_stores_yearly_cashflows_and_bumps_version(accounts_env):
    client = _client()
    _login(client, "member", MEMBER_PASSWORD)
    security = _register_reit_as_owner()

    created = _save_profile(client, security["id"])
    profile_id = created["id"]
    assert created["version"] == 1
    assert created["security"]["symbol"] == "508001.SH"
    assert created["scenarios"] == [_neutral_scenario()]
    # 逐年现金流整串存，不是只存分流比例；期末额外回收默认 0
    assert set(created["scenarios"][0]) == {
        "name",
        "years",
        "cashflows",
        "terminal_value",
    }
    assert created["scenarios"][0]["terminal_value"] == 0.0
    assert created["discount_range"] == [7.0, 9.0]
    assert created["default_buy_price"] == 3.65
    assert created["sources"]["scenarios"]["url"] == "https://example.com/announcement"
    assert created["created_at"] and created["updated_at"]

    listed = client.get("/api/reit-valuations/profiles").json()
    assert listed["total"] == 1
    assert listed["items"][0]["id"] == profile_id

    fetched = client.get(f"/api/reit-valuations/profiles/{profile_id}")
    assert fetched.status_code == 200
    assert fetched.json()["name"] == "我的方案"

    changed = [_neutral_scenario("新情景")]
    changed[0]["cashflows"] = [1.0, 0.7, 0.7, 0.6, 0.5]
    updated = client.put(
        f"/api/reit-valuations/profiles/{profile_id}",
        json={"name": "改过的方案", "scenarios": changed, "default_buy_price": 3.5},
    )
    assert updated.status_code == 200, updated.text
    payload = updated.json()
    assert payload["version"] == 2
    assert payload["name"] == "改过的方案"
    assert payload["default_buy_price"] == 3.5
    assert payload["scenarios"][0]["cashflows"] == [1.0, 0.7, 0.7, 0.6, 0.5]
    # 没传的字段保持原值
    assert payload["maturity_year"] == 2031
    assert payload["discount_range"] == [7.0, 9.0]

    deleted = client.delete(f"/api/reit-valuations/profiles/{profile_id}")
    assert deleted.status_code == 200
    assert deleted.json()["ok"] is True
    assert client.get(f"/api/reit-valuations/profiles/{profile_id}").status_code == 404
    assert client.get("/api/reit-valuations/profiles").json()["total"] == 0


def test_cross_account_access_returns_404(accounts_env):
    member = _client()
    _login(member, "member", MEMBER_PASSWORD)
    security = _register_reit_as_owner()
    profile = _save_profile(member, security["id"])
    calc = member.post(
        "/api/reit-valuations/calculate",
        json=_profile_body(security["id"], profile_id=profile["id"]),
    )
    assert calc.status_code == 200, calc.text
    run_id = calc.json()["run_id"]

    for username, password in (
        ("owner", OWNER_PASSWORD),
        ("qa", TESTER_PASSWORD),
    ):
        other = _client()
        _login(other, username, password)
        assert other.get("/api/reit-valuations/profiles").json()["total"] == 0
        assert other.get(f"/api/reit-valuations/profiles/{profile['id']}").status_code == 404
        assert (
            other.put(
                f"/api/reit-valuations/profiles/{profile['id']}",
                json={"name": "想改别人的"},
            ).status_code
            == 404
        )
        assert (
            other.delete(f"/api/reit-valuations/profiles/{profile['id']}").status_code
            == 404
        )
        assert (
            other.post(
                "/api/reit-valuations/calculate",
                json={"profile_id": profile["id"]},
            ).status_code
            == 404
        )
        assert other.get("/api/reit-valuations/runs").json()["total"] == 0
        assert other.get(f"/api/reit-valuations/runs/{run_id}").status_code == 404

    # 别人尝试删改后，原账号的数据还在
    assert member.get(f"/api/reit-valuations/profiles/{profile['id']}").status_code == 200
    assert member.get(f"/api/reit-valuations/runs/{run_id}").status_code == 200


# ---------------------------------------------------------------- 缺项、试算与历史


def test_calculate_reports_missing_fields_instead_of_inventing_numbers(accounts_env):
    client = _client()
    _login(client, "member", MEMBER_PASSWORD)

    empty = client.post("/api/reit-valuations/calculate", json={})
    assert empty.status_code == 200, empty.text
    payload = empty.json()
    assert payload["ready"] is False
    assert payload["missing"] == ["标的", "现金流情景"]
    assert "还缺" in payload["message"]
    assert "scenarios" not in payload
    assert payload["result_name"] == "按假设算的现值区间"
    assert "不构成投资建议" in payload["disclaimer"]

    security = _register_reit_as_owner()
    partial = client.post(
        "/api/reit-valuations/calculate", json={"security_id": security["id"]}
    )
    assert partial.status_code == 200
    assert partial.json()["missing"] == ["现金流情景"]

    no_cashflows = client.post(
        "/api/reit-valuations/calculate",
        json={
            "security_id": security["id"],
            "maturity_year": 2031,
            "scenarios": [{"name": "中性", "years": YEARS, "cashflows": []}],
        },
    )
    assert no_cashflows.status_code == 200
    assert "现金流" in no_cashflows.json()["missing"]
    assert "scenarios" not in no_cashflows.json()

    # 缺项不写计算历史
    with accounts_env.factory() as db:
        database.bind_user_scope(db, 2)
        assert db.scalars(select(ReitValuationRun)).all() == []


def test_calculate_checks_registration_before_missing_fields(accounts_env):
    """未登记标的先报未登记，不先列缺项引导用户白填参数。"""
    client = _client()
    _login(client, "member", MEMBER_PASSWORD)

    unregistered = client.post(
        "/api/reit-valuations/calculate", json={"code": "508999"}
    )
    assert unregistered.status_code == 422, unregistered.text
    detail = unregistered.json()["detail"]
    assert "还没登记" in detail and "补登记" in detail
    assert "还缺" not in detail

    full = client.post(
        "/api/reit-valuations/calculate",
        json={
            "code": "508999",
            "maturity_year": 2031,
            "scenarios": [_neutral_scenario()],
        },
    )
    assert full.status_code == 422
    assert "还没登记" in full.json()["detail"]

    # 没给标的时仍旧照实报缺项，不受影响
    empty = client.post("/api/reit-valuations/calculate", json={})
    assert empty.status_code == 200
    assert empty.json()["missing"] == ["标的", "现金流情景"]


def test_calculate_without_buy_price_does_not_invent_one(accounts_env):
    client = _client()
    _login(client, "member", MEMBER_PASSWORD)
    security = _register_reit_as_owner()

    response = client.post(
        "/api/reit-valuations/calculate",
        json={
            "security_id": security["id"],
            "maturity_year": 2031,
            "scenarios": [_neutral_scenario()],
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ready"] is True
    scenario = payload["scenarios"][0]
    assert scenario["irr_percent"] is None
    assert scenario["present_value_range"] == {"low": 2.96, "high": 3.1}
    assert [(item["target_return"], item["max_price"]) for item in scenario["target_prices"]] == [
        (8.0, 3.03),
        (10.0, 2.89),
    ]
    assert any("买入价" in warning for warning in payload["warnings"])


def test_trial_calculation_matches_kernel_and_leaves_history_snapshot(accounts_env):
    client = _client()
    _login(client, "member", MEMBER_PASSWORD)
    security = _register_reit_as_owner()

    response = client.post(
        "/api/reit-valuations/calculate",
        json=_profile_body(security["id"], source="assistant"),
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ready"] is True
    assert payload["result_name"] == "按假设算的现值区间"
    assert "不构成投资建议" in payload["disclaimer"]
    assert payload["algorithm_version"] == "reit-valuation-v2"
    assert payload["source"] == "assistant"
    scenario = payload["scenarios"][0]
    assert scenario["name"] == "中性"
    assert scenario["present_value_range"] == {"low": 2.96, "high": 3.1}
    assert scenario["irr_percent"] == pytest.approx(0.51, abs=0.005)
    assert [(item["target_return"], item["max_price"]) for item in scenario["target_prices"]] == [
        (8.0, 3.03),
        (10.0, 2.89),
    ]

    # 试算不保存方案
    assert client.get("/api/reit-valuations/profiles").json()["total"] == 0

    runs = client.get("/api/reit-valuations/runs").json()
    assert runs["total"] == 1
    item = runs["items"][0]
    assert item["id"] == payload["run_id"]
    assert item["source"] == "assistant"
    assert item["algorithm_version"] == "reit-valuation-v2"
    assert item["symbol"] == "508001.SH"
    assert item["inputs"]["maturity_year"] == 2031
    assert item["inputs"]["scenarios"] == [_neutral_scenario()]
    assert item["inputs"]["default_buy_price"] == 3.65
    assert item["inputs"]["sources"]["scenarios"]["kind"] == "announcement"
    # 半年后能查清当时为什么算出 2.89：快照里结果和输入都在
    saved_scenario = item["results"]["scenarios"][0]
    assert saved_scenario["target_prices"][1] == {
        "target_return": 10.0,
        "max_price": 2.89,
    }
    assert item["results"]["inputs"]["scenarios"][0]["cashflows"] == NEUTRAL_CASHFLOWS
    assert item["created_at"]

    detail = client.get(f"/api/reit-valuations/runs/{item['id']}")
    assert detail.status_code == 200
    assert detail.json()["results"] == item["results"]


def test_calculate_with_saved_profile_links_run_to_profile(accounts_env):
    client = _client()
    _login(client, "member", MEMBER_PASSWORD)
    security = _register_reit_as_owner()
    profile = _save_profile(client, security["id"])

    response = client.post(
        "/api/reit-valuations/calculate",
        json={"profile_id": profile["id"], "default_buy_price": 3.5},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["profile_id"] == profile["id"]
    assert payload["inputs"]["default_buy_price"] == 3.5
    assert payload["inputs"]["scenarios"] == [_neutral_scenario()]
    assert payload["scenarios"][0]["present_value_range"] == {"low": 2.96, "high": 3.1}
    assert payload["scenarios"][0]["irr_percent"] is not None

    runs = client.get("/api/reit-valuations/runs").json()
    assert runs["items"][0]["profile_id"] == profile["id"]


def test_delete_profile_nulls_run_profile_id_and_keeps_history(accounts_env):
    client = _client()
    _login(client, "member", MEMBER_PASSWORD)
    security = _register_reit_as_owner()
    profile = _save_profile(client, security["id"])
    calc = client.post(
        "/api/reit-valuations/calculate",
        json={"profile_id": profile["id"]},
    )
    assert calc.status_code == 200, calc.text
    run_id = calc.json()["run_id"]
    assert client.get("/api/reit-valuations/runs").json()["items"][0]["profile_id"] == profile["id"]

    deleted = client.delete(f"/api/reit-valuations/profiles/{profile['id']}")
    assert deleted.status_code == 200
    runs = client.get("/api/reit-valuations/runs").json()
    assert runs["total"] == 1
    item = runs["items"][0]
    assert item["id"] == run_id
    assert item["profile_id"] is None
    # 历史快照本身保留，输入与结果都还在
    assert item["inputs"]["maturity_year"] == 2031
    assert item["results"]["scenarios"][0]["present_value_range"] == {
        "low": 2.96,
        "high": 3.1,
    }
    detail = client.get(f"/api/reit-valuations/runs/{run_id}")
    assert detail.status_code == 200
    assert detail.json()["profile_id"] is None


def test_maturity_year_is_optional_and_terminal_value_flows_through(accounts_env):
    """到期年留空可保存可试算；期末额外回收与原现金流一起折现。"""
    client = _client()
    _login(client, "member", MEMBER_PASSWORD)
    security = _register_reit_as_owner()

    body = {
        "name": "产业园假设",
        "security_id": security["id"],
        "scenarios": [
            {
                "name": "退出",
                "years": [2027, 2028],
                "cashflows": [1.0, 1.0],
                "terminal_value": 2.0,
            }
        ],
        "discount_rate_low": 10.0,
        "discount_rate_high": 10.0,
    }
    created = client.post("/api/reit-valuations/profiles", json=body)
    assert created.status_code == 201, created.text
    profile = created.json()
    assert profile["maturity_year"] is None
    assert profile["scenarios"] == [
        {
            "name": "退出",
            "years": [2027, 2028],
            "cashflows": [1.0, 1.0],
            "terminal_value": 2.0,
        }
    ]

    # 刷新（重新 GET）后到期年仍为空，老列存 0、新可选列为空
    fetched = client.get(f"/api/reit-valuations/profiles/{profile['id']}")
    assert fetched.status_code == 200
    assert fetched.json()["maturity_year"] is None
    with accounts_env.factory() as db:
        database.bind_user_scope(db, 2)
        row = db.get(ReitValuationProfile, profile["id"])
        assert row is not None
        assert row.maturity_year == 0
        assert row.maturity_year_optional is None

    calc = client.post(
        "/api/reit-valuations/calculate", json={"profile_id": profile["id"]}
    )
    assert calc.status_code == 200, calc.text
    payload = calc.json()
    assert payload["ready"] is True
    assert payload["inputs"]["maturity_year"] is None
    scenario = payload["scenarios"][0]
    assert scenario["terminal_value"] == 2.0
    # 1/1.1 + 3/1.21 = 3.3884 → 3.39
    assert scenario["present_value_range"] == {"low": 3.39, "high": 3.39}

    # 到期年填了仍然校验：情景最后一年不能晚于到期年
    too_late = client.post(
        "/api/reit-valuations/profiles",
        json={**body, "maturity_year": 2027},
    )
    assert too_late.status_code == 422
    assert "晚于到期年" in too_late.json()["detail"]

    # 负的期末额外回收明确拒绝
    bad_terminal = client.post(
        "/api/reit-valuations/profiles",
        json={
            **body,
            "scenarios": [
                {
                    "name": "退出",
                    "years": [2027, 2028],
                    "cashflows": [1.0, 1.0],
                    "terminal_value": -1.0,
                }
            ],
        },
    )
    assert bad_terminal.status_code == 422
    assert "最后一年额外回收" in bad_terminal.json()["detail"]


def test_stock_and_etf_are_rejected_with_public_reit_message(accounts_env):
    client = _client()
    _login(client, "member", MEMBER_PASSWORD)
    with accounts_env.factory() as db:
        db.add_all(
            [
                Security(
                    market="A",
                    code="600887",
                    symbol="600887.SH",
                    name="伊利股份",
                    industry="食品饮料",
                    sector_template="consumer",
                ),
                Security(
                    market="A",
                    code="561580",
                    symbol="561580.SH",
                    name="某 ETF",
                    industry="ETF",
                    sector_template="general",
                ),
            ]
        )
        db.commit()
        stock_id = db.scalar(select(Security.id).where(Security.code == "600887"))
        etf_id = db.scalar(select(Security.id).where(Security.code == "561580"))
    for label, security_id in (("股票", stock_id), ("ETF", etf_id)):
        for path in ("/api/reit-valuations/profiles", "/api/reit-valuations/calculate"):
            response = client.post(path, json=_profile_body(security_id))
            assert response.status_code == 422, (label, path, response.text)
            detail = response.json()["detail"]
            assert "只支持公募 REIT" in detail, (label, path, detail)
            assert "收费公路" not in detail


# ---------------------------------------------------------------- 非法输入


def test_invalid_inputs_are_rejected_with_clear_errors(accounts_env):
    client = _client()
    _login(client, "member", MEMBER_PASSWORD)
    security = _register_reit_as_owner()

    # 情景年份不递增
    bad_years = client.post(
        "/api/reit-valuations/profiles",
        json=_profile_body(
            security["id"],
            scenarios=[{"name": "中性", "years": [2027, 2027], "cashflows": [1.0, 1.0]}],
        ),
    )
    assert bad_years.status_code == 422
    assert "递增" in bad_years.json()["detail"]

    # 现金流全为非正
    non_positive = client.post(
        "/api/reit-valuations/profiles",
        json=_profile_body(
            security["id"],
            scenarios=[{"name": "中性", "years": [2027, 2028], "cashflows": [0, -1]}],
        ),
    )
    assert non_positive.status_code == 422
    assert "非正" in non_positive.json()["detail"]

    # 折现率区间下限高于上限
    wrong_range = client.post(
        "/api/reit-valuations/profiles",
        json=_profile_body(security["id"], discount_range=[9.0, 7.0]),
    )
    assert wrong_range.status_code == 422
    assert "下限不能高于上限" in wrong_range.json()["detail"]

    # 默认买入价必须大于 0
    bad_price = client.post(
        "/api/reit-valuations/profiles",
        json=_profile_body(security["id"], default_buy_price=0),
    )
    assert bad_price.status_code == 422
    assert "买入价" in bad_price.json()["detail"]

    # 公告来源缺链接
    bad_source = client.post(
        "/api/reit-valuations/profiles",
        json=_profile_body(
            security["id"],
            sources={"scenarios": {"kind": "announcement", "title": "只有标题"}},
        ),
    )
    assert bad_source.status_code == 422
    assert "链接" in bad_source.json()["detail"]

    # 保存时缺必填项：明确说还缺哪几项
    missing = client.post(
        "/api/reit-valuations/profiles",
        json={"security_id": security["id"], "maturity_year": 2031},
    )
    assert missing.status_code == 422
    assert "还缺" in missing.json()["detail"]
    assert "现金流情景" in missing.json()["detail"]

    # 普通股票不能按 REIT 算账
    with accounts_env.factory() as db:
        stock = Security(
            market="A",
            code="600519",
            symbol="600519.SH",
            name="贵州茅台",
            industry="食品饮料",
            sector_template="general",
        )
        db.add(stock)
        db.commit()
        stock_id = stock.id
    not_reit = client.post(
        "/api/reit-valuations/profiles",
        json=_profile_body(stock_id),
    )
    assert not_reit.status_code == 422
    assert "只支持公募 REIT" in not_reit.json()["detail"]
    assert "收费公路" not in not_reit.json()["detail"]

    calc_not_reit = client.post(
        "/api/reit-valuations/calculate",
        json=_profile_body(stock_id),
    )
    assert calc_not_reit.status_code == 422
    assert "只支持公募 REIT" in calc_not_reit.json()["detail"]
    assert "收费公路" not in calc_not_reit.json()["detail"]

    # 未登记为 REIT 的代码不能直接算
    unregistered = client.post(
        "/api/reit-valuations/calculate",
        json={
            "code": "508999",
            "maturity_year": 2031,
            "scenarios": [_neutral_scenario()],
        },
    )
    assert unregistered.status_code == 422
    assert "登记" in unregistered.json()["detail"]

    # 按买入价算不出实际年化也要明确报错，不给假数字
    no_solution = client.post(
        "/api/reit-valuations/calculate",
        json=_profile_body(
            security["id"],
            maturity_year=2031,
            scenarios=[
                {"name": "前正后负", "years": [2027, 2028], "cashflows": [5.0, -10.0]}
            ],
            default_buy_price=10.0,
        ),
    )
    assert no_solution.status_code == 422
    assert "实际年化" in no_solution.json()["detail"]


# ---------------------------------------------------------------- 排除出股票功能


def _panel_for_screen() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "code": ["508001", "600001"],
            "name": ["浙商沪杭甬REIT", "普通公路股"],
            "industry": ["REIT", "公路"],
            "net_cash": [10.0, 20.0],
            "pe_ttm": [9.0, 8.0],
            "pb": [1.0, 1.2],
            "price": [3.65, 10.0],
            "total_yield_pct": [6.0, 5.0],
            "change_pct": [1.0, 0.5],
            "amount": [1e8, 2e8],
            "turnover_pct": [1.0, 2.0],
            "market_cap": [1e9, 2e9],
            "dividend_yield_pct": [5.0, 4.0],
        }
    )


_SCREEN_META = {
    "period": "20260930",
    "window_start": "2025-12-10",
    "window_end": "2026-12-10",
    "generated_at": "2026-12-10 20:00",
    "quoted": 2,
}


def test_reit_excluded_from_screener_and_movers(accounts_env, monkeypatch):
    client = _client()
    _login(client, "member", MEMBER_PASSWORD)
    _register_reit_as_owner()

    panel = (_panel_for_screen(), _SCREEN_META)
    monkeypatch.setattr(web, "current_panel", lambda market="A": panel)
    monkeypatch.setattr(
        web, "panel_state", lambda market="A": {"status": "ready"}
    )

    filtered = client.post(
        "/api/screener/filter",
        json={
            "market": "A",
            "conditions": [{"metric": "pe_ttm", "op": "gt", "value": 0}],
            "sort": "pe_ttm",
            "limit": 50,
        },
    )
    assert filtered.status_code == 200, filtered.text
    codes = [item["code"] for item in filtered.json()["items"]]
    assert "508001" not in codes
    assert "600001" in codes

    movers = client.post(
        "/api/screener/movers",
        json={"market": "A", "list": "gainers", "limit": 10},
    )
    assert movers.status_code == 200, movers.text
    mover_codes = [item["code"] for item in movers.json()["items"]]
    assert "508001" not in mover_codes
    assert "600001" in mover_codes


def test_reit_excluded_from_peers_and_pe_percentile(accounts_env, monkeypatch):
    client = _client()
    _login(client, "member", MEMBER_PASSWORD)
    security = _register_reit_as_owner()

    with accounts_env.factory() as db:
        db.add_all(
            [
                SecurityUniverse(
                    market="A",
                    code="600001",
                    symbol="600001.SH",
                    name="普通公路股",
                    industry="公路",
                    is_active=True,
                ),
                SecurityUniverse(
                    market="A",
                    code="600002",
                    symbol="600002.SH",
                    name="同业股票",
                    industry="公路",
                    is_active=True,
                ),
                Security(
                    market="A",
                    code="600001",
                    symbol="600001.SH",
                    name="普通公路股",
                    industry="公路",
                    sector_template="general",
                ),
                SecurityIndustry(market="A", code="600001", level1="公路"),
                SecurityIndustry(market="A", code="600002", level1="公路"),
                SecurityIndustry(market="A", code="508001", level1="公路"),
                ValuationMetric(
                    market="A",
                    code="600001",
                    pe_percentile_3y=20.0,
                    pb_percentile_3y=10.0,
                    roe_trend_3y=1.0,
                    as_of="2026-12-29",
                ),
                ValuationMetric(
                    market="A",
                    code="508001",
                    pe_percentile_3y=5.0,
                    pb_percentile_3y=5.0,
                    roe_trend_3y=0.0,
                    as_of="2026-12-29",
                ),
            ]
        )
        db.commit()
        regular_id = db.scalar(select(Security.id).where(Security.code == "600001"))
        reit_row = db.get(Security, security["id"])

    # 同业对比：普通股票的同业列表里不会出现 REIT
    session = accounts_env.factory()
    try:
        monkeypatch.setattr(
            security_profile,
            "_peer_candidates",
            lambda db, market, industry, codes: (
                ["508001", "600002"],
                {"600002": {"market_cap": 200.0, "name": "同业股票"}},
                {},
            ),
        )
        monkeypatch.setattr(
            security_profile,
            "_quotes_for",
            lambda market, codes: {
                code: {
                    "name": code,
                    "last_price": 10.0,
                    "market_cap": 100.0,
                }
                for code in codes
            },
        )
        industry_codes = security_profile._industry_codes(
            session, "A", "公路"
        )
        assert "508001" not in industry_codes
        assert "600002" in industry_codes

        regular = session.get(Security, regular_id)
        peers = security_profile._build_peers(session, regular)
        assert "508001" not in [item["code"] for item in peers["items"]]
        assert "600002" in [item["code"] for item in peers["items"]]

        reit_peers = security_profile._build_peers(session, reit_row)
        assert reit_peers["items"] == []
        assert "REIT" in reit_peers["warning"]
    finally:
        session.close()

    # PE 分位：读取时把 REIT 过滤掉
    monkeypatch.setattr(valuation, "SessionLocal", accounts_env.factory)
    frame = valuation.metric_frame("A")
    assert "600001" in frame.index
    assert "508001" not in frame.index

    # 重算时也不会给 REIT 写分位，并清掉库里旧的 REIT 分位行
    with accounts_env.factory() as db:
        db.add(
            ValuationSample(
                market="A",
                code="600001",
                date="2026-12-01",
                pe=10.0,
                pb=1.0,
            )
        )
        db.commit()
        valuation._recompute(db, "A")
        db.commit()
        assert db.get(ValuationMetric, ("A", "508001")) is None
        assert db.get(ValuationMetric, ("A", "600001")) is not None
