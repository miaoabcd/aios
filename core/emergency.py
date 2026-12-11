"""A host-wide stop survives controller restarts and remains readable with MongoDB offline."""

import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from pymongo.database import Database

from core.documents import Document
from core.locks import locked


class EmergencyStop(ValueError):
    """An administrator must explicitly reopen the controller."""


def state_dir() -> Path:
    directory = Path(
        os.environ.get(
            "AIOS_STATE_DIR", Path.home() / ".local/state/multiagents/control"
        )
    )
    if not directory.is_absolute() or directory.resolve() != directory:
        raise ValueError("Expected an absolute controller state directory")
    return directory


def stopped() -> bool:
    return (state_dir() / "STOPPED").exists()


def epoch() -> int:
    try:
        return (state_dir() / "stop-epoch").stat().st_mtime_ns
    except FileNotFoundError:
        return 0


def check_restore_files(db: Database[Document] | None = None) -> None:
    if (state_dir() / "RESTORING").exists() or (
        db is not None and db.restore_control.find_one({"_id": "activation", "state": "staged"}, {"_id": 1})
    ):
        raise EmergencyStop("Verify and activate the restored project files before opening a project")


def check_running() -> None:
    check_restore_files()
    if stopped():
        raise EmergencyStop("Emergency stop is active")
    if (state_dir() / "MAINTENANCE").exists():
        raise EmergencyStop("Scheduled backup is draining writers")


def private_state_dir() -> Path:
    root = state_dir()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = root.stat()
    if st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError("Controller state must be private")
    return root


@contextmanager
def action_window() -> Generator[None, None, None]:
    with locked(private_state_dir() / "actions.lock", shared=True):
        check_running()
        yield


def mark_stopped() -> None:
    root = private_state_dir()
    (root / "STOPPED").touch(mode=0o600)
    (root / "stop-epoch").touch(mode=0o600)
    directory = os.open(root, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def stop_jobs(db: Database[Document]) -> None:
    mark_stopped()
    with locked(private_state_dir() / "actions.lock"):
        _invalidate(db)


def _invalidate(db: Database[Document]) -> None:
    _ = db.editorial_ballots.update_many({"state": {"$in": ["queued", "ready", "selected", "failed", "selection_failed"]}},
                                         {"$set": {"state": "withdrawn"}, "$unset": {"notify_at": "", "selection_notify_at": ""}})
    _ = db.editorial_ballots.update_many({"state": "submitted", "$or": [
        {"notify_at": {"$exists": True}}, {"selection_notify_at": {"$exists": True}}]},
        {"$unset": {"notify_at": "", "selection_notify_at": ""}})
    pending = ["received", "waiting_worker", "waiting_master", "waiting_budget", "waiting_policy"]
    # After admission the run owns cancellation; its original intake record is history.
    for request in db.team_requests.aggregate([
        {"$match": {"admitted": {"$in": [False, None]}, "status": {"$in": pending}}},
        {"$lookup": {
            "from": "workflow_runs", "localField": "_id", "foreignField": "_id",
            "pipeline": [{"$project": {"_id": 1}}], "as": "run",
        }},
        {"$match": {"run.0": {"$exists": False}}},
        {"$project": {"_id": 1}},
    ]):
        _ = db.team_requests.update_one(
            {"_id": request["_id"], "admitted": {"$in": [False, None]}, "status": {"$in": pending}},
            {"$set": {"status": "cancelled"}},
        )
    _ = db.workflow_runs.update_many(
        {"queue.site.status": {"$in": ["WAITING_APPROVAL", "APPROVED"]}},
        {"$set": {"queue.site.status": "INVALIDATED"}},
    )
    _ = db.workflow_runs.update_many(
        {
            "queue.state": {
                "$in": [
                    "queued",
                    "paused",
                    "waiting_worker",
                    "waiting_master",
                    "waiting_budget",
                    "waiting_policy",
                    "waiting_site",
                ]
            }
        },
        {
            "$set": {
                "queue.state": "done",
                "queue.outcome": "cancelled",
                "decision": "cancelled",
            }
        },
    )
    _ = db.workflow_runs.update_many(
        {"queue.state": "running"}, {"$set": {"decision": "cancel_requested"}}
    )
    for name in ("approvals", "platform_actions"):
        _ = db[name].update_many(
            {"status": {"$in": ["WAITING_APPROVAL", "APPROVED"]}},
            {
                "$set": {
                    "status": "INVALIDATED",
                    "active": False,
                    "closed_by": "emergency-stop",
                }
            },
        )


def resume(db: Database[Document]) -> None:
    with locked(private_state_dir() / "actions.lock"):
        check_restore_files(db)
        if not stopped():
            return
        _invalidate(db)
        if db.workflow_runs.find_one({"queue.state": "running"}, {"_id": 1}):
            raise ValueError("Reconcile running jobs before resuming")
        if db.platform_actions.find_one({"status": "EXECUTING"}, {"_id": 1}):
            raise ValueError("Reconcile executing publications before resuming")
        (state_dir() / "STOPPED").unlink(missing_ok=True)


@contextmanager
def writer_session() -> Generator[None, None, None]:
    # Deployment CLI sessions share this barrier with the service units and backup.
    if "AIOS_STATE_DIR" not in os.environ and "AIOS_CONTROL_CONFIG" not in os.environ:
        yield
        return
    with locked(private_state_dir() / "writers.lock", shared=True, wait=False):
        yield
