from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any

import boto3
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class ModelTier(StrEnum):
    """Deterministic model tiers used by Circulex agents and Goose."""

    REASONING = "reasoning"
    EXTRACTION = "extraction"
    CODING = "coding"


@lru_cache(maxsize=4)
def _fetch_ssm_parameter(param_name: str, region_name: str) -> str:
    client = boto3.client("ssm", region_name=region_name)
    response = client.get_parameter(Name=param_name, WithDecryption=True)
    return str(response["Parameter"]["Value"]).strip()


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
    AI_GATEWAY_API_KEY_SSM_PARAM: str = "/circulex/sandbox/ai-gateway-api-key"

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

    def resolve_ai_gateway_api_key(self, *, ssm_client: Any | None = None) -> str:
        """Read `AI_GATEWAY_API_KEY` from env first, else AWS SSM Parameter Store."""
        direct_key = self.AI_GATEWAY_API_KEY.strip()
        if direct_key:
            return direct_key

        param_name = self.AI_GATEWAY_API_KEY_SSM_PARAM.strip()
        if not param_name:
            raise RuntimeError(
                "AI_GATEWAY_API_KEY is empty and AI_GATEWAY_API_KEY_SSM_PARAM is unset."
            )

        if ssm_client is not None:
            response = ssm_client.get_parameter(Name=param_name, WithDecryption=True)
            value = str(response["Parameter"]["Value"]).strip()
        else:
            value = _fetch_ssm_parameter(param_name, self.AWS_REGION)

        if not value:
            raise RuntimeError(
                f"SSM parameter {param_name!r} returned an empty API key."
            )
        return value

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
