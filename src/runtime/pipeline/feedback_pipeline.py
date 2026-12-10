from runtime.agents.coding_runner import CodingRunner, render_feedback_task_markdown
from runtime.config import settings
from runtime.infra.backend_client import BackendSandboxClient, get_backend_client
from runtime.infra.git_ops import GitOpsClient
from runtime.infra.github_pr import GitHubPrClient
from runtime.pipeline.checkpoints import CheckpointStore
from runtime.pipeline.verifier import verify_repository
from runtime.schemas.compliance import ImplementationSpec
from runtime.schemas.temporal import ApplyPrFeedbackInput
from runtime.worker.heartbeat import HeartbeatTracker


def _set_stage(tracker: HeartbeatTracker | None, stage: str, detail: str = "") -> None:
    if tracker is not None:
        tracker.set_stage(stage, detail)


async def apply_pr_feedback_impl(
    payload: ApplyPrFeedbackInput,
    *,
    tracker: HeartbeatTracker | None = None,
    backend: BackendSandboxClient | None = None,
    git_ops: GitOpsClient | None = None,
    pr_client: GitHubPrClient | None = None,
    coding_runner: CodingRunner | None = None,
) -> None:
    """Apply PR review feedback using persisted workspace & checkpoints."""
    backend_client = backend or get_backend_client()
    git = git_ops or GitOpsClient(workspace_dir=settings.workspace_dir)
    github = pr_client or GitHubPrClient()
    runner = coding_runner or CodingRunner()
    checkpoints = CheckpointStore(settings.state_dir)

    branch_name = f"circulex/{payload.circular_id}"
    _set_stage(
        tracker,
        "refreshing_tokens",
        f"{payload.repository_full_name}#{payload.pr_number}",
    )
    token = await backend_client.get_token_for_repository(payload.repository_full_name)

    repo_dir = await git.clone_or_checkout(
        full_name=payload.repository_full_name,
        default_branch=branch_name,
        branch_name=branch_name,
        token=token,
    )

    spec = await checkpoints.load("02_implementation_spec", ImplementationSpec)
    check_commands = spec.commands_for(payload.repository_full_name) if spec else None

    _set_stage(tracker, "applying_pr_feedback", payload.repository_full_name)
    coding_res = await runner.run(render_feedback_task_markdown(payload))
    if not coding_res.passed:
        raise RuntimeError(
            f"Coding agent exited with code {coding_res.exit_code}: {coding_res.stderr}"
        )

    _set_stage(tracker, "verifying_feedback", payload.repository_full_name)
    verification = await verify_repository(
        repo_dir,
        repo_full_name=payload.repository_full_name,
        git_ops=git,
        commands=check_commands,
    )
    if not verification.passed:
        raise RuntimeError(
            f"Verification failed after applying PR feedback on {payload.repository_full_name}"
        )

    if verification.changed_files:
        token = await backend_client.get_token_for_repository(
            payload.repository_full_name
        )
        await git.commit_and_push(
            repo_dir,
            branch_name=branch_name,
            message=f"fix(compliance): address PR #{payload.pr_number} review feedback",
            token=token,
        )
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
