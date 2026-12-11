"""Trusted terminal and request-scoped MCP entry points for the collaboration controller."""

import argparse
import asyncio
import json
import os
import time
from pathlib import Path

from pydantic import TypeAdapter
from pymongo import MongoClient
from pymongo.database import Database
from pymongo.errors import PyMongoError

from core.agent_registry import WorkerBlocked
from core.approvals import ACTION_BYTES, Approval
from core.controller_config import Config
from core.documents import Document, document
from core.model_manager import WaitingMaster
from core.project_budget import ProjectLimitReached
from core.project_models import ProjectDataDenied
from core.project_overview import project_overview
from core.team_policy import (
    DataClass,
    Management,
    Proposal,
    Role,
    TeamRequest,
    bounded_response,
    safe_name,
)
from tools.orchestrator_mcp.server import serve
from tools.team_gateway import gateway
from workers.native_runtime import subscription_worker
from workflows.collaboration import Collaboration
from workflows.scheduling import Scheduler
from workflows.team_store import MessageType, Section
from workflows.verification import RecoveryError


class Arguments(argparse.Namespace):
    config: Path = Path()
    policy: Path = Path()
    project: str = ""
    request: str = ""
    command: str = ""
    profile: str = ""
    task_file: Path = Path()
    plan: bool = False
    publish_reference: str | None = None
    worker: str = ""
    role: str = ""
    data_class: DataClass | None = None
    resource: str | None = None
    expect: str | None = None
    url: str | None = None
    version: int = 0
    at_version: int | None = None
    section: str = ""
    text: str = ""
    recipient: str = ""
    message_key: str = ""
    message_type: str = ""
    home: Path = Path()
    decision: str = ""
    reference: str = ""
    action_file: Path = Path()
    ttl: int = 900
    action_hash: str = ""
    index: int = 0


