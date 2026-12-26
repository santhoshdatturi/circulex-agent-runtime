from pathlib import Path

import pytest

from runtime.infra.git_ops import (
    GitCommandError,
    GitOpsClient,
    _ensure_circulex_excluded,
    run_git,
)


async def test_git_ops_excludes_circulex_and_pushes_to_remote(tmp_path: Path) -> None:
    bare_remote = tmp_path / "remote.git"
    await run_git(["init", "--bare", str(bare_remote)])

    seed_dir = tmp_path / "seed"
    await run_git(["clone", str(bare_remote), str(seed_dir)])
    await run_git(["config", "user.name", "Seed"], cwd=seed_dir)
    await run_git(["config", "user.email", "seed@example.com"], cwd=seed_dir)
    (seed_dir / "README.md").write_text("init\n", encoding="utf-8")
    await run_git(["add", "README.md"], cwd=seed_dir)
    await run_git(["commit", "-m", "init"], cwd=seed_dir)
    await run_git(["push", "origin", "HEAD:refs/heads/main"], cwd=seed_dir)

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    repo_dir = workspace / "core-rules"
    await run_git(["clone", str(bare_remote), str(repo_dir)])
    await run_git(["checkout", "-B", "circulex/circ-1"], cwd=repo_dir)
    await run_git(["config", "user.name", "Circulex Bot"], cwd=repo_dir)
    await run_git(["config", "user.email", "bot@circulex.ai"], cwd=repo_dir)
    await _ensure_circulex_excluded(repo_dir)

    # Write both a real code change and `.circulex/task.md`
    (repo_dir / ".circulex").mkdir()
    (repo_dir / ".circulex" / "task.md").write_text("secret task", encoding="utf-8")
    (repo_dir / "rule.py").write_text("LIMIT = 100\n", encoding="utf-8")

    git_ops = GitOpsClient(workspace_dir=workspace)
    changed = await git_ops.changed_files(repo_dir)
    assert changed == ["rule.py"]

    pushed = await git_ops.commit_and_push(
        repo_dir,
        branch_name="circulex/circ-1",
        message="feat(limits): update limit\n\nLower LIMIT to 100 per Clause 3.1.",
        token="ghs_test_secret",
    )
    assert pushed is True

    commit_body = await run_git(["log", "-1", "--format=%B"], cwd=repo_dir)
    assert (
        "feat(limits): update limit\n\nLower LIMIT to 100 per Clause 3.1."
        in commit_body
    )

    # Verify `.circulex/task.md` was NOT committed to the branch
    committed_files = await run_git(
        ["ls-tree", "-r", "--name-only", "HEAD"], cwd=repo_dir
    )
    assert "rule.py" in committed_files.splitlines()
    assert ".circulex/task.md" not in committed_files.splitlines()

    # Verify token is redacted if git fails
    with pytest.raises(GitCommandError) as exc_info:
        await run_git(
            ["push", "origin", "nonexistent-ref"],
            cwd=repo_dir,
            token="ghs_super_secret",
        )
    assert "ghs_super_secret" not in str(exc_info.value)

    # Verify reset_working_tree and clone_or_checkout discard dirty changes while preserving `.circulex/`
    (repo_dir / "rule.py").write_text("LIMIT = 999\n", encoding="utf-8")
    (repo_dir / "stray_file.py").write_text("oops\n", encoding="utf-8")
    await git_ops.reset_working_tree(repo_dir)
    assert (repo_dir / "rule.py").read_text(encoding="utf-8") == "LIMIT = 100\n"
    assert not (repo_dir / "stray_file.py").exists()
    assert (repo_dir / ".circulex" / "task.md").read_text(
        encoding="utf-8"
    ) == "secret task"

    # Simulate dirty state on an existing clone before a retry checkout via clone_or_checkout
    (repo_dir / "rule.py").write_text("LIMIT = 777\n", encoding="utf-8")
    (repo_dir / "retry_stray.py").write_text("leftover\n", encoding="utf-8")
    await run_git(
        [
            "config",
            f"url.{bare_remote.as_uri()}.insteadOf",
            "https://github.com/org/core-rules.git",
        ],
        cwd=repo_dir,
    )
    await git_ops.clone_or_checkout(
        full_name="org/core-rules",
        default_branch="main",
        branch_name="circulex/circ-1",
        token="ghs_retry",
    )
    assert (repo_dir / "rule.py").read_text(encoding="utf-8") == "LIMIT = 100\n"
    assert not (repo_dir / "retry_stray.py").exists()
    assert (repo_dir / ".circulex" / "task.md").read_text(
        encoding="utf-8"
    ) == "secret task"
