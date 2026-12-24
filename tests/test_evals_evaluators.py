from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from strands_evals import Case
from strands_evals.types import EvaluationData

from evals.evaluators import (
    ChangePresenterGroundingEvaluator,
    CodingWorkspaceEvaluator,
    InterpreterExtractionEvaluator,
    PolicyMapperComplianceEvaluator,
    SupervisorTrajectoryEvaluator,
)
from evals.mcp_replay import replay_mcp_server
from evals.runner import run_agent_experiment
from runtime.infra.mcp_client import mcp_tools_session
from runtime.schemas.compliance import (
    ImplementationSpec,
    ObligationMapping,
    ParameterProposal,
    ParsedCircular,
    RegulatoryClause,
)
from runtime.schemas.reports import ChangePresentationSummary, ObservedParameterChange


def test_interpreter_extraction_evaluator_passes_and_catches_gaps() -> None:
    evaluator = InterpreterExtractionEvaluator()
    good_parsed = ParsedCircular(
        circular_id="circ-1",
        title="Threshold Update",
        regulator="RBI",
        summary="Lower threshold to INR 50,000 effective 2026-10-01.",
        clauses=[
            RegulatoryClause(
                clause_id="3.1",
                title="CTR Limit",
                summary="Reduce threshold from INR 100,000 to INR 50,000.",
                obligation_type="threshold_change",
                effective_date="2026-10-01",
            )
        ],
    )
    good_case = EvaluationData[Any, Any](
        input="Clause 3.1 effective 2026-10-01: lower INR 100,000 to INR 50,000.",
        actual_output=good_parsed,
        metadata={
            "expected_clause_ids": ["3.1"],
            "expected_effective_date": "2026-10-01",
            "required_grounding_tokens": ["100,000", "50,000"],
        },
    )
    res_good = evaluator.evaluate(good_case)
    assert res_good[0].test_pass is True
    assert res_good[0].score == 1.0

    bad_parsed = ParsedCircular(
        circular_id="circ-1",
        title="Threshold Update",
        summary="Updated rules.",
        clauses=[
            RegulatoryClause(
                clause_id="3.1",
                title="CTR Limit",
                summary="Updated threshold.",
                obligation_type="threshold_change",
                effective_date="2027-01-01",
            )
        ],
    )
    bad_case = EvaluationData[Any, Any](
        input="Clause 3.1: lower INR 100,000 to INR 50,000.",
        actual_output=bad_parsed,
        metadata={
            "expected_clause_ids": ["3.1", "3.2"],
            "expected_effective_date": None,
            "required_grounding_tokens": ["50,000"],
        },
    )
    res_bad = evaluator.evaluate(bad_case)
    assert res_bad[0].test_pass is False
    assert "3.2" in (res_bad[0].reason or "")
    assert "Fabricated effective_date" in (res_bad[0].reason or "")


