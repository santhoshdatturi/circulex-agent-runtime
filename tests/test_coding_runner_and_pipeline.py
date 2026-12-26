import asyncio
import json
import re
import tomllib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from temporalio.exceptions import ApplicationError

from runtime.agents.coding_runner import (
    CodingRunner,
    _resolve_goose_openai_endpoint,
    format_coding_agent_failure,
    render_feedback_task_markdown,
    render_global_task_markdown,
)
from runtime.config import settings
from runtime.infra.git_ops import GitOpsClient, run_git
from runtime.pipeline import compliance_pipeline as cp_module
from runtime.pipeline import feedback_pipeline as fb_module
from runtime.schemas.compliance import (
    ImplementationSpec,
    ObligationMapping,
    ParameterProposal,
    ParsedCircular,
    RegulatoryClause,
)
from runtime.schemas.reports import (
    BankComplianceReport,
    ChangePresentationSummary,
    CommandCheckResult,
    ObservedParameterChange,
    VerificationResult,
)
from runtime.schemas.temporal import (
    ApplyPrFeedbackInput,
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
    assert env["OPENAI_HOST"] == "https://gateway.circulex.test"
    assert env["OPENAI_BASE_PATH"] == "v1/chat/completions"
    assert env["OPENAI_API_KEY"] == "gw-secret"
    assert env["GOOSE_MODEL"] == "anthropic/claude-sonnet-4"
    assert env["GOOSE_MODE"] == "auto"
    assert env["GOOSE_DISABLE_KEYRING"] == "1"
    assert env["GOOSE_PATH_ROOT"] == "/tmp/circulex-goose"
    assert _resolve_goose_openai_endpoint("https://proxy.example.com") == (
        "https://proxy.example.com",
        "v1/chat/completions",
    )
    assert _resolve_goose_openai_endpoint(
        "https://proxy.example.com/v1/chat/completions"
    ) == ("https://proxy.example.com", "v1/chat/completions")

    parsed = ParsedCircular(
        circular_id="circ-123",
        title="Threshold Update",
        summary="Update threshold.",
        clauses=[
            RegulatoryClause(
                clause_id="3.1",
                title="Limit",
                summary="Report above 50,000.",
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
                mcp_source="core__get_rule",
                current_rule_summary="100,000",
                required_change="50,000",
            )
        ],
        impact_analysis="Requires updating cash reporting limit to 50,000.",
    )
    task_md = render_global_task_markdown(
        spec,
        parsed=parsed,
        detected_commands={
            "bank-org/core-rules": [["uv", "run", "pytest"]],
            "bank-org/reporting-svc": [],
        },
    )
    assert "bank-org/core-rules, bank-org/reporting-svc" in task_md
    assert "TXN_LIMIT" in task_md
    assert "Current: 100,000 -> Required: 50,000" in task_md
    assert "[core-rules] `uv run pytest`" in task_md
    assert "[reporting-svc] (none detected; repository checks skipped)" in task_md
    assert (
        "do NOT invent new test files/suites or add explanatory code comments"
        in task_md
    )
    assert ".circulex/commit_messages.json" in task_md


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
    presenter = MagicMock()
    presenter.run = AsyncMock(
        return_value=ChangePresentationSummary(
            overview="Lowered TXN_LIMIT from 100k to 50k.",
            parameter_changes=[
                ObservedParameterChange(
                    repository="bank-org/core-rules",
                    file_path="rules.py",
                    parameter_or_rule="TXN_LIMIT",
                    previous_value="100_000",
                    new_value="50_000",
                    clause_id="3.1",
                    explanation="Aligned threshold with Clause 3.1.",
                )
            ],
        )
    )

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
    )

    results = await cp_module.run_compliance_pipeline_impl(
        payload,
        backend=backend,
        git_ops=git_ops,
        pr_client=pr_client,
        interpreter=interp,
        policy_mapper=mapper,
        coding_runner=runner,
        change_presenter=presenter,
    )

    assert len(results) == 1
    assert results[0].repository_id == "r1"
    assert results[0].pr_number == 77
    assert (settings.state_dir / "01_parsed_circular.json").exists()
    assert (settings.state_dir / "02_implementation_spec.json").exists()
    upload_mock.assert_awaited_once()
    presenter.run.assert_awaited_once()

    pr_body = pr_client.ensure_pull_request.call_args.kwargs["body"]
    assert "### Changed Values & Parameters" in pr_body
    assert "TXN_LIMIT" in pr_body
    assert "100_000" in pr_body
    assert "50_000" in pr_body

    report = BankComplianceReport.model_validate_json(
        (settings.reports_dir / "compliance_report.json").read_text("utf-8")
    )
    assert report.obligation_mappings[0]["current_rule_summary"] == "100k"
    assert report.obligation_mappings[0]["required_change"] == "50k"
    assert report.parameter_changes[0].new_value == "50_000"
    assert "Lowered TXN_LIMIT" in report.change_overview


