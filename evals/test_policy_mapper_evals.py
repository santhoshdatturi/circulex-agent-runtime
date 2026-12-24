from __future__ import annotations

import json
from typing import Any

import pytest
from strands_evals import Case

from evals.conftest import DATASETS_DIR
from evals.evaluators import (
    PolicyMapperComplianceEvaluator,
    build_output_judge,
    build_trajectory_judge,
)
from evals.mcp_replay import replay_mcp_server
from evals.runner import run_agent_experiment
from runtime.agents.policy_mapper import PolicyMapperAgent
from runtime.schemas.compliance import ParsedCircular, RegulatoryClause


def _load_mapper_case(
    folder: str,
    *,
    clauses: list[RegulatoryClause],
    title: str,
    regulator: str,
    summary: str,
) -> Case[Any, Any]:
    case_dir = DATASETS_DIR / folder
    snapshot = json.loads((case_dir / "mcp_snapshot.json").read_text(encoding="utf-8"))
    expected = json.loads(
        (case_dir / "expected_mappings.json").read_text(encoding="utf-8")
    )
    expected_clauses = json.loads(
        (case_dir / "expected_clauses.json").read_text(encoding="utf-8")
    )

    parsed = ParsedCircular(
        circular_id=expected_clauses["circular_id"],
        title=title,
        regulator=regulator,
        summary=summary,
        clauses=clauses,
    )
    return Case[Any, Any](
        name=folder,
        input=parsed.model_dump(mode="json"),
        expected_output=expected["expected_summary"],
        metadata={
            "mcp_snapshot": snapshot,
            "expected_policy_refs": expected["expected_policy_refs"],
            "expected_parameter_proposals": expected["expected_parameter_proposals"],
            "clauses_without_numeric_delta": expected["clauses_without_numeric_delta"],
            "expected_tools": expected["expected_tools"],
            "forbidden_tokens": [
                "core-rules",
                "rules.py",
                "formatter.py",
                "test_formatter.py",
                "pytest",
            ],
        },
    )


@pytest.mark.usefixtures("require_ai_gateway")
@pytest.mark.asyncio
async def test_policy_mapper_agent_evals() -> None:
    cases = [
        _load_mapper_case(
            "rbi_ctr_kyc",
            title="RBI Master Direction — KYC & AML CTR Amendment 2026",
            regulator="RBI",
            summary="Tightens CTR thresholds, CTR payload fields, high-risk KYC refresh/grace, and structuring window.",
            clauses=[
                RegulatoryClause(
                    clause_id="3.1",
                    title="Cash Transaction Reporting Thresholds",
                    summary="Lower single cash threshold from INR 100,000 to INR 50,000 and monthly cumulative CTR threshold from INR 1,000,000 to INR 500,000.",
                    obligation_type="threshold_change",
                ),
                RegulatoryClause(
                    clause_id="3.2",
                    title="Mandatory CTR Submission Payload Fields",
                    summary="Include threshold_currency='INR' and reporting_channel='FIU-IND' in outbound CTR payloads.",
                    obligation_type="schema_requirement",
                ),
                RegulatoryClause(
                    clause_id="3.3",
                    title="High-Risk Periodic KYC Refresh",
                    summary="Reduce high-risk periodic KYC refresh interval from 24 months to 12 months and grace period from 30 days to 15 days.",
                    obligation_type="threshold_change",
                ),
                RegulatoryClause(
                    clause_id="3.4",
                    title="Structuring Lookback Window",
                    summary="Reduce structuring lookback window from 48 hours to 24 hours.",
                    obligation_type="threshold_change",
                ),
            ],
        ),
        _load_mapper_case(
            "maker_checker_only",
            title="SEBI Custodial Margin Shortfall Intimation SLA Revision",
            regulator="SEBI",
            summary="Reduces margin shortfall alert SLA from 15 minutes to 10 minutes.",
            clauses=[
                RegulatoryClause(
                    clause_id="2.1",
                    title="Margin Shortfall Alert SLA",
                    summary="Dispatch automated margin shortfall alerts within 10 minutes instead of 15 minutes.",
                    obligation_type="sla_change",
                )
            ],
        ),
    ]
    agent = PolicyMapperAgent()

    async def _run_case(case: Case[Any, Any]) -> dict[str, Any]:
        parsed = ParsedCircular.model_validate(case.input)
        snapshot = (case.metadata or {})["mcp_snapshot"]
        call_log: list[dict[str, Any]] = []
        async with replay_mcp_server(snapshot, call_log=call_log) as mcp_server:
            spec = await agent.run(parsed=parsed, mcp_servers=[mcp_server])
        return {
            "output": spec.model_dump_json(indent=2),
            "trajectory": [entry["tool"] for entry in call_log],
        }

    output_judge = build_output_judge(
        name="policy_mapper_quality_judge",
        rubric=(
            "Evaluate the JSON PolicyMappingSpec output against the input ParsedCircular and ExpectedOutput. "
            "Score 1.0 if every clause is mapped accurately to bank policies with a clear compliance impact analysis "
            "and ZERO mentions of code repositories, file paths, or test commands. Score 0.5 if minor impact details "
            "are thin. Score 0.0 if policies are fabricated or repository/code details leak into the spec."
        ),
    )
    trajectory_judge = build_trajectory_judge(
        name="policy_mapper_mcp_trajectory_judge",
        rubric=(
            "Verify the agent actually invoked connected Bank MCP tools (non-empty trajectory) to inspect "
            "existing bank policies, parameters, or schemas rather than guessing without calling MCP tools. "
            "Do not penalize which specific MCP tool names were chosen as long as relevant MCP tools were called."
        ),
    )

    await run_agent_experiment(
        suite_name="policy_mapper",
        cases=cases,
        evaluators=[
            PolicyMapperComplianceEvaluator(),
            output_judge,
            trajectory_judge,
        ],
        task_fn=_run_case,
        prompt_agents=["policy_mapper"],
        max_workers=1,
        min_overall_score=0.85,
    )
