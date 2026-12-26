import asyncio
import logging
from pathlib import Path
from typing import Literal

from runtime.agents.change_presenter import (
    ChangePresenterAgent,
    build_fallback_change_presentation,
)
from runtime.agents.coding_runner import (
    CodingRunner,
    format_coding_agent_failure,
    render_global_task_markdown,
)
from runtime.agents.interpreter import CircularInterpreterAgent
from runtime.agents.policy_mapper import PolicyMapperAgent
from runtime.config import settings
from runtime.infra.backend_client import BackendSandboxClient, get_backend_client
from runtime.infra.git_ops import GitOpsClient
from runtime.infra.github_pr import GitHubPrClient
from runtime.infra.s3_client import download_circular, upload_report_file
from runtime.infra.usage_tracker import track_pipeline_usage
from runtime.pipeline.check_detector import detect_default_check_commands
from runtime.pipeline.checkpoints import CheckpointStore
from runtime.pipeline.commit_message import (
    clear_commit_messages_file,
    load_commit_messages,
    resolve_compliance_commit_message,
)
from runtime.pipeline.document_loader import load_circular_markdown
from runtime.pipeline.toolchain import prepare_repo_toolchain
from runtime.pipeline.verifier import format_verification_failures, verify_repository
from runtime.schemas.compliance import ImplementationSpec, ParsedCircular
from runtime.schemas.reports import (
    BankComplianceReport,
    ChangePresentationSummary,
    VerificationResult,
)
from runtime.schemas.temporal import (
    PullRequestResult,
    RunCompliancePipelineInput,
    TargetRepositorySpec,
)
from runtime.worker.heartbeat import HeartbeatTracker, set_stage

logger = logging.getLogger(__name__)


