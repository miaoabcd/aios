"""Local emergency control and verified standalone backup / restore for a quiesced deployment."""

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import tempfile
from collections.abc import Generator
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

from pymongo import MongoClient
from pymongo.database import Database

from core.attachments import file_sha256
from core.controller_config import Config, managed_projects_root
from core.documents import Document, document, load_document, string_field
from core.emergency import (
    check_restore_files,
    mark_stopped,
    private_state_dir,
    resume,
    stop_jobs,
    stopped,
)
from core.locks import locked
from tools.backup_files import inventory
from workflows.plans import ProjectBinding

ARCHIVE = "database.mongoarchive.gz"
FILE_GROUPS = {
    "controller",
    "policy",
    "artifacts",
    "skills",
    "sessions",
    "managed_projects",
    "gui_permissions",
    "projects",
}


def manifest(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in root.iterdir():
        if path.name == "agentWorks" and path.is_dir() and not path.is_symlink():
            for project in path.iterdir():
                result.update(inventory(project, "agentWorks/" + project.name))
        else:
            result.update(inventory(path, path.name))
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
    """Identify the local standalone's storage across restarts and database names."""
    topology = db.client.admin.command("hello")
    if "setName" in topology or topology.get("msg") == "isdbgrid":
        raise ValueError("Backup and restore require a standalone MongoDB server")
    filename = os.environ.get("AIOS_MONGO_INSTANCE_ID_FILE")
    if filename:
        return str(UUID(Path(filename).read_text().strip()))
    address = db.client.address
    if address and address[0].startswith("/"):
        with socket.socket(socket.AF_UNIX) as connection:
            connection.connect(address[0])
            pid, _, _ = struct.unpack(
                "3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )
        proc = Path("/proc") / str(pid)
        try:
            options = os.fsdecode((proc / "cmdline").read_bytes()).split("\0")
            if Path(options[0]).name == "mongod" and "--dbpath" in options:
                location = (proc / "cwd") / options[options.index("--dbpath") + 1]
                marker = location / ".aios-standalone-uuid"
                if not marker.exists():
                    with tempfile.NamedTemporaryFile(dir=location) as candidate:
                        _ = candidate.write(uuid4().hex.encode())
                        candidate.flush()
                        os.fsync(candidate.fileno())
                        with suppress(FileExistsError):
                            os.link(candidate.name, marker)
                if marker.is_symlink() or not marker.is_file():
                    raise ValueError("Invalid standalone storage UUID file")
                return str(UUID(marker.read_text().strip()))
        except (PermissionError, FileNotFoundError, IndexError):
            pass
    raise ValueError(
        "Set AIOS_MONGO_INSTANCE_ID_FILE to the durable UUID of this standalone"
    )


def supported_group(name: str) -> bool:
    return (
        name in FILE_GROUPS
        or re.fullmatch(r"additional_[a-zA-Z0-9_-]{1,80}", name) is not None
    )


def verify_project_bindings(db: Database[Document], groups: dict[str, Path]) -> None:
    def covered(name: str, binding: ProjectBinding) -> None:
        for path in (binding.project, binding.artifact_root):
            if path is not None and (
                not path.is_dir()
                or not any(
                    path.resolve().is_relative_to(root) for root in groups.values()
                )
            ):
                raise ValueError(
                    f"Add the workspace or artifact directory for {name} to the backup sources: {path}"
                )

    if "controller" in groups:
        cfg = Config.model_validate_json(groups["controller"].read_bytes())
        for name, binding in cfg.projects.items():
            covered(name, binding)
    for row in db.control_projects.find({}, {"name": 1, "binding": 1}):
        covered(
            string_field(row, "name"),
            ProjectBinding.model_validate_json(json.dumps(row["binding"])),
        )


def backup_sources(
    db: Database[Document], dest: Path, files: dict[str, Path]
) -> dict[str, Path]:
    sources = dict(files)
    if not all(supported_group(name) for name in sources):
        raise ValueError("Invalid backup source group")
    for row in db.control_projects.find(
        {"directory": {"$exists": True}}, {"directory": 1}
    ):
        project = Path(string_field(row, "directory"))
        if project.parent != managed_projects_root() or not project.is_dir():
            raise ValueError("Invalid registered project backup source")
        sources["agentWorks/" + project.name] = project
    locations: dict[Path, str] = {}
    for name, source in sources.items():
        if (
            source.resolve() != source
            or not source.is_absolute()
            or dest.is_relative_to(source)
        ):
            raise ValueError(f"Invalid or overlapping backup source: {name}")
        if source in locations:
            raise ValueError(f"Backup groups {locations[source]} and {name} share the same source: {source}")
        locations[source] = name
    verify_project_bindings(db, sources)
    return sources


def preflight_backup(
    db: Database[Document], dest: Path, files: dict[str, Path]
) -> None:
    if dest.exists() or not dest.is_absolute() or dest.resolve() != dest:
        raise ValueError("Choose a new absolute backup directory")
    _ = instance(db)
    for name, source in backup_sources(db, dest, files).items():
        _ = inventory(source, name, check_only=True)


def backup(
    uri: str, dest: Path, files: dict[str, Path], *, scheduled: bool = False
) -> None:
    if dest.exists() or not dest.is_absolute() or dest.resolve() != dest:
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
            stage.mkdir(mode=0o700)
            data = stage / "data"
            data.mkdir(mode=0o700)
            sources = backup_sources(db, dest, files)
            hashes: dict[str, str] = {}
            for name, source in sources.items():
                target = data / name
                target.parent.mkdir(mode=0o700, exist_ok=True)
                hashes.update(inventory(source, name, destination=target))
            archive = data / ARCHIVE
            _database_tool(
                uri,
                "mongodump",
                ["--db", db.name, "--archive=" + str(archive), "--gzip"],
            )
            hashes[ARCHIVE] = file_sha256(archive)
            record = {
                "format": 2,
                "scheduled": scheduled,
                "database": db.name,
                "instance": instance(db),
                "sources": {name: str(path) for name, path in sources.items()},
                "sha256": hashes,
            }
            _ = (stage / "manifest.json").write_text(json.dumps(record, sort_keys=True))
            _ = stage.rename(dest)


def verify_instance(
    db: Database[Document], record: Document, legacy_source: str | None
) -> str:
    target = instance(db)
    if record.get("format") == 2:
        origin = str(UUID(string_field(record, "instance")))
        if origin == target:
            raise ValueError("Source and target share the same standalone storage")
    else:
        if not legacy_source:
            raise ValueError(
                "Legacy backup requires its live source URI for instance verification"
            )
        with MongoClient[Document](
            legacy_source, serverSelectionTimeoutMS=5000
        ) as source:
            original = source.get_default_database()
            if original.name != record["database"]:
                raise ValueError("Legacy source database name differs from the backup")
            original_process = document(
                document(original.command("hello"))["topologyVersion"]
            )
            target_process = document(document(db.command("hello"))["topologyVersion"])
            if str(original_process["processId"]) != record.get("instance"):
                raise ValueError(
                    "Live legacy source cannot be verified against the archived process ID"
                )
            if original_process["processId"] == target_process["processId"]:
                raise ValueError("Legacy source and target share the same standalone")
    if db.name == record["database"] or db.list_collection_names():
        raise ValueError("Choose a fresh database on a different standalone instance")
    return target


def quarantine_restored_work(db: Database[Document]) -> None:
    # The intake dispatcher and site reconciler run independently of normal task claims.
    _ = db.team_requests.update_many(
        {"planning.state": {"$in": ["queued", "running"]}},
        [
            {
                "$set": {
                    "planning.pre_restore_state": "$planning.state",
                    "planning.pre_restore_status": "$status",
                    "planning.state": "withdrawn",
                    "planning.closed_by": "restore",
                    "status": {
                        "$cond": [{"$eq": ["$admitted", True]}, "$status", "cancelled"]
                    },
                }
            }
        ],
    )
    _ = db.workflow_runs.update_many(
        {
            "$or": [
                {"queue.site.status": {"$in": ["APPROVED", "WAITING_APPROVAL"]}},
                {"queue.state": "waiting_site", "queue.site.status": "GRANTED"},
            ]
        },
        [
            {
                "$set": {
                    "queue.site.pre_restore_status": "$queue.site.status",
                    "queue.site.status": "INVALIDATED",
                    "queue.site.closed_by": "restore",
                }
            }
        ],
    )
    _ = db.workflow_runs.update_many(
        {"queue.state": "waiting_site"},
        [
            {
                "$set": {
                    "queue.pre_restore_state": "$queue.state",
                    "queue.pre_restore_outcome": "$queue.outcome",
                    "queue.state": "done",
                    "queue.outcome": "cancelled",
                    "decision": "cancelled",
                    "closed_by": "restore",
                }
            }
        ],
    )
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
    _ = db.bot_commands.update_many(
        {"$or": [{"status": {"$in": ["INSTALL_QUEUED", "INSTALL_APPLYING"]}},
                 {"send_after": {"$exists": True}}]},
        {"$set": {"status": "RESTORED"}, "$unset": {"send_after": ""}},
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
    # IDs are persisted before any upload. A terminal unsuccessful task with a
    # pristine admission-time placeholder has no remote write to reconcile.
    _ = db.workflow_runs.update_many(
        {"queue.state": {"$in": ["done", "needs_reconciliation", "closing"]},
         "queue.outcome": {"$ne": "completed"},
         "drive_delivery.state": {"$in": ["pending", "needs_reconciliation"]},
         "drive_delivery.ids": {"$exists": False}, "drive_delivery.files": {"$exists": False},
         "drive_delivery.attempts": {"$exists": False}},
        {"$set": {"drive_delivery.state": "not_delivered"}, "$unset": {"drive_delivery.next": ""}},
    )
    _ = db.workflow_runs.update_many(
        {"drive_delivery.state": {"$in": ["pending", "retry", "needs_authorization"]}},
        {
            "$set": {"drive_delivery.state": "needs_reconciliation"},
            "$unset": {"drive_delivery.next": ""},
        },
    )
    _ = db.scheduler.delete_many({})


def staged_paths(
    db: Database[Document],
    stage: Path,
    record: Document,
    legacy_files: dict[str, Path] | None,
) -> dict[str, Document]:
    legacy = record.get("format") is None
    groups = (
        {k: str(v) for k, v in (legacy_files or {}).items()}
        if legacy
        else {
            k: string_field(document(record["sources"]), k)
            for k in document(record["sources"])
        }
    )
    registered: dict[str, str] = {}
    for row in db.control_projects.find(
        {"directory": {"$exists": True}}, {"directory": 1}
    ):
        original = Path(string_field(row, "directory"))
        registered["agentWorks/" + original.name] = str(original)
    if legacy:
        groups.update(registered)
    actual_names = {p.name for p in stage.iterdir() if p.name != "agentWorks"}
    if (stage / "agentWorks").exists():
        actual_names.update(
            "agentWorks/" + p.name for p in (stage / "agentWorks").iterdir()
        )
    if (
        set(groups) != actual_names
        or any(not supported_group(k) and k not in registered for k in groups)
        or any(groups.get(k) != path for k, path in registered.items())
    ):
        raise ValueError(
            "Backup source mapping differs from the archived groups or registered projects"
        )
    paths: dict[str, Document] = {}
    for name, original_path in groups.items():
        if not Path(original_path).is_absolute():
            raise ValueError("Restore requires absolute registered source paths")
        info = (stage / name).lstat()
        paths[name] = {
            "path": original_path,
            "device": info.st_dev,
            "inode": info.st_ino,
        }
    return paths


@contextmanager
def staged_files(
    source: Path, dest: Path
) -> Generator[tuple[Path, bytes, Document], None, None]:
    if (
        not dest.is_absolute()
        or dest.resolve() != dest
        or dest.exists()
        or dest.is_relative_to(source)
    ):
        raise ValueError("Choose a new absolute files directory outside the backup")
    raw_manifest = (source / "manifest.json").read_bytes()
    record = load_document(raw_manifest)
    expected = document(record["sha256"])
    legacy = record.get("format") is None
    if not legacy and record.get("format") != 2:
        raise ValueError("Unsupported backup format")
    data = source / "data"
    if (
        data.resolve() != data
        or (data / ARCHIVE).is_symlink()
        or not (data / ARCHIVE).is_file()
    ):
        raise ValueError("Invalid backup directory or archive")

    def verify_tree(path: Path, hashes: Document) -> None:
        actual = manifest(path)
        if legacy:
            actual = {k: v for k, v in actual.items() if v != "directory"}
        if actual != hashes:
            raise ValueError("Backup verification failed")

    verify_tree(data, expected)
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        stage = Path(temp) / "files"
        stage.mkdir(mode=0o700)
        for entry in data.iterdir():
            if entry.name == ARCHIVE:
                continue
            if (
                entry.name != "agentWorks" and not supported_group(entry.name)
            ) or entry.is_symlink():
                raise ValueError(f"Unexpected backup root: {entry.name}")
            if entry.is_dir():
                _ = shutil.copytree(entry, stage / entry.name, symlinks=True)
            else:
                _ = shutil.copy2(entry, stage / entry.name)
        verify_tree(
            stage,
            {name: value for name, value in expected.items() if name != ARCHIVE},
        )
        yield stage, raw_manifest, record


def restore(
    uri: str,
    source: Path,
    dest: Path,
    *,
    legacy_source: str | None = None,
    legacy_files: dict[str, Path] | None = None,
) -> None:
    source = source.absolute()
    if not stopped():
        raise ValueError("Restore requires stopped state")
    with (
        staged_files(source, dest) as (stage, raw_manifest, record),
        locked(private_state_dir() / "writers.lock", wait=False),
        MongoClient[Document](uri, serverSelectionTimeoutMS=5000) as client,
    ):
        if record.get("format") is None and legacy_files is None:
            raise ValueError("Legacy backup requires its original named source mapping")
        db = client.get_default_database()
        old = string_field(record, "database")
        target_instance = verify_instance(db, record, legacy_source)
        incomplete = private_state_dir() / "RESTORING"
        _ = incomplete.write_bytes(b"")
        receipt = uuid4().hex
        _ = db.restore_control.insert_one(
            {"_id": "activation", "state": "staged", "receipt": receipt}
        )
        _database_tool(
            uri,
            "mongorestore",
            [
                "--archive=" + str(source / "data" / ARCHIVE),
                "--gzip",
                "--stopOnError",
                "--nsInclude=" + old + ".*",
                "--nsExclude=" + old + ".restore_control",
                "--nsFrom=" + old + ".*",
                "--nsTo=" + db.name + ".*",
            ],
        )
        quarantine_restored_work(db)
        paths = staged_paths(db, stage, record, legacy_files)
        _ = stage.rename(dest)
        ticket: Document = {
            "receipt": receipt,
            "database": db.name,
            "instance": target_instance,
            "manifest": str(source / "manifest.json"),
            "manifest_sha256": hashlib.sha256(raw_manifest).hexdigest(),
            "paths": paths,
        }
        pending = incomplete.with_suffix(".new")
        _ = pending.write_text(json.dumps(ticket))
        _ = pending.replace(incomplete)


def activate_restore(db: Database[Document]) -> None:
    """Attest the runtime's actual mounts before allowing project access or resume."""
    if not stopped():
        raise ValueError("Restore activation requires stopped state")
    with locked(private_state_dir() / "writers.lock", wait=False):
        marker = private_state_dir() / "RESTORING"
        ticket = load_document(marker.read_bytes())
        if ticket["database"] != db.name or ticket["instance"] != instance(db):
            raise ValueError("Restore activation belongs to another database")
        raw = Path(string_field(ticket, "manifest")).read_bytes()
        if hashlib.sha256(raw).hexdigest() != ticket["manifest_sha256"]:
            raise ValueError("Restore manifest changed")
        record = load_document(raw)
        expected = {k: v for k, v in document(record["sha256"]).items() if k != ARCHIVE}
        hashes: dict[str, str] = {}
        groups: dict[str, Path] = {}
        staged = document(ticket["paths"])
        # Old snapshots could contain several copies of one original location.
        # Mount any one of those staged objects and verify it against every archived group.
        identities: dict[Path, set[tuple[object, object]]] = {}
        for item in staged.values():
            proof = document(item)
            path = Path(string_field(proof, "path"))
            identities.setdefault(path, set()).add((proof["device"], proof["inode"]))
        for name, item in staged.items():
            proof = document(item)
            path = Path(string_field(proof, "path"))
            if path.resolve() != path or not path.exists():
                raise ValueError(
                    f"Place the staged copy at its recorded absolute path: {path}"
                )
            info = path.lstat()
            if (info.st_dev, info.st_ino) not in identities[path]:
                raise ValueError(
                    f"Original binding does not identify the staged copy: {path}"
                )
            groups[name] = path
            hashes.update(inventory(path, name))
        if record.get("format") is None:
            hashes = {k: v for k, v in hashes.items() if v != "directory"}
        if hashes != expected:
            raise ValueError("Activated files differ from the backup")
        for variable, group in (
            ("AIOS_CONTROL_CONFIG", "controller"),
            ("AIOS_TEAM_POLICY", "policy"),
        ):
            if (variable in os.environ or group in groups) and (
                variable not in os.environ
                or Path(os.environ[variable]) != groups.get(group)
            ):
                raise ValueError(f"{variable} must use its restored {group} file")
        verify_project_bindings(db, groups)
        if not db.restore_control.update_one(
            {"_id": "activation", "receipt": string_field(ticket, "receipt")},
            {"$set": {"state": "verified"}},
        ).matched_count:
            raise ValueError(
                "The restored database no longer matches its file activation receipt"
            )
        marker.unlink()


def reconcile_drive(db: Database[Document], run_id: str, decision: str) -> None:
    check_restore_files(db)
    if decision not in {"retry", "skip"}:
        raise ValueError("Select retry or skip")
    fields: Document = {
        "drive_delivery.state": "pending"
        if decision == "retry"
        else "skipped_after_restore"
    }
    if decision == "retry":
        fields["drive_delivery.next"] = 0
    scope: Document = {"_id": run_id, "drive_delivery.state": "needs_reconciliation"}
    if decision == "retry":
        scope.update({"kind": "team", "queue.state": "done", "queue.outcome": "completed"})
    if not db.workflow_runs.update_one(scope, {"$set": fields}).matched_count:
        if decision == "retry" and db.workflow_runs.find_one(
            {"_id": run_id, "drive_delivery.state": "needs_reconciliation"}, {"_id": 1}
        ):
            raise ValueError("Only a completed team task can retry Drive delivery; inspect the evidence or skip")
        raise ValueError("The run has no restored delivery awaiting reconciliation")


def verified_snapshot(path: Path) -> bool:
    receipt = path / "verified.sha256"
    try:
        return (
            not receipt.is_symlink()
            and receipt.is_file()
            and receipt.read_bytes() == file_sha256(path / "manifest.json").encode()
        )
    except OSError:
        return False


def prune_scheduled(latest: Path, keep: int) -> int:
    """Only retire versioned, successful scheduled snapshots for the same database."""
    if keep < 1:
        raise ValueError("AIOS_BACKUP_KEEP must be at least one")
    record = load_document((latest / "manifest.json").read_bytes())
    if (
        record.get("format") != 2
        or record.get("scheduled") is not True
        or not verified_snapshot(latest)
    ):
        raise ValueError("Latest scheduled snapshot has no verification receipt")
    matches: list[Path] = []
    for path in latest.parent.iterdir():
        if (
            not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", path.name)
            or path.is_symlink()
            or not path.is_dir()
            or path >= latest
        ):
            continue
        file = path / "manifest.json"
        if not file.is_file() or file.is_symlink():
            continue
        try:
            candidate = load_document(file.read_bytes())
        except (OSError, ValueError):
            continue
        if (
            candidate.get("format") == 2
            and candidate.get("scheduled") is True
            and verified_snapshot(path)
            and all(candidate.get(k) == record[k] for k in ("database", "instance"))
        ):
            matches.append(path)
    retired = sorted(matches, reverse=True)[keep - 1 :]
    for path in retired:
        shutil.rmtree(path)
    return len(retired)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    for name in (
        "stop",
        "resume",
        "health",
        "activate-restore",
        "list-restored-deliveries",
    ):
        _ = subs.add_parser(name)
    b = subs.add_parser("backup")
    _ = b.add_argument("destination", type=Path)
    _ = b.add_argument(
        "--files", required=True, type=Path, help="JSON map of named absolute paths"
    )
    extract = subs.add_parser(
        "extract-files", help="Extract and verify the file tree offline"
    )
    _ = extract.add_argument("backup", type=Path)
    _ = extract.add_argument("destination", type=Path)
    r = subs.add_parser("restore")
    _ = r.add_argument("backup", type=Path)
    _ = r.add_argument("destination", type=Path)
    _ = r.add_argument(
        "--legacy-source-uri-env",
        help="Name of the environment variable with the live original database URI",
    )
    _ = r.add_argument(
        "--legacy-files",
        type=Path,
        help="Original named source paths for a legacy backup",
    )
    delivery = subs.add_parser("reconcile-drive")
    _ = delivery.add_argument("run_id")
    _ = delivery.add_argument("decision", choices=["retry", "skip"])
    args = parser.parse_args()
    cmd = cast(str, args.command)
    if cmd == "extract-files":
        source = cast(Path, args.backup).absolute()
        dest = cast(Path, args.destination)
        with staged_files(source, dest) as (stage, _, _):
            _ = stage.rename(dest)
        return
    if cmd == "stop":
        mark_stopped()
    uri = os.environ["AIOS_MONGO_URI"]
    with (
        locked(private_state_dir() / "writers.lock", shared=True)
        if cmd in ("stop", "resume", "reconcile-drive") else nullcontext(),
        MongoClient[Document](uri, w=1, journal=True, serverSelectionTimeoutMS=5000) as client,
    ):
        db = client.get_default_database()
        if cmd == "stop":
            stop_jobs(db)
        elif cmd == "resume":
            resume(db)
        elif cmd == "activate-restore":
            activate_restore(db)
        elif cmd == "list-restored-deliveries":
            for row in db.workflow_runs.find(
                {"drive_delivery.state": "needs_reconciliation"},
                {"_id": 1, "project_id": 1, "drive_delivery": 1},
            ):
                print(json.dumps(row, default=str))
        elif cmd == "reconcile-drive":
            reconcile_drive(db, cast(str, args.run_id), cast(str, args.decision))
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
            legacy = cast(Path | None, args.legacy_files)
            source_variable = cast(str | None, args.legacy_source_uri_env)
            mapping = load_document(legacy.read_bytes()) if legacy else {}
            restore(
                uri,
                cast(Path, args.backup),
                cast(Path, args.destination),
                legacy_source=os.environ[source_variable] if source_variable else None,
                legacy_files={k: Path(string_field(mapping, k)) for k in mapping}
                if legacy
                else None,
            )


if __name__ == "__main__":
    main()
