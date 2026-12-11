"""MCP stdio shim forwarding tool and resource calls to the shared daemon."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import mcp.server.lowlevel as lowlevel
import mcp.server.stdio as mcp_stdio
import mcp.types as types

from opennebula_cli.mcp.bootstrap import ensure_daemon
from opennebula_cli.mcp.client import AsyncDaemonRpcClient, DaemonRpcError
from opennebula_cli.mcp.config import McpConfig, SessionSelector
from opennebula_cli.mcp.tools import RESOURCE_SPECS, TOOL_SPECS
from opennebula_cli.versioning import app_version


def build_stdio_mcp_server(
    rpc: AsyncDaemonRpcClient,
    session: SessionSelector,
) -> lowlevel.Server[Any]:
    """Create the low-level stdio MCP server backed by the shared daemon."""

    async def on_list_tools(
        _ctx: Any, _params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=spec.name,
                    description=spec.description,
                    input_schema=spec.input_schema,
                    annotations=types.ToolAnnotations(
                        read_only_hint=spec.read_only,
                        destructive_hint=spec.destructive,
                        idempotent_hint=spec.idempotent,
                    ),
                )
                for spec in TOOL_SPECS
            ]
        )

    async def on_call_tool(
        _ctx: Any, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        arguments = dict(params.arguments or {})
        try:
            result = await rpc.call_tool(params.name, arguments, session=session)
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=json.dumps(result, indent=2, default=str),
                    )
                ],
                structured_content=result,
                is_error=False,
            )
        except DaemonRpcError as exc:
            err_payload = exc.detail or {"type": exc.error_type, "message": str(exc)}
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=json.dumps(err_payload, indent=2, default=str),
                    )
                ],
                structured_content=err_payload,
                is_error=True,
            )
        except Exception as exc:
            err_payload = {"type": type(exc).__name__, "message": str(exc)}
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=json.dumps(err_payload, indent=2, default=str),
                    )
                ],
                structured_content=err_payload,
                is_error=True,
            )

    async def on_list_resources(
        _ctx: Any, _params: types.PaginatedRequestParams | None
    ) -> types.ListResourcesResult:
        return types.ListResourcesResult(
            resources=[
                types.Resource(
                    uri=spec.uri,
                    name=spec.name,
                    description=spec.description,
                    mime_type=spec.mime_type,
                )
                for spec in RESOURCE_SPECS
            ]
        )

    async def on_read_resource(
        _ctx: Any, params: types.ReadResourceRequestParams
    ) -> types.ReadResourceResult:
        uri = str(params.uri)
        payload = await rpc.read_resource(uri, session=session)
        return types.ReadResourceResult(
            contents=[
                types.TextResourceContents(
                    uri=uri,
                    mime_type="application/json",
                    text=json.dumps(payload, indent=2, default=str),
                )
            ]
        )

    return lowlevel.Server(
        "opennebula-mcp",
        version=app_version(),
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
        on_list_resources=on_list_resources,
        on_read_resource=on_read_resource,
    )


async def _serve_stdio_async(config: McpConfig, session: SessionSelector) -> int:
    meta = ensure_daemon(config)
    client_id = f"stdio_{uuid.uuid4().hex[:12]}"
    resolved_session = (
        session
        if session.session_id
        else session.model_copy(update={"session_id": client_id})
    )
    async with AsyncDaemonRpcClient(meta) as rpc:
        await rpc.connect(client_id)
        try:
            server = build_stdio_mcp_server(rpc, resolved_session)
            async with mcp_stdio.stdio_server() as (read_stream, write_stream):
                await server.run(
                    read_stream,
                    write_stream,
                    server.create_initialization_options(),
                )
        finally:
            try:
                await rpc.disconnect(client_id)
            except Exception:
                pass
    return 0


def run_stdio_shim(config: McpConfig, session: SessionSelector) -> int:
    """Auto-spawn/connect to the shared daemon and serve MCP over stdio."""

    return asyncio.run(_serve_stdio_async(config, session))
