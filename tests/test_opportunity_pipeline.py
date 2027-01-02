"""机会邮件第 4 批回归：模型流水线（L2 / L3 / 估值员 / L4）、缓存、预算与降级留痕。

覆盖任务点名的边界：
- L2 输入精简（命中规则 / 关键数字 / 基础指标）与结构化输出（继续 / 硬伤）；
- L3 独立核查输入只有原始数字与公告摘录，不含 L1/L2 结论；结论必须带出处，无出处不得
  作为核查依据；不合格剔除 / 无法核实降级剔除；
- 估值员带出处、不编造；无法估值时明确写缺数据 / 不确定而不是硬给；
- L4 只基于已核实事实成稿，校验条目字段与未知标的，失败整封不发；
- 任何模型失败 / 超时 / 解析失败优雅降级并留痕（opportunity_mail_runs.detail.pipeline）；
- 缓存：输入 / 模型 / prompt 变化失效、TTL 过期、失败结果缓存且更快过期、按账号隔离、
  与 30 天发送去重分开；命中不重复调模型、不重复记用量；
- 预算：每次模型调用前 check_budget / enforce_budget 先算再调，调用后按真实 usage 写
  range_usage；流水线内超限立即停手、不发信、写日志与留痕；燃料值换算显式可配置且
  优先用服务商返回字段；
- 开关关闭安静、无命中安静、每封 ≤10、模板固定字段 / 声明 / 链接；
- 接口权限边界（仅主人可见可改，普通账号 403）与状态字段（流水线 / 缓存 / 用量层）。
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import (
    auth,
    auth_routes,
    database,
    mail_channel,
    opportunity_mail,
    opportunity_pipeline,
    range_usage,
    web,
)
from stock_agent.config import Settings
from stock_agent.database import (
    AuthUser,
    Base,
    DailyScreenHit,
    Document,
    OpportunityMailItem,
    OpportunityMailRun,
    OpportunityModelCache,
    RangeUsage,
    Security,
    bind_user_scope,
)

NOW = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
DEFAULT_USAGE = {"prompt_tokens": 120, "completion_tokens": 60, "total_tokens": 180}


def _factory() -> sessionmaker:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _settings(tmp_path, **overrides) -> Settings:
    base_dir = tmp_path if isinstance(tmp_path, Path) else Path("/tmp/opportunity-pipeline-test")
    base = replace(
        Settings(),
        alert_mail_env_file=base_dir / "alert-mail.env",
        app_base_url="https://example.test/stock-agent",
        opportunity_daily_fuel_budget=14285,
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
    notes: list | None = None,
) -> DailyScreenHit:
    values = {
        "pe_ttm": 10.0,
        "pb": 0.8,
        "dividend_yield_pct": 4.5,
        "price": 20.0,
        "market_cap": 1_000_000_000.0,
    }
    if snapshot is not None:
        values = snapshot
    row = DailyScreenHit(
        scan_date=scan_date,
        rule=rule,
        market=market,
        code=code,
        name=name,
        industry="白酒",
        rank=rank,
        snapshot_json=json.dumps(values, ensure_ascii=False),
        notes_json=json.dumps(notes or [], ensure_ascii=False),
    )
    db.add(row)
    db.commit()
    return row


def _candidates(db, settings, now=NOW):
    selection = opportunity_mail.select_candidates(db, settings=settings, now=now)
    return selection["items"]


def _valid_valuation(summary: str = "按原始指标判断估值处于合理区间") -> dict:
    source = {
        "title": "daily_screen_hits 快照",
        "date": "2027-01-01",
        "publisher": "每日规则筛",
    }
    return {
        "valuable": True,
        "summary": summary,
        "key_assumptions": [
            {"assumption": "盈利与分红维持当前水平", "basis": "原始快照", "source": source}
        ],
        "evidence": [
            {"fact": "PE(TTM) 10.00、股息率 4.50%", "source": source}
        ],
        "missing_data": [],
        "uncertainty": "medium",
    }


def _l4_from_user(user: str) -> dict:
    data = json.loads(user)
    items = []
    for item in data["items"]:
        valuation = item.get("valuation") or {}
        if valuation.get("valuable") is False:
            missing = "、".join(valuation.get("missing_data") or []) or "关键估值数据"
            valuation_text = (
                f"暂无法估值：缺数据（{missing}）；"
                f"不确定性：{valuation.get('uncertainty') or '不确定'}"
            )
        else:
            valuation_text = (
                f"估值参考：{valuation.get('summary') or '按原始数字判断'}；"
                f"不确定性：{valuation.get('uncertainty') or 'medium'}"
            )
        items.append(
            {
                "market": item["market"],
                "code": item["code"],
                "basis": (
                    f"每日规则筛 L1 数据来源（扫描日 {item.get('scan_date')}）；"
                    "公告摘录见核查输入"
                ),
                "risks": [
                    "高股息可能来自股价下跌，需核对分红可持续性",
                    "估值不确定性：" + str(valuation.get("uncertainty") or "medium"),
                ],
                "valuation": valuation_text,
                "verification": "独立核查未发现带出处的反证",
            }
        )
    return {"items": items}


def _default_response(layer: str, user: str) -> dict:
    if layer == "L2":
        return {"decision": "continue", "red_flags": [], "summary": "无明显硬伤"}
    if layer == "L3":
        return {
            "verdict": "pass",
            "issues": [],
            "sources": [
                {
                    "title": "每日规则筛 L1 daily_screen_hits 快照",
                    "date": "2027-01-01",
                    "publisher": "每日规则筛 L1",
                }
            ],
            "data_gaps": [],
            "summary": "数字一致",
        }
    if layer == "valuation":
        return _valid_valuation()
    if layer == "L4":
        return _l4_from_user(user)
    raise AssertionError(layer)


class FakeModelClient(opportunity_pipeline.ModelClient):
    def __init__(self, overrides: dict | None = None, usage=None):
        self.overrides = dict(overrides or {})
        self.usage = dict(DEFAULT_USAGE) if usage is None else usage
        self.calls: list[dict] = []
        self.counts: dict[str, int] = {}

    def complete(self, *, layer, model, system, user, max_tokens):
        self.calls.append(
            {
                "layer": layer,
                "model": model,
                "system": system,
                "user": user,
                "max_tokens": max_tokens,
            }
        )
        index = self.counts.get(layer, 0)
        self.counts[layer] = index + 1
        spec = self.overrides.get(layer)
        result = None
        if callable(spec):
            result = spec(layer=layer, model=model, user=user, index=index)
        elif isinstance(spec, list):
            if spec:
                result = spec[min(index, len(spec) - 1)]
        elif spec is not None:
            result = spec
        if result is None:
            result = _default_response(layer, user)
        if isinstance(result, opportunity_pipeline.ModelCallResult):
            return result
        content = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        usage = self.usage
        if callable(usage):
            usage = usage(layer)
        if usage is None:
            usage = {}
        return opportunity_pipeline.ModelCallResult(
            ok=True,
            content=content,
            usage=dict(usage),
            model=model,
            latency_ms=2,
        )


def _fake_sender(sent: list[tuple[str, str]]):
    def send(subject: str, body: str):
        sent.append((subject, body))
        return mail_channel.MailResult(True, "邮件已提交 SMTP", "smtp=250 OK")

    return send


def _announcements(*_args):
    return [
        {
            "title": "2026年年度报告",
            "date": "2026-12-30",
            "publisher": "巨潮资讯",
            "url": "https://example.test/report.pdf",
            "excerpt": "年度报告显示分红政策保持稳定，经营现金流覆盖分红。",
        }
    ]


def _run_pipeline(
    db,
    settings,
    *,
    client=None,
    provider=_announcements,
    items=None,
    now=NOW,
):
    client = client or FakeModelClient()
    if items is None:
        items = _candidates(db, settings, now=now)
    if provider is None:
        result = opportunity_pipeline.run_opportunity_pipeline(
            db, items, settings, now, client=client
        )
    else:
        result = opportunity_pipeline.run_opportunity_pipeline(
            db,
            items,
            settings,
            now,
            client=client,
            announcement_provider=provider,
        )
    return result, client


def _composer(client, provider=_announcements):
    def compose(db, items, settings, now):
        return opportunity_pipeline.run_opportunity_pipeline(
            db,
            items,
            settings,
            now,
            client=client,
            announcement_provider=provider,
        )

    return compose


# ---------------------------------------------------------------- L2 / L3 输入与解析


def test_l2_input_is_compact_and_reject_stops_before_l3(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    big_snapshot = {
        "price": 20.0,
        "pe_ttm": 10.0,
        "pb": 0.8,
        "pb_self": 0.75,
        "pe_percentile_3y": 12.0,
        "pb_percentile_3y": 15.0,
        "dividend_yield_pct": 4.5,
        "buyback_yield_pct": 1.0,
        "total_yield_pct": 5.5,
        "market_cap": 1_000_000_000.0,
        "amount": 50_000_000.0,
        "listing_years": 12.0,
        "mc_to_ncav": 0.7,
        "adt20": 30_000_000.0,
        "matched_presets": ["严格净净资产"],
        "sector_group": "消费",
    }
    with factory() as db:
        _security(db)
        _hit(db, snapshot=big_snapshot, notes=["金融", "已在自选"])
        client = FakeModelClient(
            {
                "L2": {
                    "decision": "reject",
                    "red_flags": ["股息率来自一次性分红，不可持续"],
                    "summary": "硬伤明显",
                }
            }
        )
        result, _ = _run_pipeline(db, settings, client=client)
        assert result["items"] == []
        assert result["report"]["status"] == "no_opportunity"
        trace = result["report"]["items"][0]
        assert trace["status"] == "rejected_l2"
        assert "一次性分红" in trace["reason"]
        assert [call["layer"] for call in client.calls] == ["L2"]
        assert client.calls[0]["model"] == "fast-test-model"
        assert client.calls[0]["max_tokens"] == opportunity_pipeline.STAGE_MAX_TOKENS["L2"]
        payload = json.loads(client.calls[0]["user"])
        assert payload["rule"] == "dividend"
        assert payload["rule_label"] == "红利·条件一"
        assert payload["key_numbers"]
        assert len(payload["metrics"]) <= opportunity_pipeline.MAX_L2_METRICS
        assert "price" in payload["metrics"]
        assert "matched_presets" not in payload["metrics"]
        assert payload["notes"] == ["金融", "已在自选"]


def test_l3_input_has_only_raw_numbers_and_announcements_no_l1_l2_conclusion(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    with factory() as db:
        _security(db)
        _hit(
            db,
            notes=["金融"],
            snapshot={"pe_ttm": 10.0, "dividend_yield_pct": 4.5, "price": 20.0},
        )
        client = FakeModelClient(
            {
                "L2": {
                    "decision": "continue",
                    "red_flags": [],
                    "summary": "L2 独有结论：未发现硬伤",
                }
            }
        )
        result, _ = _run_pipeline(db, settings, client=client)
        assert result["report"]["status"] == "ok"
        l3_call = next(call for call in client.calls if call["layer"] == "L3")
        payload = json.loads(l3_call["user"])
        assert set(payload) == {
            "market",
            "code",
            "name",
            "industry",
            "data_as_of",
            "data_source",
            "data_sources",
            "raw_numbers",
            "announcements",
        }
        assert payload["data_sources"][0]["date"] == "2027-01-01"
        assert payload["raw_numbers"]["pe_ttm"] == 10.0
        assert payload["raw_numbers"]["dividend_yield_pct"] == 4.5
        assert payload["announcements"][0]["title"] == "2026年年度报告"
        assert payload["announcements"][0]["excerpt"]
        serialized = l3_call["user"]
        for forbidden in (
            "红利·条件一",
            "rule_label",
            '"rule"',
            "key_numbers",
            "notes",
            "basis",
            "matched_presets",
            "L2 独有结论",
            "无明显硬伤",
        ):
            assert forbidden not in serialized, forbidden
        assert l3_call["model"] == "strong-test-model"


def test_l3_reject_requires_sourced_issue_and_unsourced_reject_degrades(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    with factory() as db:
        _security(db)
        _hit(db)
        # 模型说不合格，但问题没有可核对出处（缺日期 / 链接或发布方）→ 降级为未核实并剔除
        client = FakeModelClient(
            {
                "L3": {
                    "verdict": "reject",
                    "issues": [
                        {
                            "issue": "分红不可持续",
                            "severity": "high",
                            "source": {"title": "某公告"},
                        }
                    ],
                    "data_gaps": [],
                    "summary": "不合格",
                }
            }
        )
        result, _ = _run_pipeline(db, settings, client=client)
        assert result["items"] == []
        assert [call["layer"] for call in client.calls] == ["L2", "L3"]
        trace = result["report"]["items"][0]
        assert trace["status"] == "unverified_l3"
        assert "缺少可核对出处" in trace["reason"]
        assert result["report"]["stages"]["L3"]["unverified"] == 1
        assert result["report"]["stages"]["valuation"]["calls"] == 0


def test_l3_sourced_reject_excludes_item_and_keeps_source_in_trace(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    source = {
        "title": "2026年年度报告",
        "date": "2026-12-30",
        "url": "https://example.test/report.pdf",
        "publisher": "巨潮资讯",
    }
    with factory() as db:
        _security(db)
        _hit(db)
        client = FakeModelClient(
            {
                "L3": {
                    "verdict": "reject",
                    "issues": [
                        {
                            "issue": "公告显示审计意见为保留意见",
                            "severity": "high",
                            "source": source,
                        }
                    ],
                    "data_gaps": [],
                    "summary": "核查不合格",
                }
            }
        )
        result, _ = _run_pipeline(db, settings, client=client)
        assert result["items"] == []
        assert [call["layer"] for call in client.calls] == ["L2", "L3"]
        trace = result["report"]["items"][0]
        assert trace["status"] == "rejected_l3"
        assert "审计意见" in trace["reason"]
        assert trace["l3"]["issues"][0]["source"]["url"] == source["url"]
        assert result["report"]["stages"]["L3"]["rejected"] == 1


def test_l3_pass_issues_flow_to_valuation_and_l4_input(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    issue_source = {
        "title": "2026年半年度报告",
        "date": "2026-08-28",
        "publisher": "巨潮资讯",
        "url": "https://example.test/half.pdf",
    }
    with factory() as db:
        _security(db)
        _hit(db)
        client = FakeModelClient(
            {
                "L3": {
                    "verdict": "pass",
                    "issues": [
                        {
                            "issue": "经营现金流下滑需关注",
                            "severity": "medium",
                            "source": issue_source,
                        }
                    ],
                    "data_gaps": ["缺最新季度现金流"],
                    "summary": "数字一致但有一处需关注",
                }
            }
        )
        result, _ = _run_pipeline(db, settings, client=client)
        assert result["report"]["status"] == "ok"
        assert len(result["items"]) == 1
        valuation_call = next(call for call in client.calls if call["layer"] == "valuation")
        val_payload = json.loads(valuation_call["user"])
        assert val_payload["verification_issues"][0]["source"]["title"] == "2026年半年度报告"
        assert val_payload["data_gaps"] == ["缺最新季度现金流"]
        assert "红利·条件一" not in valuation_call["user"]
        assert "rule_label" not in valuation_call["user"]
        valuation_call_sources = (
            valuation_call["system"] + valuation_call["user"]
        )
        assert "目标价" in valuation_call_sources and "买卖建议" in valuation_call_sources
        l4_call = next(call for call in client.calls if call["layer"] == "L4")
        l4_payload = json.loads(l4_call["user"])
        mention = l4_payload["items"][0]
        assert mention["verification"]["issues"][0]["source"]["title"] == "2026年半年度报告"
        assert mention["valuation"]["valuable"] is True
        assert "目标价" in l4_call["system"] and "买卖建议" in l4_call["system"]
        for boundary in ("目标价", "买卖建议"):
            assert boundary in opportunity_pipeline.L3_SYSTEM
            assert boundary in opportunity_pipeline.VALUATION_SYSTEM
            assert boundary in opportunity_pipeline.L4_SYSTEM


def test_structured_output_parsers_and_source_requirements():
    fenced = '```json\n{"continue": true, "summary": "ok"}\n```'
    assert opportunity_pipeline.parse_l2_result(fenced)["decision"] == "continue"
    with pytest.raises(ValueError):
        opportunity_pipeline.parse_l2_result('{"decision": "reject", "red_flags": []}')

    unsourced = opportunity_pipeline.parse_l3_result(
        json.dumps(
            {
                "verdict": "reject",
                "issues": [{"issue": "问题", "source": {"title": "公告", "date": "2027-01-01"}}],
            }
        )
    )
    assert unsourced["verdict"] == "unverified"
    assert unsourced["unsourced_issues"] == 1
    sourced = opportunity_pipeline.parse_l3_result(
        json.dumps(
            {
                "verdict": "reject",
                "issues": [
                    {
                        "issue": "问题",
                        "severity": "high",
                        "source": {
                            "title": "公告",
                            "date": "2027-01-01",
                            "publisher": "巨潮资讯",
                        },
                    }
                ],
            }
        )
    )
    assert sourced["verdict"] == "reject"
    assert sourced["issues"][0]["source"]["publisher"] == "巨潮资讯"
    pass_no_source = opportunity_pipeline.parse_l3_result(
        json.dumps({"verdict": "pass", "issues": [], "sources": [], "data_gaps": []})
    )
    assert pass_no_source["verdict"] == "unverified"
    assert "缺少可核对出处" in pass_no_source["downgraded_reason"]
    pass_with_source = opportunity_pipeline.parse_l3_result(
        json.dumps(
            {
                "verdict": "pass",
                "issues": [],
                "sources": [
                    {
                        "title": "2026年年度报告",
                        "date": "2026-12-30",
                        "publisher": "巨潮资讯",
                    }
                ],
                "summary": "未发现矛盾",
            }
        )
    )
    assert pass_with_source["verdict"] == "pass"
    assert pass_with_source["sources"][0]["title"] == "2026年年度报告"

    with pytest.raises(ValueError):
        opportunity_pipeline.parse_valuation_result(
            json.dumps(
                {
                    "valuable": True,
                    "summary": "很便宜",
                    "evidence": [],
                    "key_assumptions": [],
                }
            )
        )
    with pytest.raises(ValueError):
        opportunity_pipeline.parse_valuation_result(json.dumps({"valuable": False}))
    no_value = opportunity_pipeline.parse_valuation_result(
        json.dumps(
            {
                "valuable": False,
                "missing_data": ["缺少最新财报"],
                "uncertainty": "high",
            }
        )
    )
    assert no_value["valuable"] is False
    assert no_value["missing_data"] == ["缺少最新财报"]

    allowed = {("A", "600519"): {"market": "A", "code": "600519", "name": "贵州茅台"}}
    parsed = opportunity_pipeline.parse_l4_result(
        json.dumps(
            {
                "items": [
                    {
                        "market": "A",
                        "code": "600519",
                        "basis": "每日规则筛 L1 数据来源",
                        "risks": ["风险"],
                        "valuation": "估值参考：合理",
                    },
                    {
                        "market": "A",
                        "code": "000001",
                        "basis": "未知标的",
                        "risks": ["风险"],
                        "valuation": "估值参考",
                    },
                ]
            }
        ),
        allowed,
    )
    assert [item["code"] for item in parsed["items"]] == ["600519"]
    assert "未知标的" in parsed["dropped"][0]
    with pytest.raises(ValueError):
        opportunity_pipeline.parse_l4_result(
            json.dumps({"items": [{"market": "A", "code": "600519", "basis": "", "risks": []}]}),
            allowed,
        )


def test_extract_json_object_tolerates_fences_prose_and_noise():
    fenced = '模型说明：\n```json\n{"items":[{"code":"600519"}]}\n```\n以上。'
    assert opportunity_pipeline.extract_json_object(fenced) == {
        "items": [{"code": "600519"}]
    }
    leading_braces = '格式示例 {不是 JSON}，实际输出：{"decision":"continue","summary":"ok"}'
    assert opportunity_pipeline.extract_json_object(leading_braces)["decision"] == "continue"
    trailing_brace = '{"decision":"continue"}\n备注：模板字段 {decision}'
    assert opportunity_pipeline.extract_json_object(trailing_brace)["decision"] == "continue"
    with pytest.raises(ValueError, match="JSON 解析失败"):
        opportunity_pipeline.extract_json_object('{"items":[{"market":"A","code":"600519"')
    with pytest.raises(ValueError, match="空内容"):
        opportunity_pipeline.extract_json_object("   ")
    with pytest.raises(ValueError, match="没有 JSON 对象"):
        opportunity_pipeline.extract_json_object("没有结构化结果")


def test_l4_max_tokens_scales_with_item_count_and_is_capped():
    seven = opportunity_pipeline.max_tokens_for_layer("L4", item_count=7)
    ten = opportunity_pipeline.max_tokens_for_layer("L4", item_count=10)
    assert seven > 2200
    assert seven <= opportunity_pipeline.STAGE_MAX_TOKENS["L4"] <= 6000
    assert ten == opportunity_pipeline.STAGE_MAX_TOKENS["L4"] == 6000
    assert opportunity_pipeline.max_tokens_for_layer("L4", item_count=50) == 6000
    assert opportunity_pipeline.max_tokens_for_layer("L4", item_count=0) == 1680
    assert opportunity_pipeline.max_tokens_for_layer("L2") == 1200


# ---------------------------------------------------------------- 估值员与 L4 降级


def test_valuation_cannot_value_is_explicit_in_email(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    sent: list[tuple[str, str]] = []
    with factory() as db:
        sec = _security(db)
        _hit(db)
        opportunity_mail.set_enabled(db, True)
        client = FakeModelClient(
            {
                "valuation": {
                    "valuable": False,
                    "summary": "",
                    "key_assumptions": [],
                    "evidence": [],
                    "missing_data": ["缺少最新财报"],
                    "uncertainty": "high",
                }
            }
        )
        result = opportunity_mail.run_opportunity_check(
            db,
            settings,
            composer=_composer(client),
            sender=_fake_sender(sent),
            now=NOW,
        )
        assert result["status"] == "sent"
        assert result["sent"] == 1
        subject, body = sent[0]
        assert subject.startswith("机会邮件：1 条")
        for marker in (
            "【标的】贵州茅台（600519 · A 股）",
            "【命中类别】红利·条件一",
            "【关键数字】",
            "【依据出处】",
            "【独立核查】",
            "【估值参考】暂无法估值：缺数据（缺少最新财报）；不确定性：high",
            "【已知风险】",
            f"【系统链接】https://example.test/stock-agent/security/{sec.id}",
            "不构成投资建议",
        ):
            assert marker in body, marker
        run = db.scalars(select(OpportunityMailRun)).all()[-1]
        detail = json.loads(run.detail_json)
        valuation_trace = detail["pipeline"]["items"][0]["valuation"]
        assert valuation_trace["valuable"] is False
        assert valuation_trace["missing_data"] == ["缺少最新财报"]


def test_valuation_invalid_output_skips_item_with_trace_and_cache(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    with factory() as db:
        _security(db)
        _hit(db)
        client = FakeModelClient(
            {
                "valuation": {
                    "valuable": True,
                    "summary": "很便宜但无出处",
                    "evidence": [{"fact": "股息率 4.5%", "source": {"title": "无日期"}}],
                    "key_assumptions": [],
                }
            }
        )
        result, _ = _run_pipeline(db, settings, client=client)
        assert result["items"] == []
        assert [call["layer"] for call in client.calls] == ["L2", "L3", "valuation"]
        trace = result["report"]["items"][0]
        assert trace["status"] == "failed_valuation"
        assert "缺少带出处的证据或关键假设" in trace["reason"]
        failures = result["report"]["failures"]
        assert failures and failures[0]["stage"] == "valuation"
        cache_row = db.scalar(
            select(OpportunityModelCache).where(OpportunityModelCache.layer == "valuation")
        )
        assert cache_row is not None and cache_row.status == "invalid"
        assert "解析或校验失败" in cache_row.error


def test_l4_failure_does_not_send_and_records_degraded_run(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    sent: list[tuple[str, str]] = []
    with factory() as db:
        _security(db)
        _hit(db)
        opportunity_mail.set_enabled(db, True)
        client = FakeModelClient(
            {"L4": opportunity_pipeline.ModelCallResult(ok=False, error="请求超时")}
        )
        result = opportunity_mail.run_opportunity_check(
            db,
            settings,
            composer=_composer(client),
            sender=_fake_sender(sent),
            now=NOW,
        )
        assert result["status"] == "degraded_pipeline_failed"
        assert result["sent"] == 0
        assert sent == []
        assert db.scalars(select(OpportunityMailItem)).all() == []
        run = db.scalars(select(OpportunityMailRun)).all()[-1]
        assert run.status == "degraded_pipeline_failed"
        assert "L4 成稿失败" in run.reason and "请求超时" in run.reason
        detail = json.loads(run.detail_json)
        assert detail["pipeline"]["status"] == "failed"
        assert detail["pipeline"]["failures"][0]["stage"] == "L4"
        # L4 失败也缓存，不重复烧钱
        cache_row = db.scalar(
            select(OpportunityModelCache).where(OpportunityModelCache.layer == "L4")
        )
        assert cache_row is not None and cache_row.status == "failed"


def test_l4_truncated_length_retries_with_larger_limit_and_renders_seven_items(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    sent: list[tuple[str, str]] = []
    with factory() as db:
        for index in range(1, 8):
            code = f"{index:06d}"
            _security(db, code=code, name=f"样本{index}")
            _hit(db, code=code, name=f"样本{index}", rank=index)
        opportunity_mail.set_enabled(db, True)
        truncated = opportunity_pipeline.ModelCallResult(
            ok=True,
            content='{"items":[{"market":"A","code":"000001","basis":"每日规则筛',
            usage={"prompt_tokens": 4000, "completion_tokens": 4560, "total_tokens": 8560},
            model="strong-test-model",
            latency_ms=7,
            finish_reason="length",
        )
        client = FakeModelClient({"L4": [truncated, None]})
        result = opportunity_mail.run_opportunity_check(
            db,
            settings,
            composer=_composer(client),
            sender=_fake_sender(sent),
            now=NOW,
        )
        assert result["status"] == "sent"
        assert result["sent"] == 7
        assert len(sent) == 1
        subject, body = sent[0]
        assert subject.startswith("机会邮件：7 条")
        assert body.count("【标的】") == 7
        for marker in (
            "【命中类别】",
            "【关键数字】",
            "【依据出处】",
            "【独立核查】",
            "【估值参考】",
            "【已知风险】",
            "【系统链接】",
            "不构成投资建议",
        ):
            assert marker in body, marker
        l4_calls = [call for call in client.calls if call["layer"] == "L4"]
        assert [call["max_tokens"] for call in l4_calls] == [
            opportunity_pipeline.max_tokens_for_layer("L4", item_count=7),
            opportunity_pipeline.L4_RETRY_MAX_TOKENS,
        ]
        pipeline = result["pipeline"]
        assert pipeline["status"] == "ok"
        assert pipeline["stages"]["L4"]["calls"] == 2
        assert pipeline["stages"]["L4"]["passed"] == 1
        assert pipeline["usage"]["L4"]["calls"] == 2
        assert pipeline["usage"]["L4"]["output_tokens"] >= 4560
        assert any("提高 max_tokens 至 8192 重试一次" in w for w in pipeline["warnings"])
        usage_row = db.scalar(select(RangeUsage).where(RangeUsage.layer == "L4"))
        assert usage_row is not None and usage_row.calls == 2
        cache_row = db.scalar(
            select(OpportunityModelCache).where(OpportunityModelCache.layer == "L4")
        )
        assert cache_row is not None and cache_row.status == "ok"
        assert cache_row.prompt_version == opportunity_pipeline.PROMPT_VERSION


def test_l4_truncation_exhausted_degrades_and_invalid_cache_expires_quickly(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path, opportunity_cache_failure_ttl_minutes=360)
    sent: list[tuple[str, str]] = []
    with factory() as db:
        _security(db)
        _hit(db)
        opportunity_mail.set_enabled(db, True)
        truncated = opportunity_pipeline.ModelCallResult(
            ok=True,
            content='{"items":[',
            usage={"prompt_tokens": 1000, "completion_tokens": 1680, "total_tokens": 2680},
            model="strong-test-model",
            latency_ms=3,
            finish_reason="length",
        )
        # 第二次即使正文恰好是合法 JSON，只要 finish_reason=length 也不当作成功
        complete_but_truncated = opportunity_pipeline.ModelCallResult(
            ok=True,
            content=json.dumps(_default_response("L4", json.dumps({"items": [
                {"market": "A", "code": "600519", "scan_date": "2027-01-01"}
            ]}))),
            usage={"prompt_tokens": 1000, "completion_tokens": 900, "total_tokens": 1900},
            model="strong-test-model",
            latency_ms=3,
            finish_reason="length",
        )
        client = FakeModelClient({"L4": [truncated, complete_but_truncated]})
        result = opportunity_mail.run_opportunity_check(
            db,
            settings,
            composer=_composer(client),
            sender=_fake_sender(sent),
            now=NOW,
        )
        assert result["status"] == "degraded_pipeline_failed"
        assert result["sent"] == 0
        assert sent == []
        assert db.scalars(select(OpportunityMailItem)).all() == []
        assert "L4 输出被截断" in result["reason"]
        assert "finish_reason=length" in result["reason"]
        l4_calls = [call for call in client.calls if call["layer"] == "L4"]
        assert [call["max_tokens"] for call in l4_calls] == [
            opportunity_pipeline.max_tokens_for_layer("L4", item_count=1),
            opportunity_pipeline.L4_RETRY_MAX_TOKENS,
        ]
        pipeline = result["pipeline"]
        assert pipeline["status"] == "failed"
        assert pipeline["failures"][-1]["stage"] == "L4"
        assert pipeline["failures"][-1]["max_tokens"] == opportunity_pipeline.L4_RETRY_MAX_TOKENS
        assert pipeline["failures"][-1]["finish_reason"] == "length"
        cache_row = db.scalar(
            select(OpportunityModelCache).where(OpportunityModelCache.layer == "L4")
        )
        assert cache_row is not None and cache_row.status == "invalid"
        assert "截断" in cache_row.error
        expires = cache_row.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        expected = NOW + timedelta(minutes=opportunity_pipeline.INVALID_CACHE_TTL_MINUTES)
        assert expected == NOW + timedelta(minutes=30)
        assert expires == expected

        # 31 分钟后 invalid 缓存已过期：允许只重跑 L4 并成功成稿
        fresh_client = FakeModelClient()
        later = opportunity_mail.run_opportunity_check(
            db,
            settings,
            composer=_composer(fresh_client),
            sender=_fake_sender(sent),
            now=NOW + timedelta(minutes=31),
        )
        assert later["status"] == "sent"
        assert later["sent"] == 1
        assert [call["layer"] for call in fresh_client.calls] == ["L4"]
        assert later["pipeline"]["cache"]["hits"] == 3
        updated = db.scalar(
            select(OpportunityModelCache).where(OpportunityModelCache.layer == "L4")
        )
        assert updated is not None and updated.status == "ok"


def test_l4_truncated_json_without_finish_reason_retries_on_output_limit(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    with factory() as db:
        _security(db)
        _hit(db)
        items = _candidates(db, settings)
        truncated = opportunity_pipeline.ModelCallResult(
            ok=True,
            content='{"items":[{"market":"A"',
            usage={"prompt_tokens": 900, "completion_tokens": 1680, "total_tokens": 2580},
            model="strong-test-model",
            latency_ms=4,
            finish_reason="",
        )
        client = FakeModelClient({"L4": [truncated, None]})
        result, _ = _run_pipeline(db, settings, client=client, items=items)
        assert result["report"]["status"] == "ok"
        assert len(result["items"]) == 1
        l4_calls = [call for call in client.calls if call["layer"] == "L4"]
        assert [call["max_tokens"] for call in l4_calls] == [
            opportunity_pipeline.max_tokens_for_layer("L4", item_count=1),
            opportunity_pipeline.L4_RETRY_MAX_TOKENS,
        ]
        assert any("疑似被截断" in w for w in result["report"]["warnings"])


def test_l4_cache_version_change_ignores_old_invalid_cache(tmp_path, monkeypatch):
    factory = _factory()
    settings = _settings(tmp_path)
    real_version = opportunity_pipeline.PROMPT_VERSION
    with factory() as db:
        _security(db)
        _hit(db)
        items = _candidates(db, settings)
        monkeypatch.setattr(opportunity_pipeline, "PROMPT_VERSION", "opportunity-pipeline-v1")
        truncated = opportunity_pipeline.ModelCallResult(
            ok=True,
            content='{"items":[{"market":"A","code":"600519"',
            usage={"prompt_tokens": 800, "completion_tokens": 1680, "total_tokens": 2480},
            model="strong-test-model",
            finish_reason="length",
        )
        old_client = FakeModelClient({"L4": truncated})
        old_result, _ = _run_pipeline(db, settings, client=old_client, items=items)
        assert old_result["report"]["status"] == "failed"
        old_row = db.scalar(
            select(OpportunityModelCache).where(
                OpportunityModelCache.layer == "L4",
                OpportunityModelCache.prompt_version == "opportunity-pipeline-v1",
            )
        )
        assert old_row is not None and old_row.status == "invalid"

        monkeypatch.setattr(opportunity_pipeline, "PROMPT_VERSION", real_version)
        new_client = FakeModelClient()
        new_result, _ = _run_pipeline(
            db, settings, client=new_client, items=items, now=NOW + timedelta(minutes=1)
        )
        assert new_result["report"]["status"] == "ok"
        assert len(new_result["items"]) == 1
        assert [call["layer"] for call in new_client.calls] == [
            "L2",
            "L3",
            "valuation",
            "L4",
        ]
        assert new_result["report"]["cache"]["hits"] == 0
        db.refresh(old_row)
        assert old_row.hit_count == 0
        new_row = db.scalar(
            select(OpportunityModelCache).where(
                OpportunityModelCache.layer == "L4",
                OpportunityModelCache.prompt_version == real_version,
            )
        )
        assert new_row is not None and new_row.status == "ok"


def test_each_email_capped_at_10_dedup_and_next_batch(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path, opportunity_daily_fuel_budget=100000)
    sent: list[tuple[str, str]] = []
    with factory() as db:
        for index in range(1, 13):
            code = f"{index:06d}"
            _security(db, code=code, name=f"样本{index}")
            _hit(db, code=code, name=f"样本{index}", rank=index)
        opportunity_mail.set_enabled(db, True)
        client = FakeModelClient()
        first = opportunity_mail.run_opportunity_check(
            db,
            settings,
            composer=_composer(client),
            sender=_fake_sender(sent),
            now=NOW,
        )
        assert first["status"] == "sent"
        assert first["sent"] == 10
        assert len(sent) == 1
        subject, body = sent[0]
        assert subject.startswith("机会邮件：10 条")
        for marker in (
            "【标的】",
            "【命中类别】",
            "【关键数字】",
            "【依据出处】",
            "【独立核查】",
            "【估值参考】",
            "【已知风险】",
            "【系统链接】",
            "不构成投资建议",
        ):
            assert marker in body, marker
        assert body.count("【标的】") == 10
        assert db.scalars(select(OpportunityMailItem)).all().__len__() == 10
        calls_after_first = len(client.calls)
        assert calls_after_first == 10 * 3 + 1
        l4_calls = [call for call in client.calls if call["layer"] == "L4"]
        assert len(l4_calls) == 1
        assert l4_calls[0]["max_tokens"] == opportunity_pipeline.max_tokens_for_layer(
            "L4", item_count=10
        )
        assert l4_calls[0]["max_tokens"] == 6000
        # 第二轮发剩余 2 条
        second = opportunity_mail.run_opportunity_check(
            db,
            settings,
            composer=_composer(client),
            sender=_fake_sender(sent),
            now=NOW + timedelta(hours=1),
        )
        assert second["status"] == "sent"
        assert second["sent"] == 2
        assert body.count("【标的】") == 10
        assert db.scalars(select(OpportunityMailItem)).all().__len__() == 12
        # 第三轮无新命中：安静返回，不调模型、不发信
        calls_before_third = len(client.calls)
        third = opportunity_mail.run_opportunity_check(
            db,
            settings,
            composer=_composer(client),
            sender=_fake_sender(sent),
            now=NOW + timedelta(hours=2),
        )
        assert third["status"] == "no_hits"
        assert len(client.calls) == calls_before_third
        assert len(sent) == 2


def test_switch_off_and_no_hits_are_quiet(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    sent: list[tuple[str, str]] = []
    with factory() as db:
        opportunity_mail.set_enabled(db, False)
        client = FakeModelClient()
        off = opportunity_mail.run_opportunity_check(
            db, settings, composer=_composer(client), sender=_fake_sender(sent), now=NOW
        )
        assert off["status"] == "disabled"
        assert client.calls == []
        assert db.scalars(select(OpportunityModelCache)).all() == []
        assert db.scalars(select(OpportunityMailRun)).all() == []
        opportunity_mail.set_enabled(db, True)
        none = opportunity_mail.run_opportunity_check(
            db, settings, composer=_composer(client), sender=_fake_sender(sent), now=NOW
        )
        assert none["status"] == "no_hits"
        assert client.calls == []
        assert sent == []


# ---------------------------------------------------------------- 缓存


def test_cache_hits_avoid_model_calls_and_usage_and_invalidate(tmp_path, monkeypatch):
    factory = _factory()
    settings = _settings(tmp_path)
    with factory() as db:
        _security(db)
        _hit(db)
        items = _candidates(db, settings)
        client = FakeModelClient()
        first, _ = _run_pipeline(db, settings, client=client, items=items)
        assert first["report"]["status"] == "ok"
        assert len(client.calls) == 4
        rows = db.scalars(select(RangeUsage)).all()
        assert {row.layer: row.calls for row in rows} == {
            "L2": 1,
            "L3": 1,
            "valuation": 1,
            "L4": 1,
        }
        assert all(row.total_tokens == 180 and row.fuel_units == 1 for row in rows)

        # 输入不变 → 命中缓存：不调模型、不重复记用量
        second, _ = _run_pipeline(
            db, settings, client=client, items=items, now=NOW + timedelta(hours=1)
        )
        assert second["report"]["status"] == "ok"
        assert second["report"]["cache"] == {"enabled": True, "hits": 4, "misses": 0}
        assert len(client.calls) == 4
        usage_after = db.scalars(select(RangeUsage)).all()
        assert all(row.calls == 1 for row in usage_after)
        cache_rows = db.scalars(select(OpportunityModelCache)).all()
        assert len(cache_rows) == 4
        assert sum(row.hit_count for row in cache_rows) == 4
        assert all(row.status == "ok" for row in cache_rows)

        # 输入（事实摘要）变化 → 缓存失效，重新调用
        changed = [dict(items[0])]
        changed[0]["snapshot"] = {**items[0]["snapshot"], "pe_ttm": 11.0}
        changed[0]["key_numbers"] = ["PE(TTM) 11.00"]
        client2 = FakeModelClient()
        third, _ = _run_pipeline(
            db, settings, client=client2, items=changed, now=NOW + timedelta(hours=2)
        )
        assert third["report"]["status"] == "ok"
        assert len(client2.calls) == 4

        # 模型变化 → 强模型三层失效，L2 仍命中缓存
        other_model_settings = replace(settings, opportunity_strong_model="strong-other-model")
        client3 = FakeModelClient()
        fourth, _ = _run_pipeline(
            db,
            other_model_settings,
            client=client3,
            items=items,
            now=NOW + timedelta(hours=3),
        )
        assert fourth["report"]["status"] == "ok"
        assert [call["layer"] for call in client3.calls] == ["L3", "valuation", "L4"]
        assert all(call["model"] == "strong-other-model" for call in client3.calls)

        # prompt 版本变化 → 全部失效
        monkeypatch.setattr(opportunity_pipeline, "PROMPT_VERSION", "v2-test")
        client4 = FakeModelClient()
        fifth, _ = _run_pipeline(
            db,
            settings,
            client=client4,
            items=items,
            now=NOW + timedelta(hours=4),
        )
        assert fifth["report"]["status"] == "ok"
        assert len(client4.calls) == 4

        # 过期失效：推进到 TTL（168h）之后 → 重新调用
        client5 = FakeModelClient()
        sixth, _ = _run_pipeline(
            db,
            settings,
            client=client5,
            items=items,
            now=NOW + timedelta(hours=172),
        )
        assert sixth["report"]["status"] == "ok"
        assert len(client5.calls) == 4


def test_failed_mode_cached_with_shorter_ttl_and_not_burned_repeatedly(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path, opportunity_cache_failure_ttl_minutes=60)
    with factory() as db:
        _security(db)
        _hit(db)
        items = _candidates(db, settings)
        timeout = opportunity_pipeline.ModelCallResult(ok=False, error="请求超时")
        client = FakeModelClient({"L2": timeout})
        first, _ = _run_pipeline(db, settings, client=client, items=items)
        assert first["report"]["status"] == "failed"
        assert len(client.calls) == 1
        cache_row = db.scalar(
            select(OpportunityModelCache).where(OpportunityModelCache.layer == "L2")
        )
        assert cache_row is not None and cache_row.status == "failed"
        assert cache_row.expires_at is not None
        expected = NOW + timedelta(minutes=60)
        expires = cache_row.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        assert expires == expected

        # 失败缓存期内不重复调模型
        second, _ = _run_pipeline(
            db,
            settings,
            client=client,
            items=items,
            now=NOW + timedelta(minutes=5),
        )
        assert second["report"]["status"] == "failed"
        assert len(client.calls) == 1
        assert second["report"]["cache"]["hits"] == 1
        assert second["report"]["failures"][0]["cached"] is True
        assert db.scalars(select(RangeUsage)).all() == []

        # 失败缓存过期后允许重试
        third, _ = _run_pipeline(
            db,
            settings,
            client=client,
            items=items,
            now=NOW + timedelta(minutes=61),
        )
        assert third["report"]["status"] == "failed"
        assert len(client.calls) == 2


def test_cache_is_per_account_and_separate_from_send_dedup(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    with factory() as db:
        db.add_all(
            [
                AuthUser(
                    id=1,
                    username="owner",
                    password_hash="hash-owner",
                    role="owner",
                    display_name="主人",
                ),
                AuthUser(
                    id=2,
                    username="member",
                    password_hash="hash-member",
                    role="user",
                    display_name="普通",
                ),
            ]
        )
        _security(db)
        _hit(db)
        db.commit()
        bind_user_scope(db, 1)
        items_owner = _candidates(db, settings)
        client = FakeModelClient()
        _run_pipeline(db, settings, client=client, items=items_owner)
        assert len(client.calls) == 4
        owner_stats = opportunity_pipeline.cache_stats(db, settings, now=NOW)
        assert owner_stats["entries"] == 4 and owner_stats["hits"] == 0

        bind_user_scope(db, 2)
        _hit(db)
        items_member = _candidates(db, settings)
        client_member = FakeModelClient()
        def empty_provider(*_args):
            return []

        _run_pipeline(
            db,
            settings,
            client=client_member,
            items=items_member,
            provider=empty_provider,
        )
        assert len(client_member.calls) == 4  # 看不到账号 1 的缓存
        member_stats = opportunity_pipeline.cache_stats(db, settings, now=NOW)
        assert member_stats["entries"] == 4
        bind_user_scope(db, 1)
        assert opportunity_pipeline.cache_stats(db, settings, now=NOW)["entries"] == 4

        # 缓存与 30 天发送去重不是一回事：删掉已发去重记录后重建候选，模型仍命中缓存
        bind_user_scope(db, 2)
        sent: list[tuple[str, str]] = []
        opportunity_mail.set_enabled(db, True)
        first = opportunity_mail.run_opportunity_check(
            db,
            settings,
            composer=_composer(client_member, provider=empty_provider),
            sender=_fake_sender(sent),
            now=NOW,
        )
        assert first["status"] == "sent"
        assert len(client_member.calls) == 4  # 输入与直跑一致 → 全部命中缓存
        for row in db.scalars(select(OpportunityMailItem)).all():
            db.delete(row)
        db.commit()
        again = opportunity_mail.run_opportunity_check(
            db,
            settings,
            composer=_composer(client_member, provider=empty_provider),
            sender=_fake_sender(sent),
            now=NOW + timedelta(minutes=30),
        )
        # L4 在第一次发送时已经算过（缓存 key 与 30 天去重无关），本轮全部命中
        assert again["status"] == "sent"
        assert len(client_member.calls) == 4
        assert len(sent) == 2
        assert db.scalars(select(OpportunityMailItem)).all().__len__() == 1


# ---------------------------------------------------------------- 预算与换算


def test_budget_enforced_before_each_call_and_mid_pipeline_degrades(tmp_path, monkeypatch, caplog):
    factory = _factory()
    settings = _settings(tmp_path, opportunity_daily_fuel_budget=4)
    sent: list[tuple[str, str]] = []
    events: list[tuple[str, str]] = []
    original_enforce = range_usage.enforce_budget

    def spy_enforce(db, settings_arg=None, *, layer="L4", estimated_fuel=0, now=None):
        events.append(("budget", layer))
        assert estimated_fuel >= 1
        return original_enforce(
            db, settings_arg, layer=layer, estimated_fuel=estimated_fuel, now=now
        )

    monkeypatch.setattr(range_usage, "enforce_budget", spy_enforce)
    with factory() as db:
        _security(db)
        _hit(db)
        opportunity_mail.set_enabled(db, True)
        base_client = FakeModelClient()

        class SpyClient(opportunity_pipeline.ModelClient):
            def complete(self, *, layer, model, system, user, max_tokens):
                events.append(("model", layer))
                return base_client.complete(
                    layer=layer, model=model, system=system, user=user, max_tokens=max_tokens
                )

        with caplog.at_level("WARNING"):
            result = opportunity_mail.run_opportunity_check(
                db,
                settings,
                composer=_composer(SpyClient()),
                sender=_fake_sender(sent),
                now=NOW,
            )
        assert result["status"] == "degraded_budget_exceeded"
        assert result["sent"] == 0
        assert sent == []
        # 预算顺序：L2 先算再调、L3 先算再调、估值员预估 3>剩余被拦下，不调模型
        assert events == [
            ("budget", "L2"),
            ("model", "L2"),
            ("budget", "L3"),
            ("model", "L3"),
            ("budget", "valuation"),
        ]
        assert db.scalars(select(OpportunityMailItem)).all() == []
        run = db.scalars(select(OpportunityMailRun)).all()[-1]
        assert run.status == "degraded_budget_exceeded"
        detail = json.loads(run.detail_json)
        assert detail["pipeline"]["status"] == "degraded_budget"
        assert detail["pipeline"]["failures"][-1]["stage"] == "budget"
        usage = {row.layer: row for row in db.scalars(select(RangeUsage)).all()}
        assert set(usage) == {"L2", "L3"}
        assert all(row.calls == 1 and row.total_tokens == 180 for row in usage.values())
        assert any("预算闸门降级" in record.message for record in caplog.records)


def test_scheduled_wrapper_injects_pipeline_composer(monkeypatch):
    captured = {}

    class DummySession:
        def close(self):
            pass

    def fake_check(_db, _settings, **kwargs):
        captured.update(kwargs)
        return {"status": "ok"}

    monkeypatch.setattr(opportunity_mail, "owner_session", lambda: DummySession())
    monkeypatch.setattr(opportunity_mail, "run_opportunity_check", fake_check)
    result = opportunity_mail.run_scheduled_opportunity_mail(Settings())
    assert result["status"] == "ok"
    assert captured["composer"] is opportunity_pipeline.run_opportunity_pipeline


def test_openai_client_passes_effort_and_falls_back_without_it(monkeypatch):
    import openai

    from stock_agent import connections

    calls = []

    class FakeUsage:
        prompt_tokens = 11
        completion_tokens = 7
        total_tokens = 18

        def model_dump(self, mode="json"):
            return {
                "prompt_tokens": 11,
                "completion_tokens": 7,
                "total_tokens": 18,
            }

    class FakeOpenAI:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        def _create(self, **kwargs):
            calls.append(kwargs)
            if "reasoning_effort" in kwargs:
                raise RuntimeError("reasoning_effort is not supported by this model")
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content='{"decision":"continue"}'),
                        finish_reason="length",
                    )
                ],
                usage=FakeUsage(),
                model="fake-actual-model",
            )

    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    monkeypatch.setattr(
        connections,
        "llm_config",
        lambda _settings: connections.LlmConfig(
            api_key="test-key",
            base_url="http://127.0.0.1:1/v1",
            model="fake",
            source="env",
        ),
    )
    settings = _settings(Path("/tmp/opportunity-client-test"))
    client = opportunity_pipeline.OpenAIModelClient(settings)
    result = client.complete(
        layer="L2", model="fast-test-model", system="s", user="u", max_tokens=200
    )
    assert result.ok is True
    assert result.content == '{"decision":"continue"}'
    assert result.usage == {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}
    assert result.model == "fake-actual-model"
    assert result.finish_reason == "length"
    assert len(calls) == 2
    assert calls[0]["reasoning_effort"] == "low"
    assert "reasoning_effort" not in calls[1]
    assert calls[1]["model"] == "fast-test-model"
    assert calls[1]["max_tokens"] == 200


def test_provider_fuel_field_preferred_and_conversion_configurable(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path, opportunity_fuel_per_1k_tokens=2.0)
    assert range_usage.fuel_from_tokens(2500, settings) == 5
    assert range_usage.fuel_from_tokens(1, settings) == 1
    assert range_usage.fuel_from_tokens(0, settings) == 0
    assert (
        range_usage.fuel_per_1k_tokens(replace(settings, opportunity_fuel_per_1k_tokens=0))
        == range_usage.DEFAULT_FUEL_PER_1K_TOKENS
    )
    info = range_usage.fuel_conversion_info(settings)
    assert info["env_name"] == "OPPORTUNITY_FUEL_PER_1K_TOKENS"
    assert info["factor_per_1k_tokens"] == 2.0
    assert "未给出" in info["note"] and "不是官方" in info["note"]
    assert range_usage.extract_fuel_units(
        {"fuel_units": 7, "total_tokens": 2500}, total_tokens=2500, settings=settings
    ) == (7, "provider:fuel_units")
    assert range_usage.extract_fuel_units(
        {"total_tokens": 2500}, total_tokens=2500, settings=settings
    ) == (5, "configured_estimate")

    with factory() as db:
        _security(db)
        _hit(db)
        client = FakeModelClient(
            usage={"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 250}
        )
        result, _ = _run_pipeline(db, settings, client=client)
        assert result["report"]["status"] == "ok"
        rows = db.scalars(select(RangeUsage)).all()
        assert all(row.fuel_units == 1 for row in rows)  # ceil(250 * 2 / 1000) = 1
        assert result["report"]["usage"]["L2"]["fuel_units"] == 1

    factory = _factory()
    with factory() as db:
        _security(db)
        _hit(db)
        client = FakeModelClient(
            usage={
                "prompt_tokens": 100,
                "completion_tokens": 50,
                "total_tokens": 150,
                "fuel_units": 7,
            }
        )
        result, _ = _run_pipeline(db, settings, client=client)
        assert result["report"]["status"] == "ok"
        rows = db.scalars(select(RangeUsage)).all()
        assert all(row.fuel_units == 7 for row in rows)
        assert result["report"]["usage"]["L2"]["fuel_units"] == 7


# ---------------------------------------------------------------- 公告摘录与状态接口


def test_announcements_use_local_excerpt_and_failures_are_warnings(tmp_path, monkeypatch):
    factory = _factory()
    settings = _settings(tmp_path)
    with factory() as db:
        sec = _security(db)
        _hit(db)
        db.add(
            Document(
                security_id=sec.id,
                doc_type="annual_report",
                title="2025年年度报告",
                published_at="2026-03-20",
                source_name="巨潮资讯",
                source_url="https://example.test/2025.pdf",
                text_content="年度报告正文：" + "很长内容" * 100,
            )
        )
        db.commit()
        client = FakeModelClient()
        result, _ = _run_pipeline(db, settings, client=client, provider=None)
        assert result["report"]["status"] == "ok"
        l3_call = next(call for call in client.calls if call["layer"] == "L3")
        announcements = json.loads(l3_call["user"])["announcements"]
        assert announcements[0]["title"] == "2025年年度报告"
        assert announcements[0]["excerpt"].startswith("年度报告正文")
        assert len(announcements[0]["excerpt"]) <= opportunity_pipeline.MAX_EXCERPT_CHARS + 1

        # 公告提供方报错：只记 warning，不拦 L3 流水线
        def boom(*_args):
            raise RuntimeError("公告源超时")

        result2, _ = _run_pipeline(db, settings, client=FakeModelClient(), provider=boom)
        assert result2["report"]["status"] == "ok"
        assert any("公告摘录获取失败" in item for item in result2["report"]["warnings"])

        # 实时公告标题抓取失败也只记 warning
        live_settings = replace(settings, opportunity_live_announcements=True)

        def live_boom(*_args):
            raise RuntimeError("东财 502")

        monkeypatch.setattr(opportunity_pipeline, "_live_announcements", live_boom)
        factory2 = _factory()
        with factory2() as db2:
            _security(db2)
            _hit(db2)
            result3, _ = _run_pipeline(
                db2, live_settings, client=FakeModelClient(), provider=None
            )
            assert result3["report"]["status"] == "ok"
            assert any("实时获取失败" in item for item in result3["report"]["warnings"])


def test_live_announcements_fetch_pdf_excerpt_for_material_titles(tmp_path, monkeypatch):
    from stock_agent.sources import disclosures

    class FakeSource:
        def list(self, _candidate, _since):
            return [
                disclosures.DisclosureItem(
                    title="2026年年度报告",
                    published_at="2026-12-30",
                    source_name="巨潮资讯",
                    source_url="https://example.test/annual.pdf",
                    doc_type="annual_report",
                ),
                disclosures.DisclosureItem(
                    title="关于召开股东会的通知",
                    published_at="2026-12-20",
                    source_name="巨潮资讯",
                    source_url="https://example.test/notice.pdf",
                    doc_type="announcement",
                ),
            ]

    monkeypatch.setattr(
        disclosures, "list_disclosures", lambda *_a, **_k: FakeSource().list(None, None)
    )
    fetched = []

    def fake_excerpt(url):
        fetched.append(url)
        return "年度报告摘录：公司 2026 年分红与回购情况。"

    monkeypatch.setattr(opportunity_pipeline, "_fetch_pdf_excerpt", fake_excerpt)
    settings = _settings(tmp_path, opportunity_live_announcements=True)
    item = {"market": "A", "code": "600519", "name": "贵州茅台", "industry": "白酒"}
    rows = opportunity_pipeline._live_announcements(item, settings, NOW)
    assert fetched == ["https://example.test/annual.pdf"]
    material = next(row for row in rows if row["title"] == "2026年年度报告")
    assert material["excerpt"].startswith("年度报告摘录")
    notice = next(row for row in rows if row["title"] == "关于召开股东会的通知")
    assert notice["excerpt"] == ""


def test_default_models_are_configurable_and_effort_defaults_low(tmp_path):
    settings = Settings()
    assert settings.opportunity_fast_model == "deepseek-v4.1-flash-economy"
    assert settings.opportunity_strong_model == "kimi-k3.1-pro"
    assert settings.opportunity_reasoning_effort == "low"
    assert settings.opportunity_live_announcement_excerpts is True
    overridden = _settings(
        tmp_path,
        opportunity_fast_model="custom-fast",
        opportunity_strong_model="custom-strong",
        opportunity_reasoning_effort="",
    )
    assert opportunity_pipeline.model_for_layer(overridden, "L2") == "custom-fast"
    for layer in ("L3", "valuation", "L4"):
        assert opportunity_pipeline.model_for_layer(overridden, layer) == "custom-strong"


@pytest.fixture()
def api_env(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'opportunity-pipeline-api.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(database, "_test_default_user_id", None)
    monkeypatch.setattr(auth, "auth_enabled", lambda: True)
    auth_routes.reset_login_rate_limit()
    isolated_settings = _settings(
        tmp_path,
        alert_mail_env_file=tmp_path / "missing-alert-mail.env",
        opportunity_daily_fuel_budget=14285,
    )
    monkeypatch.setattr(web, "settings", isolated_settings)
    with factory() as db:
        db.add_all(
            [
                AuthUser(
                    id=1,
                    username="owner",
                    password_hash=auth.hash_password("owner-pass-123"),
                    role="owner",
                    display_name="主人",
                ),
                AuthUser(
                    id=2,
                    username="member",
                    password_hash=auth.hash_password("member-pass-123"),
                    role="user",
                    display_name="普通同事",
                ),
            ]
        )
        db.commit()
    yield SimpleNamespace(engine=engine, factory=factory, settings=isolated_settings)
    engine.dispose()


def _client() -> TestClient:
    return TestClient(web.app, base_url="http://127.0.0.1:8766")


def _login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


def test_opportunity_mail_api_shows_pipeline_cache_and_owner_only(api_env):
    client = _client()
    _login(client, "owner", "owner-pass-123")
    with api_env.factory() as db:
        bind_user_scope(db, 1)
        _security(db)
        _hit(db)
        opportunity_mail.set_enabled(db, False)
        client_model = FakeModelClient()
        items = _candidates(db, api_env.settings)
        api_now = datetime.now(UTC)
        _run_pipeline(db, api_env.settings, client=client_model, items=items, now=api_now)
        # 再跑一次制造一次缓存命中
        _run_pipeline(
            db,
            api_env.settings,
            client=client_model,
            items=items,
            now=api_now + timedelta(hours=1),
        )
        overlay = OpportunityMailRun(
            ran_at=NOW,
            status="degraded_pipeline_failed",
            reason="L4 成稿失败：请求超时",
            detail_json=json.dumps(
                {
                    "pipeline": {
                        "status": "failed",
                        "failures": [
                            {"stage": "L4", "reason": "请求超时", "market": "A", "code": "600519"}
                        ],
                        "warnings": ["A600519 公告摘录获取失败"],
                    }
                },
                ensure_ascii=False,
            ),
        )
        db.add(overlay)
        db.commit()

    response = client.get("/api/opportunity-mail")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["enabled"] is False
    assert payload["default_enabled"] is False
    assert payload["pipeline_ready"] is True
    pipeline = payload["pipeline"]
    assert pipeline["ready"] is True
    assert pipeline["version"] == opportunity_pipeline.PROMPT_VERSION
    assert [stage["key"] for stage in pipeline["stages"]] == ["L2", "L3", "valuation", "L4"]
    assert pipeline["stages"][0]["model"] == "fast-test-model"
    assert pipeline["stages"][1]["model"] == "strong-test-model"
    assert pipeline["cache"]["enabled"] is True
    assert pipeline["cache"]["entries"] == 4
    assert pipeline["cache"]["hits"] == 4
    assert pipeline["fuel_conversion"]["env_name"] == "OPPORTUNITY_FUEL_PER_1K_TOKENS"
    assert pipeline["fuel_conversion"]["factor_per_1k_tokens"] == 1.0
    assert "不是官方" in pipeline["fuel_conversion"]["note"]
    assert [row["layer"] for row in pipeline["usage_today"]] == [
        "L2",
        "L3",
        "valuation",
        "L4",
    ]
    assert all(row["calls"] == 1 and row["fuel_units"] == 1 for row in pipeline["usage_today"])
    assert payload["last_run"]["status"] == "degraded_pipeline_failed"
    assert payload["last_run"]["detail"]["pipeline"]["failures"][0]["stage"] == "L4"
    # 状态里不出现任何密钥
    assert "sk-" not in response.text

    member = _client()
    _login(member, "member", "member-pass-123")
    assert member.get("/api/opportunity-mail").status_code == 403
    assert member.patch("/api/opportunity-mail", json={"enabled": True}).status_code == 403
    assert member.post("/api/opportunity-mail/test").status_code == 403
    assert member.get("/api/opportunity-mail").json()["detail"] == "仅主人可以执行此操作"
    own = member.get("/api/range-usage")
    assert own.status_code == 200
    assert own.json()["rows"] == []
