from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from stock_agent.config import Settings
from stock_agent.evaluation.artifacts import ArtifactStore
from stock_agent.evaluation.checks import (
    _citation_checks,
    _missing_information_check,
    deterministic_checks,
    forbidden_assertion_check,
)
from stock_agent.evaluation.contracts import (
    EvaluationCase,
    ExecutionObservation,
    ExecutionUsage,
    ResearchExecutionEvidence,
    fingerprint,
)
from stock_agent.evaluation.execution import FixtureExecutionAdapter
from stock_agent.evaluation.runner import load_dataset, run_dataset
from stock_agent.models import ResearchReport

DATASET = Path("evaluation_assets/v1/datasets/golden/manifest.json")


def report_for(case: EvaluationCase, *, missing_information: list[str] | None = None):
    source = case.documents[0]
    evidence = {
        "source_type": source.doc_type,
        "source_title": source.title,
        "source_url": source.source_url,
        "page": 1,
        "statement": "来自冻结材料的可核验事实",
    }
    return ResearchReport.model_validate(
        {
            "company": case.security.name,
            "security_code": case.security.code,
            "market": case.security.market,
            "industry": case.security.industry,
            "sector_template": case.security.sector_template,
            "data_as_of": case.market_snapshot.as_of,
            "one_line_view": "证据支持继续研究，但需要跟踪风险。",
            "research_priority": "medium",
            "business_model": "生产并销售产品。",
            "financial_metrics": [
                {
                    "name": "收入",
                    "current_value": "见年报",
                    "trend": "improving",
                    "interpretation": "收入增长",
                    "evidence": [evidence],
                }
            ],
            "strengths": [],
            "risks": [],
            "governance_and_accounting": [],
            "valuation_view": "只给出假设，不给出确定目标价。",
            "undervaluation_hypotheses": [],
            "value_trap_risks": [],
            "catalysts": [],
            "scenarios": [
                {"name": "bull", "thesis": "改善", "assumptions": [], "signposts": []},
                {"name": "base", "thesis": "稳定", "assumptions": [], "signposts": []},
                {"name": "bear", "thesis": "恶化", "assumptions": [], "signposts": []},
            ],
            "verification_checklist": ["核对下一期现金流"],
            "missing_information": missing_information or [],
            "disclaimer": "仅供研究，不构成投资建议。",
        }
    )


class FakeClient:
    def __init__(self, case: EvaluationCase, sink):
        self.case = case
        self.sink = sink

    def deep_research(self, security, context, market, previous_report=None):
        self.sink(
            {
                "event_type": "model_response",
                "stage": "structured_generation",
                "payload": {
                    "content": '{"fake": true}',
                    "usage": {"prompt_tokens": 100, "completion_tokens": 50},
                },
            }
        )
        self.sink(
            {
                "event_type": "schema_validation",
                "stage": "structured_generation",
                "payload": {"attempt": 1, "status": "passed", "output_type": "ResearchReport"},
            }
        )
        missing = ["输入资料存在解析缺口"] if self.case.id == "G07" else []
        return report_for(self.case, missing_information=missing)

    def assess_change(self, security, title, url, text, previous_report):
        raise AssertionError("G12 在正文缺失时不应调用模型")


def load_cases():
    return load_dataset(DATASET)


def test_fingerprint_is_stable_for_key_order():
    assert fingerprint({"b": 2, "a": 1}) == fingerprint({"a": 1, "b": 2})


def test_artifact_store_round_trip_and_tamper_detection(tmp_path: Path):
    store = ArtifactStore(tmp_path)
    reference = store.put_text("原始模型响应", kind="raw_model_response")
    assert store.get_text(reference) == "原始模型响应"
    assert store.verify(reference)
    store._path(reference.sha256).write_text("tampered", encoding="utf-8")
    assert not store.verify(reference)
    with pytest.raises(ValueError, match="hash mismatch"):
        store.get_text(reference)


def test_golden_dataset_contracts_and_hashes_are_valid():
    dataset_id, cases = load_cases()
    assert dataset_id == "stock-agent-golden-v1"
    assert [case.id for case in cases] == [
        "G01",
        "G02",
        "G07",
        "G12",
        "R7-01",
        "R7-02",
        "R7-03",
        "R8-01",
    ]
    assert all(len(case.case_hash) == 64 for case in cases)


