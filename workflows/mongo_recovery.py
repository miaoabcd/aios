"""Recover a verified local fix with a MongoDB execution ledger and LangGraph checkpoints."""

import hashlib
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Protocol, cast

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.mongodb import MongoDBSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from pydantic import TypeAdapter, ValidationError
from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError, PyMongoError
from typing_extensions import NotRequired, Required, TypedDict

from core.attachments import file_sha256
from core.cancellation import TaskCancelled, monitor_cancellation
from core.documents import Document, document, string_field
from core.emergency import stopped
from core.native_login import WorkerLoginRequired
from core.project_budget import ProjectBudget, ProjectLimitReached
from core.project_models import ProjectDataDenied
from core.project_skills import ProjectSkills
from core.project_workers import ProjectWorkers
from workers.mcp import StdioTool
from workers.session import NativeSession

from .artifacts import verified_review_input
from .pipeline import LocalWorker, request_review, run_local_fix, select_worker
from .plans import confirm_cancellation, run_document
from .verification import RecoveryError, VerifierError, running_verifier

__all__ = ["FixState", "MongoFixWorkflow", "RecoveryError"]


class FixState(TypedDict, total=False):
    run_id: Required[str]
    status: str
    run_dir: str
    review_ref: str | None
    error: str | None


class _Task(TypedDict):
    task: str
    project: str
    sources: list[str]
    test: str
    engineer: str
    reviewer: str
    worker_engines: NotRequired[dict[str, str]]
    cargo_inputs: NotRequired[dict[str, str]]


_TASK = TypeAdapter(_Task)
_STATE = TypeAdapter(FixState)


def _validate_run_id(value: object) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("A nonempty run_id is required")


def _after_prepare(state: FixState) -> str:
    return "review" if state.get("status") == "ready_for_review" else END


class ExecutionLease(Protocol):
    def session(self, role: str, name: str, worker: LocalWorker) -> NativeSession | None: ...
    def run_filter(self) -> Document: ...
    def stage_fields(self) -> Document: ...
    def stage_filter(self) -> Document: ...
    def check(self, *, boundary: bool = False) -> None: ...


