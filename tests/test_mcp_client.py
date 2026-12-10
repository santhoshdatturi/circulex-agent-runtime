from contextlib import nullcontext
from typing import Any

import pytest

from runtime.infra import mcp_client as mcp_module
from runtime.infra.mcp_client import build_mcp_client, mcp_tools_session
from runtime.schemas.temporal import SandboxMcpServer


def test_build_mcp_client_namespaces_tools_by_server_name() -> None:
    server = SandboxMcpServer(
        id="srv-1",
        name="core_banking",
        url="https://mcp.bank.test/core",
        transport="streamable_http",
        headers={"Authorization": "Bearer secret"},
    )
    client = build_mcp_client(server)
    assert client._prefix == "core_banking__"


def test_mcp_tools_session_connects_multiple_servers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[str] = []

    class _FakeMcpClient(nullcontext[Any]):
        def __init__(self, server: SandboxMcpServer) -> None:
            super().__init__(self)
            self._name = server.name
            created.append(server.name)

        def list_tools_sync(self) -> list[str]:
            return [f"{self._name}__get_rule"]

    monkeypatch.setattr(mcp_module, "build_mcp_client", _FakeMcpClient)

    servers = [
        SandboxMcpServer(
            id="1", name="core", url="https://mcp.test/1", transport="streamable_http"
        ),
        SandboxMcpServer(
            id="2", name="mc", url="https://mcp.test/2", transport="streamable_http"
        ),
    ]
    with mcp_tools_session(servers) as tools:
        assert tools == ["core__get_rule", "mc__get_rule"]
    assert created == ["core", "mc"]
