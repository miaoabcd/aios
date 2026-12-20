"""Authenticated CLI, cross-process ownership and scheduler recovery checks."""

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch
from urllib.parse import quote

from core.documents import Document, document, load_document, string_field
from core.locks import ResourceBusy
from core.project_budget import ProjectBudget, ProjectLimits
from core.project_models import ProjectModels
from core.project_workers import ProjectWorkers
from core.resources import use_resource
from core.team_policy import Management
from tests.gui import chrome_executable
from tests.mongo_recovery import DB, AuthenticatedMongoTestCase
from tests.workspace import override
from tools.local_tasks import Config
from workflows.scheduling import Scheduler
from workflows.verification import RecoveryError, VerifierError


class LocalSchedulerTests(AuthenticatedMongoTestCase):
    @property
    def project(self) -> str:
        return self._testMethodName

    @property
    def config_file(self) -> Path:
        return self.root / "controller.json"

    @property
    def config(self) -> Config:
        return Config.model_validate_json(self.config_file.read_bytes())

    @override
    def setUp(self) -> None:
        for folder in ("bin", "project", "codex", "claude", "logs"):
            (self.root / folder).mkdir()
        _ = (self.root / "project/calc.py").write_text("def value(): return 0\n")
        _ = (self.root / "project/test_calc.py").write_text(
            "import unittest\nfrom calc import value\nclass Test(unittest.TestCase):\n def test_value(self): self.assertEqual(value(), 1)\n"
        )
        bins = self.root / "bin"
        for engine in ("codex", "claude"):
            program = bins / engine
            body = """\
                import json, sys, time
                from pathlib import Path
                from uuid import uuid4
                engine = Path(sys.argv[0]).name
                managed = "--ephemeral" not in sys.argv and "--no-session-persistence" not in sys.argv
                identity = {}
                if managed:
                    note = Path.home() / "conversation.json"
                    if note.exists():
                        previous = json.loads(note.read_text())
                        assert previous["cwd"] == str(Path.cwd())
                        sid = previous["id"]
                        assert sys.argv[sys.argv.index("resume" if engine == "codex" else "--resume") + 1] == sid
                    else:
                        sid = str(uuid4())
                        note.write_text(json.dumps({"id": sid, "cwd": str(Path.cwd())}))
                    if engine == "codex":
                        print(json.dumps(dict(type="thread.started", thread_id=sid)))
                    else:
                        identity["session_id"] = sid
                if engine == "codex":
                    Path("calc.py").write_text("def value(): return 1\\n")
                    (Path.home() / "started").touch()
                    if (Path.home() / "slow").exists():
                        time.sleep(3)
                    print(json.dumps(dict(type="item.completed", item=dict(type="agent_message", text="fixed"))))
                    print(json.dumps(dict(type="turn.completed")))
                else:
                    print(json.dumps(dict(type="result", subtype="success", is_error=False, result="reviewed", **identity)))
            """
            _ = program.write_text(f"#!{sys.executable}\n" + dedent(body))
            program.chmod(0o700)
        _ = self.config_file.write_text(
            json.dumps(
                {
                    "projects": {
                        self.project: {
                            "project_id": self.project,
                            "project": str(self.root / "project"),
                            "source_files": ["calc.py"],
                            "test_file": "test_calc.py",
                            "worker_path": str(bins),
                            "artifact_root": str(self.root / "logs"),
                        }
                    },
                    "workers": {
                        name: {
                            "engine": name,
                            "home": str(self.root / name),
                            "roles": [role],
                        }
                        for name, role in (
                            ("codex", "engineer"),
                            ("claude", "reviewer"),
                        )
                    },
                    "resource_root": str(self.root / "resource-locks"),
                    "capacity": 2,
                    "lease_seconds": 4,
                    "timeout": 12,
                }
            )
        )

    def cli(self, *args: str) -> Document:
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
                "tools.local_tasks",
                "--config",
                str(self.config_file),
                "--project",
                self.project,
                *args,
            ],
            env={**os.environ, "AIOS_MONGO_URI": uri},
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return load_document(proc.stdout)

    def submit(self, name: str, *args: str) -> str:
        return string_field(
            self.cli("submit", "--task", "Fix value", "--request", name, *args),
            "run_id",
        )

    def test_verified_bot_transport_and_redelivery(self):
        from core.control import Access
        from tests.control_runtime import platform
        from tools.local_tasks import Arguments, execute
        from tools.telegram_bot import Bot, Gateway

        chat = 2881
        actor = {"principal": f"telegram-{chat}", "projects": [self.project]}
        access = Access.model_validate(
            {"tokens": {}, "bot_id": 556, "telegram": {str(chat): actor}}
        )
        cfg = self.config.model_copy(update={"principal_id": actor["principal"]})
        policy = Management.model_validate({"version": "bot", "agents": {}})

        def message(n: int, command: str) -> Document:
            return {
                "update_id": n,
                "message": {
                    "text": command,
                    "chat": {"id": chat, "type": "private"},
                    "from": {"id": chat, "is_bot": False},
                    "message_id": n,
                },
            }

        with platform() as (origin, _, calls):
            gateway = Gateway(self.db, cfg, policy, access, Bot("fixture", origin))
            submit = message(1, "/json /fix repair calculation")
            gateway.message(submit)
            gateway.message(submit)
            self.assertEqual(
                [c["method"] for c in calls], ["sendMessage", "sendMessageDraft"]
            )
            gateway.refresh()
            self.assertEqual(calls[-1]["method"], "editMessageText")
            self.assertEqual(calls[-1]["message_id"], 1)
            run = cfg.context(self.project, f"tg-556-{chat}-1").run_id
            outcome = execute(
                self.db, cfg, Arguments(action="run", project=self.project, run_id=run)
            )
            self.assertEqual(outcome["status"], "review_received")
            gateway.refresh()
            gateway.refresh()
            self.assertEqual([c["method"] for c in calls].count("sendDocument"), 1)
            self.assertEqual(str(calls[-1]["chat_id"]), str(chat))
            report = load_document(string_field(calls[-1], "document"))
            self.assertEqual(report["run_id"], run)
            self.assertIn("return 1", string_field(report, "patch"))
            self.assertEqual(
                load_document(string_field(calls[-1], "reply_parameters")),
                {"message_id": 1},
            )
            gateway.message(message(2, "/fix cancel this"))
            run2 = cfg.context(self.project, f"tg-556-{chat}-2").run_id
            gateway.message(message(3, "/stop " + run2))
            gateway.refresh()
            self.assertIn("已取消", string_field(calls[-1], "text"))
            self.assertEqual([c["method"] for c in calls].count("sendDocument"), 1)
            gateway.message(message(4, "/fix verifier failure"))
            with patch(
                "tools.telegram_reply.LocalPlanSubmission.get_task_result",
                side_effect=VerifierError(self.root / "TEST_ONLY"),
            ):
                gateway.refresh()
            self.assertIn("暂缓交付", string_field(calls[-1], "text"))
            self.assertNotIn("TEST_ONLY", str(calls))
            self.assertEqual([c["method"] for c in calls].count("sendDocument"), 1)
            # Force an unavailable worker through the same admitted configuration path.
            missing = cfg.model_copy(update={"workers": {}})
            offline = Gateway(self.db, missing, policy, access, Bot("fixture", origin))
            offline.message(message(6, "/fix unavailable"))
            offline.refresh()
            self.assertIn("未注册", string_field(calls[-1], "text"))
            self.assertEqual([c["method"] for c in calls].count("sendDocument"), 1)

    def test_fixed_plan_rechecks_project_data_class_before_worker_and_resumes(self):
        ctx = self.config.context(self.project, "fixed-policy")
        budget = ProjectBudget(self.db, ctx.project_id, ctx.project, ctx.artifact_root)
        run = self.submit("fixed-policy")
        policy = Management.model_validate({"version": "fixture", "agents": {}})
        ProjectModels(profiles=None, data_classes=frozenset({"public"})).save(self.db, budget.key, policy)
        self.assertEqual(self.cli("run", run)["status"], "waiting_policy")
        self.assertEqual(self.cli("status", run)["status"], "waiting_policy")
        self.assertIsNone(self.db.executions.find_one({"run_id": run}))
        ProjectModels(profiles=None, data_classes=None).save(self.db, budget.key, policy)
        self.assertEqual(self.cli("resume", run)["status"], "review_received")

    def test_fixed_plan_stops_before_review_and_resumes(self):
        ctx = self.config.context(self.project, "budget")
        budget = ProjectBudget(self.db, ctx.project_id, ctx.project, ctx.artifact_root)
        _ = budget.configure(ProjectLimits(daily_calls=1))
        run = self.submit("budget")
        self.assertEqual(self.cli("run", run)["status"], "waiting_budget")
        self.assertEqual(self.cli("status", run)["limit"], "daily_calls")
        self.assertEqual(budget.status()["calls"], 1)
        self.assertIsNone(self.db.executions.find_one({"_id": f"{run}/review"}))
        _ = budget.configure(ProjectLimits(daily_calls=2))
        self.assertEqual(self.cli("resume", run)["status"], "review_received")
        self.assertEqual(budget.status()["calls"], 2)
        stopped = self.submit("budget-cancel")
        self.assertEqual(self.cli("run", stopped)["status"], "waiting_budget")
        self.assertEqual(self.cli("cancel", stopped)["status"], "cancelled")
        self.assertEqual(self.cli("status", stopped)["scheduler"], "done")
        _ = (ctx.project / "calc.py").write_text("def value(): return 1\n")
        clean = self.submit("clean")
        self.assertEqual(
            self.cli("run", clean)["status"], "baseline_failed_to_reproduce"
        )
        self.assertEqual(budget.status()["calls"], 2)

    def test_project_skill_reaches_fixed_engineer_and_reviewer(self):
        from core.project_skills import Package, ProjectSkills

        ctx = self.config.context(self.project, "fixed-skills")
        key = ProjectWorkers.key(self.project, ctx.project)
        _ = self.db.project_workers.insert_one({"_id": key, "workers": {
            "codex": {"model": "write-model", "effort": "high"},
            "claude": {"model": "review-model", "effort": "low"},
        }})
        package = Package.read(
            b"---\nname: repo-style\ndescription: Project conventions\n---\nUse stable labels.\n",
            archive=False,
        )
        _ = ProjectSkills(self.project, ctx.project, ctx.artifact_root).install(
            package, "fixture"
        )
        checks = dedent("""
            assert "Use stable labels." in sys.stdin.read()
            assert Path("/opt/project-skills/repo-style/SKILL.md").is_file()
            engine = Path(sys.argv[0]).name
            if engine == "codex":
                assert sys.argv[sys.argv.index("--model") + 1] == "write-model"
                assert 'model_reasoning_effort="high"' in sys.argv
            else:
                assert sys.argv[sys.argv.index("--model") + 1] == "review-model"
                assert sys.argv[sys.argv.index("--effort") + 1] == "low"
        """).strip()
        for engine in ("codex", "claude"):
            executable = self.root / "bin" / engine
            original = executable.read_text()
            _ = executable.write_text(original.replace("engine = Path(sys.argv[0]).name", checks))
        run = self.submit("fixed-skills")
        _ = self.db.project_workers.update_one({"_id": key}, {"$set": {"workers": {}}})
        self.assertEqual(self.cli("work", "--once")["run_id"], run)
        self.assertEqual(self.cli("run", run)["status"], "review_received")

    def test_cli_priority_dependencies_and_results(self):
        first = self.submit("first", "--priority", "-5")
        second = self.submit("second", "--priority", "8")
        third = self.submit(
            "third",
            "--priority",
            "95",
            "--depends-on",
            first,
            "--resource",
            "desktop:10",
        )
        self.assertEqual(self.cli("work", "--once")["run_id"], second)
        self.assertEqual(self.cli("work", "--once")["run_id"], first)
        self.assertEqual(self.cli("work", "--once")["run_id"], third)
        self.assertEqual(self.cli("run", first)["status"], "review_received")
        self.assertIn("return 1", string_field(self.cli("result", first), "patch"))
        self.assertEqual(self.cli("status", first)["scheduler"], "done")
        self.assertEqual(self.cli("work", "--once")["status"], "idle")
        stopped = self.submit("cancel")
        self.assertEqual(self.cli("cancel", stopped)["status"], "cancelled")
        self.assertEqual(self.cli("result", stopped)["status"], "cancelled")

    def test_terminal_predecessor_closes_dependent_without_running_workers(self):
        first = self.submit("first")
        second = self.submit("second", "--depends-on", first)
        third = self.submit("third", "--depends-on", second)
        self.assertEqual(self.cli("run", second)["status"], "queued")
        self.assertEqual(self.cli("cancel", first)["status"], "cancelled")
        for child, parent in ((second, first), (third, second)):
            self.assertEqual(self.cli("run", child)["status"], "dependency_failed")
            self.assertEqual(self.cli("status", child)["scheduler"], "done")
            self.assertEqual(self.cli("result", child)["failed_dependency"], parent)
            self.assertIsNone(self.db.executions.find_one({"run_id": child}))

    def test_scheduled_engineer_uses_bound_browser(self):
        site = self.root / "site"
        site.mkdir()
        _ = (site / "index.html").write_text(
            "<title>Bound browser</title><h1>Scheduled tool is working</h1>"
        )
        raw = load_document(self.config_file.read_bytes())
        raw["project_tools"] = {
            self.project: {
                "browser:alpha": {
                    "root": str(self.root / "profiles"),
                    "chrome": str(chrome_executable()),
                    "site": str(site),
                }
            }
        }
        raw["timeout"] = 30
        _ = self.config_file.write_text(json.dumps(raw))
        program = self.root / "bin/codex"
        with program.open("a") as code:
            _ = code.write(
                dedent("""
                import asyncio
                from mcp import ClientSession, StdioServerParameters
                from mcp.client.stdio import stdio_client
                settings = {}
                for option in sys.argv:
                    if option.startswith("mcp_servers.browser-alpha."):
                        name, value = option.removeprefix("mcp_servers.browser-alpha.").split("=", 1)
                        settings[name] = json.loads(value)
                assert settings.pop("tools.browser_navigate.approval_mode") == "approve"
                params = StdioServerParameters(command=settings["command"], args=settings["args"],
                    env={k[4:]:v for k,v in settings.items() if k.startswith("env.")})
                async def check():
                    async with stdio_client(params) as pipes, ClientSession(*pipes) as client:
                        await client.initialize()
                        reply = await client.call_tool("browser_navigate", {"url":"http://127.0.0.1:8787/"})
                        assert not reply.isError, reply
                        snapshot = await client.call_tool("browser_snapshot", {})
                        assert "Scheduled tool is working" in str(snapshot), snapshot
                asyncio.run(check())
                (Path.home() / "browser-used").touch()
            """)
            )
        run_id = self.submit("with-browser", "--resource", "browser:alpha")
        self.assertEqual(self.cli("run", run_id)["status"], "review_received")
        self.assertTrue((self.root / "codex/browser-used").exists())

    def test_live_resource_and_task_bound_client(self):
        run_id = self.submit("desktop-job", "--resource", "desktop:18")
        resource_root = self.config.resource_root
        with use_resource(resource_root, "desktop:18", None):
            self.assertEqual(self.cli("run", run_id)["status"], "queued")
        (self.root / "codex/slow").touch()
        with ThreadPoolExecutor(max_workers=1) as pool:
            done = pool.submit(self.cli, "run", run_id)
            deadline = time.monotonic() + 10
            while (
                not (self.root / "codex/started").exists()
                and time.monotonic() < deadline
            ):
                time.sleep(0.05)
            with (
                self.assertRaises(ResourceBusy),
                use_resource(resource_root, "desktop:18", None),
            ):
                pass
            with use_resource(resource_root, "desktop:18", run_id) as validate:
                validate()
                self.assertEqual(done.result()["status"], "review_received")
                with self.assertRaises((ValueError, FileNotFoundError)):
                    validate()

    def test_pause_and_resume_at_stage_boundary(self):
        run_id = self.submit("slow")
        (self.root / "codex/slow").touch()
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(self.cli, "run", run_id)
            deadline = time.monotonic() + 8
            while (
                not (self.root / "codex/started").exists()
                and time.monotonic() < deadline
            ):
                time.sleep(0.05)
            self.assertTrue((self.root / "codex/started").exists())
            self.assertEqual(self.cli("run", run_id)["status"], "running")
            self.assertEqual(self.cli("pause", run_id)["status"], "pause_requested")
            self.assertEqual(result.result()["status"], "paused")
        self.assertEqual(self.db.executions.count_documents({"run_id": run_id}), 1)
        self.assertEqual(self.cli("resume", run_id)["status"], "review_received")
        self.assertEqual(self.db.executions.count_documents({"run_id": run_id}), 2)

    def test_native_session_resume_in_new_controllers(self):
        for request in ("new", "continued"):
            run_id = self.submit(request, "--reuse-sessions")
            self.assertEqual(self.cli("run", run_id)["status"], "review_received")
        rows = list(self.db.sessions.find({"project_id": self.project}))
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({r["vendor_id"] for r in rows}), 2)
        self.assertEqual(len({r["workspace"] for r in rows}), 2)
        self.assertIn(str(rows[0]["vendor_id"]), json.dumps(self.cli("sessions")))

    def test_scheduled_resource_exclusion_across_projects(self):
        other = self.project + "-other"
        raw = load_document(self.config_file.read_bytes())
        projects = document(raw["projects"])
        projects[other] = {**document(projects[self.project]), "project_id": other}
        _ = self.config_file.write_text(json.dumps(raw))
        run_a = self.submit(
            "a", "--resource", "desktop:17", "--resource", "browser:shared"
        )
        run_b = string_field(
            self.cli(
                "--project",
                other,
                "submit",
                "--request",
                "b",
                "--task",
                "Fix value",
                "--resource",
                "browser:shared",
            ),
            "run_id",
        )
        run_c = string_field(
            self.cli(
                "--project",
                other,
                "submit",
                "--request",
                "c",
                "--task",
                "Fix value",
                "--resource",
                "desktop:18",
            ),
            "run_id",
        )
        scheduler = Scheduler(self.db, capacity=2, ttl=15)

        def claim(project: str, run_id: str):
            context, _ = self.config.lookup(self.db, project, run_id)
            return scheduler.claim(context)

        first = claim(self.project, run_a)
        if first is None:
            self.fail("First project did not acquire its resources")
        self.assertIsNone(claim(other, run_b))
        parallel = claim(other, run_c)
        if parallel is None:
            self.fail("Independent tasks should run concurrently")
        scheduler.release(first)
        scheduler.release(parallel)
        final = claim(other, run_b)
        if final is None:
            self.fail("Released resources should be available")
        scheduler.release(final)

    def test_uncertain_shared_state_stays_exclusive_until_closed(self):
        scheduler = Scheduler(self.db, capacity=2, ttl=15, resource_root=self.root / "locks")
        for kind, args in (("session", ("--reuse-sessions",)), ("desktop", ("--resource", "desktop:17"))):
            first = self.submit(kind, *args)
            ctx, _ = self.config.lookup(self.db, self.project, first)
            with patch("workflows.scheduling.MongoFixWorkflow.resume", side_effect=RecoveryError("uncertain")):
                self.assertEqual(scheduler.run(ctx, self.config.registry(), timeout=10), "needs_reconciliation")
            second = self.submit(kind + "-next", *args)
            other, _ = self.config.lookup(self.db, self.project, second)
            self.assertIsNone(scheduler.claim(other))
            self.assertEqual(scheduler.close_uncertain(ctx), "cancelled")
            lease = scheduler.claim(other)
            if lease is None:
                self.fail("Closing a confirmed stop must release the resource")
            scheduler.release(lease)

    def test_concurrent_claim_and_expired_writer(self):
        first = self.submit("lease", "--resource", "browser:fixture")
        ctx, _ = self.config.lookup(self.db, self.project, first)
        scheduler = Scheduler(self.db, capacity=2, ttl=4)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(scheduler.claim, (ctx, ctx)))
        winners = [lease for lease in results if lease is not None]
        self.assertEqual(len(winners), 1)
        lease = winners[0]
        for collection, update in (
            (self.db.scheduler, {"_id": "local"}),
            (self.db.workflow_runs, {"_id": first}),
        ):
            name = (
                "active." + first + ".until"
                if collection.name == "scheduler"
                else "queue.until"
            )
            _ = collection.update_one(update, {"$set": {name: 0}})
        with self.assertRaises(RecoveryError):
            lease.check(boundary=True)
        scheduler.recover()
        second = scheduler.claim(ctx)
        self.assertIsNotNone(second)
        if second is None:
            self.fail("Failed to reclaim idle task")
        self.assertGreater(second.reservation.fence, lease.reservation.fence)
        self.assertEqual(
            self.db.workflow_runs.update_one(
                lease.run_filter(), {"$set": {"queue.outcome": "late"}}
            ).matched_count,
            0,
        )
        _ = self.db.executions.insert_one(
            {
                "_id": first + "/prepare",
                "run_id": first,
                "stage": "prepare",
                "state": "started",
                **second.stage_fields(),
            }
        )
        _ = self.db.scheduler.update_one(
            {"_id": "local"}, {"$set": {"active." + first + ".until": 0}}
        )
        scheduler.recover()
        row = self.db.workflow_runs.find_one({"_id": first})
        self.assertEqual(
            document((row or {})["queue"])["state"], "needs_reconciliation"
        )
        self.assertIsNone(scheduler.claim(ctx))
        # A lost controller still excludes its resources, but it must not
        # subtract from the two execution slots on unrelated projects.
        raw = load_document(self.config_file.read_bytes())
        projects = document(raw["projects"])
        for other in ("free-a", "free-b"):
            projects[other] = {**document(projects[self.project]), "project_id": other}
        _ = self.config_file.write_text(json.dumps(raw))
        scheduler.recover()
        for other, resource in (("free-a", "fixture"), ("free-a", "one"), ("free-b", "two")):
            run = self.cli("--project", other, "submit", "--request", resource,
                           "--task", "Fix value", "--resource", "browser:" + resource)
            context, _ = self.config.lookup(self.db, other, string_field(run, "run_id"))
            attempt = scheduler.claim(context)
            if resource == "fixture":
                self.assertIsNone(attempt)
            else:
                self.assertIsNotNone(attempt)
        # This private test created a synthetic claim and launched no process.
        self.assertEqual(
            self.cli("close-uncertain", first, "--confirmed-stopped")["status"],
            "cancelled",
        )
        self.assertEqual(self.cli("result", first)["status"], "cancelled")
