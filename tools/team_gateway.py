"""Expose only the registered operations for one controller-bound collaboration request."""

import asyncio
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import cast

from mcp.server.lowlevel import Server
from mcp.types import Tool

from core.accounts import Accounts
from core.documents import Document, document, string_field
from core.identifiers import Name
from core.master_tool_guard import GATEWAY, check_tool_list, load_allowed_operations
from core.project_overview import project_overview
from core.team_policy import PolicyModel, Proposal, TeamRequest
from workers.mcp import StdioTool
from workflows.collaboration import Collaboration
from workflows.publishing import Publishing

TEAM_TOOLS = Path(__file__).resolve().parents[1] / "config/team_tools.yaml"


class PublishReference(PolicyModel):
    reference: Name


def gateway(
    team: Collaboration,
    request: TeamRequest,
    resources: Mapping[str, StdioTool],
    policy: Path = TEAM_TOOLS,
    *,
    publish_reference: str | None = None,
) -> Server[object, object]:
    allowed = load_allowed_operations(policy)
    empty: Document = {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }

    def submit(args: Document) -> Document:
        if publish_reference is not None:
            raise ValueError("This request is bound to a reviewed draft")
        choice = Proposal.model_validate(args)
        # The trusted request retains control of task objective, resources, roles, class and overrides.
        chosen = request.planned(choice)
        return team.submit(chosen, resources)

    def artifacts() -> Document:
        values = team.result()
        proofs = values.get("worker_results")
        return {
            "run_id": team.ctx.run_id,
            "artifacts": [document(v)["hashes"] for v in cast(list[object], proofs)]
            if isinstance(proofs, list)
            else [],
        }

    accounts = Accounts(team.db, team.ctx, team.policy)
    publisher = Publishing(accounts)
    def request_publish(args: Document) -> Document:
        reference = PublishReference.model_validate(args).reference
        if publish_reference is not None and reference != publish_reference:
            raise ValueError("Draft reference differs from the requested approval")
        return publisher.request(reference)

    ops: dict[str, tuple[Document, Callable[[Document], Document]]] = {
        "list_agents": (
            empty,
            lambda _: {"agents": team.registry.inventory(request.data_class)},
        ),
        "submit_plan": (Proposal.model_json_schema(), submit),
        "get_task_status": (empty, lambda _: team.status()),
        "get_task_result": (empty, lambda _: team.result()),
        "list_artifacts": (empty, lambda _: artifacts()),
        "list_accounts": (
            empty,
            lambda _: {
                "accounts": [
                    accounts.info(string_field(r, "_id"))
                    for r in team.db.accounts.find(accounts.scope, {"_id": 1})
                ]
            },
        ),
        "list_drafts": (
            empty,
            lambda _: {
                "drafts": list(
                    team.db.content_drafts.find(
                        {**accounts.scope, "run_id": team.ctx.run_id},
                        {"_id": 1, "snapshot": 1, "status": 1},
                    )
                )
            },
        ),
        "request_publish": (
            PublishReference.model_json_schema(),
            request_publish,
        ),
        "get_project_context": (empty, lambda _: {**team.store.memory(),
            "project": project_overview(team.db, team.ctx, team.policy, model_grade=request.data_class)}),
    }
    server: Server[object, object] = Server(GATEWAY)

    def check() -> None:
        current = load_allowed_operations(policy)
        if current != allowed:
            _ = team.db.management_alerts.update_one(
                {"_id": "tool-policy/" + team.ctx.run_id},
                {
                    "$set": {
                        "reason": "tool_inventory_changed",
                        "observed_at": time.time(),
                        "request_id": team.ctx.request_id,
                    }
                },
                upsert=True,
            )
            raise ValueError("Tool policy changed; reconnect and validate inventory")
        check_tool_list(allowed, GATEWAY, ops)

    check()

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        check()
        return [
            Tool(name=k, description=k.replace("_", " "), inputSchema=v[0])
            for k, v in ops.items()
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: Document) -> Document:
        check()
        if name not in allowed:
            raise ValueError("Tool denied")
        if name not in ("submit_plan", "request_publish") and arguments:
            raise ValueError("Management reads are bound to the original request")
        return await asyncio.to_thread(ops[name][1], arguments)

    return server
