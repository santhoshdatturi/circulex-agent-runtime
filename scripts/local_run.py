"""
Local entrypoint to test the full Circulex agent pipeline without Temporal, EC2,
S3, or GitHub.

Usage:
    uv run python scripts/local_run.py
    uv run python scripts/local_run.py --coding-mode mock
    uv run python scripts/local_run.py --circular path/to/circular.pdf --repo path/to/repo1
"""

import argparse
import asyncio
import contextlib
import json
import os
import shutil
import socket
import stat
import sys
import threading
from collections.abc import AsyncGenerator, Awaitable, Callable
from pathlib import Path
from typing import override
from unittest.mock import patch

import uvicorn
from mcp.server.mcpserver import MCPServer
from strands import Agent, tool

from runtime.agents.coding_runner import CodingRunner
from runtime.agents.model_factory import build_model
from runtime.agents.verification_runner import (
    VerificationRunner,
    clear_verification_artifacts,
    load_repo_pr_comment_markdown,
    load_repo_pr_markdown,
    load_verification_verdict,
)
from runtime.config import ModelTier, settings
from runtime.infra.backend_client import BackendSandboxClient
from runtime.infra.git_ops import (
    GitOpsClient,
    _ensure_circulex_excluded,
    build_commit_args,
    run_git,
)
from runtime.infra.github_pr import GitHubPrClient
from runtime.infra.usage_tracker import UsageTracker
from runtime.pipeline import compliance_pipeline as cp_module
from runtime.pipeline.commit_message import load_commit_messages
from runtime.pipeline.verifier import run_command_checked, verify_repository
from runtime.schemas.reports import BankComplianceReport, CommandCheckResult
from runtime.schemas.temporal import (
    RunCompliancePipelineInput,
    SandboxAiUsageItem,
    SandboxMcpServer,
    SandboxUsageIngestResponse,
    TargetRepositorySpec,
)

_SAMPLE_CIRCULAR = """# RBI Master Direction Update: Cash Transaction Reporting (2026)

## Clause 3.1: Cash Reporting Threshold
All regulated entities shall lower the single-transaction cash reporting threshold
from INR 100,000 to **INR 50,000** effective immediately.

| Rule Code | Previous Limit | Revised Limit | Currency |
| :--- | :--- | :--- | :--- |
| AML-CTR-01 | 100,000 | 50,000 | INR |

## Clause 3.2: Reporting Payload Field
Transaction reporting payloads must include `"threshold_currency": "INR"` alongside
the existing `"reporting_required"` flag.
"""

_SAMPLE_CORE_RULES_PY = """AML_CASH_LIMIT = 100_000


def requires_reporting(amount: int) -> bool:
    return amount >= AML_CASH_LIMIT
"""

_SAMPLE_CORE_RULES_TEST = """from rules import requires_reporting


def test_requires_reporting_threshold() -> None:
    assert requires_reporting(100_000) is True
    assert requires_reporting(40_000) is False
"""

_SAMPLE_REPORTING_PY = """def build_ctr_payload(amount: int, required: bool) -> dict[str, object]:
    return {
        "amount": amount,
        "reporting_required": required,
    }
"""

_SAMPLE_REPORTING_TEST = """from formatter import build_ctr_payload


def test_build_ctr_payload() -> None:
    payload = build_ctr_payload(60_000, True)
    assert payload["reporting_required"] is True
"""


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _ReadyUvicornServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, ready_event: threading.Event) -> None:
        super().__init__(config)
        self._ready_event = ready_event

    @override
    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        self._ready_event.set()


