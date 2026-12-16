import asyncio
import contextlib
from collections.abc import AsyncGenerator
from dataclasses import dataclass

from temporalio import activity


@dataclass
class HeartbeatTracker:
    """Tracks the current pipeline stage reported on Temporal activity heartbeats."""

    stage: str = "starting"
    detail: str | None = None

    def set_stage(self, stage: str, detail: str | None = None) -> None:
        self.stage = stage
        self.detail = detail

    def payload(self) -> dict[str, str]:
        data = {"stage": self.stage}
        if self.detail is not None:
            data["detail"] = self.detail
        return data


def set_stage(tracker: HeartbeatTracker | None, stage: str, detail: str = "") -> None:
    """Update the active stage on `tracker` when running inside a heartbeat scope."""
    if tracker is not None:
        tracker.set_stage(stage, detail)


def _emit_heartbeat(payload: dict[str, str]) -> None:
    if activity.in_activity():
        activity.heartbeat(payload)


@contextlib.asynccontextmanager
async def heartbeat_scope(
    interval_seconds: float = 30.0,
    initial_stage: str = "starting",
) -> AsyncGenerator[HeartbeatTracker]:
    """
    Emits periodic Temporal heartbeats in the background so long-running LLM,
    coding-agent, or backtest steps stay well within `heartbeat_timeout`.
    """
    tracker = HeartbeatTracker(stage=initial_stage)
    _emit_heartbeat(tracker.payload())

    async def _loop() -> None:
        while True:
            await asyncio.sleep(interval_seconds)
            _emit_heartbeat(tracker.payload())

    task = asyncio.create_task(_loop(), name=f"temporal-heartbeat-{initial_stage}")
    try:
        yield tracker
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
