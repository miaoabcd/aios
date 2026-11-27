"""Worker-facing computer-use MCP. The controller binds one grant at launch."""

import argparse
import asyncio
import base64
import os
from pathlib import Path

from mcp.server.lowlevel import Server
from mcp.types import ImageContent, TextContent, Tool

from core.documents import Document
from core.resources import default_resource_root, use_resource
from core.tool_receipts import record
from tools.orchestrator_mcp.server import serve

from .desktop import TOOLS, Desktop
from .policy import Policy


class Arguments(argparse.Namespace):
    root: Path = Path()
    display: int = 0
    resource_root: Path = Path()
    scheduler_run: str | None = None
    grant: str = ""
    grant_file: Path | None = None
    audit_file: Path | None = None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--root", required=True, type=Path)
    _ = parser.add_argument("--display", required=True, type=int)
    _ = parser.add_argument("--audit-file", type=Path)
    _ = parser.add_argument("--scheduler-run")
    _ = parser.add_argument(
        "--resource-root", type=Path, default=default_resource_root()
    )
    source = parser.add_mutually_exclusive_group(required=True)
    _ = source.add_argument("--grant")
    _ = source.add_argument("--grant-file", type=Path)
    args = parser.parse_args(namespace=Arguments())
    if args.grant_file is not None:
        path = args.grant_file
        if (
            path.resolve() != path
            or not path.is_file()
            or path.stat().st_uid != os.getuid()
            or path.stat().st_mode & 0o077
        ):
            parser.error(
                "Use a private absolute grant file belonging to the controller"
            )
        args.grant = path.read_text().strip()
    policy = Policy(args.root, args.display)
    desktop = Desktop(policy)
    server: Server[object, object] = Server("computer-use")

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return [
            Tool(name=name, inputSchema=model.model_json_schema())
            for name, model in TOOLS.items()
        ]

    def perform(name: str, arguments: Document) -> list[ImageContent | TextContent]:
        if name not in TOOLS:
            raise ValueError("Unknown desktop operation")
        with policy.action(args.grant, name):
            validate_owner()
            result = desktop.perform(name, arguments)
            record(
                args.audit_file,
                name,
                result if isinstance(result, bytes) else result.encode(),
            )
        if isinstance(result, bytes):
            return [
                ImageContent(
                    type="image",
                    mimeType="image/png",
                    data=base64.b64encode(result).decode(),
                )
            ]
        return [TextContent(type="text", text=result)]

    @server.call_tool(validate_input=False)
    async def call_tool(
        name: str, arguments: Document
    ) -> list[ImageContent | TextContent]:
        return await asyncio.to_thread(perform, name, arguments)

    with (
        use_resource(
            args.resource_root, f"desktop:{args.display}", args.scheduler_run
        ) as validate_owner,
        policy.connect(args.grant),
    ):
        asyncio.run(serve(server))


if __name__ == "__main__":
    main()
