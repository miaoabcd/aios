"""Single-host MongoDB standalone dispatcher for previously admitted fix plans."""

import hashlib
import json
import subprocess
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Annotated, ClassVar, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from pymongo import ReturnDocument
from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from core.agent_registry import WorkerBlocked
from core.browser_access import WaitingSite
from core.cancellation import TaskCancelled
from core.documents import Document, document, string_field
from core.emergency import action_window, stopped
from core.locks import ResourceBusy
from core.model_manager import WaitingMaster
from core.native_login import WorkerLoginRequired
from core.project_budget import ProjectLimitReached
from core.project_models import ProjectDataDenied
from core.resources import default_resource_root, reserve_resources
from workers.mcp import StdioTool
from workers.session import NativeSession
from workflows.mongo_recovery import MongoFixWorkflow
from workflows.pipeline import LocalWorker
from workflows.plans import LocalPlanSubmission, RequestContext
from workflows.verification import RecoveryError


class QueueSpec(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True)
    priority: Annotated[int, Field(ge=-100, le=100)] = 0
    depends_on: tuple[str, ...] = ()
    reuse_sessions: bool = False
    resources: tuple[
        Annotated[
            str,
            Field(pattern=r"^(desktop:[1-9][0-9]{0,2}|browser:[A-Za-z0-9_-]{1,80})$"),
        ],
        ...,
    ] = ()


class Reservation(BaseModel):
    owner: str
    fence: int
    until: float
    resources: list[str]
    quarantined: bool = False


class Gate(BaseModel):
    rev: int
    capacity: int
    active: dict[str, Reservation]


class Paused(RecoveryError):
    """The controller has reached a safe stage boundary."""


def session_key(principal: str, project: str, role: str, worker: str) -> str:
    return hashlib.sha256(
        json.dumps([principal, project, role, worker]).encode()
    ).hexdigest()


