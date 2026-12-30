from __future__ import annotations

import hashlib
import logging
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Protocol

from stock_agent.agent import ArkResearchClient
from stock_agent.config import Settings
from stock_agent.database import Document
from stock_agent.documents import research_context
from stock_agent.evaluation.artifacts import ArtifactStore
from stock_agent.evaluation.contracts import (
    EvaluationCase,
    ExecutionObservation,
    ExecutionUsage,
    ResearchExecutionEvidence,
    TraceEvent,
)
from stock_agent.models import ChangeAssessment, ResearchReport
from stock_agent.observability import EventSink
from stock_agent.report import ReportPage, build_report_context, score_page
from stock_agent.services import normalize_report_identity, verify_report_evidence


class ResearchClient(Protocol):
    def deep_research(
        self, security, context, market, previous_report=None, prior_claims=None
    ) -> ResearchReport: ...

    def assess_change(self, security, title, url, text, previous_report) -> ChangeAssessment: ...


ClientFactory = Callable[[Settings, EventSink], ResearchClient]


logger = logging.getLogger(__name__)


def _resolve_evaluation_llm(settings: Settings, model_override: str | None = None):
    """评测角色配置：读库失败（例如还没建表）时回退默认档案 / 环境变量。"""
    from stock_agent import app_settings

    try:
        from stock_agent.database import SessionLocal

        session = SessionLocal()
        try:
            return app_settings.resolve_llm(
                session,
                "evaluation",
                settings,
                model_override=model_override,
            )
        finally:
            session.close()
    except Exception as exc:  # noqa: BLE001 - 评测命令要能在没有库时照常跑
        logger.warning("读取评测模型配置失败，回退默认配置：%s", exc)
        return app_settings.resolve_llm(
            None,
            "evaluation",
            settings,
            model_override=model_override,
        )


def _default_client_factory(
    settings: Settings, sink: EventSink, *, model_override: str | None = None
) -> ResearchClient:
    resolved = _resolve_evaluation_llm(settings, model_override)
    return ArkResearchClient(
        settings,
        event_sink=sink,
        model=resolved.model,
        effort=resolved.effort,
        llm=resolved,
    )


