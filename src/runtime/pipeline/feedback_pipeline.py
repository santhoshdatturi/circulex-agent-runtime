from pathlib import Path

import httpx

from runtime.agents.box_runner import run_goose_step
from runtime.agents.coding_runner import (
    CodingRunner,
    render_feedback_task_markdown,
)
from runtime.agents.verification_runner import (
    VerificationRunner,
    format_feedback_verifier_rejection,
    load_repo_pr_comment_markdown,
    render_verify_feedback_task_markdown,
    run_verification_audit,
)
from runtime.config import settings
from runtime.infra.backend_client import BackendSandboxClient, get_backend_client
from runtime.infra.git_ops import GitCommandError, GitOpsClient
from runtime.infra.github_pr import GitHubPrClient
from runtime.infra.usage_tracker import track_pipeline_usage
from runtime.pipeline.check_detector import detect_default_check_commands
from runtime.pipeline.commit_message import (
    load_commit_messages,
    resolve_feedback_commit_message,
)
from runtime.pipeline.errors import (
    build_pipeline_error,
    build_repo_failure,
    raise_pipeline_error,
    repo_pipeline_step,
)
from runtime.pipeline.toolchain import prepare_repo_toolchain
from runtime.pipeline.verifier import (
    format_verification_failures,
    truncate_tail,
    verify_repository,
)
from runtime.prompts.formatting import format_deterministic_checks_markdown
from runtime.schemas.reports import CommitMessage, VerificationResult
from runtime.schemas.temporal import ApplyPrFeedbackInput
from runtime.worker.heartbeat import HeartbeatTracker, set_stage

_MAX_ERROR_DETAIL_CHARS = 1_800


def _format_fallback_pr_comment(
    *,
    commit_msg: CommitMessage,
    verification: VerificationResult,
) -> str:
    checks_summary = format_deterministic_checks_markdown(
        verification, include_exit_details=False
    )
    files_summary = "\n".join(f"- `{path}`" for path in verification.changed_files)
    change_summary = commit_msg.body.strip() or commit_msg.subject.strip()
    return (
        f"### Changes Applied\n{change_summary}\n\n"
        f"**Modified files:**\n{files_summary or '- (none)'}\n\n"
        f"### Verification\n{checks_summary or '- (none)'}"
    )


async def _run_feedback_verification(
    payload: ApplyPrFeedbackInput,
    *,
    repo_dir: Path,
    detected_commands: list[list[str]],
    runner: CodingRunner,
    verifier: VerificationRunner,
    git: GitOpsClient,
    tracker: HeartbeatTracker | None,
) -> tuple[VerificationResult, str | None]:
    previous_failures = ""
    for attempt in range(1, settings.MAX_CODING_ATTEMPTS + 1):
        set_stage(
            tracker,
            "applying_pr_feedback",
            f"{payload.repository_full_name} (attempt={attempt})",
        )
        task_md = render_feedback_task_markdown(
            payload,
            detected_commands=detected_commands,
            previous_failures=previous_failures,
        )
        async with repo_pipeline_step(
            "pr_feedback_failed",
            (
                f"Automated code generation failed while applying PR feedback on "
                f"{payload.repository_full_name}."
            ),
            full_name=payload.repository_full_name,
            internal_prefix=f"Coding agent failed during PR feedback ({attempt})",
        ):
            await run_goose_step(runner, task_md, agent_label="Coding agent")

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
        if not verification.passed:
            previous_failures = format_verification_failures(verification)
            continue

        if not verification.changed_files:
            return verification, None

        set_stage(
            tracker,
            "verifying_feedback_code",
            f"{payload.repository_full_name} (attempt={attempt})",
        )
        async with repo_pipeline_step(
            "pr_feedback_failed",
            (
                f"Automated verification audit failed while checking PR feedback on "
                f"{payload.repository_full_name}."
            ),
            full_name=payload.repository_full_name,
            internal_prefix=f"Verification audit failed during PR feedback ({attempt})",
        ):
            verdict = await run_verification_audit(
                verifier,
                render_verify_feedback_task_markdown(
                    payload,
                    verification=verification,
                ),
            )
        if verdict.passed:
            comment_md = load_repo_pr_comment_markdown(payload.repository_full_name)
            return verification, comment_md

        previous_failures = format_feedback_verifier_rejection(verdict)

    detail = truncate_tail(
        previous_failures or "Repository verification checks failed.",
        _MAX_ERROR_DETAIL_CHARS,
    )
    safe_msg = (
        f"Could not apply PR review feedback on {payload.repository_full_name}: "
        "automated verification checks failed."
    )
    raise build_pipeline_error(
        "pr_feedback_failed",
        safe_msg,
        internal_message=(
            f"Verification failed after applying PR feedback on "
            f"{payload.repository_full_name}:\n{detail}"
        ),
        non_retryable=True,
        failed_repos=[
            build_repo_failure(
                repository_id="",
                full_name=payload.repository_full_name,
                error_code="pr_feedback_failed",
                error_message=safe_msg,
            )
        ],
    )


