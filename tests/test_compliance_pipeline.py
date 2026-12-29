import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from temporalio.exceptions import ApplicationError

from runtime.config import settings
from runtime.infra.git_ops import GitCommandError, GitOpsClient, run_git
from runtime.pipeline import compliance_pipeline as cp_module
from runtime.schemas.compliance import (
    ImplementationSpec,
    ObligationMapping,
    ParameterProposal,
    ParsedCircular,
    RegulatoryClause,
)
from runtime.schemas.reports import (
    BankComplianceReport,
    CommandCheckResult,
    VerificationResult,
)
from runtime.schemas.temporal import (
    RunCompliancePipelineInput,
    TargetRepositorySpec,
)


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


def _write_verdict(
    *,
    passed: bool,
    summary: str,
    repos: list[dict[str, object]],
    feedback: str = "",
) -> None:
    settings.global_verification_verdict_file.parent.mkdir(parents=True, exist_ok=True)
    settings.global_verification_verdict_file.write_text(
        json.dumps(
            {
                "passed": passed,
                "summary": summary,
                "repos": repos,
                "feedback_for_coding_agent": feedback,
            }
        ),
        encoding="utf-8",
    )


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
        mappings=[
            ObligationMapping(
                clause_id="3.1",
                bank_policy_ref="TXN_LIMIT",
                mcp_source="core__get_rule",
                current_rule_summary="100k",
                required_change="50k",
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

    async def _fake_verifier_run(task_md: str) -> CommandCheckResult:
        assert "bank-org/core-rules" in task_md
        assert "bank-org/unchanged-repo" not in task_md
        _write_verdict(
            passed=True,
            summary="Verified TXN_LIMIT update and tests.",
            repos=[
                {
                    "repo_full_name": "bank-org/core-rules",
                    "passed": True,
                    "summary": "TXN_LIMIT lowered to 50_000 in rules.py.",
                    "issues": [],
                    "tampered_or_missing_tests": False,
                }
            ],
        )
        pr_path = settings.pr_markdown_file("bank-org/core-rules")
        pr_path.parent.mkdir(parents=True, exist_ok=True)
        pr_path.write_text(
            "## Summary\n\nLowered `TXN_LIMIT` in `rules.py` from `100_000` to `50_000` for Clause 3.1.\n\n"
            "### Verification\n- `pytest` passed and code audit verified test coverage.\n",
            encoding="utf-8",
        )
        return CommandCheckResult(command=["box"], exit_code=0)

    verifier = MagicMock()
    verifier.run = AsyncMock(side_effect=_fake_verifier_run)

    async def _fake_verify(
        repo_dir: Path, *, repo_full_name: str, **_kw: object
    ) -> VerificationResult:
        if repo_full_name == "bank-org/core-rules":
            return VerificationResult(
                repo_full_name=repo_full_name,
                passed=True,
                status="passed",
                checks=[CommandCheckResult(command=["pytest"], exit_code=0)],
                changed_files=["rules.py"],
                diff_stat=" rules.py | 2 +-",
            )
        return VerificationResult(
            repo_full_name=repo_full_name,
            passed=True,
            status="skipped",
            skipped_reason="No automated scripts found.",
            checks=[],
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
        circular_title="Backend Cash Limit Update",
        regulator="RBI",
        reference_number="RBI/2026/42",
    )

    results = await cp_module.run_compliance_pipeline_impl(
        payload,
        backend=backend,
        git_ops=git_ops,
        pr_client=pr_client,
        interpreter=interp,
        policy_mapper=mapper,
        coding_runner=runner,
        verification_runner=verifier,
    )

    assert len(results) == 1
    assert results[0].repository_id == "r1"
    assert results[0].pr_number == 77
    assert (
        results[0].branch_name
        == "circulex/rbi-2026-42-backend-cash-limit-update-circ123"
    )
    assert (settings.state_dir / "01_parsed_circular.json").exists()
    assert (settings.state_dir / "02_implementation_spec.json").exists()
    assert upload_mock.await_count == 2
    uploaded_filenames = [
        call.kwargs.get("filename") for call in upload_mock.await_args_list
    ]
    assert uploaded_filenames == [None, "implementation_spec.md"]
    spec_md = (settings.reports_dir / "implementation_spec.md").read_text("utf-8")
    assert "# Regulatory Compliance Implementation Task" in spec_md
    assert "3.1" in spec_md
    verifier.run.assert_awaited_once()

    assert (
        pr_client.ensure_pull_request.call_args.kwargs["title"]
        == "[Circulex] RBI/2026/42: Backend Cash Limit Update"
    )
    assert (
        pr_client.ensure_pull_request.call_args.kwargs["head_branch"]
        == "circulex/rbi-2026-42-backend-cash-limit-update-circ123"
    )
    pr_body = pr_client.ensure_pull_request.call_args.kwargs["body"]
    assert "Lowered `TXN_LIMIT` in `rules.py`" in pr_body
    assert "### Changed Values & Parameters" not in pr_body

    report = BankComplianceReport.model_validate_json(
        (settings.reports_dir / "compliance_report.json").read_text("utf-8")
    )
    assert report.obligation_mappings[0].current_rule_summary == "100k"
    assert report.obligation_mappings[0].required_change == "50k"
    assert not hasattr(report, "parameter_changes")


async def test_compliance_pipeline_handles_scriptless_repo_and_verifier_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_settings(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "MAX_CODING_ATTEMPTS", 2)
    circular_file = tmp_path / "circulars" / "circ-123" / "rbi.txt"
    circular_file.parent.mkdir(parents=True)
    circular_file.write_text("# Clause 2.1\nLimit 90 days", encoding="utf-8")

    repo_dir = tmp_path / "workspace" / "todoer"
    repo_dir.mkdir(parents=True)
    await run_git(["init", "-b", "main"], cwd=repo_dir)
    await run_git(["config", "user.name", "Test"], cwd=repo_dir)
    await run_git(["config", "user.email", "test@example.com"], cwd=repo_dir)
    (repo_dir / "package.json").write_text(
        '{"name":"todoer","scripts":{"dev":"vite"}}\n', encoding="utf-8"
    )
    (repo_dir / "config.js").write_text(
        "export const RETENTION_DAYS = 180;\n", encoding="utf-8"
    )
    await run_git(["add", "-A"], cwd=repo_dir)
    await run_git(["commit", "-m", "init"], cwd=repo_dir)

    monkeypatch.setattr(
        cp_module, "download_circular", AsyncMock(return_value=circular_file)
    )
    monkeypatch.setattr(
        cp_module,
        "upload_report_file",
        AsyncMock(return_value="reports/team-1/circ-123/compliance_report.json"),
    )
    monkeypatch.setattr(cp_module, "prepare_repo_toolchain", AsyncMock(return_value=[]))

    parsed = ParsedCircular(
        title="Retention Update",
        summary="Reduce retention to 90 days.",
        clauses=[
            RegulatoryClause(
                clause_id="2.1",
                title="Retention",
                summary="90 days max.",
                obligation_type="limit",
            )
        ],
    )
    spec = ImplementationSpec(
        mappings=[
            ObligationMapping(
                clause_id="2.1",
                bank_policy_ref="RETENTION_DAYS",
                current_rule_summary="180",
                required_change="90",
            )
        ],
        impact_analysis="Shortens todo retention window.",
    )

    backend = MagicMock()
    backend.get_mcp_servers = AsyncMock(return_value=[])
    backend.get_token_for_repository = AsyncMock(return_value="ghs_tok")

    git_ops = GitOpsClient(workspace_dir=tmp_path / "workspace")
    commit_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(git_ops, "clone_or_checkout", AsyncMock(return_value=repo_dir))
    monkeypatch.setattr(git_ops, "commit_and_push", commit_mock)

    pr_client = MagicMock()
    pr_client.ensure_pull_request = AsyncMock(
        return_value=(12, "https://github.com/santhoshdatturi/todoer/pull/12")
    )

    interp = MagicMock()
    interp.run = AsyncMock(return_value=parsed)
    mapper = MagicMock()
    mapper.run = AsyncMock(return_value=spec)

    coding_prompts: list[str] = []

    async def _fake_goose_run(task_md: str) -> CommandCheckResult:
        coding_prompts.append(task_md)
        new_val = 120 if len(coding_prompts) == 1 else 90
        (repo_dir / "config.js").write_text(
            f"export const RETENTION_DAYS = {new_val};\n", encoding="utf-8"
        )
        return CommandCheckResult(command=["box"], exit_code=0)

    runner = MagicMock()
    runner.run = AsyncMock(side_effect=_fake_goose_run)

    verify_calls = 0

    async def _fake_verifier_run(task_md: str) -> CommandCheckResult:
        nonlocal verify_calls
        verify_calls += 1
        assert "SKIPPED" in task_md
        assert ".circulex/commit_messages.json" in task_md
        if verify_calls == 1:
            _write_verdict(
                passed=False,
                summary="Wrong threshold value in config.js.",
                repos=[
                    {
                        "repo_full_name": "santhoshdatturi/todoer",
                        "passed": False,
                        "summary": "RETENTION_DAYS set to 120 instead of 90.",
                        "issues": ["Set RETENTION_DAYS to 90 per Clause 2.1"],
                        "tampered_or_missing_tests": False,
                    }
                ],
                feedback="Update RETENTION_DAYS in config.js from 120 to 90.",
            )
        else:
            # Passed verdict without writing PR.md -> exercises deterministic fallback PR body
            _write_verdict(
                passed=True,
                summary="Verified RETENTION_DAYS is now 90.",
                repos=[
                    {
                        "repo_full_name": "santhoshdatturi/todoer",
                        "passed": True,
                        "summary": "Correctly updated to 90.",
                        "issues": [],
                        "tampered_or_missing_tests": False,
                    }
                ],
            )
            settings.global_commit_messages_file.parent.mkdir(
                parents=True, exist_ok=True
            )
            settings.global_commit_messages_file.write_text(
                json.dumps(
                    {
                        "santhoshdatturi/todoer": {
                            "subject": "feat(retention): reduce RETENTION_DAYS from 180 to 90",
                            "body": "Lower RETENTION_DAYS in config.js from 180 to 90 to comply with Clause 2.1.",
                        }
                    }
                ),
                encoding="utf-8",
            )
        return CommandCheckResult(command=["box"], exit_code=0)

    verifier = MagicMock()
    verifier.run = AsyncMock(side_effect=_fake_verifier_run)

    results = await cp_module.run_compliance_pipeline_impl(
        RunCompliancePipelineInput(
            circular_id="circ-123",
            s3_object_key="circulars/team-1/rbi.txt",
            repositories=[
                TargetRepositorySpec("r1", 1, "santhoshdatturi/todoer", "main", 99)
            ],
        ),
        backend=backend,
        git_ops=git_ops,
        pr_client=pr_client,
        interpreter=interp,
        policy_mapper=mapper,
        coding_runner=runner,
        verification_runner=verifier,
    )

    assert len(results) == 1
    assert results[0].pr_number == 12
    assert runner.run.await_count == 2
    assert verifier.run.await_count == 2
    assert "Update RETENTION_DAYS in config.js from 120 to 90." in coding_prompts[1]
    pr_body = pr_client.ensure_pull_request.call_args.kwargs["body"]
    assert "**SKIPPED**" in pr_body
    assert "RETENTION_DAYS" in pr_body
    assert commit_mock.call_args.kwargs["message"] == (
        "feat(retention): reduce RETENTION_DAYS from 180 to 90\n\n"
        "Lower RETENTION_DAYS in config.js from 180 to 90 to comply with Clause 2.1."
    )


async def test_compliance_pipeline_uploads_report_when_only_parameter_proposals_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_settings(monkeypatch, tmp_path)
    circular_file = tmp_path / "circulars" / "circ-123" / "rbi.txt"
    circular_file.parent.mkdir(parents=True)
    circular_file.write_text("# Clause 4.1\nCool-off cap 25,000 INR", encoding="utf-8")

    monkeypatch.setattr(
        cp_module, "download_circular", AsyncMock(return_value=circular_file)
    )
    upload_mock = AsyncMock(
        return_value="reports/team-1/circ-123/compliance_report.json"
    )
    monkeypatch.setattr(cp_module, "upload_report_file", upload_mock)

    parsed = ParsedCircular(
        title="UPI Cool-Off Cap",
        summary="Reduce cool-off cap to 25,000 INR.",
        clauses=[
            RegulatoryClause(
                clause_id="4.1",
                title="Cool-Off Cap",
                summary="25,000 INR max.",
                obligation_type="threshold",
            )
        ],
    )
    spec = ImplementationSpec(
        mappings=[
            ObligationMapping(
                clause_id="4.1",
                bank_policy_ref="UPI-301",
                mcp_source="payments__get_policy_detail",
                current_rule_summary="50,000 INR",
                required_change="25,000 INR",
                parameter_proposal=ParameterProposal(
                    policy_id="UPI-301",
                    service_or_table="beneficiary_transfer_limits.max_amount_inr",
                    parameter_key="UPI_NEW_PAYEE_CAP_INR",
                    current_value="50000",
                    proposed_value="25000",
                    unit="INR",
                    rationale="RBI Clause 4.1 lowers cool-off transaction cap.",
                ),
            ),
            ObligationMapping(
                clause_id="4.2",
                bank_policy_ref="UPI-GOVERNANCE",
                current_rule_summary="Annual policy review",
                required_change="Log board acknowledgement.",
            ),
        ],
        impact_analysis="Requires DB threshold update only.",
    )

    backend = MagicMock()
    backend.get_mcp_servers = AsyncMock(return_value=[])
    pr_client = MagicMock()
    pr_client.ensure_pull_request = AsyncMock()
    interp = MagicMock()
    interp.run = AsyncMock(return_value=parsed)
    mapper = MagicMock()
    mapper.run = AsyncMock(return_value=spec)
    runner = MagicMock()
    runner.run = AsyncMock()

    results = await cp_module.run_compliance_pipeline_impl(
        RunCompliancePipelineInput(
            circular_id="circ-123",
            s3_object_key="circulars/team-1/rbi.txt",
            repositories=[],
        ),
        backend=backend,
        pr_client=pr_client,
        interpreter=interp,
        policy_mapper=mapper,
        coding_runner=runner,
    )

    assert results == []
    runner.run.assert_not_awaited()
    pr_client.ensure_pull_request.assert_not_awaited()
    upload_mock.assert_awaited_once()

    report = BankComplianceReport.model_validate_json(
        (settings.reports_dir / "compliance_report.json").read_text("utf-8")
    )
    assert len(report.parameter_proposals) == 1
    assert report.change_scope == "db_only"
    assert report.parameter_proposals[0].parameter_key == "UPI_NEW_PAYEE_CAP_INR"
    assert report.parameter_proposals[0].proposed_value == "25000"
    assert report.obligation_mappings[1].parameter_proposal is None


def test_branch_name_deduplicates_reference_and_fallback_pr_body_handles_empty_title() -> None:
    assert (
        cp_module.build_circular_branch_name(
            circular_id="circ-123",
            title="RBI/2026/01 Cash Limit Update",
            reference_number="RBI/2026/01",
        )
        == "circulex/rbi-2026-01-cash-limit-update-circ123"
    )
    body = cp_module.format_fallback_pr_body(
        parsed=ParsedCircular(
            title="",
            regulator="RBI",
            reference_number="RBI/2026/01",
            summary="Lower threshold.",
        ),
        spec=ImplementationSpec(),
        verification=VerificationResult(repo_full_name="org/repo", passed=True),
    )
    assert "## Regulatory Circular: Regulatory Compliance Update" in body
    assert "**Reference:** RBI / RBI/2026/01" in body


async def test_compliance_pipeline_raises_structured_no_changes_and_partial_pr_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_settings(monkeypatch, tmp_path)
    circular_file = tmp_path / "circulars" / "circ-123" / "rbi.txt"
    circular_file.parent.mkdir(parents=True)
    circular_file.write_text("# Clause 1\nInformational notice.", encoding="utf-8")

    monkeypatch.setattr(
        cp_module, "download_circular", AsyncMock(return_value=circular_file)
    )
    monkeypatch.setattr(
        cp_module,
        "upload_report_file",
        AsyncMock(return_value="reports/team-1/circ-123/implementation_spec.md"),
    )
    monkeypatch.setattr(cp_module, "prepare_repo_toolchain", AsyncMock(return_value=[]))

    parsed = ParsedCircular(title="Notice", summary="Informational.")
    spec = ImplementationSpec(mappings=[], impact_analysis="No impact.")

    backend = MagicMock()
    backend.get_mcp_servers = AsyncMock(return_value=[])
    backend.get_token_for_repository = AsyncMock(return_value="ghs_tok")
    git_ops = MagicMock()
    git_ops.clone_or_checkout = AsyncMock(
        side_effect=lambda **kw: tmp_path / "workspace" / kw["full_name"].split("/")[-1]
    )
    interp = MagicMock()
    interp.run = AsyncMock(return_value=parsed)
    mapper = MagicMock()
    mapper.run = AsyncMock(return_value=spec)
    runner = MagicMock()
    runner.run = AsyncMock(
        return_value=CommandCheckResult(command=["box"], exit_code=0)
    )
    verifier = MagicMock()

    monkeypatch.setattr(
        cp_module,
        "verify_repository",
        AsyncMock(
            return_value=VerificationResult(
                repo_full_name="org/repo-a",
                passed=True,
                status="passed",
                changed_files=[],
            )
        ),
    )

    payload = RunCompliancePipelineInput(
        circular_id="circ-123",
        s3_object_key="circulars/team-1/rbi.txt",
        repositories=[
            TargetRepositorySpec("r1", 1, "org/repo-a", "main", 99),
            TargetRepositorySpec("r2", 2, "org/repo-b", "main", 99),
        ],
    )

    with pytest.raises(ApplicationError) as no_change_exc:
        await cp_module.run_compliance_pipeline_impl(
            payload,
            backend=backend,
            git_ops=git_ops,
            pr_client=MagicMock(),
            interpreter=interp,
            policy_mapper=mapper,
            coding_runner=runner,
            verification_runner=verifier,
        )
    assert no_change_exc.value.non_retryable is True
    assert no_change_exc.value.type == "no_changes_produced"
    assert no_change_exc.value.details[0]["error_code"] == "no_changes_produced"

    # Partial PR failure: repo-a pushes and opens PR, repo-b fails on push -> opened_prs preserved
    monkeypatch.setattr(
        cp_module,
        "verify_repository",
        AsyncMock(
            side_effect=[
                VerificationResult(
                    repo_full_name="org/repo-a",
                    passed=True,
                    status="passed",
                    changed_files=["a.py"],
                ),
                VerificationResult(
                    repo_full_name="org/repo-b",
                    passed=True,
                    status="passed",
                    changed_files=["b.py"],
                ),
            ]
        ),
    )

    async def _fake_verifier_pass(_task_md: str) -> CommandCheckResult:
        _write_verdict(
            passed=True,
            summary="Verified both repos.",
            repos=[
                {"repo_full_name": "org/repo-a", "passed": True, "summary": "ok"},
                {"repo_full_name": "org/repo-b", "passed": True, "summary": "ok"},
            ],
        )
        return CommandCheckResult(command=["box"], exit_code=0)

    verifier.run = AsyncMock(side_effect=_fake_verifier_pass)

    push_calls = 0

    async def _fake_push(*_args: object, **_kwargs: object) -> bool:
        nonlocal push_calls
        push_calls += 1
        if push_calls == 2:
            raise GitCommandError("remote rejected")
        return True

    git_ops.commit_and_push = AsyncMock(side_effect=_fake_push)
    pr_client = MagicMock()
    pr_client.ensure_pull_request = AsyncMock(
        return_value=(101, "https://github.com/org/repo-a/pull/101")
    )

    with pytest.raises(ApplicationError) as partial_exc:
        await cp_module.run_compliance_pipeline_impl(
            payload,
            backend=backend,
            git_ops=git_ops,
            pr_client=pr_client,
            interpreter=interp,
            policy_mapper=mapper,
            coding_runner=runner,
            verification_runner=verifier,
        )

    detail = partial_exc.value.details[0]
    assert detail["error_code"] == "git_push_failed"
    assert len(detail["opened_prs"]) == 1
    assert detail["opened_prs"][0]["repository_id"] == "r1"
    assert detail["opened_prs"][0]["pr_number"] == 101
    assert len(detail["failed_repos"]) == 1
    assert detail["failed_repos"][0]["repository_id"] == "r2"


async def test_compliance_pipeline_fails_when_placeholder_mappings_have_no_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_settings(monkeypatch, tmp_path)
    circular_file = tmp_path / "circulars" / "circ-empty" / "rbi.txt"
    circular_file.parent.mkdir(parents=True)
    circular_file.write_text("# Clause 1\nUpdate KYC rules.", encoding="utf-8")

    monkeypatch.setattr(
        cp_module, "download_circular", AsyncMock(return_value=circular_file)
    )
    upload_mock = AsyncMock(return_value="https://s3.example.com/report.json")
    monkeypatch.setattr(cp_module, "upload_report_file", upload_mock)

    parsed = ParsedCircular(title="KYC Update", summary="Update KYC rules.")
    spec = ImplementationSpec.model_validate(
        {
            "mappings": [
                {
                    "clause_id": "1",
                    "bank_policy_ref": "",
                    "current_rule_summary": "",
                    "required_change": "",
                    "parameter_proposal": {
                        "policy_id": "",
                        "service_or_table": "",
                        "parameter_key": "",
                        "current_value": "",
                        "proposed_value": "",
                    },
                }
            ],
            "impact_analysis": "",
        }
    )

    backend = MagicMock()
    backend.get_mcp_servers = AsyncMock(return_value=[])
    interp = MagicMock()
    interp.run = AsyncMock(return_value=parsed)
    mapper = MagicMock()
    mapper.run = AsyncMock(return_value=spec)

    with pytest.raises(ApplicationError) as exc_info:
        await cp_module.run_compliance_pipeline_impl(
            RunCompliancePipelineInput(
                circular_id="circ-empty",
                s3_object_key="circulars/team-1/rbi.txt",
                repositories=[],
            ),
            backend=backend,
            interpreter=interp,
            policy_mapper=mapper,
            coding_runner=MagicMock(),
            verification_runner=MagicMock(),
        )

    assert exc_info.value.non_retryable is True
    assert exc_info.value.type == "no_changes_produced"
    upload_mock.assert_not_awaited()


async def test_compliance_pipeline_uploads_draft_report_before_coding_and_updates_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_settings(monkeypatch, tmp_path)
    circular_file = tmp_path / "circulars" / "circ-123" / "rbi.txt"
    circular_file.parent.mkdir(parents=True)
    circular_file.write_text("# Clause 4.1\nCool-off cap 25,000 INR", encoding="utf-8")

    monkeypatch.setattr(
        cp_module, "download_circular", AsyncMock(return_value=circular_file)
    )
    monkeypatch.setattr(
        cp_module,
        "upload_report_file",
        AsyncMock(return_value="reports/team-1/circ-123/implementation_spec.md"),
    )
    monkeypatch.setattr(cp_module, "prepare_repo_toolchain", AsyncMock(return_value=[]))

    uploaded_scopes: list[str] = []
    uploaded_specs: list[str] = []

    async def _fake_upload(
        local_path: Path,
        *,
        team_id: str,
        circular_id: str,
        filename: str | None = None,
    ) -> str:
        raw_content = await asyncio.to_thread(local_path.read_text, encoding="utf-8")
        if filename == "implementation_spec.md":
            uploaded_specs.append(raw_content)
            return f"reports/{team_id}/{circular_id}/{filename}"
        report = BankComplianceReport.model_validate_json(raw_content)
        uploaded_scopes.append(report.change_scope)
        return f"reports/{team_id}/{circular_id}/compliance_report.json"

    upload_mock = AsyncMock(side_effect=_fake_upload)
    monkeypatch.setattr(cp_module, "upload_report_file", upload_mock)

    parsed = ParsedCircular(
        title="UPI Cool-Off Cap",
        summary="Reduce cool-off cap to 25,000 INR.",
        clauses=[
            RegulatoryClause(
                clause_id="4.1",
                title="Cool-Off Cap",
                summary="25,000 INR max.",
                obligation_type="threshold",
            )
        ],
    )
    spec = ImplementationSpec(
        mappings=[
            ObligationMapping(
                clause_id="4.1",
                bank_policy_ref="UPI-301",
                mcp_source="payments__get_policy_detail",
                current_rule_summary="50,000 INR",
                required_change="25,000 INR",
                parameter_proposal=ParameterProposal(
                    policy_id="UPI-301",
                    service_or_table="beneficiary_transfer_limits.max_amount_inr",
                    parameter_key="UPI_NEW_PAYEE_CAP_INR",
                    current_value="50000",
                    proposed_value="25000",
                    unit="INR",
                    rationale="RBI Clause 4.1 lowers cool-off transaction cap.",
                ),
            )
        ],
        impact_analysis="Requires DB threshold update and code validation.",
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
        return_value=(88, "https://github.com/bank-org/core-rules/pull/88")
    )
    interp = MagicMock()
    interp.run = AsyncMock(return_value=parsed)
    mapper = MagicMock()
    mapper.run = AsyncMock(return_value=spec)

    async def _assert_draft_uploaded_before_coding(_task_md: str) -> CommandCheckResult:
        assert uploaded_scopes == ["db_only"]
        return CommandCheckResult(command=["box"], exit_code=0)

    runner = MagicMock()
    runner.run = AsyncMock(side_effect=_assert_draft_uploaded_before_coding)

    async def _fake_verifier_pass(_task_md: str) -> CommandCheckResult:
        _write_verdict(
            passed=True,
            summary="Verified code update.",
            repos=[
                {
                    "repo_full_name": "bank-org/core-rules",
                    "passed": True,
                    "summary": "ok",
                }
            ],
        )
        return CommandCheckResult(command=["box"], exit_code=0)

    verifier = MagicMock()
    verifier.run = AsyncMock(side_effect=_fake_verifier_pass)
    monkeypatch.setattr(
        cp_module,
        "verify_repository",
        AsyncMock(
            return_value=VerificationResult(
                repo_full_name="bank-org/core-rules",
                passed=True,
                status="passed",
                changed_files=["rules.py"],
            )
        ),
    )

    results = await cp_module.run_compliance_pipeline_impl(
        RunCompliancePipelineInput(
            circular_id="circ-123",
            s3_object_key="circulars/team-1/rbi.txt",
            repositories=[
                TargetRepositorySpec("r1", 1, "bank-org/core-rules", "main", 99)
            ],
        ),
        backend=backend,
        git_ops=git_ops,
        pr_client=pr_client,
        interpreter=interp,
        policy_mapper=mapper,
        coding_runner=runner,
        verification_runner=verifier,
    )

    assert len(results) == 1
    assert uploaded_scopes == ["db_only", "code_and_db"]
    assert len(uploaded_specs) == 1
    assert "UPI_NEW_PAYEE_CAP_INR" in uploaded_specs[0]
    assert upload_mock.await_count == 3

