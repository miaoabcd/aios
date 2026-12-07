"""Local emergency control and verified standalone backup / restore for a quiesced deployment."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import cast

from pymongo import MongoClient
from pymongo.database import Database

from core.controller_config import managed_projects_root
from core.documents import Document, document, load_document, string_field
from core.emergency import mark_stopped, private_state_dir, resume, stop_jobs, stopped
from core.locks import locked


def _hash(file: Path) -> str:
    h = hashlib.sha256()
    with file.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def manifest(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for p in root.rglob("*"):
        if p.is_symlink() or not (p.is_dir() or p.is_file()):
            raise ValueError("Backup contains an unsupported file")
        if p.is_file():
            result[str(p.relative_to(root))] = _hash(p)
    return result


def _database_tool(uri: str, program: str, args: list[str]) -> None:
    with tempfile.TemporaryDirectory() as temp:
        cfg = Path(temp) / "auth.yaml"
        cfg.touch(mode=0o600)
        _ = cfg.write_text(json.dumps({"uri": uri}))
        result = subprocess.run(
            [program, "--config", str(cfg), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if result.returncode:
            raise ValueError(
                program + " failed; verify the database and scoped credentials"
            )


def instance(db: Database[Document]) -> str:
    return str(document(document(db.command("hello"))["topologyVersion"])["processId"])


def backup(uri: str, dest: Path, files: dict[str, Path]) -> None:
    if dest.exists() or not dest.is_absolute():
        raise ValueError("Choose a new absolute backup directory")
    if not stopped() and not (private_state_dir() / "MAINTENANCE").is_file():
        raise ValueError("Quiesce the deployment before backup")
    with (
        locked(private_state_dir() / "writers.lock", wait=False),
        MongoClient[Document](uri, serverSelectionTimeoutMS=5000) as client,
    ):
        db = client.get_default_database()
        if db.workflow_runs.find_one({"queue.state": "running"}, {"_id": 1}):
            raise ValueError("Wait for running controllers to stop")
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".backup-", dir=dest.parent) as temp:
            stage = Path(temp) / "backup"
            data = stage / "data"
            data.mkdir(mode=0o700, parents=True)
            for name, source in files.items():
                if (
                    name
                    not in {
                        "controller",
                        "policy",
                        "artifacts",
                        "skills",
                        "sessions",
                        "managed_projects",
                        "gui_permissions",
                        "projects",
                    }
                    or not source.is_absolute()
                    or source.resolve() != source
                ):
                    raise ValueError("Invalid backup source")
                if dest.is_relative_to(source):
                    raise ValueError("Backup destination overlaps its source")
                if source.is_dir():
                    _ = shutil.copytree(source, data / name, symlinks=True)
                else:
                    _ = shutil.copy2(source, data / name)
            for row in db.control_projects.find(
                {"directory": {"$exists": True}}, {"directory": 1}
            ):
                project = Path(string_field(row, "directory"))
                if (
                    project.parent != managed_projects_root()
                    or project.resolve() != project
                    or not project.is_dir()
                    or dest.is_relative_to(project)
                ):
                    raise ValueError("Invalid registered project backup source")
                _ = shutil.copytree(
                    project, data / "agentWorks" / project.name, symlinks=True
                )
            archive = data / "database.mongoarchive.gz"
            _database_tool(
                uri,
                "mongodump",
                ["--db", db.name, "--archive=" + str(archive), "--gzip"],
            )
            record = {
                "database": db.name,
                "instance": instance(db),
                "sha256": manifest(data),
            }
            _ = (stage / "manifest.json").write_text(json.dumps(record, sort_keys=True))
            _ = stage.rename(dest)


def restore(uri: str, source: Path, dest: Path) -> None:
    if not stopped() or not dest.is_absolute() or dest.exists():
        raise ValueError("Restore requires stopped state and a new files directory")
    record = load_document((source / "manifest.json").read_bytes())
    data = source / "data"
    if manifest(data) != record.get("sha256"):
        raise ValueError("Backup verification failed")
    with (
        locked(private_state_dir() / "writers.lock", wait=False),
        MongoClient[Document](uri, serverSelectionTimeoutMS=5000) as client,
    ):
        db = client.get_default_database()
        old = string_field(record, "database")
        if (
            db.name == old
            or instance(db) == record["instance"]
            or db.list_collection_names()
        ):
            raise ValueError(
                "Choose a fresh database on a different standalone instance"
            )
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
            stage = Path(temp) / "files"
            _ = shutil.copytree(
                data, stage, ignore=shutil.ignore_patterns("database.mongoarchive.gz")
            )
            incomplete = private_state_dir() / "RESTORING"
            incomplete.touch(mode=0o600)
            _database_tool(
                uri,
                "mongorestore",
                [
                    "--archive=" + str(data / "database.mongoarchive.gz"),
                    "--gzip",
                    "--stopOnError",
                    "--nsInclude=" + old + ".*",
                    "--nsFrom=" + old + ".*",
                    "--nsTo=" + db.name + ".*",
                ],
            )
            # Quarantine copied work and capabilities before exposing the restored files.
            _ = db.workflow_runs.update_many(
                {"queue.state": {"$in": ["running", "queued", "paused"]}},
                {"$set": {"queue.state": "needs_reconciliation"}},
            )
            _ = db.platform_actions.update_many(
                {"status": "EXECUTING"}, {"$set": {"status": "UNKNOWN"}}
            )
            for name in ("approvals", "platform_actions"):
                _ = db[name].update_many(
                    {"status": {"$in": ["WAITING_APPROVAL", "APPROVED"]}},
                    {
                        "$set": {
                            "status": "INVALIDATED",
                            "active": False,
                            "closed_by": "restore",
                        }
                    },
                )
            _ = db.accounts.update_many(
                {"status": "ACTIVE"}, {"$set": {"status": "WAITING_AUTH"}}
            )
            _ = db.account_sessions.update_many(
                {"status": "ACTIVE"}, {"$set": {"status": "WAITING_AUTH"}}
            )
            _ = db.bot_deliveries.update_many(
                {"status": "SENDING"}, {"$set": {"status": "UNKNOWN"}}
            )
            _ = db.bot_jobs.update_many(
                {"done": {"$ne": True}},
                {"$set": {"done": True, "delivery_status": "RECONCILE_AFTER_RESTORE"}},
            )
            _ = db.account_leases.update_many(
                {},
                {
                    "$unset": {"owner": "", "pid": "", "expires_at": ""},
                    "$inc": {"fence": 1},
                },
            )
            _ = db.oauth_requests.update_many(
                {"status": "WAITING"}, {"$set": {"status": "INVALIDATED"}}
            )
            _ = db.scheduler.delete_many({})
            _ = stage.rename(dest)
            incomplete.unlink()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    for name in ("stop", "resume", "health"):
        _ = subs.add_parser(name)
    b = subs.add_parser("backup")
    _ = b.add_argument("destination", type=Path)
    _ = b.add_argument(
        "--files", required=True, type=Path, help="JSON map of named absolute paths"
    )
    r = subs.add_parser("restore")
    _ = r.add_argument("backup", type=Path)
    _ = r.add_argument("destination", type=Path)
    args = parser.parse_args()
    cmd = cast(str, args.command)
    if cmd == "stop":
        mark_stopped()
    uri = os.environ["AIOS_MONGO_URI"]
    with MongoClient[Document](
        uri, w=1, journal=True, serverSelectionTimeoutMS=5000
    ) as client:
        db = client.get_default_database()
        if cmd == "stop":
            stop_jobs(db)
        elif cmd == "resume":
            resume(db)
        elif cmd == "health":
            _ = db.command("ping")
            print(json.dumps({"stopped": stopped(), "database": db.name}))
        elif cmd == "backup":
            entries = load_document(cast(Path, args.files).read_bytes())
            backup(
                uri,
                cast(Path, args.destination),
                {k: Path(string_field(entries, k)) for k in entries},
            )
        else:
            restore(uri, cast(Path, args.backup), cast(Path, args.destination))


if __name__ == "__main__":
    main()