@contextlib.asynccontextmanager
async def _local_mcp_server() -> AsyncGenerator[SandboxMcpServer]:
    mcp = MCPServer("circulex-local-bank-mcp")

    @mcp.tool()
    def get_bank_policies() -> str:
        """Return current bank AML/KYC compliance policies."""
        return json.dumps(
            {
                "AML-CTR-01": {
                    "repository": "local-bank/core-rules",
                    "file": "rules.py",
                    "symbol": "AML_CASH_LIMIT",
                    "current_value": 100_000,
                },
                "CTR-PAYLOAD-01": {
                    "repository": "local-bank/reporting-svc",
                    "file": "formatter.py",
                    "symbol": "build_ctr_payload",
                    "fields": ["amount", "reporting_required"],
                },
            },
            indent=2,
        )

    @mcp.tool()
    def get_db_params() -> str:
        """Return compliance DB parameters."""
        return json.dumps(
            {"effective_immediately": True, "currency": "INR", "new_limit": 50_000}
        )

    port = _find_free_port()
    app = mcp.streamable_http_app()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    ready = threading.Event()
    server = _ReadyUvicornServer(config, ready)

    # Run uvicorn on its own daemon thread/event loop so synchronous MCPClient.__enter__
    # in PolicyMapperAgent never deadlocks the server or blocks Ctrl+C.
    thread = threading.Thread(
        target=asyncio.run,
        args=(server.serve(),),
        name="local-mcp-server",
        daemon=True,
    )
    thread.start()
    await asyncio.to_thread(ready.wait, 10.0)
    if not ready.is_set():
        server.should_exit = True
        raise RuntimeError("Local mock MCP server failed to start within 10s.")

    try:
        yield SandboxMcpServer(
            id="local-mcp-1",
            name="core_banking",
            url=f"http://127.0.0.1:{port}/mcp",
            transport="streamable_http",
            headers={},
        )
    finally:
        server.should_exit = True
        await asyncio.to_thread(thread.join, 2.0)


async def _init_git_repo(repo_dir: Path, files: dict[str, str]) -> None:
    def _write_files() -> bool:
        if (repo_dir / ".git").exists():
            return False
        repo_dir.mkdir(parents=True, exist_ok=True)
        for rel_path, content in files.items():
            target = repo_dir / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        return True

    if not await asyncio.to_thread(_write_files):
        return
    await run_git(["init", "-b", "main"], cwd=repo_dir)
    await run_git(["config", "user.name", "Local Bank"], cwd=repo_dir)
    await run_git(["config", "user.email", "bank@local.test"], cwd=repo_dir)
    await run_git(["add", "-A"], cwd=repo_dir)
    await run_git(["commit", "-m", "chore: initial bank baseline"], cwd=repo_dir)


async def _scaffold_sample_inputs(root: Path) -> tuple[Path, list[Path]]:
    circular_path = root / "sample_circular.md"
    if not circular_path.exists():
        circular_path.parent.mkdir(parents=True, exist_ok=True)
        circular_path.write_text(_SAMPLE_CIRCULAR, encoding="utf-8")

    workspace = root / "workspace"
    core_repo = workspace / "core-rules"
    reporting_repo = workspace / "reporting-svc"

    sample_gitignore = "__pycache__/\n*.py[cod]\n.pytest_cache/\n"
    await _init_git_repo(
        core_repo,
        {
            ".gitignore": sample_gitignore,
            "rules.py": _SAMPLE_CORE_RULES_PY,
            "tests/test_rules.py": _SAMPLE_CORE_RULES_TEST,
        },
    )
    await _init_git_repo(
        reporting_repo,
        {
            ".gitignore": sample_gitignore,
            "formatter.py": _SAMPLE_REPORTING_PY,
            "tests/test_formatter.py": _SAMPLE_REPORTING_TEST,
        },
    )
    return circular_path, [core_repo, reporting_repo]


class _LocalBackendStub(BackendSandboxClient):
    def __init__(self, mcp_servers: list[SandboxMcpServer]) -> None:
        super().__init__(
            backend_api_url="http://127.0.0.1:0/v1",
            circular_id=settings.CIRCULAR_ID,
            sandbox_api_jwt="local-jwt",
        )
        self._mcp_servers = mcp_servers

    @override
    async def get_mcp_servers(self) -> list[SandboxMcpServer]:
        return list(self._mcp_servers)

    @override
    async def get_token_for_repository(self, full_name: str) -> str:
        return f"local-token-{full_name}"

    @override
    async def report_ai_usage(
        self, events: list[SandboxAiUsageItem]
    ) -> SandboxUsageIngestResponse | None:
        if not events:
            return None
        for ev in events:
            print(
                f"[local-usage] stage={ev.stage} model={ev.model_id} "
                f"in={ev.input_tokens} out={ev.output_tokens} "
                f"cached={ev.cached_input_tokens} total={ev.total_tokens}"
            )
        return SandboxUsageIngestResponse(
            circular_id=self._circular_id,
            recorded_count=len(events),
            duplicate_count=0,
        )


