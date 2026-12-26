import asyncio
import contextlib
import logging
import os
import shutil
import stat
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

from runtime.config import ModelTier, settings
from runtime.infra.usage_tracker import (
    UsageTracker,
    extract_goose_usage_from_session_db,
    get_active_usage_tracker,
)
from runtime.pipeline.commit_message import clear_commit_messages_file
from runtime.pipeline.verifier import _subprocess_env, truncate_tail
from runtime.prompts.registry import PromptRegistry
from runtime.schemas.compliance import ImplementationSpec, ParsedCircular
from runtime.schemas.reports import CommandCheckResult
from runtime.schemas.temporal import ApplyPrFeedbackInput

logger = logging.getLogger(__name__)

_STRIPPED_ENV_PREFIXES = ("AWS_", "GITHUB_", "SANDBOX_API_JWT", "TEMPORAL_")
_MAX_FAILURE_DETAIL_CHARS = 1_800
_BOX_NOISE_PREFIXES = (
    "box: skipped tool ",
    "box: running profile ",
    "box: to reuse this box run:",
    "box: policy history:",
    "strands-box: note[",
)


def _strip_box_startup_notes(text: str) -> str:
    """Remove verbose `strands-box: note[...]` disclosures so real errors stay visible."""
    kept: list[str] = []
    skipping_indented = False
    for line in text.splitlines():
        if line.startswith(_BOX_NOISE_PREFIXES):
            skipping_indented = line.startswith("strands-box: note[")
            continue
        if skipping_indented and (not line.strip() or line.startswith("  ")):
            continue
        skipping_indented = False
        if line.strip():
            kept.append(line)
    return "\n".join(kept).strip()


def format_coding_agent_failure(result: CommandCheckResult) -> str:
    """
    Format a concise, tail-preserving failure message safe for Temporal's size limit
    by stripping noisy `strands-box: note[...]` blocks before truncating from the front.
    """
    cleaned_err = _strip_box_startup_notes(result.stderr)
    cleaned_out = _strip_box_startup_notes(result.stdout)
    detail = truncate_tail(
        cleaned_err or cleaned_out or result.stderr.strip() or result.stdout.strip(),
        _MAX_FAILURE_DETAIL_CHARS,
    )
    if detail:
        return f"Coding agent exited with code {result.exit_code}: {detail}"
    return f"Coding agent exited with code {result.exit_code} with no error output."


def _resolve_goose_openai_endpoint(gateway_url: str) -> tuple[str, str]:
    """Split an OpenAI-compatible gateway URL into Goose `OPENAI_HOST` and `OPENAI_BASE_PATH`."""
    parsed = urlparse(gateway_url)
    host = (
        f"{parsed.scheme}://{parsed.netloc}"
        if parsed.scheme and parsed.netloc
        else gateway_url
    )
    base_path = parsed.path.strip("/")
    if not base_path:
        return host, "v1/chat/completions"
    if base_path == "chat/completions" or base_path.endswith("/chat/completions"):
        return host, base_path
    return host, f"{base_path}/chat/completions"


def _repo_dir_name(full_name: str) -> str:
    return full_name.rsplit("/", maxsplit=1)[-1]


