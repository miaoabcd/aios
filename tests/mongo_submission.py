"""Submit plans through independent MCP processes against a private authenticated mongod."""

import asyncio
import json
import subprocess
import sys
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from typing import TypedDict
from urllib.parse import quote

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from core.documents import Document, document, load_document, string_field
from core.project_workers import ProjectWorkers
from tests.mongo_recovery import DB, AuthenticatedMongoTestCase
from tests.workspace import override
from tools.telegram_ingress import TelegramRoutes, receive_update
from workflows.mongo_recovery import MongoFixWorkflow, RecoveryError
from workflows.pipeline import LocalWorker
from workflows.plans import LocalPlanSubmission, RequestContext

ROOT = Path(__file__).resolve().parents[1]


class _PlanInput(TypedDict):
    project_id: str
    objective: str
    tasks: list[Document]


def example_plan() -> _PlanInput:
    return {"project_id": "sample", "objective": "Fix signed subtraction", "tasks": [
        {"id": "fix", "role": "engineer", "objective": "Preserve the test", "depends_on": []},
        {"id": "check", "role": "reviewer", "objective": "Inspect the patch", "depends_on": ["fix"]},
    ]}


class SubmissionTests(AuthenticatedMongoTestCase):
    @override
    def setUp(self) -> None:
        for name in ("codex", "claude"):
            executable = self.root / name
            _ = executable.write_text("#!/bin/sh\ntouch " + str(self.root / "started") + "\n")
            executable.chmod(0o700)
        _ = self.context.write_text(json.dumps(self.binding))

    @property
    def binding(self) -> Document:
        return {"request_id": self._testMethodName, "principal_id": "local", "project_id": "sample",
                "project": str(self.root), "source_files": ["calculator.py"],
                "test_file": "test_calculator.py", "worker_path": str(self.root)}

    @property
    def context(self) -> Path:
        return self.root / "context.json"

    def mongo_uri(self, read_only: bool = False) -> str:
        host = self.uri.removeprefix("mongodb://")
        username, password = ("reader", self.reader_password) if read_only else ("controller", self.password)
        return f"mongodb://{username}:{quote(password, safe='')}@{host}{DB}?authSource={DB}"

    @asynccontextmanager
    async def gateway(self, *, read_only: bool = False, telegram_request: str | None = None,
                      register_workers: bool = True):
        binding = (["--request-context", str(self.context)] if telegram_request is None
                   else ["--telegram-request", telegram_request])
        env = {"AIOS_MONGO_URI": self.mongo_uri(read_only)}
        params = StdioServerParameters(command=sys.executable, cwd=ROOT, env=env, args=[
            "-B", "-m", "tools.orchestrator_mcp.server", "--config", "config/submission_tools.yaml",
            *binding, *(["--codex-home", str(self.root), "--claude-home", str(self.root)] if register_workers else []),
        ])
        async with (
            stdio_client(params) as (r, w),
            ClientSession(r, w, read_timeout_seconds=timedelta(seconds=15)) as client,
        ):
            _ = await client.initialize()
            yield client

    def telegram_setup(self, bot_id: int) -> tuple[TelegramRoutes, Document]:
        project = {k: v for k, v in self.binding.items() if k not in ("principal_id", "request_id")}
        config = {"bot_id": bot_id, "users": {"101": project, "102": dict(project, project_id="another")}}
        update: Document = {"update_id": 20, "message": {"message_id": 7, "chat": {"type": "private", "id": 101},
                  "from": {"id": 101, "is_bot": False, "username": "display_name"},
                  "text": "/fix 修复负数减法"}}
        return TelegramRoutes.model_validate_json(json.dumps(config)), update

    def simulated_reply(self, routes: TelegramRoutes, request_id: str) -> subprocess.CompletedProcess[str]:
        routes_file = self.root / "routes.json"
        _ = routes_file.write_text(routes.model_dump_json())
        return subprocess.run([sys.executable, "-B", "-m", "tools.telegram_reply", "--routes", str(routes_file),
                               "--request", request_id], cwd=ROOT, env={"AIOS_MONGO_URI": self.mongo_uri(True)},
                              capture_output=True, text=True, timeout=15, check=False)

    def test_telegram_redelivery_through_ingress_and_mcp(self):
        plan = example_plan()
        config, update = self.telegram_setup(9001)
        routes = self.root / "routes.json"
        _ = routes.write_text(config.model_dump_json())

        def deliver(event: Document) -> Document:
            process = subprocess.run([sys.executable, "-B", "-m", "tools.telegram_ingress", "--routes", str(routes)],
                                     cwd=ROOT, env={"AIOS_MONGO_URI": self.mongo_uri()}, input=json.dumps(event),
                                     text=True, capture_output=True, timeout=15, check=False)
            self.assertEqual(process.returncode, 0, process.stderr)
            return load_document(process.stdout)

        async def submit(event: Document) -> tuple[Document, Document]:
            received = await asyncio.to_thread(deliver, event)
            self.assertEqual(received["status"], "received")
            async with self.gateway(telegram_request=string_field(received, "request_id")) as client:
                reply = await client.call_tool("submit_plan", dict(plan, project_id=received["project_id"],
                                                                    objective=received["objective"]))
                self.assertFalse(reply.isError, reply.content)
                if reply.structuredContent is None:
                    self.fail("Missing Telegram submission receipt")
                return received, document(reply.structuredContent)

        async def scenario():
            first, second = await asyncio.gather(submit(update), submit(update))
            self.assertEqual(first, second)
            self.assertEqual(await submit(dict(update, update_id=21)), first)
            received, receipt = first
            self.assertEqual(received["objective"], "修复负数减法")
            self.assertEqual((receipt["request_id"], receipt["run_id"], receipt["status"]),
                             (received["request_id"], received["run_id"], "accepted"))
            self.assertEqual(self.db.user_requests.count_documents({"_id": received["request_id"]}), 1)
            self.assertEqual(self.db.workflow_runs.count_documents({"request_id": received["request_id"]}), 1)
            run = self.db.workflow_runs.find_one({"_id": received["run_id"]})
            if run is None:
                self.fail("Missing Telegram workflow run")
            self.assertEqual((run["principal_id"], run["project_id"], document(run["plan"])["objective"]),
                             ("telegram-101", "sample", received["objective"]))
            other = deepcopy(update)
            other_message = document(other["message"])
            document(other_message["from"])["id"] = 102
            document(other_message["chat"])["id"] = 102
            other["update_id"] = 22
            other_received, other_receipt = await submit(other)
            self.assertEqual(other_received["project_id"], "another")
            self.assertNotEqual(other_receipt["run_id"], receipt["run_id"])
            async with self.gateway(telegram_request=string_field(received, "request_id")) as writer:
                wrong = await writer.call_tool("submit_plan", dict(plan, project_id=other_received["project_id"]))
                self.assertTrue(wrong.isError)
                self.assertEqual(self.db.workflow_runs.count_documents({"request_id": received["request_id"]}), 1)
            async with self.gateway(telegram_request=string_field(received, "request_id"), read_only=True) as restarted:
                status = await restarted.call_tool("get_task_status", {})
                self.assertFalse(status.isError, status.content)
                self.assertEqual(status.structuredContent, {"request_id": received["request_id"],
                                                           "run_id": receipt["run_id"], "status": "accepted"})
                self.assertTrue((await restarted.call_tool("get_task_result", {"run_id": other_receipt["run_id"]})).isError)
            self.assertEqual(self.db.executions.count_documents({"run_id": receipt["run_id"]}), 0)

        asyncio.run(scenario())

    def test_telegram_rejects_unauthorized_input_and_conflicting_replays(self):
        config, update = self.telegram_setup(9002)
        routes = config
        message = document(update["message"])
        invalid: list[Document] = [dict(update, message=dict(message, **changes)) for changes in (
            {"from": {"id": 103, "is_bot": False, "username": "display_name"}, "chat": {"type": "private", "id": 103}},
            {"from": {"id": 101, "is_bot": True}}, {"from": {"id": True, "is_bot": False}},
            {"chat": {"id": 102, "type": "private"}}, {"chat": {"id": -12, "type": "group"}},
            {"text": "/stop sample"}, {"text": "/fix  "}, {"message_id": 0}, {"sender_chat": {"id": 101}},
        )]
        invalid.append({"update_id": 20, "edited_message": message})
        for event in invalid:
            with self.subTest(event=event), self.assertRaises(ValueError):
                _ = receive_update(self.db, routes, event)
        key = {"_id": "tg-9002-101-7"}
        self.assertIsNone(self.db.user_requests.find_one(key))
        received = receive_update(self.db, routes, update)
        self.assertEqual(received["request_id"], key["_id"])
        another = receive_update(self.db, routes, dict(update, update_id=21, message=dict(message, message_id=8)))
        self.assertNotEqual(another["run_id"], received["run_id"])
        original = self.db.user_requests.find_one(key)
        with self.assertRaisesRegex(ValueError, "different binding or objective"):
            _ = receive_update(self.db, routes, dict(update, message=dict(message, text="/fix another objective")))
        config.users["101"].project_id = "reassigned"
        with self.assertRaisesRegex(ValueError, "different binding or objective"):
            _ = receive_update(self.db, config, update)
        self.assertEqual(self.db.user_requests.find_one(key), original)
        self.assertEqual(self.db.workflow_runs.count_documents({"request_id": received["request_id"]}), 0)

    def test_simulated_sender_only_replies_to_the_bound_private_message(self):
        config, update = self.telegram_setup(9037)
        received = receive_update(self.db, config, update)
        request = received["request_id"]
        run_id = received["run_id"]
        def expect_status(text: str) -> None:
            process = self.simulated_reply(config, request)
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertEqual(load_document(process.stdout), {"chat_id": 101, "reply_parameters": {"message_id": 7},
                             "method": "sendMessage", "text": f"{text}\n任务 {run_id}"})

        expect_status("已收到任务请求。")
        async def admit():
            async with self.gateway(telegram_request=request) as gateway:
                self.assertFalse((await gateway.call_tool("submit_plan", dict(example_plan()))).isError)
        asyncio.run(admit())
        expect_status("计划已受理。")
        key = {"_id": f"{run_id}/prepare"}
        _ = self.db.executions.insert_one({**key, "run_id": run_id, "stage": "prepare", "state": "started"})
        expect_status("控制层已领取实现与验证任务。")
        _ = self.db.executions.update_one(key, {"$set": {"state": "finished", "result": {
            "status": "implementation_failed", "error": "private worker log", "patch": "unverified content"}}})
        expect_status("实现阶段失败。")
        self.assertFalse((self.root / "started").exists())

        for invalid in (run_id, "tg-9037-102-7", "tg-9037-101-8"):
            with self.subTest(request_id=invalid):
                denied = self.simulated_reply(config, invalid)
                self.assertNotEqual(denied.returncode, 0)
                self.assertEqual(denied.stdout, "")
        config.bot_id += 1
        denied = self.simulated_reply(config, request)
        self.assertNotEqual(denied.returncode, 0)
        self.assertEqual(denied.stdout, "")
        config.bot_id -= 1
        config.users["101"].project_id = "reassigned"
        denied = self.simulated_reply(config, request)
        self.assertNotEqual(denied.returncode, 0)
        self.assertEqual(denied.stdout, "")

    def test_telegram_worker_blocker_survives_restart_and_allows_retry(self):
        routes, update = self.telegram_setup(9040)
        received = receive_update(self.db, routes, update)
        request_id, run_id = received["request_id"], received["run_id"]
        plan = dict(example_plan(), objective=received["objective"])

        def expect_reply(text: str) -> None:
            process = self.simulated_reply(routes, request_id)
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertEqual(load_document(process.stdout), {
                "method": "sendMessage", "chat_id": 101, "reply_parameters": {"message_id": 7},
                "text": f"{text}\n任务 {run_id}",
            })

        async def scenario():
            async with self.gateway(telegram_request=request_id, register_workers=False) as empty:
                agents = await empty.call_tool("list_agents", {})
                self.assertEqual(agents.structuredContent, {"agents": []})
                rejected = await empty.call_tool("submit_plan", plan)
                self.assertTrue(rejected.isError)
                self.assertIn("not registered", str(rejected.content))
            self.assertEqual(receive_update(self.db, routes, update), received)
            expect_reply("计划未受理：指定的实现 Worker 未注册。建议核对岗位与登录后重新提交。")
            async with self.gateway(telegram_request=request_id, read_only=True) as restarted:
                for query in ("get_task_status", "get_task_result"):
                    result = await restarted.call_tool(query, {})
                    self.assertEqual(result.structuredContent, {"run_id": run_id, "request_id": request_id,
                                     "status": "worker_unavailable", "role": "engineer", "reason": "not_registered"})
                    self.assertTrue((await restarted.call_tool(query, {"run_id": "other"})).isError)
            self.assertIsNone(self.db.workflow_runs.find_one({"_id": run_id}))
            self.assertEqual(self.db.executions.count_documents({"run_id": run_id}), 0)

            reviewer = self.root / "claude"
            disabled = reviewer.rename(self.root / "disabled")
            async with self.gateway(telegram_request=request_id) as gateway:
                self.assertTrue((await gateway.call_tool("submit_plan", plan)).isError)
                expect_reply("计划未受理：指定的审核 Worker 缺少可执行的 CLI。建议核对岗位与登录后重新提交。")
                _ = disabled.rename(reviewer)
                accepted = await gateway.call_tool("submit_plan", plan)
                if accepted.isError or accepted.structuredContent is None:
                    self.fail("Expected admission after the worker was restored")
                self.assertEqual(accepted.structuredContent["run_id"], run_id)
            async with self.gateway(telegram_request=request_id, register_workers=False) as empty:
                replay = await empty.call_tool("submit_plan", plan)
                self.assertEqual(replay.structuredContent, accepted.structuredContent)
            expect_reply("计划已受理。")
            self.assertEqual(self.db.workflow_runs.count_documents({"_id": run_id}), 1)
            self.assertEqual(self.db.executions.count_documents({"run_id": run_id}), 0)
            self.assertFalse((self.root / "started").exists())

        asyncio.run(scenario())

    def test_concurrent_swapped_submission_and_restart(self):
        plan = example_plan()
        plan["tasks"][0]["worker_id"] = "claude"
        plan["tasks"][1]["engine"] = "codex"

        async def scenario():
            async with self.gateway() as first, self.gateway() as second:
                tools = await first.list_tools()
                self.assertEqual({tool.name for tool in tools.tools},
                                 {"list_agents", "submit_plan", "get_task_status", "get_task_result"})
                a, b = await asyncio.gather(first.call_tool("submit_plan", dict(plan)),
                                            second.call_tool("submit_plan", dict(plan)))
                self.assertFalse(a.isError, a.content)
                self.assertFalse(b.isError, b.content)
                self.assertEqual(a.structuredContent, b.structuredContent)
            receipt = a.structuredContent
            if receipt is None:
                self.fail("Missing submission receipt")
            self.assertEqual((receipt["engineer"], receipt["reviewer"], receipt["status"]),
                             ("claude", "codex", "accepted"))
            self.assertEqual(receipt["request_id"], self.binding["request_id"])
            run = self.db.workflow_runs.find_one({"_id": receipt["run_id"]})
            if run is None:
                self.fail("Missing admitted workflow run")
            self.assertEqual((run["engineer"], run["reviewer"]), ("claude", "codex"))
            self.assertEqual(run["worker_engines"], {"engineer": "claude", "reviewer": "codex"})
            self.assertEqual((run["project"], run["sources"], run["test"]),
                             (str(self.root), ["calculator.py"], "test_calculator.py"))
            self.assertEqual(run["submission"], receipt)
            (self.root / "codex").unlink()
            async with self.gateway() as restarted:
                replay = await restarted.call_tool("submit_plan", dict(plan))
                self.assertFalse(replay.isError, replay.content)
                self.assertEqual(replay.structuredContent, receipt)
                conflict = await restarted.call_tool("submit_plan", dict(plan, objective="Different"))
                self.assertTrue(conflict.isError)
            self.assertEqual(self.db.workflow_runs.find_one({"_id": run["_id"]}), run)
            self.assertEqual(self.db.workflow_runs.count_documents({"request_id": receipt["request_id"]}), 1)
            self.assertEqual(self.db.executions.count_documents({"run_id": receipt["run_id"]}), 0)
            self.assertFalse((self.root / "started").exists())

        asyncio.run(scenario())

    def test_status_reports_only_durable_progress_and_has_no_side_effects(self):
        plan = example_plan()
        async def scenario():
            async with self.gateway(read_only=True) as client, self.gateway() as writer:
                self.assertTrue((await client.call_tool("get_task_status", {})).isError)
                submitted = await writer.call_tool("submit_plan", dict(plan))
                if submitted.structuredContent is None:
                    self.fail("Missing submission")
                run_id = string_field(document(submitted.structuredContent), "run_id")
                run = self.db.workflow_runs.find_one({"_id": run_id})

                async def check(expected: str) -> None:
                    rows = list(self.db.executions.find({"run_id": run_id}).sort("_id"))
                    result = await client.call_tool("get_task_status", {"run_id": run_id})
                    self.assertFalse(result.isError, result.content)
                    self.assertEqual(result.structuredContent, {
                        "request_id": self.binding["request_id"], "run_id": run_id, "status": expected,
                    })
                    delivery = await client.call_tool("get_task_result", {})
                    if expected == "review_received":
                        self.assertTrue(delivery.isError)  # No artifact root for this gateway.
                        self.assertIsNone(delivery.structuredContent)
                    else:
                        self.assertFalse(delivery.isError, delivery.content)
                        self.assertEqual(delivery.structuredContent, result.structuredContent)
                    self.assertEqual(list(self.db.executions.find({"run_id": run_id}).sort("_id")), rows)

                def record(stage: str, state: str, status: str | None = None) -> None:
                    row: Document = {"_id": f"{run_id}/{stage}", "run_id": run_id, "stage": stage, "state": state}
                    if status is not None:
                        row["result"] = {"status": status, "error": "private worker log", "run_dir": "/private"}
                    _ = self.db.executions.replace_one({"_id": row["_id"]}, row, upsert=True)

                await check("accepted")
                record("prepare", "started")
                await check("prepare_started")
                for failure in ("baseline_failed_to_reproduce", "implementation_failed", "tests_failed",
                                "verification_failed"):
                    record("prepare", "finished", failure)
                    await check(failure)
                record("review", "started")  # Review has no verified preparation.
                await check("needs_reconciliation")
                _ = self.db.executions.delete_one({"_id": f"{run_id}/review"})
                record("prepare", "finished", "ready_for_review")
                await check("ready_for_review")
                record("review", "started")
                await check("review_started")
                for terminal in ("review_received", "review_failed"):
                    record("review", "finished", terminal)
                    await check(terminal)
                record("review", "finished", "private unrecognized status")
                await check("needs_reconciliation")
                self.assertEqual(self.db.workflow_runs.find_one({"_id": run_id}), run)
                self.assertFalse((self.root / "started").exists())

        asyncio.run(scenario())

    def test_status_hides_other_users_projects_and_requests(self):
        plan = example_plan()
        async def scenario():
            async with self.gateway() as client:
                submitted = await client.call_tool("submit_plan", dict(plan))
                if submitted.structuredContent is None:
                    self.fail("Missing submission")
                own_id = string_field(document(submitted.structuredContent), "run_id")
                current = await client.call_tool("get_task_status", {})
                self.assertFalse(current.isError, current.content)
                self.assertEqual(current.structuredContent, {"run_id": own_id, "request_id": self.binding["request_id"],
                                                            "status": "accepted"})
                queries = ("get_task_status", "get_task_result")
                missing = {name: await client.call_tool(name, {"run_id": "unknown"}) for name in queries}
                self.assertTrue(all(reply.isError for reply in missing.values()))
                workers = {name: LocalWorker(name, self.root, frozenset({"engineer", "reviewer"}))
                           for name in ("codex", "claude")}
                for field in ("principal_id", "project_id", "request_id"):
                    other = RequestContext.model_validate_json(json.dumps(dict(self.binding, **{field: "other"})))
                    other_id = LocalPlanSubmission(self.db, other, workers).submit(
                        **dict(plan, project_id=other.project_id))["run_id"]
                    for name in queries:
                        result = await client.call_tool(name, {"run_id": other_id})
                        self.assertTrue(result.isError)
                        self.assertEqual(result.content, missing[name].content)
                        self.assertIsNone(result.structuredContent)
                        spoofed = await client.call_tool(name, {field: "other"})
                        self.assertTrue(spoofed.isError)
                _ = self.db.workflow_runs.update_one({"_id": own_id}, {"$unset": {"principal_id": ""}})
                for name in queries:
                    unbound = await client.call_tool(name, {"run_id": own_id})
                    self.assertTrue(unbound.isError)
                    self.assertEqual(unbound.content, missing[name].content)

        asyncio.run(scenario())

    def test_defaults_and_invalid_submissions(self):
        plan = example_plan()
        async def scenario():
            async with self.gateway() as client:
                invalid = [dict(plan, **{name: "other"}) for name in
                           ("principal_id", "request_id", "project", "project_id", "worker_path")]
                for update in [{"depends_on": ["missing"]}, {"role": "engineer"}, {"id": "fix"},
                               {"worker_id": "absent"}, {"worker_id": "codex", "engine": "claude"}]:
                    wrong = deepcopy(plan)
                    _ = wrong["tasks"][1].update(update)
                    invalid.append(dict(wrong))
                for rejected in invalid:
                    with self.subTest(plan=rejected):
                        self.assertTrue((await client.call_tool("submit_plan", rejected)).isError)
                self.assertEqual(self.db.workflow_runs.count_documents({"request_id": self.binding["request_id"]}), 0)
                result = await client.call_tool("submit_plan", dict(plan))
                self.assertFalse(result.isError, result.content)
                if result.structuredContent is None:
                    self.fail("Missing default assignments")
                self.assertEqual((result.structuredContent["engineer"], result.structuredContent["reviewer"]),
                                 ("codex", "claude"))

        asyncio.run(scenario())

    def test_fixed_plan_uses_project_defaults_and_replays_its_original_choice(self):
        ctx = RequestContext.model_validate_json(self.context.read_bytes())
        key = ProjectWorkers.key(ctx.project_id, ctx.project)
        workers = {"codex": LocalWorker("codex", self.root, frozenset({"engineer"})),
                   "second": LocalWorker("codex", self.root, frozenset({"engineer"})),
                   "audit": LocalWorker("claude", self.root, frozenset({"reviewer"}))}
        roster = {"second": {"model": "writer-model", "effort": "high"}, "audit": "reader-model"}
        _ = self.db.project_workers.insert_one({"_id": key, "workers": roster})
        submission = LocalPlanSubmission(self.db, ctx, workers)
        receipt = submission.submit(**example_plan())
        self.assertEqual((receipt["engineer"], receipt["reviewer"]), ("second", "audit"))
        _ = self.db.project_workers.update_one({"_id": key}, {"$set": {"workers": {}}})
        self.assertEqual(receipt, submission.submit(**example_plan()))
        saved = self.db.workflow_runs.find_one({"_id": ctx.run_id}) or {}
        self.assertEqual(saved["project_workers"], roster)

    def test_named_worker_scoped_to_role_and_request_binding(self):
        plan = example_plan()
        workers = {"audit": LocalWorker("codex", self.root, frozenset({"reviewer"})),
                   "codex": LocalWorker("codex", self.root, frozenset({"engineer"}))}
        context = RequestContext.model_validate_json(self.context.read_bytes())
        submit = LocalPlanSubmission(self.db, context, workers).submit
        plan["tasks"][0]["worker_id"] = "audit"
        plan["tasks"][1]["worker_id"] = "audit"
        with self.assertRaisesRegex(ValueError, "role"):
            _ = submit(**plan)
        plan["tasks"][0]["worker_id"] = "codex"
        receipt = submit(**plan)
        self.assertEqual(receipt["reviewer"], "audit")
        other = context.model_copy(update={"principal_id": "another"})
        self.assertNotEqual(LocalPlanSubmission(self.db, other, workers).submit(**plan)["run_id"], receipt["run_id"])
        workers["audit"] = LocalWorker("claude", self.root, frozenset({"reviewer"}))
        workflow = MongoFixWorkflow(self.db, self.root / "logs", workers=workers, worker_path=context.worker_path)
        with self.assertRaisesRegex(RecoveryError, "registered reviewer engine"):
            _ = workflow.resume(receipt["run_id"])
        self.assertFalse((self.root / "started").exists())
