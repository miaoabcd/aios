"""Run the deployment's user services or render their systemd units for this checkout."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import cast

from pymongo import MongoClient
from pymongo.database import Database
from pymongo.errors import PyMongoError

from core.attachments import file_sha256
from core.control import Access, finish_withdrawal, private_file
from core.controller_config import Config
from core.documents import Document, is_string_list, load_document
from core.editorial_choices import work_next as weekly_editorial_work
from core.emergency import private_state_dir, stopped
from core.locks import ResourceBusy, locked
from core.production_health import heartbeat, production_health, record_probes
from core.project_schedules import fire_due_batches
from core.team_policy import Management
from tools.backup_alerts import backup_attempt
from tools.backup_files import NO_EXCLUSIONS, backup_plan
from tools.dispatch import (
    authorized_config,
    dispatch_indexes,
    health_projects,
    identities,
    plan_next,
    scopes,
)
from tools.local_tasks import Arguments, execute
from tools.operations import backup, preflight_backup, prune_scheduled, verify_tree

ROOT = Path(__file__).resolve().parents[1]
SERVICES = (
    "api",
    "orchestrator",
    "worker",
    "desktop",
    "novnc",
    "telegram",
    "health",
    "backup",
)


def render(dest: Path, env: Path, *, local_mongo: bool = False) -> None:
    if not dest.is_absolute() or not env.is_absolute():
        raise ValueError("Use absolute paths for the units and environment")
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    dependency = (
        "Requires=aios-mongo.service\nAfter=aios-mongo.service\n" if local_mongo else ""
    )
    if local_mongo:
        _ = (dest / "aios-mongo.service").write_text(f"""[Unit]
Description=Personal AI OS private standalone database
PartOf=aios.target

[Service]
Type=simple
WorkingDirectory={ROOT}
EnvironmentFile={env}
ExecStart="{ROOT}/.venv/bin/python" -B -m tools.local_deployment database
Restart=on-failure
UMask=0077
NoNewPrivileges=yes
TimeoutStopSec=60
""")
    for name in SERVICES:
        oneshot = name in ("health", "backup")
        text = f"""[Unit]
Description=Personal AI OS {name}
PartOf=aios.target
After=network.target
{dependency}
[Service]
Type={"oneshot" if oneshot else "simple"}
WorkingDirectory={ROOT}
EnvironmentFile={env}
ExecStart="{ROOT}/.venv/bin/python" -B -m tools.services run {name}
Restart={"no" if oneshot else "on-failure"}
RestartSec=5
KillMode=control-group
UMask=0077
NoNewPrivileges=yes
MemoryMax=8G
CPUQuota=400%
TasksMax={1024 if name == "worker" else 512}

[Install]
WantedBy=aios.target
"""
        _ = (dest / f"aios-{name}.service").write_text(text)
    for name, interval in (("health", "*:0/15"), ("backup", "daily")):
        _ = (dest / f"aios-{name}.timer").write_text(f"""[Unit]
Description=Personal AI OS {name} schedule
PartOf=aios.target

[Timer]
OnCalendar={interval}
Persistent=true

