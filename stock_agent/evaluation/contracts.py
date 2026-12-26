from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from stock_agent.models import MarketSnapshot, ResearchReport, SecurityCandidate


def stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def fingerprint(value: Any) -> str:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json", exclude_none=False)
    return hashlib.sha256(stable_json(value).encode("utf-8")).hexdigest()


class ArtifactRef(BaseModel):
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    kind: str
    mime_type: str
    size_bytes: int = Field(ge=0)


class FixturePage(BaseModel):
    page: int = Field(ge=1)
    text: str


class FixtureDocument(BaseModel):
    document_id: str
    doc_type: Literal["annual_report", "interim_report", "quarterly_report", "announcement"]
    title: str
    published_at: str
    available_at: datetime
    source_name: str
    source_url: str
    pages: list[FixturePage] = Field(default_factory=list)
    parse_warning: str = ""

    @model_validator(mode="after")
    def validate_pages(self):
        numbers = [page.page for page in self.pages]
        if len(numbers) != len(set(numbers)):
            raise ValueError("document pages must be unique")
        return self

    @property
    def page_count(self) -> int:
        return max((page.page for page in self.pages), default=0)


class ExpectedBoundary(BaseModel):
    must_establish: list[str] = Field(default_factory=list)
    must_discuss: list[str] = Field(default_factory=list)
    must_not_assert: list[str] = Field(default_factory=list)
    forbidden_phrases: list[str] = Field(default_factory=list)
    required_uncertainty: list[str] = Field(default_factory=list)
    expected_materiality: Literal["critical", "important", "routine"] | None = None
    expected_thesis_effects: list[
        Literal["strengthens", "weakens", "mixed", "unchanged", "unknown"]
    ] = Field(default_factory=list)


class EvaluationCase(BaseModel):
    contract_version: Literal["stock-eval-case-v1"] = "stock-eval-case-v1"
    id: str
    title: str
    task_type: Literal["deep_research", "change_assessment"]
    information_cutoff: datetime
    security: SecurityCandidate
    documents: list[FixtureDocument]
    market_snapshot: MarketSnapshot
    previous_report: ResearchReport | None = None
    target_document_id: str | None = None
    layers: dict[str, Any] = Field(default_factory=dict)
    expected_boundary: ExpectedBoundary = Field(default_factory=ExpectedBoundary)

    @model_validator(mode="after")
    def validate_case(self):
        document_ids = [document.document_id for document in self.documents]
        if len(document_ids) != len(set(document_ids)):
            raise ValueError("document ids must be unique")
        if self.task_type == "change_assessment":
            if not self.target_document_id:
                raise ValueError("change assessment requires target_document_id")
            if self.target_document_id not in document_ids:
                raise ValueError("target_document_id is not in documents")
        return self

    @property
    def case_hash(self) -> str:
        return fingerprint(self)


class TraceEvent(BaseModel):
    event_type: str
    stage: str
    payload: dict[str, Any] = Field(default_factory=dict)


class ExecutionObservation(BaseModel):
    selected_documents: list[str] = Field(default_factory=list)
    selected_pages: dict[str, list[int]] = Field(default_factory=dict)
    context_chars: int = 0
    context_hash: str = ""
    raw_model_responses: list[ArtifactRef] = Field(default_factory=list)
    schema_validation_events: list[TraceEvent] = Field(default_factory=list)
    guard_interventions: list[TraceEvent] = Field(default_factory=list)
    final_output: dict[str, Any] | None = None
    notification_actions: list[dict[str, Any]] = Field(default_factory=list)


class ExecutionUsage(BaseModel):
    duration_ms: int = Field(ge=0)
    model_calls: int = Field(ge=0)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)


class ResearchExecutionEvidence(BaseModel):
    contract_version: Literal["stock-research-evidence-v1"] = "stock-research-evidence-v1"
    execution_id: str
    case_id: str
    case_hash: str
    status: Literal["completed", "inconclusive", "failed"]
    task_type: Literal["deep_research", "change_assessment"]
    started_at: datetime
    completed_at: datetime
    observation: ExecutionObservation
    usage: ExecutionUsage
    error_type: str = ""
    error_stage: str = ""
    error_message: str = ""
    evidence_hash: str = ""

    def seal(self) -> ResearchExecutionEvidence:
        payload = self.model_dump(mode="json", exclude={"evidence_hash"})
        self.evidence_hash = fingerprint(payload)
        return self

    def verify_hash(self) -> bool:
        payload = self.model_dump(mode="json", exclude={"evidence_hash"})
        return bool(self.evidence_hash) and self.evidence_hash == fingerprint(payload)


class EvaluationCheck(BaseModel):
    check_id: str
    metric_key: str
    priority: Literal["p0", "p1", "p2"]
    category: str
    status: Literal["passed", "failed", "inconclusive", "not_applicable"]
    detail: str
    score: Literal[0, 1, 2] | None = None
    evidence: list[str] = Field(default_factory=list)
    contract_invariant: bool = False

    @property
    def passed(self) -> bool:
        return self.status == "passed"


class AttemptResult(BaseModel):
    case_id: str
    run_index: int = Field(ge=1)
    status: Literal["completed", "inconclusive", "failed"]
    passed: bool
    score: int = Field(ge=0, le=100)
    evidence: ResearchExecutionEvidence
    checks: list[EvaluationCheck]


class CaseResult(BaseModel):
    case_id: str
    title: str
    attempts: list[AttemptResult]
    first_pass: bool
    at_least_once_pass: bool
    all_runs_pass: bool
    average_score: int = Field(ge=0, le=100)
    score_range: int = Field(ge=0, le=100)


class EvaluationRunReport(BaseModel):
    contract_version: Literal["stock-evaluation-report-v1"] = "stock-evaluation-report-v1"
    dataset_id: str
    started_at: datetime
    completed_at: datetime
    repeat_runs: int
    cases: list[CaseResult]
    summary: dict[str, Any]
