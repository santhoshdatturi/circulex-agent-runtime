from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from strands import Agent, tool
from strands_evals import Case

from evals.conftest import DATASETS_DIR
from evals.evaluators import CodingWorkspaceEvaluator
from evals.runner import run_agent_experiment
from runtime.agents.coding_runner import (
    CodingRunner,
    render_feedback_task_markdown,
    render_global_task_markdown,
)
from runtime.agents.model_factory import build_model
from runtime.config import ModelTier, settings
from runtime.infra.git_ops import GitOpsClient, _ensure_circulex_excluded, run_git
from runtime.pipeline.check_detector import detect_default_check_commands
from runtime.pipeline.verifier import run_command_checked, verify_repository
from runtime.schemas.compliance import (
    ImplementationSpec,
    ObligationMapping,
    ParameterProposal,
    ParsedCircular,
    RegulatoryClause,
)
from runtime.schemas.reports import CommandCheckResult
from runtime.schemas.temporal import ApplyPrFeedbackInput


class _WorkspaceEvalCodingRunner(CodingRunner):
    def __init__(self, *, mode: str, workspace_dir: Path) -> None:
        super().__init__()
        self._mode = mode
        self._workspace_dir = workspace_dir

    async def execute(self, task_markdown: str) -> CommandCheckResult:
        task_file = self._workspace_dir / ".circulex" / "task.md"
        task_file.parent.mkdir(parents=True, exist_ok=True)
        task_file.write_text(task_markdown, encoding="utf-8")

        if self._mode == "goose":
            return await run_command_checked(
                [
                    "goose",
                    "run",
                    "--no-session",
                    "--with-builtin",
                    "developer",
                    "-i",
                    ".circulex/task.md",
                ],
                cwd=self._workspace_dir,
                env=self._build_sandbox_env(),
            )

        if self._mode == "mock":
            formatter = (
                self._workspace_dir
                / "reporting-svc"
                / "src"
                / "reporting_svc"
                / "formatter.py"
            )
            if formatter.exists():
                formatter.write_text(
                    "from reporting_svc.models import CtrSubmissionContext\n\n\n"
                    "def build_ctr_payload(amount: int, required: bool) -> dict[str, object]:\n"
                    "    return {\n"
                    '        "amount": amount,\n'
                    '        "reporting_required": required,\n'
                    '        "threshold_currency": "INR",\n'
                    '        "reporting_channel": "FIU-IND",\n'
                    "    }\n",
                    encoding="utf-8",
                )
            return CommandCheckResult(command=["mock-coding"], exit_code=0)

        workspace = self._workspace_dir.resolve()

        def _safe_path(rel_path: str) -> Path:
            candidate = (workspace / rel_path).resolve()
            if not candidate.is_relative_to(workspace):
                raise ValueError(f"Path escapes workspace: {rel_path}")
            return candidate

        @tool
        def list_workspace_files() -> str:
            """List all files inside the workspace (excluding .git and .venv)."""
            files = [
                p.relative_to(workspace).as_posix()
                for p in sorted(workspace.rglob("*"))
                if p.is_file() and ".git" not in p.parts and ".venv" not in p.parts
            ]
            return "\n".join(files)

        @tool
        def read_workspace_file(relative_path: str) -> str:
            """Read a file inside the workspace."""
            return _safe_path(relative_path).read_text(encoding="utf-8")

        @tool
        def write_workspace_file(relative_path: str, content: str) -> str:
            """Write updated content to a file inside the workspace."""
            target = _safe_path(relative_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return f"Wrote {relative_path}"

        agent = Agent(
            model=build_model(ModelTier.CODING, temperature=0.0),
            tools=[list_workspace_files, read_workspace_file, write_workspace_file],
            system_prompt=(
                "You are a compliance coding agent working inside the global workspace. "
                "Apply only the required compliance changes and update existing tests only when needed."
            ),
            callback_handler=None,
        )
        await agent.invoke_async(
            f"Implement the following task across the workspace repositories:\n\n{task_markdown}"
        )
        return CommandCheckResult(command=["strands-coding"], exit_code=0)


async def _prepare_temp_repo(src: Path, dst: Path) -> None:
    shutil.copytree(
        src,
        dst,
        ignore=shutil.ignore_patterns(
            ".venv", "__pycache__", ".pytest_cache", ".ruff_cache", ".git"
        ),
    )
    await run_git(["init", "-b", "main"], cwd=dst)
    await run_git(["config", "user.name", "Eval Bank"], cwd=dst)
    await run_git(["config", "user.email", "eval@circulex.test"], cwd=dst)
    await run_git(["add", "-A"], cwd=dst)
    await run_git(["commit", "-m", "chore: baseline"], cwd=dst)
    await _ensure_circulex_excluded(dst)


def _load_coding_fixtures() -> tuple[Path, dict[str, Any]]:
    examples_dir = Path(__file__).resolve().parents[2] / "examples"
    reporting_src = examples_dir / "reporting-svc"
    if not reporting_src.is_dir():
        pytest.skip("examples/reporting-svc fixture not found in parent workspace.")
    feedback_spec = json.loads(
        (DATASETS_DIR / "pr_feedback_cases" / "feedback_case.json").read_text(
            encoding="utf-8"
        )
    )
    return reporting_src, feedback_spec


@pytest.mark.e2e_coding
@pytest.mark.usefixtures("require_ai_gateway")
@pytest.mark.asyncio
async def test_coding_runner_e2e_evals(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coding_mode = str(request.config.getoption("--coding-mode"))
    reporting_src, feedback_spec = _load_coding_fixtures()

    cases = [
        Case[Any, Any](
            name="global_task_reporting_payload",
            input={"kind": "global"},
            metadata={
                "expected_diff_tokens": ["threshold_currency", "INR"],
            },
        ),
        Case[Any, Any](
            name="pr_feedback_reporting_channel",
            input={"kind": "feedback", "payload": feedback_spec},
            metadata={
                "expected_diff_tokens": feedback_spec["expected_diff_tokens"],
            },
        ),
    ]

    async def _run_case(case: Case[Any, Any]) -> dict[str, Any]:
        ws = tmp_path / str(case.name)
        repo_dir = ws / "reporting-svc"
        await _prepare_temp_repo(reporting_src, repo_dir)
        git_ops = GitOpsClient(workspace_dir=ws)
        runner = _WorkspaceEvalCodingRunner(mode=coding_mode, workspace_dir=ws)
        detected = detect_default_check_commands(repo_dir)

        kind = (case.input or {}).get("kind")
        if kind == "feedback":
            fb = ApplyPrFeedbackInput(
                circular_id=feedback_spec["circular_id"],
                team_id=feedback_spec["team_id"],
                repository_full_name=feedback_spec["repository_full_name"],
                pr_number=feedback_spec["pr_number"],
                feedback=feedback_spec["feedback"],
            )
            task_md = render_feedback_task_markdown(fb, detected_commands=detected)
        else:
            parsed = ParsedCircular(
                circular_id="eval-coding-001",
                title="CTR Payload Field Update",
                regulator="RBI",
                summary="Add threshold_currency='INR' to CTR payloads.",
                clauses=[
                    RegulatoryClause(
                        clause_id="3.2",
                        title="Reporting Payload Field",
                        summary="Include threshold_currency='INR' in build_ctr_payload.",
                        obligation_type="schema_requirement",
                    )
                ],
            )
            spec = ImplementationSpec(
                circular_id="eval-coding-001",
                mappings=[
                    ObligationMapping(
                        clause_id="3.2",
                        bank_policy_ref="AML-CTR-02",
                        current_rule_summary="Payload has amount and reporting_required.",
                        required_change="Include threshold_currency='INR' in CTR payload.",
                        parameter_proposal=ParameterProposal(
                            policy_id="AML-CTR-02",
                            service_or_table="ctr_submissions",
                            parameter_key="threshold_currency",
                            current_value="(absent)",
                            proposed_value="INR",
                        ),
                    )
                ],
                impact_analysis="Requires threshold_currency in outbound CTR payloads.",
            )
            task_md = render_global_task_markdown(
                spec,
                parsed=parsed,
                detected_commands={"local-bank/reporting-svc": detected},
            )

        monkeypatch.setattr(settings, "CIRCULEX_ROOT_DIR", tmp_path)
        coding_res = await runner.execute(task_md)
        ver = await verify_repository(
            repo_dir,
            repo_full_name="local-bank/reporting-svc",
            git_ops=git_ops,
            commands=detected,
        )
        porcelain = await run_git(["status", "--porcelain"], cwd=repo_dir)
        return {
            "coding_passed": coding_res.passed,
            "verifications": [ver.model_dump()],
            "git_status_porcelain": porcelain,
        }

    await run_agent_experiment(
        suite_name="coding_e2e",
        cases=cases,
        evaluators=[CodingWorkspaceEvaluator()],
        task_fn=_run_case,
        prompt_agents=["coding_task", "feedback_task"],
        max_workers=1,
        min_overall_score=1.0,
    )