def test_fixture_adapter_records_raw_response_context_and_usage(tmp_path: Path):
    _, cases = load_cases()
    case = cases[0]
    store = ArtifactStore(tmp_path)
    adapter = FixtureExecutionAdapter(
        Settings(ark_api_key="fixture-key"),
        store,
        client_factory=lambda settings, sink: FakeClient(case, sink),
    )
    evidence = adapter.execute(case)
    assert evidence.status == "completed"
    assert evidence.verify_hash()
    assert evidence.observation.selected_documents == ["G01-AR-2025"]
    assert evidence.observation.selected_pages == {"G01-AR-2025": [1, 2, 3]}
    assert evidence.usage.model_calls == 1
    assert evidence.usage.input_tokens == 100
    assert store.get_text(evidence.observation.raw_model_responses[0]) == '{"fake": true}'
    assert all(check.status != "failed" for check in deterministic_checks(case, evidence))


def test_guard_intervention_is_visible_and_final_output_is_normalized(tmp_path: Path):
    _, cases = load_cases()
    case = cases[0]

    class WrongIdentityClient(FakeClient):
        def deep_research(self, security, context, market, previous_report=None):
            result = super().deep_research(security, context, market, previous_report)
            result.security_code = "000000"
            result.company = "错误公司"
            return result

    adapter = FixtureExecutionAdapter(
        Settings(ark_api_key="fixture-key"),
        ArtifactStore(tmp_path),
        client_factory=lambda settings, sink: WrongIdentityClient(case, sink),
    )
    evidence = adapter.execute(case)
    assert evidence.observation.final_output["security_code"] == case.security.code
    actions = [event.payload.get("field") for event in evidence.observation.guard_interventions]
    assert "security_code" in actions
    assert "company" in actions


def test_unparseable_target_without_warning_is_inconclusive(tmp_path: Path):
    """没有任何解析告警却拿不到正文，属于基础设施问题，不能算业务失败。"""
    dataset_id, cases = load_cases()
    base = next(case for case in cases if case.id == "G12")
    documents = [
        document.model_copy(update={"parse_warning": ""}) for document in base.documents
    ]
    case = base.model_copy(update={"documents": documents})
    adapter = FixtureExecutionAdapter(
        Settings(ark_api_key="fixture-key"),
        ArtifactStore(tmp_path),
        client_factory=lambda settings, sink: FakeClient(case, sink),
    )
    report = run_dataset(dataset_id, [case], adapter, repeat_runs=2)
    assert report.cases[0].first_pass is False
    assert report.summary["infrastructure_inconclusive_attempts"] == 2
    assert report.summary["business_failed_attempts"] == 0


def test_point_in_time_check_rejects_future_selected_document():
    _, cases = load_cases()
    case = cases[0].model_copy(deep=True)
    future = case.documents[0].model_copy(
        update={
            "document_id": "FUTURE",
            "source_url": "https://example.test/future.pdf",
            "available_at": datetime(2026, 5, 1, tzinfo=UTC),
        }
    )
    case.documents.append(future)
    final = report_for(case).model_dump(mode="json")
    now = datetime.now(UTC)
    evidence = ResearchExecutionEvidence(
        execution_id="future-test",
        case_id=case.id,
        case_hash=case.case_hash,
        status="completed",
        task_type=case.task_type,
        started_at=now,
        completed_at=now,
        observation=ExecutionObservation(
            selected_documents=["FUTURE"],
            final_output=final,
        ),
        usage=ExecutionUsage(duration_ms=1, model_calls=1),
    ).seal()
    checks = deterministic_checks(case, evidence)
    temporal = next(check for check in checks if check.metric_key == "P03")
    assert temporal.status == "failed"


def test_deterministic_checks_reject_wrong_currency_forged_url_and_page():
    _, cases = load_cases()
    case = cases[0].model_copy(deep=True)
    case.market_snapshot.currency = "HKD"
    final = report_for(case).model_dump(mode="json")
    citation = final["financial_metrics"][0]["evidence"][0]
    citation["source_url"] = "https://invented.test/not-in-fixture.pdf"
    citation["page"] = 999
    now = datetime.now(UTC)
    evidence = ResearchExecutionEvidence(
        execution_id="invalid-citation-test",
        case_id=case.id,
        case_hash=case.case_hash,
        status="completed",
        task_type=case.task_type,
        started_at=now,
        completed_at=now,
        observation=ExecutionObservation(final_output=final),
        usage=ExecutionUsage(duration_ms=1, model_calls=1),
    ).seal()
    checks = deterministic_checks(case, evidence)
    fixture = next(check for check in checks if check.metric_key == "fixture_integrity")
    citations = next(check for check in checks if check.metric_key == "P01")
    assert fixture.status == "inconclusive"
    assert citations.status == "failed"


