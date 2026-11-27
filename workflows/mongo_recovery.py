"""Recover a verified local fix with a MongoDB execution ledger and LangGraph checkpoints."""

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import cast

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.mongodb import MongoDBSaver
from langgraph.graph import END, START, StateGraph
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError
from typing_extensions import Required, TypedDict

from .pipeline import LocalWorker, _read_file, _request_review, _select_worker, run_local_fix
from .plans import run_document


class RecoveryError(RuntimeError):
    """The controller lacks sufficient evidence to continue this execution."""


class FixState(TypedDict, total=False):
    run_id: Required[str]
    status: str
    run_dir: str
    review_ref: str | None
    error: str | None


class MongoFixWorkflow:
    def __init__(self, db: Database, log_root: Path, *, workers: Mapping[str, LocalWorker],
                 worker_path: str, timeout: float = 1800):
        self.runs = db["workflow_runs"]
        self.executions = db["executions"]
        self.log_root = log_root.resolve()
        self.workers = dict(workers)
        self.worker_path = worker_path
        self.timeout = timeout
        graph = StateGraph(FixState)
        graph.add_node("prepare", self._prepare)
        graph.add_node("review", self._review)
        graph.add_edge(START, "prepare")
        graph.add_conditional_edges("prepare", lambda s: "review" if s["status"] == "ready_for_review" else END,
                                    ["review", END])
        graph.add_edge("review", END)
        self.graph = graph.compile(checkpointer=MongoDBSaver(db.client, db_name=db.name))

    def start(self, run_id: str, prompt: str, project: Path, *, source_files: Sequence[Path],
              test_file: Path, engineer: str = "codex", reviewer: str = "claude") -> FixState:
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("A nonempty run_id is required")
        _select_worker("engineer", engineer, self.workers, self.worker_path)
        _select_worker("reviewer", reviewer, self.workers, self.worker_path)
        try:
            self.runs.insert_one(run_document(run_id, prompt, project.resolve(), source_files,
                                              test_file, engineer, reviewer))
        except DuplicateKeyError as exc:
            raise ValueError(f"Run {run_id!r} already exists; use resume") from exc
        return self.resume(run_id)

    def resume(self, run_id: str) -> FixState:
        if not isinstance(run_id, str) or self.runs.find_one({"_id": run_id}, {"_id": 1}) is None:
            raise ValueError(f"Unknown run {run_id!r}")
        config: RunnableConfig = {"configurable": {"thread_id": run_id}}
        snapshot = self.graph.get_state(config)
        values = snapshot.values
        if not values or snapshot.next:
            initial: FixState | None = None if values else {"run_id": run_id}
            values = self.graph.invoke(initial, config, durability="sync")
        if values.get("run_id") != run_id or not values.get("status"):
            raise RecoveryError(f"{run_id}: incomplete graph state")
        return cast(FixState, values)

    def _once(self, run_id: str, stage: str, execute: Callable[[], dict]) -> dict:
        operation = f"{run_id}/{stage}"
        try:
            self.executions.insert_one({"_id": operation, "run_id": run_id, "stage": stage,
                                        "state": "started"})
        except DuplicateKeyError:
            previous = self.executions.find_one({"_id": operation, "state": "finished"})
            if previous is None:
                raise RecoveryError(f"{operation}: execution already claimed; reconcile before retrying") from None
            return previous["result"]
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
        return {"run_id": run_id, "status": saved["status"], "run_dir": saved["run_dir"], "error": saved["error"]}

    def _implement_and_verify(self, run_id: str) -> dict:
        task = self.runs.find_one({"_id": run_id})
        if task is None:
            raise RecoveryError(f"{run_id}: missing task")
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
        saved = {"status": result.status, "run_dir": result.run_dir.name, "error": result.error}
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
            return self._review_state(run_id, finished["result"])
        record = self.executions.find_one({"_id": f"{run_id}/prepare", "state": "finished"})
        if record is None or record["result"]["status"] != "ready_for_review":
            raise RecoveryError(f"{run_id}: missing verified execution record")
        saved = record["result"]
        run_dir = self.log_root / saved["run_dir"]
        if run_dir.parent != self.log_root or run_dir.is_symlink():
            raise RecoveryError(f"{run_id}: invalid artifact directory")
        materials = None
        for name, expected in saved["artifacts"].items():
            path = Path(name)
            if path.is_absolute() or ".." in path.parts:
                raise RecoveryError(f"{run_id}: invalid artifact path")
            try:
                data = _read_file(run_dir, path)
            except (OSError, ValueError, RuntimeError) as exc:
                raise RecoveryError(f"{run_id}: unreadable artifact {name}") from exc
            if hashlib.sha256(data).hexdigest() != expected:
                raise RecoveryError(f"{run_id}: changed artifact {name}")
            if name == "review-input.json":
                materials = data.decode("utf-8")
        if materials is None:
            raise RecoveryError(f"{run_id}: missing review input")
        evidence = json.loads(materials)
        if saved["artifacts"].get("fix.patch") != evidence["patch_sha256"]:
            raise RecoveryError(f"{run_id}: saved fix.patch does not match review input patch_sha256")
        assignment = evidence["workers"]["reviewer"]
        reader = _select_worker("reviewer", assignment["id"], self.workers, self.worker_path)
        if reader.engine != assignment["engine"]:
            raise RecoveryError(f"{run_id}: registered reviewer engine has changed")

        def perform() -> dict:
            reply = _request_review(reader, materials, run_dir, self.worker_path, self.timeout)
            return {"status": "review_received" if reply.status == "review_received" else "review_failed",
                    "review_ref": str(reply.output.stdout_path.relative_to(run_dir)), "error": reply.error}

        return self._review_state(run_id, self._once(run_id, "review", perform))

    @staticmethod
    def _review_state(run_id: str, result: dict) -> FixState:
        return {"run_id": run_id, "status": result["status"], "review_ref": result["review_ref"],
                "error": result["error"]}
