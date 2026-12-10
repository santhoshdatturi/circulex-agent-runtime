import asyncio
from pathlib import Path

from runtime.agents.coding_runner import CodingRunner, render_global_task_markdown
from runtime.agents.interpreter import CircularInterpreterAgent
from runtime.agents.policy_mapper import PolicyMapperAgent
from runtime.config import settings
from runtime.infra.backend_client import BackendSandboxClient, get_backend_client
from runtime.infra.git_ops import GitOpsClient
from runtime.infra.github_pr import GitHubPrClient
from runtime.infra.s3_client import download_circular, upload_report_file
from runtime.pipeline.checkpoints import CheckpointStore
from runtime.pipeline.document_loader import load_circular_markdown
from runtime.pipeline.toolchain import prepare_repo_toolchain
from runtime.pipeline.verifier import verify_repository
from runtime.schemas.compliance import ImplementationSpec, ParsedCircular
from runtime.schemas.reports import BankComplianceReport, VerificationResult
from runtime.schemas.temporal import (
    PullRequestResult,
    RunCompliancePipelineInput,
    TargetRepositorySpec,
)
from runtime.worker.heartbeat import HeartbeatTracker


def _set_stage(tracker: HeartbeatTracker | None, stage: str, detail: str = "") -> None:
    if tracker is not None:
        tracker.set_stage(stage, detail)


def _extract_team_id(s3_object_key: str) -> str:
    parts = [p for p in s3_object_key.split("/") if p]
    if len(parts) >= 2 and parts[0] == "circulars":
        return parts[1]
    return "unknown-team"


def format_pr_body(
    *,
    parsed: ParsedCircular,
    spec: ImplementationSpec,
    verification: VerificationResult,
) -> str:
    """Build bank-facing PR body containing only regulatory & verification evidence."""
    clauses_md = "\n".join(
        f"- **{c.clause_id}** ({c.obligation_type}): {c.summary}"
        for c in parsed.clauses
    )
    mappings_md = "\n".join(
        f"- `{m.clause_id}` -> **{m.bank_policy_ref}**: {m.required_change}"
        for m in spec.mappings
    )
    checks_md = "\n".join(
        f"- `{' '.join(chk.command)}`: {'PASS' if chk.passed else 'FAIL'} "
        f"(exit={chk.exit_code}, {chk.duration_seconds}s)"
        for chk in verification.checks
    )
    return (
        f"## Regulatory Circular: {parsed.title}\n\n"
        f"{parsed.summary}\n\n"
        f"### Clause References\n{clauses_md or '- (none)'}\n\n"
        f"### Obligation & Policy Mapping\n{mappings_md or '- (none)'}\n\n"
        f"### Deterministic Verification\n{checks_md or '- (none)'}\n\n"
        f"### Impact Analysis\n{spec.impact_analysis or '(none)'}\n"
    )


async def _prepare_repositories(
    repositories: list[TargetRepositorySpec],
    *,
    branch_name: str,
    backend_client: BackendSandboxClient,
    git: GitOpsClient,
) -> dict[str, Path]:
    repo_dirs: dict[str, Path] = {}
    for repo in repositories:
        token = await backend_client.get_token_for_repository(repo.full_name)
        repo_dir = await git.clone_or_checkout(
            full_name=repo.full_name,
            default_branch=repo.default_branch,
            branch_name=branch_name,
            token=token,
        )
        await prepare_repo_toolchain(repo_dir)
        repo_dirs[repo.full_name] = repo_dir
    return repo_dirs


async def _run_coding_and_verification(
    *,
    spec: ImplementationSpec,
    repo_dirs: dict[str, Path],
    runner: CodingRunner,
    git: GitOpsClient,
    tracker: HeartbeatTracker | None,
) -> dict[str, VerificationResult]:
    previous_failures: dict[str, str] = {}
    verifications: dict[str, VerificationResult] = {}

    for attempt in range(1, settings.MAX_CODING_ATTEMPTS + 1):
        _set_stage(tracker, "running_coding_agent", f"attempt={attempt}")
        task_md = render_global_task_markdown(spec, previous_failures=previous_failures)
        coding_res = await runner.run(task_md)
        if not coding_res.passed:
            raise RuntimeError(
                f"Coding agent exited with code {coding_res.exit_code}: {coding_res.stderr}"
            )

        _set_stage(tracker, "verifying_repositories", f"attempt={attempt}")
        previous_failures.clear()
        verifications.clear()
        for full_name, repo_dir in repo_dirs.items():
            ver = await verify_repository(
                repo_dir,
                repo_full_name=full_name,
                git_ops=git,
                commands=spec.commands_for(full_name),
            )
            verifications[full_name] = ver
            if ver.changed_files and not ver.passed:
                previous_failures[full_name] = "\n\n".join(
                    f"`{' '.join(c.command)}` (exit={c.exit_code}):\n{c.stderr or c.stdout}"
                    for c in ver.checks
                    if not c.passed
                )

        if not previous_failures:
            return verifications

    raise RuntimeError(
        f"Verification failed after {settings.MAX_CODING_ATTEMPTS} coding attempt(s): "
        f"{', '.join(previous_failures)}"
    )


