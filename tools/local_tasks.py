"""Control and dispatch admitted tasks from a trusted local terminal."""

import argparse
import json
import os
import time
from pathlib import Path
from uuid import uuid4

from pymongo import MongoClient
from pymongo.database import Database
from pymongo.errors import PyMongoError

from core.browser_access import resume_site_requests
from core.controller_config import Config
from core.documents import Document, document, string_field
from core.project_budget import ProjectLimitReached
from workflows.plans import LocalPlanSubmission
from workflows.scheduling import QueueSpec, Scheduler
from workflows.verification import RecoveryError

__all__ = ["Config", "execute", "main"]


class Arguments(argparse.Namespace):
    config: Path = Path()
    project: str = ""
    action: str = ""
    run_id: str = ""
    request: str = ""
    task: str = ""
    engineer: str | None = None
    reviewer: str | None = None
    priority: int = 0
    depends_on: tuple[str, ...] = ()
    resource: tuple[str, ...] = ()
    once: bool = False
    reuse_sessions: bool = False


def execute(
    db: Database[Document], config: Config, args: Arguments, *, recover: bool = True
) -> Document:
    action = args.action
    workers = config.registry()
    scope: Document = {"project_id": args.project, "principal_id": config.principal_id}
    if args.project not in config.projects:
        raise ValueError("Unknown project")
    if args.run_id and (binding := db.workflow_runs.find_one(
        {**scope, "_id": args.run_id, "kind": "team"}, {"request_id": 1}
    )):
        if config.team_policy is None:
            raise ValueError("Use tools.team or configure team_policy for this task")
        from core.team_policy import Management
        from tools.team import Arguments as TeamArguments
        from tools.team import execute as execute_team

        request = TeamArguments(
            project=args.project,
            request=string_field(binding, "request_id"),
            command=action,
        )
        if action not in (
            "run",
            "status",
            "result",
            "pause",
            "resume",
            "cancel",
            "close-uncertain",
        ):
            raise ValueError("Unsupported collaboration operation")
        return execute_team(
            db,
            config,
            Management.model_validate_json(config.team_policy.read_bytes()),
            request,
        )
    if action == "sessions":
        return {
            "sessions": list(
                db.sessions.find(
                    scope,
                    {
                        "_id": 0,
                        "role": 1,
                        "worker": 1,
                        "engine": 1,
                        "workspace": 1,
                        "vendor_id": 1,
                    },
                )
            )
        }
    if action == "list":
        rows = db.workflow_runs.find(
            {**scope, "queue_spec": {"$exists": True}},
            {"request_id": 1, "queue.state": 1, "queue_spec": 1, "decision": 1},
        )
        return {"runs": list(rows)}
    if action in ("status", "result", "cancel"):
        context, run = config.lookup(db, args.project, args.run_id)
        bound = LocalPlanSubmission(db, context, workers)
        if action == "result":
            return bound.get_task_result()
        if action == "cancel":
            progress = bound.cancel(args.run_id)
            if progress["status"] == "cancelled":
                _ = db.workflow_runs.update_one(
                    {
                        "_id": args.run_id,
                        "queue.state": {"$in": ["queued", "paused", "waiting_budget", "waiting_policy"]},
                    },
                    {"$set": {"queue.state": "done", "queue.outcome": "cancelled"}},
                )
            return dict(progress)
        queue = document(run.get("queue", {}))
        return {
            **bound.get_task_status(),
            "scheduler": queue.get("state"),
            "pause_requested": queue.get("pause", False),
            "requirements": run.get("queue_spec"),
        }
    scheduler = Scheduler(
        db,
        capacity=config.capacity,
        ttl=config.lease_seconds,
        resource_root=config.resource_root,
        project_tools=config.tool_servers(),
    )
    if action == "submit":
        context = config.context(args.project, args.request or uuid4().hex)
        spec = QueueSpec(
            priority=args.priority,
            depends_on=tuple(args.depends_on),
            resources=tuple(args.resource),
            reuse_sessions=args.reuse_sessions,
        )
        queue = scheduler.spec(context, spec)
        bound = LocalPlanSubmission(db, context, workers, queue_spec=queue)
        tasks: list[Document] = [
            {
                "id": "implement",
                "role": "engineer",
                "objective": args.task,
                "worker_id": args.engineer,
                "depends_on": [],
            },
            {
                "id": "review",
                "role": "reviewer",
                "objective": "Review the verified patch and original tests",
                "worker_id": args.reviewer,
                "depends_on": ["implement"],
            },
        ]
        receipt = bound.submit(
            project_id=args.project, objective=args.task, tasks=tasks
        )
        _, saved = config.lookup(db, args.project, context.run_id)
        return {**receipt, "scheduler": document(saved["queue"])["state"]}
    if action == "work":
        while True:
            if recover:
                scheduler.recover()
            resume_site_requests(db, config, args.project)
            pending: Document = {**scope, "queue.state": "queued"}
            if config.team_policy is None:
                pending["kind"] = {"$ne": "team"}
            candidates = db.workflow_runs.find(
                pending, {"_id": 1, "kind": 1, "request_id": 1}
            ).sort([("queue_spec.priority", -1), ("queue.created", 1), ("_id", 1)])
            for candidate in candidates:
                run_id = string_field(candidate, "_id")
                if candidate.get("kind") == "team" and config.team_policy:
                    from core.team_policy import Management
                    from workflows.collaboration import Collaboration

                    context = config.context(
                        args.project, string_field(candidate, "request_id")
                    )
                    team = Collaboration(
                        db,
                        context,
                        Management.model_validate_json(config.team_policy.read_bytes()),
                        config.timeout,
                    )
                    outcome = scheduler.run(
                        context, {}, timeout=config.timeout, team_execute=team.execute, recover=False
                    )
                else:
                    context, _ = config.lookup(db, args.project, run_id)
                    outcome = scheduler.run(context, workers, timeout=config.timeout, recover=False)
                if outcome != "not_claimed":
                    if args.once:
                        return {"run_id": run_id, "status": outcome}
                    break
            else:
                if args.once:
                    return {"status": "idle"}
                time.sleep(0.5)
        # A service manager may run several independent work processes.
    context, _ = config.lookup(db, args.project, args.run_id)
    if action == "close-uncertain":
        outcome = scheduler.close_uncertain(context)
    elif action == "adopt":
        scheduler.adopt(LocalPlanSubmission(db, context, workers), QueueSpec())
        outcome = "queued"
    elif action == "pause":
        outcome = scheduler.control(context, "pause")
    else:
        if action == "resume":
            _ = scheduler.control(context, "resume")
        outcome = scheduler.run(context, workers, timeout=config.timeout)
        if outcome == "not_claimed":
            _, row = config.lookup(db, args.project, args.run_id)
            status = document(row.get("queue", {}))
            outcome = str(
                status.get("outcome")
                if status.get("state") == "done"
                else status.get("state", "not_scheduled")
            )
    return {"run_id": context.run_id, "status": outcome}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--config", type=Path, required=True)
    _ = parser.add_argument("--project", required=True)
    commands = parser.add_subparsers(dest="action", required=True)
    submit = commands.add_parser("submit")
    _ = submit.add_argument("--task", required=True)
    _ = submit.add_argument("--request", default="")
    _ = submit.add_argument("--engineer")
    _ = submit.add_argument("--reviewer")
    _ = submit.add_argument("--priority", type=int, default=0)
    _ = submit.add_argument("--reuse-sessions", action="store_true")
    _ = submit.add_argument("--depends-on", action="append", default=[])
    _ = submit.add_argument("--resource", action="append", default=[])
    for name in ("run", "resume", "pause", "cancel", "result", "status", "adopt"):
        _ = commands.add_parser(name).add_argument("run_id")
    close = commands.add_parser("close-uncertain")
    _ = close.add_argument("run_id")
    _ = close.add_argument("--confirmed-stopped", action="store_true", required=True)
    _ = commands.add_parser("sessions")
    _ = commands.add_parser("list")
    _ = commands.add_parser("work").add_argument("--once", action="store_true")
    args = parser.parse_args(namespace=Arguments())
    try:
        uri = os.environ.get("AIOS_MONGO_URI")
        if not uri:
            raise ValueError("Set AIOS_MONGO_URI to the project database")
        config = Config.model_validate_json(args.config.read_bytes())
        with MongoClient[Document](
            uri, w=1, journal=True, serverSelectionTimeoutMS=5000
        ) as client:
            response = execute(client.get_default_database(), config, args)
        print(json.dumps(response, ensure_ascii=False))
    except (
        PyMongoError,
        ProjectLimitReached,
        RecoveryError,
        ValueError,
        OSError,
    ) as exc:
        parser.exit(
            1, "Database unavailable\n" if isinstance(exc, PyMongoError) else f"{exc}\n"
        )


if __name__ == "__main__":
    from core.emergency import writer_session

    with writer_session():
        main()
