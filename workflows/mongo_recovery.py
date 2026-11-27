"""Recover a verified local fix with a MongoDB execution ledger and LangGraph checkpoints."""

import hashlib
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import cast

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.mongodb import MongoDBSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from pydantic import TypeAdapter, ValidationError
from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError
from typing_extensions import NotRequired, Required, TypedDict

from core.documents import Document, document

from .artifacts import RecoveryError, verified_review_input
from .pipeline import LocalWorker, request_review, run_local_fix, select_worker
from .plans import run_document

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


_TASK = TypeAdapter(_Task)
_STATE = TypeAdapter(FixState)


def _validate_run_id(value: object) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("A nonempty run_id is required")


def _after_prepare(state: FixState) -> str:
    return "review" if state.get("status") == "ready_for_review" else END


class MongoFixWorkflow:
    def __init__(self, db: Database[Document], log_root: Path, *, workers: Mapping[str, LocalWorker],
                 worker_path: str, timeout: float = 1800):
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
        if self.runs.find_one({"_id": run_id}, {"_id": 1}) is None:
            raise ValueError(f"Unknown run {run_id!r}")
        config: RunnableConfig = {"configurable": {"thread_id": run_id}}
        snapshot = self.graph.get_state(config)
        values = cast(object, snapshot.values)
        if not values or snapshot.next:
            initial: FixState | None = None if values else {"run_id": run_id}
            values = self.graph.invoke(initial, config, durability="sync")
        try:
            state = _STATE.validate_python(values, strict=True)
        except ValidationError as exc:
            raise RecoveryError(f"{run_id}: incomplete graph state") from exc
        if state.get("run_id") != run_id or not state.get("status"):
            raise RecoveryError(f"{run_id}: incomplete graph state")
        return state

    def _once(self, run_id: str, stage: str, execute: Callable[[], Document]) -> Document:
        operation = f"{run_id}/{stage}"
        try:
            _ = self.executions.insert_one({"_id": operation, "run_id": run_id, "stage": stage,
                                        "state": "started"})
        except DuplicateKeyError:
            previous = self.executions.find_one({"_id": operation, "state": "finished"})
            if previous is None:
                raise RecoveryError(f"{operation}: execution already claimed; reconcile before retrying") from None
            return document(previous["result"])
        # A controller crash leaves this claim in place, even if the CLI outlives it.
        result = execute()
        update = self.executions.update_one({"_id": operation, "state": "started"},
                                            {"$set": {"state": "finished", "result": result}})
        if update.matched_count != 1:
            raise RecoveryError(f"{operation}: lost execution claim")
        return result

    def _prepare(self, state: FixState) -> FixState:
        run_id = state["run_id"]
        saved = self._once(run_id, "prepare", lambda: self._implement_and_verify(run_id))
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
        result = run_local_fix(
            task["task"], Path(task["project"]), self.log_root,
            source_files=[Path(name) for name in task["sources"]], test_file=Path(task["test"]),
            engineer=task["engineer"], reviewer=task["reviewer"], workers=self.workers,
            worker_path=self.worker_path, timeout=self.timeout, defer_review=True,
        )
        saved: Document = {"status": result.status, "run_dir": result.run_dir.name, "error": result.error}
        if result.status == "ready_for_review":
            if result.patch_path is None or result.after is None:
                raise RecoveryError(f"{run_id}: incomplete verification result")
            paths = (result.patch_path, result.run_dir / "review-input.json", result.run_dir / "workers.json",
                     result.before.stdout_path, result.before.stderr_path, result.after.stdout_path,
                     result.after.stderr_path)
            saved["artifacts"] = {str(p.relative_to(result.run_dir)): hashlib.sha256(p.read_bytes()).hexdigest()
                                  for p in paths}
        return saved

    def _review(self, state: FixState) -> FixState:
        run_id = state["run_id"]
        finished = self.executions.find_one({"_id": f"{run_id}/review", "state": "finished"})
        if finished:
            return self._review_state(run_id, document(finished["result"]))
        record = self.executions.find_one({"_id": f"{run_id}/prepare", "state": "finished"})
        if record is None or document(record["result"]).get("status") != "ready_for_review":
            raise RecoveryError(f"{run_id}: missing verified execution record")
        saved = document(record["result"])
        run_dir, materials, evidence = verified_review_input(self.log_root, saved)
        assignment = evidence["workers"]["reviewer"]
        reader = select_worker("reviewer", assignment["id"], self.workers, self.worker_path)
        if reader.engine != assignment["engine"]:
            raise RecoveryError(f"{run_id}: registered reviewer engine has changed")

        def perform() -> Document:
            reply = request_review(reader, materials, run_dir, self.worker_path, self.timeout)
            stdout = reply.output.stdout_path
            result: Document = {"status": "review_failed", "review_ref": str(stdout.relative_to(run_dir)), "error": reply.error}
            if reply.status == "review_received" and reply.text is not None:
                opinion = reply.text.encode("utf-8")
                with stdout.with_name("review.txt").open("xb") as stream:
                    _ = stream.write(opinion)
                result.update(status="review_received", text_sha256=hashlib.sha256(opinion).hexdigest(),
                              stdout_sha256=hashlib.sha256(stdout.read_bytes()).hexdigest(),
                              input_sha256=hashlib.sha256(materials.encode()).hexdigest())
            return result

        return self._review_state(run_id, self._once(run_id, "review", perform))

    @staticmethod
    def _review_state(run_id: str, result: Document) -> FixState:
        return _STATE.validate_python({"run_id": run_id, "status": result["status"],
                                       "review_ref": result["review_ref"], "error": result["error"]}, strict=True)