def test_box_profile_and_dogwood_policy_follow_strands_box_constraints() -> None:
    policies_dir = Path(__file__).resolve().parents[1] / "policies"
    profile_data = tomllib.loads((policies_dir / "profile.toml").read_text("utf-8"))

    assert profile_data["policies"] == ["dogwood.cedar"]
    deny_entries = profile_data["filesystem"]["deny"]
    assert deny_entries
    assert all(
        isinstance(entry, dict) and entry.get("optional") is True
        for entry in deny_entries
    )

    agent_fs = profile_data["agent"]["filesystem"]
    assert all(entry.get("optional") is True for entry in agent_fs["read"])
    assert all(entry.get("optional") is True for entry in agent_fs["write"])
    assert all(entry.get("optional") is True for entry in agent_fs["exec"])
    write_paths = {entry["path"] for entry in agent_fs["write"]}
    assert not any(".local/bin" in p or p.endswith("/.local") for p in write_paths)

    agent_env = profile_data["agent"]["env"]
    assert "HOME" not in agent_env
    for var in (
        "PATH",
        "GOOSE_PROVIDER",
        "GOOSE_MODEL",
        "GOOSE_MODE",
        "GOOSE_DISABLE_KEYRING",
        "GOOSE_PATH_ROOT",
        "OPENAI_BASE_URL",
        "OPENAI_HOST",
        "OPENAI_BASE_PATH",
        "OPENAI_API_KEY",
        "GOOGLE_API_KEY",
    ):
        assert agent_env[var] == {"from": f"env:{var}"}

    # Every Dogwood rule that inspects `context.input.*` must constrain `action`
    # to one action or actions sharing a single family prefix before `:`.
    policy_text = (policies_dir / "dogwood.cedar").read_text("utf-8")
    rules = [
        chunk.strip()
        for chunk in re.split(r"(?=@id\()", policy_text)
        if chunk.strip().startswith("@id(")
    ]
    assert len(rules) >= 8
    for rule in rules:
        if "context.input." not in rule:
            continue
        header = rule.split("when", maxsplit=1)[0]
        actions = re.findall(r'Box::Action::"([^"]+)"', header)
        assert actions, (
            f"Rule reads context.input.* without constraining action: {rule}"
        )
        families = {act.split(":", maxsplit=1)[0] for act in actions}
        assert len(families) == 1, (
            f"Rule mixes action families {families} while reading context.input.*: {rule}"
        )


async def test_coding_runner_builds_box_run_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_settings(monkeypatch, tmp_path)
    captured: dict[str, object] = {}

    class _FakeProc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"ok", b""

    async def _fake_exec(*cmd: str, **kwargs: object) -> _FakeProc:
        captured["cmd"] = list(cmd)
        captured["cwd"] = kwargs.get("cwd")
        return _FakeProc()

    monkeypatch.setattr("asyncio.create_subprocess_exec", _fake_exec)
    runner = CodingRunner()
    result = await runner.run("# Task")

    assert result.passed is True
    cmd = captured["cmd"]
    assert isinstance(cmd, list)
    assert cmd[:7] == [
        "box",
        "run",
        "--no-banner",
        str(runner._resolve_profile_path()),
        "--",
        "run",
        "--name",
    ]
    assert cmd[7].startswith("circulex-")
    assert cmd[8:] == [
        "--with-builtin",
        "developer",
        "-i",
        ".circulex/task.md",
    ]
    assert captured["cwd"] == str(settings.workspace_dir)


