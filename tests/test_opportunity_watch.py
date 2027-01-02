"""关注股票池与每天 08:00/17:00 机会邮件第二板块回归。

覆盖：
- 关注池合并：主人自选（active）+ 最新持仓 + 分析员关注清单 JSON，按 market+code 去重、
  记录来源标签；持仓不输出股数 / 成本 / 金额；文件缺失 / 格式错优雅降级；
- 三类触发：新命中 L1 规则（走 composer / 真实流水线 + 30 天去重）、进入关注区间
  （分析员结构化 trigger：价格 / PE-PB 分位；未给 trigger 时默认 PE/PB 分位从 >20% 降到
  ≤20% 的固定规则）、新变化（新公告 / 估值分位 ≥10 个百分点 / 价格 ≥10% / 新增关注）；
- 首次上线基线不整池群发；7 天冷却 / 同股同规则 30 天去重 / 同封合并去重；
- 每封 ≤10 条、新机会优先、剩余位置给关注更新、超出留待下一轮不丢不重；
- 邮件两板块模板字段（标的 / 关注来源 / 更新类型 / 关注更新原因 / 关键数字 / 依据出处 /
  已知风险 / 系统链接 / 不构成投资建议）；预算闸门与缓存/账本沿用；开关关闭安静；账号隔离。
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import (
    database,
    mail_channel,
    opportunity_mail,
    opportunity_pipeline,
    opportunity_watch,
)
from stock_agent.config import Settings
from stock_agent.daily_screen import RULE_BY_KEY
from stock_agent.database import (
    AuthUser,
    Base,
    DailyScreenHit,
    Document,
    HKMarketSnapshot,
    OpportunityMailItem,
    OpportunityMailRun,
    OpportunityModelCache,
    OpportunityWatchEvent,
    PositionSnapshot,
    RangeUsage,
    Security,
    TodoFeedback,
    ValuationMetric,
    Watchlist,
    get_user_setting,
    set_user_setting,
    user_scoped_session,
)

NOW = datetime(2027, 1, 2, 6, 0, tzinfo=UTC)  # 北京时间 14:00


def _factory() -> sessionmaker:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _settings(tmp_path, **overrides) -> Settings:
    base_dir = tmp_path if isinstance(tmp_path, Path) else Path("/tmp/opportunity-watch-test")
    base = replace(
        Settings(),
        alert_mail_env_file=base_dir / "alert-mail.env",
        opportunity_daily_fuel_budget=14285,
        app_base_url="https://example.test/stock-agent",
        opportunity_fast_model="fast-test-model",
        opportunity_strong_model="strong-test-model",
        opportunity_llm_timeout_seconds=5,
        opportunity_cache_enabled=True,
        opportunity_cache_ttl_hours=168,
        opportunity_cache_failure_ttl_minutes=360,
        opportunity_fuel_per_1k_tokens=1.0,
        opportunity_live_announcements=False,
        opportunity_announcement_lookback_days=120,
        opportunity_watchlist_file=base_dir / "opportunity_watchlist.json",
    )
    return replace(base, **overrides)


def _security(
    db,
    *,
    market: str = "A",
    code: str = "600519",
    name: str = "贵州茅台",
    industry: str = "白酒",
) -> Security:
    row = Security(
        market=market,
        code=code,
        symbol=f"{code}.{market}",
        name=name,
        industry=industry,
        sector_template="general",
    )
    db.add(row)
    db.commit()
    return row


def _watch(db, security_id: int, *, active: bool = True) -> Watchlist:
    row = Watchlist(security_id=security_id, thesis_note="", active=active)
    db.add(row)
    db.commit()
    return row


def _position(
    db,
    *,
    market: str = "A",
    code: str = "600519",
    name: str = "贵州茅台",
    shares: float = 12345.0,
    cost_price: float = 98.76,
    market_value: float = 555555.0,
    as_of: str = "2027-01-01",
) -> PositionSnapshot:
    row = PositionSnapshot(
        market=market,
        code=code,
        name=name,
        shares=shares,
        cost_price=cost_price,
        market_value=market_value,
        as_of=as_of,
        source="broker",
    )
    db.add(row)
    db.commit()
    return row


def _hit(
    db,
    *,
    market: str = "A",
    code: str = "600519",
    name: str = "贵州茅台",
    rule: str = "dividend",
    scan_date: str = "2027-01-01",
    rank: int = 1,
    snapshot: dict | None = None,
) -> DailyScreenHit:
    values = dict(snapshot or {"pe_ttm": 10.0, "dividend_yield_pct": 4.5, "price": 20.0})
    row = DailyScreenHit(
        scan_date=scan_date,
        rule=rule,
        market=market,
        code=code,
        name=name,
        industry="白酒",
        rank=rank,
        snapshot_json=json.dumps(values, ensure_ascii=False),
        notes_json="[]",
    )
    db.add(row)
    db.commit()
    return row


def _analyst_file(tmp_path: Path, data) -> Path:
    path = tmp_path / "opportunity_watchlist.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _baseline(
    db,
    *,
    market: str = "A",
    code: str = "600519",
    name: str = "贵州茅台",
    detail: dict | None = None,
) -> OpportunityWatchEvent:
    row = OpportunityWatchEvent(
        market=market,
        code=code,
        name=name,
        event_key=opportunity_watch.BASELINE_EVENT_KEY,
        event_type="baseline",
        status="baseline",
        sources_json="[]",
        detail_json=json.dumps(detail or {}, ensure_ascii=False),
    )
    db.add(row)
    set_user_setting(db, opportunity_watch.BASELINE_KEY, NOW.isoformat())
    db.commit()
    return row


def _fake_sender(sent: list[tuple[str, str]]):
    def send(subject: str, body: str):
        sent.append((subject, body))
        return mail_channel.MailResult(True, "邮件已提交 SMTP", "smtp=250 OK")

    return send


def _pass_through_composer():
    def compose(_db, candidates, _settings, _now):
        items = [dict(item) for item in candidates or []]
        return {
            "items": items,
            "report": {"status": "ok" if items else "no_opportunity"},
            "reason": "测试 composer 通过",
        }

    return compose


def _valid_source() -> dict[str, str]:
    return {
        "title": "每日规则筛 L1 daily_screen_hits 快照",
        "date": "2027-01-01",
        "publisher": "每日规则筛 L1",
    }


class _FakeModelClient(opportunity_pipeline.ModelClient):
    def __init__(self, usage: dict | None = None):
        self.calls: list[dict] = []
        self.usage = dict(
            usage or {"prompt_tokens": 50, "completion_tokens": 50, "total_tokens": 100}
        )

    def complete(self, *, layer, model, system, user, max_tokens):
        self.calls.append({"layer": layer, "model": model, "max_tokens": max_tokens})
        data = json.loads(user)
        source = _valid_source()
        if layer == "L2":
            content = {"decision": "continue", "red_flags": [], "summary": "无明显硬伤"}
        elif layer == "L3":
            content = {
                "verdict": "pass",
                "issues": [],
                "sources": [source],
                "data_gaps": [],
                "summary": "数字一致",
            }
        elif layer == "valuation":
            content = {
                "valuable": True,
                "summary": "按原始指标判断估值处于合理区间",
                "key_assumptions": [
                    {"assumption": "盈利与分红维持当前水平", "basis": "原始快照", "source": source}
                ],
                "evidence": [{"fact": "PE 与股息率来自原始快照", "source": source}],
                "missing_data": [],
                "uncertainty": "medium",
            }
        elif layer == "L4":
            content = {
                "items": [
                    {
                        "market": item["market"],
                        "code": item["code"],
                        "basis": "每日规则筛 L1 数据来源与公告摘录；关注来源已核对",
                        "risks": ["高股息可能来自股价下跌，需核对可持续性"],
                        "valuation": "估值参考：按原始指标判断处于合理区间",
                        "verification": "独立核查未发现带出处的反证",
                    }
                    for item in data["items"]
                ]
            }
        else:
            raise AssertionError(layer)
        return opportunity_pipeline.ModelCallResult(
            ok=True,
            content=json.dumps(content, ensure_ascii=False),
            usage=dict(self.usage),
            model=model,
            latency_ms=2,
        )


# ---------------------------------------------------------------- 关注池合并


def test_watch_pool_merges_watchlist_positions_and_analyst_with_dedup_and_labels(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    with factory() as db:
        maotai = _security(db, code="600519", name="贵州茅台")
        pingan = _security(db, code="000001", name="平安银行")
        _watch(db, maotai.id)
        _watch(db, pingan.id)
        inactive = _security(db, code="600000", name="浦发银行")
        _watch(db, inactive.id, active=False)  # inactive 不应计入
        _position(db, code="600519", name="贵州茅台", as_of="2026-12-30")
        _position(db, code="600519", name="贵州茅台", as_of="2027-01-01")
        _position(db, code="000001", name="平安银行", as_of="2027-01-01")
        _analyst_file(
            tmp_path,
            {
                "items": [
                    {"market": "A", "code": "600519", "name": "贵州茅台", "tier": "首选"},
                    {"market": "A", "code": "1", "name": "平安银行", "tier": "观察池"},
                    {
                        "market": "HK",
                        "code": "700",
                        "name": "腾讯控股",
                        "tier": "同花顺自选",
                        "watch_note": "等待回到区间",
                        "trigger": {"price_max": 300},
                    },
                    {"market": "A", "code": "", "name": "坏条目"},
                ]
            },
        )
        pool = opportunity_watch.build_watch_pool(db, settings)
        assert pool["summary"]["total"] == 3
        members = {(m["market"], m["code"]): m for m in pool["members"]}
        assert set(members) == {("A", "600519"), ("A", "000001"), ("HK", "00700")}
        assert members[("A", "600519")]["sources"] == ["自选", "持仓", "首选"]
        assert members[("A", "000001")]["sources"] == ["自选", "持仓", "观察池"]
        assert members[("HK", "00700")]["sources"] == ["同花顺自选"]
        assert members[("HK", "00700")]["name"] == "腾讯控股"
        assert members[("HK", "00700")]["trigger"] == {"price_max": 300.0}
        assert members[("HK", "00700")]["notes"] == ["等待回到区间"]
        assert pool["summary"]["from_watchlist"] == 2
        assert pool["summary"]["from_positions"] == 2
        assert pool["summary"]["from_analyst"] == 3
        assert pool["summary"]["analyst_file"]["loaded"] is True
        assert pool["summary"]["analyst_file"]["skipped"] == 1
        serialized = json.dumps(pool, ensure_ascii=False, default=str)
        for secret_field in ("shares", "cost_price", "market_value", "12345", "98.76", "555555"):
            assert secret_field not in serialized


def test_watchlist_file_missing_or_invalid_degrades_gracefully(tmp_path, caplog):
    factory = _factory()
    settings = _settings(tmp_path)
    with factory() as db:
        security = _security(db)
        _watch(db, security.id)
        missing = opportunity_watch.build_watch_pool(db, settings)
        assert missing["summary"]["total"] == 1
        assert missing["summary"]["analyst_file"]["exists"] is False
        assert "不存在" in missing["summary"]["analyst_file"]["error"]

        path = tmp_path / "opportunity_watchlist.json"
        path.write_text("{bad json", encoding="utf-8")
        with caplog.at_level("WARNING"):
            broken = opportunity_watch.build_watch_pool(db, settings)
        assert broken["summary"]["total"] == 1
        assert "解析失败" in broken["summary"]["analyst_file"]["error"]
        assert any("分析员关注清单解析失败" in record.message for record in caplog.records)

        path.write_text('{"foo": "bar"}', encoding="utf-8")
        wrong = opportunity_watch.build_watch_pool(db, settings)
        assert wrong["summary"]["total"] == 1
        assert "格式无效" in wrong["summary"]["analyst_file"]["error"]

        path.write_text('[{"market": "A"}]', encoding="utf-8")
        empty = opportunity_watch.build_watch_pool(db, settings)
        assert empty["summary"]["total"] == 1
        assert empty["summary"]["analyst_file"]["loaded"] is True
        assert empty["summary"]["analyst_file"]["count"] == 0
        assert "均缺" in empty["summary"]["analyst_file"]["error"]


def test_analyst_trigger_normalization_supports_text_and_ranges():
    assert opportunity_watch.normalize_trigger("价格≤12.5 元") == {"price_max": 12.5}
    assert opportunity_watch.normalize_trigger("价格 10-12 元") == {
        "price_min": 10.0,
        "price_max": 12.0,
    }
    assert opportunity_watch.normalize_trigger("PE 三年分位≤20%") == {
        "pe_percentile_max": 20.0
    }
    assert opportunity_watch.normalize_trigger({"unknown_key": 1}) == {}
    assert opportunity_watch.normalize_trigger({"price_range": [10, 12], "pb_max": 1}) == {
        "price_min": 10.0,
        "price_max": 12.0,
        "pb_max": 1.0,
    }


def test_analyst_list_english_tiers_and_numeric_trigger_price(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    _analyst_file(
        tmp_path,
        [
            {
                "market": "HK",
                "code": "2601",
                "name": "中国太保",
                "tier": "preferred",
                "trigger_price_10pct_hkd": 50.8,
                "trigger": "现价 27.56 已≤10%要求回报关注价 50.8 港元",
            },
            {"market": "A", "code": "600519", "name": "贵州茅台", "tier": "secondary"},
            {"market": "A", "code": "600000", "name": "浦发银行", "tier": "watch_pool"},
            {
                "market": "A",
                "code": "000333",
                "name": "美的集团",
                "tier": "watchlist",
                "group": "自选",
            },
            {
                "market": "HK",
                "code": "01113",
                "name": "长实集团",
                "tier": "holding",
                "group": "持仓",
            },
        ],
    )
    with factory() as db:
        pool = opportunity_watch.build_watch_pool(db, settings)
        members = {(m["market"], m["code"]): m for m in pool["members"]}
        assert members[("HK", "02601")]["sources"] == ["首选"]
        assert members[("HK", "02601")]["trigger"] == {"price_max": 50.8}
        assert members[("A", "600519")]["sources"] == ["次选"]
        assert members[("A", "600000")]["sources"] == ["观察池"]
        assert members[("A", "000333")]["sources"] == ["同花顺自选"]
        assert members[("HK", "01113")]["sources"] == ["同花顺持仓"]


# ---------------------------------------------------------------- 新命中规则


def test_watch_rule_hit_goes_through_composer_dedups_30_days_and_renders(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    sent: list[tuple[str, str]] = []
    composer_calls: list[list[dict]] = []
    with factory() as db:
        maotai = _security(db, code="600519", name="贵州茅台")
        _watch(db, maotai.id)
        for index in range(1, 11):
            _hit(db, code=f"60{index:04d}", name=f"新票{index}", rule="dividend", rank=index)
        _hit(db, code="600519", name="贵州茅台", rule="dividend", rank=11)

        def composer(_db, items, _settings, _now):
            composer_calls.append([dict(item) for item in items])
            if items and items[0].get("section") == "watch":
                enriched = []
                for item in items:
                    copy = dict(item)
                    copy["verification"] = "关注规则独立核查通过"
                    copy["valuation"] = "估值参考：按原始指标处于合理区间"
                    enriched.append(copy)
                return {
                    "items": enriched,
                    "report": {"status": "ok"},
                    "reason": "关注规则核查通过",
                }
            return {
                "items": [],
                "report": {"status": "no_opportunity"},
                "reason": "本轮新机会未通过示例核查",
            }

        opportunity_mail.set_enabled(db, True)
        first = opportunity_mail.run_opportunity_check(
            db, settings, composer=composer, sender=_fake_sender(sent), now=NOW
        )
        assert first["status"] == "sent"
        assert first["sent"] == 1
        assert first["watch_sent"] == 1
        assert first["opportunity_sent"] == 0
        assert len(composer_calls) == 2
        watch_call = composer_calls[1]
        assert len(watch_call) == 1
        item = watch_call[0]
        assert item["section"] == "watch"
        assert item["code"] == "600519"
        assert item["watch_reasons"] == ["新命中红利·条件一"]
        assert item["watch_sources"] == ["自选"]
        subject, body = sent[0]
        assert subject == "机会邮件：1 条（2027-01-02）"
        for marker in (
            "一、新筛出的机会（0 条）",
            "二、关注中的股票更新（1 条）",
            "【标的】贵州茅台（600519 · A 股）",
            "【关注来源】自选",
            "【更新类型】新命中规则",
            "【关注更新原因】新命中红利·条件一",
            "【关键数字】PE(TTM) 10.00；股息率 4.50%；现价 20.00",
            "【依据出处】",
            "【独立核查】关注规则独立核查通过",
            "【估值参考】",
            "【已知风险】",
            f"【系统链接】https://example.test/stock-agent/security/{maotai.id}",
            "不构成投资建议",
        ):
            assert marker in body, marker
        items = db.scalars(select(OpportunityMailItem)).all()
        assert len(items) == 1
        assert items[0].rule == "dividend"
        event = db.scalar(
            select(OpportunityWatchEvent).where(OpportunityWatchEvent.event_key == "rule:dividend")
        )
        assert event is not None and event.status == "notified"
        assert event.event_type == "rule_hit"

        # 第二轮：同一 (股票, 规则) 30 天内不再作为关注更新发（同轮 / 跨轮不重复）
        second = opportunity_mail.run_opportunity_check(
            db, settings, composer=composer, sender=_fake_sender(sent), now=NOW
        )
        assert second["status"] == "no_opportunity"
        assert second["sent"] == 0
        assert len(sent) == 1
        assert all(call and call[0].get("section") != "watch" for call in composer_calls[2:])

        # 31 天后同规则重新可选
        later = NOW + timedelta(days=31)
        third = opportunity_mail.run_opportunity_check(
            db, settings, composer=composer, sender=_fake_sender(sent), now=later
        )
        assert third["status"] == "sent"
        assert third["watch_sent"] == 1
        assert len(sent) == 2


def test_watch_rule_hit_uses_real_pipeline_budget_cache_and_ledger(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    sent: list[tuple[str, str]] = []
    client = _FakeModelClient()
    with factory() as db:
        maotai = _security(db, code="600519", name="贵州茅台")
        _watch(db, maotai.id)
        for index in range(1, 11):
            _hit(db, code=f"60{index:04d}", name=f"新票{index}", rule="dividend", rank=index)
        _hit(db, code="600519", name="贵州茅台", rule="dividend", rank=11)

        def composer(db, items, settings, now):
            if items and items[0].get("section") == "watch":
                return opportunity_pipeline.run_opportunity_pipeline(
                    db,
                    items,
                    settings,
                    now,
                    client=client,
                    announcement_provider=lambda *_args: [],
                )
            return {
                "items": [],
                "report": {"status": "no_opportunity"},
                "reason": "本轮新机会走别的分支",
            }

        opportunity_mail.set_enabled(db, True)
        result = opportunity_mail.run_opportunity_check(
            db, settings, composer=composer, sender=_fake_sender(sent), now=NOW
        )
        assert result["status"] == "sent"
        assert result["sent"] == 1
        assert result["watch_sent"] == 1
        assert [call["layer"] for call in client.calls] == ["L2", "L3", "valuation", "L4"]
        usage = {row.layer: row for row in db.scalars(select(RangeUsage)).all()}
        assert set(usage) == {"L2", "L3", "valuation", "L4"}
        assert all(row.calls == 1 and row.total_tokens == 100 for row in usage.values())
        assert sum(row.fuel_units for row in usage.values()) == 4
        cache_rows = db.scalars(select(OpportunityModelCache)).all()
        assert len(cache_rows) == 4
        subject, body = sent[0]
        for marker in (
            "二、关注中的股票更新（1 条）",
            "【关注更新原因】新命中红利·条件一",
            "【独立核查】独立核查未发现带出处的反证",
            "【估值参考】估值参考：按原始指标判断处于合理区间",
            "不构成投资建议",
        ):
            assert marker in body, marker
        run = db.scalars(select(OpportunityMailRun)).all()[-1]
        detail = json.loads(run.detail_json)
        assert detail["watch_pipeline"]["status"] == "ok"
        assert detail["watch"]["rule_sent"] == 1


def test_watch_pipeline_budget_gate_stops_and_degrades_without_sending(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path, opportunity_daily_fuel_budget=2)
    sent: list[tuple[str, str]] = []
    client = _FakeModelClient()
    with factory() as db:
        maotai = _security(db, code="600519", name="贵州茅台")
        _watch(db, maotai.id)
        for index in range(1, 11):
            _hit(db, code=f"60{index:04d}", name=f"新票{index}", rule="dividend", rank=index)
        _hit(db, code="600519", name="贵州茅台", rule="dividend", rank=11)

        def composer(db, items, settings, now):
            if items and items[0].get("section") == "watch":
                return opportunity_pipeline.run_opportunity_pipeline(
                    db,
                    items,
                    settings,
                    now,
                    client=client,
                    announcement_provider=lambda *_args: [],
                )
            return {
                "items": [],
                "report": {"status": "no_opportunity"},
                "reason": "本轮新机会走别的分支",
            }

        opportunity_mail.set_enabled(db, True)
        result = opportunity_mail.run_opportunity_check(
            db, settings, composer=composer, sender=_fake_sender(sent), now=NOW
        )
        assert result["status"] == "degraded_budget_exceeded"
        assert result["sent"] == 0
        assert sent == []
        # L2 预估/实收各 1 燃料值，进入 L3 前预估 3 被预算 2 拦下
        assert [call["layer"] for call in client.calls] == ["L2"]
        run = db.scalars(select(OpportunityMailRun)).all()[-1]
        assert run.status == "degraded_budget_exceeded"
        detail = json.loads(run.detail_json)
        assert detail["watch_pipeline"]["status"] == "degraded_budget"
        assert db.scalars(select(OpportunityMailItem)).all() == []
        rule_event = db.scalar(
            select(OpportunityWatchEvent).where(
                OpportunityWatchEvent.event_key == "rule:dividend"
            )
        )
        assert rule_event is None


# ---------------------------------------------------------------- 进入关注区间


def test_explicit_trigger_price_and_percentile_hit_and_not_hit(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    _analyst_file(
        tmp_path,
        {
            "items": [
                {
                    "market": "HK",
                    "code": "00700",
                    "name": "腾讯控股",
                    "tier": "首选",
                    "trigger": {"price_max": 320},
                },
                {
                    "market": "HK",
                    "code": "00005",
                    "name": "汇丰控股",
                    "tier": "次选",
                    "trigger": {"price_max": 50},
                },
                {
                    "market": "A",
                    "code": "600000",
                    "name": "浦发银行",
                    "tier": "观察池",
                    "trigger": {"pe_percentile_max": 20},
                },
                {
                    "market": "A",
                    "code": "600001",
                    "name": "邯郸钢铁",
                    "tier": "观察池",
                    "trigger": {"pe_percentile_max": 20},
                },
            ]
        },
    )
    with factory() as db:
        tencent = _security(db, market="HK", code="00700", name="腾讯控股", industry="互联网")
        pudong = _security(db, code="600000", name="浦发银行", industry="银行")
        db.add_all(
            [
                HKMarketSnapshot(code="00700", trade_date="2027-01-02", price=300.0),
                HKMarketSnapshot(code="00005", trade_date="2027-01-02", price=60.0),
                ValuationMetric(
                    market="A",
                    code="600000",
                    pe_now=5.0,
                    pb_now=0.6,
                    pe_percentile_3y=15.0,
                    pb_percentile_3y=40.0,
                    as_of="2027-01-01",
                ),
                ValuationMetric(
                    market="A",
                    code="600001",
                    pe_now=20.0,
                    pb_now=1.5,
                    pe_percentile_3y=35.0,
                    pb_percentile_3y=40.0,
                    as_of="2027-01-01",
                ),
            ]
        )
        db.commit()
        result = opportunity_watch.evaluate_watch_pool(
            db, settings, now=NOW, pool=opportunity_watch.build_watch_pool(db, settings)
        )
        assert result["baseline_mode"] is True
        updates = {u["member"]["code"]: u for u in result["updates"]}
        assert set(updates) == {"00700", "600000"}
        assert "进入关注区间" in updates["00700"]["reasons"][0]
        assert "价格≤320.00 元" in updates["00700"]["reasons"][0]
        assert "当前 300.00 元" in updates["00700"]["reasons"][0]
        assert updates["00700"]["rule"] == "watch_range"
        assert updates["00700"]["rule_label"] == "进入关注区间"
        assert "PE 三年分位≤20.0%" in updates["600000"]["reasons"][0]
        assert "当前 15.0%" in updates["600000"]["reasons"][0]
        assert "00005" not in updates and "600001" not in updates

        # 发送后进入 7 天冷却；同条件再次满足不重复提醒；8 天后可再次提醒
        sent: list[tuple[str, str]] = []
        opportunity_mail.set_enabled(db, True)
        first = opportunity_mail.run_opportunity_check(
            db, settings, composer=None, sender=_fake_sender(sent), now=NOW
        )
        assert first["status"] == "sent"
        assert first["sent"] == 2
        assert first["watch_sent"] == 2
        body = sent[0][1]
        assert "二、关注中的股票更新（2 条）" in body
        assert "【关注更新原因】进入关注区间：价格≤320.00 元（当前 300.00 元）" in body
        assert f"【系统链接】https://example.test/stock-agent/security/{tencent.id}" in body
        assert f"【系统链接】https://example.test/stock-agent/security/{pudong.id}" in body
        assert "不构成投资建议" in body
        notified = db.scalars(
            select(OpportunityWatchEvent).where(
                OpportunityWatchEvent.event_type == "watch_range"
            )
        ).all()
        assert len(notified) == 2
        again = opportunity_mail.run_opportunity_check(
            db, settings, composer=None, sender=_fake_sender(sent), now=NOW + timedelta(days=1)
        )
        assert again["status"] == "no_hits"
        later = opportunity_mail.run_opportunity_check(
            db, settings, composer=None, sender=_fake_sender(sent), now=NOW + timedelta(days=8)
        )
        assert later["status"] == "sent"
        assert later["sent"] == 2


def test_default_range_transition_requires_baseline_and_never_fires_first_build(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    with factory() as db:
        security = _security(db)
        _watch(db, security.id)
        db.add(
            ValuationMetric(
                market="A",
                code="600519",
                pe_now=5.0,
                pb_now=0.8,
                pe_percentile_3y=15.0,
                pb_percentile_3y=40.0,
                as_of="2026-12-31",
            )
        )
        db.commit()
        # 首次建池：不触发默认分位区间，只建立基线
        first = opportunity_watch.evaluate_watch_pool(db, settings, now=NOW)
        assert first["baseline_mode"] is True
        assert first["updates"] == []
        opportunity_watch.update_baselines(db, first, set(), now=NOW)
        row = db.scalar(
            select(OpportunityWatchEvent).where(
                OpportunityWatchEvent.event_key == opportunity_watch.BASELINE_EVENT_KEY
            )
        )
        assert row is not None
        assert json.loads(row.detail_json)["pe_pct"] == 15.0
        assert get_user_setting(db, opportunity_watch.BASELINE_KEY) is not None

        # 首次之后仍在低位：不是「进入」区间，不触发
        still_low = opportunity_watch.evaluate_watch_pool(db, settings, now=NOW)
        assert still_low["baseline_mode"] is False
        assert still_low["updates"] == []

        # 从 >20% 降到 ≤20%：触发进入关注区间
        row.detail_json = json.dumps(
            {"price": None, "pe": 8.0, "pe_pct": 30.0, "pb": 1.0, "pb_pct": 40.0,
             "valuation_as_of": "2026-12-30", "last_doc_id": None},
            ensure_ascii=False,
        )
        db.commit()
        entered = opportunity_watch.evaluate_watch_pool(db, settings, now=NOW)
        assert len(entered["updates"]) == 1
        update = entered["updates"][0]
        assert update["rule"] == "watch_range"
        assert update["rule_label"] == "进入关注区间"
        assert "PE 三年分位 30.0%→15.0%（≤20%）" in update["reasons"][0]
        assert "PB" not in update["reasons"][0]


# ---------------------------------------------------------------- 新变化


def test_new_change_announcement_valuation_price_move_merges_and_no_position_secrets(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    sent: list[tuple[str, str]] = []
    with factory() as db:
        security = _security(db, market="HK", code="00700", name="腾讯控股", industry="互联网")
        _watch(db, security.id)
        _position(
            db,
            market="HK",
            code="00700",
            name="腾讯控股",
            shares=12345.0,
            cost_price=98.76,
            market_value=555555.0,
            as_of="2027-01-01",
        )
        db.add(HKMarketSnapshot(code="00700", trade_date="2027-01-02", price=120.0))
        db.add(
            ValuationMetric(
                market="HK",
                code="00700",
                pe_now=12.0,
                pb_now=1.5,
                pe_percentile_3y=65.0,
                pb_percentile_3y=50.0,
                as_of="2027-01-02",
            )
        )
        db.flush()
        doc = Document(
            security_id=security.id,
            doc_type="announcement",
            title="重大事项公告",
            published_at="2027-01-02",
            source_name="港交所",
            source_url="https://example.test/doc/1",
            text_content="公告正文",
        )
        db.add(doc)
        db.flush()
        _baseline(
            db,
            market="HK",
            code="00700",
            name="腾讯控股",
            detail={
                "price": 100.0,
                "price_as_of": "2027-01-01",
                "pe": 10.0,
                "pb": 1.3,
                "pe_pct": 50.0,
                "pb_pct": 50.0,
                "valuation_as_of": "2027-01-01",
                "last_doc_id": doc.id - 1,
                "last_doc_published_at": "2026-12-30",
            },
        )
        opportunity_mail.set_enabled(db, True)
        result = opportunity_mail.run_opportunity_check(
            db, settings, composer=None, sender=_fake_sender(sent), now=NOW
        )
        assert result["status"] == "sent"
        assert result["sent"] == 1
        assert result["watch_sent"] == 1
        assert result["opportunity_sent"] == 0
        subject, body = sent[0]
        for marker in (
            "【标的】腾讯控股（00700 · 港股）",
            "【关注来源】自选、持仓",
            "【更新类型】新公告",
            "【关注更新原因】",
            "新公告：《重大事项公告》",
            "估值分位明显变动：PE 三年分位 50.0%→65.0%",
            "价格较上次检查变动 +20.0%：100.00→120.00",
            "【关键数字】现价 120.00（2027-01-02）",
            "【依据出处】",
            "公告来源：港交所《重大事项公告》",
            "【已知风险】",
            "【系统链接】",
            "不构成投资建议",
        ):
            assert marker in body, marker
        # 敏感持仓细节绝不出现（只写「持仓」来源标签）
        for secret in ("12345", "98.76", "555555", "股数", "成本"):
            assert secret not in body
        events = db.scalars(
            select(OpportunityWatchEvent).where(
                OpportunityWatchEvent.event_key != opportunity_watch.BASELINE_EVENT_KEY
            )
        ).all()
        assert {event.event_key for event in events} == {
            "announcement",
            "valuation_move",
            "price_move",
        }
        assert all(event.status == "notified" for event in events)
        baseline = db.scalar(
            select(OpportunityWatchEvent).where(
                OpportunityWatchEvent.market == "HK",
                OpportunityWatchEvent.code == "00700",
                OpportunityWatchEvent.event_key == opportunity_watch.BASELINE_EVENT_KEY,
            )
        )
        base_detail = json.loads(baseline.detail_json)
        assert base_detail["price"] == 120.0
        assert base_detail["pe_pct"] == 65.0
        assert base_detail["last_doc_id"] == doc.id

        # 同样数据第二轮不再重复
        second = opportunity_mail.run_opportunity_check(
            db, settings, composer=None, sender=_fake_sender(sent), now=NOW
        )
        assert second["status"] == "no_hits"
        assert len(sent) == 1


def test_new_change_thresholds_not_hit_and_announcement_cooldown(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    with factory() as db:
        security = _security(db, market="HK", code="00700", name="腾讯控股")
        _watch(db, security.id)
        db.add(HKMarketSnapshot(code="00700", trade_date="2027-01-02", price=105.0))
        db.add(
            ValuationMetric(
                market="HK",
                code="00700",
                pe_now=11.0,
                pb_now=1.4,
                pe_percentile_3y=55.0,
                pb_percentile_3y=45.0,
                as_of="2027-01-02",
            )
        )
        db.flush()
        doc = Document(
            security_id=security.id,
            doc_type="announcement",
            title="旧公告",
            published_at="2026-12-30",
            source_name="港交所",
            source_url="https://example.test/doc/old",
            text_content="",
        )
        db.add(doc)
        db.flush()
        _baseline(
            db,
            market="HK",
            code="00700",
            name="腾讯控股",
            detail={
                "price": 100.0,
                "pe": 10.0,
                "pb": 1.3,
                "pe_pct": 50.0,
                "pb_pct": 50.0,
                "valuation_as_of": "2027-01-01",
                "last_doc_id": doc.id,
                "last_doc_published_at": "2026-12-30",
            },
        )
        # 价格 +5%（<10%）、分位 +5 点（<10）、无新公告 → 不触发
        no_change = opportunity_watch.evaluate_watch_pool(db, settings, now=NOW)
        assert no_change["updates"] == []

        # 新公告：7 天冷却内只提醒一次；8 天后新公告可再提醒
        first_doc = Document(
            security_id=security.id,
            doc_type="announcement",
            title="新公告 A",
            published_at="2027-01-02",
            source_name="港交所",
            source_url="https://example.test/doc/a",
            text_content="",
        )
        db.add(first_doc)
        db.commit()
        hit = opportunity_watch.evaluate_watch_pool(db, settings, now=NOW)
        assert [u["rule"] for u in hit["updates"]] == ["watch_announcement"]
        assert "新公告：《新公告 A》" in hit["updates"][0]["reasons"][0]
        opportunity_watch.notify_events(
            db,
            [
                {
                    "section": "watch",
                    "market": "HK",
                    "code": "00700",
                    "name": "腾讯控股",
                    "watch_sources": ["自选"],
                    "watch_event_keys": ["announcement"],
                    "watch_event_types": ["announcement"],
                    "watch_events": [
                        {
                            "event_key": "announcement",
                            "event_type": "announcement",
                            "reason": "新公告：《新公告 A》",
                        }
                    ],
                }
            ],
            now=NOW,
            subject="机会邮件：1 条（2027-01-02）",
        )
        opportunity_watch.update_baselines(
            db, hit, {"announcement"}, now=NOW
        )
        second_doc = Document(
            security_id=security.id,
            doc_type="announcement",
            title="新公告 B",
            published_at="2027-01-03",
            source_name="港交所",
            source_url="https://example.test/doc/b",
            text_content="",
        )
        db.add(second_doc)
        db.commit()
        cooldown = opportunity_watch.evaluate_watch_pool(
            db, settings, now=NOW + timedelta(days=1)
        )
        assert cooldown["updates"] == []
        assert cooldown["suppressed"] >= 1
        expired = opportunity_watch.evaluate_watch_pool(
            db, settings, now=NOW + timedelta(days=8)
        )
        assert [u["rule"] for u in expired["updates"]] == ["watch_announcement"]
        assert "新公告 B" in expired["updates"][0]["reasons"][0]


def test_pool_added_after_baseline_triggers_once_and_first_build_silent(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    sent: list[tuple[str, str]] = []
    with factory() as db:
        maotai = _security(db, code="600519", name="贵州茅台")
        _watch(db, maotai.id)
        db.commit()
        opportunity_mail.set_enabled(db, True)
        first = opportunity_mail.run_opportunity_check(
            db, settings, composer=None, sender=_fake_sender(sent), now=NOW
        )
        assert first["status"] == "no_hits"
        assert sent == []
        assert get_user_setting(db, opportunity_watch.BASELINE_KEY) is not None

        pingan = _security(db, code="000001", name="平安银行")
        _watch(db, pingan.id)
        _position(db, code="000001", name="平安银行", as_of="2027-01-02")
        second = opportunity_mail.run_opportunity_check(
            db, settings, composer=None, sender=_fake_sender(sent), now=NOW + timedelta(hours=3)
        )
        assert second["status"] == "sent"
        assert second["sent"] == 1
        assert second["watch_sent"] == 1
        body = sent[0][1]
        assert "【标的】平安银行（000001 · A 股）" in body
        assert "【关注来源】自选、持仓" in body
        assert "【更新类型】新增关注" in body
        assert "新增关注/持仓：自选、持仓" in body
        assert "不构成投资建议" in body
        third = opportunity_mail.run_opportunity_check(
            db, settings, composer=None, sender=_fake_sender(sent), now=NOW + timedelta(hours=4)
        )
        assert third["status"] == "no_hits"
        assert len(sent) == 1


# ---------------------------------------------------------------- 上限 / 溢出 / 优先级


def test_email_cap_10_opportunities_first_watch_fills_leftover_and_overflow_next_round(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    sent: list[tuple[str, str]] = []
    _analyst_file(
        tmp_path,
        {
            "items": [
                {
                    "market": "HK",
                    "code": code,
                    "name": f"关注{index}",
                    "tier": "首选",
                    "trigger": {"price_max": 400},
                }
                for index, code in enumerate(
                    ["00700", "00005", "00941", "01810", "09988"], start=1
                )
            ]
        },
    )
    with factory() as db:
        for index in range(1, 8):
            code = f"60{index:04d}"
            _security(db, code=code, name=f"新机会{index}")
            _hit(db, code=code, name=f"新机会{index}", rule="dividend", rank=index)
        for index, code in enumerate(["00700", "00005", "00941", "01810", "09988"], start=1):
            db.add(
                HKMarketSnapshot(
                    code=code,
                    trade_date="2027-01-02",
                    price=300.0 + index,
                )
            )
        db.commit()
        opportunity_mail.set_enabled(db, True)
        first = opportunity_mail.run_opportunity_check(
            db,
            settings,
            composer=_pass_through_composer(),
            sender=_fake_sender(sent),
            now=NOW,
        )
        assert first["status"] == "sent"
        assert first["sent"] == 10
        assert first["opportunity_sent"] == 7
        assert first["watch_sent"] == 3
        subject, body = sent[0]
        assert subject == "机会邮件：10 条（2027-01-02）"
        assert "一、新筛出的机会（7 条）" in body
        assert "二、关注中的股票更新（3 条）" in body
        assert body.count("【标的】") == 10
        assert "声明：" in body and "不构成投资建议" in body
        assert body.index("一、新筛出的机会") < body.index("二、关注中的股票更新")
        sent_codes = [item.code for item in db.scalars(select(OpportunityMailItem)).all()]
        watch_codes = {
            code
            for code in sent_codes
            if code in {"00700", "00005", "00941", "01810", "09988"}
        }
        assert watch_codes == {"00005", "00700", "00941"}
        # 溢出 2 条没有落已发事件，留待下一轮（不发重复）
        notified_codes = {
            row.code
            for row in db.scalars(
                select(OpportunityWatchEvent).where(
                    OpportunityWatchEvent.event_key != opportunity_watch.BASELINE_EVENT_KEY
                )
            ).all()
        }
        assert notified_codes == {"00005", "00700", "00941"}

        second = opportunity_mail.run_opportunity_check(
            db,
            settings,
            composer=_pass_through_composer(),
            sender=_fake_sender(sent),
            now=NOW + timedelta(hours=3),
        )
        assert second["status"] == "sent"
        assert second["sent"] == 2
        assert second["opportunity_sent"] == 0
        assert second["watch_sent"] == 2
        assert "01810" in sent[1][1] and "09988" in sent[1][1]
        assert "00700" not in sent[1][1]
        third = opportunity_mail.run_opportunity_check(
            db,
            settings,
            composer=_pass_through_composer(),
            sender=_fake_sender(sent),
            now=NOW + timedelta(hours=4),
        )
        assert third["status"] == "no_hits"
        assert len(sent) == 2


# ---------------------------------------------------------------- 开关 / 过滤 / 调度 / 隔离


def test_switch_off_and_dismissed_stock_are_quiet(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    sent: list[tuple[str, str]] = []
    _analyst_file(
        tmp_path,
        {
            "items": [
                {
                    "market": "HK",
                    "code": "00700",
                    "name": "腾讯控股",
                    "tier": "首选",
                    "trigger": {"price_max": 400},
                }
            ]
        },
    )
    with factory() as db:
        db.add(HKMarketSnapshot(code="00700", trade_date="2027-01-02", price=300.0))
        db.commit()
        disabled = opportunity_mail.run_opportunity_check(
            db, settings, composer=None, sender=_fake_sender(sent), now=NOW
        )
        assert disabled["status"] == "disabled"
        assert sent == []
        assert db.scalars(select(OpportunityWatchEvent)).all() == []
        assert get_user_setting(db, opportunity_watch.BASELINE_KEY) is None

        db.add(
            TodoFeedback(
                target_type="today_item",
                target_id=1,
                action="dismissed",
                market="HK",
                code="00700",
                active=True,
            )
        )
        db.commit()
        opportunity_mail.set_enabled(db, True)
        dismissed = opportunity_mail.run_opportunity_check(
            db, settings, composer=None, sender=_fake_sender(sent), now=NOW
        )
        assert dismissed["status"] == "no_hits"
        assert sent == []


def test_schedule_payload_shows_next_0800_and_1700_and_status_has_watch_summary(tmp_path):
    settings = _settings(tmp_path)
    noon = datetime(2027, 1, 2, 4, 35, tzinfo=UTC)  # 北京时间 12:35
    payload = opportunity_mail.schedule_payload(settings, noon)
    assert payload["hours"] == [8, 17]
    assert payload["minute"] == 0
    assert payload["timezone"] == "Asia/Shanghai"
    assert payload["label"] == "每天 08:00、17:00（Asia/Shanghai）"
    assert payload["next_run_label"] == "2027-01-02 17:00"
    assert "每天 08:00、17:00" in opportunity_mail.PIPELINE_NOTE

    before_open = datetime(2027, 1, 2, 0, 35, tzinfo=UTC)  # 北京时间 08:35
    assert (
        opportunity_mail.schedule_payload(settings, before_open)["next_run_label"]
        == "2027-01-02 17:00"
    )
    after_close = datetime(2027, 1, 2, 10, 0, tzinfo=UTC)  # 北京时间 18:00
    assert (
        opportunity_mail.schedule_payload(settings, after_close)["next_run_label"]
        == "2027-01-03 08:00"
    )

    factory = _factory()
    with factory() as db:
        security = _security(db)
        _watch(db, security.id)
        _analyst_file(
            tmp_path,
            {"items": [{"market": "A", "code": "600519", "tier": "首选"}]},
        )
        status = opportunity_mail.status_payload(db, settings, now=noon)
        assert status["schedule"]["next_run_label"] == "2027-01-02 17:00"
        watch = status["watch"]
        assert watch["total"] == 1
        assert watch["from_watchlist"] == 1
        assert watch["from_analyst"] == 1
        assert watch["sources"]["自选"] == 1
        assert watch["analyst_file"]["loaded"] is True
        assert watch["cooldown_days"] == 7
        assert watch["rule_dedup_days"] == 30
        assert watch["price_move_pct"] == 10.0
        assert watch["valuation_percentile_points"] == 10.0
        serialized = json.dumps(status, ensure_ascii=False, default=str)
        assert "shares" not in serialized and "cost_price" not in serialized


def test_watch_events_and_pool_are_isolated_per_user(monkeypatch):
    factory = _factory()
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(database, "_test_default_user_id", None)
    settings = _settings(SimpleNamespace())
    with factory() as db:
        db.add_all(
            [
                AuthUser(id=1, username="owner", password_hash="x", role="owner"),
                AuthUser(id=2, username="member", password_hash="x", role="user"),
                Security(
                    market="A",
                    code="600519",
                    symbol="600519.A",
                    name="贵州茅台",
                    industry="白酒",
                    sector_template="general",
                ),
            ]
        )
        db.commit()
        security_id = db.scalar(select(Security.id))
    with user_scoped_session(1) as db:
        db.add(Watchlist(security_id=security_id, thesis_note="", active=True))
        db.add(
            OpportunityWatchEvent(
                market="A",
                code="600519",
                name="贵州茅台",
                event_key="baseline",
                event_type="baseline",
                status="baseline",
                sources_json='["自选"]',
                detail_json="{}",
            )
        )
        db.commit()
    with user_scoped_session(2) as db:
        pool = opportunity_watch.build_watch_pool(db, settings)
        assert pool["summary"]["total"] == 0
        status = opportunity_watch.status(db, settings, now=NOW)
        assert status["total"] == 0
        assert status["notified_events"] == 0
        assert status["baseline_at"] == ""
    with factory() as db:
        try:
            db.scalars(select(OpportunityWatchEvent)).all()
        except database.MissingUserScope:
            pass
        else:
            raise AssertionError("没有绑定用户作用域时不应能读取 opportunity_watch_events")
    # 规则标签与 key 常量自检
    assert RULE_BY_KEY["dividend"]["label"] == "红利·条件一"
