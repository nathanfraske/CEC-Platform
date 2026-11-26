"""Modular operation registry shared by the direct CLI and MCP tool discovery."""

from .ops_board import TOOLS as BOARD
from .ops_signal import TOOLS as SIGNAL
from .ops_bulk import TOOLS as BULK

TOOLS = {tool.name: tool for tool in [*BULK, *BOARD, *SIGNAL]}
if len(TOOLS) != len(BULK) + len(BOARD) + len(SIGNAL):
    raise RuntimeError("Duplicate board operation names")


def describe(tool):
    return dict(
        name=tool.name, topic=tool.topic, description=tool.description, inputSchema=tool.schema()
    )
