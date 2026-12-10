from pydantic import BaseModel, Field


class CommandCheckResult(BaseModel):
    """Result of a single deterministic test or backtest command."""

    command: list[str]
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    duration_seconds: float = 0.0

    @property
    def passed(self) -> bool:
        return self.exit_code == 0


class VerificationResult(BaseModel):
    """Aggregated deterministic verification output for a repository."""

    repo_full_name: str
    passed: bool
    checks: list[CommandCheckResult] = Field(default_factory=list)
    changed_files: list[str] = Field(default_factory=list)
    diff_stat: str = ""


class BankComplianceReport(BaseModel):
    """
    Bank-facing compliance and engineering evidence report.
    Contains only regulatory/business/verification data (no internal AI metadata).
    """

    circular_id: str
    team_id: str
    summary: str
    clause_references: list[str] = Field(default_factory=list)
    obligation_mappings: list[dict[str, str]] = Field(default_factory=list)
    verification_results: list[VerificationResult] = Field(default_factory=list)
    impact_analysis: str = ""
