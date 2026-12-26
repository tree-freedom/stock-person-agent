"""Offline, evidence-first evaluation primitives for the stock research Agent."""

from stock_agent.evaluation.artifacts import ArtifactStore
from stock_agent.evaluation.contracts import (
    EvaluationCase,
    EvaluationCheck,
    ResearchExecutionEvidence,
)
from stock_agent.evaluation.execution import FixtureExecutionAdapter
from stock_agent.evaluation.runner import load_dataset, run_dataset

__all__ = [
    "ArtifactStore",
    "EvaluationCase",
    "EvaluationCheck",
    "FixtureExecutionAdapter",
    "ResearchExecutionEvidence",
    "load_dataset",
    "run_dataset",
]
