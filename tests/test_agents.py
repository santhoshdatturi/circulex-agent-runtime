from types import SimpleNamespace

import pytest
from strands.models.openai import OpenAIModel

from runtime.agents import interpreter as interp_module
from runtime.agents import policy_mapper as mapper_module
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


async def test_interpreter_and_policy_mapper_return_structured_outputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected_parsed = ParsedCircular(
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

    class _FakeInterpreterAgent:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        async def invoke_async(self, prompt: str) -> SimpleNamespace:
            assert "circ-123" not in prompt
            assert "circ-123" not in str(self.kwargs.get("system_prompt", ""))
            return SimpleNamespace(structured_output=expected_parsed)

    class _FakeMapperAgent:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        async def invoke_async(self, prompt: str) -> SimpleNamespace:
            assert self.kwargs.get("structured_output_model") is PolicyMappingSpec
            assert "circ-123" not in prompt
            assert "circ-123" not in str(self.kwargs.get("system_prompt", ""))
            assert "3.1" in prompt
            return SimpleNamespace(structured_output=expected_mapping)

    monkeypatch.setattr(interp_module, "Agent", _FakeInterpreterAgent)
    monkeypatch.setattr(mapper_module, "Agent", _FakeMapperAgent)

    dummy_model = OpenAIModel(
        client_args={"base_url": "https://gateway.test/v1", "api_key": "test"},
        model_id="test-model",
    )
    parsed = await CircularInterpreterAgent(model=dummy_model).run(
        circular_text="Clause 3.1: threshold 50,000"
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
