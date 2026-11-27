"""Submit plans through independent MCP processes against a private authenticated mongod."""

import asyncio
import json
import sys
import tempfile
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests.mongo_recovery import DB, AuthenticatedMongoTestCase
from workflows.mongo_recovery import MongoFixWorkflow, RecoveryError
from workflows.pipeline import LocalWorker
from workflows.plans import LocalPlanSubmission, RequestContext


ROOT = Path(__file__).resolve().parents[1]


class SubmissionTests(AuthenticatedMongoTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in ("codex", "claude"):
            executable = self.root / name
            executable.write_text("#!/bin/sh\ntouch " + str(self.root / "started") + "\n")
            executable.chmod(0o700)
        self.binding = {"request_id": self._testMethodName, "principal_id": "local", "project_id": "sample",
                        "project": str(self.root), "source_files": ["calculator.py"],
                        "test_file": "test_calculator.py", "worker_path": str(self.root)}
        self.context = self.root / "context.json"
        self.context.write_text(json.dumps(self.binding))
        self.plan = {"project_id": "sample", "objective": "Fix signed subtraction", "tasks": [
            {"id": "fix", "role": "engineer", "objective": "Preserve the test", "depends_on": []},
            {"id": "check", "role": "reviewer", "objective": "Inspect the patch", "depends_on": ["fix"]},
        ]}
        self.db = self.mongo[DB]

    @asynccontextmanager
    async def gateway(self):
        host = self.uri.removeprefix("mongodb://")
        uri = f"mongodb://controller:{quote(self.password, safe='')}@{host}{DB}?authSource={DB}"
        params = StdioServerParameters(command=sys.executable, cwd=ROOT, env={"AIOS_MONGO_URI": uri}, args=[
            "-B", "-m", "tools.orchestrator_mcp.server", "--config", "config/submission_tools.yaml",
            "--request-context", str(self.context), "--codex-home", str(self.root), "--claude-home", str(self.root),
        ])
        async with (
            stdio_client(params) as (r, w),
            ClientSession(r, w, read_timeout_seconds=timedelta(seconds=15)) as client,
        ):
            await client.initialize()
            yield client

    def test_concurrent_swapped_submission_and_restart(self):
        self.plan["tasks"][0]["worker_id"] = "claude"
        self.plan["tasks"][1]["engine"] = "codex"

        async def scenario():
            async with self.gateway() as first, self.gateway() as second:
                tools = await first.list_tools()
                self.assertEqual({tool.name for tool in tools.tools}, {"list_agents", "submit_plan"})
                a, b = await asyncio.gather(first.call_tool("submit_plan", self.plan),
                                            second.call_tool("submit_plan", self.plan))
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
                replay = await restarted.call_tool("submit_plan", self.plan)
                self.assertFalse(replay.isError, replay.content)
                self.assertEqual(replay.structuredContent, receipt)
                conflict = await restarted.call_tool("submit_plan", dict(self.plan, objective="Different"))
                self.assertTrue(conflict.isError)
            self.assertEqual(self.db.workflow_runs.find_one({"_id": run["_id"]}), run)
            self.assertEqual(self.db.workflow_runs.count_documents({"request_id": receipt["request_id"]}), 1)
            self.assertEqual(self.db.executions.count_documents({"run_id": receipt["run_id"]}), 0)
            self.assertFalse((self.root / "started").exists())

        asyncio.run(scenario())

    def test_defaults_and_invalid_submissions(self):
        async def scenario():
            async with self.gateway() as client:
                invalid = [dict(self.plan, **{name: "other"}) for name in
                           ("principal_id", "request_id", "project", "project_id", "worker_path")]
                for update in [{"depends_on": ["missing"]}, {"role": "engineer"}, {"id": "fix"},
                               {"worker_id": "absent"}, {"worker_id": "codex", "engine": "claude"}]:
                    wrong = deepcopy(self.plan)
                    wrong["tasks"][1].update(update)
                    invalid.append(wrong)
                for plan in invalid:
                    with self.subTest(plan=plan):
                        self.assertTrue((await client.call_tool("submit_plan", plan)).isError)
                self.assertEqual(self.db.workflow_runs.count_documents({"request_id": self.binding["request_id"]}), 0)
                result = await client.call_tool("submit_plan", self.plan)
                self.assertFalse(result.isError, result.content)
                if result.structuredContent is None:
                    self.fail("Missing default assignments")
                self.assertEqual((result.structuredContent["engineer"], result.structuredContent["reviewer"]),
                                 ("codex", "claude"))

        asyncio.run(scenario())

    def test_named_worker_scoped_to_role_and_request_binding(self):
        workers = {"audit": LocalWorker("codex", self.root, frozenset({"reviewer"})),
                   "codex": LocalWorker("codex", self.root, frozenset({"engineer"}))}
        context = RequestContext.model_validate_json(self.context.read_bytes())
        submit = LocalPlanSubmission(self.db, context, workers).submit
        self.plan["tasks"][0]["worker_id"] = "audit"
        self.plan["tasks"][1]["worker_id"] = "audit"
        with self.assertRaisesRegex(ValueError, "role"):
            submit(**self.plan)
        self.plan["tasks"][0]["worker_id"] = "codex"
        receipt = submit(**self.plan)
        self.assertEqual(receipt["reviewer"], "audit")
        other = context.model_copy(update={"principal_id": "another"})
        self.assertNotEqual(LocalPlanSubmission(self.db, other, workers).submit(**self.plan)["run_id"], receipt["run_id"])
        workers["audit"] = LocalWorker("claude", self.root, frozenset({"reviewer"}))
        workflow = MongoFixWorkflow(self.db, self.root / "logs", workers=workers, worker_path=context.worker_path)
        with self.assertRaisesRegex(RecoveryError, "registered reviewer engine"):
            workflow.resume(receipt["run_id"])
        self.assertFalse((self.root / "started").exists())