def _escape_md_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ").strip()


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
    presentation: ChangePresentationSummary | None = None,
) -> str:
    """Build bank-facing PR body containing regulatory, parameter-change, and verification evidence."""
    clauses_md = "\n".join(
        f"- **{c.clause_id}** ({c.obligation_type}): {c.summary}"
        for c in parsed.clauses
    )
    mappings_md = "\n".join(
        f"- `{m.clause_id}` -> **{m.bank_policy_ref}**: "
        f"`{m.current_rule_summary}` -> `{m.required_change}`"
        for m in spec.mappings
    )

    param_section_parts: list[str] = []
    if presentation is not None:
        if presentation.overview:
            param_section_parts.append(presentation.overview)
        repo_changes = [
            c
            for c in presentation.parameter_changes
            if c.repository == verification.repo_full_name
        ] or presentation.parameter_changes
        if repo_changes:
            table_rows = [
                "| File | Parameter / Rule | Previous Value | New Value | Clause | Explanation |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
                *(
                    f"| `{_escape_md_cell(c.file_path)}` "
                    f"| `{_escape_md_cell(c.parameter_or_rule)}` "
                    f"| `{_escape_md_cell(c.previous_value)}` "
                    f"| `{_escape_md_cell(c.new_value)}` "
                    f"| `{_escape_md_cell(c.clause_id or '-')}` "
                    f"| {_escape_md_cell(c.explanation or '-')} |"
                    for c in repo_changes
                ),
            ]
            param_section_parts.append("\n".join(table_rows))
    if verification.diff_stat.strip():
        param_section_parts.append(f"```text\n{verification.diff_stat.strip()}\n```")
    changes_md = "\n\n".join(param_section_parts) or "- (see commit diff)"

    if verification.status == "skipped" and not verification.checks:
        checks_md = f"- **SKIPPED**: {verification.skipped_reason or 'No automated checks defined.'}"
    else:
        checks_md = "\n".join(
            f"- `{' '.join(chk.command)}`: {'PASS' if chk.passed else 'FAIL'} "
            f"(exit={chk.exit_code}, {chk.duration_seconds}s)"
            for chk in verification.checks
        )

    proposals = [m for m in spec.mappings if m.parameter_proposal is not None]
    proposals_md = ""
    if proposals:
        prop_rows = [
            "| Policy | Service / Table | Parameter Key | Current | Proposed |",
            "| :--- | :--- | :--- | :--- | :--- |",
            *(
                f"| `{_escape_md_cell(p.policy_id)}` "
                f"| `{_escape_md_cell(p.service_or_table or '-')}` "
                f"| `{_escape_md_cell(p.parameter_key)}` "
                f"| `{_escape_md_cell(f'{p.current_value} {p.unit}'.strip())}` "
                f"| `{_escape_md_cell(f'{p.proposed_value} {p.unit}'.strip())}` |"
                for m in proposals
                if (p := m.parameter_proposal) is not None
            ),
        ]
        proposals_md = "\n\n### Maker-Checker Parameter Proposals\n" + "\n".join(
            prop_rows
        )

    return (
        f"## Regulatory Circular: {parsed.title}\n\n"
        f"{parsed.summary}\n\n"
        f"### Clause References\n{clauses_md or '- (none)'}\n\n"
        f"### Obligation & Policy Mapping (MCP Baseline)\n{mappings_md or '- (none)'}"
        f"{proposals_md}\n\n"
        f"### Changed Values & Parameters\n{changes_md}\n\n"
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
    parsed: ParsedCircular,
    spec: ImplementationSpec,
    repo_dirs: dict[str, Path],
    runner: CodingRunner,
    git: GitOpsClient,
    tracker: HeartbeatTracker | None,
) -> dict[str, VerificationResult]:
    if not repo_dirs:
        return {}

    previous_failures: dict[str, str] = {}
    verifications: dict[str, VerificationResult] = {}
    detected_commands = {
        full_name: detect_default_check_commands(repo_dir)
        for full_name, repo_dir in repo_dirs.items()
    }

    for attempt in range(1, settings.MAX_CODING_ATTEMPTS + 1):
        set_stage(tracker, "running_coding_agent", f"attempt={attempt}")
        clear_commit_messages_file()
        task_md = render_global_task_markdown(
            spec,
            parsed=parsed,
            detected_commands=detected_commands,
            previous_failures=previous_failures,
        )
        coding_res = await runner.run(task_md)
        if not coding_res.passed:
            raise RuntimeError(format_coding_agent_failure(coding_res))

        set_stage(tracker, "verifying_repositories", f"attempt={attempt}")
        previous_failures.clear()
        verifications.clear()
        for full_name, repo_dir in repo_dirs.items():
            ver = await verify_repository(
                repo_dir,
                repo_full_name=full_name,
                git_ops=git,
                commands=None,
            )
            verifications[full_name] = ver
            if ver.changed_files and not ver.passed:
                previous_failures[full_name] = format_verification_failures(ver)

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
    presentation: ChangePresentationSummary,
    backend_client: BackendSandboxClient,
    git: GitOpsClient,
    github: GitHubPrClient,
) -> list[PullRequestResult]:
    pr_results: list[PullRequestResult] = []
    commit_messages = load_commit_messages()
    allow_default = len(modified_repos) == 1
    for full_name, repo_dir, ver in modified_repos:
        repo_spec = repo_by_name[full_name]
        token = await backend_client.get_token_for_repository(full_name)
        commit_msg = resolve_compliance_commit_message(
            messages=commit_messages,
            repo_full_name=full_name,
            allow_default=allow_default,
            circular_id=circular_id,
            parsed=parsed,
            verification=ver,
            presentation=presentation,
        )
        await git.commit_and_push(
            repo_dir,
            branch_name=branch_name,
            message=commit_msg.format(),
            token=token,
        )
        pr_number, pr_url = await github.ensure_pull_request(
            full_name=full_name,
            head_branch=branch_name,
            base_branch=repo_spec.default_branch,
            title=f"[Circulex] {parsed.title}",
            body=format_pr_body(
                parsed=parsed,
                spec=spec,
                verification=ver,
                presentation=presentation,
            ),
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
) -> list[dict[str, object]]:
    proposals: list[dict[str, object]] = []
    for idx, mapping in enumerate(spec.mappings, start=1):
        prop = mapping.parameter_proposal
        if prop is None:
            continue
        proposal_id = (
            prop.proposal_id.strip()
            or f"prop-{idx}-{prop.policy_id}-{prop.parameter_key}"
        )
        proposals.append(
            {
                "proposal_id": proposal_id,
                "clause_id": mapping.clause_id,
                "bank_policy_ref": mapping.bank_policy_ref,
                "mcp_source": mapping.mcp_source,
                "policy_id": prop.policy_id,
                "service_or_table": prop.service_or_table,
                "parameter_key": prop.parameter_key,
                "current_value": prop.current_value,
                "proposed_value": prop.proposed_value,
                "unit": prop.unit,
                "rationale": prop.rationale,
            }
        )
    return proposals


def _resolve_report_change_scope(
    *,
    has_code_changes: bool,
    has_parameter_proposals: bool,
) -> Literal["maker_checker_db", "code_and_db", "code_only"]:
    if has_code_changes and has_parameter_proposals:
        return "code_and_db"
    if has_parameter_proposals:
        return "maker_checker_db"
    return "code_only"


