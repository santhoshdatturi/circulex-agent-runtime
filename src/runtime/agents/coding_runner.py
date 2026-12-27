from pathlib import Path
from typing import override

from runtime.agents.box_runner import (
    BoxGooseRunner,
    format_goose_agent_failure,
    repo_dir_name,
    resolve_goose_openai_endpoint,
)
from runtime.config import ModelTier, settings
from runtime.prompts.formatting import (
    format_bullets,
    format_clauses_markdown,
    format_obligation_mappings_markdown,
)
from runtime.prompts.registry import PromptRegistry
from runtime.schemas.compliance import (
    DEFAULT_CIRCULAR_TITLE,
    ImplementationSpec,
    ParsedCircular,
)
from runtime.schemas.temporal import ApplyPrFeedbackInput

format_coding_agent_failure = format_goose_agent_failure
_resolve_goose_openai_endpoint = resolve_goose_openai_endpoint


def render_global_task_markdown(
    spec: ImplementationSpec,
    *,
    parsed: ParsedCircular | None = None,
    detected_commands: dict[str, list[list[str]]] | None = None,
    previous_failures: dict[str, str] | None = None,
    registry: PromptRegistry | None = None,
) -> str:
    """
    Render `/opt/circulex/workspace/.circulex/task.md` covering all target repositories
    together so Goose inspects each cloned repository directly using mapped policy deltas.
    """
    template = (registry or PromptRegistry()).load("coding_task")
    failures = previous_failures or {}
    commands_map = detected_commands or {}

    repo_order: list[str] = []
    for candidate in [
        *commands_map.keys(),
        *(t.repository_full_name for t in spec.repo_tasks),
    ]:
        if candidate and candidate not in repo_order:
            repo_order.append(candidate)
    repo_names = ", ".join(repo_order) or "(all workspace repositories)"

    if parsed is not None and parsed.clauses:
        clauses_text = format_clauses_markdown(parsed.clauses)
    else:
        clause_ids = sorted(
            {m.clause_id for m in spec.mappings}
            | {c for t in spec.repo_tasks for c in t.clause_references}
        )
        clauses_text = format_bullets(clause_ids)

    checks: list[str] = []
    for repo_name, cmds in commands_map.items():
        if cmds:
            for cmd in cmds:
                checks.append(f"[{repo_dir_name(repo_name)}] `{' '.join(cmd)}`")
        else:
            checks.append(
                f"[{repo_dir_name(repo_name)}] (none detected; repository checks skipped)"
            )
    if not checks:
        checks = [
            f"[{repo_dir_name(t.repository_full_name)}] `{' '.join(cmd)}`"
            for t in spec.repo_tasks
            for cmd in t.check_commands
        ]

    failure_lines = [
        f"### {repo}\n{msg}" for repo, msg in sorted(failures.items()) if msg
    ]
    summary_parts = [spec.impact_analysis] if spec.impact_analysis else []
    for task in spec.repo_tasks:
        summary_parts.append(f"**{task.repository_full_name}**: {task.summary}")

    circular_title = (
        parsed.display_title if parsed is not None else DEFAULT_CIRCULAR_TITLE
    )
    return template.render(
        circular_title=circular_title,
        repository_full_name=repo_names,
        summary="\n\n".join(summary_parts) or "(see mapped obligations below)",
        clause_references=clauses_text,
        obligation_mappings=format_obligation_mappings_markdown(
            spec.mappings, parameter_label="Parameter delta"
        ),
        check_commands=format_bullets(checks),
        previous_failures="\n\n".join(failure_lines) or "(none)",
    )


def render_feedback_task_markdown(
    payload: ApplyPrFeedbackInput,
    *,
    detected_commands: list[list[str]] | None = None,
    previous_failures: str = "",
    registry: PromptRegistry | None = None,
) -> str:
    """Render a focused PR review feedback task into `/opt/circulex/workspace/.circulex/task.md`."""
    template = (registry or PromptRegistry()).load("feedback_task")
    checks = [f"`{' '.join(cmd)}`" for cmd in (detected_commands or []) if cmd]
    verification_constraint = (
        "Update/add tests covering the feedback and ensure all verification commands pass."
        if checks
        else "Update/add tests covering the feedback if automated tests exist in the repository."
    )
    return template.render(
        repository_full_name=payload.repository_full_name,
        repo_dir_name=repo_dir_name(payload.repository_full_name),
        pr_number=payload.pr_number,
        feedback=payload.feedback.strip(),
        check_commands=format_bullets(
            checks, empty_label="(none detected; repository checks skipped)"
        ),
        previous_failures=previous_failures.strip() or "(none)",
        verification_constraint=verification_constraint,
    )


class CodingRunner(BoxGooseRunner):
    """
    Executes Goose inside `strands-agents/box` rooted at the global workspace
    (`/opt/circulex/workspace`) so it can see all target repositories together.
    """

    def __init__(self, *, profile_path: Path | None = None) -> None:
        super().__init__(
            profile_path=profile_path
            or (Path(__file__).resolve().parents[3] / "policies" / "profile.toml"),
            model_tier=ModelTier.CODING,
            stage="coding_goose",
        )

    @override
    def _task_file(self) -> Path:
        return settings.global_task_file
