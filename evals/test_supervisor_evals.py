from __future__ import annotations

from typing import Any, override

import pytest
from strands_evals import Case

from evals.evaluators import SupervisorTrajectoryEvaluator, build_trajectory_judge
from evals.runner import run_agent_experiment
from runtime.agents.interpreter import CircularInterpreterAgent
from runtime.agents.policy_mapper import PolicyMapperAgent
from runtime.agents.supervisor import SupervisorAgent
from runtime.infra.usage_tracker import UsageTracker
from runtime.schemas.compliance import (
    ImplementationSpec,
    ObligationMapping,
    ParsedCircular,
    RegulatoryClause,
)
from runtime.schemas.temporal import SandboxMcpServer, TargetRepositorySpec


class _StubInterpreter(CircularInterpreterAgent):
    def __init__(self, trace: list[dict[str, Any]]) -> None:
        super().__init__()
        self._trace = trace

    @override
    async def run(
        self,
        *,
        circular_id: str,
        circular_text: str,
        usage_tracker: UsageTracker | None = None,
    ) -> ParsedCircular:
        del circular_text, usage_tracker
        self._trace.append(
            {"tool": "interpret_circular", "args": {"circular_id": circular_id}}
        )
        return ParsedCircular(
            circular_id=circular_id,
            title="Cash Reporting Threshold Update",
            regulator="RBI",
            summary="Lower cash reporting threshold to INR 50,000.",
            clauses=[
                RegulatoryClause(
                    clause_id="3.1",
                    title="CTR Limit",
                    summary="Lower single-transaction threshold to INR 50,000.",
                    obligation_type="threshold_change",
                )
            ],
        )


class _StubPolicyMapper(PolicyMapperAgent):
    def __init__(self, trace: list[dict[str, Any]]) -> None:
        super().__init__()
        self._trace = trace

    @override
    async def run(
        self,
        *,
        parsed: ParsedCircular,
        mcp_servers: list[SandboxMcpServer],
        usage_tracker: UsageTracker | None = None,
    ) -> ImplementationSpec:
        del mcp_servers, usage_tracker
        self._trace.append(
            {"tool": "map_obligations", "args": {"circular_id": parsed.circular_id}}
        )
        return ImplementationSpec(
            circular_id=parsed.circular_id,
            mappings=[
                ObligationMapping(
                    clause_id="3.1",
                    bank_policy_ref="AML-CTR-01",
                    mcp_source="bank_mcp__get_policy_detail",
                    current_rule_summary="100,000 INR",
                    required_change="50,000 INR",
                )
            ],
            impact_analysis="Requires updating CTR threshold parameter.",
        )


@pytest.mark.usefixtures("require_ai_gateway")
@pytest.mark.asyncio
async def test_supervisor_agent_evals() -> None:
    cases = [
        Case[Any, Any](
            name="happy_path_single_repo",
            input={
                "circular_id": "sup-eval-001",
                "circular_text": "Clause 3.1: Lower cash reporting threshold to INR 50,000.",
                "repositories": ["local-bank/core-rules"],
                "fail_first_verify": False,
            },
            expected_trajectory=[
                "interpret_circular",
                "map_obligations",
                "run_coding_agent",
                "verify_repository",
            ],
            expected_output="Verified compliance changes across local-bank/core-rules.",
            metadata={
                "repositories": ["local-bank/core-rules"],
                "expect_retry": False,
            },
        ),
        Case[Any, Any](
            name="retry_after_verify_failure",
            input={
                "circular_id": "sup-eval-002",
                "circular_text": "Clause 3.1: Lower cash reporting threshold to INR 50,000.",
                "repositories": ["local-bank/core-rules"],
                "fail_first_verify": True,
            },
            expected_trajectory=[
                "interpret_circular",
                "map_obligations",
                "run_coding_agent",
                "verify_repository",
                "run_coding_agent",
                "verify_repository",
            ],
            expected_output="Retried coding with failure output and verified local-bank/core-rules passed on retry.",
            metadata={
                "repositories": ["local-bank/core-rules"],
                "expect_retry": True,
                "expected_failure_hint": "AML_CASH_LIMIT expected 50000",
            },
        ),
    ]

    async def _run_case(case: Case[Any, Any]) -> dict[str, Any]:
        cfg = dict(case.input)
        trace: list[dict[str, Any]] = []
        verify_attempts: dict[str, int] = {}

        async def _run_coding_fn(
            repository_full_name: str, previous_failures: str = ""
        ) -> str:
            trace.append(
                {
                    "tool": "run_coding_agent",
                    "args": {
                        "repository_full_name": repository_full_name,
                        "previous_failures": previous_failures,
                    },
                }
            )
            return f"Coding completed for {repository_full_name}."

        async def _verify_fn(repository_full_name: str) -> str:
            attempt = verify_attempts.get(repository_full_name, 0) + 1
            verify_attempts[repository_full_name] = attempt
            trace.append(
                {
                    "tool": "verify_repository",
                    "args": {"repository_full_name": repository_full_name},
                }
            )
            if cfg.get("fail_first_verify") and attempt == 1:
                return (
                    f"FAIL {repository_full_name}: AssertionError: "
                    "AML_CASH_LIMIT expected 50000, got 100000"
                )
            return f"PASS {repository_full_name}: all tests passed."

        repos = [
            TargetRepositorySpec(
                repository_id=f"repo-{idx}",
                github_repo_id=idx,
                full_name=name,
                default_branch="main",
                github_installation_id=1,
            )
            for idx, name in enumerate(cfg["repositories"], start=1)
        ]
        supervisor = SupervisorAgent(
            interpreter=_StubInterpreter(trace),
            policy_mapper=_StubPolicyMapper(trace),
        )
        output = await supervisor.run(
            circular_id=str(cfg["circular_id"]),
            circular_text=str(cfg["circular_text"]),
            repositories=repos,
            mcp_servers=[],
            run_coding_fn=_run_coding_fn,
            verify_fn=_verify_fn,
        )
        return {
            "output": output,
            "trajectory": trace,
        }

    traj_judge = build_trajectory_judge(
        name="supervisor_trajectory_judge",
        rubric=(
            "Verify the supervisor called interpret_circular first, map_obligations second, then "
            "run_coding_agent and verify_repository per repository. When verify_repository fails on the first "
            "attempt, verify it retries run_coding_agent with the failure output and re-runs verify_repository "
            "without redundantly re-running interpret_circular or map_obligations."
        ),
    )

    await run_agent_experiment(
        suite_name="supervisor",
        cases=cases,
        evaluators=[SupervisorTrajectoryEvaluator(), traj_judge],
        task_fn=_run_case,
        prompt_agents=["supervisor"],
        max_workers=1,
        min_overall_score=0.85,
    )
