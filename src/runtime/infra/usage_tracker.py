from __future__ import annotations

import contextlib
import contextvars
import logging
import sqlite3
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from temporalio import activity

from runtime.config import ModelTier, settings
from runtime.schemas.temporal import SandboxAiUsageItem

logger = logging.getLogger(__name__)

_MAX_INGEST_BATCH_SIZE = 200


def resolve_model_name(model: Any, fallback_tier: ModelTier) -> str:
    """Resolve a human/billing-friendly model ID from a Strands Model or Settings."""
    config = getattr(model, "config", None)
    if isinstance(config, dict):
        model_id = config.get("model_id")
        if isinstance(model_id, str) and model_id.strip():
            return model_id.strip()
    direct_id = getattr(model, "model_id", None)
    if isinstance(direct_id, str) and direct_id.strip():
        return direct_id.strip()
    with contextlib.suppress(RuntimeError):
        return settings.resolve_model_id(fallback_tier)
    return str(fallback_tier)


def _normalize_strands_usage_parts(
    usage: dict[str, Any],
) -> tuple[int, int, int, int, int]:
    """
    Normalize Strands `EventLoopMetrics.accumulated_usage` into
    `(input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, total_tokens)`.

    Per Strands' `Usage` contract, some providers include cached tokens inside
    `inputTokens` (when `inputTokens + outputTokens == totalTokens`), while others
    report them separately in `cacheReadInputTokens` / `cacheWriteInputTokens`.
    """
    raw_input = max(0, int(usage.get("inputTokens") or 0))
    output_tokens = max(0, int(usage.get("outputTokens") or 0))
    cache_read = max(0, int(usage.get("cacheReadInputTokens") or 0))
    cache_write = max(0, int(usage.get("cacheWriteInputTokens") or 0))
    cached_tokens = cache_read + cache_write
    raw_total = max(0, int(usage.get("totalTokens") or 0))

    if raw_total > 0 and raw_input + output_tokens == raw_total:
        input_tokens = raw_input
        total_tokens = raw_total
    else:
        input_tokens = raw_input + cached_tokens
        total_tokens = max(raw_total, input_tokens + output_tokens)

    clamped_read = min(cache_read, input_tokens)
    clamped_write = min(cache_write, max(0, input_tokens - clamped_read))
    return input_tokens, output_tokens, clamped_read, clamped_write, total_tokens


def normalize_strands_usage(usage: dict[str, Any]) -> tuple[int, int, int, int]:
    """
    Normalize Strands `EventLoopMetrics.accumulated_usage` into
    `(input_tokens, output_tokens, cached_input_tokens, total_tokens)`.
    """
    in_tok, out_tok, cache_read, cache_write, total_tok = (
        _normalize_strands_usage_parts(usage)
    )
    return in_tok, out_tok, cache_read + cache_write, total_tok


def extract_strands_usage(result: Any) -> tuple[int, int, int, int] | None:
    """Extract normalized `(input, output, cached, total)` tokens from a Strands `AgentResult`."""
    parts = _extract_strands_usage_parts(result)
    if parts is None:
        return None
    in_tok, out_tok, cache_read, cache_write, total_tok = parts
    return in_tok, out_tok, cache_read + cache_write, total_tok


def _extract_strands_usage_parts(
    result: Any,
) -> tuple[int, int, int, int, int] | None:
    metrics = getattr(result, "metrics", None)
    if metrics is None:
        return None
    accumulated = getattr(metrics, "accumulated_usage", None)
    if not isinstance(accumulated, dict):
        return None
    parts = _normalize_strands_usage_parts(accumulated)
    if parts[0] == 0 and parts[1] == 0 and parts[4] == 0:
        return None
    return parts


def extract_goose_usage_from_session_db(
    goose_root: Path,
    session_name: str,
) -> tuple[int, int, int] | None:
    """
    Read `(input_tokens, output_tokens, total_tokens)` for `session_name` from Goose's
    SQLite `sessions.db` under `GOOSE_PATH_ROOT`. Returns `None` if unavailable.
    """
    db_candidates = (
        goose_root / "data" / "sessions" / "sessions.db",
        goose_root / "sessions" / "sessions.db",
        goose_root / "sessions.db",
    )
    db_path = next((p for p in db_candidates if p.is_file()), None)
    if db_path is None:
        return None

    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        try:
            conn = sqlite3.connect(str(db_path))
        except sqlite3.Error as exc:
            logger.warning("Failed to open Goose sessions.db at %s: %s", db_path, exc)
            return None

    try:
        cur = conn.cursor()
        cols = {
            row[1]
            for row in cur.execute("PRAGMA table_info(sessions)").fetchall()
            if len(row) > 1
        }
        if not cols:
            return None

        in_col = next(
            (c for c in ("accumulated_input_tokens", "input_tokens") if c in cols),
            None,
        )
        out_col = next(
            (c for c in ("accumulated_output_tokens", "output_tokens") if c in cols),
            None,
        )
        total_col = next(
            (c for c in ("accumulated_total_tokens", "total_tokens") if c in cols),
            None,
        )
        key_col = next((c for c in ("name", "id") if c in cols), None)
        if in_col is None or out_col is None or key_col is None:
            return None

        select_cols = [in_col, out_col]
        if total_col is not None:
            select_cols.append(total_col)

        row = cur.execute(
            f"SELECT {', '.join(select_cols)} FROM sessions WHERE {key_col} = ? "
            "ORDER BY rowid DESC LIMIT 1",
            (session_name,),
        ).fetchone()
        if row is None:
            return None

        in_tok = max(0, int(row[0] or 0))
        out_tok = max(0, int(row[1] or 0))
        total_tok = (
            max(0, int(row[2] or 0))
            if total_col is not None and len(row) > 2
            else in_tok + out_tok
        ) or (in_tok + out_tok)
        if in_tok == 0 and out_tok == 0 and total_tok == 0:
            return None
        return in_tok, out_tok, total_tok
    except sqlite3.Error as exc:
        logger.warning("Failed reading Goose token usage from %s: %s", db_path, exc)
        return None
    finally:
        conn.close()


