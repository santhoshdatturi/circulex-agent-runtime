import fnmatch
import json
import logging
import os
import re
import tomllib
from collections.abc import Iterable
from pathlib import Path

logger = logging.getLogger(__name__)

_NO_TEST_SPECIFIED_MARKER = "no test specified"
_MISE_VERIFY_TASKS = ("test", "typecheck", "lint", "check", "verify", "build")
_NODE_SCRIPT_CHECKS = ("typecheck", "lint", "check", "build")
_DEP_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_IGNORED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "vendor",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "dist",
        "build",
        "target",
        ".next",
        ".nuxt",
    }
)


def _iter_repo_files(root: Path, *, max_files: int = 5_000) -> Iterable[Path]:
    """Yield files under `root` while pruning vendor/build/VCS directories."""
    if not root.is_dir():
        return
    seen = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames if d not in _IGNORED_DIRS and not d.startswith(".git")
        ]
        base = Path(dirpath)
        for name in filenames:
            yield base / name
            seen += 1
            if seen >= max_files:
                return


def _has_matching_files(roots: Iterable[Path], patterns: tuple[str, ...]) -> bool:
    for root in roots:
        for file_path in _iter_repo_files(root):
            if any(fnmatch.fnmatch(file_path.name, pat) for pat in patterns):
                return True
    return False


def _normalize_pkg_name(raw: str) -> str:
    match = _DEP_NAME_RE.match(raw)
    if not match:
        return ""
    return match.group(1).lower().replace("_", "-")


def _extract_python_deps(data: dict[str, object]) -> set[str]:
    deps: set[str] = set()

    def _collect(entries: object) -> None:
        if isinstance(entries, list):
            for item in entries:
                if isinstance(item, str) and (name := _normalize_pkg_name(item)):
                    deps.add(name)
        elif isinstance(entries, dict):
            for key in entries:
                if isinstance(key, str) and (name := _normalize_pkg_name(key)):
                    deps.add(name)

    project = data.get("project")
    if isinstance(project, dict):
        _collect(project.get("dependencies"))
        opt_deps = project.get("optional-dependencies")
        if isinstance(opt_deps, dict):
            for group_entries in opt_deps.values():
                _collect(group_entries)

    dep_groups = data.get("dependency-groups")
    if isinstance(dep_groups, dict):
        for group_entries in dep_groups.values():
            _collect(group_entries)

    tool = data.get("tool")
    if isinstance(tool, dict):
        uv_cfg = tool.get("uv")
        if isinstance(uv_cfg, dict):
            _collect(uv_cfg.get("dev-dependencies"))
        poetry_cfg = tool.get("poetry")
        if isinstance(poetry_cfg, dict):
            _collect(poetry_cfg.get("dependencies"))
            groups = poetry_cfg.get("group")
            if isinstance(groups, dict):
                for grp in groups.values():
                    if isinstance(grp, dict):
                        _collect(grp.get("dependencies"))

    return deps


def _detect_mise_task_commands(repo_dir: Path) -> list[list[str]]:
    """Detect verification tasks explicitly declared in `.mise.toml` `[tasks]`."""
    mise_toml = repo_dir / ".mise.toml"
    if not mise_toml.is_file():
        return []
    try:
        data = tomllib.loads(mise_toml.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        logger.warning("Unable to parse %s: %s", mise_toml, exc)
        return []

    tasks = data.get("tasks")
    if not isinstance(tasks, dict):
        return []
    return [["mise", "run", name] for name in _MISE_VERIFY_TASKS if name in tasks]


def _detect_python_check_commands(repo_dir: Path) -> list[list[str]]:
    """
    Detect Python checks supported by our `uv`/Python runtime (`pytest`, `unittest`,
    `ruff`, `ty`, `mypy`), avoiding false positives on non-Python `tests/` folders
    or empty test directories.
    """
    pyproject = repo_dir / "pyproject.toml"
    has_python_manifest = (
        pyproject.is_file()
        or (repo_dir / "uv.lock").is_file()
        or (repo_dir / "setup.py").is_file()
        or (repo_dir / "requirements.txt").is_file()
    )

    data: dict[str, object] = {}
    if pyproject.is_file():
        try:
            loaded = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, tomllib.TOMLDecodeError) as exc:
            logger.warning("Unable to parse %s: %s", pyproject, exc)

    deps = _extract_python_deps(data)
    tool_cfg = data.get("tool")
    tools = {k.lower() for k in tool_cfg} if isinstance(tool_cfg, dict) else set()

    configured_testpaths: list[Path] = []
    if isinstance(tool_cfg, dict):
        pytest_cfg = tool_cfg.get("pytest")
        if isinstance(pytest_cfg, dict):
            ini_opts = pytest_cfg.get("ini_options")
            raw_paths = (
                ini_opts.get("testpaths")
                if isinstance(ini_opts, dict)
                else pytest_cfg.get("testpaths")
            )
            if isinstance(raw_paths, list):
                configured_testpaths.extend(
                    repo_dir / str(p) for p in raw_paths if isinstance(p, str)
                )

    test_roots = [
        repo_dir,
        repo_dir / "tests",
        repo_dir / "test",
        *configured_testpaths,
    ]
    has_py_test_files = _has_matching_files(test_roots, ("test_*.py", "*_test.py"))
    if not has_python_manifest and not has_py_test_files:
        return []

    has_pytest_signal = (
        (repo_dir / "pytest.ini").is_file()
        or (repo_dir / "conftest.py").is_file()
        or "pytest" in deps
        or "pytest" in tools
        or bool(configured_testpaths)
    )

    commands: list[list[str]] = []
    has_uv_project = pyproject.is_file() or (repo_dir / "uv.lock").is_file()

    if has_py_test_files and has_pytest_signal:
        commands.append(
            ["uv", "run", "pytest"]
            if has_uv_project
            else ["uv", "run", "--with", "pytest", "pytest"]
        )
    elif has_py_test_files:
        commands.append(
            ["uv", "run", "python", "-m", "unittest", "discover"]
            if has_uv_project
            else ["python3", "-m", "unittest", "discover"]
        )

    if has_uv_project:
        if "ruff" in deps or "ruff" in tools:
            commands.append(["uv", "run", "ruff", "check", "."])
        if "ty" in deps or "ty" in tools:
            commands.append(["uv", "run", "ty", "check"])
        if "mypy" in deps or "mypy" in tools:
            commands.append(["uv", "run", "mypy", "."])

    return commands


