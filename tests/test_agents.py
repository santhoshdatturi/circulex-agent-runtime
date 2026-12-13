from types import SimpleNamespace

import pytest
from strands.models.openai import OpenAIModel

from runtime.agents import change_presenter as presenter_module
from runtime.agents import interpreter as interp_module
from runtime.agents import policy_mapper as mapper_module
from runtime.agents.change_presenter import (
    ChangePresenterAgent,
    build_fallback_change_presentation,
)
from runtime.agents.interpreter import CircularInterpreterAgent
from runtime.agents.policy_mapper import PolicyMapperAgent
from runtime.schemas.compliance import (
    ImplementationSpec,
    ObligationMapping,
    ParameterProposal,
    ParsedCircular,
    PolicyMappingSpec,
    RegulatoryClause,
)
from runtime.schemas.reports import (
    ChangePresentationSummary,
    ObservedParameterChange,
    VerificationResult,
)


async def test_interpreter_policy_mapper_and_change_presenter_return_structured_outputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected_parsed = ParsedCircular(
        circular_id="circ-123",
        title="AML Threshold Update",
        regulator="RBI",
        summary="Lower reporting threshold.",
        clauses=[
            RegulatoryClause(
                clause_id="3.1",
                title="Threshold",
                summary="Report above 50,000.",
                obligation_type="threshold_change",
            )
        ],
    )
    expected_mapping = PolicyMappingSpec(
        circular_id="circ-123",
        mappings=[
            ObligationMapping(
                clause_id="3.1",
                bank_policy_ref="AML_TXN_LIMIT",
                mcp_source="core__get_rule",
                current_rule_summary="100,000",
                required_change="50,000",
                parameter_proposal=ParameterProposal(
                    policy_id="AML-204",
                    service_or_table="aml_alert_rules",
                    parameter_key="monthly_cash_limit_inr",
                    current_value="100000",
                    proposed_value="50000",
                    unit="INR",
                ),
            ),
            ObligationMapping(
                clause_id="3.2",
                bank_policy_ref="AML_DOC_POLICY",
                mcp_source="core__get_rule",
                current_rule_summary="Standard review",
                required_change="Add audit disclosure note.",
            ),
        ],
        impact_analysis="Impacts high-value domestic transfers.",
    )
    expected_presentation = ChangePresentationSummary(
        overview="Lowered AML_CASH_LIMIT from 100,000 to 50,000 in bank-org/core.",
        parameter_changes=[
            ObservedParameterChange(
                repository="bank-org/core",
                file_path="rules/aml.py",
                parameter_or_rule="AML_CASH_LIMIT",
                previous_value="100_000",
                new_value="50_000",
                clause_id="3.1",
                explanation="Matches revised RBI Clause 3.1 reporting limit.",
            )
        ],
    )

    class _FakeInterpreterAgent:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        async def invoke_async(self, prompt: str) -> SimpleNamespace:
            assert "circ-123" in prompt
            return SimpleNamespace(structured_output=expected_parsed)

    class _FakeMapperAgent:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        async def invoke_async(self, prompt: str) -> SimpleNamespace:
            assert self.kwargs.get("structured_output_model") is PolicyMappingSpec
            assert "3.1" in prompt
            return SimpleNamespace(structured_output=expected_mapping)

    class _FakePresenterAgent:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        async def invoke_async(self, prompt: str) -> SimpleNamespace:
            assert (
                self.kwargs.get("structured_output_model") is ChangePresentationSummary
            )
            assert "AML_CASH_LIMIT" in prompt
            return SimpleNamespace(structured_output=expected_presentation)

    monkeypatch.setattr(interp_module, "Agent", _FakeInterpreterAgent)
    monkeypatch.setattr(mapper_module, "Agent", _FakeMapperAgent)
    monkeypatch.setattr(presenter_module, "Agent", _FakePresenterAgent)

    dummy_model = OpenAIModel(
        client_args={"base_url": "https://gateway.test/v1", "api_key": "test"},
        model_id="test-model",
    )
    parsed = await CircularInterpreterAgent(model=dummy_model).run(
        circular_id="circ-123", circular_text="Clause 3.1: threshold 50,000"
    )
    assert parsed == expected_parsed

    spec = await PolicyMapperAgent(model=dummy_model).run(
        parsed=parsed,
        mcp_servers=[],
    )
    assert isinstance(spec, ImplementationSpec)
    assert spec.mappings == expected_mapping.mappings
    assert spec.impact_analysis == expected_mapping.impact_analysis
    assert spec.repo_tasks == []

    verifications = [
        VerificationResult(
            repo_full_name="bank-org/core",
            passed=True,
            status="skipped",
            changed_files=["rules/aml.py"],
            diff_patch="-AML_CASH_LIMIT = 100_000\n+AML_CASH_LIMIT = 50_000",
        )
    ]
    presentation = await ChangePresenterAgent(model=dummy_model).run(
        circular_id="circ-123",
        mappings=spec.mappings,
        verifications=verifications,
    )
    assert presentation == expected_presentation

    fallback = build_fallback_change_presentation(spec.mappings, verifications)
    assert fallback.parameter_changes[0].previous_value == "100,000"
    assert fallback.parameter_changes[0].new_value == "50,000"
