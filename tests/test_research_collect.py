"""研究工作台批 2 回归：research_collect 自动收集资料。

覆盖：
- mock 所有数据源（公告、行情、结构化财报、同业、行业、指数）跑完整收集：
  资料进 research_materials，每份带来源、抓取时间、原文链接、sha256 指纹与
  【事实】标记；公告引用全局 documents 的 document_id，同一份不重复下载 / 入库；
- 拿不到的资料（已知无数据源 + 本轮失败的来源）写进 missing_note（【没核到】），
  不塞进资料库；用户手写的 missing_note 行保留；
- 进度逐份可见（research_collect_status），支持暂停，暂停后不再继续抓；
- 跨账号发起 / 查进度 / 暂停一律 404；启动时清理残留 running；
- 不调模型。
"""

from __future__ import annotations

import threading
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from stock_agent import auth, auth_routes, database, research, research_collect, web
from stock_agent.database import (
    AuthUser,
    Base,
    Document,
    JobRun,
    ResearchCollectStatus,
    ResearchMaterial,
    Security,
    SecurityIndustry,
    ensure_schema,
    personal_table_names,
)
from stock_agent.models import MarketSnapshot

OWNER_PASSWORD = "owner-pass-123"
MEMBER_PASSWORD = "member-pass-123"


@pytest.fixture
def collect_env(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'collect.db'}",
        connect_args={"check_same_thread": False},
    )
    ensure_schema(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(research_collect, "SessionLocal", factory)
    monkeypatch.setattr(database, "_test_default_user_id", None)
    monkeypatch.setattr(auth, "auth_enabled", lambda: True)
    auth_routes.reset_login_rate_limit()
    published = datetime(2026, 3, 31, 8, 0)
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
                Security(
                    id=1,
                    market="A",
                    code="600519",
                    symbol="600519.SH",
                    name="贵州茅台",
                    industry="白酒",
                    sector_template="general",
                ),
                Security(
                    id=2,
                    market="HK",
                    code="00700",
                    symbol="00700.HK",
                    name="腾讯控股",
                    industry="未知",
                    sector_template="general",
                ),
                SecurityIndustry(
                    market="A",
                    code="600519",
                    level1="食品饮料",
                    level2="白酒",
                    level3="",
                    source="eastmoney",
                ),
                Document(
                    id=1,
                    security_id=1,
                    doc_type="annual_report",
                    title="贵州茅台 2025 年年度报告",
                    published_at="2026-03-31",
                    source_name="东方财富",
                    source_url="https://example.com/600519-2025.pdf",
                    local_path="/tmp/600519-2025.pdf",
                    sha256="a" * 64,
                    text_content="年度报告正文",
                    fetched_at=published,
                ),
                Document(
                    id=2,
                    security_id=1,
                    doc_type="announcement",
                    title="贵州茅台重大合同公告",
                    published_at="2026-06-01",
                    source_name="东方财富",
                    source_url="https://example.com/600519-contract.pdf",
                    local_path="/tmp/600519-contract.pdf",
                    sha256="b" * 64,
                    text_content="重大合同正文",
                    fetched_at=published,
                ),
                # 例行公告：系统本来就不下载原文，也不算研究资料
                Document(
                    id=3,
                    security_id=1,
                    doc_type="announcement",
                    title="关于召开股东大会的通知",
                    published_at="2026-06-02",
                    source_name="东方财富",
                    source_url="https://example.com/600519-meeting.pdf",
                    fetched_at=published,
                ),
                # 重大公告但没下到原文：不进资料库，要进「还没查到」
                Document(
                    id=4,
                    security_id=1,
                    doc_type="announcement",
                    title="贵州茅台重大合同补充公告",
                    published_at="2026-06-03",
                    source_name="东方财富",
                    source_url="https://example.com/600519-contract-extra.pdf",
                    fetched_at=published,
                ),
            ]
        )
        db.commit()

    settings = SimpleNamespace(document_dir=tmp_path / "documents")
    yield SimpleNamespace(
        engine=engine,
        factory=factory,
        settings=settings,
        tmp_path=tmp_path,
    )
    engine.dispose()


