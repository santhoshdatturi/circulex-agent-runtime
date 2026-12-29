import asyncio
import logging
import re
from pathlib import Path
from typing import Literal

import httpx

from runtime.agents.box_runner import run_goose_step
from runtime.agents.coding_runner import (
    CodingRunner,
    render_global_task_markdown,
)
from runtime.agents.interpreter import CircularInterpreterAgent
from runtime.agents.policy_mapper import PolicyMapperAgent
from runtime.agents.verification_runner import (
    VerificationRunner,
    format_verifier_rejection,
    load_repo_pr_markdown,
    render_verify_task_markdown,
    run_verification_audit,
)
from runtime.config import settings
from runtime.infra.backend_client import BackendSandboxClient, get_backend_client
from runtime.infra.git_ops import GitCommandError, GitOpsClient
from runtime.infra.github_pr import GitHubPrClient
from runtime.infra.s3_client import download_circular, upload_report_file
from runtime.infra.usage_tracker import track_pipeline_usage
from runtime.pipeline.check_detector import detect_default_check_commands
from runtime.pipeline.checkpoints import CheckpointStore
from runtime.pipeline.commit_message import (
    load_commit_messages,
    resolve_compliance_commit_message,
)
from runtime.pipeline.document_loader import load_circular_markdown
from runtime.pipeline.errors import (
    build_pipeline_error,
    build_repo_failures_from_names,
    pipeline_step,
    raise_pipeline_error,
    repo_pipeline_step,
)
from runtime.pipeline.toolchain import prepare_repo_toolchain
from runtime.pipeline.verifier import format_verification_failures, verify_repository
from runtime.prompts.formatting import format_deterministic_checks_markdown
from runtime.schemas.compliance import ImplementationSpec, ParsedCircular
from runtime.schemas.reports import (
    BankComplianceReport,
    ReportParameterProposal,
    VerificationResult,
)
from runtime.schemas.temporal import (
    PullRequestResult,
    RunCompliancePipelineInput,
    TargetRepositorySpec,
)
from runtime.worker.heartbeat import HeartbeatTracker, set_stage

logger = logging.getLogger(__name__)


def _extract_team_id(s3_object_key: str) -> str:
    parts = [p for p in s3_object_key.split("/") if p]
    if len(parts) >= 2 and parts[0] == "circulars":
        return parts[1]
    return "unknown-team"


def build_circular_branch_name(
    *,
    circular_id: str,
    title: str,
    reference_number: str | None = None,
) -> str:
    """Build a human-readable, collision-safe feature branch name for a circular."""
    clean_title = title.strip()
    clean_ref = (reference_number or "").strip()
    label_parts = (
        [clean_ref, clean_title]
        if clean_ref and clean_ref.lower() not in clean_title.lower()
        else [clean_title or clean_ref]
    )
    raw_label = " ".join(part for part in label_parts if part)
    slug = re.sub(r"[^a-z0-9]+", "-", raw_label.lower()).strip("-")
    if len(slug) > 48:
        slug = slug[:48].rstrip("-")
    if not slug:
        slug = "regulatory-update"
    short_id = re.sub(r"[^a-z0-9]", "", circular_id.lower())[:8]
    return f"circulex/{slug}-{short_id}" if short_id else f"circulex/{slug}"


def format_pr_title(parsed: ParsedCircular) -> str:
    """Format a clear PR title using reference number (when available) and circular title."""
    title = parsed.display_title
    ref = (parsed.reference_number or "").strip()
    if ref and ref.lower() not in title.lower():
        return f"[Circulex] {ref}: {title}"
    return f"[Circulex] {title}"


