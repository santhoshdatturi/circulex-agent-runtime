from dataclasses import dataclass, field
from datetime import datetime

from pydantic import BaseModel, Field


@dataclass
class TargetRepositorySpec:
    """Target bank repository assigned to a regulatory circular."""

    repository_id: str
    github_repo_id: int
    full_name: str
    default_branch: str
    github_installation_id: int


def format_repositories(repositories: list[TargetRepositorySpec]) -> str:
    """Format target repositories as a Markdown list for agent prompts."""
    if not repositories:
        return "(none)"
    return "\n".join(
        f"- `{r.full_name}` (default branch: `{r.default_branch}`)"
        for r in repositories
    )


@dataclass
class PullRequestResult:
    """PR metadata returned to circulex-backend for webhook correlation."""

    repository_id: str
    branch_name: str
    pr_number: int
    pr_url: str


@dataclass
class RunCompliancePipelineInput:
    """Temporal activity input for initial circular processing."""

    circular_id: str
    s3_object_key: str
    repositories: list[TargetRepositorySpec] = field(default_factory=list)
    circular_title: str = ""
    regulator: str | None = None
    reference_number: str | None = None


@dataclass
class ApplyPrFeedbackInput:
    """Temporal activity input for applying PR review feedback."""

    circular_id: str
    team_id: str
    repository_full_name: str
    pr_number: int
    feedback: str
    branch_name: str = ""


class ScopedGitHubToken(BaseModel):
    """Short-lived, repository-scoped GitHub installation token."""

    github_installation_id: int
    token: str
    expires_at: datetime
    repositories: list[str] = Field(default_factory=list)


class SandboxGitHubTokensResponse(BaseModel):
    """Response from POST /v1/internal/sandboxes/{circular_id}/github-token."""

    circular_id: str
    tokens: list[ScopedGitHubToken] = Field(default_factory=list)


class SandboxMcpServer(BaseModel):
    """Active team MCP server endpoint and resolved outbound auth headers."""

    id: str
    name: str
    url: str
    transport: str
    headers: dict[str, str] = Field(default_factory=dict)


class SandboxMcpServersResponse(BaseModel):
    """Response from POST /v1/internal/sandboxes/{circular_id}/mcp-servers."""

    circular_id: str
    servers: list[SandboxMcpServer] = Field(default_factory=list)


class SandboxAiUsageItem(BaseModel):
    """Single LLM invocation/stage token usage item reported by the sandbox."""

    idempotency_key: str
    pipeline_phase: str
    stage: str
    model_id: str
    provider: str | None = None
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cached_input_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(ge=0)


class SandboxUsageIngestRequest(BaseModel):
    """Payload for POST /v1/internal/sandboxes/{circular_id}/usage."""

    events: list[SandboxAiUsageItem] = Field(default_factory=list)


class SandboxUsageIngestResponse(BaseModel):
    """Response from POST /v1/internal/sandboxes/{circular_id}/usage."""

    circular_id: str
    recorded_count: int
    duplicate_count: int