@pytest.fixture
def sources(monkeypatch, collect_env):
    calls: dict[str, list] = {
        "collect": [],
        "market": [],
        "financials": [],
        "peers": [],
        "hk_profiles": [],
        "index": [],
    }

    def fake_collect(session, settings, security, since, on_progress=None):
        calls["collect"].append({"symbol": security.symbol, "since": since})
        if on_progress is not None:
            on_progress(1, 1, "贵州茅台 2025 年年度报告")
        return [], []

    def fake_market(candidate):
        calls["market"].append(candidate.symbol)
        return MarketSnapshot(
            symbol=candidate.symbol,
            name=candidate.name,
            currency="CNY" if candidate.market == "A" else "HKD",
            as_of="2026-12-31",
            last_price=1500.0,
            market_cap=1.8e12,
            total_shares=1.2e9,
            pe_ttm=22.0,
            pb=8.0,
            raw={
                "quote_source": "tencent",
                "history_source": "tencent",
            },
        )

    def fake_market_light(candidate):
        return fake_market(candidate)

    def fake_financials(candidate, last_price=None, total_shares=None):
        calls["financials"].append(candidate.symbol)
        return {
            "source": "东方财富 F10（akshare）",
            "fetched_at": "2026-12-31",
            "annual": [{"period": "2025", "revenue": 1700.0}],
            "latest_period": {"period": "2026Q3"},
            "warnings": [],
            "stale": False,
        }

    def fake_peers(session, security):
        calls["peers"].append(security.symbol)
        return {
            "security": {"code": security.code, "name": security.name},
            "industry": "食品饮料",
            "items": [
                {"code": "000858", "name": "五粮液", "price": 120.0, "market_cap": 4e11}
            ],
            "warning": "",
        }

    def fake_hk_profiles(codes):
        calls["hk_profiles"].append(list(codes))
        return {code: "软件服务" for code in codes}

    def fake_index(session):
        calls["index"].append(True)
        return {
            "generated_at": "2026-12-31T00:00:00+00:00",
            "notes": {},
            "items": [
                {
                    "market": "A",
                    "code": "000001",
                    "name": "上证指数",
                    "official_url": "https://www.csindex.com.cn/#/indices/family/detail?indexCode=000001",
                    "quote": {"status": "ok", "last": 3000.0, "source": "新浪财经"},
                    "returns": {},
                    "weights": {
                        "status": "ok",
                        "source_name": "中证指数官网",
                        "source_url": "https://www.csindex.com.cn/",
                    },
                },
                {
                    "market": "HK",
                    "code": "HSI",
                    "name": "恒生指数",
                    "official_url": "https://www.hsi.com.hk/eng/indexes/all-indexes/hsi",
                    "quote": {"status": "ok", "last": 18000.0, "source": "新浪财经"},
                    "returns": {},
                    "weights": {
                        "status": "ok",
                        "source_name": "恒生指数公司资料表",
                        "source_url": "https://www.hsi.com.hk/",
                    },
                },
            ],
        }

    monkeypatch.setattr(research_collect, "collect_documents", fake_collect)
    monkeypatch.setattr(research_collect, "fetch_market_snapshot", fake_market)
    monkeypatch.setattr(research_collect, "fetch_market_snapshot_light", fake_market_light)
    monkeypatch.setattr(research_collect, "fetch_financials", fake_financials)
    monkeypatch.setattr(research_collect, "security_peers", fake_peers)
    monkeypatch.setattr(research_collect, "hk_company_profiles", fake_hk_profiles)
    monkeypatch.setattr(research_collect, "index_snapshot", fake_index)
    return calls


def _client() -> TestClient:
    return TestClient(web.app, base_url="http://127.0.0.1:8766")


def _login(client: TestClient, username: str, password: str) -> None:
    response = client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text


def _owner_client() -> TestClient:
    client = _client()
    _login(client, "owner", OWNER_PASSWORD)
    return client


def _member_client() -> TestClient:
    client = _client()
    _login(client, "member", MEMBER_PASSWORD)
    return client


def _create_project(client: TestClient, security_id: int = 1) -> dict:
    response = client.post(
        "/api/research/projects", json={"security_id": security_id}
    )
    assert response.status_code == 201, response.text
    return response.json()


def _materials(client: TestClient, project_id: int) -> list[dict]:
    response = client.get(f"/api/research/projects/{project_id}/materials")
    assert response.status_code == 200, response.text
    return response.json()["items"]


def test_collect_status_table_is_created_and_user_owned(collect_env):
    assert "research_collect_status" in personal_table_names()
    columns = {
        c["name"]
        for c in database.inspect(collect_env.engine).get_columns(
            "research_collect_status"
        )
    }
    for name in (
        "project_id",
        "status",
        "step",
        "total",
        "stage",
        "detail",
        "cancel_requested",
        "new_count",
        "skipped_count",
        "missing_count",
    ):
        assert name in columns


