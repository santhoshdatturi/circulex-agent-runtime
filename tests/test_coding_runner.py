import asyncio
import re
import tomllib
from pathlib import Path

import pytest

from runtime.agents.box_runner import format_goose_agent_failure
from runtime.agents.coding_runner import (
    CodingRunner,
    _resolve_goose_openai_endpoint,
    format_coding_agent_failure,
    render_global_task_markdown,
)
from runtime.config import settings
from runtime.schemas.compliance import (
    ImplementationSpec,
    ObligationMapping,
    ParsedCircular,
    RegulatoryClause,
)
from runtime.schemas.reports import CommandCheckResult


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


def _extract_cedar_rules(policy_text: str) -> dict[str, str]:
    rules: dict[str, str] = {}
    for chunk in re.split(r"(?=@id\()", policy_text):
        stripped = chunk.strip()
        if not stripped.startswith("@id("):
            continue
        match = re.match(r'@id\("([^"]+)"\)', stripped)
        assert match is not None
        rules[match.group(1)] = stripped
    return rules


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
    assert ".circulex/commit_messages.json" not in task_md


def test_box_profile_and_dogwood_policy_follow_strands_box_constraints() -> None:
    policies_dir = Path(__file__).resolve().parents[1] / "policies"
    rules_by_policy: dict[str, dict[str, str]] = {}

    for profile_name, expected_policy, expected_access in (
        ("profile.toml", "dogwood.cedar", "write"),
        ("verifier_profile.toml", "verifier_dogwood.cedar", "read"),
    ):
        profile_data = tomllib.loads((policies_dir / profile_name).read_text("utf-8"))

        assert profile_data["policies"] == [expected_policy]
        assert profile_data["project"]["access"] == expected_access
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

        rules = _extract_cedar_rules(
            (policies_dir / expected_policy).read_text("utf-8")
        )
        rules_by_policy[expected_policy] = rules
        assert len(rules) >= 8
        for rule in rules.values():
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

    coding_rules = rules_by_policy["dogwood.cedar"]
    verifier_rules = rules_by_policy["verifier_dogwood.cedar"]
    for shared_rule_id in (
        "shell_commands",
        "dev_null",
        "workspace_read",
        "deny_repo_git_write",
        "deny_outer_secrets",
        "https_egress_connect",
        "https_egress_http",
        "deny_imds_local_github_aws_connect",
        "deny_imds_local_github_aws_http",
    ):
        assert coding_rules[shared_rule_id] == verifier_rules[shared_rule_id]

    assert "/opt/circulex/workspace/*/.git/*" in coding_rules["deny_repo_git_write"]
    assert (
        "/opt/circulex/workspace/.circulex/*"
        in verifier_rules["workspace_circulex_write"]
    )
    assert (
        '"/opt/circulex/workspace/*"' not in verifier_rules["workspace_circulex_write"]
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

    verifier_msg = format_goose_agent_failure(
        CommandCheckResult(command=["box"], exit_code=2, stderr="bad"),
        agent_label="Verification agent",
    )
    assert verifier_msg == "Verification agent exited with code 2: bad"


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
