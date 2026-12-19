"""Find ready project work and dispatch durable planning requests on this host."""

import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

from pymongo.database import Database

from core.agent_registry import WorkerBlocked
from core.control import Access, Control, Identity
from core.controller_config import Config
from core.documents import Document, document, string_field
from core.emergency import EmergencyStop, private_state_dir
from core.locks import ResourceBusy, locked
from core.native_login import WorkerLoginRequired
from core.project_budget import ProjectLimitReached
from core.project_models import ProjectDataDenied
from core.project_schedules import human_control
from core.project_schedules import indexes as schedule_indexes
from core.team_policy import Management, TeamRequest
from workflows.drive_delivery import due_deliveries


def dispatch_indexes(db: Database[Document]) -> None:
    schedule_indexes(db)
    _ = db.workflow_runs.create_index([("queue.state", 1), ("principal_id", 1), ("project_id", 1)])
    _ = db.workflow_runs.create_index("queue.site.status", sparse=True)
    _ = db.workflow_runs.create_index(
        [("drive_delivery.state", 1), ("drive_delivery.next", 1)],
        partialFilterExpression={"drive_delivery.state": {"$exists": True}},
    )
    _ = db.team_requests.create_index([("planning.state", 1), ("planning.next", 1)], sparse=True)
    _ = db.project_assignments.create_index([("assigned", 1), ("work_closed", 1)])


def scopes(db: Database[Document], *, delivery: bool = False) -> Iterator[tuple[str, str]]:
    condition = due_deliveries() if delivery else {
        "$or": [{"queue.state": {"$in": ["queued", "waiting_site"]}}, {"queue.site.status": "APPROVED"}]
    }
    for row in db.workflow_runs.aggregate([
        {"$match": condition},
        {"$group": {"_id": {"principal": "$principal_id", "project": "$project_id"},
                    "oldest": {"$min": "$queue.created"}}},
        {"$sort": {"oldest": 1, "_id": 1}},
    ]):
        scope = document(row["_id"])
        yield string_field(scope, "principal"), string_field(scope, "project")


def identities(access: Access) -> dict[str, list[Identity]]:
    grouped: dict[str, list[Identity]] = {}
    for actor in (*access.tokens.values(), *access.telegram.values()):
        actors = grouped.setdefault(actor.principal, [])
        if actor not in actors:
            actors.append(actor)
    return grouped


def authorized_config(
    db: Database[Document], cfg: Config, policy: Management, actors: list[Identity], project: str
) -> Config | None:
    for actor in actors:
        try:
            return Control(db, cfg, policy, actor).config(project)
        except PermissionError:
            continue
    return None


def health_projects(
    db: Database[Document], cfg: Config, policy: Management, access: Access
) -> Iterator[tuple[Config, str]]:
    # Static projects belong to the trusted deployment configuration even on a CLI-only host.
    seen: set[tuple[str, Path]] = set()
    for project, binding in cfg.projects.items():
        seen.add((project, binding.project))
        yield cfg, project
    for actors in identities(access).values():
        for actor in actors:
            ctl = Control(db, cfg, policy, actor)
            for project in ctl.projects():
                try:
                    resolved = ctl.config(project)
                except PermissionError:
                    continue
                key = (project, resolved.projects[project].project)
                if key not in seen:
                    seen.add(key)
                    yield resolved, project


def plan_next(db: Database[Document], cfg: Config, policy: Management, access: Access) -> bool:
    due: Document = {"planning.state": {"$in": ["queued", "running"]}, "planning.next": {"$lte": time.time()}}
    row = db.team_requests.find_one(due, sort=[("planning.next", 1), ("_id", 1)])
    if row is None:
        return False
    run = string_field(row, "_id")
    try:
        with locked(private_state_dir() / "telegram-planning.lock", wait=False):
            current = db.team_requests.find_one({"_id": run, **due})
            if current is None:
                return False
            dispatch_plan(db, cfg, policy, access, current)
    except ResourceBusy:
        return False
    return True