def execute(
    db: Database[Document], config: Config, policy: Management, args: Arguments
) -> Document:
    ctx = config.context(args.project, args.request)
    if args.command == "approval":
        action = Approval(db, ctx, policy, args.reference)
        if args.decision == "show":
            return action.show()
        if args.decision == "attachment":
            return action.attachment(args.index)
        if args.decision in ("approve", "reject", "invalidate"):
            return action.decide(args.decision, args.action_hash)
        if args.decision in ("request", "claim"):
            with args.action_file.open("rb") as source:
                raw = source.read(ACTION_BYTES + 1)
            if args.decision == "claim":
                return action.claim(raw)
            return action.request(raw, args.ttl)
        raise ValueError("Unknown approval command")
    team = Collaboration(db, ctx, policy, config.timeout)
    project_tools = config.tool_servers()
    scheduler = Scheduler(
        db,
        capacity=config.capacity,
        ttl=config.lease_seconds,
        resource_root=config.resource_root,
        project_tools=project_tools,
    )
    command = args.command
    tools = project_tools.get(ctx.project_id, {})
    if command == "agents":
        return {"agents": team.registry.inventory("internal")}
    if command == "probe":
        role = TypeAdapter(Role).validate_python(args.role)
        if ctx.artifact_root is None:
            raise ValueError("Missing artifact root")
        if args.resource and args.resource not in tools:
            raise ValueError("Unknown GUI resource")
        return team.registry.probe(
            args.worker,
            role,
            ctx.artifact_root / "probes",
            args.resource,
            tools.get(args.resource or ""),
            args.expect,
            url=args.url,
            data_class=args.data_class,
            timeout=config.timeout,
        )
    if command in ("probe-model", "refresh-health"):
        names = (
            [args.profile]
            if command == "probe-model"
            else list(
                dict.fromkeys(
                    n for n in (policy.primary, policy.approved_fallback) if n
                )
            )
        )
        checks: list[Document] = []
        for name in names:
            profile = team.manager.profile(name)
            health = (
                db.model_health.find_one(
                    {"_id": team.manager.health_key(name, profile)}
                )
                or {}
            )
            if command == "refresh-health" and (
                not profile.enabled
                or time.time() - float(str(health.get("checked", 0)))
                < policy.health_seconds
            ):
                continue
            if not profile.classes:
                raise ValueError("Profile grants no data class")
            settings = team.budget.model_policy()
            data = settings.probe_grade(profile.classes)
            if data is None or (settings.profiles is not None and name not in settings.profiles):
                checks.append({"profile": name, "health": "waiting_policy"})
                continue
            try:
                decision = team.manager.decide(
                    ctx.run_id,
                    data,
                    {
                        "objective": "将问候样例分类为 question 和 single。",
                        "eligible": [],
                    },
                    Proposal,
                    probe=name,
                )
                checks.append(
                    {
                        "profile": name,
                        "health": "ready",
                        "sample": decision.model_dump(),
                    }
                )
            except ProjectDataDenied:
                checks.append({"profile": name, "health": "waiting_policy"})
            except ProjectLimitReached as exc:
                checks.append(
                    {"profile": name, "health": "waiting_budget", "limit": exc.resource}
                )
            except WaitingMaster:
                checks.append({"profile": name, "health": "unavailable"})
        if command == "refresh-health" and ctx.artifact_root:
            settings = team.budget.model_policy()
            for name, agent in policy.agents.items():
                if not team.registry.roster.includes(name) or not team.registry.roster.allows_model(name, agent) or not agent.enabled:
                    continue
                if subscription_worker(agent):
                    continue
                for role in sorted(agent.roles - {"operator"}):
                    registered = db.agents.find_one(
                        {
                            "_id": team.registry.key(name),
                            f"probes.{role}.expires": {"$gt": time.time()},
                        }
                    )
                    if registered is None:
                        grade = settings.probe_grade(agent.data_classes)
                        if grade is None:
                            checks.append({"agent": name, "role": role, "health": "waiting_policy"})
                            continue
                        try:
                            check = team.registry.probe(name, role, ctx.artifact_root / "probes", data_class=grade)
                        except ProjectDataDenied:
                            checks.append({"agent": name, "role": role, "health": "waiting_policy"})
                        except ProjectLimitReached as exc:
                            checks.append({"agent": name, "role": role, "health": "waiting_budget", "limit": exc.resource})
                        else:
                            checks.append(check)
        return {"checks": checks}
    if command == "model-status":
        return {
            "profiles": [
                {
                    "id": k,
                    "provider": v.provider,
                    "model": v.model,
                    "enabled": v.enabled,
                    "auth": v.auth,
                    "health": db.model_health.find_one(
                        {"_id": team.manager.health_key(k, v)}, {"_id": 0}
                    ),
                }
                for k in policy.profiles
                for v in [team.manager.profile(k)]
            ],
            "usage": list(db.model_usage.find({"run_id": ctx.run_id}, {"_id": 0})),
        }
    if command == "export-context" and ctx.artifact_root:
        return {"directory": str(team.store.export(ctx.artifact_root, args.at_version))}
    if command == "context":
        return team.store.memory(args.at_version)
    if command == "remember":
        return team.store.remember(
            args.version,
            TypeAdapter(Section).validate_python(args.section),
            args.text,
            "operator",
        )
    if command in ("submit", "mcp", "hermes"):
        req = team.intent(
            TeamRequest.model_validate_json(args.task_file.read_bytes()),
            existing_only=args.publish_reference is not None, article_review_limits=config.article_review_limits,
        )
        if command != "mcp" and args.publish_reference is None:
            if req.objective.strip() == "/status":
                return team.status()
            if req.objective.strip() == "/context":
                return {**team.store.memory(), "project": project_overview(team.db, ctx, team.policy, model_grade=req.data_class)}
            if req.objective.strip() == "/agents":
                return {"agents": team.registry.inventory(req.data_class)}
            if req.objective.strip() == "/result":
                return team.result()
            if team.db.workflow_runs.find_one(team.scope):
                return team.status()
        if command == "mcp":
            asyncio.run(serve(gateway(team, req, tools, publish_reference=args.publish_reference)))
            return {}
        response = bounded_response(req.objective)
        if response is not None and args.publish_reference is None:
            return {
                "request_id": ctx.request_id,
                "status": "conversation",
                "text": response,
            }
        if command == "hermes":
            from tools.hermes_team import plan_with_hermes

            return plan_with_hermes(
                team, req, args.config, args.policy, args.task_file,
                publish_reference=args.publish_reference,
            )
        if args.plan:
            try:
                choice = team.manager.decide(
                    ctx.run_id,
                    req.data_class,
                    {"objective": req.objective, "kind": req.kind,
                     "project_context": project_overview(team.db, ctx, team.policy, model_grade=req.data_class)},
                    Proposal,
                )
            except ProjectDataDenied:
                return team.waiting("waiting_policy")
            except ProjectLimitReached as exc:
                return team.waiting("waiting_budget", limit=exc.resource)
            except WaitingMaster:
                return team.waiting("waiting_master")
            req = req.planned(choice)
        return team.submit(req, tools)
    if command == "status":
        return team.status()
    if command == "result":
        return team.result()
    row = team.record()
    if command in ("messages", "send"):
        role = TypeAdapter(Role).validate_python(args.recipient)
        if role not in document(row["team_roles"]):
            raise ValueError("Recipient not assigned to this request")
        if command == "messages":
            return {"messages": team.store.inbox(role)}
        return {
            "message_id": team.store.send(
                "operator",
                role,
                TypeAdapter(MessageType).validate_python(args.message_type),
                args.text,
                safe_name(args.message_key),
            )
        }
    if command == "close-uncertain":
        return {"status": scheduler.close_uncertain(ctx)}
    if command == "pause":
        return {"status": scheduler.control(ctx, "pause")}
    if command == "cancel":
        _ = db.workflow_runs.update_one(
            {
                **team.scope,
                "queue.state": {
                    "$in": [
                        "queued",
                        "paused",
                        "waiting_master",
                        "waiting_worker",
                        "waiting_budget",
                        "waiting_policy",
                        "waiting_site",
                    ]
                },
            },
            {
                "$set": {
                    "queue.state": "done",
                    "queue.outcome": "cancelled",
                    "decision": "cancelled",
                }
            },
        )
        _ = db.workflow_runs.update_one(
            {**team.scope, "queue.state": "running"},
            {"$set": {"decision": "cancel_requested"}},
        )
        return team.status()
    if command == "resume":
        _ = scheduler.control(ctx, "resume")
    _ = scheduler.run(ctx, {}, timeout=config.timeout, team_execute=team.execute)
    return team.status()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("config", "policy"):
        _ = parser.add_argument("--" + key, required=True, type=Path)
    for key in ("project", "request"):
        _ = parser.add_argument("--" + key, required=True)
    subs = parser.add_subparsers(dest="command", required=True)
    approvals = subs.add_parser("approval").add_subparsers(
        dest="decision", required=True
    )
    for verb in (
        "request",
        "show",
        "attachment",
        "approve",
        "reject",
        "invalidate",
        "claim",
    ):
        p = approvals.add_parser(verb)
        _ = p.add_argument("reference", help="task:<id> or platform:<id>")
        if verb in ("request", "claim"):
            _ = p.add_argument("--action-file", required=True, type=Path)
        if verb == "request":
            _ = p.add_argument(
                "--ttl", type=int, default=900, help="approval lifetime in seconds"
            )
        if verb in ("approve", "reject", "invalidate"):
            _ = p.add_argument(
                "--action-hash",
                required=True,
                help="SHA-256 from the reviewed snapshot",
            )
        if verb == "attachment":
            _ = p.add_argument("index", type=int, help="zero-based attachment index")
    for name in (
        "agents",
        "model-status",
        "refresh-health",
        "run",
        "resume",
        "pause",
        "cancel",
        "status",
        "result",
    ):
        _ = subs.add_parser(name)
    for name in ("context", "export-context"):
        _ = subs.add_parser(name).add_argument("--version", dest="at_version", type=int)
    for name in ("submit", "mcp", "hermes"):
        p = subs.add_parser(name)
        _ = p.add_argument("--task-file", type=Path, required=True)
        if name == "submit":
            _ = p.add_argument("--plan", action="store_true")
        else:
            _ = p.add_argument("--request-publish", dest="publish_reference",
                               help="request human approval for this reviewed draft")
    _ = subs.add_parser("close-uncertain").add_argument(
        "--confirmed-stopped", action="store_true", required=True
    )
    _ = subs.add_parser("probe-model").add_argument("profile")
    probe = subs.add_parser("probe")
    _ = probe.add_argument("worker")
    _ = probe.add_argument("role")
    _ = probe.add_argument("--data-class", choices=("public", "internal", "restricted"))
    _ = probe.add_argument("--resource")
    _ = probe.add_argument("--expect")
    _ = probe.add_argument("--url", help="Allowed browser page whose title should match --expect")
    mem = subs.add_parser("remember")
    _ = mem.add_argument("version", type=int)
    _ = mem.add_argument("section")
    _ = mem.add_argument("text")
    _ = subs.add_parser("messages").add_argument("recipient")
    send = subs.add_parser("send")
    for key in ("recipient", "message_key", "message_type", "text"):
        _ = send.add_argument(key)
    args = parser.parse_args(namespace=Arguments())
    try:
        uri = os.environ.get("AIOS_MONGO_URI")
        if not uri:
            raise ValueError("Set AIOS_MONGO_URI")
        cfg = Config.model_validate_json(args.config.read_bytes())
        policy = Management.model_validate_json(args.policy.read_bytes())
        with MongoClient[Document](
            uri, w=1, journal=True, serverSelectionTimeoutMS=5000
        ) as client:
            result = execute(client.get_default_database(), cfg, policy, args)
        if args.command != "mcp":
            print(json.dumps(result, ensure_ascii=False))
    except (
        PyMongoError,
        RecoveryError,
        WorkerBlocked,
        ProjectLimitReached,
        WaitingMaster,
        ValueError,
        OSError,
        KeyError,
    ) as exc:
        parser.exit(
            1, "Database unavailable\n" if isinstance(exc, PyMongoError) else f"{exc}\n"
        )


if __name__ == "__main__":
    from core.emergency import writer_session

    with writer_session():
        main()
