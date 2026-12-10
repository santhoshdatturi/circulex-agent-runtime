import pytest

from runtime.prompts.registry import PromptRegistry


def test_prompt_registry_loads_and_renders_v1_templates() -> None:
    registry = PromptRegistry()

    supervisor = registry.load("supervisor")
    assert supervisor.version == "v1"
    assert len(supervisor.sha256) == 16
    rendered = supervisor.render(
        circular_id="circ-123",
        repositories="- `bank-org/core` (default branch: `main`)",
    )
    assert "circ-123" in rendered
    assert "bank-org/core" in rendered

    coding_task = registry.load("coding_task")
    task_md = coding_task.render(
        circular_id="circ-123",
        repository_full_name="bank-org/core",
        summary="Update AML limit",
        clause_references="- C-1",
        target_files="- rules.py",
        implementation_steps="1. Update limit",
        check_commands="- uv run pytest",
        previous_failures="(none)",
    )
    assert "# Regulatory Compliance Implementation Task (`circ-123`)" in task_md


def test_prompt_registry_respects_env_override_and_validates_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = PromptRegistry()

    template = registry.load("interpreter")
    with pytest.raises(ValueError, match="circular_id"):
        template.render()

    monkeypatch.setenv("PROMPT_VERSION_INTERPRETER", "v99")
    with pytest.raises(FileNotFoundError, match="v99"):
        registry.load("interpreter")
