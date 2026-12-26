import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from strands.models.openai import OpenAIModel

from runtime.agents import interpreter as interp_module
from runtime.agents import policy_mapper as mapper_module
from runtime.agents.coding_runner import CodingRunner
from runtime.agents.interpreter import CircularInterpreterAgent
from runtime.agents.policy_mapper import PolicyMapperAgent
from runtime.config import settings
from runtime.infra.backend_client import BackendSandboxClient
from runtime.infra.usage_tracker import (
    UsageTracker,
    extract_goose_usage_from_session_db,
    extract_strands_usage,
    get_active_usage_tracker,
    normalize_strands_usage,
)
from runtime.pipeline import compliance_pipeline as cp_module
from runtime.schemas.compliance import (
    ImplementationSpec,
    ObligationMapping,
    ParsedCircular,
    PolicyMappingSpec,
    RegulatoryClause,
)
from runtime.schemas.reports import CommandCheckResult, VerificationResult
from runtime.schemas.temporal import RunCompliancePipelineInput, TargetRepositorySpec


def test_normalize_strands_usage_handles_included_and_excluded_cache_tokens() -> None:
    # Provider includes cached tokens inside inputTokens (input + output == total)
    assert normalize_strands_usage(
        {
            "inputTokens": 1000,
            "outputTokens": 200,
            "totalTokens": 1200,
            "cacheReadInputTokens": 400,
        }
    ) == (1000, 200, 400, 1200)

    # Provider excludes cached tokens from inputTokens (Bedrock / Anthropic style)
    assert normalize_strands_usage(
        {
            "inputTokens": 600,
            "outputTokens": 200,
            "totalTokens": 1200,
            "cacheReadInputTokens": 300,
            "cacheWriteInputTokens": 100,
        }
    ) == (1000, 200, 400, 1200)

    fake_result = SimpleNamespace(
        metrics=SimpleNamespace(
            accumulated_usage={
                "inputTokens": 500,
                "outputTokens": 100,
                "totalTokens": 600,
            }
        )
    )
    assert extract_strands_usage(fake_result) == (500, 100, 0, 600)
    assert extract_strands_usage(SimpleNamespace()) is None


