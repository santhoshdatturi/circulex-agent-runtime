from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from runtime.agents.coding_runner import CodingRunner, render_global_task_markdown
from runtime.config import settings
from runtime.pipeline import compliance_pipeline as cp_module
from runtime.schemas.compliance import (
    ImplementationSpec,
    ObligationMapping,
    ParsedCircular,
    RegulatoryClause,
    RepoTaskSpec,
)
from runtime.schemas.reports import CommandCheckResult, VerificationResult
from runtime.schemas.temporal import RunCompliancePipelineInput, TargetRepositorySpec


def _configure_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    overrides = {
        "CIRCULAR_ID": "circ-123",
        "AWS_S3_BUCKET_NAME": "circulex",
        "CIRCULAR_S3_KEY": "circulars/team-1/rbi.txt",
        "BACKEND_API_URL": "https://api.circulex.test/v1",
        "SANDBOX_API_JWT": "jwt-secret",
        "TEMPORAL_TASK_QUEUE": "sandbox-circ-123",
        "AI_GATEWAY_URL": "https://gateway.circulex.test/v1",
        "AI_GATEWAY_API_KEY": "gw-secret",
        "MODEL_REASONING": "anthropic/claude-sonnet-4",
        "MODEL_EXTRACTION": "openai/gpt-4.1-mini",
        "MODEL_CODING": "anthropic/claude-sonnet-4",
        "CIRCULEX_ROOT_DIR": tmp_path,
    }
    for key, value in overrides.items():
        monkeypatch.setattr(settings, key, value)


def test_coding_runner_strips_outer_secrets_and_renders_global_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "super-secret")
    monkeypatch.setenv("SANDBOX_API_JWT", "outer-jwt")
    _configure_settings(monkeypatch, tmp_path)
    runner = CodingRunner()

    env = runner._build_sandbox_env()
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert "SANDBOX_API_JWT" not in env
    assert env["OPENAI_BASE_URL"] == "https://gateway.circulex.test/v1"
    assert env["OPENAI_API_KEY"] == "gw-secret"
    assert env["GOOSE_MODEL"] == "anthropic/claude-sonnet-4"

    spec = ImplementationSpec(
        circular_id="circ-123",
        repo_tasks=[
            RepoTaskSpec(
                repository_full_name="bank-org/core-rules",
                summary="Update limit",
                target_files=["rules.py"],
                implementation_steps=["Change constant"],
                check_commands=[["uv", "run", "pytest"]],
                clause_references=["3.1"],
            ),
            RepoTaskSpec(
                repository_full_name="bank-org/reporting-svc",
                summary="Update schema",
                target_files=["schema.py"],
                implementation_steps=["Add field"],
                check_commands=[["uv", "run", "pytest"]],
                clause_references=["3.1"],
            ),
        ],
    )
    task_md = render_global_task_markdown(spec)
    assert "bank-org/core-rules, bank-org/reporting-svc" in task_md
    assert "core-rules/rules.py" in task_md
    assert "reporting-svc/schema.py" in task_md


async def test_compliance_pipeline_opens_pr_only_for_modified_repos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_settings(monkeypatch, tmp_path)
    circular_file = tmp_path / "circulars" / "circ-123" / "rbi.txt"
    circular_file.parent.mkdir(parents=True)
    circular_file.write_text("# Clause 3.1\nThreshold 50,000", encoding="utf-8")

    monkeypatch.setattr(
        cp_module, "download_circular", AsyncMock(return_value=circular_file)
    )
    upload_mock = AsyncMock(
        return_value="reports/team-1/circ-123/compliance_report.json"
    )
    monkeypatch.setattr(cp_module, "upload_report_file", upload_mock)
    monkeypatch.setattr(cp_module, "prepare_repo_toolchain", AsyncMock(return_value=[]))

    parsed = ParsedCircular(
        circular_id="circ-123",
        title="Threshold Update",
        summary="Update threshold.",
        clauses=[
            RegulatoryClause(
                clause_id="3.1",
                title="Limit",
                summary="50,000",
                obligation_type="threshold",
            )
        ],
    )
    spec = ImplementationSpec(
        circular_id="circ-123",
        mappings=[
            ObligationMapping(
                clause_id="3.1",
                bank_policy_ref="TXN_LIMIT",
                current_rule_summary="100k",
                required_change="50k",
                target_repositories=["bank-org/core-rules"],
            )
        ],
        repo_tasks=[
            RepoTaskSpec(
                repository_full_name="bank-org/core-rules",
                summary="Update TXN_LIMIT",
                check_commands=[["pytest"]],
                clause_references=["3.1"],
            )
        ],
        impact_analysis="Low risk",
    )

    backend = MagicMock()
    backend.get_mcp_servers = AsyncMock(return_value=[])
    backend.get_token_for_repository = AsyncMock(return_value="ghs_tok")

    git_ops = MagicMock()
    git_ops.clone_or_checkout = AsyncMock(
        side_effect=lambda **kw: tmp_path / "workspace" / kw["full_name"].split("/")[-1]
    )
    git_ops.commit_and_push = AsyncMock(return_value=True)

    pr_client = MagicMock()
    pr_client.ensure_pull_request = AsyncMock(
        return_value=(77, "https://github.com/bank-org/core-rules/pull/77")
    )

    interp = MagicMock()
    interp.run = AsyncMock(return_value=parsed)
    mapper = MagicMock()
    mapper.run = AsyncMock(return_value=spec)

    runner = MagicMock()
    runner.run = AsyncMock(
        return_value=CommandCheckResult(command=["box"], exit_code=0)
    )

    async def _fake_verify(
        repo_dir: Path, *, repo_full_name: str, **_kw: object
    ) -> VerificationResult:
        if repo_full_name == "bank-org/core-rules":
            return VerificationResult(
                repo_full_name=repo_full_name,
                passed=True,
                checks=[CommandCheckResult(command=["pytest"], exit_code=0)],
                changed_files=["rules.py"],
            )
        return VerificationResult(
            repo_full_name=repo_full_name,
            passed=True,
            checks=[CommandCheckResult(command=["pytest"], exit_code=0)],
            changed_files=[],
        )

    monkeypatch.setattr(cp_module, "verify_repository", _fake_verify)

    payload = RunCompliancePipelineInput(
        circular_id="circ-123",
        s3_object_key="circulars/team-1/rbi.txt",
        repositories=[
            TargetRepositorySpec("r1", 1, "bank-org/core-rules", "main", 99),
            TargetRepositorySpec("r2", 2, "bank-org/unchanged-repo", "main", 99),
        ],
    )

    results = await cp_module.run_compliance_pipeline_impl(
        payload,
        backend=backend,
        git_ops=git_ops,
        pr_client=pr_client,
        interpreter=interp,
        policy_mapper=mapper,
        coding_runner=runner,
    )

    assert len(results) == 1
    assert results[0].repository_id == "r1"
    assert results[0].pr_number == 77
    assert (settings.state_dir / "01_parsed_circular.json").exists()
    assert (settings.state_dir / "02_implementation_spec.json").exists()
    upload_mock.assert_awaited_once()
