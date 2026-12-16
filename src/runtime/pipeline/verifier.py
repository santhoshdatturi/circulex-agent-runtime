import asyncio
import inspect
import logging
import os
import time
from pathlib import Path

from runtime.infra.git_ops import GitOpsClient
from runtime.pipeline.check_detector import detect_default_check_commands
from runtime.schemas.compliance import normalize_command_argv
from runtime.schemas.reports import CommandCheckResult, VerificationResult

logger = logging.getLogger(__name__)
_MAX_OUTPUT_CHARS = 12_000
_MAX_FAILURE_OUTPUT_CHARS = 1_800
_SKIPPED_VERIFICATION_REASON = (
    "No automated test, typecheck, lint, or build checks found in repository; "
    "verification skipped."
)


def _subprocess_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Ensure `mise` shims and `~/.local/bin` are on `PATH` for toolchain/verifier subprocesses."""
    env = dict(os.environ if base_env is None else base_env)
    extra_dirs = [
        str(Path.home() / ".local" / "share" / "mise" / "shims"),
        str(Path.home() / ".local" / "bin"),
    ]
    current_path = env.get("PATH", "")
    parts = [p for p in current_path.split(os.pathsep) if p]
    for d in reversed(extra_dirs):
        if d not in parts:
            parts.insert(0, d)
    env["PATH"] = os.pathsep.join(parts)
    return env


def truncate_tail(text: str, max_chars: int = _MAX_OUTPUT_CHARS) -> str:
    """Preserve the trailing `max_chars` characters when command output exceeds the limit."""
    if len(text) <= max_chars:
        return text
    return f"...[truncated]...\n{text[-max_chars:]}"


def format_verification_failures(
    verification: VerificationResult,
    *,
    max_check_chars: int = _MAX_FAILURE_OUTPUT_CHARS,
) -> str:
    """Format failing verification checks with bounded tail output for retries and errors."""
    parts = [
        f"`{' '.join(check.command)}` (exit={check.exit_code}):\n"
        f"{truncate_tail((check.stderr or check.stdout or '').strip(), max_check_chars)}"
        for check in verification.checks
        if not check.passed
    ]
    return "\n\n".join(parts)


async def run_command_checked(
    command: list[str],
    *,
    cwd: Path,
    timeout_seconds: float = 600.0,
    env: dict[str, str] | None = None,
) -> CommandCheckResult:
    """Execute a command deterministically inside `cwd` and capture exit code/output."""
    normalized = normalize_command_argv(command)
    if not normalized:
        return CommandCheckResult(
            command=[],
            exit_code=127,
            stdout="",
            stderr="Empty command provided.",
        )

    started = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            *normalized,
            cwd=str(cwd),
            env=_subprocess_env(env),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        logger.warning("Failed to start command %r in %s: %s", normalized, cwd, exc)
        return CommandCheckResult(
            command=normalized,
            exit_code=127,
            stdout="",
            stderr=f"Failed to execute `{' '.join(normalized)}`: {exc}",
            duration_seconds=round(time.monotonic() - started, 3),
        )

    try:
        stdout_b, stderr_b = await asyncio.wait_for(
            proc.communicate(), timeout=timeout_seconds
        )
        exit_code = proc.returncode if proc.returncode is not None else 1
        stdout = truncate_tail(stdout_b.decode("utf-8", errors="replace"))
        stderr = truncate_tail(stderr_b.decode("utf-8", errors="replace"))
    except TimeoutError:
        proc.kill()
        await proc.wait()
        exit_code = 124
        stdout = ""
        stderr = (
            f"Command timed out after {timeout_seconds:.0f}s: {' '.join(normalized)}"
        )

    return CommandCheckResult(
        command=normalized,
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        duration_seconds=round(time.monotonic() - started, 3),
    )


async def verify_repository(
    repo_dir: Path,
    *,
    repo_full_name: str,
    git_ops: GitOpsClient,
    commands: list[list[str]] | None = None,
    timeout_seconds: float = 600.0,
) -> VerificationResult:
    """
    Deterministically execute repo verification commands and collect git diff details.
    When a repository defines zero runnable check scripts, verification is marked skipped
    and treated as non-blocking (`passed=True`, `status="skipped"`).
    """
    check_commands = (
        commands if commands is not None else detect_default_check_commands(repo_dir)
    )
    results: list[CommandCheckResult] = []
    for cmd in check_commands:
        result = await run_command_checked(
            cmd, cwd=repo_dir, timeout_seconds=timeout_seconds
        )
        results.append(result)

    changed = await git_ops.changed_files(repo_dir)
    diff_stat = await git_ops.diff_stat(repo_dir)
    diff_patch = ""
    diff_patch_fn = getattr(git_ops, "diff_patch", None)
    if changed and callable(diff_patch_fn):
        maybe_patch = diff_patch_fn(repo_dir)
        if inspect.isawaitable(maybe_patch):
            resolved_patch = await maybe_patch
            if isinstance(resolved_patch, str):
                diff_patch = resolved_patch

    if not results:
        return VerificationResult(
            repo_full_name=repo_full_name,
            passed=True,
            status="skipped",
            skipped_reason=_SKIPPED_VERIFICATION_REASON,
            checks=[],
            changed_files=changed,
            diff_stat=diff_stat,
            diff_patch=diff_patch,
        )

    passed = all(r.passed for r in results)
    return VerificationResult(
        repo_full_name=repo_full_name,
        passed=passed,
        status="passed" if passed else "failed",
        checks=results,
        changed_files=changed,
        diff_stat=diff_stat,
        diff_patch=diff_patch,
    )
