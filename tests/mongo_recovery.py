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
import unittest
from pathlib import Path
from textwrap import dedent
from urllib.parse import quote

from pymongo import MongoClient
from pymongo.errors import OperationFailure

from workers.reply import review_prompt
from workflows.mongo_recovery import FixState, MongoFixWorkflow, RecoveryError
from workflows.pipeline import LocalWorker
from workflows.plans import LocalPlanSubmission, RequestContext

DB = "aios_recovery_test"


def client(uri, **auth):
    return MongoClient(uri, directConnection=True, retryWrites=False, w=1, journal=True,
                       serverSelectionTimeoutMS=5000, **auth)


class CrashAfterVerification(MongoFixWorkflow):
    def _prepare(self, state: FixState) -> FixState:
        result = super()._prepare(state)
        if result.get("status") == "ready_for_review":
            os.kill(os.getpid(), signal.SIGKILL)
        return result


def controller(uri, password, root, run_id, crash):
    workers = {"codex": LocalWorker("codex", root / "engineer", frozenset({"engineer"})),
               "claude": LocalWorker("claude", root / "reviewer", frozenset({"reviewer"}))}
    with client(uri, username="controller", password=password, authSource=DB) as mongo:
        workflow = (CrashAfterVerification if crash else MongoFixWorkflow)(
            mongo[DB], root / "logs", workers=workers, worker_path=str(root / "bin"))
        if crash:
            workflow.start(run_id, "Fix signed subtraction", root / "project",
                           source_files=[Path("calculator.py")], test_file=Path("test_calculator.py"))
        else:
            try:
                result = workflow.resume(run_id)
            except RecoveryError as exc:
                (root / "blocked").write_text(str(exc))
                return
            (root / "outcome.json").write_text(json.dumps(result))


class AuthenticatedMongoTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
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
            proc.wait(timeout=30)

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
            bootstrap.admin.command("createUser", "bootstrap", pwd=admin_password, roles=["userAdminAnyDatabase"])
        with client(cls.uri, username="bootstrap", password=admin_password, authSource="admin") as admin:
            admin[DB].command("createUser", "controller", pwd=cls.password, roles=["readWrite"])
            admin[DB].command("createUser", "reader", pwd=cls.reader_password, roles=["read"])
        cls.mongo = client(cls.uri, username="controller", password=cls.password, authSource=DB)
        cls.addClassCleanup(cls.mongo.close)


