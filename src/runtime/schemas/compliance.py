import shlex
from collections.abc import Sequence
from pathlib import Path

from pydantic import BaseModel, Field, field_validator


def normalize_command_argv(command: Sequence[str] | str) -> list[str]:
    """
    Normalize a command into argv tokens, splitting single-string commands like
    `["npm run lint"]` unless the token is an existing path with spaces.
    """
    if isinstance(command, str):
        stripped = command.strip()
        return shlex.split(stripped, posix=True) if stripped else []

    tokens = [str(part) for part in command if str(part).strip()]
    if (
        len(tokens) == 1
        and any(ch.isspace() for ch in tokens[0])
        and not Path(tokens[0]).exists()
    ):
        return shlex.split(tokens[0], posix=True)
    return tokens


DEFAULT_CIRCULAR_TITLE = "Regulatory Compliance Update"


class RegulatoryClause(BaseModel):
    """Single actionable clause extracted from a regulatory circular."""

    clause_id: str
    title: str
    summary: str
    obligation_type: str
    effective_date: str | None = None
    applicability: str = ""


class ParsedCircular(BaseModel):
    """Structured representation of a regulatory circular."""

    title: str
    regulator: str | None = None
    reference_number: str | None = None
    summary: str
    clauses: list[RegulatoryClause] = Field(default_factory=list)

    @property
    def display_title(self) -> str:
        """Non-empty human-readable circular title with canonical fallback."""
        return self.title.strip() or DEFAULT_CIRCULAR_TITLE

    @property
    def formatted_reference(self) -> str:
        """Combined regulator and reference number label, or empty if neither is set."""
        parts = [
            part.strip()
            for part in (self.regulator, self.reference_number)
            if part and part.strip()
        ]
        return " / ".join(parts)

    def with_metadata(
        self,
        *,
        title: str = "",
        regulator: str | None = None,
        reference_number: str | None = None,
    ) -> "ParsedCircular":
        """Overlay explicit circular metadata onto parsed fields when non-empty."""
        resolved_title = title.strip() or self.title.strip()
        resolved_regulator = (
            regulator.strip() if regulator and regulator.strip() else self.regulator
        )
        resolved_ref = (
            reference_number.strip()
            if reference_number and reference_number.strip()
            else self.reference_number
        )
        return self.model_copy(
            update={
                "title": resolved_title,
                "regulator": resolved_regulator,
                "reference_number": resolved_ref,
            }
        )


class ParameterProposal(BaseModel):
    """
    Optional structured Bank MCP / Maker-Checker parameter delta extracted
    from regulatory obligations (without guessing repository or code scope).
    """

    proposal_id: str = ""
    policy_id: str
    service_or_table: str = ""
    parameter_key: str
    current_value: str
    proposed_value: str
    unit: str = ""
    rationale: str = ""


class ObligationMapping(BaseModel):
    """Maps a regulatory clause to bank policies/parameters discovered via MCP."""

    clause_id: str
    bank_policy_ref: str
    mcp_source: str | None = None
    current_rule_summary: str
    required_change: str
    parameter_proposal: ParameterProposal | None = None


class PolicyMappingSpec(BaseModel):
    """
    Pure regulatory obligation-to-policy mapping and impact analysis produced by
    `PolicyMapperAgent` (decoupled from repository files, tests, and check commands).
    """

    mappings: list[ObligationMapping] = Field(default_factory=list)
    impact_analysis: str = ""


class RepoTaskSpec(BaseModel):
    """Optional legacy per-repository implementation breakdown."""

    repository_full_name: str
    summary: str
    target_files: list[str] = Field(default_factory=list)
    implementation_steps: list[str] = Field(default_factory=list)
    check_commands: list[list[str]] = Field(default_factory=list)
    clause_references: list[str] = Field(default_factory=list)

    @field_validator("check_commands", mode="before")
    @classmethod
    def _normalize_check_commands(cls, value: object) -> object:
        if not isinstance(value, list):
            return value
        normalized: list[list[str]] = []
        for item in value:
            if isinstance(item, (str, list, tuple)):
                tokens = normalize_command_argv(item)
                if tokens:
                    normalized.append(tokens)
            else:
                normalized.append(item)
        return normalized


class ImplementationSpec(PolicyMappingSpec):
    """Complete obligation mapping, impact analysis, and optional legacy repo tasks."""

    repo_tasks: list[RepoTaskSpec] = Field(default_factory=list)

    def commands_for(self, repository_full_name: str) -> list[list[str]] | None:
        """Return configured check commands for `repository_full_name`, or None."""
        for task in self.repo_tasks:
            if task.repository_full_name == repository_full_name:
                return task.check_commands or None
        return None
