from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from strands_evals import Case, EvaluationReport, Experiment
from strands_evals.evaluators import Evaluator

from runtime.config import settings
from runtime.infra.usage_tracker import UsageTracker, usage_tracker_scope
from runtime.prompts.registry import PromptRegistry
from runtime.schemas.temporal import SandboxAiUsageItem


class _EvalUsageSink:
    def __init__(self) -> None:
        self.events: list[SandboxAiUsageItem] = []

    async def report_ai_usage(self, events: list[SandboxAiUsageItem]) -> None:
        self.events.extend(events)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round((pct / 100.0) * (len(ordered) - 1))))
    return round(ordered[idx], 3)


def active_prompt_metadata(agents: list[str]) -> dict[str, dict[str, str]]:
    """Capture active prompt versions and SHA digests for eval regression tracking."""
    registry = PromptRegistry()
    snapshot: dict[str, dict[str, str]] = {}
    for agent in agents:
        tpl = registry.load(agent)
        snapshot[agent] = {
            "version": tpl.version,
            "sha256": tpl.sha256,
            "model_tier": str(tpl.model_tier),
        }
    return snapshot


async def run_agent_experiment(
    *,
    suite_name: str,
    cases: list[Case[Any, Any]],
    evaluators: list[Evaluator[Any, Any]],
    task_fn: Callable[[Case[Any, Any]], Awaitable[Any]],
    prompt_agents: list[str] | None = None,
    max_workers: int = 2,
    min_overall_score: float = 0.8,
    reports_dir: Path | None = None,
) -> EvaluationReport:
    """
    Execute a `strands_evals.Experiment`, capture latency & token usage via
    `UsageTracker`, persist a JSON report under `.local_sandbox/eval_reports`,
    and enforce regression thresholds.
    """
    latencies: list[float] = []
    usage = UsageTracker(circular_id=f"eval-{suite_name}", pipeline_phase="eval")

    async def _tracked_task(case: Case[Any, Any]) -> Any:
        start = time.perf_counter()
        try:
            with usage_tracker_scope(usage):
                return await task_fn(case)
        finally:
            latencies.append(time.perf_counter() - start)

    experiment = Experiment[Any, Any](cases=cases, evaluators=evaluators)
    report = await experiment.run_evaluations_async(
        _tracked_task, max_workers=max_workers
    )

    sink = _EvalUsageSink()
    await usage.flush(sink)

    output_dir = reports_dir or (settings.CIRCULEX_ROOT_DIR / "eval_reports")
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    report_path = output_dir / f"{suite_name}_{stamp}.json"

    usage_events = [item.model_dump() for item in sink.events]
    summary_payload = {
        "suite_name": suite_name,
        "timestamp_utc": stamp,
        "overall_score": report.overall_score,
        "all_passed": all(report.test_passes),
        "test_passes": report.test_passes,
        "scores": report.scores,
        "reasons": report.reasons,
        "prompts": active_prompt_metadata(prompt_agents or []),
        "latency_seconds": {
            "p50": _percentile(latencies, 50.0),
            "p95": _percentile(latencies, 95.0),
            "samples": [round(val, 3) for val in latencies],
        },
        "token_usage": {
            "total_input_tokens": sum(e["input_tokens"] for e in usage_events),
            "total_output_tokens": sum(e["output_tokens"] for e in usage_events),
            "total_tokens": sum(e["total_tokens"] for e in usage_events),
            "calls": len(usage_events),
        },
    }
    report_path.write_text(json.dumps(summary_payload, indent=2), encoding="utf-8")

    assert all(report.test_passes), (
        f"Eval suite '{suite_name}' had failing case(s): "
        f"{list(zip(report.test_passes, report.scores, report.reasons, strict=False))}"
    )
    assert report.overall_score >= min_overall_score, (
        f"Eval suite '{suite_name}' overall_score {report.overall_score:.3f} "
        f"below threshold {min_overall_score:.3f}"
    )
    return report