def test_format_coding_agent_failure_strips_box_notes_and_preserves_tail() -> None:
    noisy_notes = "\n".join(
        [
            "box: skipped tool rg (@box/rg): rg is not on PATH",
            "box: running profile circulex-goose with box ID b-123",
            "strands-box: note[B0201]: [tool.node] runs /home/ubuntu/.local/bin/mise:",
            "  read        /opt/circulex/workspace  (read-write)",
            "  write       /opt/circulex/workspace  (read-write)",
            "strands-box: note[B0201]: [tool.npm] runs /home/ubuntu/.local/bin/mise:",
            *[
                "  read        /home/ubuntu/.strands/box/storage/item"
                for _ in range(120)
            ],
            "Error: real goose failure at the end",
        ]
    )
    msg = format_coding_agent_failure(
        CommandCheckResult(command=["box"], exit_code=1, stderr=noisy_notes)
    )
    assert "strands-box: note[" not in msg
    assert "real goose failure at the end" in msg
    assert len(msg) < 2000


def test_coding_runner_configures_google_provider_for_gemini_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_settings(monkeypatch, tmp_path)
    monkeypatch.setattr(
        settings, "AI_GATEWAY_URL", "https://generativelanguage.googleapis.com"
    )
    env = CodingRunner()._build_sandbox_env()
    assert env["GOOSE_PROVIDER"] == "google"
    assert env["GOOGLE_API_KEY"] == "gw-secret"


async def test_compliance_pipeline_handles_scriptless_repo_and_presenter_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_settings(monkeypatch, tmp_path)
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
        circular_id="circ-123",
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
        circular_id="circ-123",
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

    async def _fake_goose_run(_task_md: str) -> CommandCheckResult:
        (repo_dir / "config.js").write_text(
            "export const RETENTION_DAYS = 90;\n", encoding="utf-8"
        )
        settings.global_commit_messages_file.parent.mkdir(parents=True, exist_ok=True)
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

    runner = MagicMock()
    runner.run = AsyncMock(side_effect=_fake_goose_run)

    failing_presenter = MagicMock()
    failing_presenter.run = AsyncMock(side_effect=RuntimeError("gateway down"))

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
        change_presenter=failing_presenter,
    )

    assert len(results) == 1
    assert results[0].pr_number == 12
    assert runner.run.await_count == 1
    pr_body = pr_client.ensure_pull_request.call_args.kwargs["body"]
    assert "**SKIPPED**" in pr_body
    assert "RETENTION_DAYS" in pr_body
    assert "`180`" in pr_body
    assert "`90`" in pr_body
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
        circular_id="circ-123",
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
        circular_id="circ-123",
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
        impact_analysis="Requires Maker-Checker DB threshold update only.",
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
    assert report.change_scope == "maker_checker_db"
    assert report.parameter_proposals[0]["parameter_key"] == "UPI_NEW_PAYEE_CAP_INR"
    assert report.parameter_proposals[0]["proposed_value"] == "25000"
    assert report.obligation_mappings[1]["parameter_proposal"] is None


