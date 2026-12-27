import contextlib
import json
import logging
import shutil
from pathlib import Path
from typing import override

from pydantic import ValidationError

from runtime.agents.box_runner import (
    BoxGooseRunner,
    GooseTaskRunner,
    repo_dir_name,
    run_goose_step,
)
from runtime.config import ModelTier, settings
from runtime.infra.git_ops import lookup_by_repo_name
from runtime.pipeline.commit_message import clear_commit_messages_file
from runtime.prompts.formatting import (
    format_clauses_markdown,
    format_deterministic_checks_markdown,
    format_obligation_mappings_markdown,
)
from runtime.prompts.registry import PromptRegistry
from runtime.schemas.compliance import ImplementationSpec, ParsedCircular
from runtime.schemas.reports import (
    RepoVerificationVerdict,
    VerificationResult,
    VerificationVerdictReport,
)
from runtime.schemas.temporal import ApplyPrFeedbackInput

logger = logging.getLogger(__name__)


def _rel_workspace_path(path: Path) -> str:
    return path.relative_to(settings.workspace_dir).as_posix()


def clear_verification_artifacts() -> None:
    """Remove prior verdict, PR markdown files, and commit messages before verification."""
    with contextlib.suppress(OSError):
        settings.global_verification_verdict_file.unlink(missing_ok=True)
    if settings.global_prs_dir.exists():
        with contextlib.suppress(OSError):
            shutil.rmtree(settings.global_prs_dir)
    clear_commit_messages_file()


def render_verify_task_markdown(
    spec: ImplementationSpec,
    *,
    parsed: ParsedCircular,
    verifications: list[VerificationResult],
    registry: PromptRegistry | None = None,
) -> str:
    """Render `.circulex/verify_task.md` for auditing code diffs and authoring PR/commit metadata."""
    template = (registry or PromptRegistry()).load("verify_task")

    repo_sections: list[str] = []
    for ver in verifications:
        dir_name = repo_dir_name(ver.repo_full_name)
        pr_rel = _rel_workspace_path(settings.pr_markdown_file(ver.repo_full_name))
        changed = ", ".join(f"`{f}`" for f in ver.changed_files) or "(none)"
        diff_stat = ver.diff_stat.strip() or "(none)"
        checks_text = format_deterministic_checks_markdown(
            ver, include_status_header=True
        )
        repo_sections.append(
            f"### `{ver.repo_full_name}` (directory: `./{dir_name}`)\n"
            f"- **PR Output File:** `{pr_rel}`\n"
            f"- **Changed Files:** {changed}\n"
            f"{checks_text}\n"
            f"- **Diff Stat:**\n```text\n{diff_stat}\n```"
        )

    return template.render(
        circular_title=parsed.display_title,
        circular_reference=parsed.formatted_reference or "(not specified)",
        circular_summary=parsed.summary,
        clause_references=format_clauses_markdown(parsed.clauses),
        obligation_mappings=format_obligation_mappings_markdown(
            spec.mappings, parameter_label="Parameter proposal"
        ),
        impact_analysis=spec.impact_analysis or "(none)",
        modified_repositories="\n\n".join(repo_sections) or "(none)",
        verdict_file_path=_rel_workspace_path(
            settings.global_verification_verdict_file
        ),
        commit_messages_file_path=_rel_workspace_path(
            settings.global_commit_messages_file
        ),
    )


def render_verify_feedback_task_markdown(
    payload: ApplyPrFeedbackInput,
    *,
    verification: VerificationResult,
    registry: PromptRegistry | None = None,
) -> str:
    """Render `.circulex/verify_task.md` for auditing PR feedback changes and authoring comment/commit metadata."""
    template = (registry or PromptRegistry()).load("verify_feedback_task")
    changed = ", ".join(f"`{f}`" for f in verification.changed_files) or "(none)"
    diff_stat = verification.diff_stat.strip() or "(none)"
    checks_text = format_deterministic_checks_markdown(
        verification, include_status_header=True
    )
    verification_summary = (
        f"- **Changed Files:** {changed}\n"
        f"{checks_text}\n"
        f"- **Diff Stat:**\n```text\n{diff_stat}\n```"
    )
    return template.render(
        repository_full_name=payload.repository_full_name,
        repo_dir_name=repo_dir_name(payload.repository_full_name),
        pr_number=payload.pr_number,
        feedback=payload.feedback.strip(),
        verification_summary=verification_summary,
        verdict_file_path=_rel_workspace_path(
            settings.global_verification_verdict_file
        ),
        pr_comment_file_path=_rel_workspace_path(
            settings.pr_comment_markdown_file(payload.repository_full_name)
        ),
        commit_messages_file_path=_rel_workspace_path(
            settings.global_commit_messages_file
        ),
    )