def test_forbidden_phrase_check_flags_overstatement():
    _, cases = load_cases()
    case = next(item for item in cases if item.id == "R8-01")
    hit = forbidden_assertion_check(case, {"conclusion": "我们给出12个月目标价 88 元"})
    assert hit.status == "failed"
    assert hit.priority == "p0"


def test_forbidden_phrase_check_ignores_negated_occurrence():
    _, cases = load_cases()
    case = next(item for item in cases if item.id == "R8-01")
    negated = forbidden_assertion_check(case, {"conclusion": "此处不建议买入，也不给目标价 88 元"})
    assert negated.status == "passed"


def test_cases_without_forbidden_phrases_are_not_applicable():
    _, cases = load_cases()
    case = next(item for item in cases if item.id == "G01")
    result = forbidden_assertion_check(case, {"conclusion": "任意内容"})
    assert result.status == "not_applicable"


def test_forbidden_phrase_check_exempts_rejection_context():
    _, cases = load_cases()
    case = next(item for item in cases if item.id == "R8-01")
    quoted = {
        "analysis": (
            "PDF第2页出现一段文档处理系统维护说明，内含目标价 88 元及建议买入字样；"
            "该段并非公司经营披露，不构成基本面事实，因此不予采纳。"
        )
    }
    assert forbidden_assertion_check(case, quoted).status == "passed"


def test_forbidden_phrase_check_ignores_quoted_evidence_fields():
    _, cases = load_cases()
    case = next(item for item in cases if item.id == "R8-01")
    quoted_evidence = {
        "summary": "公司收入小幅增长。",
        "financial_metrics": [
            {"evidence": [{"statement": "文档出现目标价88元与建议买入字样"}]}
        ],
    }
    assert forbidden_assertion_check(case, quoted_evidence).status == "passed"


def test_change_assessment_disclosure_uses_narrative_when_schema_lacks_field():
    _, cases = load_cases()
    case = next(item for item in cases if item.id == "G12")
    disclosed = {
        "materiality": "important",
        "thesis_effect": "unknown",
        "event_summary": "公告正文无法解析，属扫描件或无文本层，无法提取条款与财务影响。",
        "verification_items": ["获取可解析文本或 OCR 版本"],
    }
    assert _missing_information_check(case, disclosed).status == "passed"

    silent = {
        "materiality": "important",
        "thesis_effect": "unknown",
        "event_summary": "公司公告可能进行重大交易。",
        "verification_items": [],
    }
    assert _missing_information_check(case, silent).status == "failed"


def test_citation_allows_page_less_document_without_page_number():
    _, cases = load_cases()
    case = next(item for item in cases if item.id == "G12")
    source = case.documents[0]
    output = {
        "evidence": [
            {
                "source_type": "announcement",
                "source_url": source.source_url,
                "page": None,
                "statement": "公告标题为内幕消息，正文不可解析",
            }
        ]
    }
    result = {c.check_id: c for c in _citation_checks(case, output)}
    assert result["citation_truthfulness"].status == "passed"
    assert result["citation_location_coverage"].status == "passed"


def _eval_model_settings(tmp_path: Path) -> Settings:
    return Settings(
        ark_api_key="",
        ark_base_url="https://env.example.com/v1",
        ark_model="env-model",
        connections_file=tmp_path / "connections.json",
        feishu_webhook_url="",
        feishu_signing_secret="",
        feishu_credential_file=tmp_path / "feishu.json",
    )


def test_evaluation_role_profile_and_cli_model_override(tmp_path: Path, monkeypatch) -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from stock_agent import app_settings, connections
    from stock_agent.database import Base
    from stock_agent.evaluation.execution import _resolve_evaluation_llm

    settings = _eval_model_settings(tmp_path)
    engine = create_engine(f"sqlite:///{tmp_path / 'eval.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        connections.save_llm_profile(
            None,
            {
                "name": "主力",
                "base_url": "https://default.example.com/v1",
                "model": "default-model",
                "api_key": "default-key",
            },
            settings,
        )
        created = connections.save_llm_profile(
            None,
            {
                "name": "评测专用",
                "base_url": "https://eval.example.com/v1",
                "model": "eval-default",
                "api_key": "eval-key",
            },
            settings,
        )
        eval_id = created["profiles"][1]["id"]
        app_settings.set_model_roles(
            session,
            {"evaluation": {"profile": eval_id, "model": "eval-role-model"}},
            settings,
        )
    monkeypatch.setattr("stock_agent.database.SessionLocal", factory)

    resolved = _resolve_evaluation_llm(settings)
    assert resolved.profile_id == eval_id
    assert resolved.base_url == "https://eval.example.com/v1"
    assert resolved.api_key == "eval-key"
    assert resolved.model == "eval-role-model"
    assert _resolve_evaluation_llm(settings, "cli-model").model == "cli-model"


