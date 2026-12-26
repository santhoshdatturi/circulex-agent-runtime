import asyncio
import contextlib
import logging
import os
import shutil
import stat
from pathlib import Path
from typing import Protocol
from urllib.parse import urlparse
from uuid import uuid4

from runtime.config import ModelTier, settings
from runtime.infra.usage_tracker import (
    UsageTracker,
    extract_goose_usage_from_session_db,
    get_active_usage_tracker,
)
from runtime.pipeline.verifier import _subprocess_env, truncate_tail
from runtime.schemas.reports import CommandCheckResult

logger = logging.getLogger(__name__)

_STRIPPED_ENV_PREFIXES = ("AWS_", "GITHUB_", "SANDBOX_API_JWT", "TEMPORAL_")
_MAX_FAILURE_DETAIL_CHARS = 1_800
_BOX_NOISE_PREFIXES = (
    "box: skipped tool ",
    "box: running profile ",
    "box: to reuse this box run:",
    "box: policy history:",
    "strands-box: note[",
)


def repo_dir_name(full_name: str) -> str:
    return full_name.rsplit("/", maxsplit=1)[-1]


def _strip_box_startup_notes(text: str) -> str:
    """Remove verbose `strands-box: note[...]` disclosures so real errors stay visible."""
    kept: list[str] = []
    skipping_indented = False
    for line in text.splitlines():
        if line.startswith(_BOX_NOISE_PREFIXES):
            skipping_indented = line.startswith("strands-box: note[")
            continue
        if skipping_indented and (not line.strip() or line.startswith("  ")):
            continue
        skipping_indented = False
        if line.strip():
            kept.append(line)
    return "\n".join(kept).strip()


def format_goose_agent_failure(
    result: CommandCheckResult, *, agent_label: str = "Coding agent"
) -> str:
    """
    Format a concise, tail-preserving failure message safe for Temporal's size limit
    by stripping noisy `strands-box: note[...]` blocks before truncating from the front.
    """
    cleaned_err = _strip_box_startup_notes(result.stderr)
    cleaned_out = _strip_box_startup_notes(result.stdout)
    detail = truncate_tail(
        cleaned_err or cleaned_out or result.stderr.strip() or result.stdout.strip(),
        _MAX_FAILURE_DETAIL_CHARS,
    )
    if detail:
        return f"{agent_label} exited with code {result.exit_code}: {detail}"
    return f"{agent_label} exited with code {result.exit_code} with no error output."


def resolve_goose_openai_endpoint(gateway_url: str) -> tuple[str, str]:
    """Split an OpenAI-compatible gateway URL into Goose `OPENAI_HOST` and `OPENAI_BASE_PATH`."""
    parsed = urlparse(gateway_url)
    host = (
        f"{parsed.scheme}://{parsed.netloc}"
        if parsed.scheme and parsed.netloc
        else gateway_url
    )
    base_path = parsed.path.strip("/")
    if not base_path:
        return host, "v1/chat/completions"
    if base_path == "chat/completions" or base_path.endswith("/chat/completions"):
        return host, base_path
    return host, f"{base_path}/chat/completions"


