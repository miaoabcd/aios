"""Run the deployment's user services or render their systemd units for this checkout."""

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import cast

from pymongo import MongoClient

from core.control import Access, Control, private_file
from core.controller_config import Config
from core.documents import Document, load_document, string_field
from core.emergency import private_state_dir, stopped
from core.locks import locked
from core.team_policy import Management
from tools.local_tasks import Arguments, execute
from tools.operations import backup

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
TasksMax=512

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
    if name == "orchestrator":
        while True:
            scheduler.recover()
            time.sleep(1)

    finishing = threading.Event()

    from workflows.drive_delivery import deliver_next, due_deliveries

    _ = db.workflow_runs.create_index(
        [("drive_delivery.state", 1), ("drive_delivery.next", 1)],
        partialFilterExpression={"drive_delivery.state": {"$exists": True}},
    )

    def consume(*, delivery: bool = False) -> None:
        actors = {
            a.principal: a for a in [*access.tokens.values(), *access.telegram.values()]
        }
        while not finishing.is_set():
            found = False
            if delivery and not db.workflow_runs.find_one(due_deliveries(), {"_id": 1}):
                _ = finishing.wait(2)
                continue
            if not stopped() and not (private_state_dir() / "MAINTENANCE").exists():
                for actor in actors.values():
                    ctl = Control(db, cfg, policy, actor)
                    for project in ctl.projects():
                        try:
                            project_cfg = ctl.config(project)
                        except PermissionError:
                            # A superuser may withdraw the assignment after this iteration's listing.
                            continue
                        if delivery:
                            found = deliver_next(db, project_cfg, project) or found
                            continue
                        result = execute(
                            db,
                            project_cfg,
                            Arguments(action="work", project=project, once=True),
                        )
                        found = found or result.get("status") != "idle"
            _ = finishing.wait(0.2 if found else 1)

    with ThreadPoolExecutor(max_workers=cfg.capacity + 1) as pool:
        jobs = [pool.submit(consume) for _ in range(cfg.capacity)]
        jobs.append(pool.submit(consume, delivery=True))
        try:
            for job in wait(jobs, return_when=FIRST_EXCEPTION).done:
                job.result()
        finally:
            finishing.set()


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
        files = load_document(Path(os.environ["AIOS_BACKUP_FILES"]).read_bytes())
        dest = Path(os.environ["AIOS_BACKUP_ROOT"]) / datetime.now(
            timezone.utc
        ).strftime("%Y%m%dT%H%M%SZ")
        scheduled_backup(dest, {k: Path(string_field(files, k)) for k in files})
    else:
        with MongoClient[Document](
            os.environ["AIOS_MONGO_URI"],
            w=1,
            journal=True,
            serverSelectionTimeoutMS=5000,
        ) as mongo:
            if name == "health":
                _ = mongo.get_default_database().command("ping")
                count = 0
                if not stopped():
                    from tools.team import Arguments as TeamArguments
                    from tools.team import execute as team_execute

                    cfg = Config.model_validate_json(
                        Path(os.environ["AIOS_CONTROL_CONFIG"]).read_bytes()
                    )
                    policy = Management.model_validate_json(
                        Path(os.environ["AIOS_TEAM_POLICY"]).read_bytes()
                    )
                    if cfg.projects:
                        result = team_execute(
                            mongo.get_default_database(),
                            cfg,
                            policy,
                            TeamArguments(
                                project=next(iter(cfg.projects)),
                                request="scheduled-health",
                                command="refresh-health",
                            ),
                        )
                        count = len(cast(list[object], result["checks"]))
                print(
                    json.dumps(
                        {"stopped": stopped(), "mongo": "ready", "probes": count}
                    )
                )
            else:
                _work(mongo, name)


def scheduled_backup(dest: Path, files: dict[str, Path]) -> None:
    root = private_state_dir()
    with locked(root / "backup-schedule.lock", wait=False):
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
            backup(os.environ["AIOS_MONGO_URI"], dest, files)
        finally:
            if active:
                _ = subprocess.run(
                    ["systemctl", "--user", "start", *active], check=True
                )
            flag.unlink(missing_ok=True)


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
            if name not in ("backup", "health"):
                _ = resources.enter_context(
                    locked(private_state_dir() / "writers.lock", shared=True)
                )
            run(name)


if __name__ == "__main__":
    main()
