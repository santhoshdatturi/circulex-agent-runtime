from unittest.mock import MagicMock

import pytest
from strands.models.openai import OpenAIModel

from runtime.agents import model_factory
from runtime.agents.model_factory import build_model
from runtime.config import ModelTier, Settings


def _make_settings(**overrides: str) -> Settings:
    return Settings(
        CIRCULAR_ID=overrides.get("CIRCULAR_ID", "circ-1"),
        AWS_S3_BUCKET_NAME=overrides.get("AWS_S3_BUCKET_NAME", "circulex"),
        CIRCULAR_S3_KEY=overrides.get("CIRCULAR_S3_KEY", "circulars/t1/c.pdf"),
        BACKEND_API_URL=overrides.get(
            "BACKEND_API_URL", "https://api.circulex.test/v1"
        ),
        SANDBOX_API_JWT=overrides.get("SANDBOX_API_JWT", "jwt"),
        TEMPORAL_TASK_QUEUE=overrides.get("TEMPORAL_TASK_QUEUE", "sandbox-circ-1"),
        AI_GATEWAY_URL=overrides.get(
            "AI_GATEWAY_URL", "https://gateway.circulex.test/v1"
        ),
        AI_GATEWAY_API_KEY=overrides.get("AI_GATEWAY_API_KEY", "gw-secret"),
        MODEL_REASONING=overrides.get("MODEL_REASONING", "anthropic/claude-sonnet-4"),
        MODEL_EXTRACTION=overrides.get("MODEL_EXTRACTION", "openai/gpt-4.1-mini"),
        MODEL_CODING=overrides.get("MODEL_CODING", "anthropic/claude-sonnet-4"),
    )


def test_resolve_ai_gateway_api_key_prefers_env_then_ssm() -> None:
    cfg = _make_settings(AI_GATEWAY_API_KEY="env-key")
    assert cfg.resolve_ai_gateway_api_key() == "env-key"

    ssm_cfg = _make_settings(AI_GATEWAY_API_KEY="")
    fake_ssm = MagicMock()
    fake_ssm.get_parameter.return_value = {"Parameter": {"Value": "ssm-key"}}
    assert ssm_cfg.resolve_ai_gateway_api_key(ssm_client=fake_ssm) == "ssm-key"
    fake_ssm.get_parameter.assert_called_once_with(
        Name="/circulex/sandbox/ai-gateway-api-key", WithDecryption=True
    )


def test_build_model_returns_deterministic_openai_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _make_settings()
    assert cfg.resolve_model_id(ModelTier.EXTRACTION) == "openai/gpt-4.1-mini"
    assert cfg.resolve_model_id(ModelTier.REASONING) == "anthropic/claude-sonnet-4"

    monkeypatch.setattr(model_factory, "settings", cfg)
    model = build_model(ModelTier.EXTRACTION)
    assert isinstance(model, OpenAIModel)
    assert model.config["model_id"] == "openai/gpt-4.1-mini"

    monkeypatch.setattr(model_factory, "settings", _make_settings(AI_GATEWAY_URL=""))
    with pytest.raises(RuntimeError, match="AI_GATEWAY_URL"):
        build_model(ModelTier.REASONING)
