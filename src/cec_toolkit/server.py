"""MCP stdio adapter using the official SDK and the same registry as the CLI."""

import asyncio
import json

from .catalog import TOOLS
from .runtime import invoke


async def serve(workspace):
    from mcp.server.lowlevel import Server
    from mcp.server.stdio import stdio_server
    from mcp import types

    server = Server(
        "cec-board",
        instructions="Use bulk_begin and bulk_open for sweeping changes. Checkpoint incomplete routing freely and run bulk_receive on the selected final revision. Detailed evidence lives in each returned run directory.",
    )

    @server.list_tools()
    async def tools():
        return [
            types.Tool(
                name=t.name,
                description=t.description,
                inputSchema=t.schema(),
                annotations=types.ToolAnnotations(
                    destructiveHint=False, openWorldHint=False, readOnlyHint=not t.mutates_session
                ),
            )
            for t in TOOLS.values()
        ]

    @server.call_tool()
    async def call(name, arguments):
        result = await asyncio.to_thread(invoke, name, arguments, workspace)
        return types.CallToolResult(
            isError=not result["ok"],
            content=[types.TextContent(type="text", text=json.dumps(result, allow_nan=False))],
        )

    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())