async def test_feedback_pipeline_retries_verification_and_reports_detailed_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_settings(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "MAX_CODING_ATTEMPTS", 2)
    monkeypatch.setattr(fb_module, "prepare_repo_toolchain", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        fb_module,
        "detect_default_check_commands",
        lambda _dir: [["uv", "run", "pytest"]],
    )

    repo_dir = tmp_path / "workspace" / "core-rules"
    repo_dir.mkdir(parents=True)

    backend = MagicMock()
    backend.get_token_for_repository = AsyncMock(return_value="ghs_tok")
    git_ops = MagicMock()
    git_ops.clone_or_checkout = AsyncMock(return_value=repo_dir)
    git_ops.commit_and_push = AsyncMock(return_value=True)
    pr_client = MagicMock()
    pr_client.post_pr_comment = AsyncMock()

    prompts: list[str] = []

    async def _fake_run(task_md: str) -> CommandCheckResult:
        prompts.append(task_md)
        return CommandCheckResult(command=["box"], exit_code=0)

    runner = MagicMock()
    runner.run = AsyncMock(side_effect=_fake_run)

    # 1. Fails verification on attempt 1, passes on attempt 2 -> self-heals & pushes
    verify_results = [
        VerificationResult(
            repo_full_name="santhoshdatturi/core-rules",
            passed=False,
            status="failed",
            checks=[
                CommandCheckResult(
                    command=["uv", "run", "pytest"],
                    exit_code=1,
                    stderr="AssertionError: expected 200",
                )
            ],
            changed_files=["tests/test_rules.py"],
        ),
        VerificationResult(
            repo_full_name="santhoshdatturi/core-rules",
            passed=True,
            status="passed",
            checks=[CommandCheckResult(command=["uv", "run", "pytest"], exit_code=0)],
            changed_files=["tests/test_rules.py"],
        ),
    ]
    monkeypatch.setattr(
        fb_module,
        "verify_repository",
        AsyncMock(side_effect=verify_results),
    )

    payload = ApplyPrFeedbackInput(
        circular_id="circ-123",
        team_id="team-1",
        repository_full_name="santhoshdatturi/core-rules",
        pr_number=1,
        feedback="Make the tests more robust",
    )
    await fb_module.apply_pr_feedback_impl(
        payload,
        backend=backend,
        git_ops=git_ops,
        pr_client=pr_client,
        coding_runner=runner,
    )

    assert len(prompts) == 2
    assert "`uv run pytest`" in prompts[0]
    assert ".circulex/commit_messages.json" in prompts[0]
    assert "AssertionError: expected 200" in prompts[1]
    git_ops.commit_and_push.assert_awaited_once()
    feedback_commit_msg = git_ops.commit_and_push.call_args.kwargs["message"]
    assert feedback_commit_msg.startswith(
        "fix(compliance): address PR #1 review feedback\n\n"
    )
    assert "Make the tests more robust" in feedback_commit_msg
    pr_client.post_pr_comment.assert_awaited_once()

    scriptless_prompt = render_feedback_task_markdown(payload, detected_commands=[])
    assert "(none detected; repository checks skipped)" in scriptless_prompt
    assert "ensure all verification commands pass" not in scriptless_prompt

    # 2. All attempts fail -> raises non-retryable ApplicationError with failing command output
    monkeypatch.setattr(
        fb_module,
        "verify_repository",
        AsyncMock(
            return_value=VerificationResult(
                repo_full_name="santhoshdatturi/core-rules",
                passed=False,
                status="failed",
                checks=[
                    CommandCheckResult(
                        command=["uv", "run", "pytest"],
                        exit_code=1,
                        stderr="FAILED tests/test_rules.py::test_cap",
                    )
                ],
                changed_files=["tests/test_rules.py"],
            )
        ),
    )
    with pytest.raises(
        ApplicationError, match=r"FAILED tests/test_rules\.py::test_cap"
    ) as exc_info:
        await fb_module.apply_pr_feedback_impl(
            payload,
            backend=backend,
            git_ops=git_ops,
            pr_client=pr_client,
            coding_runner=runner,
        )
    assert exc_info.value.non_retryable is True


async def test_coding_runner_kills_subprocess_when_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_settings(monkeypatch, tmp_path)
    started = asyncio.Event()

    class _HangingProc:
        returncode: int | None = None
        killed = False
        waited = False

        async def communicate(self) -> tuple[bytes, bytes]:
            started.set()
            await asyncio.sleep(60)
            return b"", b""

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9

        async def wait(self) -> int:
            self.waited = True
            return -9

    proc = _HangingProc()

    async def _fake_exec(*_cmd: str, **_kwargs: object) -> _HangingProc:
        return proc

    monkeypatch.setattr("asyncio.create_subprocess_exec", _fake_exec)
    task = asyncio.create_task(CodingRunner().run("# Task"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert proc.killed is True
    assert proc.waited is True
