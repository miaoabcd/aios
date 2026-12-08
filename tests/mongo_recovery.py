"""Explicit integration suite using a disposable authenticated MongoDB standalone."""

import hashlib
import json
import multiprocessing
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from textwrap import dedent
from typing import ClassVar
from unittest.mock import patch as mock_patch
from urllib.parse import quote

from pydantic import TypeAdapter
from pymongo import MongoClient
from pymongo.database import Database
from pymongo.errors import OperationFailure
from typing_extensions import TypedDict, Unpack

from core.attachments import file_sha256
from core.documents import Document, document, load_document, string_field
from tests.workspace import WorkspaceTest, override
from tools.telegram_ingress import TelegramRoutes, load_telegram_context, receive_update
from tools.telegram_reply import build_reply
from workers.reply import review_prompt
from workflows.artifacts import verified_review_input
from workflows.mongo_recovery import FixState, MongoFixWorkflow, RecoveryError
from workflows.pipeline import LocalWorker, ReviewEvidence
from workflows.plans import LocalPlanSubmission, ProjectBinding, RequestContext

DB = "aios_recovery_test"


class _MongoAuth(TypedDict, total=False):
    username: str
    password: str
    authSource: str


def client(uri: str, **auth: Unpack[_MongoAuth]) -> MongoClient[Document]:
    return MongoClient[Document](uri, directConnection=True, retryWrites=False, w=1, journal=True,
                                 serverSelectionTimeoutMS=5000, **auth)


class CrashAfterVerification(MongoFixWorkflow):
    @override
    def _prepare(self, state: FixState) -> FixState:
        result = super()._prepare(state)
        if result.get("status") == "ready_for_review":
            os.kill(os.getpid(), signal.SIGKILL)
        return result


def controller(uri: str, password: str, root: Path, run_id: str, crash: bool) -> None:
    workers = {"codex": LocalWorker("codex", root / "engineer", frozenset({"engineer"})),
               "claude": LocalWorker("claude", root / "reviewer", frozenset({"reviewer"}))}
    with client(uri, username="controller", password=password, authSource=DB) as mongo:
        workflow = (CrashAfterVerification if crash else MongoFixWorkflow)(
            mongo[DB], root / "logs", workers=workers, worker_path=str(root / "bin"))
        if crash:
            _ = workflow.start(run_id, "Fix signed subtraction", root / "project",
                           source_files=[Path("calculator.py")], test_file=Path("test_calculator.py"))
        else:
            try:
                result = workflow.resume(run_id)
            except RecoveryError as exc:
                _ = (root / "blocked").write_text(str(exc))
                return
            _ = (root / "outcome.json").write_text(json.dumps(result))


class AuthenticatedMongoTestCase(WorkspaceTest):
    database_name: ClassVar[str] = DB
    uri: ClassVar[str]
    password: ClassVar[str]
    reader_password: ClassVar[str]
    mongo: ClassVar[MongoClient[Document]]

    @property
    def db(self) -> Database[Document]:
        return self.mongo[self.database_name]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        temp = tempfile.TemporaryDirectory(prefix="aios-recovery-", dir="/tmp")
        cls.addClassCleanup(temp.cleanup)
        root = Path(temp.name)
        (root / "data").mkdir()
        sock = root / "mongodb-27017.sock"
        log = (root / "mongod.log").open("wb")
        cls.addClassCleanup(log.close)
        proc = subprocess.Popen([
            "mongod", "--dbpath", str(root / "data"), "--auth", "--bind_ip", str(sock),
            "--unixSocketPrefix", str(root), "--wiredTigerCacheSizeGB", "0.25",
        ], stdout=log, stderr=log)

        def stop():
            if proc.poll() is None:
                proc.terminate()
            _ = proc.wait(timeout=30)

        cls.addClassCleanup(stop)
        deadline = time.monotonic() + 20
        while not sock.exists():
            if proc.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError(f"Private mongod could not start (exit {proc.poll()})")
            time.sleep(0.05)
        cls.uri = "mongodb://" + quote(str(sock), safe="") + "/"
        admin_password = secrets.token_urlsafe(32)
        cls.password = secrets.token_urlsafe(32)
        cls.reader_password = secrets.token_urlsafe(32)
        with client(cls.uri) as bootstrap:
            _ = bootstrap.admin.command("createUser", "bootstrap", pwd=admin_password, roles=["userAdminAnyDatabase"])
        with client(cls.uri, username="bootstrap", password=admin_password, authSource="admin") as admin:
            _ = admin[cls.database_name].command(
                "createUser", "controller", pwd=cls.password, roles=["readWrite"]
            )
            _ = admin[cls.database_name].command(
                "createUser", "reader", pwd=cls.reader_password, roles=["read"]
            )
        cls.mongo = client(
            cls.uri,
            username="controller",
            password=cls.password,
            authSource=cls.database_name,
        )
        cls.addClassCleanup(cls.mongo.close)