def test_full_collect_writes_provenance_materials_and_missing_note(collect_env, sources):
    client = _owner_client()
    project = _create_project(client, 1)
    project_id = project["id"]

    research_collect.run_research_collect_job(
        collect_env.settings, project_id, user_id=1
    )

    items = _materials(client, project_id)
    assert len(items) == 7
    by_title = {item["title"]: item for item in items}

    # 公告 / 定期报告引用全局 documents，不重复下载
    annual = by_title["贵州茅台 2025 年年度报告"]
    assert annual["category"] == "financial_report"
    assert annual["document_id"] == 1
    assert annual["sha256"] == "a" * 64
    assert annual["source"] == "东方财富"
    assert annual["url"] == "https://example.com/600519-2025.pdf"
    assert annual["evidence_level"] == "fact"
    assert annual["evidence_label"] == "事实"
    assert annual["fetched_at"]
    contract = by_title["贵州茅台重大合同公告"]
    assert contract["category"] == "announcement"
    assert contract["document_id"] == 2
    # 例行公告不进资料库；未读到原文的重大公告不进资料库
    assert "关于召开股东大会的通知" not in by_title
    assert "贵州茅台重大合同补充公告" not in by_title

    # 行情 / 结构化财报 / 同业 / 行业 / 指数
    market_item = next(item for item in items if item["category"] == "market")
    assert market_item["source"] == "腾讯行情"
    assert market_item["url"].startswith("https://qt.gtimg.cn/q=")
    financial = by_title["贵州茅台（600519.SH）结构化财报"]
    assert financial["category"] == "financial_report"
    assert financial["source"] == "东方财富 F10（akshare）"
    assert "eastmoney.com" in financial["url"]
    peers = by_title["贵州茅台（600519.SH）同业比较"]
    assert peers["category"] == "industry_peer"
    industry = by_title["贵州茅台（600519.SH）行业归属"]
    assert industry["category"] == "industry_peer"
    detail = client.get(f"/api/research/materials/{industry['id']}").json()
    assert "食品饮料" in detail["content"]
    index_item = by_title["官方指数对照：上证指数（000001）"]
    assert index_item["category"] == "index"
    assert index_item["category_label"] == "指数"
    assert "csindex.com.cn" in index_item["url"]
    assert "恒生指数" not in by_title  # 只取与标的同市场的指数

    # 每份资料都带来源、抓取时间、原文链接、64 位指纹、【事实】标记
    for item in items:
        assert item["source"]
        assert item["url"]
        assert item["fetched_at"]
        assert len(item["sha256"]) == 64
        assert item["evidence_level"] == "fact"
        assert item["user_provided"] is False

    # 已知拿不到的资料 + 本轮失败公告写进 missing_note，格式带【没核到】
    missing_note = client.get(f"/api/research/projects/{project_id}").json()[
        "missing_note"
    ]
    for label in (
        "券商研报原文",
        "新闻正文聚合",
        "车流量、收费标准与财政补贴明细",
        "投资者关系互动问答",
        "审计底稿",
    ):
        assert f"- 【没核到】{label}" in missing_note
    assert "公告原文：1 份未读到原文" in missing_note
    assert "贵州茅台重大合同补充公告" in missing_note

    status = client.get(f"/api/research/projects/{project_id}/collect/status").json()
    assert status["status"] == "success"
    assert status["running"] is False
    assert status["step"] == status["total"] == len(research_collect.STAGES)
    assert status["new_count"] == 7
    assert status["skipped_count"] == 0
    assert status["missing_count"] == 6
    assert status["steps"] == research_collect.STAGE_LABELS
    assert status["started_at"] and status["updated_at"]

    project_after = client.get(f"/api/research/projects/{project_id}").json()
    assert project_after["status"] == "to_research"
    assert project_after["last_researched_at"] is not None
    assert project_after["counts"]["materials"] == 7

    # 后台任务有 job_runs 记录
    with collect_env.factory() as session:
        run = session.scalar(
            select(JobRun).where(JobRun.job_name == f"research_collect:{project_id}")
        )
        assert run is not None
        assert run.status == "success"
        assert "新增 7 份资料" in run.detail


def test_second_collect_skips_existing_materials_without_redownload(
    collect_env, sources
):
    client = _owner_client()
    project_id = _create_project(client, 1)["id"]
    research_collect.run_research_collect_job(
        collect_env.settings, project_id, user_id=1
    )
    first_count = len(_materials(client, project_id))
    assert first_count == 7

    research_collect.run_research_collect_job(
        collect_env.settings, project_id, user_id=1
    )

    items = _materials(client, project_id)
    assert len(items) == first_count
    assert len(sources["collect"]) == 2  # 复用了现有公告收集入口
    with _session_for(collect_env, 1) as session:
        annual_materials = session.scalar(
            select(func.count())
            .select_from(ResearchMaterial)
            .where(
                ResearchMaterial.project_id == project_id,
                ResearchMaterial.document_id == 1,
            )
        )
        assert annual_materials == 1
    status = client.get(f"/api/research/projects/{project_id}/collect/status").json()
    assert status["new_count"] == 0
    assert status["skipped_count"] == 7
    assert status["status"] == "success"


