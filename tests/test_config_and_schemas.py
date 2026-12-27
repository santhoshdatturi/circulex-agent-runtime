from pathlib import Path

import pytest

from runtime.config import Settings, settings
from runtime.schemas import (
    ApplyPrFeedbackInput,
    PullRequestResult,
    RepoTaskSpec,
    RepoVerificationVerdict,
    RunCompliancePipelineInput,
    TargetRepositorySpec,
    VerificationVerdictReport,
)


def test_settings_singleton_resolves_paths_and_validates_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "CIRCULAR_ID", "circ-123")
    monkeypatch.setattr(settings, "CIRCULEX_ROOT_DIR", tmp_path)

    assert settings.circulars_dir == tmp_path / "circulars" / "circ-123"
    assert settings.state_dir == tmp_path / "state" / "circ-123"
    assert settings.reports_dir == tmp_path / "reports" / "circ-123"
    assert settings.workspace_dir == tmp_path / "workspace"
    assert (
        settings.global_verify_task_file
        == tmp_path / "workspace" / ".circulex" / "verify_task.md"
    )
    assert (
        settings.global_verification_verdict_file
        == tmp_path / "workspace" / ".circulex" / "verification_verdict.json"
    )
    assert settings.global_prs_dir == tmp_path / "workspace" / ".circulex" / "prs"
    assert (
        settings.pr_markdown_file("bank-org/core-rules")
        == tmp_path / "workspace" / ".circulex" / "prs" / "core-rules" / "PR.md"
    )
    assert (
        settings.pr_comment_markdown_file("bank-org/core-rules")
        == tmp_path / "workspace" / ".circulex" / "prs" / "core-rules" / "PR_COMMENT.md"
    )

    verdict = VerificationVerdictReport(
        passed=False,
        summary="Missing boundary check.",
        repos=[
            RepoVerificationVerdict(
                repo_full_name="bank-org/core-rules",
                passed=False,
                issues=["Removed test_limit assertion"],
                tampered_or_missing_tests=True,
            )
        ],
        feedback_for_coding_agent="Restore test_limit assertion.",
    )
    assert verdict.repos[0].tampered_or_missing_tests is True

    empty_settings = Settings(CIRCULAR_ID="")
    with pytest.raises(RuntimeError, match="CIRCULAR_ID"):
        empty_settings.validate_required()


def test_temporal_contracts_match_backend_fields() -> None:
    repo = TargetRepositorySpec(
        repository_id="repo-1",
        github_repo_id=42,
        full_name="bank-org/core-rules",
        default_branch="main",
        github_installation_id=987654,
    )
    pipeline_in = RunCompliancePipelineInput(
        circular_id="circ-123",
        s3_object_key="circulars/team-1/circ.pdf",
        repositories=[repo],
        circular_title="AML Cash Limit",
        regulator="RBI",
        reference_number="RBI/2026/01",
    )
    pr_out = PullRequestResult(
        repository_id="repo-1",
        branch_name="circulex/rbi-2026-01-aml-cash-limit-circ123",
        pr_number=17,
        pr_url="https://github.com/bank-org/core-rules/pull/17",
    )
    feedback_in = ApplyPrFeedbackInput(
        circular_id="circ-123",
        team_id="team-1",
        repository_full_name="bank-org/core-rules",
        pr_number=17,
        feedback="Please update threshold check.",
        branch_name="circulex/rbi-2026-01-aml-cash-limit-circ123",
    )

    assert pipeline_in.repositories[0].full_name == "bank-org/core-rules"
    assert pipeline_in.circular_title == "AML Cash Limit"
    assert pr_out.pr_number == 17
    assert feedback_in.pr_number == 17
    assert feedback_in.branch_name == "circulex/rbi-2026-01-aml-cash-limit-circ123"


def test_repo_task_spec_normalizes_unsplit_check_commands() -> None:
    spec = RepoTaskSpec.model_validate(
        {
            "repository_full_name": "bank-org/web",
            "summary": "Update rules",
            "check_commands": [["npm run lint"], "uv run pytest", ["npm", "test"]],
        }
    )
    assert spec.check_commands == [
        ["npm", "run", "lint"],
        ["uv", "run", "pytest"],
        ["npm", "test"],
    ]
