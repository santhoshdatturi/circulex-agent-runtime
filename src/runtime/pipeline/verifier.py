import asyncio
import logging
import os
import time
from pathlib import Path

from runtime.infra.git_ops import GitOpsClient
from runtime.schemas.compliance import normalize_command_argv
from runtime.schemas.reports import CommandCheckResult, VerificationResult

logger = logging.getLogger(__name__)
_MAX_OUTPUT_CHARS = 12_000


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


def _truncate_output(text: str) -> str:
    if len(text) <= _MAX_OUTPUT_CHARS:
        return text
    return f"...[truncated]...\n{text[-_MAX_OUTPUT_CHARS:]}"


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
        stdout = _truncate_output(stdout_b.decode("utf-8", errors="replace"))
        stderr = _truncate_output(stderr_b.decode("utf-8", errors="replace"))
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


def detect_default_check_commands(repo_dir: Path) -> list[list[str]]:
    """Infer standard test commands for a repository when none are explicitly configured."""
    commands: list[list[str]] = []
    if (repo_dir / "pyproject.toml").exists() or (repo_dir / "tests").is_dir():
        commands.append(["uv", "run", "pytest"])
    if (repo_dir / "pnpm-lock.yaml").exists():
        commands.append(["pnpm", "test"])
    elif (repo_dir / "yarn.lock").exists():
        commands.append(["yarn", "test"])
    elif (repo_dir / "package.json").exists():
        commands.append(["npm", "test"])
    if (repo_dir / "go.mod").exists():
        commands.append(["go", "test", "./..."])
    if (repo_dir / "pom.xml").exists():
        commands.append(["./mvnw" if (repo_dir / "mvnw").exists() else "mvn", "test"])
    if (repo_dir / "build.gradle").exists() or (repo_dir / "build.gradle.kts").exists():
        commands.append(
            ["./gradlew" if (repo_dir / "gradlew").exists() else "gradle", "test"]
        )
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
