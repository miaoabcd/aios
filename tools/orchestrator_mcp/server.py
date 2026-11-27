"""Expose the authorized orchestration tools over a controller-owned stdio pipe."""

import argparse
import asyncio
import os
from collections.abc import Callable, Mapping
from pathlib import Path

from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool
from pymongo import MongoClient
from pymongo.errors import PyMongoError

from core.documents import Document
from core.master_tool_guard import (
    DEFAULT_POLICY,
    GATEWAY,
    check_tool_list,
    load_allowed_operations,
)
from tools.telegram_ingress import load_telegram_context
from workflows.pipeline import LocalWorker, Role
from workflows.plans import FixPlan, LocalPlanSubmission, RequestContext


def build_server(policy: Path, workers: Mapping[str, LocalWorker], submission: LocalPlanSubmission | None = None) -> Server[object, object]:
    allowed = load_allowed_operations(policy)
    server: Server[object, object] = Server(GATEWAY)

    def list_agents() -> Document:
        return {"agents": [
            {"id": name, "engine": worker.engine, "roles": sorted(worker.roles)}
            for name, worker in sorted(workers.items())
        ]}

    agent_list = Tool(name="list_agents", description="List configured worker IDs, engines and roles.",
                      inputSchema={"type": "object", "properties": {}, "additionalProperties": False})
    handlers: dict[str, tuple[Tool, Callable[..., Mapping[str, object]]]] = {agent_list.name: (agent_list, list_agents)}
    if submission is not None:
        submit = Tool(name="submit_plan", description="Register a one-round fix and review plan for the bound request.",
                      inputSchema=FixPlan.model_json_schema())
        handlers[submit.name] = (submit, submission.submit)
        status = Tool(
            name="get_task_status", description="Read the last recorded progress of this request's run.",
            inputSchema={"type": "object", "additionalProperties": False,
                         "properties": {"run_id": {"type": "string", "minLength": 1, "maxLength": 128}}},
        )
        handlers[status.name] = (status, submission.get_task_status)
        result = Tool(name="get_task_result", description="Read this request's verified patch, tests and review, or its recorded progress.",
                      inputSchema=status.inputSchema)
        handlers[result.name] = (result, submission.get_task_result)
    enabled = {name: entry for name, entry in handlers.items() if name in allowed}
    check_tool_list(allowed, server.name, (tool.name for tool, _ in enabled.values()))

    def verify_policy() -> None:
        if load_allowed_operations(policy)!=allowed:
            raise ValueError("Tool policy changed; reconnect and validate inventory")
        check_tool_list(allowed,server.name,enabled)

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        verify_policy()
        return [tool for tool, _ in enabled.values()]

    @server.call_tool()
    async def call_tool(name: str, arguments: Document) -> Document:
        verify_policy()
        if name not in enabled:
            raise ValueError("Operation is not authorized")
        _, handler = enabled[name]
        return dict(await asyncio.to_thread(handler, **arguments))

    return server


async def serve(server: Server[object, object]) -> None:
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


class _Arguments(argparse.Namespace):
    config: Path = DEFAULT_POLICY
    codex_home: Path | None = None
    claude_home: Path | None = None
    request_context: Path | None = None
    telegram_request: str | None = None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--config", type=Path, default=DEFAULT_POLICY)
    _ = parser.add_argument("--codex-home", type=Path, help="Register the built-in Codex worker")
    _ = parser.add_argument("--claude-home", type=Path, help="Register the built-in Claude worker")
    binding = parser.add_mutually_exclusive_group()
    _ = binding.add_argument("--request-context", type=Path, help="Controller-owned JSON binding for one local request")
    _ = binding.add_argument("--telegram-request", help="Controller-selected ID of a received Telegram request")
    args = parser.parse_args(namespace=_Arguments())
    roles: frozenset[Role] = frozenset({"engineer", "reviewer"})
    workers: dict[str, LocalWorker] = {}
    if args.codex_home is not None:
        workers["codex"] = LocalWorker("codex", args.codex_home, roles)
    if args.claude_home is not None:
        workers["claude"] = LocalWorker("claude", args.claude_home, roles)
    if args.request_context is None and args.telegram_request is None:
        asyncio.run(serve(build_server(args.config, workers)))
        return
    uri = os.environ.get("AIOS_MONGO_URI")
    if not uri:
        parser.error("A request binding requires AIOS_MONGO_URI with an explicit database")
    try:
        with MongoClient[Document](uri, serverSelectionTimeoutMS=5000, w=1, journal=True) as client:
            db = client.get_default_database()
            if args.telegram_request is not None:
                context = load_telegram_context(db, args.telegram_request)
            elif args.request_context is not None:
                context = RequestContext.model_validate_json(args.request_context.read_bytes())
            else:
                parser.error("Missing request binding")
            submission = LocalPlanSubmission(db, context, workers)
            asyncio.run(serve(build_server(args.config, workers, submission)))
    except PyMongoError:
        parser.error("Invalid or unavailable submission database")


if __name__ == "__main__":
    from core.emergency import writer_session

    with writer_session():
        main()