async def _write_and_upload_report(
    *,
    circular_id: str,
    team_id: str,
    parsed: ParsedCircular,
    spec: ImplementationSpec,
    presentation: ChangePresentationSummary,
    verifications: list[VerificationResult],
) -> None:
    proposals = _build_report_parameter_proposals(spec)
    report = BankComplianceReport(
        circular_id=circular_id,
        team_id=team_id,
        change_scope=_resolve_report_change_scope(
            has_code_changes=any(v.changed_files for v in verifications),
            has_parameter_proposals=bool(proposals),
        ),
        summary=parsed.summary,
        clause_references=[c.clause_id for c in parsed.clauses],
        obligation_mappings=[
            {
                "clause_id": m.clause_id,
                "bank_policy_ref": m.bank_policy_ref,
                "mcp_source": m.mcp_source,
                "current_rule_summary": m.current_rule_summary,
                "required_change": m.required_change,
                "parameter_proposal": (
                    m.parameter_proposal.model_dump()
                    if m.parameter_proposal is not None
                    else None
                ),
            }
            for m in spec.mappings
        ],
        parameter_proposals=proposals,
        parameter_changes=presentation.parameter_changes,
        change_overview=presentation.overview,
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
    change_presenter: ChangePresenterAgent | None = None,
) -> list[PullRequestResult]:
    """End-to-end compliance pipeline executed inside the outer Python runtime."""
    checkpoints = CheckpointStore(settings.state_dir)
    backend_client = backend or get_backend_client()
    git = git_ops or GitOpsClient(workspace_dir=settings.workspace_dir)
    github = pr_client or GitHubPrClient()
    interp = interpreter or CircularInterpreterAgent()
    mapper = policy_mapper or PolicyMapperAgent()
    runner = coding_runner or CodingRunner()
    presenter = change_presenter or ChangePresenterAgent()
    async with track_pipeline_usage(
        circular_id=payload.circular_id,
        pipeline_phase="initial_compliance",
        backend_client=backend_client,
    ) as usage_tracker:
        set_stage(tracker, "fetching_circular", payload.s3_object_key)
        circular_path = await download_circular(
            payload.s3_object_key, settings.circulars_dir
        )

        set_stage(tracker, "interpreting_circular")
        parsed = await checkpoints.load("01_parsed_circular", ParsedCircular)
        if parsed is None:
            circular_md = await load_circular_markdown(circular_path)
            parsed = await interp.run(
                circular_id=payload.circular_id,
                circular_text=circular_md,
            )
            await checkpoints.save("01_parsed_circular", parsed)
            await usage_tracker.flush(backend_client)

        set_stage(tracker, "mapping_obligations")
        spec = await checkpoints.load("02_implementation_spec", ImplementationSpec)
        if spec is None:
            mcp_servers = await backend_client.get_mcp_servers()
            spec = await mapper.run(
                parsed=parsed,
                mcp_servers=mcp_servers,
            )
            await checkpoints.save("02_implementation_spec", spec)
            await usage_tracker.flush(backend_client)

        branch_name = f"circulex/{payload.circular_id}"
        set_stage(tracker, "preparing_repositories")
        repo_dirs = await _prepare_repositories(
            payload.repositories,
            branch_name=branch_name,
            backend_client=backend_client,
            git=git,
        )

        verifications = await _run_coding_and_verification(
            parsed=parsed,
            spec=spec,
            repo_dirs=repo_dirs,
            runner=runner,
            git=git,
            tracker=tracker,
        )
        await usage_tracker.flush(backend_client)
        modified_repos = [
            (full_name, repo_dirs[full_name], verifications[full_name])
            for full_name in repo_dirs
            if verifications[full_name].changed_files
        ]
        proposal_count = sum(
            1 for m in spec.mappings if m.parameter_proposal is not None
        )
        if not modified_repos and proposal_count == 0:
            raise RuntimeError(
                "Coding agent completed without producing repository changes or parameter proposals."
            )

        modified_verifications = [ver for _, _, ver in modified_repos]
        set_stage(tracker, "summarizing_changes")
        if modified_verifications:
            try:
                presentation = await presenter.run(
                    circular_id=payload.circular_id,
                    mappings=spec.mappings,
                    verifications=modified_verifications,
                )
            except Exception as exc:
                logger.warning(
                    "ChangePresenterAgent failed for %s (%s); using deterministic fallback.",
                    payload.circular_id,
                    exc,
                )
                presentation = build_fallback_change_presentation(
                    spec.mappings, modified_verifications
                )
        else:
            presentation = ChangePresentationSummary(
                overview=(
                    f"Prepared {proposal_count} Maker-Checker parameter proposal(s) "
                    "with no repository code changes required."
                ),
                parameter_changes=[],
            )

        pr_results: list[PullRequestResult] = []
        if modified_repos:
            set_stage(tracker, "pushing_and_opening_prs")
            pr_results = await _open_pull_requests(
                modified_repos=modified_repos,
                repo_by_name={r.full_name: r for r in payload.repositories},
                circular_id=payload.circular_id,
                branch_name=branch_name,
                parsed=parsed,
                spec=spec,
                presentation=presentation,
                backend_client=backend_client,
                git=git,
                github=github,
            )
        await _write_and_upload_report(
            circular_id=payload.circular_id,
            team_id=_extract_team_id(payload.s3_object_key),
            parsed=parsed,
            spec=spec,
            presentation=presentation,
            verifications=modified_verifications,
        )
        return pr_results
