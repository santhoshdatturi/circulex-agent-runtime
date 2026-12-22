import asyncio
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

import httpx

from runtime.config import settings
from runtime.schemas.temporal import (
    SandboxAiUsageItem,
    SandboxGitHubTokensResponse,
    SandboxMcpServer,
    SandboxMcpServersResponse,
    SandboxUsageIngestRequest,
    SandboxUsageIngestResponse,
    ScopedGitHubToken,
)


def _normalize_v1_base(backend_api_url: str) -> str:
    base = backend_api_url.rstrip("/")
    return base if base.endswith("/v1") else f"{base}/v1"


class BackendSandboxClient:
    """
    Client for the sandbox-authenticated circulex-backend endpoints:
    - POST /v1/internal/sandboxes/{circular_id}/github-token
    - POST /v1/internal/sandboxes/{circular_id}/mcp-servers
    - POST /v1/internal/sandboxes/{circular_id}/usage
    """

    def __init__(
        self,
        *,
        backend_api_url: str,
        circular_id: str,
        sandbox_api_jwt: str,
        refresh_margin_seconds: int = 300,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._v1_base = _normalize_v1_base(backend_api_url)
        self._circular_id = circular_id
        self._sandbox_api_jwt = sandbox_api_jwt
        self._refresh_margin = timedelta(seconds=refresh_margin_seconds)
        self._http_client = http_client
        self._cached_tokens: list[ScopedGitHubToken] | None = None
        self._refresh_lock = asyncio.Lock()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._sandbox_api_jwt}"}

    def _tokens_need_refresh(self) -> bool:
        if self._cached_tokens is None:
            return True
        now = datetime.now(UTC)
        return any(
            (token.expires_at.astimezone(UTC) - now) <= self._refresh_margin
            for token in self._cached_tokens
        )

    async def _post_json(
        self, path: str, *, json_body: dict[str, object] | None = None
    ) -> dict[str, object]:
        url = f"{self._v1_base}{path}"
        client_cm = (
            nullcontext(self._http_client)
            if self._http_client is not None
            else httpx.AsyncClient(timeout=30.0)
        )
        async with client_cm as client:
            resp = await client.post(
                url,
                headers=self._headers(),
                json=json_body,
            )
            resp.raise_for_status()
            return resp.json()

    async def get_github_tokens(
        self, *, force_refresh: bool = False
    ) -> list[ScopedGitHubToken]:
        """Return cached 1-hour GitHub tokens, refreshing automatically near expiry."""
        if not force_refresh and not self._tokens_need_refresh():
            return list(self._cached_tokens or [])

        async with self._refresh_lock:
            if force_refresh or self._tokens_need_refresh():
                raw = await self._post_json(
                    f"/internal/sandboxes/{self._circular_id}/github-token"
                )
                parsed = SandboxGitHubTokensResponse.model_validate(raw)
                self._cached_tokens = parsed.tokens
            return list(self._cached_tokens or [])

    async def get_token_for_repository(self, full_name: str) -> str:
        """Return a fresh installation token scoped to `full_name` (`owner/repo`)."""
        tokens = await self.get_github_tokens()
        for item in tokens:
            if full_name in item.repositories:
                return item.token
        raise LookupError(
            f"No scoped GitHub installation token available for repository {full_name!r}."
        )

    async def get_mcp_servers(self) -> list[SandboxMcpServer]:
        """Fetch active team MCP servers and resolved outbound auth headers."""
        raw = await self._post_json(
            f"/internal/sandboxes/{self._circular_id}/mcp-servers"
        )
        parsed = SandboxMcpServersResponse.model_validate(raw)
        return parsed.servers

    async def report_ai_usage(
        self, events: list[SandboxAiUsageItem]
    ) -> SandboxUsageIngestResponse | None:
        """Report LLM token usage events for this circular to circulex-backend."""
        if not events:
            return None
        payload = SandboxUsageIngestRequest(events=events)
        raw = await self._post_json(
            f"/internal/sandboxes/{self._circular_id}/usage",
            json_body=payload.model_dump(mode="json"),
        )
        return SandboxUsageIngestResponse.model_validate(raw)


_http_client: httpx.AsyncClient | None = None
_backend_client: BackendSandboxClient | None = None


async def init_backend_client() -> BackendSandboxClient:
    """Initialize the shared httpx client and BackendSandboxClient for the worker."""
    global _http_client, _backend_client
    if _backend_client is None:
        _http_client = httpx.AsyncClient(timeout=30.0)
        _backend_client = BackendSandboxClient(
            backend_api_url=settings.BACKEND_API_URL,
            circular_id=settings.CIRCULAR_ID,
            sandbox_api_jwt=settings.SANDBOX_API_JWT,
            refresh_margin_seconds=settings.TOKEN_REFRESH_MARGIN_SECONDS,
            http_client=_http_client,
        )
    return _backend_client


def get_backend_client() -> BackendSandboxClient:
    """Return the worker-scoped BackendSandboxClient."""
    if _backend_client is None:
        raise RuntimeError(
            "BackendSandboxClient is not initialized. Call init_backend_client() first."
        )
    return _backend_client


async def close_backend_client() -> None:
    """Close the shared httpx client and clear cached tokens on worker shutdown."""
    global _http_client, _backend_client
    _backend_client = None
    if _http_client is not None:
        await _http_client.aclose()
        _http_client = None