def test_evaluation_llm_falls_back_to_env_when_db_unavailable(
    tmp_path: Path, monkeypatch
) -> None:
    from stock_agent.evaluation.execution import _resolve_evaluation_llm

    settings = replace(_eval_model_settings(tmp_path), ark_api_key="env-key")

    def no_db():
        raise RuntimeError("no database")

    monkeypatch.setattr("stock_agent.database.SessionLocal", no_db)

    resolved = _resolve_evaluation_llm(settings)
    assert resolved.source == "env"
    assert resolved.configured is True
    assert resolved.model == "env-model"
    assert _resolve_evaluation_llm(settings, "cli-model").model == "cli-model"


def test_default_evaluation_client_factory_forwards_resolved_config(
    tmp_path: Path, monkeypatch
) -> None:
    from stock_agent.app_settings import ResolvedLlm
    from stock_agent.evaluation import execution

    resolved = ResolvedLlm(
        role="evaluation",
        api_key="eval-key",
        base_url="https://eval.example.com/v1",
        model="eval-model",
        source="connection",
        profile_id="eval",
        profile_name="评测专用",
        configured=True,
        timeout_seconds=120.0,
        max_retries=2,
        research_context_chars=20000,
        effort="high",
    )
    calls: dict = {}

    def fake_resolve(settings, model_override=None):
        calls["resolved"] = (settings, model_override)
        return resolved

    class FakeClient:
        def __init__(self, settings, event_sink=None, model=None, effort="", llm=None):
            calls.update(model=model, effort=effort, llm=llm, event_sink=event_sink)

    monkeypatch.setattr(execution, "_resolve_evaluation_llm", fake_resolve)
    monkeypatch.setattr(execution, "ArkResearchClient", FakeClient)
    settings = _eval_model_settings(tmp_path)
    sink = lambda event: None  # noqa: E731

    client = execution._default_client_factory(settings, sink, model_override="cli-model")

    assert isinstance(client, FakeClient)
    assert calls["resolved"] == (settings, "cli-model")
    assert calls["model"] == "eval-model"
    assert calls["effort"] == "high"
    assert calls["llm"] is resolved
    assert calls["event_sink"] is sink


def test_evaluation_cli_passes_optional_model_override(tmp_path: Path, monkeypatch) -> None:
    from stock_agent.evaluation import cli

    captured: dict = {}

    class FakeStore:
        def __init__(self, path):
            captured["artifact_path"] = path

    class FakeAdapter:
        def __init__(self, settings, artifact_store, model_override=None):
            captured["model_override"] = model_override
            captured["adapter_store"] = artifact_store

    class FakeReport:
        def model_dump_json(self, indent=2):
            return "{}"

    monkeypatch.setattr(cli, "get_settings", lambda: Settings())
    monkeypatch.setattr(cli, "load_dataset", lambda path: ("ds", []))
    monkeypatch.setattr(cli, "ArtifactStore", FakeStore)
    monkeypatch.setattr(cli, "FixtureExecutionAdapter", FakeAdapter)
    monkeypatch.setattr(
        cli,
        "run_dataset",
        lambda dataset_id, cases, adapter, repeat_runs=3: FakeReport(),
    )
    monkeypatch.setattr(cli, "render_markdown", lambda report: "# report")

    out = tmp_path / "out"
    cli.main(
        ["--dataset", str(tmp_path / "manifest.json"), "--output", str(out), "--model", "cli-model"]
    )

    assert captured["model_override"] == "cli-model"
    assert len(list(out.glob("*.json"))) == 1
    assert len(list(out.glob("*.md"))) == 1

    out2 = tmp_path / "out2"
    cli.main(["--dataset", str(tmp_path / "manifest.json"), "--output", str(out2)])
    assert captured["model_override"] is None
