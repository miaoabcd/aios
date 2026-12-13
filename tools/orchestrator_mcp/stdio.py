"""Run a tool server without importing any orchestration or worker code."""

from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server


async def serve(server: Server[object, object]) -> None:
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())