def test_unavailable_sources_go_to_missing_note_instead_of_materials(
    collect_env, sources, monkeypatch
):
    def no_collect(session, settings, security, since, on_progress=None):
        return [], ["公告源取数失败，本轮没有公告材料：boom"]

    def no_market(candidate):
        raise RuntimeError("行情源不可用")

    def no_financials(candidate, last_price=None, total_shares=None):
        raise RuntimeError("财报接口改名")

    def no_peers(session, security):
        return {"items": [], "warning": "同行数据取不到：timeout"}

    def no_hk_profiles(codes):
        return {}

    def no_index(session):
        raise RuntimeError("指数源不可用")

    monkeypatch.setattr(research_collect, "collect_documents", no_collect)
    monkeypatch.setattr(research_collect, "fetch_market_snapshot", no_market)
    monkeypatch.setattr(research_collect, "fetch_market_snapshot_light", no_market)
    monkeypatch.setattr(research_collect, "fetch_financials", no_financials)
    monkeypatch.setattr(research_collect, "security_peers", no_peers)
    monkeypatch.setattr(research_collect, "hk_company_profiles", no_hk_profiles)
    monkeypatch.setattr(research_collect, "index_snapshot", no_index)

    client = _owner_client()
    project_id = _create_project(client, 2)["id"]
    research_collect.run_research_collect_job(
        collect_env.settings, project_id, user_id=1
    )

    assert _materials(client, project_id) == []
    project = client.get(f"/api/research/projects/{project_id}").json()
    note = project["missing_note"]
    for label in (
        "公告抓取",
        "行情快照",
        "结构化财报",
        "同业比较",
        "行业归属",
        "官方指数对照",
    ):
        assert f"- 【没核到】{label}" in note
    status = client.get(f"/api/research/projects/{project_id}/collect/status").json()
    assert status["status"] == "success"
    assert status["new_count"] == 0
    assert status["missing_count"] == 11


def test_empty_announcement_source_is_reported_in_missing_note(collect_env, sources):
    client = _owner_client()
    # 隔离库里 00700 没有预置公告；公告源也没返回任何东西时不能静默，要写进「还没查到」
    project_id = _create_project(client, 2)["id"]
    research_collect.run_research_collect_job(
        collect_env.settings, project_id, user_id=1
    )
    note = client.get(f"/api/research/projects/{project_id}").json()["missing_note"]
    assert "- 【没核到】公告与定期报告：本轮公告源没有返回可入库的公告或定期报告" in note
    assert _materials(client, project_id)


def test_stale_financials_marked_unverified_and_reported(collect_env, sources, monkeypatch):
    def stale_financials(candidate, last_price=None, total_shares=None):
        return {
            "source": "东方财富 F10（akshare）",
            "annual": [{"period": "2025"}],
            "stale": True,
            "warnings": ["本次财报源取数失败"],
        }

    monkeypatch.setattr(research_collect, "fetch_financials", stale_financials)
    client = _owner_client()
    project_id = _create_project(client, 1)["id"]
    research_collect.run_research_collect_job(
        collect_env.settings, project_id, user_id=1
    )
    items = _materials(client, project_id)
    financial = next(item for item in items if "结构化财报" in item["title"])
    assert financial["evidence_level"] == "unverified"
    assert financial["evidence_label"] == "没核到"
    note = client.get(f"/api/research/projects/{project_id}").json()["missing_note"]
    assert "结构化财报：本次源取数失败，仅拿到缓存数据" in note


def test_merge_missing_note_keeps_manual_lines_and_rebuilds_auto_lines():
    existing = "\n".join(
        [
            "我自己补充的说明",
            "- 【没核到】旧的自动行：已经能抓到了",
            "- 另一条手写备注",
        ]
    )
    merged = research_collect.merge_missing_note(
        existing,
        ["- 【没核到】券商研报原文：没有数据源", "- 【没核到】公告原文：1 份未读到原文"],
    )
    lines = merged.splitlines()
    assert "我自己补充的说明" in lines
    assert "- 另一条手写备注" in lines
    assert "旧的自动行" not in merged
    assert "- 【没核到】券商研报原文：没有数据源" in lines
    assert "- 【没核到】公告原文：1 份未读到原文" in lines