class _LocalGitOps(GitOpsClient):
    def __init__(self, *, workspace_dir: Path, source_repos: dict[str, Path]) -> None:
        super().__init__(workspace_dir=workspace_dir)
        self._source_repos = source_repos

    @override
    async def clone_or_checkout(
        self,
        *,
        full_name: str,
        default_branch: str,
        branch_name: str,
        token: str,
    ) -> Path:
        repo_dir = self.repo_path_for(full_name)
        src = self._source_repos[full_name]
        if src.resolve() != repo_dir.resolve() and not (repo_dir / ".git").exists():
            await asyncio.to_thread(shutil.copytree, src, repo_dir)
        await run_git(["checkout", "-B", branch_name], cwd=repo_dir)
        await run_git(["config", "user.name", "Circulex Local"], cwd=repo_dir)
        await run_git(["config", "user.email", "local@circulex.ai"], cwd=repo_dir)
        await _ensure_circulex_excluded(repo_dir)
        return repo_dir

    @override
    async def commit_and_push(
        self,
        repo_dir: Path,
        *,
        branch_name: str,
        message: str,
        token: str,
    ) -> bool:
        await _ensure_circulex_excluded(repo_dir)
        await run_git(["add", "-A"], cwd=repo_dir)
        staged = await run_git(["diff", "--cached", "--name-only"], cwd=repo_dir)
        if not staged.strip():
            return False
        await run_git(build_commit_args(message), cwd=repo_dir)
        committed = await run_git(["log", "-1", "--format=%B"], cwd=repo_dir)
        agent_messages = load_commit_messages()
        repo_leaf = repo_dir.name.lower()
        has_agent_msg = any(
            k.strip().strip("./").rsplit("/", maxsplit=1)[-1].lower() == repo_leaf
            for k in agent_messages
        )
        source = (
            "verification_agent (.circulex/commit_messages.json)"
            if has_agent_msg
            else "fallback"
        )
        print(
            f"\n[LOCAL COMMIT] repo={repo_dir.name} branch={branch_name} source={source}"
        )
        print(committed)
        return True


def _resolve_dry_run_source(
    artifact_path: Path, artifact_content: str | None, body: str
) -> str:
    if artifact_content is not None and artifact_content == body.strip():
        rel = artifact_path.relative_to(settings.workspace_dir).as_posix()
        return f"verification_agent ({rel})"
    return "fallback"


class _DryRunPrClient(GitHubPrClient):
    @override
    async def ensure_pull_request(
        self,
        *,
        full_name: str,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str,
        token: str,
    ) -> tuple[int, str]:
        source = _resolve_dry_run_source(
            settings.pr_markdown_file(full_name),
            load_repo_pr_markdown(full_name),
            body,
        )
        print("\n" + "=" * 72)
        print(
            f"[DRY-RUN PR] {full_name} ({head_branch} -> {base_branch}) source={source}"
        )
        if settings.global_verification_verdict_file.is_file():
            verdict = load_verification_verdict()
            print(
                f"[VERIFICATION VERDICT] passed={verdict.passed} summary={verdict.summary}"
            )
        print(f"Title: {title}\n")
        print(body)
        print("=" * 72 + "\n")
        return 1, f"local://preview/{full_name}/pull/1"

    @override
    async def post_pr_comment(
        self,
        *,
        full_name: str,
        pr_number: int,
        body: str,
        token: str,
    ) -> None:
        source = _resolve_dry_run_source(
            settings.pr_comment_markdown_file(full_name),
            load_repo_pr_comment_markdown(full_name),
            body,
        )
        print("\n" + "=" * 72)
        print(f"[DRY-RUN PR COMMENT] {full_name}#{pr_number} source={source}")
        print(body)
        print("=" * 72 + "\n")


