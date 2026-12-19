"""Run the installed Hermes planner with a request-bound MCP and an isolated provider bridge."""

import json
import os
import secrets
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
from collections.abc import Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import cast
from uuid import uuid4

import yaml
from typing_extensions import override

from core.accounts import Accounts
from core.antigravity import login_home
from core.documents import Document, document, load_document, string_field
from core.emergency import state_dir
from core.master_tool_guard import GATEWAY, check_tool_list, load_allowed_operations
from core.model_manager import WaitingMaster
from core.native_login import login_path
from core.project_budget import ProjectLimitReached
from core.project_models import ProjectDataDenied
from core.project_overview import project_overview
from core.team_policy import PolicyModel, Proposal, TeamRequest
from tools.linux_runtime import isolated_command
from tools.team_gateway import TEAM_TOOLS, PublishReference
from tools.team_skills import MASTER, ROOT, install
from workflows.collaboration import Collaboration
from workflows.publishing import Publishing

PREFIX = "mcp__aios_orchestrator__"


class ManagementCall(PolicyModel):
    name: str
    arguments: Document


@contextmanager
def running(server: socketserver.BaseServer) -> Generator[None, None, None]:
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    with server:
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()


def plan_with_hermes(
    team: Collaboration,
    req: TeamRequest,
    config: Path,
    policy: Path,
    task: Path,
    *,
    publish_reference: str | None = None,
) -> Document:
    action = None
    if publish_reference is not None:
        publisher = Publishing(Accounts(team.db, team.ctx, team.policy))
        if (
            not team.db.workflow_runs.find_one(team.scope, {"_id": 1})
            or publisher.detail(publish_reference)["status"] != "REVIEWED"
        ):
            raise ValueError("An admitted run and reviewed draft are required")
        action = publisher.action(publish_reference)

    def receipt() -> Document | None:
        if action is None or action.rows.find_one(action.scope, {"_id": 1}) is None:
            return None
        row = action.show()
        return {key: row[key] for key in ("reference", "action_hash", "status")}

    if existing := receipt():
        return existing
    exe = team.policy.hermes_executable
    if exe is None:
        facts = list((Path.home() / ".hermes/installs").glob("*/facts.json"))
        if len(facts) != 1:
            raise ValueError(
                "Set hermes_executable to the installed environment's bin/hermes"
            )
        packages = document(load_document(facts[0].read_bytes())["packages"])
        exe = (
            Path(string_field(document(packages["venv"]), "environment")) / "bin/hermes"
        )
    exe = exe.resolve(strict=True)
    venv = exe.parent.parent
    if not (venv / "pyvenv.cfg").is_file():
        raise ValueError("Select bin/hermes in the installed Hermes Python environment")
    interpreter = (venv / "bin/python").resolve(strict=True)
    skills = {
        name: (ROOT / "skills" / name / "SKILL.md").read_text() for name in MASTER
    }
    if action is None and team.db.workflow_runs.find_one(team.scope, {"_id": 1}):
        return team.status()
    project_facts = project_overview(team.db, team.ctx, team.policy, model_grade=req.data_class)
    allowed = load_allowed_operations(TEAM_TOOLS)
    secret = secrets.token_hex(24)
    faults: list[str] = []
    calls: list[str] = []

    def finished() -> bool:
        if action is not None:
            return receipt() is not None
        return team.db.workflow_runs.find_one(team.scope, {"_id": 1}) is not None or (
            PREFIX + "submit_plan" in calls
            and team.status().get("status") == "waiting_worker"
        )

    class Model(BaseHTTPRequestHandler):
        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            try:
                if (
                    self.path != "/v1/chat/completions"
                    or self.headers.get("Authorization") != "Bearer " + secret
                ):
                    self.send_error(403)
                    return
                size = int(self.headers["Content-Length"])
                if not 0 < size < 2_000_000:
                    raise ValueError("Invalid request size")
                query = load_document(self.rfile.read(size))
                offered = query.get("tools")
                if not isinstance(offered, list):
                    raise TypeError("Hermes did not present a tool inventory")
                names = [
                    string_field(document(document(v)["function"]), "name")
                    for v in cast(list[object], offered)
                ]
                check_tool_list(frozenset(PREFIX + k for k in allowed), GATEWAY, names)
                if len(calls) >= 3:
                    raise ValueError("Hermes turn limit reached")
                message: Document = {"role": "assistant"}
                reason = "stop"
                if finished():
                    message["content"] = "Request recorded."
                    calls.append("stop")
                else:
                    history = query.get("messages")
                    if not isinstance(history, list):
                        raise ValueError("Missing Hermes messages")
                    choice = team.manager.decide(
                        team.ctx.run_id,
                        req.data_class,
                        {
                            "objective": req.objective,
                            "project_context": project_facts,
                            "kind": req.kind,
                            "supervisor": (ROOT / "config/TEAM_SOUL.md").read_text(),
                            "management_skills": skills,
                            "eligible": team.registry.inventory(req.data_class),
                            **({"request_publish": publish_reference} if action is not None else {}),
                        },
                        ManagementCall,
                        tools=[document(t) for t in cast(list[object], offered)],
                        history=[document(m) for m in cast(list[object], history)],
                    )
                    if choice.name == PREFIX + "submit_plan":
                        if action is not None:
                            raise ValueError("This request is bound to a reviewed draft")
                        _ = Proposal.model_validate(choice.arguments)
                    elif choice.name == PREFIX + "request_publish":
                        reference = PublishReference.model_validate(choice.arguments).reference
                        if publish_reference is not None and reference != publish_reference:
                            raise ValueError("Draft reference differs from the requested approval")
                    elif choice.arguments:
                        raise ValueError(
                            "Management read accepts no caller identifiers"
                        )
                    message["tool_calls"] = [
                        {
                            "id": "call_" + uuid4().hex,
                            "type": "function",
                            "function": {
                                "name": choice.name,
                                "arguments": json.dumps(choice.arguments),
                            },
                        }
                    ]
                    reason = "tool_calls"
                    calls.append(choice.name)
                self.send_response(200)
                frame: Document = {
                    "id": "chatcmpl-" + uuid4().hex,
                    "created": 1,
                    "model": "aios-supervisor",
                }
                if query.get("stream"):
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    if "tool_calls" in message:
                        for item in cast(list[Document], message["tool_calls"]):
                            item["index"] = 0
                    for delta, finish in [(message, None), ({}, reason)]:
                        frame.update(
                            object="chat.completion.chunk",
                            choices=[
                                {"index": 0, "delta": delta, "finish_reason": finish}
                            ],
                        )
                        _ = self.wfile.write(
                            ("data: " + json.dumps(frame) + "\n\n").encode()
                        )
                    _ = self.wfile.write(b"data: [DONE]\n\n")
                else:
                    frame.update(
                        object="chat.completion",
                        choices=[
                            {"index": 0, "message": message, "finish_reason": reason}
                        ],
                    )
                    raw = json.dumps(frame).encode()
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    _ = self.wfile.write(raw)
            except ProjectDataDenied:
                if action is None:
                    _ = team.waiting("waiting_policy")
                faults.append("PROJECT_POLICY")
                self.send_error(403, "Project data policy")
            except ProjectLimitReached as exc:
                if action is None:
                    _ = team.waiting("waiting_budget", limit=exc.resource)
                faults.append("PROJECT_LIMIT")
                self.send_error(429, "Project budget exhausted")
            except (ValueError, KeyError, TypeError, WaitingMaster) as exc:
                faults.append(str(exc))
                self.send_error(400, "Controller refused the planning call")

    with tempfile.TemporaryDirectory(prefix="aios-planner-") as temp:
        private = Path(temp)
        profile = private / "profile"
        _ = install(profile)
        address = str(private / "mcp.sock")
        argv = [
            sys.executable,
            "-B",
            "-m",
            "tools.team",
            "--config",
            str(config.resolve()),
            "--policy",
            str(policy.resolve()),
            "--project",
            team.ctx.project_id,
            "--request",
            team.ctx.request_id,
            "mcp",
            "--task-file",
            str(task.resolve()),
        ]
        if publish_reference is not None:
            argv.extend(["--request-publish", publish_reference])

        class Broker(socketserver.StreamRequestHandler):
            @override
            def handle(self) -> None:
                connection = cast(socket.socket, self.connection)
                _ = subprocess.run(
                    argv,
                    cwd=ROOT,
                    stdin=connection.fileno(),
                    stdout=connection.fileno(),
                    stderr=subprocess.DEVNULL,
                    env={
                        "AIOS_MONGO_URI": os.environ["AIOS_MONGO_URI"],
                        "PATH": os.environ["PATH"],
                        "HOME": str(private),
                        "AIOS_STATE_DIR": str(state_dir()),
                        "AIOS_WORKER_PATH": os.environ.get("AIOS_WORKER_PATH", os.environ["PATH"]),
                        "AIOS_BROWSER_PATH": os.environ.get("AIOS_BROWSER_PATH", os.environ["PATH"]),
                        "AIOS_AGY_LOGIN_HOME": str(login_home()),
                        "CODEX_HOME": str(login_path("codex").parent),
                        "CLAUDE_CONFIG_DIR": str(login_path("claude").parent),
                    },
                    timeout=100,
                    check=False,
                )

        settings = {
            "mcp_servers": {
                GATEWAY: {
                    "command": "/usr/bin/python3",
                    "args": ["-I", "/opt/pipe.py", "/run/team-mcp.sock"],
                    "tools": {
                        "include": sorted(allowed),
                        "resources": False,
                        "prompts": False,
                    },
                }
            },
            "agent": {"max_turns": 3},
            "tools": {"tool_search": {"enabled": "off"}},
            "display": {"streaming": False},
            "toolsets": ["mcp-" + GATEWAY],
        }
        _ = (profile / "config.yaml").write_text(yaml.safe_dump(settings))
        with (
            socketserver.ThreadingUnixStreamServer(address, Broker) as relay,
            socketserver.ThreadingUnixStreamServer(
                str(private / "model.sock"), Model
            ) as endpoint,
        ):
            relay.daemon_threads = True
            with running(relay), running(endpoint):
                transport = "/opt/transport.py"
                env = {
                    "HERMES_HOME": "/home/desktop",
                    "OPENAI_API_KEY": secret,
                    "OPENAI_BASE_URL": "http://127.0.0.1:8799/v1",
                    "NO_PROXY": "127.0.0.1,localhost",
                    "HERMES_NON_INTERACTIVE": "1",
                    "PYTHONDONTWRITEBYTECODE": "1",
                }
                command = isolated_command(profile)
                mounts = [
                    (venv, str(venv)),
                    (interpreter.parent.parent, str(interpreter.parent.parent)),
                    (ROOT / "tools/browser/inside.py", transport),
                    (ROOT / "tools/team_pipe.py", "/opt/pipe.py"),
                    (profile / "SOUL.md", "/home/desktop/SOUL.md"),
                    (profile / "config.yaml", "/home/desktop/config.yaml"),
                    (profile / "skills", "/home/desktop/skills"),
                    (private / "model.sock", "/run/origin.sock"),
                    (Path(address), "/run/team-mcp.sock"),
                ]
                workspace = venv.parent / "workspace"
                if workspace.is_dir():
                    mounts.append((workspace, str(workspace)))
                for path, target in mounts:
                    command.extend(["--ro-bind", str(path), target])
                for key, value in env.items():
                    command.extend(["--setenv", key, value])
                command += [
                    "--",
                    "/usr/bin/python3",
                    "-I",
                    transport,
                    "local:8799",
                    str(venv / "bin/python"),
                    str(exe),
                    "chat",
                    "--oneshot",
                    "-Q",
                    "--query-file",
                    "-",
                    "--provider",
                    "custom",
                    "--base-url",
                    env["OPENAI_BASE_URL"],
                    "-m",
                    "aios-supervisor",
                    "-t",
                    "mcp-" + GATEWAY,
                    "--max-turns",
                    "3",
                    "--run-budget",
                    "45",
                ]
                proc = subprocess.run(
                    command,
                    input=req.objective if publish_reference is None else f"Request human approval for reviewed draft {publish_reference} using request_publish.",
                    text=True,
                    cwd=private,
                    env={},
                    capture_output=True,
                    timeout=90,
                    check=False,
                )
                if action is not None:
                    if recorded := receipt():
                        return recorded
                    raise ValueError("Hermes did not record the requested publication approval")
                if faults or not team.db.workflow_runs.find_one(team.scope):
                    # Never publish unverified Hermes stdout.
                    status = team.status()
                    if status["status"] == "waiting_policy" and "PROJECT_POLICY" in faults:
                        return status
                    if status["status"] == "waiting_budget" and "PROJECT_LIMIT" in faults:
                        return status
                    if PREFIX + "submit_plan" in calls and status["status"] in ("waiting_worker", "waiting_budget"):
                        return status
                    if faults and faults[0] == "WAITING_MASTER":
                        return team.waiting("waiting_master")
                    raise ValueError(
                        "Hermes plan was not admitted: "
                        + (
                            faults[0]
                            if faults
                            else f"exit {proc.returncode}, validated provider calls {len(calls)}"
                        )
                    )
    return team.status()
