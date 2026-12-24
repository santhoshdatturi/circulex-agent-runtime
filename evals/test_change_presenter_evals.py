from __future__ import annotations

import json
from typing import Any

import pytest
from strands_evals import Case

from evals.conftest import DATASETS_DIR
from evals.evaluators import ChangePresenterGroundingEvaluator, build_output_judge
from evals.runner import run_agent_experiment
from runtime.agents.change_presenter import ChangePresenterAgent
from runtime.schemas.compliance import ObligationMapping
from runtime.schemas.reports import VerificationResult


def _load_presenter_case(
    name: str,
    payload: dict[str, Any],
    *,
    strict_value_grounding: bool = True,
    expect_empty: bool = False,
) -> Case[Any, Any]:
    return Case[Any, Any](
        name=name,
        input=payload,
        expected_output="Accurate, diff-grounded ChangePresentationSummary with zero fabricated files or values.",
        metadata={
            "verifications": payload["verifications"],
            "expected_changes": payload.get("expected_changes", []),
            "strict_value_grounding": strict_value_grounding,
            "expect_empty": expect_empty,
        },
    )


@pytest.mark.usefixtures("require_ai_gateway")
@pytest.mark.asyncio
async def test_change_presenter_agent_evals() -> None:
    rbi_diff = json.loads(
        (DATASETS_DIR / "rbi_ctr_kyc" / "sample_diff.json").read_text(encoding="utf-8")
    )
    refactor_diff = json.loads(
        (
            DATASETS_DIR / "change_presenter_edge_cases" / "structural_refactor.json"
        ).read_text(encoding="utf-8")
    )
    empty_diff = {
        "circular_id": "eval-empty-001",
        "mappings": [],
        "verifications": [],
        "expected_changes": [],
    }

    cases = [
        _load_presenter_case("rbi_ctr_kyc_diff", rbi_diff, strict_value_grounding=True),
        _load_presenter_case(
            "structural_refactor_diff",
            refactor_diff,
            strict_value_grounding=False,
        ),
        _load_presenter_case("empty_diff", empty_diff, expect_empty=True),
    ]
    agent = ChangePresenterAgent()

    async def _run_case(case: Case[Any, Any]) -> str:
        payload = dict(case.input)
        mappings = [ObligationMapping.model_validate(m) for m in payload["mappings"]]
        verifications = [
            VerificationResult.model_validate(v) for v in payload["verifications"]
        ]
        summary = await agent.run(
            circular_id=str(payload["circular_id"]),
            mappings=mappings,
            verifications=verifications,
        )
        return summary.model_dump_json(indent=2)

    judge = build_output_judge(
        name="change_presenter_clarity_judge",
        rubric=(
            "Evaluate the JSON ChangePresentationSummary against the input obligation mappings and git diffs. "
            "Score 1.0 if overview is concise and reviewer-ready, and every reported file_path/parameter/value "
            "is directly evidenced in the input diff (or cleanly states no changes were observed for empty input). "
            "Score 0.0 if any file path, symbol, or value is fabricated."
        ),
    )

    await run_agent_experiment(
        suite_name="change_presenter",
        cases=cases,
        evaluators=[ChangePresenterGroundingEvaluator(), judge],
        task_fn=_run_case,
        prompt_agents=["change_presenter"],
        max_workers=2,
        min_overall_score=0.85,
    )