class MongoFixWorkflow:
    def __init__(self, db: Database[Document], log_root: Path, *, workers: Mapping[str, LocalWorker],
                 worker_path: str, timeout: float = 1800, lease: ExecutionLease | None = None,
                 engineer_tools: Mapping[str, StdioTool] | None = None):
        self.engineer_tools: Mapping[str, StdioTool] | None = engineer_tools
        self.lease: ExecutionLease | None = lease
        self.runs: Collection[Document] = db["workflow_runs"]
        self.executions: Collection[Document] = db["executions"]
        self.log_root: Path = log_root.resolve()
        self.workers: dict[str, LocalWorker] = dict(workers)
        self.worker_path: str = worker_path
        self.timeout: float = timeout
        graph: StateGraph[FixState, None, FixState, FixState] = StateGraph(FixState)
        _ = graph.add_node("prepare", self._prepare)
        _ = graph.add_node("review", self._review)
        _ = graph.add_edge(START, "prepare")
        _ = graph.add_conditional_edges("prepare", _after_prepare,
                                    ["review", END])
        _ = graph.add_edge("review", END)
        self.graph: CompiledStateGraph[FixState, None, FixState, FixState] = graph.compile(checkpointer=MongoDBSaver(db.client, db_name=db.name))

    def start(self, run_id: str, prompt: str, project: Path, *, source_files: Sequence[Path],
              test_file: Path, engineer: str = "codex", reviewer: str = "claude") -> FixState:
        _validate_run_id(run_id)
        _ = select_worker("engineer", engineer, self.workers, self.worker_path)
        _ = select_worker("reviewer", reviewer, self.workers, self.worker_path)
        try:
            _ = self.runs.insert_one(run_document(run_id, prompt, project.resolve(), source_files,
                                              test_file, engineer, reviewer))
        except DuplicateKeyError as exc:
            raise ValueError(f"Run {run_id!r} already exists; use resume") from exc
        return self.resume(run_id)

    def resume(self, run_id: str) -> FixState:
        _validate_run_id(run_id)
        run = self.runs.find_one({"_id": run_id}, {"decision": 1, "queue_spec": 1})
        if run is None:
            raise ValueError(f"Unknown run {run_id!r}")
        if "queue_spec" in run and self.lease is None:
            raise RecoveryError("Use the scheduler for an enrolled task")
        if run.get("decision") in ("cancel_requested", "cancelled"):
            return {"run_id": run_id, "status": confirm_cancellation(self.runs, self.executions, run_id)}
        config: RunnableConfig = {"configurable": {"thread_id": run_id}}
        snapshot = self.graph.get_state(config)
        values = cast(object, snapshot.values)
        if not values or snapshot.next:
            initial: FixState | None = None if values else {"run_id": run_id}
            try:
                values = self.graph.invoke(initial, config, durability="sync")
            except TaskCancelled:
                return {"run_id": run_id, "status": confirm_cancellation(self.runs, self.executions, run_id)}
        try:
            state = _STATE.validate_python(values, strict=True)
        except ValidationError as exc:
            raise RecoveryError(f"{run_id}: incomplete graph state") from exc
        if state.get("run_id") != run_id or not state.get("status"):
            raise RecoveryError(f"{run_id}: incomplete graph state")
        return state

    def _check_cancel(self, run_id: str) -> None:
        if stopped():
            raise TaskCancelled()
        try:
            if self.lease is not None:
                self.lease.check()
            decision = self.runs.find_one(
                {"_id": run_id, "decision": {"$in": ["cancel_requested", "cancelled"]}},
                {"_id": 1},
            )
        except PyMongoError as exc:
            raise RecoveryError(f"{run_id}: cannot read cancellation decision") from exc
        if decision is not None:
            raise TaskCancelled()

    def _reserve(self, run_id: str, stage: str, *, call: bool = False) -> None:
        row = self.runs.find_one({"_id": run_id}, {"project_id": 1, "project": 1})
        if row and isinstance(project_id := row.get("project_id"), str):
            budget = ProjectBudget(self.runs.database, project_id, Path(string_field(row, "project")), self.log_root)
            if call:
                budget.model_policy().check_data("internal")
            budget.reserve(f"{run_id}/{stage}", call=call)

    def _once(self, run_id: str, stage: str, execute: Callable[[], Document]) -> Document:
        operation = f"{run_id}/{stage}"
        if self.lease is not None:
            self.lease.check(boundary=True)
        if not self.executions.find_one({"_id": operation}, {"_id": 1}):
            self._reserve(run_id, stage)
        guard = self.lease.stage_fields() if self.lease is not None else {}
        owner = self.runs.find_one({"_id": run_id}, {"_id": 0, "principal_id": 1, "project_id": 1}) or {}
        try:
            _ = self.executions.insert_one({**owner, "created_at": time.time(), "_id": operation, "run_id": run_id, "stage": stage,
                                        "state": "started", **guard})
        except DuplicateKeyError:
            self._check_cancel(run_id)
            previous = self.executions.find_one({"_id": operation, "state": "finished"})
            if previous is None:
                raise RecoveryError(f"{operation}: execution already claimed; reconcile before retrying") from None
            return document(previous["result"])
        # A controller crash leaves this claim in place, even if the CLI outlives it.
        result: Document
        try:
            binding = self.runs.find_one({"_id": run_id}, {"project_id": 1, "project": 1}) or {}
            project = binding.get("project_id")
            library = (ProjectSkills(project, Path(string_field(binding, "project")), self.log_root).activate()
                       if isinstance(project, str) else nullcontext())
            with library, monitor_cancellation(lambda: self._check_cancel(run_id)):
                result = execute()
            if result.get("status") != "ready_for_review":
                # Arbitrate completion and /stop on the same run before publishing a terminal result.
                fence = self.lease.run_filter() if self.lease is not None else {}
                sealed = self.runs.update_one({"_id": run_id, "decision": {"$exists": False}, **fence},
                                              {"$set": {"decision": "finished"}})
                if sealed.matched_count != 1:
                    self._check_cancel(run_id)
                    raise RecoveryError(f"{operation}: missing run")
        except (ProjectDataDenied, ProjectLimitReached, WorkerLoginRequired):
            # No task action ran. Release only this lease's claim for a later resume.
            fence = self.lease.stage_filter() if self.lease is not None else {}
            _ = self.executions.delete_one({"_id": operation, "state": "started", **fence})
            raise
        except TaskCancelled:
            result = {"status": "cancelled"}
        guard = self.lease.stage_filter() if self.lease is not None else {}
        update = self.executions.update_one({"_id": operation, "state": "started", **guard},
                                            {"$set": {"state": "finished", "result": result}})
        if update.matched_count != 1:
            raise RecoveryError(f"{operation}: lost execution claim")
        if result["status"] == "cancelled":
            raise TaskCancelled()
        return result

    def _prepare(self, state: FixState) -> FixState:
        run_id = state["run_id"]

        def prepare() -> Document:
            try:
                return self._implement_and_verify(run_id)
            except VerifierError as exc:
                return {"status": "verifier_error", "run_dir": exc.directory.name, "error": str(exc)}

        saved = self._once(run_id, "prepare", prepare)
        return _STATE.validate_python({"run_id": run_id, "status": saved["status"],
                                       "run_dir": saved["run_dir"], "error": saved["error"]}, strict=True)

    def _implement_and_verify(self, run_id: str) -> Document:
        record = self.runs.find_one({"_id": run_id})
        if record is None:
            raise RecoveryError(f"{run_id}: missing task")
        try:
            task = _TASK.validate_python(record, strict=True)
        except ValidationError as exc:
            raise RecoveryError(f"{run_id}: invalid stored task") from exc
        if "worker_engines" in task:
            for role in ("engineer", "reviewer"):
                worker = self.workers.get(task[role])
                if worker is None or worker.engine != task["worker_engines"][role]:
                    raise RecoveryError(f"{run_id}: registered {role} engine differs from the admitted plan")
        roster = ProjectWorkers.model_validate({"workers": record.get("project_workers")})
        workers = {
            name: replace(worker, model=roster.model_for(name), effort=roster.effort_for(name))
            for name, worker in self.workers.items() if roster.includes(name)
        }
        result = run_local_fix(
            task["task"], Path(task["project"]), self.log_root,
            source_files=[Path(name) for name in task["sources"]], test_file=Path(task["test"]),
            engineer=task["engineer"], reviewer=task["reviewer"], workers=workers, cargo_inputs=task.get("cargo_inputs"),
            worker_path=self.worker_path, timeout=self.timeout, defer_review=True, engineer_tools=self.engineer_tools,
            before_engineer=lambda: self._reserve(run_id, "prepare/call", call=True),
            engineer_session=self.lease.session("engineer", task["engineer"], self.workers[task["engineer"]]) if self.lease else None,
        )
        saved: Document = {"status": result.status, "run_dir": result.run_dir.name, "error": result.error}
        if result.status == "ready_for_review":
            if result.patch_path is None or result.after is None:
                raise RecoveryError(f"{run_id}: incomplete verification result")
            paths = (result.patch_path, result.run_dir / "review-input.json", result.run_dir / "workers.json",
                     result.before.stdout_path, result.before.stderr_path, result.after.stdout_path,
                     result.after.stderr_path)
            with running_verifier(result.run_dir):
                saved["artifacts"] = {str(p.relative_to(result.run_dir)): file_sha256(p)
                                      for p in paths}
        return saved

    def _review(self, state: FixState) -> FixState:
        run_id = state["run_id"]
        self._check_cancel(run_id)
        finished = self.executions.find_one({"_id": f"{run_id}/review", "state": "finished"})
        if finished:
            return self._review_state(run_id, document(finished["result"]))
        record = self.executions.find_one({"_id": f"{run_id}/prepare", "state": "finished"})
        if record is None or document(record["result"]).get("status") != "ready_for_review":
            raise RecoveryError(f"{run_id}: missing verified execution record")
        saved = document(record["result"])
        try:
            with running_verifier(self.log_root):
                run_dir, materials, evidence = verified_review_input(self.log_root, saved)
                assignment = evidence["workers"]["reviewer"]
        except VerifierError as exc:
            failure: Document = {"status": "verifier_error", "review_ref": None, "error": str(exc)}
            return self._review_state(run_id, self._once(run_id, "review", lambda: failure))
        reader = select_worker("reviewer", assignment["id"], self.workers, self.worker_path)
        plan = self.runs.find_one({"_id": run_id}, {"project_workers": 1}) or {}
        roster = ProjectWorkers.model_validate({"workers": plan.get("project_workers")})
        reader = replace(reader, model=roster.model_for(assignment["id"]), effort=roster.effort_for(assignment["id"]))
        if reader.engine != assignment["engine"]:
            raise RecoveryError(f"{run_id}: registered reviewer engine has changed")

        def perform() -> Document:
            session = self.lease.session("reviewer", assignment["id"], reader) if self.lease else None
            self._reserve(run_id, "review/call", call=True)
            reply = request_review(reader, materials, run_dir, self.worker_path, self.timeout, session)
            stdout = reply.output.stdout_path
            result: Document = {"status": "review_failed", "review_ref": str(stdout.relative_to(run_dir)), "error": reply.error}
            if reply.status == "review_received" and reply.text is not None:
                opinion = reply.text.encode("utf-8")
                with stdout.with_name("review.txt").open("xb") as stream:
                    _ = stream.write(opinion)
                result.update(status="review_received", text_sha256=hashlib.sha256(opinion).hexdigest(),
                              stdout_sha256=file_sha256(stdout),
                              input_sha256=hashlib.sha256(materials.encode()).hexdigest())
            return result

        return self._review_state(run_id, self._once(run_id, "review", perform))

    @staticmethod
    def _review_state(run_id: str, result: Document) -> FixState:
        return _STATE.validate_python({"run_id": run_id, "status": result["status"],
                                       "review_ref": result["review_ref"], "error": result["error"]}, strict=True)
