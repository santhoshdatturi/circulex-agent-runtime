import shutil
import sys
from pathlib import Path

import pytest

from runtime.infra.git_ops import GitOpsClient, run_git
from runtime.pipeline.check_detector import detect_default_check_commands
from runtime.pipeline.toolchain import detect_toolchain_commands
from runtime.pipeline.verifier import run_command_checked, verify_repository


def test_detect_toolchain_and_check_commands(tmp_path: Path) -> None:
    (tmp_path / ".mise.toml").write_text("[tools]\npython = '3.12'\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\ndependencies = ["pytest"]\n', encoding="utf-8"
    )

    assert detect_toolchain_commands(tmp_path) == [
        ["mise", "trust"],
        ["mise", "install"],
        ["uv", "sync"],
    ]
    assert detect_default_check_commands(tmp_path) == []

    (tmp_path / "tests").mkdir()
    assert detect_default_check_commands(tmp_path) == []

    (tmp_path / "tests" / "test_sample.py").write_text("def test_ok(): pass\n", "utf-8")
    assert detect_default_check_commands(tmp_path) == [["uv", "run", "pytest"]]


def test_detect_toolchain_installs_node_via_mise_when_npm_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
    (tmp_path / "package-lock.json").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(shutil, "which", lambda *_args, **_kwargs: None)

    assert detect_toolchain_commands(tmp_path) == [
        ["mise", "use", "--global", "node@lts"],
        ["npm", "ci"],
    ]


def test_detect_toolchain_and_checks_for_java_and_pnpm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda *_args, **_kwargs: None)

    maven_dir = tmp_path / "maven-svc"
    maven_dir.mkdir()
    (maven_dir / "pom.xml").write_text("<project/>\n", encoding="utf-8")
    (maven_dir / "mvnw").write_text("#!/bin/sh\n", encoding="utf-8")
    assert detect_toolchain_commands(maven_dir) == [
        ["mise", "use", "--global", "java@temurin-21"],
        ["./mvnw", "dependency:go-offline"],
    ]
    assert detect_default_check_commands(maven_dir) == [["./mvnw", "test"]]

    gradle_dir = tmp_path / "gradle-svc"
    gradle_dir.mkdir()
    (gradle_dir / "build.gradle.kts").write_text("// kts\n", encoding="utf-8")
    assert detect_toolchain_commands(gradle_dir) == [
        ["mise", "use", "--global", "java@temurin-21"],
        ["mise", "use", "--global", "gradle@latest"],
        ["gradle", "testClasses"],
    ]
    assert detect_default_check_commands(gradle_dir) == [["gradle", "test"]]

    pnpm_dir = tmp_path / "pnpm-web"
    pnpm_dir.mkdir()
    (pnpm_dir / "package.json").write_text(
        '{"name":"web","scripts":{"test":"vitest run"}}\n', encoding="utf-8"
    )
    (pnpm_dir / "pnpm-lock.yaml").write_text(
        "lockfileVersion: '9.0'\n", encoding="utf-8"
    )
    assert detect_toolchain_commands(pnpm_dir) == [
        ["mise", "use", "--global", "node@lts"],
        ["corepack", "enable"],
        ["pnpm", "install", "--frozen-lockfile"],
    ]
    assert detect_default_check_commands(pnpm_dir) == [["pnpm", "test"]]


def test_detect_default_check_commands_inspects_package_json_scripts(
    tmp_path: Path,
) -> None:
    scriptless = tmp_path / "todoer-no-scripts"
    scriptless.mkdir()
    (scriptless / "package.json").write_text(
        '{"name":"todoer","scripts":{"dev":"vite","preview":"vite preview"}}\n',
        encoding="utf-8",
    )
    assert detect_default_check_commands(scriptless) == []

    npm_stub = tmp_path / "npm-init-stub"
    npm_stub.mkdir()
    (npm_stub / "package.json").write_text(
        '{"name":"stub","scripts":{"test":"echo \\"Error: no test specified\\" && exit 1"}}\n',
        encoding="utf-8",
    )
    assert detect_default_check_commands(npm_stub) == []

    lint_and_build = tmp_path / "lint-build-only"
    lint_and_build.mkdir()
    (lint_and_build / "package.json").write_text(
        '{"name":"web","scripts":{"lint":"eslint .","build":"vite build"}}\n',
        encoding="utf-8",
    )
    assert detect_default_check_commands(lint_and_build) == [
        ["npm", "run", "lint"],
        ["npm", "run", "build"],
    ]