def format_fallback_pr_body(
    *,
    parsed: ParsedCircular,
    spec: ImplementationSpec,
    verification: VerificationResult,
) -> str:
    """Fallback PR description used only if the verification agent did not write `PR.md`."""
    clauses_md = "\n".join(
        f"- **{c.clause_id}** ({c.obligation_type}): {c.summary}"
        for c in parsed.clauses
    )
    mappings_md = "\n".join(
        f"- `{m.clause_id}` -> **{m.bank_policy_ref}**: "
        f"`{m.current_rule_summary}` -> `{m.required_change}`"
        for m in spec.mappings
    )
    files_md = "\n".join(f"- `{path}`" for path in verification.changed_files)
    diff_stat_md = (
        f"\n\n```text\n{verification.diff_stat.strip()}\n```"
        if verification.diff_stat.strip()
        else ""
    )

    checks_md = format_deterministic_checks_markdown(verification)
    ref_line = (
        f"**Reference:** {parsed.formatted_reference}\n\n"
        if parsed.formatted_reference
        else ""
    )

    return (
        f"## Regulatory Circular: {parsed.display_title}\n\n"
        f"{ref_line}"
        f"{parsed.summary}\n\n"
        f"### Clause References\n{clauses_md or '- (none)'}\n\n"
        f"### Obligation & Policy Mapping\n{mappings_md or '- (none)'}\n\n"
        f"### Modified Files\n{(files_md or '- (none)')}{diff_stat_md}\n\n"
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
        async with repo_pipeline_step(
            "repo_token_unavailable",
            (
                f"GitHub access token unavailable for {repo.full_name}. "
                "Verify the repository connection and retry."
            ),
            repository_id=repo.repository_id,
            full_name=repo.full_name,
            catch=(LookupError, httpx.HTTPError),
        ):
            token = await backend_client.get_token_for_repository(repo.full_name)

        async with repo_pipeline_step(
            "repo_clone_failed",
            f"Could not clone or prepare repository {repo.full_name}.",
            repository_id=repo.repository_id,
            full_name=repo.full_name,
            catch=(GitCommandError, OSError, RuntimeError),
        ):
            repo_dir = await git.clone_or_checkout(
                full_name=repo.full_name,
                default_branch=repo.default_branch,
                branch_name=branch_name,
                token=token,
            )
            await prepare_repo_toolchain(repo_dir)
        repo_dirs[repo.full_name] = repo_dir
    return repo_dirs


async def _write_and_upload_implementation_spec(
    *,
    circular_id: str,
    team_id: str,
    content: str,
) -> None:
    spec_path = settings.reports_dir / "implementation_spec.md"

    def _write_spec() -> None:
        spec_path.parent.mkdir(parents=True, exist_ok=True)
        spec_path.write_text(content, encoding="utf-8")

    try:
        await asyncio.to_thread(_write_spec)
        await upload_report_file(
            spec_path,
            team_id=team_id,
            circular_id=circular_id,
            filename="implementation_spec.md",
        )
    except Exception:
        logger.warning(
            "Failed uploading implementation spec for circular_id=%s",
            circular_id,
            exc_info=True,
        )


async def _run_coding_and_verification(
    *,
    circular_id: str,
    team_id: str,
    parsed: ParsedCircular,
    spec: ImplementationSpec,
    repo_dirs: dict[str, Path],
    repo_by_name: dict[str, TargetRepositorySpec],
    runner: CodingRunner,
    verifier: VerificationRunner,
    git: GitOpsClient,
    tracker: HeartbeatTracker | None,
) -> tuple[dict[str, VerificationResult], dict[str, str]]:
    if not repo_dirs:
        return {}, {}

    previous_failures: dict[str, str] = {}
    verifications: dict[str, VerificationResult] = {}
    detected_commands = {
        full_name: detect_default_check_commands(repo_dir)
        for full_name, repo_dir in repo_dirs.items()
    }

    for attempt in range(1, settings.MAX_CODING_ATTEMPTS + 1):
        set_stage(tracker, "running_coding_agent", f"attempt={attempt}")
        task_md = render_global_task_markdown(
            spec,
            parsed=parsed,
            detected_commands=detected_commands,
            previous_failures=previous_failures,
        )
        if attempt == 1:
            await _write_and_upload_implementation_spec(
                circular_id=circular_id,
                team_id=team_id,
                content=task_md,
            )
        async with pipeline_step(
            "coding_agent_failed",
            "Automated code generation failed while implementing circular changes.",
            internal_prefix=f"Coding agent failed on attempt {attempt}",
        ):
            await run_goose_step(runner, task_md, agent_label="Coding agent")

        set_stage(tracker, "verifying_repositories", f"attempt={attempt}")
        previous_failures.clear()
        verifications.clear()
        for full_name, repo_dir in repo_dirs.items():
            ver = await verify_repository(
                repo_dir,
                repo_full_name=full_name,
                git_ops=git,
                commands=detected_commands[full_name],
            )
            verifications[full_name] = ver
            if ver.changed_files and not ver.passed:
                previous_failures[full_name] = format_verification_failures(ver)

        if previous_failures:
            continue

        modified_verifs = [v for v in verifications.values() if v.changed_files]
        if not modified_verifs:
            return verifications, {}

        set_stage(tracker, "verifying_code_changes", f"attempt={attempt}")
        async with pipeline_step(
            "verification_failed",
            "Automated verification audit failed while checking changes.",
            internal_prefix=f"Verification audit failed on attempt {attempt}",
        ):
            verdict = await run_verification_audit(
                verifier,
                render_verify_task_markdown(
                    spec,
                    parsed=parsed,
                    verifications=modified_verifs,
                ),
            )
        if verdict.passed:
            pr_bodies = {
                ver.repo_full_name: content
                for ver in modified_verifs
                if (content := load_repo_pr_markdown(ver.repo_full_name)) is not None
            }
            return verifications, pr_bodies

        previous_failures = format_verifier_rejection(
            verdict, [ver.repo_full_name for ver in modified_verifs]
        )

    failing_names = list(previous_failures)
    if len(failing_names) > 1:
        safe_summary = (
            f"Automated changes failed verification checks across {len(failing_names)} repositories."
        )
    else:
        target = failing_names[0] if failing_names else "target repositories"
        safe_summary = f"Automated changes failed verification checks on {target}."
    raise build_pipeline_error(
        "verification_failed",
        safe_summary,
        internal_message=(
            f"Verification failed after {settings.MAX_CODING_ATTEMPTS} coding attempt(s): "
            f"{', '.join(failing_names)}"
        ),
        non_retryable=True,
        failed_repos=build_repo_failures_from_names(
            failing_names,
            repo_by_name=repo_by_name,
            error_code="verification_failed",
            message_for_repo="Automated verification checks failed for {repo}.",
        ),
    )


async def _open_pull_requests(
    *,
    modified_repos: list[tuple[str, Path, VerificationResult]],
    repo_by_name: dict[str, TargetRepositorySpec],
    branch_name: str,
    parsed: ParsedCircular,
    spec: ImplementationSpec,
    pr_bodies: dict[str, str],
    backend_client: BackendSandboxClient,
    git: GitOpsClient,
    github: GitHubPrClient,
) -> list[PullRequestResult]:
    pr_results: list[PullRequestResult] = []
    commit_messages = load_commit_messages()
    allow_default = len(modified_repos) == 1
    pr_title = format_pr_title(parsed)
    for full_name, repo_dir, ver in modified_repos:
        repo_spec = repo_by_name[full_name]
        async with repo_pipeline_step(
            "repo_token_unavailable",
            f"GitHub access token unavailable for {full_name}.",
            repository_id=repo_spec.repository_id,
            full_name=full_name,
            catch=(LookupError, httpx.HTTPError),
            opened_prs=pr_results,
        ):
            token = await backend_client.get_token_for_repository(full_name)

        commit_msg = resolve_compliance_commit_message(
            messages=commit_messages,
            repo_full_name=full_name,
            allow_default=allow_default,
            parsed=parsed,
            verification=ver,
            spec=spec,
        )
        async with repo_pipeline_step(
            "git_push_failed",
            f"Failed to push compliance branch to {full_name}.",
            repository_id=repo_spec.repository_id,
            full_name=full_name,
            catch=(GitCommandError, OSError, RuntimeError),
            opened_prs=pr_results,
        ):
            await git.commit_and_push(
                repo_dir,
                branch_name=branch_name,
                message=commit_msg.format(),
                token=token,
            )

        body = pr_bodies.get(full_name) or format_fallback_pr_body(
            parsed=parsed,
            spec=spec,
            verification=ver,
        )
        async with repo_pipeline_step(
            "pr_creation_failed",
            f"Failed to open pull request on {full_name}.",
            repository_id=repo_spec.repository_id,
            full_name=full_name,
            opened_prs=pr_results,
        ):
            pr_number, pr_url = await github.ensure_pull_request(
                full_name=full_name,
                head_branch=branch_name,
                base_branch=repo_spec.default_branch,
                title=pr_title,
                body=body,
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


def _build_report_parameter_proposals(
    spec: ImplementationSpec,
) -> list[ReportParameterProposal]:
    return [
        proposal
        for idx, mapping in enumerate(spec.mappings, start=1)
        if (proposal := ReportParameterProposal.from_mapping(mapping, index=idx))
        is not None
    ]


def _resolve_report_change_scope(
    *,
    has_code_changes: bool,
    has_parameter_proposals: bool,
) -> Literal["db_only", "code_and_db", "code_only"]:
    if has_code_changes and has_parameter_proposals:
        return "code_and_db"
    if has_parameter_proposals:
        return "db_only"
    return "code_only"


async def _write_and_upload_report(
    *,
    circular_id: str,
    team_id: str,
    parsed: ParsedCircular,
    spec: ImplementationSpec,
    proposals: list[ReportParameterProposal],
    has_code_changes: bool,
    opened_prs: list[PullRequestResult] | None = None,
) -> Literal["db_only", "code_and_db", "code_only"]:
    change_scope = _resolve_report_change_scope(
        has_code_changes=has_code_changes,
        has_parameter_proposals=bool(proposals),
    )
    report = BankComplianceReport(
        circular_id=circular_id,
        team_id=team_id,
        change_scope=change_scope,
        summary=parsed.summary,
        clause_references=[c.clause_id for c in parsed.clauses],
        obligation_mappings=list(spec.mappings),
        parameter_proposals=proposals,
        impact_analysis=spec.impact_analysis,
    )
    report_path = settings.reports_dir / "compliance_report.json"

    def _write_report() -> None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(report.model_dump_json(indent=2), encoding="utf-8")

    async with pipeline_step(
        "report_upload_failed",
        "Failed to save the generated compliance report.",
        internal_prefix="Compliance report upload failed",
        opened_prs=opened_prs,
    ):
        await asyncio.to_thread(_write_report)
        await upload_report_file(report_path, team_id=team_id, circular_id=circular_id)
    return change_scope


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
    verification_runner: VerificationRunner | None = None,
) -> list[PullRequestResult]:
    """End-to-end compliance pipeline executed inside the outer Python runtime."""
    checkpoints = CheckpointStore(settings.state_dir)
    backend_client = backend or get_backend_client()
    git = git_ops or GitOpsClient(workspace_dir=settings.workspace_dir)
    github = pr_client or GitHubPrClient()
    interp = interpreter or CircularInterpreterAgent()
    mapper = policy_mapper or PolicyMapperAgent()
    runner = coding_runner or CodingRunner()
    verifier = verification_runner or VerificationRunner()
    async with track_pipeline_usage(
        circular_id=payload.circular_id,
        pipeline_phase="initial_compliance",
        backend_client=backend_client,
    ) as usage_tracker:
        set_stage(tracker, "fetching_circular")
        async with pipeline_step(
            "document_download_failed",
            "Could not download the circular document for analysis.",
            internal_prefix="Failed downloading circular document",
        ):
            circular_path = await download_circular(
                payload.s3_object_key, settings.circulars_dir
            )

        set_stage(tracker, "interpreting_circular")
        parsed = await checkpoints.load("01_parsed_circular", ParsedCircular)
        if parsed is None:
            async with pipeline_step(
                "document_parse_failed",
                "Could not extract readable text from the circular document.",
                internal_prefix="Failed extracting circular document",
                non_retryable=True,
            ):
                circular_md = await load_circular_markdown(circular_path)
            if not circular_md.strip():
                raise_pipeline_error(
                    "document_parse_failed",
                    "The circular document did not contain extractable text.",
                    non_retryable=True,
                )
            async with pipeline_step(
                "circular_interpretation_failed",
                "Failed to parse regulatory obligations from the circular.",
                internal_prefix="Circular interpretation failed",
            ):
                parsed = await interp.run(
                    circular_text=circular_md,
                    circular_title=payload.circular_title,
                    regulator=payload.regulator,
                    reference_number=payload.reference_number,
                )
            await checkpoints.save("01_parsed_circular", parsed)
            await usage_tracker.flush(backend_client)
        parsed = parsed.with_metadata(
            title=payload.circular_title,
            regulator=payload.regulator,
            reference_number=payload.reference_number,
        )

        set_stage(tracker, "mapping_obligations")
        spec = await checkpoints.load("02_implementation_spec", ImplementationSpec)
        if spec is None:
            async with pipeline_step(
                "policy_mapping_failed",
                "Failed to map circular obligations against bank policies.",
                internal_prefix="Policy mapping failed",
            ):
                mcp_servers = await backend_client.get_mcp_servers()
                spec = await mapper.run(
                    parsed=parsed,
                    mcp_servers=mcp_servers,
                )
            await checkpoints.save("02_implementation_spec", spec)
            await usage_tracker.flush(backend_client)

        team_id = _extract_team_id(payload.s3_object_key)
        proposals = _build_report_parameter_proposals(spec)
        uploaded_report_scope: Literal["db_only", "code_and_db", "code_only"] | None = (
            None
        )
        if spec.mappings:
            uploaded_report_scope = await _write_and_upload_report(
                circular_id=payload.circular_id,
                team_id=team_id,
                parsed=parsed,
                spec=spec,
                proposals=proposals,
                has_code_changes=False,
            )

        branch_name = build_circular_branch_name(
            circular_id=payload.circular_id,
            title=parsed.title,
            reference_number=parsed.reference_number,
        )
        repo_by_name = {r.full_name: r for r in payload.repositories}
        set_stage(tracker, "preparing_repositories")
        repo_dirs = await _prepare_repositories(
            payload.repositories,
            branch_name=branch_name,
            backend_client=backend_client,
            git=git,
        )

        verifications, pr_bodies = await _run_coding_and_verification(
            circular_id=payload.circular_id,
            team_id=team_id,
            parsed=parsed,
            spec=spec,
            repo_dirs=repo_dirs,
            repo_by_name=repo_by_name,
            runner=runner,
            verifier=verifier,
            git=git,
            tracker=tracker,
        )
        await usage_tracker.flush(backend_client)
        modified_repos = [
            (full_name, repo_dirs[full_name], verifications[full_name])
            for full_name in repo_dirs
            if verifications[full_name].changed_files
        ]
        if not modified_repos and not proposals:
            raise_pipeline_error(
                "no_changes_produced",
                "Analysis completed without producing repository changes or parameter proposals.",
                non_retryable=True,
            )

        pr_results: list[PullRequestResult] = []
        if modified_repos:
            set_stage(tracker, "pushing_and_opening_prs")
            pr_results = await _open_pull_requests(
                modified_repos=modified_repos,
                repo_by_name=repo_by_name,
                branch_name=branch_name,
                parsed=parsed,
                spec=spec,
                pr_bodies=pr_bodies,
                backend_client=backend_client,
                git=git,
                github=github,
            )
        final_report_scope = _resolve_report_change_scope(
            has_code_changes=bool(modified_repos),
            has_parameter_proposals=bool(proposals),
        )
        if uploaded_report_scope != final_report_scope:
            await _write_and_upload_report(
                circular_id=payload.circular_id,
                team_id=team_id,
                parsed=parsed,
                spec=spec,
                proposals=proposals,
                has_code_changes=bool(modified_repos),
                opened_prs=pr_results,
            )
        return pr_results