async def _run_local_goose_cli(
    task_file: Path,
    *,
    timeout_seconds: float,
    env: dict[str, str],
) -> CommandCheckResult:
    rel_task = task_file.relative_to(settings.workspace_dir).as_posix()
    return await run_command_checked(
        [
            "goose",
            "run",
            "--no-session",
            "--with-builtin",
            "developer",
            "-i",
            rel_task,
        ],
        cwd=settings.workspace_dir,
        timeout_seconds=timeout_seconds,
        env=env,
    )


def _build_workspace_read_tools(
    workspace: Path,
) -> tuple[Callable[[str], Path], object, object]:
    def _safe_read(rel_path: str) -> Path:
        candidate = (workspace / rel_path).resolve()
        if not candidate.is_relative_to(workspace):
            raise ValueError(f"Path escapes workspace: {rel_path}")
        return candidate

    @tool
    def list_workspace_files() -> str:
        """List all files inside the global workspace (excluding .git)."""
        files = [
            p.relative_to(workspace).as_posix()
            for p in sorted(workspace.rglob("*"))
            if p.is_file() and ".git" not in p.parts
        ]
        return "\n".join(files)

    @tool
    def read_workspace_file(relative_path: str) -> str:
        """Read a file inside the global workspace."""
        return _safe_read(relative_path).read_text(encoding="utf-8")

    return _safe_read, list_workspace_files, read_workspace_file


async def _run_local_mode(
    mode: str,
    *,
    run_box: Callable[[], Awaitable[CommandCheckResult]],
    prepare_and_write_task: Callable[[], Awaitable[Path]],
    timeout_seconds: float,
    env: dict[str, str],
    run_mock: Callable[[], Awaitable[CommandCheckResult]],
    run_strands: Callable[[], Awaitable[CommandCheckResult]],
) -> CommandCheckResult:
    if mode == "box":
        return await run_box()
    task_file = await prepare_and_write_task()
    if mode == "goose":
        return await _run_local_goose_cli(
            task_file, timeout_seconds=timeout_seconds, env=env
        )
    if mode == "mock":
        return await run_mock()
    return await run_strands()


