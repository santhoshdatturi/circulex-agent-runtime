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
    ParsedCircular,
    RegulatoryClause,
    RepoTaskSpec,
)
from runtime.schemas.temporal import TargetRepositorySpec


async def test_interpreter_and_policy_mapper_return_structured_outputs(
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
    expected_spec = ImplementationSpec(
        circular_id="circ-123",
        mappings=[
            ObligationMapping(
                clause_id="3.1",
                bank_policy_ref="AML_TXN_LIMIT",
                mcp_source="core__get_rule",
                current_rule_summary="100,000",
                required_change="50,000",
                target_repositories=["bank-org/core"],
            )
        ],
        repo_tasks=[
            RepoTaskSpec(
                repository_full_name="bank-org/core",
                summary="Update AML limit to 50,000",
                target_files=["rules/aml.py"],
                implementation_steps=["Update AML_LIMIT constant and tests."],
                check_commands=[["uv", "run", "pytest"]],
                clause_references=["3.1"],
            )
        ],
        impact_analysis="Impacts high-value domestic transfers.",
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
            assert "3.1" in prompt
            return SimpleNamespace(structured_output=expected_spec)

    monkeypatch.setattr(interp_module, "Agent", _FakeInterpreterAgent)
    monkeypatch.setattr(mapper_module, "Agent", _FakeMapperAgent)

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
        repositories=[
            TargetRepositorySpec(
                repository_id="r1",
                github_repo_id=1,
                full_name="bank-org/core",
                default_branch="main",
                github_installation_id=9,
            )
        ],
        mcp_servers=[],
    )
    assert spec == expected_spec
