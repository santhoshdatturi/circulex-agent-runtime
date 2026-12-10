import json

import httpx

from runtime.infra.github_pr import GitHubPrClient


async def test_github_pr_client_creates_then_updates_existing_pr() -> None:
    calls: list[tuple[str, str]] = []
    open_prs: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        assert request.headers["Authorization"] == "Bearer ghs_token"

        if request.method == "GET":
            return httpx.Response(200, json=open_prs)
        if request.method == "POST" and request.url.path.endswith("/pulls"):
            payload = json.loads(request.content)
            pr = {
                "number": 42,
                "html_url": "https://github.com/bank-org/core/pull/42",
                "title": payload["title"],
            }
            open_prs.append(pr)
            return httpx.Response(201, json=pr)
        if request.method == "PATCH":
            return httpx.Response(
                200,
                json={
                    "number": 42,
                    "html_url": "https://github.com/bank-org/core/pull/42",
                },
            )
        if request.method == "POST" and request.url.path.endswith("/comments"):
            return httpx.Response(201, json={"id": 1})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        pr_client = GitHubPrClient(http_client=http_client)

        num1, url1 = await pr_client.ensure_pull_request(
            full_name="bank-org/core",
            head_branch="circulex/circ-1",
            base_branch="main",
            title="Update AML threshold",
            body="Initial PR body",
            token="ghs_token",
        )
        assert (num1, url1) == (42, "https://github.com/bank-org/core/pull/42")

        # Second call updates existing open PR instead of creating a duplicate
        num2, url2 = await pr_client.ensure_pull_request(
            full_name="bank-org/core",
            head_branch="circulex/circ-1",
            base_branch="main",
            title="Update AML threshold",
            body="Updated PR body",
            token="ghs_token",
        )
        assert (num2, url2) == (42, "https://github.com/bank-org/core/pull/42")

        await pr_client.post_pr_comment(
            full_name="bank-org/core",
            pr_number=42,
            body="Applied review feedback.",
            token="ghs_token",
        )

    assert calls == [
        ("GET", "/repos/bank-org/core/pulls"),
        ("POST", "/repos/bank-org/core/pulls"),
        ("GET", "/repos/bank-org/core/pulls"),
        ("PATCH", "/repos/bank-org/core/pulls/42"),
        ("POST", "/repos/bank-org/core/issues/42/comments"),
    ]
