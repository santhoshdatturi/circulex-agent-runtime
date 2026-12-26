from enum import StrEnum
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class ModelTier(StrEnum):
    """Deterministic model tiers used by Circulex agents and Goose."""

    REASONING = "reasoning"
    EXTRACTION = "extraction"
    CODING = "coding"


class Settings(BaseSettings):
    """Runtime configuration loaded from `/opt/circulex/sandbox.env` and process env."""

    model_config = SettingsConfigDict(
        env_file=("/opt/circulex/sandbox.env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    CIRCULAR_ID: str = ""
    AWS_REGION: str = "ap-south-2"
    AWS_S3_BUCKET_NAME: str = ""
    CIRCULAR_S3_KEY: str = ""

    BACKEND_API_URL: str = ""
    SANDBOX_API_JWT: str = ""

    TEMPORAL_ADDRESS: str = "localhost:7233"
    TEMPORAL_NAMESPACE: str = "default"
    TEMPORAL_TASK_QUEUE: str = ""
    TEMPORAL_API_KEY: str = ""
    TEMPORAL_TLS_ENABLED: bool = False

    AI_GATEWAY_URL: str = ""
    AI_GATEWAY_API_KEY: str = ""

    MODEL_REASONING: str = ""
    MODEL_EXTRACTION: str = ""
    MODEL_CODING: str = ""

    CIRCULEX_ROOT_DIR: Path = Path("/opt/circulex")
    HEARTBEAT_INTERVAL_SECONDS: float = Field(default=30.0, gt=0.0)
    TOKEN_REFRESH_MARGIN_SECONDS: int = Field(default=300, ge=30)
    MAX_CODING_ATTEMPTS: int = Field(default=3, ge=1, le=5)

    @property
    def circulars_dir(self) -> Path:
        return self.CIRCULEX_ROOT_DIR / "circulars" / self.CIRCULAR_ID

    @property
    def state_dir(self) -> Path:
        return self.CIRCULEX_ROOT_DIR / "state" / self.CIRCULAR_ID

    @property
    def reports_dir(self) -> Path:
        return self.CIRCULEX_ROOT_DIR / "reports" / self.CIRCULAR_ID

    @property
    def workspace_dir(self) -> Path:
        return self.CIRCULEX_ROOT_DIR / "workspace"

    @property
    def global_task_file(self) -> Path:
        return self.workspace_dir / ".circulex" / "task.md"

    @property
    def global_commit_messages_file(self) -> Path:
        return self.workspace_dir / ".circulex" / "commit_messages.json"

    @property
    def global_verify_task_file(self) -> Path:
        return self.workspace_dir / ".circulex" / "verify_task.md"

    @property
    def global_verification_verdict_file(self) -> Path:
        return self.workspace_dir / ".circulex" / "verification_verdict.json"

    @property
    def global_prs_dir(self) -> Path:
        return self.workspace_dir / ".circulex" / "prs"

    def pr_markdown_file(self, repo_full_name: str) -> Path:
        repo_name = repo_full_name.rsplit("/", maxsplit=1)[-1]
        return self.global_prs_dir / repo_name / "PR.md"

    def pr_comment_markdown_file(self, repo_full_name: str) -> Path:
        repo_name = repo_full_name.rsplit("/", maxsplit=1)[-1]
        return self.global_prs_dir / repo_name / "PR_COMMENT.md"

    def resolve_ai_gateway_config(self) -> tuple[str, str]:
        """Return `(gateway_url, api_key)` or raise if either is unset."""
        gateway_url = self.AI_GATEWAY_URL.strip().rstrip("/")
        if not gateway_url:
            raise RuntimeError("Required AI_GATEWAY_URL is not set.")
        api_key = self.AI_GATEWAY_API_KEY.strip()
        if not api_key:
            raise RuntimeError("AI_GATEWAY_API_KEY is not set.")
        return gateway_url, api_key

    def resolve_model_id(self, tier: ModelTier) -> str:
        """Deterministically resolve the configured model ID for `tier`."""
        tier_map = {
            ModelTier.REASONING: ("MODEL_REASONING", self.MODEL_REASONING),
            ModelTier.EXTRACTION: ("MODEL_EXTRACTION", self.MODEL_EXTRACTION),
            ModelTier.CODING: ("MODEL_CODING", self.MODEL_CODING),
        }
        field_name, raw_value = tier_map[tier]
        model_id = raw_value.strip()
        if not model_id:
            raise RuntimeError(f"Required model configuration {field_name} is not set.")
        return model_id

    def validate_required(self) -> None:
        """Fail fast at worker startup if mandatory sandbox variables are missing."""
        required_fields = (
            "CIRCULAR_ID",
            "AWS_S3_BUCKET_NAME",
            "CIRCULAR_S3_KEY",
            "BACKEND_API_URL",
            "SANDBOX_API_JWT",
            "TEMPORAL_TASK_QUEUE",
            "AI_GATEWAY_URL",
            "AI_GATEWAY_API_KEY",
            "MODEL_REASONING",
            "MODEL_EXTRACTION",
            "MODEL_CODING",
        )
        missing = [
            name for name in required_fields if not str(getattr(self, name)).strip()
        ]
        if missing:
            raise RuntimeError(
                f"Missing required sandbox environment variable(s): {', '.join(missing)}"
            )


settings = Settings()
