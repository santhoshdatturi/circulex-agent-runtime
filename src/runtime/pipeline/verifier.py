import asyncio
import time
from pathlib import Path

from runtime.infra.git_ops import GitOpsClient
from runtime.schemas.reports import CommandCheckResult, VerificationResult

_MAX_OUTPUT_CHARS = 12_000


def _truncate_output(text: str) -> str:
    if len(text) <= _MAX_OUTPUT_CHARS:
        return text
    return f"...[truncated]...\n{text[-_MAX_OUTPUT_CHARS:]}"


async def run_command_checked(
    command: list[str],
    *,
    cwd: Path,
    timeout_seconds: float = 600.0,
) -> CommandCheckResult:
    """Execute a command deterministically inside `cwd` and capture exit code/output."""
    started = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *command,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(
            proc.communicate(), timeout=timeout_seconds
        )
        exit_code = proc.returncode if proc.returncode is not None else 1
        stdout = _truncate_output(stdout_b.decode("utf-8", errors="replace"))
        stderr = _truncate_output(stderr_b.decode("utf-8", errors="replace"))
    except TimeoutError:
        proc.kill()
        await proc.wait()
        exit_code = 124
        stdout = ""
        stderr = f"Command timed out after {timeout_seconds:.0f}s: {' '.join(command)}"

    return CommandCheckResult(
        command=command,
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        duration_seconds=round(time.monotonic() - started, 3),
    )


def detect_default_check_commands(repo_dir: Path) -> list[list[str]]:
    """Infer standard test commands for a repository when none are explicitly configured."""
    commands: list[list[str]] = []
    if (repo_dir / "pyproject.toml").exists() or (repo_dir / "tests").is_dir():
        commands.append(["uv", "run", "pytest"])
    if (repo_dir / "package.json").exists():
        commands.append(["npm", "test"])
    if (repo_dir / "go.mod").exists():
        commands.append(["go", "test", "./..."])
    return commands


async def verify_repository(
    repo_dir: Path,
    *,
    repo_full_name: str,
    git_ops: GitOpsClient,
    commands: list[list[str]] | None = None,
    timeout_seconds: float = 600.0,
) -> VerificationResult:
    """
    Deterministically execute repo test/backtest commands and collect git diff summary.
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
    passed = bool(results) and all(r.passed for r in results)

    return VerificationResult(
        repo_full_name=repo_full_name,
        passed=passed,
        checks=results,
        changed_files=changed,
        diff_stat=diff_stat,
    )
