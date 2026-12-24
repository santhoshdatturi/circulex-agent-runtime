from __future__ import annotations

import json
from typing import Any

import pytest
from strands_evals import Case

from evals.conftest import DATASETS_DIR
from evals.evaluators import InterpreterExtractionEvaluator, build_output_judge
from evals.runner import run_agent_experiment
from runtime.agents.interpreter import CircularInterpreterAgent


def _build_large_chunked_case() -> Case[Any, Any]:
    spec = json.loads(
        (DATASETS_DIR / "large_chunked_circular" / "case.json").read_text(
            encoding="utf-8"
        )
    )
    filler = (spec["filler_paragraph"] + "\n\n") * int(spec["filler_repeat"])
    sections_md = [
        f"{sec['heading']}\n\n{sec['clause_text']}\n\n{filler}"
        for sec in spec["sections"]
    ]
    full_text = f"# {spec['title']}\n\n" + "\n".join(sections_md)
    assert len(full_text) > 60_000
    return Case[Any, Any](
        name="large_chunked_circular",
        input=full_text,
        expected_output=(
            f"Extracts clauses {', '.join(spec['expected_clause_ids'])} across all chunks "
            f"with effective_date {spec['expected_effective_date']} and values 25,000 INR, 3 days, 48 hours."
        ),
        metadata={
            "circular_id": spec["circular_id"],
            "expected_clause_ids": spec["expected_clause_ids"],
            "required_grounding_tokens": spec["required_grounding_tokens"],
            "expected_effective_date": spec["expected_effective_date"],
        },
    )


def _load_standard_case(folder: str) -> Case[Any, Any]:
    case_dir = DATASETS_DIR / folder
    circular_md = (case_dir / "circular.md").read_text(encoding="utf-8")
    expected = json.loads(
        (case_dir / "expected_clauses.json").read_text(encoding="utf-8")
    )
    return Case[Any, Any](
        name=folder,
        input=circular_md,
        expected_output=expected["expected_summary"],
        metadata={
            "circular_id": expected["circular_id"],
            "expected_clause_ids": expected["expected_clause_ids"],
            "required_grounding_tokens": expected["required_grounding_tokens"],
            "expected_effective_date": expected["expected_effective_date"],
        },
    )


@pytest.mark.usefixtures("require_ai_gateway")
@pytest.mark.asyncio
async def test_interpreter_agent_evals() -> None:
    cases = [
        _load_standard_case("rbi_ctr_kyc"),
        _load_standard_case("maker_checker_only"),
        _build_large_chunked_case(),
    ]
    agent = CircularInterpreterAgent()

    async def _run_case(case: Case[Any, Any]) -> str:
        meta = case.metadata or {}
        parsed = await agent.run(
            circular_id=str(meta["circular_id"]),
            circular_text=str(case.input),
        )
        return parsed.model_dump_json(indent=2)

    judge = build_output_judge(
        name="interpreter_faithfulness_judge",
        rubric=(
            "Evaluate the JSON ParsedCircular output against the input regulatory circular and ExpectedOutput. "
            "Score 1.0 if all actionable clauses, numeric thresholds, and effective dates are faithfully captured "
            "without inventing unsupported clauses or dates. Score 0.5 if minor applicability details are missing. "
            "Score 0.0 if clauses or numbers are missing or hallucinated."
        ),
    )

    await run_agent_experiment(
        suite_name="interpreter",
        cases=cases,
        evaluators=[InterpreterExtractionEvaluator(), judge],
        task_fn=_run_case,
        prompt_agents=["interpreter"],
        max_workers=2,
        min_overall_score=0.85,
    )
