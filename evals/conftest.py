from __future__ import annotations

import os
from pathlib import Path

import pytest

from runtime.config import settings

DATASETS_DIR = Path(__file__).resolve().parent / "datasets"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-e2e-coding",
        action="store_true",
        default=False,
        help="Run end-to-end coding agent workspace evaluations.",
    )
    parser.addoption(
        "--coding-mode",
        action="store",
        default="strands",
        choices=("strands", "goose", "mock"),
        help="Coding backend for e2e coding evals (default: strands).",
    )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "e2e_coding: End-to-end coding agent evals requiring --run-e2e-coding.",
    )


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    if config.getoption("--run-e2e-coding"):
        return
    skip_marker = pytest.mark.skip(
        reason="Pass --run-e2e-coding to run coding E2E evals."
    )
    for item in items:
        if "e2e_coding" in item.keywords:
            item.add_marker(skip_marker)


@pytest.fixture
def require_ai_gateway() -> None:
    """Skip live LLM evals when AI Gateway credentials are absent (unless CI enforces them)."""
    has_gateway = bool(
        settings.AI_GATEWAY_URL.strip() and settings.AI_GATEWAY_API_KEY.strip()
    )
    has_models = bool(
        settings.MODEL_REASONING.strip()
        and settings.MODEL_EXTRACTION.strip()
        and settings.MODEL_CODING.strip()
    )
    if has_gateway and has_models:
        return
    if os.environ.get("CI_REQUIRE_EVALS") == "1":
        pytest.fail(
            "AI_GATEWAY_URL, AI_GATEWAY_API_KEY, and MODEL_* must be set in CI."
        )
    pytest.skip("AI Gateway credentials or MODEL_* settings are not configured.")
