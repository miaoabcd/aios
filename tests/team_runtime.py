"""Real MongoDB, Git, LangGraph, isolated tests, local provider faults and the Hermes runtime."""

import asyncio
import json
import os
import subprocess
import sys
import threading
from collections.abc import Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from textwrap import dedent
from typing import ClassVar
from unittest.mock import patch
from urllib.parse import quote

from mcp.shared.memory import create_connected_server_and_client_session
from typing_extensions import override

from core.antigravity import LOGIN_FILES
from core.control import Control, Identity
from core.documents import Document, document, load_document, string_field
from core.model_manager import ModelManager, WaitingMaster
from core.native_login import WorkerLoginRequired
from core.project_budget import ProjectLimitReached, ProjectLimits
from core.project_workers import ProjectWorkers, WorkerOptions
from core.team_policy import Management, Mode, Proposal, Role, TeamRequest
from tests.gui import chrome_executable
from tests.mongo_recovery import DB, AuthenticatedMongoTestCase
from tools.local_tasks import Config
from tools.team_gateway import TEAM_TOOLS, gateway
from workflows.collaboration import Collaboration
from workflows.scheduling import Scheduler
from workflows.verification import RecoveryError


@contextmanager
def provider(status: int = 200) -> Generator[tuple[str, list[str]], None, None]:
    calls: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self):
            request = load_document(
                self.rfile.read(int(self.headers["Content-Length"]))
            )
            calls.append(str(self.headers.get("Authorization")))
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Retry-After", "30")
            self.end_headers()
            instruction = str(request["messages"])
            answer: Document = (
                {"kind": "question", "mode": "single"}
                if "eligible" in instruction or "positions" not in instruction
                else {
                    "summary": "Both positions considered",
                    "disagreements": ["Different assumptions"],
                }
            )
            message: Document = {"content": json.dumps(answer)}
            if request.get("tools"):
                schema_read = "'role': 'tool'" in instruction
                operation = "submit_plan" if schema_read else "list_agents"
                message = {
                    "tool_calls": [
                        {
                            "id": "fixture-call",
                            "type": "function",
                            "function": {
                                "name": "mcp__aios_orchestrator__" + operation,
                                "arguments": json.dumps(answer if schema_read else {}),
                            },
                        }
                    ]
                }
            _ = self.wfile.write(
                json.dumps(
                    {
                        "model": "local-verified",
                        "usage": {"total_tokens": 9},
                        "choices": [{"message": message}],
                    }
                ).encode()
            )

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as host:
        thread = threading.Thread(target=host.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{host.server_port}/v1/chat/completions", calls
        finally:
            host.shutdown()
            thread.join()


class CollaborationFixture(AuthenticatedMongoTestCase):
    capacity: ClassVar[int] = 1
    roles: ClassVar[tuple[Role, ...]] = (
        "pm",
        "architect",
        "engineer",
        "qa",
        "reviewer",
        "researcher",
        "operator",
    )

    @property
    def cfg(self) -> Config:
        return Config.model_validate_json((self.root / "controller.json").read_bytes())

    @override
    def setUp(self):
        for name in ("project", "bin", "codex", "claude", "gemini", "logs"):
            (self.root / name).mkdir()
        _ = (self.root / "project/calc.py").write_text("value = 0\n")
        _ = (self.root / "project/test_calc.py").write_text(
            "import unittest\nfrom calc import value\nclass T(unittest.TestCase):\n def test_value(self): self.assertEqual(value,1)\n"
        )
        body = dedent("""\
            import json,os,pathlib,sys,time
            if '--version' in sys.argv: print('local acceptance 1'); sys.exit()
            assert 'AIOS_MONGO_URI' not in os.environ
            assert not pathlib.Path(CONTROLLER_HERMES_HOME).exists()
            assert not pathlib.Path(CONTROLLER_SENTINEL).exists()
            engine=pathlib.Path(sys.argv[0]).name
            if engine=="codex" and "--model" in sys.argv and sys.argv[sys.argv.index("--model")+1] in ("pin-first","pin-second"):
                args=sys.argv
                level="high" if args[args.index("--model")+1]=="pin-first" else "low"
                assert f'model_reasoning_effort="{level}"' in args
            task=sys.stdin.read()
            if engine=="agy":
                assert "--no-server" in sys.argv
                task=json.loads(task)["message"]["content"]
            if task.startswith("Capability probe"):
                probe=json.loads(task.removeprefix("Capability probe "))
                answer=json.dumps({"nonce":probe["nonce"],"answer":{"pm":"100ms","architect":"B","engineer":"3","qa":"fail","reviewer":"revise","researcher":"A"}[probe["role"]]})
            else:
                material=json.loads(task)
                role,stage=material["role"],material["stage"]
                answer={"text":stage+" observed by "+engine,"verdict":"pass","files":{}}
                if role=="engineer": answer["files"]={"calc.py":"value = 1\\n"}
                if role=="architect" and "engineer" in material["assigned_roles"]:
                    answer["messages"]=[{"recipient":"engineer","type":"question","content":"Check the signed input boundary"}]
                if role=="engineer" and "bad patch" in material["objective"]: answer["files"]={}
                if role=="reviewer" and ("reject" in material["objective"] or ("retry" in material["objective"] and stage=="reviewer-1")):
                    answer["verdict"]="revise"
                if role=="researcher" or role=="reviewer":
                    clock=pathlib.Path.home()/"timing"
                    with clock.open("a") as f: print(stage,"start",time.time(),pathlib.Path.cwd(),file=f)
                    time.sleep(.2)
                    with clock.open("a") as f: print(stage,"end",time.time(),pathlib.Path.cwd(),file=f)
                answer=json.dumps(answer)
                if role=="reviewer" and engine!="claude": answer="```json\\n"+answer+"\\n```"
            if engine=="codex":
                print(json.dumps(dict(type="item.completed",item=dict(type="agent_message",text=answer))))
                print(json.dumps(dict(type="turn.completed")))
            elif engine=="claude":
                structured={"structured_output":json.loads(answer)} if "--json-schema" in sys.argv else {}
                print(json.dumps(dict(type="result",subtype="success",is_error=False,
                                      result="See structured response" if structured else answer,**structured)))
            else:
                assert engine=="agy"
                print(json.dumps({"event":"init","init":{"model":sys.argv[sys.argv.index("--model")+1]}}))
                print(json.dumps({"event":"result","result":{"status":"SUCCESS","response":answer}}))
        """)
        sentinel = self.root / "master-private"
        _ = sentinel.write_text("fixture")
        body = body.replace("CONTROLLER_HERMES_HOME", repr(str(Path.home() / ".hermes")))
        body = body.replace("CONTROLLER_SENTINEL", repr(str(sentinel)))
        for exe in ("codex", "claude", "agy"):
            file = self.root / "bin" / exe
            interpreter = "/usr/bin/python3" if exe == "agy" else sys.executable
            _ = file.write_text("#!" + interpreter + "\n" + body)
            file.chmod(0o700)
        trusted = self.root / "trusted"
        trusted.mkdir()
        (trusted / "agy").symlink_to(self.bin_dir / "agy")
        owner = self.root / "test-login"
        for relative in LOGIN_FILES:
            entry = owner / relative
            entry.parent.mkdir(parents=True, exist_ok=True)
            entry.touch(mode=0o600)
            _ = entry.write_text("synthetic")
        for key, path in (("AIOS_WORKER_PATH", trusted), ("AIOS_AGY_LOGIN_HOME", owner)):
            previous = os.environ.get(key)
            if previous is None:
                self.addCleanup(os.environ.pop, key, None)
            else:
                self.addCleanup(os.environ.__setitem__, key, previous)
            os.environ[key] = str(path)
        _ = (self.root / "controller.json").write_text(
            json.dumps(
                {
                    "projects": {
                        "p": {
                            "project_id": "p",
                            "project": str(self.root / "project"),
                            "source_files": ["calc.py"],
                            "test_file": "test_calc.py",
                            "worker_path": str(self.root / "bin"),
                            "artifact_root": str(self.root / "logs"),
                        }
                    },
                    "workers": {},
                    "principal_id": self._testMethodName + "-" + self.root.name,
                    "lease_seconds": 10,
                    "resource_root": str(self.root / "locks"),
                }
            )
        )

    def policy(self, endpoint: str | None = None) -> Management:
        profiles = (
            {
                "primary": {
                    "provider": "loopback",
                    "model": "fixture",
                    "auth": "local",
                    "endpoint": endpoint,
                    "quota_group": self._testMethodName,
                    "classes": ["public", "internal"],
                }
            }
            if endpoint
            else {}
        )
        return Management.model_validate(
            {
                "version": self._testMethodName,
                "agents": {
                    e: {"engine": e, "home": self.root / e,
                        "roles": [r for r in self.roles if e != "gemini" or r != "operator"]}
                    for e in ("codex", "claude", "gemini")
                },
                "profiles": profiles,
                "primary": "primary" if endpoint else None,
            }
        )

    def setup_team(self, policy: Management, request: str) -> Collaboration:
        team = Collaboration(self.db, self.cfg.context("p", request), policy)
        for name, agent in policy.agents.items():
            for role in agent.roles:
                if role != "operator" and not team.registry.eligible(
                    name, role, "internal"
                ):
                    self.assertEqual(
                        team.registry.probe(name, role, self.root / "logs")["health"],
                        "ready",
                    )
        return team

    def dispatch(self, team: Collaboration) -> str:
        return Scheduler(
            self.db,
            capacity=self.capacity,
            ttl=10,
            resource_root=self.root / "locks",
            project_tools=self.cfg.tool_servers(),
        ).run(team.ctx, {}, timeout=20, team_execute=team.execute)

    def bind_browser(
        self, site: Path, expected: str, policy: Management | None = None
    ) -> None:
        raw = self.cfg.model_dump(mode="json")
        raw["project_tools"] = {
            "p": {
                "browser:alpha": {
                    "root": str(self.root / "profiles"),
                    "chrome": str(chrome_executable()),
                    "site": str(site),
                }
            }
        }
        _ = (self.root / "controller.json").write_text(json.dumps(raw))
        worker = self.root / "bin/claude"
        body = worker.read_text()
        extension = dedent("""\
            def inspect_page(full=False, url="http://127.0.0.1:8787/"):
                import subprocess
                spec=next(iter(json.loads(sys.argv[sys.argv.index("--mcp-config")+1])["mcpServers"].values()))
                child=subprocess.Popen([spec["command"],*spec["args"]],stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True)
                def request(number,method,params):
                    child.stdin.write(json.dumps(dict(jsonrpc="2.0",id=number,method=method,params=params))+"\\n")
                    child.stdin.flush()
                    while line:=child.stdout.readline():
                        msg=json.loads(line)
                        if msg.get("id")==number: return msg["result"]
                    raise RuntimeError("MCP connection closed")
                try:
                    request(1,"initialize",{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"acceptance","version":"1"}})
                    child.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\\n')
                    child.stdin.flush()
                    navigation=request(2,"tools/call",{"name":"browser_navigate","arguments":{"url":url}})
                    if navigation.get("isError"): return navigation["content"][0]["text"]
                    snapshot=request(3,"tools/call",{"name":"browser_snapshot","arguments":{}})
                    import re
                    if full: return snapshot["content"][0]["text"]
                    return re.search(r"Observation-[0-9]+",str(snapshot)).group()
                finally:
                    child.stdin.close()
                    child.wait(timeout=10)
        """)
        body = body.replace(
            "task=sys.stdin.read()", extension + "\ntask=sys.stdin.read()"
        )
        body = body.replace(
            'if task.startswith("Capability probe"):',
            """if task.startswith(("Open the configured", "Navigate to https://example.org/,")):
    answer=inspect_page()
elif task.startswith("Capability probe"):""",
        )
        body = body.replace(
            'if role=="engineer":',
            """if role=="operator" and "fabricate" not in material["objective"]: answer["text"]=inspect_page(full=True, url=material["objective"].split()[-1] if material["objective"].startswith("Visit ") else "http://127.0.0.1:8787/")
    if role=="engineer":""",
        )
        _ = worker.write_text(body)
        team = Collaboration(
            self.db, self.cfg.context("p", "gui"), policy or self.policy()
        )
        tools = self.cfg.tool_servers()["p"]
        tool = tools["browser:alpha"]
        health = team.registry.probe(
            "claude",
            "operator",
            self.root / "logs",
            "browser:alpha",
            tool,
            expected,
        )
        self.assertEqual(
            health["health"],
            "ready",
            str(
                [
                    (p.name, p.read_text()[-1800:])
                    for p in (self.root / "logs").rglob("*")
                    if p.is_file()
                ]
            ),
        )


class CollaborationTests(CollaborationFixture):
    def test_hermes_resumes_browser_request_with_verified_tool(self):
        site = self.root / "site"
        site.mkdir()
        _ = (site / "index.html").write_text("<h1>Observation-7261</h1>")
        host = self.uri.removeprefix("mongodb://")
        uri = f"mongodb://controller:{quote(self.password, safe='')}@{host}{DB}?authSource={DB}"
        browser_path = os.pathsep.join((
            os.environ.get("AIOS_BROWSER_PATH", os.environ["PATH"]), str(self.bin_dir)
        ))
        with (
            provider() as (url, calls),
            patch.dict(os.environ, {"AIOS_MONGO_URI": uri, "AIOS_BROWSER_PATH": browser_path}),
        ):
            policy = self.policy(url)
            if hermes := os.environ.get("AIOS_HERMES_EXECUTABLE"):
                policy = policy.model_copy(update={"hermes_executable": Path(hermes)})
            self.bind_browser(site, "Observation-7261", policy)
            cfg = self.cfg
            actor = Identity(principal=cfg.principal_id, projects=frozenset({"p"}))
            ctl = Control(self.db, cfg, policy, actor)
            ctx = cfg.context("p", "browser-retry")
            req = TeamRequest(
                objective="Read the configured page",
                kind="browser",
                mode="single",
                resources=("browser:alpha",),
                assignments={"operator": "claude"},
            )
            ProjectWorkers(workers={}).save(self.db, "p", ctx.project, policy)
            blocked = ctl.submit("p", ctx.request_id, req, planned=True)
            self.assertEqual(blocked["status"], "waiting_worker")
            ProjectWorkers(workers=None).save(self.db, "p", ctx.project, policy)
            resumed = ctl.task("p", ctx.run_id, "resume")
            self.assertEqual((resumed["run_id"], resumed["status"]), (ctx.run_id, "queued"))
            self.assertEqual(len(calls), 2)
            self.assertEqual(self.dispatch(ctl.team("p", ctx.request_id)), "completed")

    def test_local_text_roles_need_no_periodic_probe(self):
        policy = self.policy()
        agent = policy.agents["codex"].model_copy(update={"model_origin": "https://chatgpt.com"})
        policy = policy.model_copy(update={"agents": {"codex": agent}})
        team = Collaboration(self.db, self.cfg.context("p", "ordinary-task"), policy)
        login = agent.home / ".codex/auth.json"
        login.parent.mkdir(mode=0o700, exist_ok=True)
        self.assertFalse(team.registry.eligible("codex", "researcher", "internal"))
        _ = login.write_text("synthetic login fixture")
        self.assertTrue(team.registry.eligible("codex", "researcher", "internal"))
        self.assertFalse(team.registry.eligible("codex", "operator", "internal"))
        self.assertFalse(team.registry.eligible("codex", "researcher", "restricted"))
        entry = team.registry.inventory("internal")[0]
        self.assertEqual(entry["verified_roles"], [])
        self.assertIn("researcher", str(entry["eligible_roles"]))

    def test_expired_login_parks_a_started_stage_and_resumes_it_once(self):
        team = self.setup_team(self.policy(), "login-required")
        task = TeamRequest(objective="Summarize the evidence", mode="single", single_role="researcher",
                           assignments={"researcher": "codex"})
        _ = team.submit(task, {})
        with patch("workflows.collaboration.run_turn", side_effect=WorkerLoginRequired("codex")):
            self.assertEqual(self.dispatch(team), "waiting_worker")
        self.assertEqual(team.status()["login_engine"], "codex")
        scheduler = Scheduler(self.db, capacity=self.capacity, ttl=10, resource_root=self.root / "locks",
                              project_tools=self.cfg.tool_servers())
        self.assertEqual(scheduler.control(team.ctx, "resume"), "queued")
        self.assertEqual(self.dispatch(team), "completed")
        self.assertEqual(team.proof("researcher-1")["attempt"], 2)

    def test_project_worker_model_is_pinned_across_dispatch(self):
        policy = self.policy()
        ctx = self.cfg.context("p", "pin-worker")
        second_home = self.root / "second-codex"
        second_home.mkdir()
        policy = policy.model_copy(update={"agents": {
            **policy.agents, "second-codex": policy.agents["codex"].model_copy(update={"home": second_home})
        }})
        roster = ProjectWorkers(workers={
            "codex": WorkerOptions(model="pin-first", effort="high"),
            "second-codex": WorkerOptions(model="pin-second", effort="low"),
        })
        roster.save(self.db, "p", ctx.project, policy)
        team = Collaboration(self.db, ctx, policy)
        proof = team.registry.probe("codex", "researcher", self.root / "probe")
        self.assertEqual(proof["health"], "ready")
        self.assertEqual(team.registry.probe("second-codex", "researcher", self.root / "probe")["health"], "ready")
        req = TeamRequest(objective="Summarize the evidence", mode="single", single_role="researcher", assignments={"researcher": "codex"})
        _ = team.submit(req, {})
        ProjectWorkers(workers={}).save(self.db, "p", ctx.project, policy)
        recovered = Collaboration(self.db, ctx, policy)
        self.assertEqual(recovered.registry.roster.workers, roster.workers)
        self.assertEqual(self.dispatch(recovered), "completed")
        evidence = recovered.proof("researcher-1")
        self.assertEqual((evidence["model"], evidence["effort"]), ("pin-first", "high"))
        self.assertFalse(Collaboration(self.db, self.cfg.context("p", "next-task"), policy).registry.inventory("internal"))

    def test_cancel_request_is_reported_until_the_run_stops(self):
        policy = self.policy()
        team = self.setup_team(policy, "cancel-visible")
        cfg = self.cfg
        actor = Identity(principal=cfg.principal_id, projects=frozenset({"p"}))
        ctl = Control(self.db, cfg, policy, actor)
        req = TeamRequest(
            objective="Summarize the evidence", mode="single", single_role="researcher"
        )
        run = string_field(team.submit(req, {}), "run_id")

        def listed() -> Document:
            return next(
                row for row in ctl.tasks("p", summary=True) if row["_id"] == run
            )

        self.assertNotIn("cancel_requested", ctl.task("p", run, "status"))
        # A worker has the run, so cancelling can only ask it to stop.
        _ = self.db.workflow_runs.update_one(
            {"_id": run}, {"$set": {"queue.state": "running"}}
        )
        asked = ctl.task("p", run, "cancel")
        self.assertEqual(
            (asked["status"], asked.get("cancel_requested")), ("running", True)
        )
        # Every later read says so too: a reopened panel, another device, the task list.
        self.assertIs(ctl.task("p", run, "status").get("cancel_requested"), True)
        self.assertIs(listed().get("cancel_requested"), True)
        # The scheduler closes the run when its stage stops, and the request is over.
        _ = self.db.workflow_runs.update_one(
            {"_id": run},
            {
                "$set": {
                    "queue.state": "done",
                    "queue.outcome": "cancelled",
                    "decision": "cancelled",
                }
            },
        )
        stopped = ctl.task("p", run, "status")
        self.assertEqual(stopped["status"], "cancelled")
        self.assertNotIn("cancel_requested", stopped)
        self.assertNotIn("cancel_requested", listed())

    def test_modes_and_independent_proofs(self):
        with provider() as (url, calls):
            policy = self.policy(url)
            modes: tuple[Mode, ...] = (
                "single",
                "pipeline",
                "parallel",
                "debate",
                "review_repair",
            )
            for mode in modes:
                with self.subTest(mode=mode):
                    team = self.setup_team(policy, mode)
                    req = TeamRequest(
                        objective="retry once"
                        if mode == "review_repair"
                        else "Compare evidence",
                        mode=mode,
                        kind="development" if mode == "pipeline" else "question",
                        assignments={"researcher": "gemini"}
                        if mode == "single"
                        else {},
                    )
                    _ = team.submit(req, {})
                    self.assertEqual(self.dispatch(team), "completed")
                    fresh = Collaboration(self.db, team.ctx, policy)
                    self.assertEqual(fresh.result()["status"], "completed")
                    if mode == "review_repair":
                        self.assertIn("engineer-2", str(fresh.result()))
                    if mode == "debate":
                        self.assertEqual(
                            fresh.result()["disagreements"], ["Different assumptions"]
                        )
                    if mode == "pipeline":
                        sent = self.db.agent_messages.find_one(
                            {
                                "run_id": team.ctx.run_id,
                                "type": "question",
                                "sender": "architect",
                                "recipient": "engineer",
                            }
                        )
                        self.assertTrue(sent and sent["consumed"])
                    if mode == "parallel":
                        roles = document(team.record()["team_roles"])
                        events: list[list[list[str]]] = []
                        for role in ("reviewer", "researcher"):
                            rows = (
                                (self.root / str(roles[role]) / "timing")
                                .read_text()
                                .splitlines()
                            )
                            events.append(
                                [line.split() for line in rows if mode not in line][-2:]
                            )
                        self.assertLess(
                            max(float(e[0][2]) for e in events),
                            min(float(e[1][2]) for e in events),
                        )
                        self.assertNotEqual(events[0][0][3], events[1][0][3])
            self.assertTrue(calls)
            self.assertEqual((self.root / "project/calc.py").read_text(), "value = 0\n")

    def test_bounds_scope_memory_and_messages(self):
        policy = self.policy()
        team = self.setup_team(policy, "reject")
        req = TeamRequest(objective="reject all", mode="review_repair", rounds=2)
        _ = team.store.remember(0, "decisions", "Use signed values", "operator")
        with self.assertRaises(ValueError):
            _ = team.store.remember(0, "decisions", "lost update", "operator")
        _ = team.submit(req, {})
        _ = team.store.send(
            "operator", "engineer", "question", "Record assumptions", "ask"
        )
        fresh = Collaboration(self.db, team.ctx, policy)
        self.assertEqual(len(fresh.store.inbox("engineer")), 1)
        self.assertIn("signed values", str(fresh.store.memory()))
        self.assertEqual(self.dispatch(team), "changes_required")
        self.assertEqual(fresh.store.inbox("engineer"), [])
        self.assertNotIn("worker_results", team.result())
        self.assertEqual(
            self.db.executions.count_documents({"run_id": team.ctx.run_id}), 4
        )
        other = Collaboration(self.db, self.cfg.context("p", "other"), policy)
        with self.assertRaises(ValueError):
            _ = other.result()
        team2 = self.setup_team(policy, "artifact")
        _ = team2.submit(TeamRequest(objective="Evidence"), {})
        self.assertEqual(self.dispatch(team2), "completed")
        _ = (team2.ws.root / "researcher-1.json").write_text("tampered")
        with self.assertRaises(RecoveryError):
            _ = team2.result()

    def test_provider_failures_and_authorized_fallback(self):
        for failure in (401, 429, 503):
            with (
                self.subTest(failure=failure),
                provider(failure) as (bad, failed),
                provider() as (good, passed),
            ):
                secret = self.root / ("token" + str(failure))
                secret.touch(mode=0o600)
                _ = secret.write_text("fixture-primary")
                alt = self.root / ("alt" + str(failure))
                alt.touch(mode=0o600)
                _ = alt.write_text("fixture-backup")
                primary = {
                    "provider": "first",
                    "model": "test",
                    "auth": "api_key",
                    "credential_file": secret,
                    "endpoint": bad,
                    "quota_group": "a" + str(failure),
                    "classes": ["internal"],
                }
                backup = {
                    **primary,
                    "provider": "second",
                    "auth": "oauth",
                    "credential_file": alt,
                    "endpoint": good,
                    "quota_group": "b" + str(failure),
                }
                pol = Management.model_validate(
                    {
                        "version": "p" + str(failure),
                        "agents": {},
                        "profiles": {"p": primary, "b": backup},
                        "primary": "p",
                        "approved_fallback": "b",
                    }
                )
                manager = ModelManager(self.db, pol)
                self.assertEqual(
                    manager.decide("r", "internal", {}, Proposal).mode, "single"
                )
                self.assertEqual(set(failed), {"Bearer fixture-primary"})
                self.assertEqual(passed, ["Bearer fixture-backup"])
                with self.assertRaises(WaitingMaster):
                    _ = manager.decide("no", "restricted", {}, Proposal)
                self.assertEqual(len(passed), 1)

    def test_browser_check_expires_in_queue(self):
        site = self.root / "site"
        site.mkdir()
        _ = (site / "index.html").write_text("<h1>Observation-7261</h1>")
        self.bind_browser(site, "Observation-7261")
        raw = self.cfg.model_dump(mode="json")
        raw["project_tools"]["p"]["browser:alpha"]["schedule_probe"] = {
            "origin": "https://example.org", "title": "Observation-7261",
        }
        _ = (self.root / "controller.json").write_text(json.dumps(raw))
        tools = self.cfg.tool_servers()["p"]
        for request, title, expected in (
            ("refresh", "Observation-7261", "completed"),
            ("mismatch", "Observation-1234", "waiting_worker"),
        ):
            team = Collaboration(self.db, self.cfg.context("p", request), self.policy())
            _ = team.submit(TeamRequest(
                objective="Read the configured page", data_class="public",
                resources=("browser:alpha",), assignments={"operator": "claude"},
            ), tools)
            _ = self.db.agents.update_one(
                {"_id": team.registry.key("claude")}, {"$set": {"probes.operator.expires": 0}}
            )
            _ = (site / "index.html").write_text(f"<h1>{title}</h1>")
            self.assertEqual(self.dispatch(team), expected)
            if expected == "completed":
                self.assertTrue(team.registry.verified("claude", "operator"))
                self.assertTrue(team.registry.resource_verified("claude", "browser:alpha", tools["browser:alpha"]))
            else:
                self.assertEqual(self.db.executions.count_documents({"run_id": team.ctx.run_id}), 0)

    def test_operator_requires_real_observation(self):
        site = self.root / "site"
        site.mkdir()
        _ = (site / "index.html").write_text("<h1>Observation-7261</h1>")
        self.bind_browser(site, "Observation-7261")
        tools = self.cfg.tool_servers()["p"]
        policy = self.policy()
        for request, objective, wanted in (
            ("gui", "使用浏览器检查网页", "completed"),
            ("fabricated", "fabricate browser evidence", "needs_reconciliation"),
        ):
            team = Collaboration(self.db, self.cfg.context("p", request), policy)
            _ = team.submit(
                TeamRequest(
                    objective=objective,
                    resources=("browser:alpha",),
                    assignments={"operator": "claude"},
                ),
                tools,
            )
            self.assertEqual(self.dispatch(team), wanted)
            if wanted == "completed":
                self.assertIn("Observation-7261", str(team.result()))
                self.assertIn("browser_snapshot", str(team.result()))
            else:
                self.assertNotIn("worker_results", team.result())
                scheduler = Scheduler(
                    self.db, ttl=10, resource_root=self.root / "locks"
                )
                scheduler.recover()
                self.assertIsNone(scheduler.claim(team.ctx))
                follow = Collaboration(self.db, self.cfg.context("p", "follow"), policy)
                _ = follow.submit(TeamRequest(
                    objective="Inspect the browser again", resources=("browser:alpha",),
                    assignments={"operator": "claude"},
                ), tools)
                self.assertEqual(self.dispatch(follow), "completed")
                self.assertEqual(scheduler.close_uncertain(team.ctx), "cancelled")

    def test_automatic_modes_and_offline_master(self):
        with provider() as (url, _requests):
            policy = self.policy(url)
            examples = (
                ("问答", "single"),
                ("请实现完整开发任务", "pipeline"),
                ("开展多来源调研", "parallel"),
                ("安全审核", "debate"),
                ("修复这个错误", "review_repair"),
            )
            for i, (objective, mode) in enumerate(examples):
                team = self.setup_team(policy, "auto" + str(i))
                result = team.submit(TeamRequest(objective=objective), {})
                self.assertEqual(result["mode"], mode)
                if mode == "debate":
                    self.assertEqual(self.dispatch(team), "completed")
                    self.assertIn("final-review", str(team.result()))
            bad = self.setup_team(policy, "bad")
            _ = bad.submit(TeamRequest(objective="a small change with a bad patch"), {})
            self.assertEqual(self.dispatch(bad), "changes_required")
            pm = self.setup_team(policy, "pm")
            _ = pm.submit(
                TeamRequest(objective="Define acceptance", single_role="pm"), {}
            )
            self.assertEqual(self.dispatch(pm), "completed")
            self.assertIn("pm-1", str(pm.result()))
        offline = self.setup_team(self.policy(), "offline")
        _ = offline.submit(TeamRequest(objective="Inspect supplied evidence"), {})
        self.assertEqual(self.dispatch(offline), "completed")
        decision = self.setup_team(self.policy(), "blocked")
        _ = decision.submit(TeamRequest(objective="数学分析", rounds=1), {})
        self.assertEqual(self.dispatch(decision), "waiting_master")
        self.assertEqual(
            self.db.executions.count_documents({"run_id": decision.ctx.run_id}), 2
        )
        blocked = Collaboration(
            self.db,
            self.cfg.context("p", "unavailable"),
            Management(version="empty", agents={}, health_seconds=60, max_rounds=2),
        )
        self.assertEqual(
            blocked.submit(TeamRequest(objective="Explain the evidence"), {})["status"],
            "waiting_worker",
        )
        self.assertNotIn("worker_results", blocked.result())

    def test_text_only_project(self):
        raw = load_document(self.cfg.model_dump_json())
        project = document(document(raw["projects"])["p"])
        del project["source_files"]
        del project["test_file"]
        _ = (self.root / "controller.json").write_text(json.dumps(raw))
        team = self.setup_team(self.policy(), "text")
        _ = team.submit(
            TeamRequest(objective="Explain a term using supplied material"), {}
        )
        self.assertEqual(self.dispatch(team), "completed")
        self.assertIn("researcher-1", str(team.result()))
        dev = self.setup_team(self.policy(), "code")
        with self.assertRaisesRegex(ValueError, "original regression test"):
            _ = dev.submit(TeamRequest(objective="修复一个缺陷"), {})

    def test_scoped_gateway_and_policy_drift(self):
        team = self.setup_team(self.policy(), "scoped")
        req = TeamRequest(objective="Explain the project")
        _ = team.submit(req, {})
        _ = team.store.remember(0, "decisions", "first", "operator")
        _ = team.store.remember(1, "decisions", "second", "operator")
        self.assertIn("first", str(team.store.memory(1)))
        with self.assertRaises(ValueError):
            _ = team.store.memory(999)
        path = self.root / "tools.yaml"
        _ = path.write_bytes(TEAM_TOOLS.read_bytes())

        async def call():
            async with create_connected_server_and_client_session(
                gateway(team, req, {}, path)
            ) as client:
                _ = await client.list_tools()
                for forbidden in (
                    "terminal",
                    "delegate_task",
                    "browser",
                    "edit_file",
                    "update_policy",
                    "register_agent",
                ):
                    self.assertTrue((await client.call_tool(forbidden, {})).isError)
                for fake in ("request_id", "execution_id", "task_id"):
                    self.assertTrue(
                        (
                            await client.call_tool("get_task_result", {fake: "other"})
                        ).isError
                    )
                self.assertFalse(
                    (await client.call_tool("get_task_status", {})).isError
                )
                _ = path.write_text(
                    path.read_text().replace(
                        "list_agents,", "new_operation, list_agents,"
                    )
                )
                self.assertTrue((await client.call_tool("get_task_status", {})).isError)

        asyncio.run(call())
        self.assertIsNotNone(
            self.db.management_alerts.find_one({"request_id": "scoped"})
        )

    def test_project_budget_for_team_and_master(self):
        with provider() as (url, calls):
            team = self.setup_team(self.policy(url), "budget")
            _ = team.budget.configure(ProjectLimits(daily_calls=0))
            with self.assertRaisesRegex(ProjectLimitReached, "daily_calls"):
                _ = team.manager.decide(team.ctx.run_id, "internal", {}, Proposal)
            self.assertFalse(calls)
            req = TeamRequest(
                objective="Explain a term", kind="question", mode="single"
            )
            _ = team.submit(req, {})
            self.assertEqual(self.dispatch(team), "waiting_budget")
            self.assertEqual(team.status()["limit"], "daily_calls")
            self.assertEqual(
                self.db.executions.count_documents({"run_id": team.ctx.run_id}), 0
            )
            _ = team.budget.configure(ProjectLimits(daily_calls=2, daily_events=3))
            _ = team.manager.decide(team.ctx.run_id, "internal", {}, Proposal)
            self.assertEqual(len(calls), 1)
            scheduler = Scheduler(
                self.db, capacity=1, ttl=10, resource_root=self.root / "locks"
            )
            self.assertEqual(scheduler.control(team.ctx, "resume"), "queued")
            self.assertEqual(self.dispatch(team), "waiting_budget")
            self.assertEqual(team.result()["limit"], "daily_events")
            self.assertEqual(
                self.db.executions.count_documents(
                    {"run_id": team.ctx.run_id, "state": "finished"}
                ),
                1,
            )
            _ = team.budget.configure(ProjectLimits(daily_calls=2, daily_events=4))
            self.assertEqual(scheduler.control(team.ctx, "resume"), "queued")
            self.assertEqual(self.dispatch(team), "completed")
            self.assertEqual(team.budget.status()["calls"], 2)
            before = team.budget.status()["events"]
            _ = team.submit(req, {})
            _ = team.result()
            self.assertEqual(team.budget.status()["events"], before)

    def test_shared_budget_and_rate_limit(self):
        for status in (200, 429):
            with (
                self.subTest(status=status),
                provider(status) as (url, calls),
                provider() as (other, backup),
            ):
                primary = {
                    "provider": "local",
                    "model": "local",
                    "auth": "local",
                    "endpoint": url,
                    "quota_group": "shared" + str(status),
                    "classes": ["internal"],
                    "max_calls": 1,
                }
                pol = Management.model_validate(
                    {
                        "version": "q" + str(status),
                        "agents": {},
                        "primary": "p",
                        "approved_fallback": "b",
                        "profiles": {"p": primary, "b": {**primary, "endpoint": other}},
                    }
                )
                manager = ModelManager(self.db, pol)
                if status == 200:
                    self.assertEqual(
                        manager.decide("initial", "internal", {}, Proposal).mode,
                        "single",
                    )
                with self.assertRaises(WaitingMaster):
                    _ = manager.decide("waiting", "internal", {}, Proposal)
                self.assertEqual(len(calls), 1)
                self.assertFalse(backup)

    def test_installed_hermes_and_request_bound_mcp(self):
        with provider() as (url, calls):
            policy = self.policy(url)
            hermes = os.environ.get("AIOS_HERMES_EXECUTABLE")
            if hermes:
                policy = policy.model_copy(update={"hermes_executable": Path(hermes)})
            team = self.setup_team(policy, "hermes")
            _ = (self.root / "policy.json").write_text(policy.model_dump_json())
            _ = (self.root / "task.json").write_text(
                TeamRequest(objective="What does this project do?").model_dump_json()
            )
            uri = (
                "mongodb://controller:"
                + quote(self.password, safe="")
                + "@"
                + self.uri.removeprefix("mongodb://")
                + DB
                + "?authSource="
                + DB
            )
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "tools.team",
                    "--config",
                    str(self.root / "controller.json"),
                    "--policy",
                    str(self.root / "policy.json"),
                    "--project",
                    "p",
                    "--request",
                    "hermes",
                    "hermes",
                    "--task-file",
                    str(self.root / "task.json"),
                ],
                env={**os.environ, "AIOS_MONGO_URI": uri},
                capture_output=True,
                text=True,
                timeout=100,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(load_document(proc.stdout)["status"], "queued")
            self.assertEqual(len(calls), 2)
            self.assertEqual(self.dispatch(team), "completed")