def dispatch_plan(
    db: Database[Document], cfg: Config, policy: Management, access: Access, row: Document
) -> None:
    planning = document(row["planning"])
    run = string_field(row, "_id")
    project = string_field(row, "project_id")
    request = string_field(row, "request_id")
    guard: Document = {"_id": run, "planning": planning}
    if row["status"] == "cancelled" or db.workflow_runs.find_one({"_id": run}, {"_id": 1}):
        _ = db.team_requests.update_one(guard, {"$set": {"planning.state": "finished"}})
        return
    if "schedule_workspace" in planning:
        ctl = human_control(db, cfg, policy, access, string_field(row, "principal_id"), project,
                            string_field(planning, "schedule_workspace"))
        actor = ctl.actor if ctl else None
    else:
        actor = access.telegram.get(str(planning["chat"]))
    attempts = int(str(planning["attempts"]))
    if actor is None or actor.service or actor.principal != row["principal_id"]:
        _ = db.team_requests.update_one(guard, {"$set": {"status": "cancelled", "planning.state": "withdrawn"}})
        return
    active: Document = {**planning, "attempts": attempts + 1, "state": "running"}
    _ = active.pop("waiting_for", None)
    if not db.team_requests.update_one(
        guard, {"$set": {"planning": active}, "$unset": {"login_alert": "", "login_engine": ""}}
    ).matched_count:
        return
    guard = {"_id": run, "planning": active, "status": {"$ne": "cancelled"}}
    fields: Document = {"planning.state": "finished"}
    try:
        ctl = Control(db, cfg, policy, actor)
        if ctl.context(project, request).model_dump(mode="json") != row["binding"]:
            raise PermissionError("Planning binding changed")
        if attempts >= 3:
            raise TimeoutError("Planning attempts exhausted after interruption")
        task = TeamRequest.from_record(row["input"])
        try:
            if "schedule_workspace" in planning or task.mode == "editorial":
                ctl.refresh_browser_workers(project, request, task)
        except ResourceBusy:
            # Yield the planning slot without spending a worker or planning attempt.
            fields.update({"status": "received", "planning.state": "queued", "planning.waiting_for": "browser",
                           "planning.next": time.time() + 5, "planning.attempts": attempts})
        else:
            _ = ctl.submit(project, request, task, dispatching=True)
    except WorkerLoginRequired as exc:
        fields.update(status="waiting_worker", login_alert=exc.alert(), login_engine=exc.engine)
    except WorkerBlocked:
        fields.update(status="waiting_worker")
        if attempts + 1 < 3:
            fields.update({"planning.state": "queued", "planning.next": time.time() + 10 * (attempts + 1)})
    except ProjectDataDenied:
        fields.update(status="waiting_policy")
    except PermissionError:
        fields.update(status="cancelled", closed_by="membership_revoked")
    except EmergencyStop:
        fields = {"planning.state": "queued", "planning.next": time.time() + 5,
                  "planning.attempts": attempts}
    except ProjectLimitReached as exc:
        fields.update(status="waiting_budget", limit=exc.resource)
    except (subprocess.TimeoutExpired, OSError):
        # The queue and original request survive a crash. Inspect admission before a retry.
        fields = {"status": "waiting_master", "planning.state": "failed", "planning.error": "planning_timeout"}
        if attempts + 1 < 3:
            fields.update({"planning.state": "queued", "planning.next": time.time() + 5 * (attempts + 1)})
    except (ValueError, subprocess.SubprocessError):
        fields.update({"status": "waiting_master", "planning.error": "planning_failed"})
    if not db.team_requests.update_one(guard, {"$set": fields}).matched_count:
        _ = db.team_requests.update_one(
            {"_id": run, "planning": active, "status": "cancelled"}, {"$set": {"planning.state": "finished"}}
        )