def _format_bullets(items: list[str], empty_label: str = "(none)") -> str:
    if not items:
        return empty_label
    return "\n".join(f"- {item}" for item in items)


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
        clause_lines = [
            f"- **{c.clause_id}** ({c.obligation_type}"
            + (f", effective {c.effective_date}" if c.effective_date else "")
            + f"): {c.title} — {c.summary}"
            for c in parsed.clauses
        ]
        clauses_text = "\n".join(clause_lines)
    else:
        clause_ids = sorted(
            {m.clause_id for m in spec.mappings}
            | {c for t in spec.repo_tasks for c in t.clause_references}
        )
        clauses_text = _format_bullets(clause_ids)

    mapping_lines: list[str] = []
    for m in spec.mappings:
        line = (
            f"- **[{m.clause_id}] `{m.bank_policy_ref}`**"
            + (f" [source: `{m.mcp_source}`]" if m.mcp_source else "")
            + f": Current: {m.current_rule_summary} -> Required: {m.required_change}"
        )
        if m.parameter_proposal is not None:
            p = m.parameter_proposal
            unit = f" {p.unit}" if p.unit else ""
            line += (
                f"\n  - Parameter delta: "
                f"`{p.parameter_key}` ({p.service_or_table or p.policy_id}): "
                f"`{p.current_value}{unit}` -> `{p.proposed_value}{unit}`"
            )
        mapping_lines.append(line)

    checks: list[str] = []
    for repo_name, cmds in commands_map.items():
        if cmds:
            for cmd in cmds:
                checks.append(f"[{_repo_dir_name(repo_name)}] `{' '.join(cmd)}`")
        else:
            checks.append(
                f"[{_repo_dir_name(repo_name)}] (none detected; repository checks skipped)"
            )
    if not checks:
        checks = [
            f"[{_repo_dir_name(t.repository_full_name)}] `{' '.join(cmd)}`"
            for t in spec.repo_tasks
            for cmd in t.check_commands
        ]

    failure_lines = [
        f"### {repo}\n{msg}" for repo, msg in sorted(failures.items()) if msg
    ]
    summary_parts = [spec.impact_analysis] if spec.impact_analysis else []
    for task in spec.repo_tasks:
        summary_parts.append(f"**{task.repository_full_name}**: {task.summary}")

    return template.render(
        circular_id=spec.circular_id,
        repository_full_name=repo_names,
        summary="\n\n".join(summary_parts) or "(see mapped obligations below)",
        clause_references=clauses_text,
        obligation_mappings="\n".join(mapping_lines) or "(none)",
        check_commands=_format_bullets(checks),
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
    repo_dir_name = _repo_dir_name(payload.repository_full_name)
    checks = [f"`{' '.join(cmd)}`" for cmd in (detected_commands or []) if cmd]
    verification_constraint = (
        "Update/add tests covering the feedback and ensure all verification commands pass."
        if checks
        else "Update/add tests covering the feedback if automated tests exist in the repository."
    )
    return template.render(
        circular_id=payload.circular_id,
        repository_full_name=payload.repository_full_name,
        repo_dir_name=repo_dir_name,
        pr_number=payload.pr_number,
        feedback=payload.feedback.strip(),
        check_commands=_format_bullets(
            checks, empty_label="(none detected; repository checks skipped)"
        ),
        previous_failures=previous_failures.strip() or "(none)",
        verification_constraint=verification_constraint,
    )


async def _kill_process(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    await proc.wait()


class CodingRunner:
    """
    Executes Goose inside `strands-agents/box` rooted at the global workspace
    (`/opt/circulex/workspace`) so it can see all target repositories together.
    """

    def __init__(self, *, profile_path: Path | None = None) -> None:
        self._profile_path = profile_path or (
            Path(__file__).resolve().parents[3] / "policies" / "profile.toml"
        )

    def _build_sandbox_env(self) -> dict[str, str]:
        stripped = {
            k: v
            for k, v in os.environ.items()
            if not any(k.startswith(prefix) for prefix in _STRIPPED_ENV_PREFIXES)
        }
        env = _subprocess_env(stripped)
        gateway_url, api_key = settings.resolve_ai_gateway_config()
        parsed_gateway = urlparse(gateway_url)
        model_id = settings.resolve_model_id(ModelTier.CODING)
        env.update(
            {
                "GOOSE_MODEL": model_id,
                "GOOSE_MODE": "auto",
                "GOOSE_DISABLE_KEYRING": "1",
                "GOOSE_PATH_ROOT": "/tmp/circulex-goose",
            }
        )
        if (
            parsed_gateway.hostname == "generativelanguage.googleapis.com"
            and "/openai" not in parsed_gateway.path
        ):
            env.update(
                {
                    "GOOSE_PROVIDER": "google",
                    "GOOGLE_API_KEY": api_key,
                }
            )
        else:
            openai_host, openai_base_path = _resolve_goose_openai_endpoint(gateway_url)
            env.update(
                {
                    "GOOSE_PROVIDER": "openai",
                    "OPENAI_API_KEY": api_key,
                    "OPENAI_BASE_URL": gateway_url,
                    "OPENAI_HOST": openai_host,
                    "OPENAI_BASE_PATH": openai_base_path,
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

    def _resolve_profile_path(self) -> Path:
        """
        Return a `box`-compatible `profile.toml` path owned by the current user
        with no group/world write bits (needed for Docker bind mounts on Windows).
        """
        profile_path = self._profile_path
        if not hasattr(os, "geteuid"):
            return profile_path

        uid = os.geteuid()
        policy_dir = profile_path.parent
        files = [p for p in policy_dir.iterdir() if p.is_file()]
        needs_staging = any(
            (st := f.stat()).st_uid != uid
            or bool(st.st_mode & (stat.S_IWGRP | stat.S_IWOTH))
            for f in files
        )
        if not needs_staging:
            return profile_path

        staged_dir = Path.home() / ".config" / "circulex-box-policies"
        staged_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(staged_dir, 0o700)
        for src in files:
            dst = staged_dir / src.name
            shutil.copyfile(src, dst)
            os.chmod(dst, 0o600)
        return staged_dir / profile_path.name

    async def run(
        self,
        task_markdown: str,
        *,
        timeout_seconds: float = 1800.0,
        usage_tracker: UsageTracker | None = None,
        stage: str = "coding_goose",
    ) -> CommandCheckResult:
        """Write `/opt/circulex/workspace/.circulex/task.md` and run Goose inside `box`."""
        task_file = await self.write_task_file(task_markdown)
        clear_commit_messages_file()
        rel_task = task_file.relative_to(settings.workspace_dir).as_posix()
        profile_path = await asyncio.to_thread(self._resolve_profile_path)
        session_name = f"circulex-{uuid4().hex[:12]}"
        env = self._build_sandbox_env()
        cmd = [
            "box",
            "run",
            "--no-banner",
            str(profile_path),
            "--",
            "run",
            "--name",
            session_name,
            "--with-builtin",
            "developer",
            "-i",
            rel_task,
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(settings.workspace_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=timeout_seconds
            )
            exit_code = proc.returncode if proc.returncode is not None else 1
            stdout = stdout_b.decode("utf-8", errors="replace")
            stderr = stderr_b.decode("utf-8", errors="replace")
        except TimeoutError:
            await _kill_process(proc)
            exit_code = 124
            stdout = ""
            stderr = f"Coding agent timed out after {timeout_seconds:.0f}s."
        except BaseException:
            await _kill_process(proc)
            raise
        finally:
            tracker = usage_tracker or get_active_usage_tracker()
            if tracker is not None:
                goose_root = Path(env.get("GOOSE_PATH_ROOT", "/tmp/circulex-goose"))
                tokens = await asyncio.to_thread(
                    extract_goose_usage_from_session_db,
                    goose_root,
                    session_name,
                )
                if tokens is not None:
                    in_tok, out_tok, total_tok = tokens
                    tracker.record_tokens(
                        stage=stage,
                        model_id=env.get("GOOSE_MODEL")
                        or settings.resolve_model_id(ModelTier.CODING),
                        provider=env.get("GOOSE_PROVIDER"),
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        total_tokens=total_tok,
                    )

        if exit_code != 0:
            logger.error(
                "Coding agent failed (exit=%s)\n--- stderr ---\n%s\n--- stdout ---\n%s",
                exit_code,
                stderr,
                stdout,
            )

        return CommandCheckResult(
            command=cmd,
            exit_code=exit_code,
            stdout=stdout[-12_000:],
            stderr=stderr[-12_000:],
        )
