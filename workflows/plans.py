"""Admit a fixed local plan and read the progress and verified result of its bound request."""

import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError, PyMongoError

from .artifacts import RecoveryError, verified_task_result
from .pipeline import LocalWorker, Role, _select_worker


Name = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_-][a-zA-Z0-9_.-]*$")]
Objective = Annotated[str, Field(min_length=1, max_length=8192, pattern=r"\S")]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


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


class RequestContext(_StrictModel):
    """Trusted launch metadata for one stdio session. Never accepted as tool arguments."""

    request_id: Name
    principal_id: Name
    project_id: Name
    project: Path
    source_files: Annotated[list[Path], Field(min_length=1)]
    test_file: Path
    worker_path: str
    artifact_root: Path | None = None

    @property
    def run_id(self) -> str:
        return "local-" + _digest([self.principal_id, self.project_id, self.request_id])

    def validate_paths(self) -> None:
        files = [*self.source_files, self.test_file]
        if (not self.project.is_absolute() or len(files) != len(set(files))
                or any(path.is_absolute() or path == Path(".") or ".." in path.parts for path in files)):
            raise ValueError("Expected an absolute project and distinct project-relative source and test files")
        if any(not os.path.isabs(entry) for entry in self.worker_path.split(os.pathsep)):
            raise ValueError("Worker PATH entries must be absolute")
        if self.artifact_root is not None and not self.artifact_root.is_absolute():
            raise ValueError("Expected an absolute artifact root")


def run_document(run_id: str, prompt: str, project: Path, source_files: Sequence[Path], test_file: Path,
                 engineer: str, reviewer: str) -> dict:
    return {"_id": run_id, "task": prompt, "project": str(project),
            "sources": [str(name) for name in source_files], "test": str(test_file),
            "engineer": engineer, "reviewer": reviewer}


def _digest(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def _recorded_progress(run_id: str, records: Mapping[str, dict | None]) -> str:
    finished_states = {
        "prepare": ("baseline_failed_to_reproduce", "implementation_failed", "tests_failed",
                    "verification_failed", "ready_for_review"),
        "review": ("review_received", "review_failed"),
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
        if record.get("state") != "finished" or not isinstance(result, dict) or result.get("status") not in outcomes:
            return "needs_reconciliation"
        status = result["status"]
    return status


class LocalPlanSubmission:
    def __init__(self, db: Database, context: RequestContext, workers: Mapping[str, LocalWorker]):
        context.validate_paths()
        self.runs = db["workflow_runs"]
        self.executions = db["executions"]
        self.context = context
        self.workers = workers
        self.artifact_root = context.artifact_root.resolve() if context.artifact_root is not None else None

    def _task_progress(self, run_id: str | None, *, with_evidence: bool) -> tuple[dict, dict]:
        context = self.context
        bound_id = context.run_id
        if run_id is not None and run_id != bound_id:
            raise ValueError("Task not found for this request")
        binding = {"_id": bound_id, "principal_id": context.principal_id, "project_id": context.project_id,
                   "request_id": context.request_id, "submission.status": "accepted"}
        try:
            if self.runs.find_one(binding, {"_id": 1}) is None:
                raise ValueError("Task not found for this request")
            fields = {"_id": 0, "run_id": 1, "stage": 1, "state": 1, "result" if with_evidence else "result.status": 1}
            # Read review first so a concurrent transition cannot pair a new review with an older preparation.
            records = {stage: self.executions.find_one({"_id": f"{bound_id}/{stage}"}, fields)
                       for stage in ("review", "prepare")}
            status = _recorded_progress(bound_id, records)
        except PyMongoError:
            raise ValueError("Cannot read task status from MongoDB") from None
        return {"request_id": context.request_id, "run_id": bound_id, "status": status}, records

    def get_task_status(self, run_id: str | None = None) -> dict:
        progress, _ = self._task_progress(run_id, with_evidence=False)
        return progress

    def get_task_result(self, run_id: str | None = None) -> dict:
        progress, records = self._task_progress(run_id, with_evidence=True)
        if progress["status"] != "review_received":
            return progress
        root = self.artifact_root
        if root is None:
            raise ValueError("Task result requires a configured artifact root")
        try:
            result = verified_task_result(root, records["prepare"]["result"], records["review"]["result"])
        except (KeyError, TypeError, ValueError, RecoveryError):
            raise ValueError("Task result evidence could not be verified") from None
        return {**progress, **result}

    def submit(self, **arguments) -> dict:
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
        normalized = plan.model_dump()
        normalized["tasks"] = [step.model_dump() for step in (writer, reader)]
        plan_hash = _digest(normalized)
        receipt = {"request_id": context.request_id, "run_id": run_id, "thread_id": run_id,
                   "plan_revision": 1, "plan_sha256": plan_hash, "status": "accepted",
                   "engineer": writer.worker_name(), "reviewer": reader.worker_name()}
        prompt = f"{plan.objective}\n\nEngineer: {writer.objective}\nReviewer: {reader.objective}"
        record = run_document(run_id, prompt, context.project, context.source_files, context.test_file,
                              writer.worker_name(), reader.worker_name())
        record.update(principal_id=context.principal_id, project_id=context.project_id,
                      request_id=context.request_id, thread_id=run_id, plan=normalized, submission=receipt)

        # Match only admission fields. Later execution metadata does not change this receipt.
        def replay() -> dict | None:
            existing = self.runs.find_one({"_id": run_id}, {key: 1 for key in record})
            if existing is not None and existing != record:
                raise ValueError("A different plan or project binding already exists for this request")
            return existing["submission"] if existing is not None else None

        try:
            previous = replay()
            if previous is not None:
                return previous
            worker_engines = {}
            for step in (writer, reader):
                worker = _select_worker(step.role, step.worker_name(), self.workers, context.worker_path)
                if step.engine is not None and step.engine != worker.engine:
                    raise ValueError(f"Worker engine differs from the requested engine for {step.role}")
                worker_engines[step.role] = worker.engine
            try:
                self.runs.insert_one({**record, "worker_engines": worker_engines})
            except DuplicateKeyError:
                previous = replay()
                if previous is None:
                    raise ValueError("Could not confirm the existing submission") from None
                return previous
        except PyMongoError:
            raise ValueError("Cannot confirm submission in MongoDB. Retry the same bound request.") from None
        return receipt