class MongoRecoveryTests(AuthenticatedMongoTestCase):
    @property
    def run_id(self) -> str:
        return self.id()

    def test_database_is_standalone_and_requires_scoped_credentials(self):
        self.assertNotIn("setName", self.mongo.admin.command("hello"))
        with client(self.uri) as anonymous, self.assertRaises(OperationFailure) as denied:
            _ = anonymous[DB]["workflow_runs"].find_one()
        self.assertEqual(denied.exception.code, 13)
        with self.assertRaises(OperationFailure) as denied:
            _ = self.mongo["other_database"]["workflow_runs"].find_one()
        self.assertEqual(denied.exception.code, 13)

    @override
    def setUp(self) -> None:
        for name in ("engineer", "reviewer", "project", "bin"):
            (self.root / name).mkdir()
        _ = (self.root / "project/calculator.py").write_text("def subtract(a, b):\n    return abs(a - b)\n")
        _ = (self.root / "project/test_calculator.py").write_text(dedent("""\
            import unittest
            from calculator import subtract
            class SignTest(unittest.TestCase):
                def test_signed(self):
                    self.assertEqual(subtract(2, 5), -3)
        """))
        self.install("codex", """
            from pathlib import Path
            Path("calculator.py").write_text("def subtract(a, b):\\n    return a - b\\n")
            print('{"type":"item.completed","item":{"type":"agent_message","text":"fixed"}}')
            print('{"type":"turn.completed"}')
        """)
        self.install("claude", """
            import sys
            (Path.home() / "input").write_bytes(sys.stdin.buffer.read())
            print('{"type":"result","subtype":"success","is_error":false,"result":"reviewed"}')
        """)

    def install(self, name: str, body: str) -> None:
        path = self.root / "bin" / name
        _ = path.write_text(f"#!{sys.executable}\nfrom pathlib import Path\n"
                            + "with (Path.home() / 'starts').open('a') as log: log.write('start\\n')\n" + dedent(body))
        path.chmod(0o700)

    def launch(self, *, crash: bool) -> None:
        process = multiprocessing.get_context("spawn").Process(
            target=controller, args=(self.uri, self.password, self.root, self.run_id, crash))
        process.start()
        try:
            process.join(timeout=30)
            self.assertEqual(process.exitcode, -signal.SIGKILL if crash else 0)
        finally:
            if process.is_alive():
                process.kill()
                process.join()
            process.close()

    def crash_with_verified_files(self):
        self.launch(crash=True)
        execution = self.db.executions.find_one({"_id": f"{self.run_id}/prepare", "state": "finished"})
        if execution is None:
            self.fail("Missing durable execution record")
        prepared = document(execution["result"])
        self.assertEqual(prepared["status"], "ready_for_review")
        workflow = MongoFixWorkflow(self.db, self.root / "logs", workers={}, worker_path=str(self.root / "bin"))
        checkpoint = workflow.graph.get_state({"configurable": {"thread_id": self.run_id}})
        self.assertEqual(checkpoint.next, ("prepare",))
        self.assertFalse((self.root / "reviewer/starts").exists())
        return self.root / "logs" / string_field(prepared, "run_dir")

    def test_large_test_logs_are_verified_with_bounded_memory(self):
        run = self.crash_with_verified_files()
        record = self.db.executions.find_one({"_id": f"{self.run_id}/prepare"})
        assert record
        saved = document(record["result"])
        hashes = document(saved["artifacts"])
        log_name = next(k for k in hashes if k.endswith("/stdout.log"))
        log = run / log_name
        with log.open("wb") as stream:
            _ = stream.truncate(16 * 1024 * 1024)
        saved["artifacts"] = {**hashes, log_name: file_sha256(log)}
        tracemalloc.start()
        try:
            _ = verified_review_input(run.parent, saved)
            self.assertLess(tracemalloc.get_traced_memory()[1], 4 * 1024 * 1024)
        finally:
            tracemalloc.stop()
        with log.open("ab") as stream:
            _ = stream.write(b"changed")
        with self.assertRaisesRegex(RecoveryError, "changed artifact"):
            _ = verified_review_input(run.parent, saved)

    def test_restart_delivers_the_same_verified_fix_once(self):
        run = self.crash_with_verified_files()
        materials = (run / "review-input.json").read_bytes()
        evidence = TypeAdapter(ReviewEvidence).validate_json(materials, strict=True)
        self.assertEqual((evidence["before"]["exit_code"], evidence["after"]["exit_code"]), (1, 0))
        patch_hash = hashlib.sha256((run / "fix.patch").read_bytes()).hexdigest()
        self.assertEqual(patch_hash, evidence["patch_sha256"])
        self.assertEqual(evidence["controller_sha256_checks"]["patch"]["computed"]["saved_file"], patch_hash)
        # Resumption must work even when neither the original project nor the writer is available.
        _ = (self.root / "project").rename(self.root / "archived")
        (self.root / "bin/codex").unlink()
        self.launch(crash=False)
        self.launch(crash=False)
        outcome = TypeAdapter(FixState).validate_json((self.root / "outcome.json").read_bytes(), strict=True)
        self.assertEqual((outcome["run_id"], outcome.get("status"), outcome.get("run_dir")),
                         (self.run_id, "review_received", run.name))
        ref = outcome.get("review_ref")
        if ref is None:
            self.fail("Missing reviewer output")
        self.assertEqual(load_document((run / ref).read_bytes())["result"], "reviewed")
        self.assertEqual((self.root / "reviewer/input").read_bytes(), review_prompt(materials.decode()).encode())
        self.assertEqual(hashlib.sha256((run / "fix.patch").read_bytes()).hexdigest(), patch_hash)
        for role in ("engineer", "reviewer"):
            self.assertEqual((self.root / role / "starts").read_text().splitlines(), ["start"])
        self.assertEqual(self.db.executions.count_documents({"run_id": self.run_id, "state": "finished"}), 2)

    def test_restart_accepts_evidence_saved_before_controller_hash_checks(self):
        run = self.crash_with_verified_files()
        evidence_path = run / "review-input.json"
        evidence = load_document(evidence_path.read_bytes())
        del evidence["controller_sha256_checks"]
        materials = json.dumps(evidence, ensure_ascii=False, indent=2)
        _ = evidence_path.write_text(materials, encoding="utf-8")
        operation = {"_id": f"{self.run_id}/prepare"}
        record = self.db.executions.find_one(operation)
        if record is None:
            self.fail("Missing prepare record")
        artifacts = document(document(record["result"])["artifacts"])
        artifacts["review-input.json"] = hashlib.sha256(materials.encode()).hexdigest()
        _ = self.db.executions.update_one(operation, {"$set": {"result.artifacts": artifacts}})

        self.launch(crash=False)
        self.assertEqual(load_document((self.root / "outcome.json").read_bytes())["status"], "review_received")
        self.assertEqual((self.root / "reviewer/input").read_text(), review_prompt(materials))

    @property
    def project_binding(self) -> ProjectBinding:
        return ProjectBinding(project_id="sample", project=self.root / "project", source_files=[Path("calculator.py")],
                              test_file=Path("test_calculator.py"), worker_path=str(self.root / "bin"),
                              artifact_root=self.root / "logs")

    def admit_fix(self, context: RequestContext | None = None):
        if context is None:
            context = RequestContext.model_validate({**self.project_binding.model_dump(),
                        "request_id": self._testMethodName, "principal_id": "operator"})
        workers = {"codex": LocalWorker("codex", self.root / "engineer", frozenset({"engineer"})),
                   "claude": LocalWorker("claude", self.root / "reviewer", frozenset({"reviewer"}))}
        submission = LocalPlanSubmission(self.db, context, workers)
        plan: Document = {"project_id": "sample", "objective": "Fix subtraction", "tasks": [
            {"id": "T1", "role": "engineer", "objective": "Preserve signed results", "depends_on": []},
            {"id": "T2", "role": "reviewer", "objective": "Check all subtraction cases", "depends_on": ["T1"]},
        ]}
        receipt = submission.submit(**plan)
        return submission, plan, receipt

    def telegram_request(self, message_id: int):
        routes = TelegramRoutes(bot_id=9037, users={"101": self.project_binding})
        request = receive_update(self.db, routes, {"update_id": message_id, "message": {"message_id": message_id,
                    "chat": {"type": "private", "id": 101}, "from": {"id": 101, "is_bot": False},
                    "text": "/fix 修复减法"}})["request_id"]
        return routes, request

    @staticmethod
    def stop_message(run_id: str, message_id: int, user_id: int = 101) -> Document:
        return {"update_id": message_id, "message": {"message_id": message_id, "chat": {"type": "private", "id": user_id},
                "from": {"id": user_id, "is_bot": False}, "text": f"/stop {run_id}"}}

    def test_stop_running_worker_from_original_chat(self):
        routes, request = self.telegram_request(50)
        submission, _, receipt = self.admit_fix(load_telegram_context(self.db, request))
        run_id = receipt["run_id"]
        stop = self.stop_message(run_id, 51)
        self.install(
            "codex",
            """
            import os, signal, subprocess, sys, time
            signal.signal(signal.SIGCHLD, signal.SIG_IGN)
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
            (Path.home() / "pids").write_text(f"{os.readlink('/proc/self/ns/pid')} {os.getpid()} {child.pid}")
            time.sleep(10)
        """,
        )
        workflow = MongoFixWorkflow(self.db, self.root / "logs", workers=submission.workers,
                                    worker_path=submission.context.worker_path, timeout=12)
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(workflow.resume, run_id)
            pids = self.root / "engineer/pids"
            deadline = time.monotonic() + 5
            while not pids.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(pids.exists(), "Worker did not start")
            self.assertEqual(submission.get_task_status()["status"], "prepare_started")
            namespace, *inside = pids.read_text().split()
            host_pids: list[Path] = []
            for ns in Path("/proc").glob("[0-9]*/ns/pid"):
                try:
                    proc = ns.parents[1]
                    if os.readlink(ns) == namespace and any(
                        line.split()[-1] in inside
                        for line in (proc / "status").read_text().splitlines()
                        if line.startswith("NSpid:")
                    ):
                        host_pids.append(proc)
                except (FileNotFoundError, PermissionError, ProcessLookupError):
                    continue
            self.assertEqual(len(host_pids), 2)
            stop_receipt = receive_update(self.db, routes, stop)
            self.assertEqual(stop_receipt["request_id"], request)
            self.assertIn(stop_receipt["status"], {"cancel_requested", "cancelled"})
            self.assertEqual(result.result(timeout=4).get("status"), "cancelled")

        for proc in host_pids:
            stat = proc / "stat"
            if stat.exists():
                self.assertEqual(stat.read_text().split(") ")[1].split()[0], "Z")
        self.assertEqual(receive_update(self.db, routes, stop)["status"], "cancelled")
        self.assertEqual(submission.get_task_result(), {"request_id": request, "run_id": run_id, "status": "cancelled"})
        restarted = MongoFixWorkflow(self.db, self.root / "logs", workers={}, worker_path=submission.context.worker_path)
        self.assertEqual(restarted.resume(run_id), {"run_id": run_id, "status": "cancelled"})
        self.assertEqual(build_reply(self.db, routes, request), {"method": "sendMessage", "chat_id": 101,
                         "reply_parameters": {"message_id": 50}, "text": f"任务已取消。\n任务 {run_id}"})
        self.assertEqual((self.root / "engineer/starts").read_text().splitlines(), ["start"])
        self.assertFalse((self.root / "reviewer/starts").exists())
        self.assertIsNone(self.db.executions.find_one({"_id": f"{run_id}/review"}))

    def test_stop_is_bound_to_original_chat_and_unfinished_run(self):
        routes, request = self.telegram_request(52)
        submission, _, receipt = self.admit_fix(load_telegram_context(self.db, request))
        run_id = receipt["run_id"]
        stop = self.stop_message(run_id, 53)
        routes.users["102"] = self.project_binding
        wrong_bot = TelegramRoutes(bot_id=9042, users=routes.users)
        wrong_project = routes.model_copy(deep=True)
        wrong_project.users["101"].project_id = "another-project"
        for route, event in ((wrong_bot, stop), (wrong_project, stop), (routes, self.stop_message(run_id, 53, 102))):
            with self.assertRaises(ValueError):
                _ = receive_update(self.db, route, event)
        self.assertEqual(submission.get_task_status()["status"], "accepted")
        self.assertEqual(receive_update(self.db, routes, stop)["status"], "cancelled")
        self.assertEqual(submission.get_task_result()["status"], "cancelled")
        self.assertEqual(self.db.executions.count_documents({"run_id": run_id}), 0)

        _, second = self.telegram_request(54)
        other, _, other_receipt = self.admit_fix(load_telegram_context(self.db, second))
        other_id = other_receipt["run_id"]
        with self.assertRaisesRegex(ValueError, "different binding"):
            _ = receive_update(self.db, routes, self.stop_message(other_id, 53))
        workflow = MongoFixWorkflow(self.db, self.root / "logs", workers=other.workers,
                                   worker_path=other.context.worker_path)
        self.assertEqual(workflow.resume(other_id).get("status"), "review_received")
        with self.assertRaisesRegex(ValueError, "unfinished"):
            _ = receive_update(self.db, routes, self.stop_message(other_id, 55))
        self.assertEqual(other.get_task_result()["status"], "review_received")

    def test_stop_with_unconfirmed_execution_remains_pending_across_restart(self):
        routes, request = self.telegram_request(56)
        submission, _, receipt = self.admit_fix(load_telegram_context(self.db, request))
        run_id = receipt["run_id"]
        _ = self.db.executions.insert_one({"_id": f"{run_id}/prepare", "run_id": run_id, "stage": "prepare",
                                           "state": "started"})
        stop = self.stop_message(run_id, 57)
        self.assertEqual(receive_update(self.db, routes, stop)["status"], "cancel_requested")
        restarted = MongoFixWorkflow(self.db, self.root / "logs", workers={}, worker_path=submission.context.worker_path)
        self.assertEqual(restarted.resume(run_id).get("status"), "cancel_requested")
        self.assertEqual(receive_update(self.db, routes, stop), submission.get_task_result())
        self.assertEqual(build_reply(self.db, routes, request), {"method": "sendMessage", "chat_id": 101,
                         "reply_parameters": {"message_id": 56}, "text": f"已请求取消，正在等待执行停止确认。\n任务 {run_id}"})
        self.assertFalse((self.root / "engineer/starts").exists())

    def test_regression_verifier_fault_is_durable_and_stops_review(self):
        routes, request = self.telegram_request(41)
        submission, _, receipt = self.admit_fix(load_telegram_context(self.db, request))
        run_id = receipt["run_id"]
        # The original test fails on the baseline, then times out inside the real sandbox on the fix.
        test = self.root / "project/test_calculator.py"
        _ = test.write_text(
            test.read_text().replace(
                "self.assertEqual(subtract(2, 5), -3)",
                "if subtract(2, 5) == -3: __import__('time').sleep(30)\n        self.assertEqual(subtract(2, 5), -3)",
            )
        )
        workflow = MongoFixWorkflow(self.db, self.root / "logs", workers=submission.workers,
                                    worker_path=submission.context.worker_path, timeout=2)
        state = workflow.resume(run_id)
        self.assertEqual(state.get("status"), "verifier_error")
        self.assertEqual(submission.get_task_result(), {"run_id": run_id, "request_id": request, "status": "verifier_error"})
        self.assertEqual(build_reply(self.db, routes, request), {"method": "sendMessage", "chat_id": 101,
                         "reply_parameters": {"message_id": 41}, "text": f"验证器运行异常，已停止本次任务。\n任务 {run_id}"})
        restarted = MongoFixWorkflow(self.db, self.root / "logs", workers={}, worker_path=submission.context.worker_path)
        self.assertEqual(restarted.resume(run_id), state)
        self.assertEqual((self.root / "engineer/starts").read_text().splitlines(), ["start"])
        self.assertFalse((self.root / "reviewer/starts").exists())
        self.assertEqual(self.db.executions.count_documents({"run_id": run_id, "state": "finished"}), 1)

    def test_telegram_reply_delivers_only_the_verified_result(self):
        routes, request = self.telegram_request(15)
        submission, _, receipt = self.admit_fix(load_telegram_context(self.db, request))
        opinion = "需修改。\n" + "审核正文 🧪\n" * 800
        envelope = json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": opinion})
        self.install("claude", f"print({envelope!r})")
        workflow = MongoFixWorkflow(self.db, self.root / "logs", workers=submission.workers,
                                    worker_path=submission.context.worker_path)
        outcome = workflow.resume(receipt["run_id"])
        directory = outcome.get("run_dir")
        if directory is None:
            self.fail("Missing run directory")
        patch = self.root / "logs" / directory / "fix.patch"
        with client(self.uri, username="reader", password=self.reader_password, authSource=DB) as reader:
            for fault in (RuntimeError("private verifier details"), ValueError("private verifier details")):
                with self.subTest(fault=type(fault)), mock_patch("workflows.plans.verified_task_result", side_effect=fault):
                    self.assertEqual(build_reply(reader[DB], routes, request), {"method": "sendMessage", "chat_id": 101,
                                     "reply_parameters": {"message_id": 15},
                                     "text": f"成果验证器运行异常，已暂缓交付。\n任务 {receipt['run_id']}"})
            reply = build_reply(reader[DB], routes, request)
            self.assertEqual((reply["method"], reply["chat_id"], reply["reply_parameters"]),
                             ("sendDocument", 101, {"message_id": 15}))
            attachment = document(reply["document"])
            self.assertEqual(attachment["filename"], "result.json")
            self.assertEqual(load_document(string_field(attachment, "content")), {
                "request_id": request, "run_id": receipt["run_id"], "status": "review_received",
                "patch": patch.read_text(), "patch_sha256": hashlib.sha256(patch.read_bytes()).hexdigest(),
                "tests": {"file": "test_calculator.py", "before_exit_code": 1, "after_exit_code": 0},
                "review": {"worker_id": "claude", "engine": "claude", "text": opinion},
            })
            _ = patch.write_text("changed after verification")
            self.assertEqual(build_reply(reader[DB], routes, request), {
                "method": "sendMessage", "chat_id": 101, "reply_parameters": {"message_id": 15},
                "text": f"成果材料未能通过校验，已暂缓交付。\n任务 {receipt['run_id']}",
            })
        for role in ("engineer", "reviewer"):
            self.assertEqual((self.root / role / "starts").read_text().splitlines(), ["start"])

    def test_review_input_verifier_fault_stops_before_reviewer_launch(self):
        routes, request = self.telegram_request(42)
        submission, _, receipt = self.admit_fix(load_telegram_context(self.db, request))
        run_id = receipt["run_id"]
        workflow = MongoFixWorkflow(self.db, self.root / "logs", workers=submission.workers,
                                    worker_path=submission.context.worker_path)
        with mock_patch("workflows.mongo_recovery.verified_review_input", side_effect=RuntimeError("private details")):
            state = workflow.resume(run_id)
        self.assertEqual(state.get("status"), "verifier_error")
        self.assertEqual(workflow.resume(run_id), state)
        self.assertEqual(build_reply(self.db, routes, request), {"method": "sendMessage", "chat_id": 101,
                         "reply_parameters": {"message_id": 42}, "text": f"验证器运行异常，已停止本次任务。\n任务 {run_id}"})
        self.assertEqual((self.root / "engineer/starts").read_text().splitlines(), ["start"])
        self.assertFalse((self.root / "reviewer/starts").exists())

    def test_admitted_plan_can_run_via_existing_resume(self):
        submission, plan, receipt = self.admit_fix()
        self.assertEqual(submission.get_task_status()["status"], "accepted")
        self.assertEqual(self.db.executions.count_documents({"run_id": receipt["run_id"]}), 0)
        workflow = MongoFixWorkflow(self.db, self.root / "logs", workers=submission.workers,
                                    worker_path=submission.context.worker_path)
        self.assertEqual(workflow.resume(receipt["run_id"]).get("status"), "review_received")
        self.assertEqual(submission.get_task_status(receipt["run_id"])["status"], "review_received")
        self.assertEqual(submission.submit(**plan), receipt)
        for directory in ("engineer", "reviewer"):
            self.assertEqual((self.root / directory / "starts").read_text().splitlines(), ["start"])

    def test_result_verifies_saved_artifacts_on_every_read(self):
        submission, _, receipt = self.admit_fix()
        run_id = receipt["run_id"]
        workflow = MongoFixWorkflow(self.db, self.root / "logs", workers=submission.workers,
                                    worker_path=submission.context.worker_path)
        outcome = workflow.resume(run_id)
        directory = outcome.get("run_dir")
        ref = outcome.get("review_ref")
        if directory is None or ref is None:
            self.fail("Missing reviewer output")
        run = self.root / "logs" / directory
        patch = (run / "fix.patch").read_bytes()
        with client(self.uri, username="reader", password=self.reader_password, authSource=DB) as reader:
            query = LocalPlanSubmission(reader[DB], submission.context, {}).get_task_result
            expected = {**submission.get_task_status(), "patch": patch.decode(),
                        "patch_sha256": hashlib.sha256(patch).hexdigest(),
                        "tests": {"file": "test_calculator.py", "before_exit_code": 1, "after_exit_code": 0},
                        "review": {"worker_id": "claude", "engine": "claude", "text": "reviewed"}}
            self.assertEqual(query(run_id), expected)
            for path in [run / "fix.patch", run / "review-input.json", run / "workers.json",
                         *run.glob("*/stdout.log"), run / ref, (run / ref).with_name("review.txt")]:
                with self.subTest(artifact=path.name):
                    original = path.read_bytes()
                    _ = path.write_bytes(original + b"x")
                    with self.assertRaisesRegex(ValueError, "evidence could not be verified"):
                        _ = query()
                    _ = path.write_bytes(original)
            source = run / "fix.patch"
            moved = source.rename(self.root / "moved.patch")
            source.symlink_to(moved)
            with self.assertRaisesRegex(ValueError, "evidence could not be verified"):
                _ = query()
            source.unlink()
            _ = moved.rename(source)
            self.assertEqual(query(), expected)
            operation = {"_id": f"{run_id}/review"}
            _ = self.db.executions.update_one(operation, {"$set": {"result.input_sha256": "different"}})
            with self.assertRaisesRegex(ValueError, "evidence could not be verified"):
                _ = query()
            _ = self.db.executions.update_one(operation, {"$unset": {"result.input_sha256": "", "result.text_sha256": ""}})
            with self.assertRaisesRegex(ValueError, "evidence could not be verified"):
                _ = query()
            self.assertEqual(submission.get_task_status()["status"], "review_received")
        for role in ("engineer", "reviewer"):
            self.assertEqual((self.root / role / "starts").read_text().splitlines(), ["start"])

    def test_changed_or_missing_artifact_blocks_review(self):
        run = self.crash_with_verified_files()
        patch = run / "fix.patch"
        original = patch.read_bytes()
        _ = patch.write_bytes(original + b"changed")
        self.launch(crash=False)
        self.assertIn("changed artifact fix.patch", (self.root / "blocked").read_text())
        _ = patch.write_bytes(original)
        (run / "review-input.json").unlink()
        self.launch(crash=False)
        self.assertIn("unreadable artifact review-input.json", (self.root / "blocked").read_text())
        self.assertFalse((self.root / "reviewer/starts").exists())
        self.assertEqual((self.root / "engineer/starts").read_text().splitlines(), ["start"])

    def test_saved_patch_must_also_match_the_review_materials(self):
        run = self.crash_with_verified_files()
        operation = {"_id": f"{self.run_id}/prepare"}
        record = self.db.executions.find_one(operation)
        if record is None:
            self.fail("Missing prepare record")
        # Model a patch changed after preparation but before the ledger hashes the files.
        patch = run / "fix.patch"
        _ = patch.write_bytes(patch.read_bytes() + b"changed")
        artifacts = document(document(record["result"])["artifacts"])
        artifacts["fix.patch"] = hashlib.sha256(patch.read_bytes()).hexdigest()
        _ = self.db.executions.update_one(operation, {"$set": {"result.artifacts": artifacts}})
        self.launch(crash=False)
        self.assertFalse((self.root / "reviewer/starts").exists())
        self.assertIn("patch_sha256", (self.root / "blocked").read_text())

    def test_unconfirmed_execution_requires_reconciliation(self):
        _ = self.crash_with_verified_files()
        _ = self.db.executions.update_one({"_id": f"{self.run_id}/prepare"},
                                      {"$set": {"state": "started"}, "$unset": {"result": ""}})
        self.launch(crash=False)
        self.assertIn("reconcile before retrying", (self.root / "blocked").read_text())
        self.assertFalse((self.root / "reviewer/starts").exists())
        self.assertEqual((self.root / "engineer/starts").read_text().splitlines(), ["start"])
