from pathlib import Path

from pydantic import BaseModel

from runtime.pipeline.checkpoints import CheckpointStore


class _SampleCheckpoint(BaseModel):
    circular_id: str
    clauses: list[str]


async def test_checkpoint_store_saves_and_loads_atomically(tmp_path: Path) -> None:
    store = CheckpointStore(tmp_path / "state" / "circ-123")
    assert await store.load("01_parsed_circular", _SampleCheckpoint) is None

    saved_path = await store.save(
        "01_parsed_circular",
        _SampleCheckpoint(circular_id="circ-123", clauses=["C-1", "C-2"]),
    )
    assert saved_path.exists()
    assert not saved_path.with_suffix(".json.tmp").exists()

    loaded = await store.load("01_parsed_circular", _SampleCheckpoint)
    assert loaded == _SampleCheckpoint(circular_id="circ-123", clauses=["C-1", "C-2"])
