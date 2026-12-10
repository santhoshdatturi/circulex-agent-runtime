from urllib.parse import urlparse

from strands.models.gemini import GeminiModel
from strands.models.openai import OpenAIModel

from runtime.config import ModelTier, settings


def build_model(
    tier: ModelTier = ModelTier.REASONING,
    *,
    temperature: float = 0.0,
) -> OpenAIModel | GeminiModel:
    """
    Deterministically construct a Strands model bound to the configured AI Gateway.
    Uses native `GeminiModel` for Google AI Studio so multi-turn tool `thought_signature`
    metadata is preserved, and `OpenAIModel` for all OpenAI-compatible gateways.
    """
    gateway_url = settings.AI_GATEWAY_URL.strip().rstrip("/")
    if not gateway_url:
        raise RuntimeError("Required AI_GATEWAY_URL is not set.")

    api_key = settings.resolve_ai_gateway_api_key()
    model_id = settings.resolve_model_id(tier)

    if urlparse(gateway_url).hostname == "generativelanguage.googleapis.com":
        return GeminiModel(
            client_args={"api_key": api_key},
            model_id=model_id,
            params={"temperature": temperature},
        )

    return OpenAIModel(
        client_args={"base_url": gateway_url, "api_key": api_key},
        model_id=model_id,
        params={"temperature": temperature},
    )