def test_extract_goose_usage_from_session_db(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "sessions" / "sessions.db"
    db_path.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                name TEXT,
                accumulated_input_tokens INTEGER,
                accumulated_output_tokens INTEGER,
                accumulated_total_tokens INTEGER
            )
            """
        )
        conn.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?)",
            ("s1", "circulex-abc123", 12345, 2345, 14690),
        )
        conn.commit()
    finally:
        conn.close()

    assert extract_goose_usage_from_session_db(tmp_path, "circulex-abc123") == (
        12345,
        2345,
        14690,
    )
    assert extract_goose_usage_from_session_db(tmp_path, "missing-session") is None


async def test_strands_agents_record_usage_into_tracker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected_parsed = ParsedCircular(
        circular_id="circ-u1",
        title="Usage Test",
        summary="Summary",
        clauses=[
            RegulatoryClause(
                clause_id="1",
                title="Rule",
                summary="Keep records",
                obligation_type="reporting",
            )
        ],
    )
    expected_mapping = PolicyMappingSpec(
        circular_id="circ-u1",
        mappings=[
            ObligationMapping(
                clause_id="1",
                bank_policy_ref="POL_1",
                current_rule_summary="Old",
                required_change="New",
            )
        ],
        impact_analysis="Low",
    )

    class _FakeInterp:
        def __init__(self, **_kwargs: object) -> None:
            pass

        async def run(self, _prompt: str) -> None:
            return None

        async def invoke_async(self, _prompt: str) -> SimpleNamespace:
            return SimpleNamespace(
                structured_output=expected_parsed,
                metrics=SimpleNamespace(
                    accumulated_usage={
                        "inputTokens": 400,
                        "outputTokens": 100,
                        "totalTokens": 500,
                    }
                ),
            )

    class _FakeMapper:
        def __init__(self, **_kwargs: object) -> None:
            pass

        async def invoke_async(self, _prompt: str) -> SimpleNamespace:
            return SimpleNamespace(
                structured_output=expected_mapping,
                metrics=SimpleNamespace(
                    accumulated_usage={
                        "inputTokens": 900,
                        "outputTokens": 300,
                        "totalTokens": 1200,
                    }
                ),
            )

    monkeypatch.setattr(interp_module, "Agent", _FakeInterp)
    monkeypatch.setattr(mapper_module, "Agent", _FakeMapper)

    tracker = UsageTracker(
        circular_id="circ-u1",
        pipeline_phase="initial_compliance",
        run_id="run-1",
    )
    model_extract = OpenAIModel(
        client_args={"base_url": "https://gw.test/v1", "api_key": "k"},
        model_id="gpt-4.1-mini",
    )
    model_reason = OpenAIModel(
        client_args={"base_url": "https://gw.test/v1", "api_key": "k"},
        model_id="gpt-4.1",
    )

    parsed = await CircularInterpreterAgent(model=model_extract).run(
        circular_id="circ-u1",
        circular_text="# Heading\nText",
        usage_tracker=tracker,
    )
    await PolicyMapperAgent(model=model_reason).run(
        parsed=parsed,
        mcp_servers=[],
        usage_tracker=tracker,
    )

    assert tracker.pending_count == 2
    posted_batches: list[list[object]] = []

    class _FakeBackend:
        async def report_ai_usage(self, events: list[object]) -> None:
            posted_batches.append(events)

    flushed = await tracker.flush(_FakeBackend())
    assert flushed == 2
    assert tracker.pending_count == 0
    assert posted_batches[0][0].stage == "interpreter"  # type: ignore[attr-defined]
    assert posted_batches[0][0].model_id == "gpt-4.1-mini"  # type: ignore[attr-defined]
    assert posted_batches[0][1].stage == "policy_mapper"  # type: ignore[attr-defined]
    assert posted_batches[0][1].model_id == "gpt-4.1"  # type: ignore[attr-defined]


async def test_backend_client_report_ai_usage_and_tracker_retry_on_error() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.url.path == "/v1/internal/sandboxes/circ-1/usage"
        assert request.headers["Authorization"] == "Bearer jwt-1"
        if calls == 1:
            return httpx.Response(503, json={"detail": "unavailable"})
        return httpx.Response(
            200,
            json={"circular_id": "circ-1", "recorded_count": 1, "duplicate_count": 0},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = BackendSandboxClient(
            backend_api_url="https://api.test/v1",
            circular_id="circ-1",
            sandbox_api_jwt="jwt-1",
            http_client=http,
        )
        tracker = UsageTracker(
            circular_id="circ-1",
            pipeline_phase="initial_compliance",
            run_id="r1",
        )
        tracker.record_tokens(
            stage="interpreter",
            model_id="gpt-4.1-mini",
            input_tokens=100,
            output_tokens=20,
        )

        # First flush fails transiently -> event stays buffered
        assert await tracker.flush(client) == 0
        assert tracker.pending_count == 1

        # Second flush succeeds -> buffer drains
        assert await tracker.flush(client) == 1
        assert tracker.pending_count == 0


async def test_coding_runner_passes_session_name_and_extracts_goose_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "CIRCULEX_ROOT_DIR", tmp_path)
    monkeypatch.setattr(settings, "AI_GATEWAY_URL", "https://gw.test/v1")
    monkeypatch.setattr(settings, "AI_GATEWAY_API_KEY", "gw-key")
    monkeypatch.setattr(settings, "MODEL_CODING", "anthropic/claude-sonnet-4")

    goose_root = tmp_path / "goose-root"
    captured_cmd: list[str] = []

    class _FakeProc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"done", b""

    async def _fake_exec(*cmd: str, **_kwargs: object) -> _FakeProc:
        captured_cmd.extend(cmd)
        name_idx = captured_cmd.index("--name") + 1
        session_name = captured_cmd[name_idx]
        db_path = goose_root / "data" / "sessions" / "sessions.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                """
                CREATE TABLE sessions (
                    id TEXT PRIMARY KEY,
                    name TEXT,
                    accumulated_input_tokens INTEGER,
                    accumulated_output_tokens INTEGER,
                    accumulated_total_tokens INTEGER
                )
                """
            )
            conn.execute(
                "INSERT INTO sessions VALUES (?, ?, ?, ?, ?)",
                ("sid-1", session_name, 8000, 1500, 9500),
            )
            conn.commit()
        finally:
            conn.close()
        return _FakeProc()

    monkeypatch.setattr(
        "runtime.agents.box_runner.asyncio.create_subprocess_exec",
        _fake_exec,
    )

    runner = CodingRunner()
    monkeypatch.setattr(
        runner,
        "_build_sandbox_env",
        lambda: {
            "GOOSE_PATH_ROOT": str(goose_root),
            "GOOSE_MODEL": "anthropic/claude-sonnet-4",
            "GOOSE_PROVIDER": "openai",
        },
    )
    tracker = UsageTracker(
        circular_id="circ-g1",
        pipeline_phase="initial_compliance",
        run_id="r-goose",
    )
    res = await runner.run("Update rule", usage_tracker=tracker)
    assert res.passed is True
    assert "--no-session" not in captured_cmd
    assert "--name" in captured_cmd
    assert tracker.pending_count == 1
    assert tracker._pending[0].stage == "coding_goose"
    assert tracker._pending[0].total_tokens == 9500


async def test_compliance_pipeline_flushes_usage_on_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "CIRCULEX_ROOT_DIR", tmp_path)
    monkeypatch.setattr(settings, "CIRCULAR_ID", "circ-pipe")
    circular_file = tmp_path / "circulars" / "circ-pipe" / "c.txt"
    circular_file.parent.mkdir(parents=True)
    circular_file.write_text("# Rule\nChange limit", encoding="utf-8")

    monkeypatch.setattr(
        cp_module, "download_circular", AsyncMock(return_value=circular_file)
    )
    monkeypatch.setattr(
        cp_module, "upload_report_file", AsyncMock(return_value="reports/r.json")
    )
    monkeypatch.setattr(cp_module, "prepare_repo_toolchain", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        cp_module,
        "verify_repository",
        AsyncMock(
            return_value=VerificationResult(
                repo_full_name="org/repo",
                passed=True,
                status="passed",
                changed_files=["a.py"],
            )
        ),
    )

    backend = MagicMock()
    backend.get_mcp_servers = AsyncMock(return_value=[])
    backend.get_token_for_repository = AsyncMock(return_value="tok")
    backend.report_ai_usage = AsyncMock(return_value=None)

    git_ops = MagicMock()
    git_ops.clone_or_checkout = AsyncMock(return_value=tmp_path / "workspace" / "repo")
    git_ops.commit_and_push = AsyncMock(return_value=True)

    pr_client = MagicMock()
    pr_client.ensure_pull_request = AsyncMock(
        return_value=(1, "https://github.com/org/repo/pull/1")
    )

    async def _fake_interp(**_kwargs: object) -> ParsedCircular:
        tracker = get_active_usage_tracker()
        assert tracker is not None
        tracker.record_tokens(
            stage="interpreter",
            model_id="gpt-4.1-mini",
            input_tokens=100,
            output_tokens=50,
        )
        return ParsedCircular(
            circular_id="circ-pipe", title="T", summary="S", clauses=[]
        )

    interp = MagicMock()
    interp.run = AsyncMock(side_effect=_fake_interp)
    mapper = MagicMock()
    mapper.run = AsyncMock(
        return_value=ImplementationSpec(
            circular_id="circ-pipe",
            mappings=[
                ObligationMapping(
                    clause_id="1",
                    bank_policy_ref="P1",
                    current_rule_summary="a",
                    required_change="b",
                )
            ],
        )
    )
    runner = MagicMock()
    runner.run = AsyncMock(
        return_value=CommandCheckResult(command=["box"], exit_code=0)
    )

    async def _fake_verify_run(_task_md: str) -> CommandCheckResult:
        settings.global_verification_verdict_file.parent.mkdir(
            parents=True, exist_ok=True
        )
        settings.global_verification_verdict_file.write_text(
            '{"passed": true, "summary": "ok", "repos": [], "feedback_for_coding_agent": ""}',
            encoding="utf-8",
        )
        return CommandCheckResult(command=["box"], exit_code=0)

    verifier = MagicMock()
    verifier.run = AsyncMock(side_effect=_fake_verify_run)

    await cp_module.run_compliance_pipeline_impl(
        RunCompliancePipelineInput(
            circular_id="circ-pipe",
            s3_object_key="circulars/team-1/c.txt",
            repositories=[TargetRepositorySpec("r1", 1, "org/repo", "main", 9)],
        ),
        backend=backend,
        git_ops=git_ops,
        pr_client=pr_client,
        interpreter=interp,
        policy_mapper=mapper,
        coding_runner=runner,
        verification_runner=verifier,
    )
    backend.report_ai_usage.assert_awaited_once()


async def test_usage_tracker_flush_chunks_batches_at_200_and_preserves_unsent_on_error() -> (
    None
):
    tracker = UsageTracker(
        circular_id="circ-chunk",
        pipeline_phase="initial_compliance",
        run_id="r-chunk",
    )
    for idx in range(250):
        tracker.record_tokens(
            stage="interpreter",
            model_id="gpt-4.1-mini",
            input_tokens=10 + idx,
            output_tokens=5,
        )
    assert tracker.pending_count == 250

    sent_sizes: list[int] = []
    fail_second = True

    class _PartialFailBackend:
        async def report_ai_usage(self, events: list[object]) -> None:
            nonlocal fail_second
            if len(events) < 200 and fail_second:
                fail_second = False
                raise RuntimeError("transient 503")
            sent_sizes.append(len(events))

    backend = _PartialFailBackend()
    # First batch of 200 succeeds, second batch of 50 fails and stays buffered
    flushed_first = await tracker.flush(backend)
    assert flushed_first == 200
    assert tracker.pending_count == 50
    assert sent_sizes == [200]

    # Retry flushes remaining 50
    flushed_second = await tracker.flush(backend)
    assert flushed_second == 50
    assert tracker.pending_count == 0
    assert sent_sizes == [200, 50]
