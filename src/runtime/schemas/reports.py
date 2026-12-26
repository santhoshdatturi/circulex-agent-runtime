from typing import Any, Literal

from pydantic import BaseModel, Field


class CommandCheckResult(BaseModel):
    """Result of a single deterministic test or verification command."""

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
    status: Literal["passed", "failed", "skipped"] = "passed"
    skipped_reason: str | None = None
    checks: list[CommandCheckResult] = Field(default_factory=list)
    changed_files: list[str] = Field(default_factory=list)
    diff_stat: str = ""
    diff_patch: str = ""


class RepoVerificationVerdict(BaseModel):
    """Code-and-spec audit verdict for a single modified repository."""

    repo_full_name: str
    passed: bool
    summary: str = ""
    issues: list[str] = Field(default_factory=list)
    tampered_or_missing_tests: bool = False


class VerificationVerdictReport(BaseModel):
    """Structured verdict written by the Goose verifier to `.circulex/verification_verdict.json`."""

    passed: bool
    summary: str = ""
    repos: list[RepoVerificationVerdict] = Field(default_factory=list)
    feedback_for_coding_agent: str = ""


class CommitMessage(BaseModel):
    """Conventional Commit message containing a header subject and explanatory body."""

    subject: str
    body: str = ""

    def format(self) -> str:
        """Render as `<subject>\\n\\n<body>`, or `<subject>` when body is empty."""
        subject = self.subject.strip()
        body = self.body.strip()
        return f"{subject}\n\n{body}" if body else subject


class BankComplianceReport(BaseModel):
    """
    Bank-facing compliance and engineering evidence report.
    Contains only regulatory/business/verification data (no internal AI metadata).
    """

    circular_id: str
    team_id: str
    change_scope: Literal["maker_checker_db", "code_and_db", "code_only"] = "code_only"
    summary: str
    clause_references: list[str] = Field(default_factory=list)
    obligation_mappings: list[dict[str, Any]] = Field(default_factory=list)
    parameter_proposals: list[dict[str, Any]] = Field(default_factory=list)
    verification_results: list[VerificationResult] = Field(default_factory=list)
    impact_analysis: str = ""