async def _kill_process(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    await proc.wait()


class GooseTaskRunner(Protocol):
    async def run(
        self,
        task_markdown: str,
        *,
        timeout_seconds: float = 1800.0,
        usage_tracker: UsageTracker | None = None,
        stage: str | None = None,
    ) -> CommandCheckResult: ...


async def run_goose_step(
    runner: GooseTaskRunner,
    task_markdown: str,
    *,
    agent_label: str,
) -> None:
    """Execute a Goose runner step and raise a sanitized `RuntimeError` on non-zero exit."""
    result = await runner.run(task_markdown)
    if not result.passed:
        raise RuntimeError(format_goose_agent_failure(result, agent_label=agent_label))


class BoxGooseRunner:
    """
    Shared subprocess runner executing Goose inside `strands-agents/box` rooted
    at the global workspace (`/opt/circulex/workspace`).
    """

    def __init__(
        self,
        *,
        profile_path: Path,
        model_tier: ModelTier,
        stage: str,
    ) -> None:
        self._profile_path = profile_path
        self._model_tier = model_tier
        self._stage = stage

    def _task_file(self) -> Path:
        raise NotImplementedError

    def _before_run(self) -> None:
        pass

    def _build_sandbox_env(self) -> dict[str, str]:
        stripped = {
            k: v
            for k, v in os.environ.items()
            if not any(k.startswith(prefix) for prefix in _STRIPPED_ENV_PREFIXES)
        }
        env = _subprocess_env(stripped)
        gateway_url, api_key = settings.resolve_ai_gateway_config()
        parsed_gateway = urlparse(gateway_url)
        model_id = settings.resolve_model_id(self._model_tier)
        env.update(
            {
                "GOOSE_MODEL": model_id,
                "GOOSE_MODE": "auto",
                "GOOSE_DISABLE_KEYRING": "1",
                "GOOSE_PATH_ROOT": "/tmp/circulex-goose",
            }
        )
        if (
            parsed_gateway.hostname == "generativelanguage.googleapis.com"
            and "/openai" not in parsed_gateway.path
        ):
            env.update(
                {
                    "GOOSE_PROVIDER": "google",
                    "GOOGLE_API_KEY": api_key,
                }
            )
        else:
            openai_host, openai_base_path = resolve_goose_openai_endpoint(gateway_url)
            env.update(
                {
                    "GOOSE_PROVIDER": "openai",
                    "OPENAI_API_KEY": api_key,
                    "OPENAI_BASE_URL": gateway_url,
                    "OPENAI_HOST": openai_host,
                    "OPENAI_BASE_PATH": openai_base_path,
                }
            )
        return env

    async def write_task_file(self, content: str) -> Path:
        task_file = self._task_file()

        def _write() -> None:
            task_file.parent.mkdir(parents=True, exist_ok=True)
            task_file.write_text(content, encoding="utf-8")

        await asyncio.to_thread(_write)
        return task_file

    def _resolve_profile_path(self) -> Path:
        """
        Return a `box`-compatible `profile.toml` path owned by the current user
        with no group/world write bits (needed for Docker bind mounts on Windows).
        """
        profile_path = self._profile_path
        if not hasattr(os, "geteuid"):
            return profile_path

        uid = os.geteuid()
        policy_dir = profile_path.parent
        files = [p for p in policy_dir.iterdir() if p.is_file()]
        needs_staging = any(
            (st := f.stat()).st_uid != uid
            or bool(st.st_mode & (stat.S_IWGRP | stat.S_IWOTH))
            for f in files
        )
        if not needs_staging:
            return profile_path

        staged_dir = Path.home() / ".config" / "circulex-box-policies"
        staged_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(staged_dir, 0o700)
        for src in files:
            dst = staged_dir / src.name
            shutil.copyfile(src, dst)
            os.chmod(dst, 0o600)
        return staged_dir / profile_path.name

    async def run(
        self,
        task_markdown: str,
        *,
        timeout_seconds: float = 1800.0,
        usage_tracker: UsageTracker | None = None,
        stage: str | None = None,
    ) -> CommandCheckResult:
        """Write the runner's task file and execute Goose inside `strands-agents/box`."""
        self._before_run()
        task_file = await self.write_task_file(task_markdown)
        rel_task = task_file.relative_to(settings.workspace_dir).as_posix()
        profile_path = await asyncio.to_thread(self._resolve_profile_path)
        session_name = f"circulex-{uuid4().hex[:12]}"
        env = self._build_sandbox_env()
        effective_stage = stage or self._stage
        cmd = [
            "box",
            "run",
            "--no-banner",
            str(profile_path),
            "--",
            "run",
            "--name",
            session_name,
            "--with-builtin",
            "developer",
            "-i",
            rel_task,
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(settings.workspace_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=timeout_seconds
            )
            exit_code = proc.returncode if proc.returncode is not None else 1
            stdout = stdout_b.decode("utf-8", errors="replace")
            stderr = stderr_b.decode("utf-8", errors="replace")
        except TimeoutError:
            await _kill_process(proc)
            exit_code = 124
            stdout = ""
            stderr = f"Goose agent ({effective_stage}) timed out after {timeout_seconds:.0f}s."
        except BaseException:
            await _kill_process(proc)
            raise
        finally:
            tracker = usage_tracker or get_active_usage_tracker()
            if tracker is not None:
                goose_root = Path(env.get("GOOSE_PATH_ROOT", "/tmp/circulex-goose"))
                tokens = await asyncio.to_thread(
                    extract_goose_usage_from_session_db,
                    goose_root,
                    session_name,
                )
                if tokens is not None:
                    in_tok, out_tok, total_tok = tokens
                    tracker.record_tokens(
                        stage=effective_stage,
                        model_id=env.get("GOOSE_MODEL")
                        or settings.resolve_model_id(self._model_tier),
                        provider=env.get("GOOSE_PROVIDER"),
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        total_tokens=total_tok,
                    )

        if exit_code != 0:
            logger.error(
                "Goose agent (%s) failed (exit=%s)\n--- stderr ---\n%s\n--- stdout ---\n%s",
                effective_stage,
                exit_code,
                stderr,
                stdout,
            )

        return CommandCheckResult(
            command=cmd,
            exit_code=exit_code,
            stdout=stdout[-12_000:],
            stderr=stderr[-12_000:],
        )
