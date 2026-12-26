from pathlib import Path

from temporalio.exceptions import ApplicationError

from runtime.agents.coding_runner import (
    CodingRunner,
    format_coding_agent_failure,
    render_feedback_task_markdown,
)
from runtime.config import settings
from runtime.infra.backend_client import BackendSandboxClient, get_backend_client
from runtime.infra.git_ops import GitOpsClient
from runtime.infra.github_pr import GitHubPrClient
from runtime.infra.usage_tracker import track_pipeline_usage
from runtime.pipeline.check_detector import detect_default_check_commands
from runtime.pipeline.commit_message import (
    clear_commit_messages_file,
    load_commit_messages,
    resolve_feedback_commit_message,
)
from runtime.pipeline.toolchain import prepare_repo_toolchain
from runtime.pipeline.verifier import (
    format_verification_failures,
    truncate_tail,
    verify_repository,
)
from runtime.schemas.reports import VerificationResult
from runtime.schemas.temporal import ApplyPrFeedbackInput
from runtime.worker.heartbeat import HeartbeatTracker, set_stage

_MAX_ERROR_DETAIL_CHARS = 1_800


async def _run_feedback_verification(
    payload: ApplyPrFeedbackInput,
    *,
    repo_dir: Path,
    detected_commands: list[list[str]],
    runner: CodingRunner,
    git: GitOpsClient,
    tracker: HeartbeatTracker | None,
) -> VerificationResult:
    previous_failures = ""
    for attempt in range(1, settings.MAX_CODING_ATTEMPTS + 1):
        set_stage(
            tracker,
            "applying_pr_feedback",
            f"{payload.repository_full_name} (attempt={attempt})",
        )
        clear_commit_messages_file()
        task_md = render_feedback_task_markdown(
            payload,
            detected_commands=detected_commands,
            previous_failures=previous_failures,
        )
        coding_res = await runner.run(task_md)
        if not coding_res.passed:
            raise RuntimeError(format_coding_agent_failure(coding_res))

        set_stage(
            tracker,
            "verifying_feedback",
            f"{payload.repository_full_name} (attempt={attempt})",
        )
        verification = await verify_repository(
            repo_dir,
            repo_full_name=payload.repository_full_name,
            git_ops=git,
            commands=detected_commands,
        )
        if verification.passed:
            return verification
        previous_failures = format_verification_failures(verification)

    detail = truncate_tail(
        previous_failures or "Repository verification checks failed.",
        _MAX_ERROR_DETAIL_CHARS,
    )
    raise ApplicationError(
        f"Verification failed after applying PR feedback on "
        f"{payload.repository_full_name}:\n{detail}",
        non_retryable=True,
    )


async def apply_pr_feedback_impl(
    payload: ApplyPrFeedbackInput,
    *,
    tracker: HeartbeatTracker | None = None,
    backend: BackendSandboxClient | None = None,
    git_ops: GitOpsClient | None = None,
    pr_client: GitHubPrClient | None = None,
    coding_runner: CodingRunner | None = None,
) -> None:
    """Apply PR review feedback using persisted workspace & repository-driven checks."""
    backend_client = backend or get_backend_client()
    git = git_ops or GitOpsClient(workspace_dir=settings.workspace_dir)
    github = pr_client or GitHubPrClient()
    runner = coding_runner or CodingRunner()
    async with track_pipeline_usage(
        circular_id=payload.circular_id,
        pipeline_phase="pr_feedback",
        backend_client=backend_client,
    ):
        branch_name = f"circulex/{payload.circular_id}"
        set_stage(
            tracker,
            "refreshing_tokens",
            f"{payload.repository_full_name}#{payload.pr_number}",
        )
        token = await backend_client.get_token_for_repository(
            payload.repository_full_name
        )

        repo_dir = await git.clone_or_checkout(
            full_name=payload.repository_full_name,
            default_branch=branch_name,
            branch_name=branch_name,
            token=token,
        )

        await prepare_repo_toolchain(repo_dir)
        detected_commands = detect_default_check_commands(repo_dir)
        verification = await _run_feedback_verification(
            payload,
            repo_dir=repo_dir,
            detected_commands=detected_commands,
            runner=runner,
            git=git,
            tracker=tracker,
        )

        if verification.changed_files:
            token = await backend_client.get_token_for_repository(
                payload.repository_full_name
            )
            commit_messages = load_commit_messages()
            commit_msg = resolve_feedback_commit_message(
                messages=commit_messages,
                payload=payload,
                verification=verification,
            )
            await git.commit_and_push(
                repo_dir,
                branch_name=branch_name,
                message=commit_msg.format(),
                token=token,
            )
            if verification.status == "skipped" and not verification.checks:
                checks_summary = f"- SKIPPED: {verification.skipped_reason or 'No automated checks defined.'}"
            else:
                checks_summary = "\n".join(
                    f"- `{' '.join(c.command)}`: PASS ({c.duration_seconds}s)"
                    for c in verification.checks
                )
            await github.post_pr_comment(
                full_name=payload.repository_full_name,
                pr_number=payload.pr_number,
                body=f"Applied review feedback and re-ran verification:\n\n{checks_summary}",
                token=token,
            )