async def apply_pr_feedback_impl(
    payload: ApplyPrFeedbackInput,
    *,
    tracker: HeartbeatTracker | None = None,
    backend: BackendSandboxClient | None = None,
    git_ops: GitOpsClient | None = None,
    pr_client: GitHubPrClient | None = None,
    coding_runner: CodingRunner | None = None,
    verification_runner: VerificationRunner | None = None,
) -> None:
    """Apply PR review feedback using persisted workspace & repository-driven checks."""
    backend_client = backend or get_backend_client()
    git = git_ops or GitOpsClient(workspace_dir=settings.workspace_dir)
    github = pr_client or GitHubPrClient()
    runner = coding_runner or CodingRunner()
    verifier = verification_runner or VerificationRunner()
    async with track_pipeline_usage(
        circular_id=payload.circular_id,
        pipeline_phase="pr_feedback",
        backend_client=backend_client,
    ):
        branch_name = payload.branch_name.strip()
        if not branch_name:
            safe_msg = (
                f"Could not apply PR review feedback on {payload.repository_full_name}: "
                "pull request branch metadata is unavailable."
            )
            raise_pipeline_error(
                "pr_feedback_failed",
                safe_msg,
                internal_message="Missing `branch_name` in ApplyPrFeedbackInput.",
                non_retryable=True,
                failed_repos=[
                    build_repo_failure(
                        repository_id="",
                        full_name=payload.repository_full_name,
                        error_code="pr_feedback_failed",
                        error_message=safe_msg,
                    )
                ],
            )
        set_stage(
            tracker,
            "refreshing_tokens",
            f"{payload.repository_full_name}#{payload.pr_number}",
        )
        async with repo_pipeline_step(
            "repo_token_unavailable",
            f"GitHub access token unavailable for {payload.repository_full_name}.",
            full_name=payload.repository_full_name,
            catch=(LookupError, httpx.HTTPError),
        ):
            token = await backend_client.get_token_for_repository(
                payload.repository_full_name
            )

        async with repo_pipeline_step(
            "repo_clone_failed",
            f"Could not clone or prepare repository {payload.repository_full_name}.",
            full_name=payload.repository_full_name,
            catch=(GitCommandError, OSError, RuntimeError),
        ):
            repo_dir = await git.clone_or_checkout(
                full_name=payload.repository_full_name,
                default_branch=branch_name,
                branch_name=branch_name,
                token=token,
            )
            await prepare_repo_toolchain(repo_dir)

        detected_commands = detect_default_check_commands(repo_dir)
        verification, pr_comment_md = await _run_feedback_verification(
            payload,
            repo_dir=repo_dir,
            detected_commands=detected_commands,
            runner=runner,
            verifier=verifier,
            git=git,
            tracker=tracker,
        )

        if verification.changed_files:
            async with repo_pipeline_step(
                "repo_token_unavailable",
                f"GitHub access token unavailable for {payload.repository_full_name}.",
                full_name=payload.repository_full_name,
                catch=(LookupError, httpx.HTTPError),
            ):
                token = await backend_client.get_token_for_repository(
                    payload.repository_full_name
                )

            commit_messages = load_commit_messages()
            commit_msg = resolve_feedback_commit_message(
                messages=commit_messages,
                payload=payload,
                verification=verification,
            )
            async with repo_pipeline_step(
                "git_push_failed",
                f"Failed to push PR feedback changes to {payload.repository_full_name}.",
                full_name=payload.repository_full_name,
                catch=(GitCommandError, OSError, RuntimeError),
            ):
                await git.commit_and_push(
                    repo_dir,
                    branch_name=branch_name,
                    message=commit_msg.format(),
                    token=token,
                )
            comment_body = pr_comment_md or _format_fallback_pr_comment(
                commit_msg=commit_msg,
                verification=verification,
            )
            async with repo_pipeline_step(
                "pr_feedback_failed",
                f"Changes pushed, but failed to post status comment on PR #{payload.pr_number}.",
                full_name=payload.repository_full_name,
            ):
                await github.post_pr_comment(
                    full_name=payload.repository_full_name,
                    pr_number=payload.pr_number,
                    body=comment_body,
                    token=token,
                )