def test_collect_progress_records_stages_detail_and_finish(collect_env):
    client = _owner_client()
    project_id = _create_project(client, 1)["id"]
    tracker = research_collect.CollectProgress(project_id, user_id=1)
    tracker.start()
    assert research_collect.read_collect_status(
        _session_for(collect_env, 1), project_id
    )["status"] == "running"

    tracker.advance("announcements", "收集 600519.SH 近四年公告")
    tracker.note("资料入库第 1/7 份：贵州茅台 2025 年年度报告", force=True)
    with _session_for(collect_env, 1) as session:
        state = research_collect.read_collect_status(session, project_id)
    assert state["running"] is True
    assert state["step"] == 1
    assert state["total"] == len(research_collect.STAGES)
    assert state["stage"] == "收集公告与定期报告"
    assert state["detail"] == "资料入库第 1/7 份：贵州茅台 2025 年年度报告"

    tracker.finish("收集完成", new_count=7, skipped_count=0, missing_count=6)
    with _session_for(collect_env, 1) as session:
        state = research_collect.read_collect_status(session, project_id)
    assert state["status"] == "success"
    assert state["running"] is False
    assert state["step"] == state["total"] == len(research_collect.STAGES)
    assert state["new_count"] == 7
    assert state["missing_count"] == 6

    # 再跑一轮失败：如实标 failed，不是静默
    tracker.fail("数据源超时")
    with _session_for(collect_env, 1) as session:
        state = research_collect.read_collect_status(session, project_id)
    assert state["status"] == "failed"
    assert state["detail"] == "数据源超时"


def _session_for(env: SimpleNamespace, user_id: int):
    session = env.factory()
    database.bind_user_scope(session, user_id)
    return session


def test_idle_status_before_any_collect(collect_env):
    client = _owner_client()
    project_id = _create_project(client, 1)["id"]
    status = client.get(f"/api/research/projects/{project_id}/collect/status").json()
    assert status["status"] == "idle"
    assert status["running"] is False
    assert status["step"] == 0
    assert status["total"] == len(research_collect.STAGES)
    assert status["steps"] == research_collect.STAGE_LABELS


def test_cancel_mid_download_stops_further_collection(collect_env, sources, monkeypatch):
    observed: list[str] = []

    def cancelling_collect(session, settings, security, since, on_progress=None):
        assert on_progress is not None
        on_progress(1, 2, "第一份公告")
        observed.append("first")
        with _session_for(collect_env, 1) as other:
            row = other.scalar(select(ResearchCollectStatus))
            assert row is not None
            row.cancel_requested = True
            other.commit()
        # 下一次回报进度时必须立刻抛暂停，不能再抓第二份
        on_progress(2, 2, "第二份公告")
        observed.append("second")
        return [], []

    monkeypatch.setattr(research_collect, "collect_documents", cancelling_collect)
    client = _owner_client()
    project_id = _create_project(client, 1)["id"]
    research_collect.run_research_collect_job(
        collect_env.settings, project_id, user_id=1
    )

    assert observed == ["first"]
    assert _materials(client, project_id) == []
    status = client.get(f"/api/research/projects/{project_id}/collect/status").json()
    assert status["status"] == "cancelled"
    assert status["running"] is False
    assert status["cancelling"] is False
    assert "暂停" in status["detail"]
    with collect_env.factory() as session:
        run = session.scalar(
            select(JobRun).where(JobRun.job_name == f"research_collect:{project_id}")
        )
        assert run.status == "cancelled"


def test_collect_endpoints_start_poll_cancel_and_conflict(collect_env, monkeypatch):
    started = []
    monkeypatch.setattr(
        research_collect,
        "run_research_collect_job",
        lambda *args, **kwargs: started.append(args),
    )
    client = _owner_client()
    project_id = _create_project(client, 1)["id"]

    response = client.post(f"/api/research/projects/{project_id}/collect")
    assert response.status_code == 200, response.text
    assert response.json()["ok"] is True

    status = client.get(f"/api/research/projects/{project_id}/collect/status").json()
    assert status["status"] == "running"
    assert status["running"] is True
    assert status["stage"] == "准备"
    project = client.get(f"/api/research/projects/{project_id}").json()
    assert project["status"] == "collecting"

    # 重复发起要拒绝，不能并发跑两份收集
    duplicate = client.post(f"/api/research/projects/{project_id}/collect")
    assert duplicate.status_code == 409

    cancel = client.post(f"/api/research/projects/{project_id}/collect/cancel")
    assert cancel.status_code == 200
    assert "暂停" in cancel.json()["message"]
    status = client.get(f"/api/research/projects/{project_id}/collect/status").json()
    assert status["status"] == "cancelling"
    assert status["cancelling"] is True
    assert status["running"] is True
    # 重复点暂停幂等
    assert (
        client.post(f"/api/research/projects/{project_id}/collect/cancel").status_code
        == 200
    )


def test_cancel_rejected_when_nothing_running(collect_env):
    client = _owner_client()
    project_id = _create_project(client, 1)["id"]
    response = client.post(f"/api/research/projects/{project_id}/collect/cancel")
    assert response.status_code == 409
    assert "没有进行中" in response.json()["detail"]


