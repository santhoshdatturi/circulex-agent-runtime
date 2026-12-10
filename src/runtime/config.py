from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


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

    CIRCULEX_ROOT_DIR: Path = Path("/opt/circulex")
    HEARTBEAT_INTERVAL_SECONDS: float = Field(default=30.0, gt=0.0)
    TOKEN_REFRESH_MARGIN_SECONDS: int = Field(default=300, ge=30)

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

    def validate_required(self) -> None:
        """Fail fast at worker startup if mandatory sandbox variables are missing."""
        required_fields = (
            "CIRCULAR_ID",
            "AWS_S3_BUCKET_NAME",
            "CIRCULAR_S3_KEY",
            "BACKEND_API_URL",
            "SANDBOX_API_JWT",
            "TEMPORAL_TASK_QUEUE",
        )
        missing = [
            name for name in required_fields if not str(getattr(self, name)).strip()
        ]
        if missing:
            raise RuntimeError(
                f"Missing required sandbox environment variable(s): {', '.join(missing)}"
            )


settings = Settings()
