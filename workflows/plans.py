"""Admit a fixed local plan and read the progress and verified result of its bound request."""

import hashlib
import json
import os
import time
from collections.abc import Mapping, Sequence
from operator import not_
from pathlib import Path
from typing import Annotated, ClassVar, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field
from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError, PyMongoError

from core.documents import Document, document, is_document, string_field
from core.emergency import action_window
from core.identifiers import Name, Objective
from core.project_budget import ProjectBudget
from core.project_workers import ProjectWorkers

from .artifacts import verified_task_result
from .cargo_regression import validate_inputs
from .pipeline import (
    LocalWorker,
    Role,
    WorkerFailureReason,
    WorkerUnavailable,
    select_worker,
)
from .verification import RecoveryError, running_verifier


class _StrictModel(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class PlanTask(_StrictModel):
    id: Name
    role: Role
    objective: Objective
    depends_on: Annotated[list[Name], Field(max_length=1)]
    engine: Literal["codex", "claude"] | None = None
    worker_id: Name | None = None

    def worker_name(self) -> str:
        return self.worker_id or self.engine or ("codex" if self.role == "engineer" else "claude")


class FixPlan(_StrictModel):
    schema_version: Annotated[int, Field(ge=1, le=1)] = 1
    project_id: Name
    objective: Objective
    mode: Literal["pipeline"] = "pipeline"
    tasks: Annotated[list[PlanTask], Field(min_length=2, max_length=2)]
    max_rounds: Annotated[int, Field(ge=1, le=1)] = 1


class ProjectBinding(_StrictModel):
    """Controller-owned files and runtimes for a local project."""

    project_id: Name
    project: Path
    source_files: list[Path] = Field(default_factory=list)
    test_file: Path | None = None
    cargo_inputs: dict[str, str] = Field(default_factory=dict, exclude_if=not_)
    worker_path: str
    artifact_root: Path | None = None

    def files(self) -> list[Path]:
        tests = [self.test_file] if self.test_file is not None else []
        modules = [Path(name) for name in self.cargo_inputs if name.startswith("tests/") and Path(name) != self.test_file]
        return [*self.source_files, *tests, *modules]

    def regression_test(self) -> Path:
        if not self.source_files or self.test_file is None:
            raise ValueError("Engineering requires admitted sources and an original regression test")
        return self.test_file

    def validate_paths(self) -> None:
        files = self.files()
        if self.cargo_inputs:
            validate_inputs(self.cargo_inputs, self.source_files, self.regression_test())
        if (not self.project.is_absolute() or len(files) != len(set(files))
                or any(path.is_absolute() or path == Path() or ".." in path.parts for path in files)):
            raise ValueError("Expected an absolute project and distinct project-relative source and test files")
        if any(not Path(entry).is_absolute() for entry in self.worker_path.split(os.pathsep)):
            raise ValueError("Worker PATH entries must be absolute")
        if self.artifact_root is not None and not self.artifact_root.is_absolute():
            raise ValueError("Expected an absolute artifact root")


class RequestContext(ProjectBinding):
    """Trusted launch metadata for one stdio session. Never accepted as tool arguments."""

    request_id: Name
    principal_id: Name

    @property
    def run_id(self) -> str:
        return "local-" + _digest([self.principal_id, self.project_id, self.request_id])


def run_document(run_id: str, prompt: str, project: Path, source_files: Sequence[Path], test_file: Path,
                 engineer: str, reviewer: str) -> Document:
    return {"_id": run_id, "task": prompt, "project": str(project),
            "sources": [str(name) for name in source_files], "test": str(test_file),
            "engineer": engineer, "reviewer": reviewer}


def _digest(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def _recorded_progress(run_id: str, records: Mapping[str, Document | None]) -> str:
    finished_states = {
        "prepare": ("baseline_failed_to_reproduce", "implementation_failed", "tests_failed",
                    "verification_failed", "verifier_error", "ready_for_review"),
        "review": ("review_received", "review_failed", "verifier_error"),
    }
    status = "accepted"
    for stage, outcomes in finished_states.items():
        record = records[stage]
        if record is None:
            continue
        if (record.get("run_id") != run_id or record.get("stage") != stage
                or (stage == "review" and status != "ready_for_review")):
            return "needs_reconciliation"
        if record.get("state") == "started" and "result" not in record:
            status = f"{stage}_started"
            continue
        result = record.get("result")
        outcome = result.get("status") if is_document(result) else None
        if record.get("state") != "finished" or not isinstance(outcome, str) or outcome not in outcomes:
            return "needs_reconciliation"
        status = outcome
    return status


class SubmissionReceipt(TypedDict):
    request_id: str
    run_id: str
    thread_id: str
    plan_revision: int
    plan_sha256: str
    status: Literal["accepted"]
    engineer: str
    reviewer: str


class StoreUnavailable(ValueError):
    """MongoDB could not be read or written; the request itself may be sound."""


class TaskNotFound(ValueError):
    """No admitted task is visible to this request."""


class ResultVerificationError(ValueError):
    """The controller cannot verify a completed run's delivery evidence."""


class _WorkerBlocker(_StrictModel):
    role: Role
    reason: WorkerFailureReason


def confirm_cancellation(runs: Collection[Document], executions: Collection[Document], run_id: str) -> str:
    """Finish an accepted stop once the last claimed stage has released its process."""
    stages = [f"{run_id}/prepare", f"{run_id}/review"]
    claimed = executions.find_one({"_id": {"$in": stages}, "state": "started"}, {"_id": 1})
    if claimed is None:
        _ = runs.update_one({"_id": run_id, "decision": "cancel_requested"}, {"$set": {"decision": "cancelled"}})
    run = runs.find_one({"_id": run_id, "decision": {"$in": ["cancel_requested", "cancelled"]}}, {"decision": 1})
    if run is None:
        raise RecoveryError(f"{run_id}: missing cancellation decision")
    return string_field(run, "decision")


class LocalPlanSubmission:
    def __init__(self, db: Database[Document], context: RequestContext, workers: Mapping[str, LocalWorker],
                 *, queue_spec: Document | None = None):
        self.queue_spec: Document | None = queue_spec
        self.budget: ProjectBudget = ProjectBudget(db, context.project_id, context.project, context.artifact_root)
        context.validate_paths()
        _ = context.regression_test()
        self.runs: Collection[Document] = db["workflow_runs"]
        self.executions: Collection[Document] = db["executions"]
        self.requests: Collection[Document] = db["user_requests"]
        self.context: RequestContext = context
        self.db: Database[Document] = db
        self.workers: Mapping[str, LocalWorker] = workers
        self.artifact_root: Path | None = context.artifact_root.resolve() if context.artifact_root is not None else None

    def _request_filter(self) -> Document:
        fields: Document = self.context.model_dump(mode="json")
        return {"_id": self.context.request_id, **{f"context.{key}": value for key, value in fields.items()}}

    def _run_filter(self) -> Document:
        context = self.context
        return {"_id": context.run_id, "principal_id": context.principal_id, "project_id": context.project_id,
                "request_id": context.request_id, "submission.status": "accepted"}

    def _task_progress(self, run_id: str | None, *, with_evidence: bool) -> tuple[dict[str, str], dict[str, Document | None]]:
        context = self.context
        bound_id = context.run_id
        if run_id is not None and run_id != bound_id:
            raise TaskNotFound("Task not found for this request")
        binding = self._run_filter()
        progress = {"request_id": context.request_id, "run_id": bound_id}
        try:
            run = self.runs.find_one(binding, {"decision": 1, "queue": 1})
            if run is None:
                failure = self.requests.find_one({**self._request_filter(), "worker_blocker": {"$exists": True}},
                                                 {"worker_blocker": 1})
                if failure is None:
                    raise TaskNotFound("Task not found for this request")
                # A concurrent retry may have admitted the run while we were reading its last rejection.
                run = self.runs.find_one(binding, {"decision": 1, "queue": 1})
                if run is None:
                    blocker = _WorkerBlocker.model_validate(failure["worker_blocker"])
                    return {**progress, "status": "worker_unavailable", "role": blocker.role, "reason": blocker.reason}, {}
            decision = run.get("decision")
            if decision in ("cancel_requested", "cancelled"):
                return {**progress, "status": str(decision)}, {}
            queue = run.get("queue")
            if is_document(queue) and decision == "dependency_failed":
                return {**progress, "status": "dependency_failed",
                        "failed_dependency": string_field(queue, "failed_dependency")}, {}
            if is_document(queue) and queue.get("state") == "waiting_policy":
                return {**progress, "status": "waiting_policy"}, {}
            if is_document(queue) and queue.get("state") == "waiting_budget":
                return {**progress, "status": "waiting_budget", "limit": string_field(queue, "limit")}, {}
            fields = {"_id": 0, "run_id": 1, "stage": 1, "state": 1, "result" if with_evidence else "result.status": 1}
            # Read review first so a concurrent transition cannot pair a new review with an older preparation.
            records = {stage: self.executions.find_one({"_id": f"{bound_id}/{stage}"}, fields)
                       for stage in ("review", "prepare")}
            status = _recorded_progress(bound_id, records)
            if status == "needs_reconciliation":
                # A stop may have closed a stage between reading the run and reading its ledger.
                cancelled = self.runs.find_one({**binding, "decision": {"$in": ["cancel_requested", "cancelled"]}},
                                               {"decision": 1})
                if cancelled is not None:
                    return {**progress, "status": string_field(cancelled, "decision")}, {}
        except PyMongoError:
            raise StoreUnavailable("Cannot read task status from MongoDB") from None
        return {**progress, "status": status}, records

    def get_task_status(self, run_id: str | None = None) -> dict[str, str]:
        progress, _ = self._task_progress(run_id, with_evidence=False)
        return progress

    def cancel(self, run_id: str) -> dict[str, str]:
        progress = self.get_task_status(run_id)
        if progress["status"] == "cancelled":
            return progress
        if progress["status"] not in ("accepted", "prepare_started", "ready_for_review", "review_started", "cancel_requested", "waiting_budget", "waiting_policy"):
            raise ValueError("Only an admitted, unfinished task can be stopped")
        # Only one of terminal completion and /stop can acquire the open decision.
        updated = self.runs.update_one({**self._run_filter(), "decision": {"$exists": False}},
                                       {"$set": {"decision": "cancel_requested"}})
        if updated.matched_count == 0:
            current = self.get_task_status(run_id)
            if current["status"] not in ("cancel_requested", "cancelled"):
                raise ValueError("Task is already finished or outside this request")
        return {**progress, "status": confirm_cancellation(self.runs, self.executions, run_id)}

    def get_task_result(self, run_id: str | None = None) -> Document:
        progress, records = self._task_progress(run_id, with_evidence=True)
        if progress["status"] != "review_received":
            return dict(progress)
        root = self.artifact_root
        if root is None:
            raise ResultVerificationError("Task result requires a configured artifact root")
        try:
            prepare = document(document(records["prepare"])["result"])
            review = document(document(records["review"])["result"])
            with running_verifier(root):
                result = verified_task_result(root, prepare, review)
        except (KeyError, TypeError, ValueError, RecoveryError):
            raise ResultVerificationError("Task result evidence could not be verified") from None
        return {**progress, **result}

    @action_window()
    def submit(self, **arguments: object) -> SubmissionReceipt:
        plan = FixPlan.model_validate(arguments)
        context = self.context
        if plan.project_id != context.project_id:
            raise ValueError("Project is outside the bound request")
        steps = {task.role: task for task in plan.tasks}
        if set(steps) != {"engineer", "reviewer"}:
            raise ValueError("Expected one engineer and one reviewer")
        writer, reader = steps["engineer"], steps["reviewer"]
        if writer.id == reader.id or writer.depends_on or reader.depends_on != [writer.id]:
            raise ValueError("The reviewer must depend on the independent engineer task")

        run_id = context.run_id
        saved = self.runs.find_one({"_id": run_id}, {"project_workers": 1, "engineer": 1, "reviewer": 1})
        if saved is None:
            self.budget.model_policy().check_data("internal")
        roster = (ProjectWorkers.model_validate({"workers": saved.get("project_workers")}) if saved
                  else ProjectWorkers.load(self.db, context.project_id, context.project))
        workers = {name: worker for name, worker in self.workers.items()
                   if roster.includes(name) and roster.supports_effort(name, worker.engine)}

        def choose(step: PlanTask) -> str:
            preferred = step.worker_name()
            if step.worker_id or roster.workers is None:
                return preferred
            if saved:
                return string_field(saved, step.role)
            candidates = [name for name, worker in workers.items()
                          if step.role in worker.roles and step.engine in (None, worker.engine)]
            return preferred if preferred in candidates or not candidates else min(candidates)

        names = {step.role: choose(step) for step in (writer, reader)}
        normalized: Document = plan.model_dump()
        normalized["tasks"] = [step.model_dump() for step in (writer, reader)]
        plan_hash = _digest(normalized)
        receipt: SubmissionReceipt = {"request_id": context.request_id, "run_id": run_id, "thread_id": run_id,
                   "plan_revision": 1, "plan_sha256": plan_hash, "status": "accepted",
                   "engineer": names["engineer"], "reviewer": names["reviewer"]}
        prompt = f"{plan.objective}\n\nEngineer: {writer.objective}\nReviewer: {reader.objective}"
        record = run_document(run_id, prompt, context.project, context.source_files, context.regression_test(),
                              names["engineer"], names["reviewer"])
        if context.cargo_inputs:
            record["cargo_inputs"] = context.cargo_inputs
        record.update(principal_id=context.principal_id, project_id=context.project_id,
                      request_id=context.request_id, thread_id=run_id, plan=normalized, submission=receipt)

        if self.queue_spec is not None:
            record["queue_spec"] = self.queue_spec
            record["queue_binding"] = context.model_dump(mode="json")
        # Match only admission fields. Later execution metadata does not change this receipt.
        def replay() -> SubmissionReceipt | None:
            existing = self.runs.find_one({"_id": run_id}, dict.fromkeys(record, 1))
            if existing is not None and existing != record:
                raise ValueError("A different plan or project binding already exists for this request")
            return receipt if existing is not None else None

        try:
            previous = replay()
            if previous is not None:
                return previous
            worker_engines = {}
            for step in (writer, reader):
                try:
                    worker = select_worker(step.role, names[step.role], workers, context.worker_path)
                except WorkerUnavailable as exc:
                    blocker = _WorkerBlocker(role=step.role, reason=exc.reason)
                    _ = self.requests.update_one(self._request_filter(), {"$set": {"worker_blocker": blocker.model_dump()}})
                    previous = replay()
                    if previous is not None:
                        return previous
                    raise
                if step.engine is not None and step.engine != worker.engine:
                    raise ValueError(f"Worker engine differs from the requested engine for {step.role}")
                worker_engines[step.role] = worker.engine
            self.budget.reserve(run_id + "/admission")
            try:
                initial: Document = {"queue": {"state": "queued", "created": time.time()}} if self.queue_spec is not None else {}
                _ = self.runs.insert_one({**record, "worker_engines": worker_engines, "project_workers": roster.model_dump(mode="json")["workers"], **initial})
            except DuplicateKeyError:
                previous = replay()
                if previous is None:
                    raise ValueError("Could not confirm the existing submission") from None
                return previous
        except PyMongoError:
            raise StoreUnavailable("Cannot confirm submission in MongoDB. Retry the same bound request.") from None
        return receipt