class Lease:
    def __init__(
        self, db: Database[Document], run_id: str, reservation: Reservation, ttl: int
    ):
        self.db: Database[Document] = db
        self.run_id: str = run_id
        self.reservation: Reservation = reservation
        self.ttl: int = ttl
        self.next_renewal: float = 0.0

    def session(
        self, role: str, name: str, worker: LocalWorker
    ) -> NativeSession | None:
        run = self.db.workflow_runs.find_one(self.run_filter())
        if run is None:
            raise RecoveryError("Session lease has expired")
        if not QueueSpec.model_validate(run["queue_spec"]).reuse_sessions:
            return None
        ctx = RequestContext.model_validate_json(json.dumps(run["queue_binding"]))
        if ctx.artifact_root is None:
            raise ValueError("Session workspace requires an artifact root")
        key = session_key(ctx.principal_id, ctx.project_id, role, name)
        if run.get(role) != name or "session:" + key not in self.reservation.resources:
            raise RecoveryError("Worker session not reserved")
        directory = ctx.artifact_root.resolve() / "sessions" / key
        binding: Document = {
            "principal_id": ctx.principal_id,
            "project_id": ctx.project_id,
            "role": role,
            "worker": name,
            "engine": worker.engine,
            "home": str(worker.home.resolve()),
            "workspace": str(directory / "workspace"),
        }
        try:
            row = self.db.sessions.find_one_and_update(
                {
                    "_id": key,
                    **binding,
                    "$or": [
                        {"fence": {"$exists": False}},
                        {"fence": {"$lte": self.reservation.fence}},
                    ],
                },
                {
                    "$set": {"fence": self.reservation.fence, "run_id": self.run_id},
                    "$setOnInsert": binding,
                },
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError:
            raise RecoveryError(
                "Session binding changed or a newer writer owns it"
            ) from None
        if row is None:
            raise RecoveryError("Could not bind the session")
        previous = string_field(row, "vendor_id") if "vendor_id" in row else None

        def publish(session_id: str) -> None:
            if self.db.workflow_runs.find_one(self.run_filter(), {"_id": 1}) is None:
                raise RecoveryError("Cannot publish a session under an expired lease")
            saved = self.db.sessions.update_one(
                {"_id": key, "run_id": self.run_id, "fence": self.reservation.fence},
                {"$set": {"vendor_id": session_id}},
            )
            if not saved.matched_count:
                raise RecoveryError("A newer writer owns the session")

        return NativeSession(directory, previous, publish)

    def run_filter(self) -> Document:
        return {
            "_id": self.run_id,
            "queue.state": "running",
            "queue.fence": self.reservation.fence,
            "queue.owner": self.reservation.owner,
            "queue.until": {"$gt": time.time()},
        }

    def stage_fields(self) -> Document:
        return {
            "lease_fence": self.reservation.fence,
            "lease_until": self.reservation.until,
        }

    def stage_filter(self) -> Document:
        return {
            "lease_fence": self.reservation.fence,
            "lease_until": {"$gt": time.time()},
        }

    def check(self, *, boundary: bool = False) -> None:
        if stopped():
            raise TaskCancelled()
        if time.monotonic() < self.next_renewal and not boundary:
            return
        expiry = time.time() + self.ttl
        prefix = "active." + self.run_id
        gate = self.db.scheduler.update_one(
            {
                "_id": "local",
                prefix + ".fence": self.reservation.fence,
                prefix + ".until": {"$gt": time.time()},
            },
            {"$set": {prefix + ".until": expiry}},
        )
        if not gate.matched_count:
            raise RecoveryError("Scheduler lease lost; reconcile before retrying")
        job = self.db.workflow_runs.find_one_and_update(
            self.run_filter(),
            {"$set": {"queue.until": expiry}},
            projection={"queue.pause": 1},
        )
        if job is None:
            raise RecoveryError("Scheduler lease lost; reconcile before retrying")
        _ = self.db.executions.update_many(
            {"run_id": self.run_id, "state": "started", **self.stage_filter()},
            {"$set": {"lease_until": expiry}},
        )
        self.reservation.until = expiry
        self.next_renewal = time.monotonic() + self.ttl / 4
        if boundary and document(job["queue"]).get("pause"):
            raise Paused("Task paused at a stage boundary")


class Scheduler:
    def __init__(
        self,
        db: Database[Document],
        *,
        capacity: int = 1,
        ttl: int = 15,
        resource_root: Path | None = None,
        project_tools: Mapping[str, Mapping[str, StdioTool]] | None = None,
    ):
        if not 1 <= capacity <= 64 or not 2 <= ttl <= 3600:
            raise ValueError("Invalid scheduler capacity or lease duration")
        self.db: Database[Document] = db
        self.gates: Collection[Document] = db.scheduler
        self.jobs: Collection[Document] = db.workflow_runs
        self.ttl: int = ttl
        self.project_tools: Mapping[str, Mapping[str, StdioTool]] = project_tools or {}
        self.resource_root: Path = resource_root or default_resource_root()
        with suppress(DuplicateKeyError):
            _ = self.gates.update_one(
                {"_id": "local"},
                {"$setOnInsert": {"rev": 0, "active": {}, "capacity": capacity}},
                upsert=True,
            )
        if self._gate().capacity != capacity:
            raise ValueError("Configured capacity differs from the database scheduler")

    def _gate(self) -> Gate:
        return Gate.model_validate(self.gates.find_one({"_id": "local"}))

    def release(self, lease: Lease) -> None:
        prefix = "active." + lease.run_id
        _ = self.gates.update_one(
            {"_id": "local", prefix + ".fence": lease.reservation.fence},
            {"$unset": {prefix: ""}, "$inc": {"rev": 1}},
        )

    def _return_unstarted(self, scope: Document, fence: int) -> None:
        # Cancellation and pause can arrive while waiting for resources or recovering a lease.
        cancelled = {"$in": ["$decision", ["cancel_requested", "cancelled"]]}
        _ = self.jobs.update_one(scope, [{"$set": {
            "queue.state": {"$cond": [cancelled, "done", {"$cond": ["$queue.pause", "paused", "queued"]}]},
            "queue.outcome": {"$cond": [cancelled, "cancelled", "$queue.outcome"]},
            "decision": {"$cond": [cancelled, "cancelled", "$decision"]},
            "queue.retired": {"$max": ["$queue.retired", fence]},
        }}])

    def _quarantine(self, run_id: str, permit: Reservation) -> None:
        # A lost controller may still have a live child. Keep conflicting
        # resources fenced until reconciliation, without consuming capacity.
        prefix = "active." + run_id
        _ = self.gates.update_one(
            {"_id": "local", prefix + ".fence": permit.fence},
            {"$set": {prefix + ".quarantined": True, prefix + ".until": 0.0}, "$inc": {"rev": 1}},
        )

    def recover(self) -> None:
        for run_id, permit in self._gate().active.items():
            if permit.quarantined or permit.until > time.time():
                continue
            prefix = "active." + run_id
            # Only the winner of this CAS can fence the old controller. Keep uncertain resources reserved.
            frozen = self.gates.update_one(
                {
                    "_id": "local",
                    prefix + ".fence": permit.fence,
                    prefix + ".until": {"$lte": time.time()},
                },
                {"$set": {prefix + ".until": 0.0}},
            )
            if not frozen.matched_count:
                continue
            scope: Document = {
                "_id": run_id,
                "queue.fence": permit.fence,
                "queue.state": "running",
            }
            # Fence a stalled claimant even if it has only written the global reservation.
            _ = self.jobs.update_one(
                {"_id": run_id, "queue.state": "queued"},
                {"$max": {"queue.retired": permit.fence}},
            )
            _ = self.jobs.update_one(scope, {"$set": {"queue.until": 0.0}})
            active = self.db.executions.find_one(
                {"run_id": run_id, "state": "started"}, {"_id": 1}
            )
            if active is not None:
                _ = self.jobs.update_one(
                    scope, {"$set": {"queue.state": "needs_reconciliation"}}
                )
            else:
                self._return_unstarted(scope, permit.fence)
            # Preserve an explicit reconciliation hold across future recovery scans.
            if self.jobs.find_one(
                {
                    "_id": run_id,
                    "queue.fence": permit.fence,
                    "queue.state": {"$in": ["needs_reconciliation", "closing"]},
                },
                {"_id": 1},
            ):
                self._quarantine(run_id, permit)
                continue
            self.release(Lease(self.db, run_id, permit, self.ttl))

    def spec(self, context: RequestContext, spec: QueueSpec) -> Document:
        dependencies = sorted(set(spec.depends_on))
        scope: Document = {
            "principal_id": context.principal_id,
            "project_id": context.project_id,
            "_id": {"$in": dependencies},
            "queue_spec": {"$exists": True},
        }
        if context.run_id in dependencies or self.jobs.count_documents(scope) != len(
            dependencies
        ):
            raise ValueError(
                "Dependencies must be previously queued runs in this project"
            )
        return {
            "priority": spec.priority,
            "depends_on": dependencies,
            "resources": sorted(set(spec.resources)),
            "reuse_sessions": spec.reuse_sessions,
        }

    def adopt(self, submission: LocalPlanSubmission, spec: QueueSpec) -> None:
        """Bring an older MCP-admitted run into the scheduler explicitly."""
        progress = submission.get_task_status()
        if progress["status"] not in ("accepted", "ready_for_review"):
            raise ValueError(
                "Adopt a pending run only after checking its controller has stopped"
            )
        scope: Document = {
            "_id": submission.context.run_id,
            "principal_id": submission.context.principal_id,
            "project_id": submission.context.project_id,
            "request_id": submission.context.request_id,
            "submission.status": "accepted",
            "queue_spec": {"$exists": False},
            "decision": {"$exists": False},
        }
        spec_doc = self.spec(submission.context, spec)
        update = self.jobs.update_one(
            scope,
            {
                "$set": {
                    "queue_spec": spec_doc,
                    "queue_binding": submission.context.model_dump(mode="json"),
                    "queue": {"state": "queued", "created": time.time()},
                }
            },
        )
        if not update.matched_count:
            raise ValueError("Task has already been scheduled or finished")

    @action_window()
    def claim(self, context: RequestContext) -> Lease | None:
        run_id = context.run_id
        scope: Document = {
            "_id": run_id,
            "request_id": context.request_id,
            "project_id": context.project_id,
            "principal_id": context.principal_id,
            "queue.state": "queued",
            "queue.pause": {"$ne": True},
        }
        job = self.jobs.find_one(scope)
        if job is None:
            return None
        spec = QueueSpec.model_validate(job["queue_spec"])
        if spec.depends_on:
            finished = self.jobs.find(
                {
                    "_id": {"$in": list(spec.depends_on)},
                    "principal_id": context.principal_id,
                    "project_id": context.project_id,
                    "queue.state": "done",
                },
                {"queue.outcome": 1},
            )
            passed = 0
            for predecessor in finished:
                if document(predecessor["queue"]).get("outcome") not in ("review_received", "completed"):
                    _ = self.jobs.update_one(
                        {**scope, "decision": {"$exists": False}},
                        {"$set": {"queue.state": "done", "queue.outcome": "dependency_failed",
                                  "queue.failed_dependency": predecessor["_id"], "decision": "dependency_failed"}},
                    )
                    return None
                passed += 1
            if passed != len(spec.depends_on):
                return None
        resources = list(spec.resources)
        assignments = (
            document(job["team_roles"])
            if job.get("kind") == "team"
            else {role: job[role] for role in ("engineer", "reviewer")}
        )
        for role in assignments:
            resources.append(
                "session:"
                + session_key(
                    context.principal_id,
                    context.project_id,
                    role,
                    string_field(assignments, role),
                )
            )
        while True:
            gate = self._gate()
            if (
                run_id in gate.active
                or sum(not item.quarantined for item in gate.active.values()) >= gate.capacity
                or any(
                    set(resources).intersection(other.resources)
                    for other in gate.active.values()
                )
            ):
                return None
            permit = Reservation(
                owner=uuid4().hex,
                fence=gate.rev + 1,
                until=time.time() + self.ttl,
                resources=resources,
            )
            granted = self.gates.update_one(
                {"_id": "local", "rev": gate.rev},
                {"$inc": {"rev": 1}, "$set": {"active." + run_id: permit.model_dump()}},
            )
            if granted.matched_count:
                break
        lease = Lease(self.db, run_id, permit, self.ttl)
        scope["$or"] = [
            {"queue.retired": {"$exists": False}},
            {"queue.retired": {"$lt": permit.fence}},
        ]
        update = self.jobs.update_one(
            scope,
            {
                "$set": {
                    "queue.state": "running",
                    "queue.owner": permit.owner,
                    "queue.fence": permit.fence,
                    "queue.until": permit.until,
                }
            },
        )
        if not update.matched_count:
            self.release(lease)
            return None
        return lease

    def run(
        self,
        context: RequestContext,
        workers: Mapping[str, LocalWorker],
        *,
        timeout: float,
        team_execute: Callable[[Lease, Mapping[str, StdioTool]], str] | None = None,
        recover: bool = True,
    ) -> str:
        if context.artifact_root is None:
            raise ValueError("Scheduled runs require an artifact root")
        row = self.jobs.find_one({"_id": context.run_id}, {"kind": 1, "queue_spec.reuse_sessions": 1})
        if row and (row.get("kind") == "team") != (team_execute is not None):
            raise ValueError("Task requires its admitted workflow handler")
        if recover:
            self.recover()
        lease = self.claim(context)
        if lease is None:
            return "not_claimed"
        resources = [
            key for key in lease.reservation.resources if not key.startswith("session:")
        ]
        try:
            with reserve_resources(self.resource_root, resources, context.run_id):
                servers: dict[str, StdioTool] = {}
                for key, tool in self.project_tools.get(context.project_id, {}).items():
                    if key in resources:
                        name = key.replace(":", "-")
                        cli_args = (
                            *tool.args,
                            "--resource-root",
                            str(self.resource_root),
                            "--scheduler-run",
                            context.run_id,
                        )
                        servers[name] = StdioTool(tool.command, cli_args, tool.env, binding=tool)
                result = self._dispatch(
                    lease,
                    context.artifact_root,
                    context.worker_path,
                    workers,
                    timeout,
                    servers,
                    team_execute,
                )
            if result == "needs_reconciliation":
                # The handler returned and its grants were revoked. Uncertain
                # evidence is retained independently of the execution slot.
                shared = row and document(row["queue_spec"]).get("reuse_sessions")
                if shared or any(key.startswith("desktop:") for key in resources) or any(
                    "--persistent" in tool.args for tool in servers.values()
                ):
                    self._quarantine(lease.run_id, lease.reservation)
                else:
                    self.release(lease)
            return result
        except ResourceBusy:
            self._return_unstarted(lease.run_filter(), lease.reservation.fence)
            self.release(lease)
            return "not_claimed"

    def _dispatch(
        self,
        lease: Lease,
        artifact_root: Path,
        worker_path: str,
        workers: Mapping[str, LocalWorker],
        timeout: float,
        servers: Mapping[str, StdioTool],
        team_execute: Callable[[Lease, Mapping[str, StdioTool]], str] | None,
    ) -> str:
        changes: Document = {}
        try:
            if team_execute:
                outcome = team_execute(lease, servers)
            else:
                workflow = MongoFixWorkflow(
                    self.db,
                    artifact_root,
                    workers=workers,
                    worker_path=worker_path,
                    timeout=timeout,
                    lease=lease,
                    engineer_tools=servers,
                )
                outcome = workflow.resume(lease.run_id).get("status")
            if not outcome:
                raise RecoveryError("Missing workflow outcome")
            state = "done"
        except WaitingSite as exc:
            outcome = state = "waiting_site"
            changes["queue.site"] = exc.details
        except ProjectLimitReached as exc:
            outcome = state = "waiting_budget"
            changes["queue.limit"] = exc.resource
        except ProjectDataDenied:
            outcome = state = "waiting_policy"
        except WaitingMaster:
            outcome = state = "waiting_master"
        except WorkerLoginRequired as exc:
            outcome = state = "waiting_worker"
            changes.update({"queue.login_engine": exc.engine, "login_alert": exc.alert()})
        except WorkerBlocked:
            outcome = state = "waiting_worker"
        except TaskCancelled:
            outcome, state = "cancelled", "done"
        except Paused:
            outcome = state = "paused"
        except (RecoveryError, OSError, ValueError, subprocess.SubprocessError) as exc:
            held = self.jobs.update_one(
                lease.run_filter(),
                {
                    "$set": {
                        "queue.state": "needs_reconciliation",
                        "queue.error": type(exc).__name__,
                    }
                },
            )
            if held.matched_count:
                return "needs_reconciliation"
            raise
        changes.update({"queue.state": state, "queue.outcome": outcome})
        condition = lease.run_filter()
        condition["decision"] = {"$nin": ["cancel_requested", "cancelled"]}
        update = self.jobs.update_one(condition, {"$set": changes})
        if not update.matched_count:
            update = self.jobs.update_one(
                {**lease.run_filter(), "decision": {"$in": ["cancel_requested", "cancelled"]}},
                {
                    "$set": {
                        "queue.state": "done",
                        "queue.outcome": "cancelled",
                        "decision": "cancelled",
                    }
                },
            )
            if update.matched_count:
                outcome = "cancelled"
                _ = self.db.executions.update_many(
                    {
                        "run_id": lease.run_id,
                        "state": "started",
                        **lease.stage_filter(),
                    },
                    {"$set": {"state": "cancelled"}},
                )
        if not update.matched_count:
            raise RecoveryError("Completion lost its scheduler lease")
        self.release(lease)
        return outcome

    def close_uncertain(self, context: RequestContext) -> str:
        scope: Document = {
            "_id": context.run_id,
            "principal_id": context.principal_id,
            "project_id": context.project_id,
        }
        uncertain: Document = {
            **scope,
            "queue.state": {"$in": ["needs_reconciliation", "closing"]},
            "decision": {"$in": [None, "cancel_requested", "cancelled"]},
        }
        row = self.jobs.find_one(uncertain, {"queue.fence": 1})
        fence = document(row["queue"]).get("fence") if row and "queue" in row else None
        prefix = "active." + context.run_id
        if row and fence is None and (
            self.db.executions.find_one({"run_id": context.run_id, "state": "started"}, {"_id": 1})
            or self.gates.find_one({"_id": "local", prefix: {"$exists": True}}, {"_id": 1})
        ):
            raise ValueError("Missing scheduler fence for active execution evidence; reconcile the lease first")
        if row is None or not self.jobs.update_one(
            {**uncertain, "queue.fence": fence},
            {"$set": {"queue.state": "closing", "decision": "cancel_requested"}},
        ).matched_count:
            if self.jobs.find_one(
                {**scope, "queue.outcome": "cancelled", "decision": "cancelled"}
            ):
                return "cancelled"
            raise ValueError(
                "Requires an uncertain unfinished task and a confirmed stopped worker"
            )
        if fence is not None:
            _ = self.db.executions.update_many(
                {"run_id": context.run_id, "state": "started", "lease_fence": fence},
                {"$set": {"state": "finished", "result": {"status": "cancelled"},
                          "operator_confirmed_stopped": True}},
            )
        _ = self.jobs.update_one(
            {**scope, "queue.fence": fence, "queue.state": "closing"},
            {
                "$set": {
                    "decision": "cancelled",
                    "queue.state": "done",
                    "queue.outcome": "cancelled",
                }
            },
        )
        if fence is not None:
            _ = self.gates.update_one(
                {"_id": "local", prefix + ".fence": fence},
                {"$unset": {prefix: ""}, "$inc": {"rev": 1}},
            )
        return "cancelled"

    def control(
        self, context: RequestContext, action: Literal["pause", "resume"]
    ) -> str:
        base: Document = {
            "_id": context.run_id,
            "project_id": context.project_id,
            "principal_id": context.principal_id,
            "queue_spec": {"$exists": True},
            "decision": {"$exists": False},
        }
        if self.jobs.update_one(
            {**base, "queue.state": "waiting_site"},
            {"$set": {"queue.pause": action == "pause"}},
        ).matched_count:
            return "waiting_site"
        if action == "pause":
            if self.jobs.update_one(
                {**base, "queue.state": "queued"},
                {"$set": {"queue.state": "paused", "queue.pause": True}},
            ).matched_count:
                return "paused"
            if self.jobs.update_one(
                {**base, "queue.state": "running"}, {"$set": {"queue.pause": True}}
            ).matched_count:
                return "pause_requested"
        elif self.jobs.update_one(
            {
                **base,
                "queue.state": {
                    "$in": [
                        "paused",
                        "queued",
                        "waiting_master",
                        "waiting_worker",
                        "waiting_budget",
                        "waiting_policy",
                    ]
                },
            },
            {
                "$set": {"queue.pause": False, "queue.state": "queued"},
                "$unset": {"queue.limit": "", "queue.outcome": "", "queue.login_engine": "", "login_alert": ""},
            },
        ).matched_count:
            return "queued"
        record = self.jobs.find_one(base)
        if record is None:
            raise ValueError("Task unavailable for scheduling")
        return string_field(document(record["queue"]), "state")