def test_collect_endpoints_are_account_isolated(collect_env, monkeypatch):
    monkeypatch.setattr(
        research_collect, "run_research_collect_job", lambda *args, **kwargs: None
    )
    owner = _owner_client()
    project_id = _create_project(owner, 1)["id"]
    member = _member_client()

    assert (
        member.post(f"/api/research/projects/{project_id}/collect").status_code == 404
    )
    assert (
        member.get(f"/api/research/projects/{project_id}/collect/status").status_code
        == 404
    )
    assert (
        member.post(f"/api/research/projects/{project_id}/collect/cancel").status_code
        == 404
    )
    # 主人这边不受影响，仍能发起
    assert owner.post(f"/api/research/projects/{project_id}/collect").status_code == 200


def test_mark_collect_interrupted_clears_running_for_all_accounts(collect_env):
    client_owner = _owner_client()
    project_owner = _create_project(client_owner, 1)["id"]
    client_member = _member_client()
    project_member = _create_project(client_member, 2)["id"]
    research_collect.CollectProgress(project_owner, user_id=1).start()
    research_collect.CollectProgress(project_member, user_id=2).start()

    assert research_collect.mark_collect_interrupted() == 2
    with _session_for(collect_env, 1) as session:
        state = research_collect.read_collect_status(session, project_owner)
    assert state["status"] == "interrupted"
    assert state["running"] is False
    with _session_for(collect_env, 2) as session:
        state = research_collect.read_collect_status(session, project_member)
    assert state["status"] == "interrupted"
    assert state["running"] is False