def test_detect_default_check_commands_across_mise_supported_toolchains(
    tmp_path: Path,
) -> None:
    py_tools = tmp_path / "py-tools"
    py_tools.mkdir()
    (py_tools / "pyproject.toml").write_text(
        '[project]\nname = "svc"\ndependencies = ["pytest>=8.0", "ruff"]\n'
        "[tool.ty.environment]\npython-version = '3.12'\n",
        encoding="utf-8",
    )
    (py_tools / "tests").mkdir()
    (py_tools / "tests" / "test_svc.py").write_text("def test_svc(): pass\n", "utf-8")
    assert detect_default_check_commands(py_tools) == [
        ["uv", "run", "pytest"],
        ["uv", "run", "ruff", "check", "."],
        ["uv", "run", "ty", "check"],
    ]

    js_with_tests_dir = tmp_path / "js-tests-dir"
    js_with_tests_dir.mkdir()
    (js_with_tests_dir / "package.json").write_text(
        '{"name":"todoer","packageManager":"pnpm@9.0.0","scripts":{"lint":"eslint ."}}\n',
        "utf-8",
    )
    (js_with_tests_dir / "tests").mkdir()
    (js_with_tests_dir / "tests" / "todo.test.js").write_text("// js test\n", "utf-8")
    assert detect_default_check_commands(js_with_tests_dir) == [["pnpm", "run", "lint"]]

    py_unittest = tmp_path / "py-unittest"
    py_unittest.mkdir()
    (py_unittest / "pyproject.toml").write_text('[project]\nname = "u"\n', "utf-8")
    (py_unittest / "test_rules.py").write_text("import unittest\n", "utf-8")
    assert detect_default_check_commands(py_unittest) == [
        ["uv", "run", "python", "-m", "unittest", "discover"]
    ]

    go_vendor_only = tmp_path / "go-vendor-only"
    go_vendor_only.mkdir()
    (go_vendor_only / "go.mod").write_text("module example.com/vendoronly\n", "utf-8")
    (go_vendor_only / "vendor").mkdir()
    (go_vendor_only / "vendor" / "dep.go").write_text("package dep\n", "utf-8")
    assert detect_default_check_commands(go_vendor_only) == []

    go_svc = tmp_path / "go-svc"
    go_svc.mkdir()
    (go_svc / "go.mod").write_text("module example.com/aml\n", "utf-8")
    assert detect_default_check_commands(go_svc) == []
    (go_svc / "main.go").write_text("package main\nfunc main() {}\n", "utf-8")
    assert detect_default_check_commands(go_svc) == [
        ["go", "vet", "./..."],
        ["go", "test", "./..."],
    ]

    mise_tasks = tmp_path / "mise-tasks"
    mise_tasks.mkdir()
    (mise_tasks / ".mise.toml").write_text(
        '[tools]\ngo = "latest"\n\n[tasks]\nlint = "golangci-lint run"\ntest = "go test ./..."\n',
        "utf-8",
    )
    assert detect_default_check_commands(mise_tasks) == [
        ["mise", "run", "test"],
        ["mise", "run", "lint"],
    ]


async def test_verify_repository_skips_cleanly_when_no_scripts_exist(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    repo_dir = workspace / "todoer"
    repo_dir.mkdir(parents=True)
    await run_git(["init"], cwd=repo_dir)
    await run_git(["config", "user.name", "Test"], cwd=repo_dir)
    await run_git(["config", "user.email", "test@example.com"], cwd=repo_dir)
    (repo_dir / "package.json").write_text(
        '{"name":"todoer","scripts":{"start":"node index.js"}}\n',
        encoding="utf-8",
    )
    await run_git(["add", "package.json"], cwd=repo_dir)
    await run_git(["commit", "-m", "init"], cwd=repo_dir)
    (repo_dir / "index.js").write_text(
        "export const MAX_DAYS = 90;\n", encoding="utf-8"
    )

    git_ops = GitOpsClient(workspace_dir=workspace)
    ver = await verify_repository(
        repo_dir,
        repo_full_name="santhoshdatturi/todoer",
        git_ops=git_ops,
    )
    assert ver.passed is True
    assert ver.status == "skipped"
    assert ver.checks == []
    assert ver.skipped_reason is not None
    assert ver.changed_files == ["index.js"]
    assert "MAX_DAYS = 90" in ver.diff_patch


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


async def test_run_command_checked_splits_unsplit_cmd_and_handles_missing_binary(
    tmp_path: Path,
) -> None:
    split_res = await run_command_checked(
        [f"{Path(sys.executable).as_posix()} -c \"print('split-ok')\""],
        cwd=tmp_path,
    )
    assert split_res.passed is True
    assert "split-ok" in split_res.stdout

    missing_res = await run_command_checked(
        ["definitely-missing-circulex-binary-xyz", "--version"],
        cwd=tmp_path,
    )
    assert missing_res.passed is False
    assert missing_res.exit_code == 127
    assert "Failed to execute" in missing_res.stderr

    empty_res = await run_command_checked([], cwd=tmp_path)
    assert empty_res.passed is False
    assert empty_res.exit_code == 127
