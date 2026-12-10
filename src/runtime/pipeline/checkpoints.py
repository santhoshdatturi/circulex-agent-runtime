import asyncio
from pathlib import Path

from pydantic import BaseModel


class CheckpointStore:
    """
    Atomic JSON stage checkpoint persistence under `/opt/circulex/state/{circular_id}/`.
    Enables crash recovery and EC2 stop/start resume without re-running completed stages.
    """

    def __init__(self, state_dir: Path) -> None:
        self._state_dir = state_dir

    def path_for(self, stage_name: str) -> Path:
        return self._state_dir / f"{stage_name}.json"

    async def save(self, stage_name: str, data: BaseModel) -> Path:
        target = self.path_for(stage_name)
        tmp_path = target.with_suffix(".json.tmp")
        payload = data.model_dump_json(indent=2)

        def _write_atomic() -> None:
            self._state_dir.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(payload, encoding="utf-8")
            tmp_path.replace(target)

        await asyncio.to_thread(_write_atomic)
        return target

    async def load[TModel: BaseModel](
        self, stage_name: str, model_type: type[TModel]
    ) -> TModel | None:
        target = self.path_for(stage_name)

        def _read() -> str | None:
            try:
                return target.read_text(encoding="utf-8")
            except FileNotFoundError:
                return None

        raw = await asyncio.to_thread(_read)
        if raw is None:
            return None
        return model_type.model_validate_json(raw)
