import sys
from pathlib import Path

from runtime.infra.git_ops import GitOpsClient, run_git
from runtime.pipeline.toolchain import detect_toolchain_commands
from runtime.pipeline.verifier import detect_default_check_commands, verify_repository


def test_detect_toolchain_and_check_commands(tmp_path: Path) -> None:
    (tmp_path / ".mise.toml").write_text("[tools]\npython = '3.12'\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname = 'x'\n", encoding="utf-8"
    )

    assert detect_toolchain_commands(tmp_path) == [
        ["mise", "trust"],
        ["mise", "install"],
        ["uv", "sync"],
    ]
    assert detect_default_check_commands(tmp_path) == [["uv", "run", "pytest"]]


async def test_verify_repository_runs_commands_deterministically(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    repo_dir = workspace / "demo"
    repo_dir.mkdir(parents=True)
    await run_git(["init"], cwd=repo_dir)
    await run_git(["config", "user.name", "Test"], cwd=repo_dir)
    await run_git(["config", "user.email", "test@example.com"], cwd=repo_dir)
    (repo_dir / "app.py").write_text("x = 1\n", encoding="utf-8")
    await run_git(["add", "app.py"], cwd=repo_dir)
    await run_git(["commit", "-m", "init"], cwd=repo_dir)
    (repo_dir / "app.py").write_text("x = 2\n", encoding="utf-8")

    git_ops = GitOpsClient(workspace_dir=workspace)
    passed_res = await verify_repository(
        repo_dir,
        repo_full_name="bank-org/demo",
        git_ops=git_ops,
        commands=[[sys.executable, "-c", "print('ok')"]],
    )
    assert passed_res.passed is True
    assert passed_res.changed_files == ["app.py"]
    assert "ok" in passed_res.checks[0].stdout

    failed_res = await verify_repository(
        repo_dir,
        repo_full_name="bank-org/demo",
        git_ops=git_ops,
        commands=[[sys.executable, "-c", "import sys; sys.exit(2)"]],
    )
    assert failed_res.passed is False
    assert failed_res.checks[0].exit_code == 2