class MongoRecoveryTests(AuthenticatedMongoTestCase):
    def test_database_is_standalone_and_requires_scoped_credentials(self):
        self.assertNotIn("setName", self.mongo.admin.command("hello"))
        with client(self.uri) as anonymous, self.assertRaises(OperationFailure) as denied:
            anonymous[DB]["workflow_runs"].find_one()
        self.assertEqual(denied.exception.code, 13)
        with self.assertRaises(OperationFailure) as denied:
            self.mongo["other_database"]["workflow_runs"].find_one()
        self.assertEqual(denied.exception.code, 13)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.run_id = self.id()
        self.db = self.mongo[DB]
        for name in ("engineer", "reviewer", "project", "bin"):
            (self.root / name).mkdir()
        (self.root / "project/calculator.py").write_text("def subtract(a, b):\n    return abs(a - b)\n")
        (self.root / "project/test_calculator.py").write_text(dedent("""\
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

    def install(self, name, body):
        path = self.root / "bin" / name
        path.write_text(f"#!{sys.executable}\nfrom pathlib import Path\n"
                        "with (Path.home() / 'starts').open('a') as log: log.write('start\\n')\n" + dedent(body))
        path.chmod(0o700)

    def launch(self, *, crash):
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
        self.assertEqual(execution["result"]["status"], "ready_for_review")
        workflow = MongoFixWorkflow(self.db, self.root / "logs", workers={}, worker_path=str(self.root / "bin"))
        checkpoint = workflow.graph.get_state({"configurable": {"thread_id": self.run_id}})
        self.assertEqual(checkpoint.next, ("prepare",))
        self.assertFalse((self.root / "reviewer/starts").exists())
        return self.root / "logs" / execution["result"]["run_dir"]

    def test_restart_delivers_the_same_verified_fix_once(self):
        run = self.crash_with_verified_files()
        materials = (run / "review-input.json").read_bytes()
        evidence = json.loads(materials)
        self.assertEqual((evidence["before"]["exit_code"], evidence["after"]["exit_code"]), (1, 0))
        patch_hash = hashlib.sha256((run / "fix.patch").read_bytes()).hexdigest()
        self.assertEqual(patch_hash, evidence["patch_sha256"])
        self.assertEqual(evidence["controller_sha256_checks"]["patch"]["computed"]["saved_file"], patch_hash)
        # Resumption must work even when neither the original project nor the writer is available.
        (self.root / "project").rename(self.root / "archived")
        (self.root / "bin/codex").unlink()
        self.launch(crash=False)
        self.launch(crash=False)
        outcome = json.loads((self.root / "outcome.json").read_text())
        self.assertEqual((outcome["run_id"], outcome["status"], outcome["run_dir"]),
                         (self.run_id, "review_received", run.name))
        self.assertEqual(json.loads((run / outcome["review_ref"]).read_text())["result"], "reviewed")
        self.assertEqual((self.root / "reviewer/input").read_bytes(), review_prompt(materials.decode()).encode())
        self.assertEqual(hashlib.sha256((run / "fix.patch").read_bytes()).hexdigest(), patch_hash)
        for role in ("engineer", "reviewer"):
            self.assertEqual((self.root / role / "starts").read_text().splitlines(), ["start"])
        self.assertEqual(self.db.executions.count_documents({"run_id": self.run_id, "state": "finished"}), 2)

    def admit_fix(self):
        context = RequestContext(request_id=self._testMethodName, principal_id="operator", project_id="sample",
                                 project=self.root / "project", source_files=[Path("calculator.py")],
                                 test_file=Path("test_calculator.py"), worker_path=str(self.root / "bin"),
                                 artifact_root=self.root / "logs")
        workers = {"codex": LocalWorker("codex", self.root / "engineer", frozenset({"engineer"})),
                   "claude": LocalWorker("claude", self.root / "reviewer", frozenset({"reviewer"}))}
        submission = LocalPlanSubmission(self.db, context, workers)
        plan = {"project_id": "sample", "objective": "Fix subtraction", "tasks": [
            {"id": "T1", "role": "engineer", "objective": "Preserve signed results", "depends_on": []},
            {"id": "T2", "role": "reviewer", "objective": "Check all subtraction cases", "depends_on": ["T1"]},
        ]}
        receipt = submission.submit(**plan)
        return submission, plan, receipt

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
                    path.write_bytes(original + b"x")
                    with self.assertRaisesRegex(ValueError, "evidence could not be verified"):
                        query()
                    path.write_bytes(original)
            source = run / "fix.patch"
            moved = source.rename(self.root / "moved.patch")
            source.symlink_to(moved)
            with self.assertRaisesRegex(ValueError, "evidence could not be verified"):
                query()
            source.unlink()
            moved.rename(source)
            self.assertEqual(query(), expected)
            operation = {"_id": f"{run_id}/review"}
            self.db.executions.update_one(operation, {"$set": {"result.input_sha256": "different"}})
            with self.assertRaisesRegex(ValueError, "evidence could not be verified"):
                query()
            self.db.executions.update_one(operation, {"$unset": {"result.input_sha256": "", "result.text_sha256": ""}})
            with self.assertRaisesRegex(ValueError, "evidence could not be verified"):
                query()
            self.assertEqual(submission.get_task_status()["status"], "review_received")
        for role in ("engineer", "reviewer"):
            self.assertEqual((self.root / role / "starts").read_text().splitlines(), ["start"])

    def test_changed_or_missing_artifact_blocks_review(self):
        run = self.crash_with_verified_files()
        patch = run / "fix.patch"
        original = patch.read_bytes()
        patch.write_bytes(original + b"changed")
        self.launch(crash=False)
        self.assertIn("changed artifact fix.patch", (self.root / "blocked").read_text())
        patch.write_bytes(original)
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
        patch.write_bytes(patch.read_bytes() + b"changed")
        artifacts = record["result"]["artifacts"]
        artifacts["fix.patch"] = hashlib.sha256(patch.read_bytes()).hexdigest()
        self.db.executions.update_one(operation, {"$set": {"result.artifacts": artifacts}})
        self.launch(crash=False)
        self.assertFalse((self.root / "reviewer/starts").exists())
        self.assertIn("patch_sha256", (self.root / "blocked").read_text())

    def test_unconfirmed_execution_requires_reconciliation(self):
        self.crash_with_verified_files()
        self.db.executions.update_one({"_id": f"{self.run_id}/prepare"},
                                      {"$set": {"state": "started"}, "$unset": {"result": ""}})
        self.launch(crash=False)
        self.assertIn("reconcile before retrying", (self.root / "blocked").read_text())
        self.assertFalse((self.root / "reviewer/starts").exists())
        self.assertEqual((self.root / "engineer/starts").read_text().splitlines(), ["start"])
