import hashlib
import os
import re
import tomllib
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from runtime.config import ModelTier

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n(.*)$", re.DOTALL)
_VAR_PATTERN_CACHE: dict[str, re.Pattern[str]] = {}


class PromptTemplate(BaseModel):
    """Parsed versioned prompt template with YAML frontmatter metadata."""

    agent: str
    version: str
    model_tier: ModelTier = ModelTier.REASONING
    temperature: float = 0.0
    required_vars: list[str] = Field(default_factory=list)
    body: str
    sha256: str = ""

    def render(self, **variables: Any) -> str:
        """Validate `required_vars` and substitute `{{ var }}` placeholders."""
        missing = [name for name in self.required_vars if name not in variables]
        if missing:
            raise ValueError(
                f"Missing required prompt variable(s) for {self.agent}:{self.version}: "
                f"{', '.join(missing)}"
            )

        rendered = self.body
        for name, value in variables.items():
            pattern = _VAR_PATTERN_CACHE.get(name)
            if pattern is None:
                pattern = re.compile(r"\{\{\s*" + re.escape(name) + r"\s*\}\}")
                _VAR_PATTERN_CACHE[name] = pattern
            rendered = pattern.sub(lambda _m, v=str(value): v, rendered)
        return rendered.strip()


class PromptRegistry:
    """Loads versioned prompts from `prompts/<agent>/<version>.md`."""

    def __init__(self, prompts_dir: Path | None = None) -> None:
        self._prompts_dir = prompts_dir or Path(__file__).resolve().parent

    def active_version(self, agent: str) -> str:
        """Resolve active version via `PROMPT_VERSION_<AGENT>` env or `versions.toml`."""
        env_key = f"PROMPT_VERSION_{agent.upper()}"
        override = os.environ.get(env_key, "").strip()
        if override:
            return override

        versions_file = self._prompts_dir / "versions.toml"
        if not versions_file.exists():
            return "v1"
        data = tomllib.loads(versions_file.read_text(encoding="utf-8"))
        versions = data.get("versions", {})
        if isinstance(versions, dict) and agent in versions:
            return str(versions[agent])
        return "v1"

    def load(self, agent: str, *, version: str | None = None) -> PromptTemplate:
        """Load and validate `<agent>/<version>.md`."""
        resolved_version = version or self.active_version(agent)
        prompt_path = self._prompts_dir / agent / f"{resolved_version}.md"
        if not prompt_path.exists():
            raise FileNotFoundError(
                f"Prompt file not found for {agent}:{resolved_version} at {prompt_path}"
            )

        raw = prompt_path.read_text(encoding="utf-8").replace("\r\n", "\n")
        match = _FRONTMATTER_RE.match(raw)
        if match is None:
            raise ValueError(f"Prompt file {prompt_path} is missing YAML frontmatter.")

        meta_raw, body = match.group(1), match.group(2)
        meta = yaml.safe_load(meta_raw) or {}
        if not isinstance(meta, dict):
            raise ValueError(f"Invalid YAML frontmatter in {prompt_path}")

        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
        return PromptTemplate(
            agent=str(meta.get("agent", agent)),
            version=str(meta.get("version", resolved_version)),
            model_tier=ModelTier(str(meta.get("model_tier", ModelTier.REASONING))),
            temperature=float(meta.get("temperature", 0.0)),
            required_vars=[str(v) for v in meta.get("required_vars", [])],
            body=body,
            sha256=digest,
        )