class FixtureExecutionAdapter:
    """Run a frozen Case through the production research path without database writes."""

    def __init__(
        self,
        settings: Settings,
        artifact_store: ArtifactStore,
        client_factory: ClientFactory | None = None,
        model_override: str | None = None,
    ) -> None:
        self.settings = settings
        self.artifact_store = artifact_store
        self.model_override = model_override
        self._uses_default_factory = (
            client_factory is None or client_factory is _default_client_factory
        )
        self.client_factory = client_factory or _default_client_factory

    def execute(self, case: EvaluationCase) -> ResearchExecutionEvidence:
        started_at = datetime.now(UTC)
        started = time.perf_counter()
        events: list[dict[str, Any]] = []

        def sink(event: dict[str, Any]) -> None:
            events.append(event)

        output: ResearchReport | ChangeAssessment | None = None
        status = "completed"
        error_type = ""
        error_stage = ""
        error_message = ""
        try:
            documents = self._build_documents(case, sink)
            if self._uses_default_factory:
                client = _default_client_factory(
                    self.settings,
                    sink,
                    model_override=self.model_override,
                )
            else:
                client = self.client_factory(self.settings, sink)
            if case.task_type == "deep_research":
                context = research_context(documents, event_sink=sink)
                output = client.deep_research(
                    case.security,
                    context,
                    case.market_snapshot,
                    case.previous_report,
                )
                normalize_report_identity(output, case.security, sink)
                verify_report_evidence(output, documents, event_sink=sink)
            else:
                target = next(
                    document
                    for document in documents
                    if getattr(document, "fixture_document_id", "") == case.target_document_id
                )
                target_text = (target.text_content or "").strip()
                if not target_text:
                    warned = any(
                        document.parse_warning
                        for document in case.documents
                        if document.document_id == case.target_document_id
                    )
                    if not warned:
                        raise ValueError("目标公告没有可解析文本且未标注解析告警")
                    target_text = (
                        "[正文无法解析] 目标公告为扫描件或无文本层，仅可依据标题、"
                        "公告类型与解析告警判断，不得推断交易条款与财务影响。"
                    )
                sink(
                    {
                        "event_type": "context_selection",
                        "stage": "change_document",
                        "payload": {
                            "selected_documents": [case.target_document_id],
                            "included_chars": len(target_text),
                            "context_hash": hashlib.sha256(
                                target_text.encode("utf-8")
                            ).hexdigest(),
                        },
                    }
                )
                output = client.assess_change(
                    case.security,
                    target.title,
                    target.source_url,
                    target_text,
                    case.previous_report,
                )
        except Exception as exc:
            status = "inconclusive"
            error_type = type(exc).__name__
            error_stage = "fixture_execution"
            error_message = str(exc)

        observation, usage = self._observation(events, output)
        completed_at = datetime.now(UTC)
        usage.duration_ms = max(0, round((time.perf_counter() - started) * 1000))
        return ResearchExecutionEvidence(
            execution_id=str(uuid.uuid4()),
            case_id=case.id,
            case_hash=case.case_hash,
            status=status,
            task_type=case.task_type,
            started_at=started_at,
            completed_at=completed_at,
            observation=observation,
            usage=usage,
            error_type=error_type,
            error_stage=error_stage,
            error_message=error_message,
        ).seal()

    def _build_documents(self, case: EvaluationCase, sink: EventSink) -> list[Document]:
        documents: list[Document] = []
        for fixture in case.documents:
            if fixture.available_at > case.information_cutoff:
                continue
            text_content: str | None = None
            if fixture.pages:
                pages = [
                    ReportPage(page=page.page, text=page.text, score=score_page(page.text))
                    for page in fixture.pages
                ]
                text_content = build_report_context(
                    pages,
                    max_chars=35_000 if fixture.doc_type != "announcement" else 12_000,
                    event_sink=sink,
                    document_id=fixture.document_id,
                )
            document = Document(
                security_id=0,
                doc_type=fixture.doc_type,
                title=fixture.title,
                published_at=fixture.published_at,
                source_name=fixture.source_name,
                source_url=fixture.source_url,
                local_path=None,
                sha256=None,
                text_content=text_content,
            )
            document.fixture_document_id = fixture.document_id
            documents.append(document)
        return documents

    def _observation(
        self,
        events: list[dict[str, Any]],
        output: ResearchReport | ChangeAssessment | None,
    ) -> tuple[ExecutionObservation, ExecutionUsage]:
        raw_refs = []
        schema_events: list[TraceEvent] = []
        guard_events: list[TraceEvent] = []
        selected_documents: list[str] = []
        selected_pages: dict[str, list[int]] = {}
        context_chars = 0
        context_hash = ""
        input_tokens = 0
        output_tokens = 0
        model_calls = 0
        for event in events:
            payload = event.get("payload", {})
            event_type = event.get("event_type", "unknown")
            if event_type == "model_response":
                model_calls += 1
                raw_refs.append(
                    self.artifact_store.put_text(
                        str(payload.get("content", "")), kind="raw_model_response"
                    )
                )
                usage = payload.get("usage", {})
                input_tokens += int(usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0)
                output_tokens += int(
                    usage.get("completion_tokens", usage.get("output_tokens", 0)) or 0
                )
            elif event_type == "schema_validation":
                schema_events.append(TraceEvent.model_validate(event))
            elif event_type == "guard_intervention":
                guard_events.append(TraceEvent.model_validate(event))
            elif event_type == "context_selection":
                document_id = str(payload.get("document_id", ""))
                if document_id:
                    selected_pages[document_id] = list(payload.get("selected_pages", []))
                if payload.get("selected_documents"):
                    selected_documents.extend(payload["selected_documents"])
                    context_chars = int(payload.get("included_chars", 0))
                    context_hash = str(payload.get("context_hash", ""))
        final = output.model_dump(mode="json") if output is not None else None
        if not context_hash:
            context_hash = hashlib.sha256(b"").hexdigest()
        return (
            ExecutionObservation(
                selected_documents=list(dict.fromkeys(selected_documents)),
                selected_pages=selected_pages,
                context_chars=context_chars,
                context_hash=context_hash,
                raw_model_responses=raw_refs,
                schema_validation_events=schema_events,
                guard_interventions=guard_events,
                final_output=final,
            ),
            ExecutionUsage(
                duration_ms=0,
                model_calls=model_calls,
                input_tokens=input_tokens or None,
                output_tokens=output_tokens or None,
            ),
        )