class _LocalCodingRunner(CodingRunner):
    def __init__(self, *, mode: str) -> None:
        super().__init__()
        self._mode = mode

    @override
    async def run(
        self,
        task_markdown: str,
        *,
        timeout_seconds: float = 1800.0,
        usage_tracker: UsageTracker | None = None,
        stage: str | None = None,
    ) -> CommandCheckResult:
        return await _run_local_mode(
            self._mode,
            run_box=lambda: super(_LocalCodingRunner, self).run(
                task_markdown,
                timeout_seconds=timeout_seconds,
                usage_tracker=usage_tracker,
                stage=stage,
            ),
            prepare_and_write_task=lambda: self.write_task_file(task_markdown),
            timeout_seconds=timeout_seconds,
            env=self._build_sandbox_env(),
            run_mock=self._run_mock,
            run_strands=lambda: self._run_strands(task_markdown),
        )

    async def _run_mock(self) -> CommandCheckResult:
        core_rules = settings.workspace_dir / "core-rules" / "rules.py"
        if core_rules.exists():
            core_rules.write_text(
                "AML_CASH_LIMIT = 50_000\n\n\n"
                "def requires_reporting(amount: int) -> bool:\n"
                "    return amount >= AML_CASH_LIMIT\n",
                encoding="utf-8",
            )
        formatter = settings.workspace_dir / "reporting-svc" / "formatter.py"
        if formatter.exists():
            formatter.write_text(
                "def build_ctr_payload(amount: int, required: bool) -> dict[str, object]:\n"
                '    return {\n        "amount": amount,\n'
                '        "reporting_required": required,\n'
                '        "threshold_currency": "INR",\n    }\n',
                encoding="utf-8",
            )
        return CommandCheckResult(command=["mock-coding"], exit_code=0)

    async def _run_strands(self, task_markdown: str) -> CommandCheckResult:
        workspace = settings.workspace_dir.resolve()
        _safe_path, list_workspace_files, read_workspace_file = (
            _build_workspace_read_tools(workspace)
        )

        @tool
        def write_workspace_file(relative_path: str, content: str) -> str:
            """Write updated content to a file inside the global workspace."""
            target = _safe_path(relative_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return f"Wrote {relative_path}"

        agent = Agent(
            model=build_model(ModelTier.CODING, temperature=0.0),
            tools=[list_workspace_files, read_workspace_file, write_workspace_file],
            system_prompt=(
                "You are a compliance coding agent working inside the global workspace. "
                "Inspect the repositories, apply the required compliance parameter/rule changes, "
                "and update existing tests only if tests already exist (do not invent new test suites or add code comments)."
            ),
            callback_handler=None,
        )
        await agent.invoke_async(
            f"Implement the following specification across the workspace repositories:\n\n{task_markdown}"
        )
        return CommandCheckResult(command=["strands-coding"], exit_code=0)


class _LocalVerificationRunner(VerificationRunner):
    def __init__(self, *, mode: str) -> None:
        super().__init__()
        self._mode = mode

    @override
    async def run(
        self,
        task_markdown: str,
        *,
        timeout_seconds: float = 1800.0,
        usage_tracker: UsageTracker | None = None,
        stage: str | None = None,
    ) -> CommandCheckResult:
        async def _prepare_and_write() -> Path:
            clear_verification_artifacts()
            return await self.write_task_file(task_markdown)

        return await _run_local_mode(
            self._mode,
            run_box=lambda: super(_LocalVerificationRunner, self).run(
                task_markdown,
                timeout_seconds=timeout_seconds,
                usage_tracker=usage_tracker,
                stage=stage,
            ),
            prepare_and_write_task=_prepare_and_write,
            timeout_seconds=timeout_seconds,
            env=self._build_sandbox_env(),
            run_mock=self._run_mock,
            run_strands=lambda: self._run_strands(task_markdown),
        )

    async def _run_mock(self) -> CommandCheckResult:
        git_client = GitOpsClient(workspace_dir=settings.workspace_dir)
        repo_verdicts: list[dict[str, object]] = []
        commit_messages: dict[str, dict[str, str]] = {}
        for repo_dir in sorted(settings.workspace_dir.iterdir()):
            if not repo_dir.is_dir() or repo_dir.name == ".circulex":
                continue
            if not (repo_dir / ".git").exists():
                continue
            changed = await git_client.changed_files(repo_dir)
            if not changed:
                continue
            repo_full_name = f"local-bank/{repo_dir.name}"
            repo_verdicts.append(
                {
                    "repo_full_name": repo_full_name,
                    "passed": True,
                    "summary": f"Verified changes in {', '.join(changed)}.",
                    "issues": [],
                    "tampered_or_missing_tests": False,
                }
            )
            commit_messages[repo_full_name] = {
                "subject": f"feat(compliance): update {repo_dir.name} regulatory rules",
                "body": f"Verified changes in {', '.join(changed)} for circular {settings.CIRCULAR_ID}.",
            }
            pr_path = settings.pr_markdown_file(repo_full_name)
            pr_path.parent.mkdir(parents=True, exist_ok=True)
            pr_path.write_text(
                f"## Overview\n\nImplemented regulatory compliance updates in `{repo_full_name}`.\n\n"
                "### Modified Files\n"
                + "\n".join(f"- `{p}`" for p in changed)
                + "\n\n### Verification\n- Automated test suite and code audit passed.\n",
                encoding="utf-8",
            )
        settings.global_commit_messages_file.parent.mkdir(parents=True, exist_ok=True)
        settings.global_commit_messages_file.write_text(
            json.dumps(commit_messages, indent=2),
            encoding="utf-8",
        )
        verdict_path = settings.global_verification_verdict_file
        verdict_path.parent.mkdir(parents=True, exist_ok=True)
        verdict_path.write_text(
            json.dumps(
                {
                    "passed": True,
                    "summary": "All modified repositories passed mock code audit.",
                    "repos": repo_verdicts,
                    "feedback_for_coding_agent": "",
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return CommandCheckResult(command=["mock-verifier"], exit_code=0)

    async def _run_strands(self, task_markdown: str) -> CommandCheckResult:
        workspace = settings.workspace_dir.resolve()
        circulex_dir = (workspace / ".circulex").resolve()
        git_client = GitOpsClient(workspace_dir=workspace)
        _safe_read, list_workspace_files, read_workspace_file = (
            _build_workspace_read_tools(workspace)
        )

        def _safe_circulex_write(rel_path: str) -> Path:
            candidate = (workspace / rel_path).resolve()
            if not candidate.is_relative_to(circulex_dir):
                raise ValueError(
                    f"Verifier may only write inside .circulex/: {rel_path}"
                )
            return candidate

        @tool
        async def git_diff_repo(repo_dir_name: str) -> str:
            """Inspect git diff and untracked files for a repository inside the workspace."""
            repo_path = _safe_read(repo_dir_name)
            return await git_client.diff_patch(repo_path) or "(no diff)"

        @tool
        def write_circulex_file(relative_path: str, content: str) -> str:
            """Write a verification verdict or PR markdown file strictly under .circulex/."""
            target = _safe_circulex_write(relative_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return f"Wrote {relative_path}"

        agent = Agent(
            model=build_model(ModelTier.REASONING, temperature=0.0),
            tools=[
                list_workspace_files,
                read_workspace_file,
                git_diff_repo,
                write_circulex_file,
            ],
            system_prompt=(
                "You are an independent compliance code verification agent. "
                "Repositories are read-only; inspect diffs and files, verify test integrity, "
                "write `.circulex/verification_verdict.json`, and when passed write each repo's "
                "`PR.md` under `.circulex/prs/` and `.circulex/commit_messages.json`."
            ),
            callback_handler=None,
        )
        await agent.invoke_async(task_markdown)
        return CommandCheckResult(command=["strands-verifier"], exit_code=0)


async def _run_local(
    *,
    root: Path,
    circular_path: Path | None,
    repo_paths: list[Path] | None,
    no_repos: bool,
    coding_mode: str,
    mcp_url: str | None,
    circular_id: str,
) -> None:
    os.environ["CIRCULEX_ROOT_DIR"] = str(root)
    os.environ["CIRCULAR_ID"] = circular_id
    settings.CIRCULEX_ROOT_DIR = root
    settings.CIRCULAR_ID = circular_id

    need_scaffold_circular = circular_path is None
    need_scaffold_repos = not no_repos and repo_paths is None
    if need_scaffold_circular or need_scaffold_repos:
        scaffolded_circular, scaffolded_repos = await _scaffold_sample_inputs(root)
    else:
        scaffolded_circular, scaffolded_repos = root / "sample_circular.md", []

    resolved_circular = (
        circular_path if circular_path is not None else scaffolded_circular
    )
    resolved_repos: list[Path] = (
        [] if no_repos else (repo_paths if repo_paths is not None else scaffolded_repos)
    )

    source_repos = {f"local-bank/{p.name}": p for p in resolved_repos}
    repo_specs = [
        TargetRepositorySpec(
            repository_id=f"local-repo-{idx}",
            github_repo_id=idx,
            full_name=f"local-bank/{p.name}",
            default_branch="main",
            github_installation_id=1,
        )
        for idx, p in enumerate(resolved_repos, start=1)
    ]

    async def _local_download(_key: str, dest_dir: Path) -> Path:
        def _copy() -> Path:
            dest_dir.mkdir(parents=True, exist_ok=True)
            target = dest_dir / resolved_circular.name
            shutil.copy2(resolved_circular, target)
            return target

        return await asyncio.to_thread(_copy)

    async def _local_upload(local_path: Path, **kwargs: object) -> str:
        if local_path.name == "implementation_spec.md":
            print(f"[LOCAL SPEC] Saved implementation spec to: {local_path}")
            spec_text = await asyncio.to_thread(
                local_path.read_text, encoding="utf-8"
            )
            if spec_text.strip():
                print(f"[LOCAL SPEC]\n{spec_text.strip()}\n[/LOCAL SPEC]")
            return f"local://{kwargs.get('circular_id')}/{local_path.name}"

        print(f"[LOCAL REPORT] Saved bank-facing report to: {local_path}")

        def _summarize() -> str | None:
            if not local_path.is_file():
                return None
            try:
                report = BankComplianceReport.model_validate_json(
                    local_path.read_text(encoding="utf-8")
                )
            except ValueError:
                return None
            return (
                "[LOCAL REPORT] "
                f"scope={report.change_scope} "
                f"mappings={len(report.obligation_mappings)} "
                f"proposals={len(report.parameter_proposals)}"
            )

        summary_line = await asyncio.to_thread(_summarize)
        if summary_line:
            print(summary_line)
        return f"local://{kwargs.get('circular_id')}/{local_path.name}"

    async def _noop_toolchain(_repo_dir: Path) -> list[CommandCheckResult]:
        return []

    async def _local_verify(
        repo_dir: Path, *, repo_full_name: str, git_ops: GitOpsClient, **_kw: object
    ) -> object:
        has_manifest = any(
            (repo_dir / marker).exists()
            for marker in (
                ".mise.toml",
                "pyproject.toml",
                "uv.lock",
                "package.json",
                "go.mod",
                "pom.xml",
                "build.gradle",
                "build.gradle.kts",
            )
        )
        fallback_cmds = (
            None
            if has_manifest
            or not (repo_dir / "tests").is_dir()
            or not any((repo_dir / "tests").glob("*.py"))
            else [[sys.executable, "-m", "pytest"]]
        )
        return await verify_repository(
            repo_dir,
            repo_full_name=repo_full_name,
            git_ops=git_ops,
            commands=fallback_cmds,
        )

    async with _local_mcp_server() as mock_mcp:
        mcp_servers = (
            [
                SandboxMcpServer(
                    id="custom-mcp",
                    name="bank_mcp",
                    url=mcp_url,
                    transport="streamable_http",
                    headers={},
                )
            ]
            if mcp_url
            else [mock_mcp]
        )

        with (
            patch.object(cp_module, "download_circular", _local_download),
            patch.object(cp_module, "upload_report_file", _local_upload),
            patch.object(cp_module, "prepare_repo_toolchain", _noop_toolchain),
            patch.object(cp_module, "verify_repository", _local_verify),
        ):
            results = await cp_module.run_compliance_pipeline_impl(
                RunCompliancePipelineInput(
                    circular_id=circular_id,
                    s3_object_key=f"circulars/local-team/{resolved_circular.name}",
                    repositories=repo_specs,
                ),
                backend=_LocalBackendStub(mcp_servers),
                git_ops=_LocalGitOps(
                    workspace_dir=settings.workspace_dir, source_repos=source_repos
                ),
                pr_client=_DryRunPrClient(),
                coding_runner=_LocalCodingRunner(mode=coding_mode),
                verification_runner=_LocalVerificationRunner(mode=coding_mode),
            )

    print(f"\nCompleted local run! Opened {len(results)} dry-run PR(s):")
    for pr in results:
        print(f"  - {pr.branch_name} -> {pr.pr_url}")


def _remove_readonly(func: object, path: str, _exc: BaseException) -> None:
    os.chmod(path, stat.S_IWRITE)
    if callable(func):
        func(path)


def _reset_sandbox_root(root: Path) -> None:
    """Remove only sandbox state/workspace artifacts under `root` (never unrelated dirs)."""
    for name in ("circulars", "state", "reports", "workspace", "sample_circular.md"):
        target = root / name
        if target.is_dir() and not target.is_symlink():
            if os.path.ismount(target):
                for child in target.iterdir():
                    if child.is_dir() and not child.is_symlink():
                        shutil.rmtree(child, onexc=_remove_readonly)
                    else:
                        child.unlink()
            else:
                shutil.rmtree(target, onexc=_remove_readonly)
        elif target.exists() or target.is_symlink():
            target.unlink()


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="uv run python scripts/local_run.py",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Run the Circulex compliance agent pipeline locally without Temporal, EC2, S3, or GitHub.\n"
            "\n"
            "When --circular and --repo are omitted, a sample RBI-style circular and two local\n"
            "Git repositories (core-rules, reporting-svc) are scaffolded under --root-dir, along\n"
            "with an in-process loopback Bank MCP server."
        ),
        epilog=(
            "Examples:\n"
            "  # Run end-to-end with auto-scaffolded sample circular, 2 repos, and Strands coding agent\n"
            "  uv run python scripts/local_run.py --reset\n"
            "\n"
            "  # Smoke-test pipeline wiring offline without LLM coding calls\n"
            "  uv run python scripts/local_run.py --reset --coding-mode mock\n"
            "\n"
            "  # Run against your own circular PDF/DOCX and local Git repositories\n"
            "  uv run python scripts/local_run.py --circular path/to/circular.pdf --repo path/to/repo1 --repo path/to/repo2\n"
            "\n"
            "  # Connect to a real remote/local streamable_http MCP server\n"
            "  uv run python scripts/local_run.py --mcp-url http://127.0.0.1:9000/mcp\n"
            "\n"
            "Required .env / environment variables (for strands/goose/box modes):\n"
            "  AI_GATEWAY_URL, AI_GATEWAY_API_KEY, MODEL_REASONING, MODEL_EXTRACTION, MODEL_CODING"
        ),
    )
    parser.add_argument(
        "--circular",
        metavar="PATH",
        help="Path to a local PDF, DOCX, or MD regulatory circular (default: auto-scaffold sample).",
    )
    parser.add_argument(
        "--repo",
        action="append",
        metavar="PATH",
        help="Path to a local Git repository (repeatable; default: auto-scaffold 2 sample repos).",
    )
    parser.add_argument(
        "--no-repos",
        action="store_true",
        help="Run without target repositories (useful for testing DB-only parameter proposals).",
    )
    parser.add_argument(
        "--coding-mode",
        choices=("strands", "mock", "goose", "box"),
        default="strands",
        help=(
            "Coding agent backend: 'strands' (workspace-scoped Strands agent, default), "
            "'mock' (deterministic sample patch), 'goose' (local Goose CLI), or "
            "'box' (Linux/WSL strands-agents/box + Goose)."
        ),
    )
    parser.add_argument(
        "--mcp-url",
        metavar="URL",
        help="Optional streamable_http Bank MCP server URL (default: built-in loopback mock MCP).",
    )
    parser.add_argument(
        "--circular-id",
        default="local-circ-001",
        metavar="ID",
        help="Circular identifier used for branch/checkpoint naming (default: local-circ-001).",
    )
    parser.add_argument(
        "--root-dir",
        default=".local_sandbox",
        metavar="DIR",
        help="Local sandbox root for circulars, checkpoints, reports, and workspace (default: .local_sandbox).",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Delete --root-dir before running so checkpoints and workspace start clean.",
    )
    args = parser.parse_args()
    root = Path(args.root_dir).resolve()
    if args.reset and root.exists():
        _reset_sandbox_root(root)
    asyncio.run(
        _run_local(
            root=root,
            circular_path=Path(args.circular).resolve() if args.circular else None,
            repo_paths=[Path(r).resolve() for r in args.repo] if args.repo else None,
            no_repos=args.no_repos,
            coding_mode=args.coding_mode,
            mcp_url=args.mcp_url,
            circular_id=args.circular_id,
        )
    )


if __name__ == "__main__":
    main()