async def _open_pull_requests(
    *,
    modified_repos: list[tuple[str, Path, VerificationResult]],
    repo_by_name: dict[str, TargetRepositorySpec],
    circular_id: str,
    branch_name: str,
    parsed: ParsedCircular,
    spec: ImplementationSpec,
    backend_client: BackendSandboxClient,
    git: GitOpsClient,
    github: GitHubPrClient,
) -> list[PullRequestResult]:
    pr_results: list[PullRequestResult] = []
    for full_name, repo_dir, ver in modified_repos:
        repo_spec = repo_by_name[full_name]
        token = await backend_client.get_token_for_repository(full_name)
        await git.commit_and_push(
            repo_dir,
            branch_name=branch_name,
            message=f"feat(compliance): implement circular {circular_id}",
            token=token,
        )
        pr_number, pr_url = await github.ensure_pull_request(
            full_name=full_name,
            head_branch=branch_name,
            base_branch=repo_spec.default_branch,
            title=f"[Circulex] {parsed.title}",
            body=format_pr_body(parsed=parsed, spec=spec, verification=ver),
            token=token,
        )
        pr_results.append(
            PullRequestResult(
                repository_id=repo_spec.repository_id,
                branch_name=branch_name,
                pr_number=pr_number,
                pr_url=pr_url,
            )
        )
    return pr_results


async def _write_and_upload_report(
    *,
    circular_id: str,
    team_id: str,
    parsed: ParsedCircular,
    spec: ImplementationSpec,
    verifications: list[VerificationResult],
) -> None:
    report = BankComplianceReport(
        circular_id=circular_id,
        team_id=team_id,
        summary=parsed.summary,
        clause_references=[c.clause_id for c in parsed.clauses],
        obligation_mappings=[
            {"clause_id": m.clause_id, "bank_policy_ref": m.bank_policy_ref}
            for m in spec.mappings
        ],
        verification_results=verifications,
        impact_analysis=spec.impact_analysis,
    )
    report_path = settings.reports_dir / "compliance_report.json"

    def _write_report() -> None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(report.model_dump_json(indent=2), encoding="utf-8")

    await asyncio.to_thread(_write_report)
    await upload_report_file(report_path, team_id=team_id, circular_id=circular_id)


async def run_compliance_pipeline_impl(
    payload: RunCompliancePipelineInput,
    *,
    tracker: HeartbeatTracker | None = None,
    backend: BackendSandboxClient | None = None,
    git_ops: GitOpsClient | None = None,
    pr_client: GitHubPrClient | None = None,
    interpreter: CircularInterpreterAgent | None = None,
    policy_mapper: PolicyMapperAgent | None = None,
    coding_runner: CodingRunner | None = None,
) -> list[PullRequestResult]:
    """End-to-end compliance pipeline executed inside the outer Python runtime."""
    checkpoints = CheckpointStore(settings.state_dir)
    backend_client = backend or get_backend_client()
    git = git_ops or GitOpsClient(workspace_dir=settings.workspace_dir)
    github = pr_client or GitHubPrClient()
    interp = interpreter or CircularInterpreterAgent()
    mapper = policy_mapper or PolicyMapperAgent()
    runner = coding_runner or CodingRunner()

    _set_stage(tracker, "fetching_circular", payload.s3_object_key)
    circular_path = await download_circular(
        payload.s3_object_key, settings.circulars_dir
    )

    _set_stage(tracker, "interpreting_circular")
    parsed = await checkpoints.load("01_parsed_circular", ParsedCircular)
    if parsed is None:
        circular_md = await load_circular_markdown(circular_path)
        parsed = await interp.run(
            circular_id=payload.circular_id, circular_text=circular_md
        )
        await checkpoints.save("01_parsed_circular", parsed)

    _set_stage(tracker, "mapping_obligations")
    spec = await checkpoints.load("02_implementation_spec", ImplementationSpec)
    if spec is None:
        mcp_servers = await backend_client.get_mcp_servers()
        spec = await mapper.run(
            parsed=parsed,
            repositories=payload.repositories,
            mcp_servers=mcp_servers,
        )
        await checkpoints.save("02_implementation_spec", spec)

    branch_name = f"circulex/{payload.circular_id}"
    _set_stage(tracker, "preparing_repositories")
    repo_dirs = await _prepare_repositories(
        payload.repositories,
        branch_name=branch_name,
        backend_client=backend_client,
        git=git,
    )

    verifications = await _run_coding_and_verification(
        spec=spec,
        repo_dirs=repo_dirs,
        runner=runner,
        git=git,
        tracker=tracker,
    )
    modified_repos = [
        (full_name, repo_dirs[full_name], verifications[full_name])
        for full_name in repo_dirs
        if verifications[full_name].changed_files
    ]
    if not modified_repos:
        raise RuntimeError(
            "Coding agent completed without producing changes in any target repository."
        )

    _set_stage(tracker, "pushing_and_opening_prs")
    pr_results = await _open_pull_requests(
        modified_repos=modified_repos,
        repo_by_name={r.full_name: r for r in payload.repositories},
        circular_id=payload.circular_id,
        branch_name=branch_name,
        parsed=parsed,
        spec=spec,
        backend_client=backend_client,
        git=git,
        github=github,
    )
    await _write_and_upload_report(
        circular_id=payload.circular_id,
        team_id=_extract_team_id(payload.s3_object_key),
        parsed=parsed,
        spec=spec,
        verifications=[ver for _, _, ver in modified_repos],
    )
    return pr_results
