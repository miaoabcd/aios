"""Offline subscription acceptance with disposable credentials and a real Linux sandbox."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from textwrap import dedent
from unittest.mock import patch

from core import antigravity as ag
from core.agent_registry import Registry
from core.emergency import epoch
from core.native_login import WorkerLoginRequired
from core.project_management import Change, Changes, edit_project
from core.project_workers import ProjectWorkers, worker_choices
from core.team_policy import Agent, Management
from tests.control_runtime import ManagementFixture
from tests.mongo_recovery import AuthenticatedMongoTestCase
from workers._process import CommandOutput
from workers.antigravity import parse_reply
from workers.native_runtime import native_runtime, subscription_available
from workers.team_turn import run_turn


class GeminiConfigurationTests(ManagementFixture):
    def test_subscription_transport_only_binds_the_fixed_hosts(self):
        from workers.native_runtime import agy_transport

        args: list[str] = []
        with ExitStack() as stack, patch("workers.native_runtime._bind_origin") as bind:
            runner = agy_transport(stack, self.root, args, 25)
            self.assertEqual(
                [call.args[4:] for call in bind.call_args_list],
                [(host, 443, False, 25) for host in ag.HOSTS],
            )
            self.assertEqual(runner[runner.index("sites")+1:], [*(h+":443" for h in ag.HOSTS), "--", "/opt/agy"])

    def test_gemini_only_uses_approved_subscription_transport(self):
        agent = Agent.model_validate(
            {"engine": "gemini", "home": self.root / "worker", "roles": ["researcher"]}
        )
        self.assertEqual(agent.executable, "agy")
        for origin in ("http://127.0.0.1:12345", "https://example.com"):
            with self.assertRaises(ValueError):
                _ = Agent.model_validate({**agent.model_dump(), "model_origin": origin})
        with self.assertRaises(ValueError):
            _ = Agent.model_validate({**agent.model_dump(), "roles": ["operator"]})

    def test_management_edits_use_the_same_model_and_effort_matrix(self):
        ctl = self.control()
        worker = Agent.model_validate(
            {
                "engine": "gemini",
                "model_origin": ag.ORIGIN,
                "home": self.root / "gemini",
                "roles": ["researcher"],
                "models": ["gemini-4-carbon", "gemini-4-hydrogen"],
            }
        )
        ctl.policy.agents["gemini-a"] = worker
        ctx = ctl.context("p")
        key = ProjectWorkers.key("p", ctx.project)
        empty = ProjectWorkers.load(self.db, "p", ctx.project)
        self.assertEqual(empty.effective("gemini-a", worker).model, "gemini-4-carbon")
        self.assertEqual(empty.effective("gemini-a", worker).effort, "medium")

        def edit(model: str) -> str:
            decision = Changes(
                changes=[
                    Change(field="model", value=model),
                    Change(field="effort", value="xhigh"),
                ]
            )
            with patch("core.model_manager.ModelManager.decide", return_value=decision):
                return edit_project(
                    ctl,
                    "p",
                    "worker gemini-a choose a model",
                    "check",
                    workspace=key,
                    started=epoch(),
                )

        with self.assertRaises(ValueError):
            _ = edit("gemini-4-carbon")
        self.assertEqual(ProjectWorkers.load(self.db, "p", ctx.project), empty)
        self.assertIn("xhigh", edit("gemini-4-hydrogen"))
        saved = ProjectWorkers.load(self.db, "p", ctx.project)
        self.assertEqual(saved.model_for("gemini-a"), "gemini-4-hydrogen")
        self.assertEqual(saved.effort_for("gemini-a"), "xhigh")
        self.assertIsNone(saved.model_for("worker"))


class GeminiTests(AuthenticatedMongoTestCase):
    def test_subscription_workers(self):
        owner = self.root / "owner"
        work = self.root / "job"
        work.mkdir()
        _ = (work / "private").write_text("must not be mounted")
        for key in ag.LOGIN_FILES:
            f = owner / key
            f.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            f.touch(mode=0o600)
            if not key.endswith("-session"):
                _ = f.write_text("synthetic")
        token = owner / ag.LOGIN_FILES[1]
        _ = (token.parent / "settings.json").write_text("do not inherit")
        self.bin_dir.mkdir()
        cli = self.bin_dir / "agy"
        _ = cli.write_text(
            dedent("""\
            #!/usr/bin/python3
            import json,os,sys,socket
            from pathlib import Path
            if "--version" in sys.argv:
                print("1.6.0");sys.exit()
            assert "--no-server" in sys.argv and "--disable-slash-commands" in sys.argv
            assert "--dangerously-skip-permissions" not in sys.argv
            assert not Path("private").exists()
            assert "AIOS_AGY_LOGIN_HOME" not in os.environ
            d=Path.home()/".gemini/antigravity-cli"
            assert not (d/"settings.json").exists()
            token=d/"antigravity-oauth-token-unified"
            assert token.read_text()=="synthetic"
            assert not os.access(token,os.W_OK)
            assert not (d/"session-data").exists()
            (d/"session-data").write_text("worker")
            deny=json.loads(sys.argv[sys.argv.index("--settings")+1])["permissions"]["deny"]
            assert all(k+"(*)" in deny for k in ("command","read_file","write_file","read_url","execute_url","unsandboxed","mcp"))
            with socket.create_connection(("127.0.0.1",8788),timeout=3) as stream:
                stream.sendall(b"CONNECT outside.invalid:443 HTTP/1.1\\r\\n\\r\\n")
                assert b"403" in stream.recv(512)
            request=json.loads(sys.stdin.read())
            assert request["event"]=="user"
            model=sys.argv[sys.argv.index("--model")+1]
            body=request["message"]["content"]
            if body.startswith("Capability probe "):
                reply=json.dumps({"nonce":json.loads(body.removeprefix("Capability probe "))["nonce"],"answer":"A"})
                reply="```json\\n"+reply+"\\n```"
            else:
                assert body=="/login\\n第二行" and body not in sys.argv
                reply=model
            print(json.dumps({"event":"init","init":{"model":model}}))
            print(json.dumps({"event":"result","result":{"status":"SUCCESS","response":reply}}))
        """)
        )
        cli.chmod(0o700)
        policy = Management.model_validate(
            {
                "version": "trial",
                "agents": {
                    k: {
                        "engine": "gemini",
                        "model_origin": ag.ORIGIN,
                        "home": str(self.root / k),
                        "roles": ["researcher"],
                        "models": ["gemini-4-neon", "gemini-4-carbon"],
                    }
                    for k in ("g1", "g2")
                },
            }
        )
        for agent in policy.agents.values():
            agent.home.mkdir()
        pool = ProjectWorkers.model_validate(
            {
                "workers": {
                    "g1": {"model": "gemini-4-neon", "effort": "xhigh"},
                    "g2": {"model": "gemini-4-carbon", "effort": "low"},
                }
            }
        )
        pool.save(self.db, "trial", work, policy)
        self.assertEqual(ProjectWorkers.load(self.db, "trial", work), pool)
        self.assertIsNone(ProjectWorkers.load(self.db, "other", work).workers)
        first = policy.agents["g1"]
        self.assertEqual(worker_choices(first)["default_model"], "gemini-4-neon")
        self.assertFalse(pool.allows_model("g1", first, "gemini-4-carbon"))
        for model, level in (
            ("gemini-4-carbon", "xhigh"),
            ("gemini-4-neon", "minimal"),
            ("gemini-4-hydrogen", "medium"),
            ("gemini-4-neon-high", "low"),
        ):
            with self.assertRaises(ValueError):
                ProjectWorkers.model_validate(
                    {"workers": {"g1": {"model": model, "effort": level}}}
                ).save(self.db, "trial", work, policy)
        path = str(self.bin_dir)
        registry = Registry(self.db, policy, path, roster=pool)
        logs = self.root / "logs"

        def task(k: str) -> str | None:
            with registry.allocate(k, "researcher", "public") as worker:
                return run_turn(
                    worker,
                    "/login\n第二行",
                    work,
                    logs,
                    path,
                    12,
                    pool.model_for(k),
                    effort=pool.effort_for(k),
                ).text

        with patch.dict(
            os.environ, {"AIOS_AGY_LOGIN_HOME": str(owner), "AIOS_WORKER_PATH": path}
        ):
            self.assertTrue(registry.eligible("g1", "researcher", "public"))
            self.assertFalse(registry.eligible("g2", "researcher", "restricted"))
            self.assertEqual(
                registry.probe("g1", "researcher", logs)["health"], "ready"
            )
            with ThreadPoolExecutor(max_workers=2) as executor:
                self.assertEqual(
                    list(executor.map(task, ("g1", "g2"))),
                    ["gemini-4-neon-xhigh", "gemini-4-carbon-low"],
                )
            self.assertFalse(any(first.home.iterdir()))
            self.assertEqual(token.read_text(), "synthetic")
            with (
                self.assertRaises(ValueError),
                native_runtime(first, work, path, None, 10, writable=True),
            ):
                self.fail("unexpected writable runtime")
            forged = self.root / "untrusted"
            forged.mkdir()
            (forged / "agy").symlink_to("/usr/bin/false")
            self.assertFalse(subscription_available(first, str(forged)))
            token.chmod(0o644)
            self.assertFalse(registry.eligible("g1", "researcher", "public"))
            with (
                self.assertRaises(WorkerLoginRequired),
                native_runtime(first, work, path, None, 10),
            ):
                self.fail("unexpected credential mount")

    def test_stream_requires_single_success_for_requested_model(self):
        path = self.root / "output"
        out = CommandOutput(0, path, self.root / "stderr")
        init = '{"event":"init","init":{"model":"expected"}}\n'
        result = '{"event":"result","result":{"status":"SUCCESS","response":"ok"}}\n'
        for raw in (
            result,
            init,
            init + result * 2,
            init + "bad",
            init.replace("expected", "other") + result,
            init + result.replace("SUCCESS", "ERROR"),
        ):
            _ = path.write_text(raw)
            self.assertEqual(parse_reply(out, "expected").status, "invalid_output")
        _ = path.write_text(
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "status": "ERROR",
                        "num_turns": 0,
                        "error": "authentication failed or timed out",
                    },
                }
            )
        )
        with self.assertRaises(WorkerLoginRequired):
            _ = parse_reply(out, "expected")
