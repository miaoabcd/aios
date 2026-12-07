"""Provision a dedicated Unix-socket standalone and private configuration for this checkout."""

import argparse
import hashlib
import json
import os
import secrets
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import cast
from urllib.parse import quote

import httpx
from pymongo import MongoClient
from pymongo.errors import OperationFailure

from core.control import private_file
from core.documents import Document, load_document, string_field
from core.locks import locked
from core.resources import private_resource_dir
from tools.services import ROOT, render
from workers.native_runtime import SUBSCRIPTION_ORIGINS

DATABASE = "personal_ai_os"


def private_dir(path: Path) -> None:
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = path.stat()
    if (
        path.resolve() != path
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise ValueError("Deployment directories must be controller-owned and private")


def create_file(path: Path, body: str) -> None:
    """Expose the complete file once, preserving an operator's previous configuration."""
    if path.exists():
        _ = private_file(path)
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        stage = Path(temp.name)
        try:
            _ = temp.write(body.encode())
            temp.flush()
            os.fsync(temp.fileno())
            os.link(stage, path)
        finally:
            stage.unlink(missing_ok=True)


def prepare(root: Path) -> Path:
    secrets_dir = root / "secrets" / "local"
    data = root / "data" / "local"
    private_dir(secrets_dir)
    private_dir(data)
    with locked(secrets_dir / "init.lock"):
        registration = secrets_dir / "database.json"
        dbpath = data / "mongo"
        if not registration.exists() and dbpath.exists() and any(dbpath.iterdir()):
            raise ValueError(
                "Existing database has no matching deployment registration"
            )
        private_dir(dbpath)
        private_dir(data / "socket")
        private_dir(data / "state")
        private_dir(data / "state/projects")
        parts = {
            k: secrets.token_urlsafe(40)
            for k in ("administrator", "controller", "reader")
        }
        create_file(registration, json.dumps(parts))
        values = load_document(private_file(registration))
        token_file = secrets_dir / "admin.token"
        create_file(token_file, secrets.token_urlsafe(48))
        sha = hashlib.sha256(private_file(token_file)).hexdigest()
        create_file(
            secrets_dir / "access.json",
            json.dumps(
                {
                    "tokens": {
                        sha: {
                            "principal": "local-operator",
                            "projects": ["local"],
                            "admin": True,
                        }
                    }
                }
            ),
        )
        home = root / "workspaces" / "local-deployment"
        for engine in ("codex", "claude", "gemini"):
            private_dir(home / engine)
        project = root / "projects" / "local"
        private_dir(project)
        artifacts = root / "artifacts" / "local"
        private_dir(artifacts)
        tools_path = os.environ.get("PATH", "/usr/bin:/bin")
        policy_path = secrets_dir / "team.json"
        policy = load_document((ROOT / "config/team.example.json").read_bytes())
        agents = load_document(json.dumps(policy["agents"]))
        for name in agents:
            entry = load_document(json.dumps(agents[name]))
            entry["home"] = str(home / name)
            entry["enabled"] = False
            if name in SUBSCRIPTION_ORIGINS:
                entry["model_origin"] = SUBSCRIPTION_ORIGINS[name]
            agents[name] = entry
        create_file(
            policy_path,
            json.dumps({"version": "local-deployment-1", "agents": agents}, indent=2),
        )
        create_file(
            secrets_dir / "controller.json",
            json.dumps(
                {
                    "principal_id": "local-operator",
                    "team_policy": str(policy_path),
                    "projects": {
                        "local": {
                            "project_id": "local",
                            "project": str(project),
                            "artifact_root": str(artifacts),
                            "worker_path": tools_path,
                        }
                    },
                    "workers": {
                        k: {"engine": k, "home": str(home / k), "roles": [r]}
                        for k, r in (("codex", "engineer"), ("claude", "reviewer"))
                    },
                    "resource_root": str(data / "resources"),
                },
                indent=2,
            ),
        )
        permissions = private_resource_dir(data / "resources", "permissions")
        create_file(
            secrets_dir / "backup-files.json",
            json.dumps(
                {
                    "controller": str(secrets_dir / "controller.json"),
                    "policy": str(policy_path),
                    "artifacts": str(artifacts),
                    "projects": str(project),
                    "managed_projects": str(data / "state/projects"),
                    "gui_permissions": str(permissions),
                    "skills": str(ROOT / "skills"),
                },
                indent=2,
            ),
        )
        config = {
            "AIOS_MONGO_URI": mongo_uri(
                root, "controller", string_field(values, "controller")
            ),
            "AIOS_STATE_DIR": str(data / "state"),
            "AIOS_CONTROL_CONFIG": str(secrets_dir / "controller.json"),
            "AIOS_TEAM_POLICY": str(policy_path),
            "AIOS_ACCESS_FILE": str(secrets_dir / "access.json"),
            "AIOS_BACKUP_FILES": str(secrets_dir / "backup-files.json"),
            "AIOS_BACKUP_ROOT": str(root / "backups"),
            "AIOS_LOCAL_ROOT": str(root),
            "AIOS_API_PORT": "8080",
            "AIOS_BROWSER_PATH": tools_path,
            "AIOS_WORKER_PATH": tools_path,
            **{"AIOS_" + engine.upper() + "_MODEL_ORIGIN": origin for engine, origin in SUBSCRIPTION_ORIGINS.items()},
        }
        chrome = (
            Path.home()
            / ".local/share/multiagents/browsers/chromium-1255/chrome-linux64/chrome"
        )
        if chrome.is_file():
            config["AIOS_CHROMIUM"] = str(chrome)
        if any(any(c in val for c in ("\n", "\r", "'")) for val in config.values()):
            raise ValueError("Unsupported environment path")
        create_file(
            secrets_dir / "services.env",
            "".join(f"{k}='{v}'\n" for k, v in config.items()),
        )
        return secrets_dir


def mongo_uri(root: Path, username: str = "", password: str = "") -> str:
    sock = root / "data/local/socket/mongodb-27017.sock"
    auth = username + ":" + quote(password, safe="") + "@" if username else ""
    target = "admin" if username == "administrator" else DATABASE
    return f"mongodb://{auth}{quote(str(sock), safe='')}/{target}?authSource={target}&directConnection=true&retryWrites=false"


def command(root: Path) -> list[str]:
    data = root / "data/local"
    return [
        "mongod",
        "--auth",
        "--dbpath",
        str(data / "mongo"),
        "--bind_ip",
        str(data / "socket/mongodb-27017.sock"),
        "--unixSocketPrefix",
        str(data / "socket"),
        "--filePermissions",
        "0700",
        "--wiredTigerCacheSizeGB",
        "0.25",
        "--logpath",
        str(data / "mongod.log"),
        "--logappend",
    ]


@contextmanager
def database(root: Path) -> Generator[None, None, None]:
    private_dir(root / "data/local")
    with (
        locked(root / "data/local/process.lock", wait=False),
        subprocess.Popen(
            command(root), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL
        ) as process,
    ):
        try:
            with MongoClient[Document](
                mongo_uri(root), serverSelectionTimeoutMS=10000
            ) as client:
                _ = client.admin.command("ping")
            if process.poll() is not None:
                raise RuntimeError("Dedicated MongoDB process exited")
            yield
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
            _ = process.wait(timeout=45)


def provision(root: Path) -> None:
    private = prepare(root)
    values = load_document(private_file(private / "database.json"))
    with (
        database(root),
        MongoClient[Document](
            mongo_uri(root, "administrator", string_field(values, "administrator")),
            serverSelectionTimeoutMS=10000,
        ) as admin,
    ):
        try:
            _ = admin.admin.command("ping")
        except OperationFailure as failure:
            if failure.code != 18:
                raise
            with MongoClient[Document](
                mongo_uri(root), serverSelectionTimeoutMS=5000
            ) as first:
                _ = first.admin.command(
                    "createUser",
                    "administrator",
                    pwd=string_field(values, "administrator"),
                    roles=["userAdminAnyDatabase"],
                )
        for name, role in (("controller", "readWrite"), ("reader", "read")):
            users = admin[DATABASE].command("usersInfo", name)
            if not users["users"]:
                _ = admin[DATABASE].command(
                    "createUser", name, pwd=string_field(values, name), roles=[role]
                )
            with MongoClient[Document](
                mongo_uri(root, name, string_field(values, name)),
                serverSelectionTimeoutMS=5000,
            ) as user:
                _ = user[DATABASE].list_collection_names()
    units = root / "artifacts/deployment/units"
    render(units, private / "services.env", local_mongo=True)


def verify_services(root: Path) -> None:
    private = root / "secrets/local"
    env = os.environ.copy()
    for line in private_file(private / "services.env").decode().splitlines():
        name, _, raw = line.partition("=")
        env[name] = shlex.split(raw)[0]
    token = private_file(private / "admin.token").decode()
    with socket.socket() as listener, ExitStack() as stack:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        processes: list[subprocess.Popen[bytes]] = []
        for name in ("orchestrator", "api"):
            # Exercise the live service entry points without scheduling any existing user jobs.
            proc = stack.enter_context(
                subprocess.Popen(
                    [sys.executable, "-B", "-m", "tools.services", "run", name],
                    env={**env, "AIOS_API_FD": str(listener.fileno())},
                    pass_fds=(listener.fileno(),) if name == "api" else (),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            )
            _ = stack.callback(proc.terminate)
            processes.append(proc)
        origin = f"http://127.0.0.1:{cast(tuple[str, int], listener.getsockname())[1]}"
        with httpx.Client(base_url=origin, timeout=1, trust_env=False) as http:
            for _ in range(35):
                if any(proc.poll() is not None for proc in processes):
                    raise RuntimeError("Private service smoke test exited early")
                try:
                    if http.get("/projects").status_code == 401:
                        break
                except httpx.TransportError:
                    time.sleep(0.1)
            else:
                raise RuntimeError("Local control API failed to start")
            headers = {"Authorization": "Bearer " + token}
            if (
                http.get("/health", headers=headers).status_code != 200
                or http.get("/projects", headers=headers).status_code != 200
            ):
                raise RuntimeError("Local API failed authenticated checks")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("action", choices=("init", "database", "verify"))
    action = cast(str, parser.parse_args().action)
    root = Path(os.environ.get("AIOS_LOCAL_ROOT", ROOT)).resolve(strict=True)
    if action == "init":
        provision(root)
        print("Dedicated database and service configuration ready.")
    elif action == "database":
        # The kernel releases this descriptor after mongod exits, including systemd restarts.
        import fcntl

        with (root / "data/local/process.lock").open("a+b") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.set_inheritable(handle.fileno(), True)
            os.execv(shutil.which("mongod") or "/usr/bin/mongod", command(root))
    else:
        with database(root):
            creds = load_document(private_file(root / "secrets/local/database.json"))
            with MongoClient[Document](
                mongo_uri(root, "controller", string_field(creds, "controller")),
                serverSelectionTimeoutMS=5000,
            ) as controller:
                _ = controller[DATABASE].list_collection_names()
                try:
                    _ = controller.admin.command("usersInfo", 1)
                except OperationFailure as failure:
                    if failure.code != 13:
                        raise
                else:
                    raise ValueError(
                        "Controller has unexpected administrator permissions"
                    )
            verify_services(root)
            print(
                "Dedicated database restart, scoped permissions, scheduler and authenticated API verified."
            )


if __name__ == "__main__":
    main()
