from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import threading
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any, override

import uvicorn
from mcp.server.mcpserver import MCPServer

from runtime.schemas.temporal import SandboxMcpServer


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _ReadyUvicornServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, ready_event: threading.Event) -> None:
        super().__init__(config)
        self._ready_event = ready_event

    @override
    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        self._ready_event.set()


def build_snapshot_mcp_server(
    snapshot: dict[str, Any],
    *,
    call_log: list[dict[str, Any]] | None = None,
) -> MCPServer:
    """Create an in-process MCPServer backed by a frozen dataset MCP snapshot."""
    policies: list[dict[str, Any]] = list(snapshot.get("policies", []))
    service_schemas: dict[str, dict[str, Any]] = dict(
        snapshot.get("service_schemas", {})
    )
    control_gaps: list[dict[str, Any]] = list(snapshot.get("control_gaps", []))
    maker_checker_params: dict[str, Any] = dict(
        snapshot.get("maker_checker_params", {})
    )

    def _record(tool_name: str, **kwargs: Any) -> None:
        if call_log is not None:
            call_log.append({"tool": tool_name, "args": kwargs})

    mcp = MCPServer("circulex-eval-bank-mcp", version="1.0.0")

    @mcp.tool(
        description="List bank compliance policies optionally filtered by regulator (e.g. RBI, SEBI) or module."
    )
    def list_compliance_policies(
        regulator: str | None = None,
        module: str | None = None,
    ) -> list[dict[str, Any]]:
        _record("list_compliance_policies", regulator=regulator, module=module)
        results = policies
        if regulator:
            target_reg = regulator.strip().upper()
            results = [
                p for p in results if str(p.get("regulator", "")).upper() == target_reg
            ]
        if module:
            target_mod = module.strip().lower()
            results = [
                p for p in results if str(p.get("module", "")).lower() == target_mod
            ]
        return results

    @mcp.tool(
        description="Get detailed threshold parameters and impacted core service for a specific policy_id."
    )
    def get_policy_detail(policy_id: str) -> dict[str, Any]:
        _record("get_policy_detail", policy_id=policy_id)
        target = policy_id.strip().upper()
        for policy in policies:
            if str(policy.get("policy_id", "")).upper() == target:
                owner = str(policy.get("owner_service", ""))
                service_schema = service_schemas.get(owner, {})
                return {
                    **policy,
                    "owner_service_config_keys": service_schema.get("config_keys", []),
                }
        return {"error": f"Unknown policy_id: {policy_id}"}

    @mcp.tool(
        description="Inspect database tables, columns, and configuration keys for a core bank service."
    )
    def inspect_service_schema(service_name: str) -> dict[str, Any]:
        _record("inspect_service_schema", service_name=service_name)
        key = service_name.strip().lower()
        schema = service_schemas.get(key)
        if schema is None:
            return {
                "error": f"Unknown service '{service_name}'.",
                "available_services": list(service_schemas.keys()),
            }
        return schema

    @mcp.tool(
        description="Return pending regulatory control gaps optionally filtered by regulator."
    )
    def list_controls_gap_report(regulator: str | None = None) -> list[dict[str, Any]]:
        _record("list_controls_gap_report", regulator=regulator)
        if not regulator:
            return control_gaps
        target = regulator.strip().upper()
        return [
            g for g in control_gaps if str(g.get("regulator", "")).upper() == target
        ]

    @mcp.tool(description="Return compliance analyst maker-checker parameters.")
    def get_maker_checker_params() -> str:
        _record("get_maker_checker_params")
        return json.dumps(maker_checker_params, indent=2)

    return mcp


@contextlib.asynccontextmanager
async def replay_mcp_server(
    snapshot: dict[str, Any] | Path,
    *,
    server_name: str = "bank_mcp",
    call_log: list[dict[str, Any]] | None = None,
) -> AsyncGenerator[SandboxMcpServer]:
    """Serve a frozen MCP snapshot over streamable_http on localhost for eval runs."""
    resolved_snapshot = (
        json.loads(await asyncio.to_thread(snapshot.read_text, encoding="utf-8"))
        if isinstance(snapshot, Path)
        else snapshot
    )
    mcp = build_snapshot_mcp_server(resolved_snapshot, call_log=call_log)
    port = _find_free_port()
    app = mcp.streamable_http_app()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    ready = threading.Event()
    server = _ReadyUvicornServer(config, ready)

    thread = threading.Thread(
        target=asyncio.run,
        args=(server.serve(),),
        name="eval-mcp-replay-server",
        daemon=True,
    )
    thread.start()
    await asyncio.to_thread(ready.wait, 10.0)
    if not ready.is_set():
        server.should_exit = True
        raise RuntimeError("Eval MCP replay server failed to start within 10s.")

    try:
        yield SandboxMcpServer(
            id="eval-mcp-1",
            name=server_name,
            url=f"http://127.0.0.1:{port}/mcp",
            transport="streamable_http",
            headers={},
        )
    finally:
        server.should_exit = True
        await asyncio.to_thread(thread.join, 2.0)
