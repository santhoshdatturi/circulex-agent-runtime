import contextlib
from collections.abc import Generator
from typing import Any

from strands.tools.mcp import MCPClient

from runtime.schemas.temporal import SandboxMcpServer


def build_mcp_client(server: SandboxMcpServer) -> MCPClient:
    """Create a Strands MCPClient for a single bank MCP server with namespaced tools."""
    return MCPClient(
        url=server.url,
        headers=server.headers or None,
        prefix=f"{server.name}__",
    )


@contextlib.contextmanager
def mcp_tools_session(servers: list[SandboxMcpServer]) -> Generator[list[Any]]:
    """
    Open connections to all active team MCP servers in the outer runtime and
    yield their namespaced tools for Strands agents.
    """
    if not servers:
        yield []
        return

    with contextlib.ExitStack() as stack:
        tools: list[Any] = []
        for server in servers:
            client = build_mcp_client(server)
            stack.enter_context(client)
            tools.extend(client.list_tools_sync())
        yield tools
