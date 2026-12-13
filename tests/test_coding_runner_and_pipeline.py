import re
import tomllib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from runtime.agents.coding_runner import (
    CodingRunner,
    _resolve_goose_openai_endpoint,
    format_coding_agent_failure,
    render_global_task_markdown,
)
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
    assert captured["cmd"] == [
        "box",
        "run",
        "--no-banner",
        str(runner._resolve_profile_path()),
        "--",
        "run",
        "--no-session",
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