def _is_placeholder_node_test(script_body: str) -> bool:
    lowered = script_body.strip().lower()
    if not lowered:
        return True
    if _NO_TEST_SPECIFIED_MARKER in lowered:
        return True
    return lowered.startswith("echo ") and "exit " in lowered


def _detect_node_check_commands(repo_dir: Path) -> list[list[str]]:
    """
    Detect runnable JavaScript/TypeScript verification scripts directly from
    `package.json["scripts"]` (matching `mise node@lts` + `npm`/`pnpm`/`yarn`).
    """
    package_json = repo_dir / "package.json"
    if not package_json.is_file():
        return []

    try:
        data = json.loads(package_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Unable to parse %s: %s", package_json, exc)
        return []

    if not isinstance(data, dict):
        return []
    scripts = data.get("scripts")
    if not isinstance(scripts, dict):
        return []

    pkg_mgr_field = str(data.get("packageManager") or "").strip().lower()
    if (repo_dir / "pnpm-lock.yaml").exists() or pkg_mgr_field.startswith("pnpm@"):
        pm = "pnpm"
    elif (repo_dir / "yarn.lock").exists() or pkg_mgr_field.startswith("yarn@"):
        pm = "yarn"
    else:
        pm = "npm"

    commands: list[list[str]] = []
    raw_test = str(scripts.get("test") or "").strip()
    if raw_test and not _is_placeholder_node_test(raw_test):
        commands.append([pm, "test"])

    for script_name in _NODE_SCRIPT_CHECKS:
        raw_script = str(scripts.get(script_name) or "").strip()
        if raw_script:
            commands.append([pm, "run", script_name])

    return commands


def _detect_go_check_commands(repo_dir: Path) -> list[list[str]]:
    """Detect Go verification checks supported by `mise go@latest`."""
    if not (repo_dir / "go.mod").is_file():
        return []
    if not _has_matching_files((repo_dir,), ("*.go",)):
        return []
    return [["go", "vet", "./..."], ["go", "test", "./..."]]


def _detect_jvm_check_commands(repo_dir: Path) -> list[list[str]]:
    """Detect Maven/Gradle checks supported by `mise java@temurin-21` / `maven` / `gradle`."""
    commands: list[list[str]] = []
    if (repo_dir / "pom.xml").is_file():
        commands.append(["./mvnw" if (repo_dir / "mvnw").is_file() else "mvn", "test"])
    if (repo_dir / "build.gradle").is_file() or (
        repo_dir / "build.gradle.kts"
    ).is_file():
        commands.append(
            ["./gradlew" if (repo_dir / "gradlew").is_file() else "gradle", "test"]
        )
    return commands


def detect_default_check_commands(repo_dir: Path) -> list[list[str]]:
    """
    Infer runnable verification commands strictly for toolchains supported by
    `mise` and `toolchain.py` (`.mise.toml` tasks, Python/`uv`, Node, Go, Java Maven/Gradle).
    """
    mise_tasks = _detect_mise_task_commands(repo_dir)
    if mise_tasks:
        return mise_tasks

    candidates: list[list[str]] = []
    candidates.extend(_detect_python_check_commands(repo_dir))
    candidates.extend(_detect_node_check_commands(repo_dir))
    candidates.extend(_detect_go_check_commands(repo_dir))
    candidates.extend(_detect_jvm_check_commands(repo_dir))

    deduped: list[list[str]] = []
    seen: set[tuple[str, ...]] = set()
    for cmd in candidates:
        key = tuple(cmd)
        if key not in seen:
            seen.add(key)
            deduped.append(cmd)
    return deduped
