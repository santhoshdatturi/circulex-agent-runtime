import shutil
from pathlib import Path

from runtime.pipeline.verifier import _subprocess_env, run_command_checked
from runtime.schemas.reports import CommandCheckResult


def _ensure_mise_tool(
    commands: list[list[str]],
    *,
    binary: str,
    mise_spec: str,
    tool_path: str,
    has_mise_config: bool,
) -> None:
    if not has_mise_config and shutil.which(binary, path=tool_path) is None:
        commands.append(["mise", "use", "--global", mise_spec])


def detect_toolchain_commands(repo_dir: Path) -> list[list[str]]:
    """Detect `mise` and language dependency setup commands for a target bank repository."""
    commands: list[list[str]] = []
    has_mise_config = (repo_dir / ".mise.toml").exists() or (
        repo_dir / ".tool-versions"
    ).exists()
    if has_mise_config:
        commands.append(["mise", "trust"])
        commands.append(["mise", "install"])

    tool_path = _subprocess_env().get("PATH", "")

    if (repo_dir / "uv.lock").exists() or (repo_dir / "pyproject.toml").exists():
        commands.append(["uv", "sync"])

    if (repo_dir / "pnpm-lock.yaml").exists():
        _ensure_mise_tool(
            commands,
            binary="node",
            mise_spec="node@lts",
            tool_path=tool_path,
            has_mise_config=has_mise_config,
        )
        if shutil.which("pnpm", path=tool_path) is None:
            commands.append(["corepack", "enable"])
        commands.append(["pnpm", "install", "--frozen-lockfile"])
    elif (repo_dir / "yarn.lock").exists():
        _ensure_mise_tool(
            commands,
            binary="node",
            mise_spec="node@lts",
            tool_path=tool_path,
            has_mise_config=has_mise_config,
        )
        if shutil.which("yarn", path=tool_path) is None:
            commands.append(["corepack", "enable"])
        commands.append(["yarn", "install", "--frozen-lockfile"])
    elif (repo_dir / "package-lock.json").exists() or (
        repo_dir / "package.json"
    ).exists():
        _ensure_mise_tool(
            commands,
            binary="npm",
            mise_spec="node@lts",
            tool_path=tool_path,
            has_mise_config=has_mise_config,
        )
        commands.append(
            ["npm", "ci"]
            if (repo_dir / "package-lock.json").exists()
            else ["npm", "install"]
        )

    if (repo_dir / "go.mod").exists():
        _ensure_mise_tool(
            commands,
            binary="go",
            mise_spec="go@latest",
            tool_path=tool_path,
            has_mise_config=has_mise_config,
        )
        commands.append(["go", "mod", "download"])

    has_pom = (repo_dir / "pom.xml").exists()
    has_gradle = (repo_dir / "build.gradle").exists() or (
        repo_dir / "build.gradle.kts"
    ).exists()
    if has_pom or has_gradle:
        _ensure_mise_tool(
            commands,
            binary="java",
            mise_spec="java@temurin-21",
            tool_path=tool_path,
            has_mise_config=has_mise_config,
        )
    if has_pom:
        if (repo_dir / "mvnw").exists():
            commands.append(["./mvnw", "dependency:go-offline"])
        else:
            _ensure_mise_tool(
                commands,
                binary="mvn",
                mise_spec="maven@latest",
                tool_path=tool_path,
                has_mise_config=has_mise_config,
            )
            commands.append(["mvn", "dependency:go-offline"])
    if has_gradle:
        if (repo_dir / "gradlew").exists():
            commands.append(["./gradlew", "testClasses"])
        else:
            _ensure_mise_tool(
                commands,
                binary="gradle",
                mise_spec="gradle@latest",
                tool_path=tool_path,
                has_mise_config=has_mise_config,
            )
            commands.append(["gradle", "testClasses"])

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