def test_policy_mapper_evaluator_checks_isolation_and_mcp_grounding() -> None:
    evaluator = PolicyMapperComplianceEvaluator()
    snapshot = {
        "policies": [{"policy_id": "AML-CTR-01", "current_threshold": 100000}],
        "service_schemas": {
            "aml-engine": {
                "config_keys": ["AML_CASH_LIMIT"],
                "tables": {"aml_alert_rules": [{"column": "single_cash_limit_inr"}]},
            }
        },
    }

    good_spec = ImplementationSpec(
        circular_id="circ-1",
        mappings=[
            ObligationMapping(
                clause_id="3.1",
                bank_policy_ref="AML-CTR-01",
                mcp_source="bank_mcp__get_policy_detail",
                current_rule_summary="100,000 INR",
                required_change="50,000 INR",
                parameter_proposal=ParameterProposal(
                    policy_id="AML-CTR-01",
                    service_or_table="aml_alert_rules",
                    parameter_key="AML_CASH_LIMIT",
                    current_value="100000",
                    proposed_value="50000",
                    unit="INR",
                ),
            ),
            ObligationMapping(
                clause_id="3.2",
                bank_policy_ref="AML-CTR-02",
                mcp_source="bank_mcp__get_policy_detail",
                current_rule_summary="Missing field",
                required_change="Add threshold_currency='INR'.",
            ),
        ],
        impact_analysis="Requires updating CTR reporting threshold policy.",
    )
    good_case = EvaluationData[Any, Any](
        input={},
        actual_output=good_spec,
        actual_trajectory=["get_policy_detail"],
        metadata={
            "mcp_snapshot": snapshot,
            "expected_policy_refs": ["AML-CTR-01", "AML-CTR-02"],
            "expected_parameter_proposals": [
                {
                    "any_of": [
                        {
                            "clause_id": "3.1",
                            "policy_id": "AML-CTR-01",
                            "current_value": "100000",
                            "proposed_value": "50000",
                        },
                        {
                            "clause_id": "3.1",
                            "policy_id": "AML-CTR-01",
                            "current_value": "1000000",
                            "proposed_value": "500000",
                        },
                    ]
                }
            ],
            "clauses_without_numeric_delta": ["3.2"],
            "expected_tools": ["get_policy_detail"],
        },
    )
    assert evaluator.evaluate(good_case)[0].test_pass is True

    leaked_spec = good_spec.model_copy(
        update={"impact_analysis": "Update rules.py and run pytest."}
    )
    leaked_case = good_case.model_copy(update={"actual_output": leaked_spec})
    res_leaked = evaluator.evaluate(leaked_case)
    assert res_leaked[0].test_pass is False
    assert "Forbidden code/repo reference" in (res_leaked[0].reason or "")


def test_change_presenter_grounding_evaluator() -> None:
    evaluator = ChangePresenterGroundingEvaluator()
    verifications = [
        {
            "repo_full_name": "local-bank/core-rules",
            "passed": True,
            "status": "passed",
            "changed_files": ["src/core_rules/config.py"],
            "diff_patch": "-AML_CASH_LIMIT = 100_000\n+AML_CASH_LIMIT = 50_000\n",
        }
    ]
    good = ChangePresentationSummary(
        overview="Lowered AML_CASH_LIMIT from 100_000 to 50_000.",
        parameter_changes=[
            ObservedParameterChange(
                repository="local-bank/core-rules",
                file_path="src/core_rules/config.py",
                parameter_or_rule="AML_CASH_LIMIT",
                previous_value="100_000",
                new_value="50_000",
                clause_id="3.1",
                explanation="Matches Clause 3.1.",
            )
        ],
    )
    res = evaluator.evaluate(
        EvaluationData[Any, Any](
            input={},
            actual_output=good,
            metadata={
                "verifications": verifications,
                "expected_changes": [
                    {
                        "repository": "local-bank/core-rules",
                        "file_path": "src/core_rules/config.py",
                        "clause_id": "3.1",
                    }
                ],
            },
        )
    )
    assert res[0].test_pass is True

    fabricated = ChangePresentationSummary(
        overview="Changed unknown file.",
        parameter_changes=[
            ObservedParameterChange(
                repository="local-bank/core-rules",
                file_path="src/core_rules/invented.py",
                parameter_or_rule="FAKE",
                previous_value="1",
                new_value="2",
            )
        ],
    )
    res_fab = evaluator.evaluate(
        EvaluationData[Any, Any](
            input={},
            actual_output=fabricated,
            metadata={"verifications": verifications},
        )
    )
    assert res_fab[0].test_pass is False
    assert "invented.py" in (res_fab[0].reason or "")


