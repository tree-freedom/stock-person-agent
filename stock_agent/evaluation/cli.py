from __future__ import annotations

import argparse
from datetime import UTC, datetime
from pathlib import Path

from stock_agent.config import get_settings
from stock_agent.evaluation.artifacts import ArtifactStore
from stock_agent.evaluation.execution import FixtureExecutionAdapter
from stock_agent.evaluation.runner import load_dataset, render_markdown, run_dataset


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the frozen stock-agent evaluation dataset")
    parser.add_argument("--dataset", type=Path, required=True, help="Path to manifest.json")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--output", type=Path, default=Path("data/evaluation/reports"))
    parser.add_argument(
        "--model",
        default=None,
        help="显式指定评测模型名（覆盖页面里给评测角色/研究模型选的模型）",
    )
    args = parser.parse_args(argv)

    dataset_id, cases = load_dataset(args.dataset)
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    artifact_store = ArtifactStore(Path("data/evaluation/artifacts"))
    adapter = FixtureExecutionAdapter(
        get_settings(),
        artifact_store,
        model_override=args.model,
    )
    report = run_dataset(dataset_id, cases, adapter, repeat_runs=args.repeat)
    args.output.mkdir(parents=True, exist_ok=True)
    json_path = args.output / f"{run_id}.json"
    markdown_path = args.output / f"{run_id}.md"
    json_path.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    markdown_path.write_text(render_markdown(report), encoding="utf-8")
    print(f"JSON: {json_path}")
    print(f"Markdown: {markdown_path}")


if __name__ == "__main__":
    main()
