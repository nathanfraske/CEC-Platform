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
        instructions="Use board_review for a combined repair plan and a private session per project. Use board_intent to resolve project roles, loads and terminal identities. Preserve pcb-intent.json during edits. Use bulk_begin and bulk_open for sweeping changes. Checkpoint incomplete routing freely. Use bulk_receive on the baseline and every proposed handoff. Inspect review_state, review_scope, repair_plan and repair_queue. Use bulk_trial or bulk_trim_stub to remeasure private improvements. Detailed evidence lives in each returned run directory.",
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
