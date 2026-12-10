import asyncio
import os
from pathlib import Path

from runtime.config import ModelTier, settings
from runtime.prompts.registry import PromptRegistry
from runtime.schemas.compliance import ImplementationSpec
from runtime.schemas.reports import CommandCheckResult
from runtime.schemas.temporal import ApplyPrFeedbackInput

_STRIPPED_ENV_PREFIXES = ("AWS_", "GITHUB_", "SANDBOX_API_JWT", "TEMPORAL_")


def _repo_dir_name(full_name: str) -> str:
    return full_name.rsplit("/", maxsplit=1)[-1]


def _format_bullets(items: list[str], empty_label: str = "(none)") -> str:
    if not items:
        return empty_label
    return "\n".join(f"- {item}" for item in items)


def render_global_task_markdown(
    spec: ImplementationSpec,
    *,
    previous_failures: dict[str, str] | None = None,
    registry: PromptRegistry | None = None,
) -> str:
    """
    Render `/opt/circulex/workspace/.circulex/task.md` covering all target repositories
    together so Goose can inspect cross-repo relationships and edit across them.
    """
    template = (registry or PromptRegistry()).load("coding_task")
    failures = previous_failures or {}

    repo_names = ", ".join(t.repository_full_name for t in spec.repo_tasks) or "(none)"
    summaries = [f"**{t.repository_full_name}**: {t.summary}" for t in spec.repo_tasks]
    clauses = sorted(
        {c for t in spec.repo_tasks for c in t.clause_references}
        | {m.clause_id for m in spec.mappings}
    )
    target_files = [
        f"`{_repo_dir_name(t.repository_full_name)}/{f}`"
        for t in spec.repo_tasks
        for f in t.target_files
    ]
    steps = [
        f"[{_repo_dir_name(t.repository_full_name)}] {step}"
        for t in spec.repo_tasks
        for step in t.implementation_steps
    ]
    checks = [
        f"[{_repo_dir_name(t.repository_full_name)}] `{' '.join(cmd)}`"
        for t in spec.repo_tasks
        for cmd in t.check_commands
    ]
    failure_lines = [
        f"### {repo}\n{msg}" for repo, msg in sorted(failures.items()) if msg
    ]

    return template.render(
        circular_id=spec.circular_id,
        repository_full_name=repo_names,
        summary="\n".join(summaries) or spec.impact_analysis or "(see steps)",
        clause_references=_format_bullets(clauses),
        target_files=_format_bullets(target_files),
        implementation_steps=_format_bullets(steps),
        check_commands=_format_bullets(checks),
        previous_failures="\n\n".join(failure_lines) or "(none)",
    )


def render_feedback_task_markdown(payload: ApplyPrFeedbackInput) -> str:
    """Render a focused PR review feedback task into `/opt/circulex/workspace/.circulex/task.md`."""
    repo_dir_name = _repo_dir_name(payload.repository_full_name)
    return (
        f"# PR Review Feedback Task (`{payload.circular_id}`)\n\n"
        f"**Target Repository:** `{payload.repository_full_name}` (directory: `./{repo_dir_name}`)\n"
        f"**Pull Request:** #{payload.pr_number}\n\n"
        f"## Reviewer Feedback\n{payload.feedback}\n\n"
        "## Constraints\n"
        f"- Apply the requested changes in `./{repo_dir_name}` (using sibling repos read-only if needed).\n"
        "- Update/add tests covering the feedback.\n"
        "- Do NOT attempt to push or access external network services.\n"
    )


class CodingRunner:
    """
    Executes Goose inside `strands-agents/box` rooted at the global workspace
    (`/opt/circulex/workspace`) so it can see all target repositories together.
    """

    def __init__(self, *, policy_path: Path | None = None) -> None:
        self._policy_path = policy_path or (
            Path(__file__).resolve().parents[3] / "policies" / "dogwood.cedar"
        )

    def _build_sandbox_env(self) -> dict[str, str]:
        env = {
            k: v
            for k, v in os.environ.items()
            if not any(k.startswith(prefix) for prefix in _STRIPPED_ENV_PREFIXES)
        }
        api_key = settings.resolve_ai_gateway_api_key()
        model_id = settings.resolve_model_id(ModelTier.CODING)
        gateway_url = settings.AI_GATEWAY_URL.strip().rstrip("/")
        env.update(
            {
                "GOOSE_PROVIDER": "openai",
                "GOOSE_MODEL": model_id,
                "OPENAI_API_KEY": api_key,
                "OPENAI_BASE_URL": gateway_url,
            }
        )
        return env

    async def write_task_file(self, content: str) -> Path:
        task_file = settings.global_task_file

        def _write() -> None:
            task_file.parent.mkdir(parents=True, exist_ok=True)
            task_file.write_text(content, encoding="utf-8")

        await asyncio.to_thread(_write)
        return task_file

    async def run(
        self,
        task_markdown: str,
        *,
        timeout_seconds: float = 1800.0,
    ) -> CommandCheckResult:
        """Write `/opt/circulex/workspace/.circulex/task.md` and run `box run ... -- goose run`."""
        task_file = await self.write_task_file(task_markdown)
        rel_task = task_file.relative_to(settings.workspace_dir).as_posix()
        cmd = [
            "box",
            "run",
            "--policy",
            str(self._policy_path),
            "--",
            "goose",
            "run",
            "--no-session",
            "-i",
            rel_task,
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(settings.workspace_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._build_sandbox_env(),
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=timeout_seconds
            )
            exit_code = proc.returncode if proc.returncode is not None else 1
            stdout = stdout_b.decode("utf-8", errors="replace")
            stderr = stderr_b.decode("utf-8", errors="replace")
        except TimeoutError:
            proc.kill()
            await proc.wait()
            exit_code = 124
            stdout = ""
            stderr = f"Coding agent timed out after {timeout_seconds:.0f}s."

        return CommandCheckResult(
            command=cmd,
            exit_code=exit_code,
            stdout=stdout[-12_000:],
            stderr=stderr[-12_000:],
        )
