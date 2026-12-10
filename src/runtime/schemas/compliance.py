from pydantic import BaseModel, Field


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

    circular_id: str
    title: str
    regulator: str | None = None
    summary: str
    clauses: list[RegulatoryClause] = Field(default_factory=list)


class ObligationMapping(BaseModel):
    """Maps a regulatory clause to bank policies/parameters discovered via MCP."""

    clause_id: str
    bank_policy_ref: str
    mcp_source: str | None = None
    current_rule_summary: str
    required_change: str
    target_repositories: list[str] = Field(default_factory=list)


class RepoTaskSpec(BaseModel):
    """Concrete implementation specification for a single target bank repository."""

    repository_full_name: str
    summary: str
    target_files: list[str] = Field(default_factory=list)
    implementation_steps: list[str] = Field(default_factory=list)
    check_commands: list[list[str]] = Field(default_factory=list)
    clause_references: list[str] = Field(default_factory=list)


class ImplementationSpec(BaseModel):
    """Complete obligation-to-code mapping and per-repository task specifications."""

    circular_id: str
    mappings: list[ObligationMapping] = Field(default_factory=list)
    repo_tasks: list[RepoTaskSpec] = Field(default_factory=list)
    impact_analysis: str = ""

    def commands_for(self, repository_full_name: str) -> list[list[str]] | None:
        """Return configured check commands for `repository_full_name`, or None."""
        for task in self.repo_tasks:
            if task.repository_full_name == repository_full_name:
                return task.check_commands or None
        return None