def load_verification_verdict(path: Path | None = None) -> VerificationVerdictReport:
    """
    Load `.circulex/verification_verdict.json` written by the Goose verifier.
    Fails closed (`passed=False`) if the file is missing or malformed.
    """
    target = path or settings.global_verification_verdict_file
    if not target.is_file():
        return VerificationVerdictReport(
            passed=False,
            summary="Verification agent did not produce verification_verdict.json.",
            feedback_for_coding_agent=(
                "Verification agent failed to write `.circulex/verification_verdict.json`; "
                "re-check modified files and tests and retry."
            ),
        )
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        return VerificationVerdictReport.model_validate(raw)
    except (OSError, json.JSONDecodeError, ValidationError) as exc:
        logger.warning("Invalid verification verdict at %s: %s", target, exc)
        return VerificationVerdictReport(
            passed=False,
            summary=f"Verification agent wrote invalid verdict JSON: {exc}",
            feedback_for_coding_agent=(
                "Verification agent produced malformed verdict output; "
                "ensure implementation and tests are valid and retry."
            ),
        )


def _read_optional_markdown(target: Path) -> str | None:
    if not target.is_file():
        return None
    try:
        content = target.read_text(encoding="utf-8").strip()
    except OSError as exc:
        logger.warning("Failed to read markdown artifact %s: %s", target, exc)
        return None
    return content or None


def load_repo_pr_markdown(repo_full_name: str, path: Path | None = None) -> str | None:
    """Read `.circulex/prs/<repo_name>/PR.md` if present and non-empty."""
    return _read_optional_markdown(path or settings.pr_markdown_file(repo_full_name))


def load_repo_pr_comment_markdown(
    repo_full_name: str, path: Path | None = None
) -> str | None:
    """Read `.circulex/prs/<repo_name>/PR_COMMENT.md` if present and non-empty."""
    return _read_optional_markdown(
        path or settings.pr_comment_markdown_file(repo_full_name)
    )


def _format_verdict_text(verdict: VerificationVerdictReport) -> str:
    parts: list[str] = []
    if verdict.summary.strip():
        parts.append(verdict.summary.strip())
    if verdict.feedback_for_coding_agent.strip():
        parts.append(verdict.feedback_for_coding_agent.strip())
    return "\n\n".join(parts) or "Code verification agent rejected the changes."


def _format_repo_verdict_lines(repo_verdict: RepoVerificationVerdict) -> list[str]:
    lines: list[str] = []
    if repo_verdict.tampered_or_missing_tests:
        lines.append(
            "[TEST INTEGRITY VIOLATION] Tests were deleted, skipped, weakened, or omitted."
        )
    if repo_verdict.summary.strip():
        lines.append(repo_verdict.summary.strip())
    for issue in repo_verdict.issues:
        if issue.strip():
            lines.append(f"- {issue.strip()}")
    return lines


def format_verifier_rejection(
    verdict: VerificationVerdictReport,
    repo_full_names: list[str],
) -> dict[str, str]:
    """Build per-repo failure messages for coding-agent retries from a rejected verdict."""
    failures: dict[str, str] = {}
    verdict_by_repo = {r.repo_full_name: r for r in verdict.repos}
    fallback_msg = _format_verdict_text(verdict)
    feedback = verdict.feedback_for_coding_agent.strip()

    for full_name in repo_full_names:
        repo_verdict = lookup_by_repo_name(verdict_by_repo, full_name)
        if repo_verdict is None:
            if not verdict.repos:
                failures[full_name] = fallback_msg
            continue
        if repo_verdict.passed:
            continue
        lines = _format_repo_verdict_lines(repo_verdict)
        if feedback:
            lines.append(feedback)
        failures[full_name] = "\n".join(lines) or fallback_msg

    if not failures:
        for full_name in repo_full_names:
            failures[full_name] = fallback_msg
    return failures


def format_feedback_verifier_rejection(verdict: VerificationVerdictReport) -> str:
    """Format a single-repo verifier rejection message for PR feedback retries."""
    lines = [
        line
        for repo_verdict in verdict.repos
        if not repo_verdict.passed
        for line in _format_repo_verdict_lines(repo_verdict)
    ]
    text = "\n".join(lines).strip()
    feedback = verdict.feedback_for_coding_agent.strip()
    if feedback:
        return f"{text}\n\n{feedback}".strip() if text else feedback
    return text or _format_verdict_text(verdict)


async def run_verification_audit(
    verifier: GooseTaskRunner,
    task_markdown: str,
) -> VerificationVerdictReport:
    """Run the Goose verification agent and load its fail-closed structured verdict."""
    await run_goose_step(verifier, task_markdown, agent_label="Verification agent")
    return load_verification_verdict()


class VerificationRunner(BoxGooseRunner):
    """
    Executes the Goose verification agent inside a read-only-repo `strands-agents/box`
    sandbox (`policies/verifier_profile.toml`) using `MODEL_REASONING`.
    """

    def __init__(self, *, profile_path: Path | None = None) -> None:
        super().__init__(
            profile_path=profile_path
            or (
                Path(__file__).resolve().parents[3]
                / "policies"
                / "verifier_profile.toml"
            ),
            model_tier=ModelTier.REASONING,
            stage="verifying_goose",
        )

    @override
    def _task_file(self) -> Path:
        return settings.global_verify_task_file

    @override
    def _before_run(self) -> None:
        clear_verification_artifacts()