def test_new_database_creates_collect_status_table(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
    Base.metadata.create_all(engine)
    tables = set(database.inspect(engine).get_table_names())
    assert "research_collect_status" in tables
    engine.dispose()


def _fake_volatile_peers(session, security):
    return {
        "security": {"code": security.code, "name": security.name},
        "industry": "食品饮料",
        "items": [{"code": "000858", "name": "五粮液", "price": 120.0}],
        "warning": "",
    }


def test_restart_collect_after_cancel_works_and_keeps_materials(
    collect_env, sources, monkeypatch
):
    client = _owner_client()
    project_id = _create_project(client, 1)["id"]
    # 先正常收集一轮，留一批已入库资料
    research_collect.run_research_collect_job(
        collect_env.settings, project_id, user_id=1
    )
    before_ids = sorted(item["id"] for item in _materials(client, project_id))
    assert before_ids

    real_run_job = research_collect.run_research_collect_job
    scheduled = []
    monkeypatch.setattr(
        research_collect,
        "run_research_collect_job",
        lambda *args, **kwargs: scheduled.append(args),
    )
    # 模拟旧版本「点过暂停、任务已收尾」的残留状态：cancelled + cancel_requested=True
    tracker = research_collect.CollectProgress(project_id, user_id=1)
    tracker.start()
    tracker.cancel()
    with _session_for(collect_env, 1) as session:
        row = session.scalar(
            select(ResearchCollectStatus).where(
                ResearchCollectStatus.project_id == project_id
            )
        )
        assert row is not None
        row.cancel_requested = True
        session.commit()
    with _session_for(collect_env, 1) as session:
        state = research_collect.read_collect_status(session, project_id)
    assert state["status"] == "cancelled"
    assert state["cancelling"] is False

    # 暂停后再次发起：接口不 500、项目不卡 collecting、任务真正排上、暂停标记清掉
    response = client.post(f"/api/research/projects/{project_id}/collect")
    assert response.status_code == 200, response.text
    assert len(scheduled) == 1
    status = client.get(
        f"/api/research/projects/{project_id}/collect/status"
    ).json()
    assert status["status"] == "running"
    assert status["running"] is True
    assert status["cancelling"] is False
    with _session_for(collect_env, 1) as session:
        row = session.scalar(
            select(ResearchCollectStatus).where(
                ResearchCollectStatus.project_id == project_id
            )
        )
        assert row is not None
        assert row.cancel_requested is False
    project = client.get(f"/api/research/projects/{project_id}").json()
    assert project["status"] == "collecting"

    # 本次任务真正跑起来并完成；原有资料保留，不重复新增
    real_run_job(*scheduled[0])
    status = client.get(
        f"/api/research/projects/{project_id}/collect/status"
    ).json()
    assert status["status"] == "success"
    assert status["running"] is False
    assert status["cancelling"] is False
    assert status["new_count"] == 0
    after_ids = sorted(item["id"] for item in _materials(client, project_id))
    assert after_ids == before_ids
    project = client.get(f"/api/research/projects/{project_id}").json()
    assert project["status"] == "to_research"


def test_concurrent_claim_collect_start_only_one_wins(collect_env):
    project_id = _create_project(_owner_client(), 1)["id"]
    barrier = threading.Barrier(4)
    results = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        try:
            claimed = research_collect.claim_collect_start(project_id, 1)
        except Exception as exc:  # noqa: BLE001 - 记下来让断言报出真实异常
            claimed = f"error:{type(exc).__name__}:{exc}"
        with lock:
            results.append(claimed)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(True) == 1, results
    assert all(value in (True, False) for value in results), results
    with _session_for(collect_env, 1) as session:
        rows = list(session.scalars(select(ResearchCollectStatus)).all())
        assert len(rows) == 1
        assert rows[0].status == "running"
        assert rows[0].cancel_requested is False


def test_collect_endpoint_conflict_does_not_schedule_second_job(
    collect_env, monkeypatch
):
    started = []
    monkeypatch.setattr(
        research_collect,
        "run_research_collect_job",
        lambda *args, **kwargs: started.append(args),
    )
    client = _owner_client()
    project_id = _create_project(client, 1)["id"]
    assert (
        client.post(f"/api/research/projects/{project_id}/collect").status_code
        == 200
    )
    # 已被占用时再次发起：409 且不排第二个后台任务
    response = client.post(f"/api/research/projects/{project_id}/collect")
    assert response.status_code == 409
    assert "正在进行" in response.json()["detail"]
    assert len(started) == 1
    with _session_for(collect_env, 1) as session:
        state = research_collect.read_collect_status(session, project_id)
    assert state["status"] == "running"


def test_missing_note_written_during_collect_is_preserved(
    collect_env, sources, monkeypatch
):
    client = _owner_client()
    project_id = _create_project(client, 1)["id"]

    def peers_after_user_note(session, security):
        # 模拟收集进行中用户在页面上手写了备注（走独立会话提交）
        response = client.put(
            f"/api/research/projects/{project_id}",
            json={"missing_note": "- 用户手写：等年报发布后再复核"},
        )
        assert response.status_code == 200, response.text
        return _fake_volatile_peers(session, security)

    monkeypatch.setattr(research_collect, "security_peers", peers_after_user_note)
    research_collect.run_research_collect_job(
        collect_env.settings, project_id, user_id=1
    )
    note = client.get(f"/api/research/projects/{project_id}").json()[
        "missing_note"
    ]
    assert "- 用户手写：等年报发布后再复核" in note
    assert "- 【没核到】券商研报原文" in note


def test_delete_project_cleans_collect_status_and_new_project_starts_idle(
    collect_env, monkeypatch
):
    monkeypatch.setattr(
        research_collect, "run_research_collect_job", lambda *args, **kwargs: None
    )
    client = _owner_client()
    project_id = _create_project(client, 1)["id"]
    assert (
        client.post(f"/api/research/projects/{project_id}/collect").status_code
        == 200
    )
    with _session_for(collect_env, 1) as session:
        assert (
            research_collect.read_collect_status(session, project_id)["running"]
            is True
        )

    deleted = client.delete(f"/api/research/projects/{project_id}")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted"]["collect_status"] == 1
    with _session_for(collect_env, 1) as session:
        assert list(session.scalars(select(ResearchCollectStatus)).all()) == []

    new_project = _create_project(client, 1)
    assert new_project["id"] == project_id  # SQLite 复用被删掉的主键
    status = client.get(
        f"/api/research/projects/{new_project['id']}/collect/status"
    ).json()
    assert status["status"] == "idle"
    assert status["running"] is False
    assert (
        client.get(f"/api/research/projects/{new_project['id']}").json()["status"]
        == "to_research"
    )


def test_old_collect_job_cannot_write_into_reused_project(
    collect_env, sources, monkeypatch
):
    client = _owner_client()
    project_id = _create_project(client, 1)["id"]
    with _session_for(collect_env, 1) as session:
        project = research.get_project_row(session, project_id)
        token = research_collect.project_token_of(project)

    triggered = {"done": False}

    def peers_deleting_project(session, security):
        if not triggered["done"]:
            triggered["done"] = True
            assert (
                client.delete(f"/api/research/projects/{project_id}").status_code
                == 200
            )
            recreated = client.post(
                "/api/research/projects", json={"security_id": 2}
            )
            assert recreated.status_code == 201, recreated.text
            assert recreated.json()["id"] == project_id  # 主键被新项目复用
        return _fake_volatile_peers(session, security)

    monkeypatch.setattr(
        research_collect, "security_peers", peers_deleting_project
    )
    research_collect.run_research_collect_job(
        collect_env.settings,
        project_id,
        user_id=1,
        project_token=token,
    )
    assert triggered["done"] is True
    # 旧任务不能把资料写进复用同 id 的新项目，也不能改它的状态 / 进度
    assert _materials(client, project_id) == []
    new_project = client.get(f"/api/research/projects/{project_id}").json()
    assert new_project["status"] == "to_research"
    status = client.get(
        f"/api/research/projects/{project_id}/collect/status"
    ).json()
    assert status["status"] == "idle"
    assert status["running"] is False
    with collect_env.factory() as session:
        runs = list(
            session.scalars(
                select(JobRun).where(
                    JobRun.job_name == f"research_collect:{project_id}"
                )
            ).all()
        )
        assert runs
        assert runs[-1].status == "cancelled"
        assert "删除" in (runs[-1].detail or "")


def test_volatile_materials_refresh_in_place_on_second_collect(
    collect_env, sources, monkeypatch
):
    client = _owner_client()
    project_id = _create_project(client, 1)["id"]
    research_collect.run_research_collect_job(
        collect_env.settings, project_id, user_id=1
    )
    first_items = _materials(client, project_id)
    assert len(first_items) == 7
    first_by_title = {item["title"]: item for item in first_items}
    market_before = next(
        item for item in first_items if item["category"] == "market"
    )
    annual_before = first_by_title["贵州茅台 2025 年年度报告"]
    volatile_before = {
        title: first_by_title[title]
        for title in (
            "贵州茅台（600519.SH）结构化财报",
            "贵州茅台（600519.SH）同业比较",
            "官方指数对照：上证指数（000001）",
        )
    }

    def new_market(candidate):
        return MarketSnapshot(
            symbol=candidate.symbol,
            name=candidate.name,
            currency="CNY",
            as_of="2027-01-04",
            last_price=1610.0,
            market_cap=1.9e12,
            total_shares=1.2e9,
            pe_ttm=23.0,
            pb=8.4,
            raw={"quote_source": "tencent", "history_source": "tencent"},
        )

    def new_light(candidate):
        return new_market(candidate)

    def new_financials(candidate, last_price=None, total_shares=None):
        return {
            "source": "东方财富 F10（akshare）",
            "fetched_at": "2027-01-04",
            "annual": [{"period": "2026", "revenue": 1800.0}],
            "latest_period": {"period": "2026Q3"},
            "warnings": [],
            "stale": False,
        }

    def new_peers(session, security):
        return {
            "security": {"code": security.code, "name": security.name},
            "industry": "食品饮料",
            "items": [{"code": "000858", "name": "五粮液", "price": 130.0}],
            "warning": "",
        }

    def new_index(session):
        return {
            "generated_at": "2027-01-04T00:00:00+00:00",
            "notes": {},
            "items": [
                {
                    "market": "A",
                    "code": "000001",
                    "name": "上证指数",
                    "official_url": "https://www.csindex.com.cn/#/indices/family/detail?indexCode=000001",
                    "quote": {"status": "ok", "last": 3100.0, "source": "新浪财经"},
                    "returns": {},
                    "weights": {
                        "status": "ok",
                        "source_name": "中证指数官网",
                        "source_url": "https://www.csindex.com.cn/",
                    },
                }
            ],
        }

    monkeypatch.setattr(research_collect, "fetch_market_snapshot", new_market)
    monkeypatch.setattr(research_collect, "fetch_market_snapshot_light", new_light)
    monkeypatch.setattr(research_collect, "fetch_financials", new_financials)
    monkeypatch.setattr(research_collect, "security_peers", new_peers)
    monkeypatch.setattr(research_collect, "index_snapshot", new_index)
    research_collect.run_research_collect_job(
        collect_env.settings, project_id, user_id=1
    )

    items = _materials(client, project_id)
    assert len(items) == 7  # 不新增重复条目
    after_by_title = {item["title"]: item for item in items}
    market_after = next(item for item in items if item["category"] == "market")
    assert market_after["id"] == market_before["id"]
    assert market_after["sha256"] != market_before["sha256"]
    assert market_after["fetched_at"] != market_before["fetched_at"]
    market_detail = client.get(
        f"/api/research/materials/{market_after['id']}"
    ).json()
    assert "1610" in market_detail["content"]
    assert "2027-01-04" in market_detail["content"]
    for title, before in volatile_before.items():
        after = after_by_title[title]
        assert after["id"] == before["id"], title
        assert after["sha256"] != before["sha256"], title
        assert after["fetched_at"] != before["fetched_at"], title
    financial_detail = client.get(
        "/api/research/materials/"
        f"{after_by_title['贵州茅台（600519.SH）结构化财报']['id']}"
    ).json()
    assert "1800" in financial_detail["content"]
    # 公告 / 定期报告这类不变内容仍按 document_id / sha256 去重，原条目原封不动
    annual_after = after_by_title["贵州茅台 2025 年年度报告"]
    assert annual_after["id"] == annual_before["id"]
    assert annual_after["sha256"] == annual_before["sha256"]
    assert annual_after["fetched_at"] == annual_before["fetched_at"]
    status = client.get(
        f"/api/research/projects/{project_id}/collect/status"
    ).json()
    assert status["new_count"] == 0
    assert status["skipped_count"] == 7
