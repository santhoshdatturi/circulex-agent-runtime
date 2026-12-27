import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from temporalio.exceptions import ApplicationError

from runtime.agents.coding_runner import render_feedback_task_markdown
from runtime.config import settings
from runtime.pipeline import feedback_pipeline as fb_module
from runtime.schemas.reports import CommandCheckResult, VerificationResult
from runtime.schemas.temporal import ApplyPrFeedbackInput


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
    repo_summary: str,
    issues: list[str] | None = None,
    tampered_or_missing_tests: bool = False,
    feedback: str = "",
) -> None:
    settings.global_verification_verdict_file.parent.mkdir(parents=True, exist_ok=True)
    settings.global_verification_verdict_file.write_text(
        json.dumps(
            {
                "passed": passed,
                "summary": summary,
                "repos": [
                    {
                        "repo_full_name": "santhoshdatturi/core-rules",
                        "passed": passed,
                        "summary": repo_summary,
                        "issues": issues or [],
                        "tampered_or_missing_tests": tampered_or_missing_tests,
                    }
                ],
                "feedback_for_coding_agent": feedback,
            }
        ),
        encoding="utf-8",
    )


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

    async def _fake_feedback_verifier(_task_md: str) -> CommandCheckResult:
        _write_verdict(
            passed=True,
            summary="Verified PR feedback tests.",
            repo_summary="Robust tests added without tampering.",
        )
        comment_path = settings.pr_comment_markdown_file("santhoshdatturi/core-rules")
        comment_path.parent.mkdir(parents=True, exist_ok=True)
        comment_path.write_text(
            "### Changes Applied\nAdded boundary assertions in `tests/test_rules.py`.\n\n"
            "### Verification\n- `uv run pytest`: PASS",
            encoding="utf-8",
        )
        return CommandCheckResult(command=["box"], exit_code=0)

    verifier = MagicMock()
    verifier.run = AsyncMock(side_effect=_fake_feedback_verifier)

    payload = ApplyPrFeedbackInput(
        circular_id="circ-123",
        team_id="team-1",
        repository_full_name="santhoshdatturi/core-rules",
        pr_number=1,
        feedback="Make the tests more robust",
        branch_name="circulex/threshold-update-circ123",
    )
    await fb_module.apply_pr_feedback_impl(
        payload,
        backend=backend,
        git_ops=git_ops,
        pr_client=pr_client,
        coding_runner=runner,
        verification_runner=verifier,
    )

    assert len(prompts) == 2
    assert "`uv run pytest`" in prompts[0]
    assert ".circulex/commit_messages.json" not in prompts[0]
    assert "circ-123" not in prompts[0]
    assert "AssertionError: expected 200" in prompts[1]
    assert (
        git_ops.clone_or_checkout.call_args.kwargs["branch_name"]
        == "circulex/threshold-update-circ123"
    )
    git_ops.commit_and_push.assert_awaited_once()
    feedback_commit_msg = git_ops.commit_and_push.call_args.kwargs["message"]
    assert feedback_commit_msg.startswith(
        "fix(compliance): address PR #1 review feedback\n\n"
    )
    assert "Make the tests more robust" in feedback_commit_msg
    assert "circ-123" not in feedback_commit_msg
    pr_client.post_pr_comment.assert_awaited_once()
    posted_comment = pr_client.post_pr_comment.call_args.kwargs["body"]
    assert "Added boundary assertions in `tests/test_rules.py`" in posted_comment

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
            verification_runner=verifier,
        )
    assert exc_info.value.non_retryable is True


async def test_feedback_pipeline_retries_on_verifier_test_tampering_rejection(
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

    monkeypatch.setattr(
        fb_module,
        "verify_repository",
        AsyncMock(
            return_value=VerificationResult(
                repo_full_name="santhoshdatturi/core-rules",
                passed=True,
                status="passed",
                checks=[
                    CommandCheckResult(command=["uv", "run", "pytest"], exit_code=0)
                ],
                changed_files=["tests/test_rules.py"],
            )
        ),
    )

    verifier_calls = 0

    async def _fake_verifier_run(_task_md: str) -> CommandCheckResult:
        nonlocal verifier_calls
        verifier_calls += 1
        if verifier_calls == 1:
            _write_verdict(
                passed=False,
                summary="Coding agent deleted failing test.",
                repo_summary="Deleted test_limit assertion.",
                issues=["Restore test_limit assertion"],
                tampered_or_missing_tests=True,
                feedback="Do not delete test_limit; fix the implementation.",
            )
        else:
            _write_verdict(
                passed=True,
                summary="All tests restored and passing.",
                repo_summary="Verified fix and tests.",
            )
        return CommandCheckResult(command=["box"], exit_code=0)

    verifier = MagicMock()
    verifier.run = AsyncMock(side_effect=_fake_verifier_run)

    payload = ApplyPrFeedbackInput(
        circular_id="circ-123",
        team_id="team-1",
        repository_full_name="santhoshdatturi/core-rules",
        pr_number=1,
        feedback="Fix threshold edge case",
        branch_name="circulex/threshold-update-circ123",
    )
    await fb_module.apply_pr_feedback_impl(
        payload,
        backend=backend,
        git_ops=git_ops,
        pr_client=pr_client,
        coding_runner=runner,
        verification_runner=verifier,
    )

    assert len(prompts) == 2
    assert "TEST INTEGRITY VIOLATION" in prompts[1]
    assert "Do not delete test_limit" in prompts[1]
    pr_client.post_pr_comment.assert_awaited_once()
    fallback_comment = pr_client.post_pr_comment.call_args.kwargs["body"]
    assert "### Changes Applied" in fallback_comment
    assert "### Verification" in fallback_comment

    with pytest.raises(ApplicationError, match="branch_name") as missing_branch_exc:
        await fb_module.apply_pr_feedback_impl(
            ApplyPrFeedbackInput(
                circular_id="circ-123",
                team_id="team-1",
                repository_full_name="santhoshdatturi/core-rules",
                pr_number=1,
                feedback="Fix threshold edge case",
            ),
            backend=backend,
            git_ops=git_ops,
            pr_client=pr_client,
            coding_runner=runner,
            verification_runner=verifier,
        )
    assert missing_branch_exc.value.non_retryable is True
