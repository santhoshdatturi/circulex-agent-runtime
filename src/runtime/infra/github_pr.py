from contextlib import nullcontext

import httpx
from pydantic import BaseModel


class _GitHubPrResponse(BaseModel):
    number: int
    html_url: str


class GitHubPrClient:
    """Idempotent GitHub Pull Request client using short-lived installation tokens."""

    def __init__(
        self,
        *,
        api_base_url: str = "https://api.github.com",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_base = api_base_url.rstrip("/")
        self._http_client = http_client

    @staticmethod
    def _headers(token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    async def _request(
        self,
        method: str,
        path: str,
        *,
        token: str,
        params: dict[str, str] | None = None,
        json_body: dict[str, object] | None = None,
    ) -> object:
        url = f"{self._api_base}{path}"
        headers = self._headers(token)
        client_cm = (
            nullcontext(self._http_client)
            if self._http_client is not None
            else httpx.AsyncClient(timeout=30.0)
        )
        async with client_cm as client:
            resp = await client.request(
                method, url, headers=headers, params=params, json=json_body
            )
            resp.raise_for_status()
            return resp.json()

    async def ensure_pull_request(
        self,
        *,
        full_name: str,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str,
        token: str,
    ) -> tuple[int, str]:
        """
        Create a PR or update the existing open PR for `head_branch`, returning
        `(pr_number, html_url)`.
        """
        owner = full_name.split("/", maxsplit=1)[0]
        existing = await self._request(
            "GET",
            f"/repos/{full_name}/pulls",
            token=token,
            params={"head": f"{owner}:{head_branch}", "state": "open"},
        )
        if isinstance(existing, list) and existing:
            pr_number = _GitHubPrResponse.model_validate(existing[0]).number
            updated = await self._request(
                "PATCH",
                f"/repos/{full_name}/pulls/{pr_number}",
                token=token,
                json_body={"title": title, "body": body},
            )
            pr = _GitHubPrResponse.model_validate(updated)
            return pr.number, pr.html_url

        created = await self._request(
            "POST",
            f"/repos/{full_name}/pulls",
            token=token,
            json_body={
                "title": title,
                "body": body,
                "head": head_branch,
                "base": base_branch,
            },
        )
        pr = _GitHubPrResponse.model_validate(created)
        return pr.number, pr.html_url

    async def post_pr_comment(
        self,
        *,
        full_name: str,
        pr_number: int,
        body: str,
        token: str,
    ) -> None:
        """Post a status/verification comment on an existing PR."""
        await self._request(
            "POST",
            f"/repos/{full_name}/issues/{pr_number}/comments",
            token=token,
            json_body={"body": body},
        )
