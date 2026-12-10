from pathlib import Path

from runtime.pipeline.verifier import run_command_checked
from runtime.schemas.reports import CommandCheckResult


def detect_toolchain_commands(repo_dir: Path) -> list[list[str]]:
    """Detect `mise` and language dependency setup commands for a target bank repository."""
    commands: list[list[str]] = []
    if (repo_dir / ".mise.toml").exists() or (repo_dir / ".tool-versions").exists():
        commands.append(["mise", "trust"])
        commands.append(["mise", "install"])

    if (repo_dir / "uv.lock").exists() or (repo_dir / "pyproject.toml").exists():
        commands.append(["uv", "sync"])
    elif (repo_dir / "package-lock.json").exists():
        commands.append(["npm", "ci"])
    elif (repo_dir / "package.json").exists():
        commands.append(["npm", "install"])

    if (repo_dir / "go.mod").exists():
        commands.append(["go", "mod", "download"])

    return commands


async def prepare_repo_toolchain(
    repo_dir: Path,
    *,
    timeout_seconds: float = 600.0,
) -> list[CommandCheckResult]:
    """Install repo-specific runtimes (`mise`) and dependencies in the outer runtime."""
    results: list[CommandCheckResult] = []
    for cmd in detect_toolchain_commands(repo_dir):
        result = await run_command_checked(
            cmd, cwd=repo_dir, timeout_seconds=timeout_seconds
        )
        results.append(result)
        if not result.passed:
            raise RuntimeError(
                f"Toolchain setup failed ({' '.join(cmd)}): {result.stderr or result.stdout}"
            )
    return results