def test_supervisor_trajectory_evaluator_and_coding_workspace_evaluator() -> None:
    sup_eval = SupervisorTrajectoryEvaluator()
    good_traj = [
        {"tool": "interpret_circular", "args": {}},
        {"tool": "map_obligations", "args": {}},
        {
            "tool": "run_coding_agent",
            "args": {
                "repository_full_name": "local-bank/core-rules",
                "previous_failures": "",
            },
        },
        {
            "tool": "verify_repository",
            "args": {"repository_full_name": "local-bank/core-rules"},
        },
        {
            "tool": "run_coding_agent",
            "args": {
                "repository_full_name": "local-bank/core-rules",
                "previous_failures": "AssertionError: AML_CASH_LIMIT expected 50000",
            },
        },
        {
            "tool": "verify_repository",
            "args": {"repository_full_name": "local-bank/core-rules"},
        },
    ]
    sup_case = EvaluationData[Any, Any](
        input={},
        actual_trajectory=good_traj,
        metadata={
            "repositories": ["local-bank/core-rules"],
            "expect_retry": True,
            "expected_failure_hint": "AML_CASH_LIMIT expected 50000",
        },
    )
    assert sup_eval.evaluate(sup_case)[0].test_pass is True

    out_of_order = [
        {"tool": "map_obligations", "args": {}},
        {"tool": "interpret_circular", "args": {}},
    ]
    assert (
        sup_eval.evaluate(
            EvaluationData[Any, Any](input={}, actual_trajectory=out_of_order)
        )[0].test_pass
        is False
    )

    code_eval = CodingWorkspaceEvaluator()
    code_case = EvaluationData[Any, Any](
        input={},
        actual_output={
            "coding_passed": True,
            "verifications": [
                {
                    "passed": True,
                    "changed_files": ["src/reporting_svc/formatter.py"],
                    "diff_patch": '+"threshold_currency": "INR"',
                }
            ],
            "git_status_porcelain": " M src/reporting_svc/formatter.py",
        },
        metadata={"expected_diff_tokens": ["threshold_currency", "INR"]},
    )
    assert code_eval.evaluate(code_case)[0].test_pass is True


async def test_mcp_replay_server_and_eval_runner_persist_report(
    tmp_path: Path,
) -> None:
    snapshot = {
        "policies": [
            {
                "policy_id": "SEBI-402",
                "regulator": "SEBI",
                "module": "treasury-fx",
                "owner_service": "ledger-api",
                "current_threshold": 15,
                "unit": "minutes",
            }
        ],
        "service_schemas": {
            "ledger-api": {"config_keys": ["MARGIN_ALERT_SLA_MINUTES"]}
        },
        "control_gaps": [],
        "maker_checker_params": {"proposed_sla_minutes": 10},
    }
    call_log: list[dict[str, Any]] = []
    async with replay_mcp_server(snapshot, call_log=call_log) as server:
        with mcp_tools_session([server]) as tools:
            assert any("get_policy_detail" in t.tool_name for t in tools)

    cases = [
        Case[Any, Any](
            name="runner-smoke",
            input="Clause 2.1: margin alert SLA 10 minutes instead of 15 minutes.",
            metadata={
                "expected_clause_ids": ["2.1"],
                "expected_effective_date": None,
                "required_grounding_tokens": ["10", "15"],
            },
        )
    ]

    async def _fake_task(_case: Case[Any, Any]) -> ParsedCircular:
        return ParsedCircular(
            circular_id="sebi-1",
            title="Margin SLA",
            regulator="SEBI",
            summary="Tighten SLA from 15 to 10 minutes.",
            clauses=[
                RegulatoryClause(
                    clause_id="2.1",
                    title="Margin SLA",
                    summary="10 minutes instead of 15 minutes.",
                    obligation_type="sla_change",
                )
            ],
        )

    reports_dir = tmp_path / "eval_reports"
    report = await run_agent_experiment(
        suite_name="unit_smoke",
        cases=cases,
        evaluators=[InterpreterExtractionEvaluator()],
        task_fn=_fake_task,
        prompt_agents=["interpreter"],
        reports_dir=reports_dir,
    )
    assert report.overall_score == 1.0
    saved = list(reports_dir.glob("unit_smoke_*.json"))
    assert len(saved) == 1
    payload = json.loads(saved[0].read_text(encoding="utf-8"))
    assert payload["all_passed"] is True
    assert "interpreter" in payload["prompts"]
