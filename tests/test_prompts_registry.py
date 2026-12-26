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
        obligation_mappings="- **[C-1] `TXN_LIMIT`**: Current: 100k -> Required: 50k",
        check_commands="- uv run pytest",
        previous_failures="(none)",
    )
    assert "# Regulatory Compliance Implementation Task (`circ-123`)" in task_md

    policy_mapper = registry.load("policy_mapper")
    mapper_prompt = policy_mapper.render(
        circular_id="circ-123",
        repositories="- `bank-org/core` (default branch: `main`)",
    )
    assert "PolicyMappingSpec" in mapper_prompt

    verify_task = registry.load("verify_task")
    verify_prompt = verify_task.render(
        circular_id="circ-123",
        circular_title="AML Limit Update",
        circular_summary="Lower cash limit.",
        clause_references="- **3.1** (threshold): 50,000",
        obligation_mappings="- **[3.1] `TXN_LIMIT`**: 100k -> 50k",
        impact_analysis="Low risk.",
        modified_repositories="### `bank-org/core`",
        verdict_file_path=".circulex/verification_verdict.json",
        commit_messages_file_path=".circulex/commit_messages.json",
    )
    assert (
        "# Regulatory Compliance Code Verification & PR Authoring (`circ-123`)"
        in verify_prompt
    )
    assert ".circulex/verification_verdict.json" in verify_prompt
    assert ".circulex/commit_messages.json" in verify_prompt

    verify_feedback = registry.load("verify_feedback_task")
    verify_fb_prompt = verify_feedback.render(
        circular_id="circ-123",
        repository_full_name="bank-org/core",
        repo_dir_name="core",
        pr_number=7,
        feedback="Tighten validation.",
        verification_summary="- **Status:** PASSED",
        verdict_file_path=".circulex/verification_verdict.json",
        pr_comment_file_path=".circulex/prs/core/PR_COMMENT.md",
        commit_messages_file_path=".circulex/commit_messages.json",
    )
    assert (
        "# PR Review Feedback Verification & Comment Authoring (`circ-123`)"
        in verify_fb_prompt
    )
    assert ".circulex/prs/core/PR_COMMENT.md" in verify_fb_prompt
    assert ".circulex/commit_messages.json" in verify_fb_prompt

    feedback_task = registry.load("feedback_task")
    feedback_prompt = feedback_task.render(
        circular_id="circ-123",
        repository_full_name="bank-org/core",
        repo_dir_name="core",
        pr_number=7,
        feedback="Tighten validation.",
        check_commands="- `uv run pytest`",
        previous_failures="(none)",
        verification_constraint="Update/add tests covering the feedback and ensure all verification commands pass.",
    )
    assert "# PR Review Feedback Task (`circ-123`)" in feedback_prompt
    assert "Pull Request:** #7" in feedback_prompt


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
