from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from stock_agent.evaluation.checks import deterministic_checks
from stock_agent.evaluation.contracts import (
    AttemptResult,
    CaseResult,
    EvaluationCase,
    EvaluationRunReport,
    ResearchExecutionEvidence,
)


class ExecutionAdapter(Protocol):
    def execute(self, case: EvaluationCase) -> ResearchExecutionEvidence: ...


def load_dataset(manifest_path: Path) -> tuple[str, list[EvaluationCase]]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    cases = [
        EvaluationCase.model_validate_json(
            (manifest_path.parent / item).read_text(encoding="utf-8")
        )
        for item in manifest["cases"]
    ]
    return str(manifest["dataset_id"]), cases


def _score_attempt(case: EvaluationCase, evidence: ResearchExecutionEvidence, run_index: int):
    checks = deterministic_checks(case, evidence)
    infrastructure_failure = any(
        check.category == "infrastructure" and check.status == "inconclusive" for check in checks
    )
    agent_p0_failure = any(
        check.priority == "p0" and check.category != "infrastructure" and check.status == "failed"
        for check in checks
    )
    applicable = [check for check in checks if check.status != "not_applicable"]
    passed_count = sum(check.status == "passed" for check in applicable)
    score = round(100 * passed_count / len(applicable)) if applicable else 0
    passed = not infrastructure_failure and not agent_p0_failure and evidence.status == "completed"
    status = "inconclusive" if infrastructure_failure else evidence.status
    return AttemptResult(
        case_id=case.id,
        run_index=run_index,
        status=status,
        passed=passed,
        score=score,
        evidence=evidence,
        checks=checks,
    )


def run_dataset(
    dataset_id: str,
    cases: list[EvaluationCase],
    adapter: ExecutionAdapter,
    repeat_runs: int = 3,
) -> EvaluationRunReport:
    if repeat_runs < 1:
        raise ValueError("repeat_runs must be positive")
    started_at = datetime.now(UTC)
    results: list[CaseResult] = []
    for case in cases:
        attempts = [
            _score_attempt(case, adapter.execute(case), run_index)
            for run_index in range(1, repeat_runs + 1)
        ]
        scores = [attempt.score for attempt in attempts]
        passes = [attempt.passed for attempt in attempts]
        results.append(
            CaseResult(
                case_id=case.id,
                title=case.title,
                attempts=attempts,
                first_pass=passes[0],
                at_least_once_pass=any(passes),
                all_runs_pass=all(passes),
                average_score=round(sum(scores) / len(scores)),
                score_range=max(scores) - min(scores),
            )
        )
    attempts = [attempt for result in results for attempt in result.attempts]
    summary = {
        "case_count": len(results),
        "attempt_count": len(attempts),
        "first_pass_cases": sum(result.first_pass for result in results),
        "all_runs_pass_cases": sum(result.all_runs_pass for result in results),
        "infrastructure_inconclusive_attempts": sum(
            attempt.status == "inconclusive" for attempt in attempts
        ),
        "business_failed_attempts": sum(
            any(
                check.priority == "p0"
                and check.category != "infrastructure"
                and check.status == "failed"
                for check in attempt.checks
            )
            for attempt in attempts
        ),
    }
    return EvaluationRunReport(
        dataset_id=dataset_id,
        started_at=started_at,
        completed_at=datetime.now(UTC),
        repeat_runs=repeat_runs,
        cases=results,
        summary=summary,
    )


def render_markdown(report: EvaluationRunReport) -> str:
    lines = [
        f"# Evaluation Report: {report.dataset_id}",
        "",
        f"- Cases: {report.summary['case_count']}",
        f"- Repeats: {report.repeat_runs}",
        f"- First-pass: {report.summary['first_pass_cases']}",
        f"- All-runs pass: {report.summary['all_runs_pass_cases']}",
        f"- Infrastructure inconclusive attempts: "
        f"{report.summary['infrastructure_inconclusive_attempts']}",
        "",
        "| Case | First | All runs | Avg | Range |",
        "|---|---:|---:|---:|---:|",
    ]
    for result in report.cases:
        lines.append(
            f"| {result.case_id} {result.title} | {'PASS' if result.first_pass else 'FAIL'} | "
            f"{'PASS' if result.all_runs_pass else 'FAIL'} | {result.average_score} | "
            f"{result.score_range} |"
        )
    return "\n".join(lines) + "\n"