def _default_run_id() -> str:
    try:
        info = activity.info()
        return f"{info.activity_id}-a{info.attempt}"
    except Exception:
        return uuid4().hex[:12]


class UsageTracker:
    """Collects per-call LLM token usage and flushes it idempotently to circulex-backend."""

    def __init__(
        self,
        *,
        circular_id: str,
        pipeline_phase: str,
        run_id: str | None = None,
    ) -> None:
        self.circular_id = circular_id
        self.pipeline_phase = pipeline_phase
        self.run_id = run_id or _default_run_id()
        self._seq = 0
        self._pending: list[SandboxAiUsageItem] = []

    def record_tokens(
        self,
        *,
        stage: str,
        model_id: str,
        input_tokens: int,
        output_tokens: int,
        cached_input_tokens: int = 0,
        cache_write_tokens: int = 0,
        total_tokens: int | None = None,
        provider: str | None = None,
    ) -> SandboxAiUsageItem | None:
        in_tok = max(0, int(input_tokens))
        out_tok = max(0, int(output_tokens))
        cached_tok = max(0, min(int(cached_input_tokens), in_tok))
        write_tok = max(0, min(int(cache_write_tokens), max(0, in_tok - cached_tok)))
        tot_tok = (
            max(0, int(total_tokens)) if total_tokens is not None else in_tok + out_tok
        )
        if in_tok == 0 and out_tok == 0 and tot_tok == 0:
            return None

        self._seq += 1
        item = SandboxAiUsageItem(
            idempotency_key=(
                f"{self.circular_id}:{self.pipeline_phase}:{self.run_id}:{stage}:{self._seq}"
            ),
            pipeline_phase=self.pipeline_phase,
            stage=stage,
            model_id=model_id,
            provider=provider,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_input_tokens=cached_tok,
            cache_write_tokens=write_tok,
            total_tokens=tot_tok,
        )
        self._pending.append(item)
        return item

    def record_strands_result(
        self,
        *,
        stage: str,
        model_id: str,
        result: Any,
        provider: str | None = None,
    ) -> SandboxAiUsageItem | None:
        parts = _extract_strands_usage_parts(result)
        if parts is None:
            return None
        in_tok, out_tok, cache_read, cache_write, total_tok = parts
        return self.record_tokens(
            stage=stage,
            model_id=model_id,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_input_tokens=cache_read,
            cache_write_tokens=cache_write,
            total_tokens=total_tok,
            provider=provider,
        )

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    async def flush(self, backend_client: Any) -> int:
        """
        Flush pending usage events to `backend_client.report_ai_usage` in bounded batches.
        Best-effort: logs a warning and keeps unsent events buffered on transient errors.
        """
        if not self._pending:
            return 0
        report_fn = getattr(backend_client, "report_ai_usage", None)
        if report_fn is None:
            return 0

        flushed = 0
        while self._pending:
            batch = list(self._pending[:_MAX_INGEST_BATCH_SIZE])
            try:
                await report_fn(batch)
            except Exception as exc:
                logger.warning(
                    "Failed to report %d AI usage event(s) for circular %s: %s",
                    len(batch),
                    self.circular_id,
                    exc,
                )
                break
            del self._pending[: len(batch)]
            flushed += len(batch)
        return flushed


_ACTIVE_USAGE_TRACKER: contextvars.ContextVar[UsageTracker | None] = (
    contextvars.ContextVar("circulex_active_usage_tracker", default=None)
)


def get_active_usage_tracker() -> UsageTracker | None:
    """Return the active async-context UsageTracker, if any."""
    return _ACTIVE_USAGE_TRACKER.get()


def record_strands_usage(
    *,
    stage: str,
    model: Any,
    fallback_tier: ModelTier,
    result: Any,
    usage_tracker: UsageTracker | None = None,
    provider: str | None = None,
) -> SandboxAiUsageItem | None:
    """Record a Strands `AgentResult` onto `usage_tracker` or the active scope tracker."""
    tracker = usage_tracker or get_active_usage_tracker()
    if tracker is None:
        return None
    return tracker.record_strands_result(
        stage=stage,
        model_id=resolve_model_name(model, fallback_tier),
        result=result,
        provider=provider,
    )


@contextmanager
def usage_tracker_scope(tracker: UsageTracker | None) -> Generator[UsageTracker | None]:
    """Bind `tracker` to the current async execution context."""
    token = _ACTIVE_USAGE_TRACKER.set(tracker)
    try:
        yield tracker
    finally:
        _ACTIVE_USAGE_TRACKER.reset(token)


@asynccontextmanager
async def track_pipeline_usage(
    *,
    circular_id: str,
    pipeline_phase: str,
    backend_client: Any,
    run_id: str | None = None,
) -> AsyncGenerator[UsageTracker]:
    """Create a scoped `UsageTracker` and flush buffered usage on exit."""
    tracker = UsageTracker(
        circular_id=circular_id,
        pipeline_phase=pipeline_phase,
        run_id=run_id,
    )
    try:
        with usage_tracker_scope(tracker):
            yield tracker
    finally:
        await tracker.flush(backend_client)