[Install]
WantedBy=timers.target
""")
    _ = (dest / "aios.target").write_text(
        "[Unit]\nDescription=Personal AI OS\nWants=aios-api.service aios-orchestrator.service aios-worker.service aios-health.timer aios-backup.timer\n\n[Install]\nWantedBy=default.target\n"
    )


def _work(dbname: MongoClient[Document], name: str) -> None:
    db = dbname.get_default_database()
    cfg = Config.model_validate_json(
        Path(os.environ["AIOS_CONTROL_CONFIG"]).read_bytes()
    )
    policy_path = Path(os.environ["AIOS_TEAM_POLICY"])
    cfg = cfg.model_copy(update={"team_policy": policy_path})
    policy = Management.model_validate_json(policy_path.read_bytes())
    access = Access.model_validate_json(
        private_file(Path(os.environ["AIOS_ACCESS_FILE"]))
    )
    from workflows.scheduling import Scheduler

    scheduler = Scheduler(
        db,
        capacity=cfg.capacity,
        ttl=cfg.lease_seconds,
        resource_root=cfg.resource_root,
    )
    dispatch_indexes(db)
    if name == "orchestrator":
        scan: Iterator[bool] = iter(())
        pulse = 0.0
        while True:
            if time.monotonic() >= pulse:
                heartbeat(db, name)
                pulse = time.monotonic() + 30
            scheduler.recover()
            if not stopped() and not (private_state_dir() / "MAINTENANCE").exists():
                finish_withdrawal(db, access)
                if next(scan, None) is None:
                    scan = fire_due_batches(db, cfg, policy, access)
                    _ = next(scan)
            else:
                scan = iter(())
            time.sleep(1)

    finishing = threading.Event()
    actors = identities(access)

    from workflows.drive_delivery import deliver_next

    def consume(*, delivery: bool = False, planning: bool = False, research: bool = False) -> None:
        while not finishing.is_set():
            found = False
            if not stopped() and not (private_state_dir() / "MAINTENANCE").exists():
                if research:
                    found = weekly_editorial_work(db, cfg, policy, access, research=True, dedicated=True)
                elif planning:
                    found = plan_next(db, cfg, policy, access)
                    found = weekly_editorial_work(db, cfg, policy, access) or found
                else:
                    for principal, project in scopes(db, delivery=delivery):
                        project_cfg = authorized_config(db, cfg, policy, actors.get(principal, []), project)
                        if project_cfg is None:
                            continue
                        if delivery:
                            found = deliver_next(db, project_cfg, project) or found
                        else:
                            result = execute(
                                db, project_cfg,
                                Arguments(action="work", project=project, once=True),
                                recover=False,
                            )
                            found = result.get("status") != "idle" or found
                    if not delivery and not found:
                        found = weekly_editorial_work(db, cfg, policy, access, research=True)
            _ = finishing.wait(0.2 if found else 1)

    with ThreadPoolExecutor(max_workers=cfg.capacity + 3) as pool:
        jobs = [pool.submit(consume) for _ in range(cfg.capacity)]
        jobs.append(pool.submit(consume, delivery=True))
        jobs.append(pool.submit(consume, planning=True))
        jobs.append(pool.submit(consume, research=True))
        try:
            while True:
                heartbeat(db, name)
                for job in wait(jobs, timeout=30, return_when=FIRST_EXCEPTION).done:
                    job.result()
        finally:
            finishing.set()


def check_backup_sources(db: Database[Document]) -> None:
    """Check new environments on the existing health timer without entering maintenance."""
    if "AIOS_BACKUP_FILES" not in os.environ:
        return
    try:
        with backup_attempt("preflight"):
            files, exclude = backup_plan(Path(os.environ["AIOS_BACKUP_FILES"]))
            dest = Path(os.environ["AIOS_BACKUP_ROOT"]) / ".preflight-only"
            preflight_backup(db, dest, files, exclude=exclude)
    except (ValueError, OSError, TypeError, KeyError, RuntimeError, PyMongoError) as exc:
        print(json.dumps({"backup_preflight": "failed", "error": str(exc)}), file=sys.stderr)
    else:
        print(json.dumps({"backup_preflight": "ready"}))


def run(name: str) -> None:
    if name == "api":
        import uvicorn

        uvicorn.run(
            "api.main:factory",
            factory=True,
            host="127.0.0.1",
            port=int(os.environ.get("AIOS_API_PORT", "8080")),
            access_log=False,
            fd=int(os.environ["AIOS_API_FD"]) if "AIOS_API_FD" in os.environ else None,
        )
    elif name == "telegram":
        from tools.telegram_bot import main as poll

        poll()
    elif name in ("desktop", "novnc"):
        display = os.environ["AIOS_DISPLAY"]
        cmd = [
            sys.executable,
            "-B",
            "-m",
            "tools.computer_use.admin",
            "start" if name == "desktop" else "view",
            "--display",
            display,
            "--root",
            os.environ["AIOS_DESKTOP_ROOT"],
        ]
        if name == "novnc":
            cmd += ["--password-file", os.environ["AIOS_VNC_PASSWORD_FILE"]]
        _ = subprocess.run(cmd, check=True)
    elif name == "backup":
        with backup_attempt("snapshot"):
            files, exclude = backup_plan(Path(os.environ["AIOS_BACKUP_FILES"]))
            dest = Path(os.environ["AIOS_BACKUP_ROOT"]) / datetime.now(
                timezone.utc
            ).strftime("%Y%m%dT%H%M%SZ")
            scheduled_backup(dest, files, exclude=exclude)
    else:
        with MongoClient[Document](
            os.environ["AIOS_MONGO_URI"],
            w=1,
            journal=True,
            serverSelectionTimeoutMS=5000,
        ) as mongo:
            if name == "health":
                check_backup_sources(mongo.get_default_database())
                _ = mongo.get_default_database().command("ping")
                checks: list[object] = []
                report: Document = {"status":"stopped"}
                if not stopped():
                    from core.history import maintain
                    from core.model_manager import recover_model_budgets
                    from tools.team import Arguments as TeamArguments
                    from tools.team import execute as team_execute

                    cfg = Config.model_validate_json(
                        Path(os.environ["AIOS_CONTROL_CONFIG"]).read_bytes()
                    )
                    policy = Management.model_validate_json(
                        Path(os.environ["AIOS_TEAM_POLICY"]).read_bytes()
                    )
                    access = Access.model_validate_json(private_file(Path(os.environ["AIOS_ACCESS_FILE"])))
                    db = mongo.get_default_database()
                    _ = maintain(db, batches=1)
                    _ = recover_model_budgets(db, list_unknown=False)
                    for project_cfg, project in health_projects(db, cfg, policy, access):
                        result = team_execute(
                            db,
                            project_cfg,
                            policy,
                            TeamArguments(
                                project=project,
                                request="scheduled-health",
                                command="refresh-health",
                            ),
                        )
                        checks.extend(cast(list[object], result["checks"]))
                    _ = record_probes(db, checks)
                    report = production_health(db, telegram=bool(access.bot_id))
                print(
                    json.dumps(
                        {"stopped": stopped(), "mongo": "ready", "probes": len(checks), "production":report}
                    )
                )
            else:
                _work(mongo, name)


def scheduled_backup(dest: Path, files: dict[str, Path], *, exclude: frozenset[str] = NO_EXCLUSIONS) -> None:
    root = private_state_dir()
    keep = int(os.environ.get("AIOS_BACKUP_KEEP", "7"))
    if keep < 1:
        raise ValueError("AIOS_BACKUP_KEEP must be at least one")
    # Drain any already-running health writer before marking maintenance or stopping services.
    with locked(root / "backup-schedule.lock"):
        flag = root / "MAINTENANCE"
        managed = (
            "aios-worker",
            "aios-orchestrator",
            "aios-telegram",
            "aios-api",
            "aios-novnc",
            "aios-desktop",
        )
        prior = flag.read_text().splitlines() if flag.exists() else []
        if any(unit not in {name + ".service" for name in managed} for unit in prior):
            raise ValueError("Unexpected maintenance record")
        if not flag.exists():
            with MongoClient[Document](os.environ["AIOS_MONGO_URI"], serverSelectionTimeoutMS=5000) as mongo:
                preflight_backup(mongo.get_default_database(), dest, files, exclude=exclude)
        maintenance_start = time.monotonic()
        flag.touch(mode=0o600)
        active: list[str] = list(prior)
        try:
            with MongoClient[Document](
                os.environ["AIOS_MONGO_URI"], serverSelectionTimeoutMS=5000
            ) as mongo:
                deadline = time.monotonic() + 300
                while mongo.get_default_database().workflow_runs.find_one(
                    {"queue.state": "running"}, {"_id": 1}
                ):
                    if time.monotonic() >= deadline:
                        raise ValueError(
                            "Active tasks did not drain before the backup deadline"
                        )
                    time.sleep(1)
            for unit in managed:
                if (
                    subprocess.run(
                        [
                            "systemctl",
                            "--user",
                            "is-active",
                            "--quiet",
                            unit + ".service",
                        ],
                        check=False,
                    ).returncode
                    == 0
                ) and unit + ".service" not in active:
                    active.append(unit + ".service")
            if active:
                journal = root / "maintenance.new"
                _ = journal.write_text("\n".join(active))
                _ = journal.replace(flag)
                _ = subprocess.run(["systemctl", "--user", "stop", *active], check=True)
            backup(os.environ["AIOS_MONGO_URI"], dest, files, scheduled=True, exclude=exclude)
        finally:
            if active:
                _ = subprocess.run(
                    ["systemctl", "--user", "start", *active], check=True
                )
            flag.unlink(missing_ok=True)
        downtime = time.monotonic() - maintenance_start
        # Validate on disk with writers running, before retiring any earlier recovery point.
        record = load_document((dest / "manifest.json").read_bytes())
        verify_tree(dest / "data", record)
        _ = (dest / "verified.sha256").write_text(file_sha256(dest / "manifest.json"))
        retired = prune_scheduled(dest, keep)
        skipped = record.get("excluded_directories")
        print(json.dumps({"backup": str(dest), "maintenance_seconds": round(downtime, 2),
                          "excluded_directories": len(skipped) if is_string_list(skipped) else 0,
                          "bytes": sum(p.stat().st_size for p in dest.rglob("*") if not p.is_symlink() and p.is_file()),
                          "free_bytes": shutil.disk_usage(dest).free, "retired": retired}))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    install = subs.add_parser("render")
    _ = install.add_argument("--local-mongo", action="store_true")
    _ = install.add_argument("--output", type=Path, required=True)
    _ = install.add_argument("--environment", type=Path, required=True)
    _ = subs.add_parser("run").add_argument("name", choices=SERVICES)
    args = parser.parse_args()
    if cast(str, args.command) == "render":
        render(
            cast(Path, args.output),
            cast(Path, args.environment),
            local_mongo=cast(bool, args.local_mongo),
        )
    else:
        name = cast(str, args.name)
        with ExitStack() as resources:
            if name == "health":
                root = private_state_dir()
                try:
                    _ = resources.enter_context(locked(root / "backup-schedule.lock", shared=True, wait=False))
                    _ = resources.enter_context(locked(root / "writers.lock", shared=True, wait=False))
                except ResourceBusy:
                    print(json.dumps({"skipped": "backup_or_restore"}))
                    return
                if (root / "MAINTENANCE").exists() or (root / "RESTORING").exists():
                    print(json.dumps({"skipped": "backup_or_restore"}))
                    return
            elif name != "backup":
                _ = resources.enter_context(
                    locked(private_state_dir() / "writers.lock", shared=True)
                )
            run(name)


if __name__ == "__main__":
    main()
