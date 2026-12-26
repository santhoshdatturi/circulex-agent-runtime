from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from runtime.agents.verification_runner import (
    VerificationRunner,
    format_verifier_rejection,
    load_verification_verdict,
    run_verification_audit,
)
from runtime.config import settings
from runtime.schemas.reports import (
    CommandCheckResult,
    RepoVerificationVerdict,
    VerificationVerdictReport,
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


async def test_verification_runner_builds_box_cmd_and_fails_closed(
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
        captured["env"] = kwargs.get("env")
        return _FakeProc()

    monkeypatch.setattr("asyncio.create_subprocess_exec", _fake_exec)
    runner = VerificationRunner()
    result = await runner.run("# Verify")

    assert result.passed is True
    cmd = captured["cmd"]
    assert isinstance(cmd, list)
    assert str(runner._resolve_profile_path()) in cmd
    assert cmd[-1] == ".circulex/verify_task.md"
    env = captured["env"]
    assert isinstance(env, dict)
    assert env["GOOSE_MODEL"] == "anthropic/claude-sonnet-4"

    missing_verdict = load_verification_verdict()
    assert missing_verdict.passed is False

    settings.global_verification_verdict_file.parent.mkdir(parents=True, exist_ok=True)
    settings.global_verification_verdict_file.write_text("{bad json", encoding="utf-8")
    bad_verdict = load_verification_verdict()
    assert bad_verdict.passed is False


def test_format_verifier_rejection_normalizes_repo_names_and_marks_test_tampering() -> (
    None
):
    verdict = VerificationVerdictReport(
        passed=False,
        summary="Audit rejected.",
        repos=[
            RepoVerificationVerdict(
                repo_full_name="core-rules",
                passed=False,
                summary="Deleted test_limit.",
                issues=["Restore assertion"],
                tampered_or_missing_tests=True,
            ),
            RepoVerificationVerdict(
                repo_full_name="bank-org/reporting-svc",
                passed=True,
                summary="Looks good.",
            ),
        ],
        feedback_for_coding_agent="Keep all tests intact.",
    )
    failures = format_verifier_rejection(
        verdict, ["bank-org/core-rules", "bank-org/reporting-svc"]
    )
    assert set(failures) == {"bank-org/core-rules"}
    assert "[TEST INTEGRITY VIOLATION]" in failures["bank-org/core-rules"]
    assert "Restore assertion" in failures["bank-org/core-rules"]
    assert "Keep all tests intact." in failures["bank-org/core-rules"]


async def test_run_verification_audit_labels_verifier_failures_clearly() -> None:
    verifier = MagicMock()
    verifier.run = AsyncMock(
        return_value=CommandCheckResult(
            command=["box"], exit_code=1, stderr="sandbox crash"
        )
    )
    with pytest.raises(
        RuntimeError, match=r"Verification agent exited with code 1: sandbox crash"
    ):
        await run_verification_audit(verifier, "# Verify")
