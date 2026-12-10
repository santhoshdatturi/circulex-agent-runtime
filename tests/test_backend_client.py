import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from runtime.infra.backend_client import BackendSandboxClient


async def test_backend_client_normalizes_v1_and_caches_github_tokens() -> None:
    calls: list[str] = []
    expires_far = (datetime.now(UTC) + timedelta(minutes=50)).isoformat()
    expires_soon = (datetime.now(UTC) + timedelta(minutes=1)).isoformat()

    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        calls.append(str(request.url))
        assert request.headers["Authorization"] == "Bearer test-jwt"
        call_count += 1
        exp = expires_soon if call_count == 1 else expires_far
        return httpx.Response(
            200,
            json={
                "circular_id": "circ-123",
                "tokens": [
                    {
                        "github_installation_id": 987654,
                        "token": f"ghs_tok_{call_count}",
                        "expires_at": exp,
                        "repositories": ["bank-org/core-rules"],
                    }
                ],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        # Case 1: BACKEND_API_URL already ends with /v1 -> no /v1/v1 duplication
        client = BackendSandboxClient(
            backend_api_url="https://api.circulex.test/v1/",
            circular_id="circ-123",
            sandbox_api_jwt="test-jwt",
            refresh_margin_seconds=300,
            http_client=http_client,
        )
        # First fetch returns token expiring in 1m (< 5m margin)
        tok1 = await client.get_token_for_repository("bank-org/core-rules")
        assert tok1 == "ghs_tok_1"
        assert (
            calls[-1]
            == "https://api.circulex.test/v1/internal/sandboxes/circ-123/github-token"
        )

        # Second call refreshes because tok1 was within margin -> gets tok2 (50m TTL)
        tok2 = await client.get_token_for_repository("bank-org/core-rules")
        assert tok2 == "ghs_tok_2"

        # Third call uses cached tok2 without another HTTP request
        tok3 = await client.get_token_for_repository("bank-org/core-rules")
        assert tok3 == "ghs_tok_2"
        assert len(calls) == 2

        with pytest.raises(LookupError, match="other-org/missing"):
            await client.get_token_for_repository("other-org/missing")


async def test_backend_client_fetches_mcp_servers_without_v1_suffix() -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "circular_id": "circ-123",
                "servers": [
                    {
                        "id": "srv-1",
                        "name": "core-banking",
                        "url": "https://mcp.bank.test/core",
                        "transport": "streamable_http",
                        "headers": {"Authorization": "Bearer bank-secret"},
                    },
                    {
                        "id": "srv-2",
                        "name": "maker-checker",
                        "url": "https://mcp.bank.test/mc",
                        "transport": "streamable_http",
                        "headers": {"X-Api-Key": "mc-key"},
                    },
                ],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = BackendSandboxClient(
            backend_api_url="https://api.circulex.test",
            circular_id="circ-123",
            sandbox_api_jwt="test-jwt",
            http_client=http_client,
        )
        servers = await client.get_mcp_servers()

    assert requested_urls == [
        "https://api.circulex.test/v1/internal/sandboxes/circ-123/mcp-servers"
    ]
    assert [s.name for s in servers] == ["core-banking", "maker-checker"]
    assert servers[0].headers == {"Authorization": "Bearer bank-secret"}


async def test_backend_client_coalesces_concurrent_refreshes_and_caches_empty_list() -> (
    None
):
    http_calls = 0

    def empty_handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(200, json={"circular_id": "circ-123", "tokens": []})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(empty_handler)
    ) as http_client:
        client = BackendSandboxClient(
            backend_api_url="https://api.circulex.test/v1",
            circular_id="circ-123",
            sandbox_api_jwt="test-jwt",
            http_client=http_client,
        )
        results = await asyncio.gather(*(client.get_github_tokens() for _ in range(5)))
        assert results == [[], [], [], [], []]
        # Second sequential call also hits empty-list cache
        assert await client.get_github_tokens() == []
        assert http_calls == 1
