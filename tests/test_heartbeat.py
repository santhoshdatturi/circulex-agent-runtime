import asyncio

import pytest

from runtime.worker import heartbeat as hb_module
from runtime.worker.heartbeat import heartbeat_scope


async def test_heartbeat_scope_emits_initial_and_periodic_heartbeats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emitted: list[dict[str, str]] = []

    monkeypatch.setattr(hb_module.activity, "in_activity", lambda: True)
    monkeypatch.setattr(
        hb_module.activity, "heartbeat", lambda payload: emitted.append(payload)
    )

    async with heartbeat_scope(
        interval_seconds=0.02, initial_stage="starting"
    ) as tracker:
        tracker.set_stage("downloading", "rbi.pdf")
        await asyncio.sleep(0.055)

    assert emitted[0] == {"stage": "starting"}
    assert any(
        item == {"stage": "downloading", "detail": "rbi.pdf"} for item in emitted
    )
