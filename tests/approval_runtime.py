"""Exercise exact-action approval against the authenticated standalone and trusted CLI."""

import base64
import hashlib
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

from core.approvals import Approval
from core.controller_config import Config
from core.documents import Document, document, load_document, string_field
from core.master_tool_guard import load_allowed_operations
from core.team_policy import Management
from tests.mongo_recovery import DB, AuthenticatedMongoTestCase
from tests.workspace import override
from tools.team_gateway import TEAM_TOOLS
from workflows.plans import RequestContext


class ApprovalTests(AuthenticatedMongoTestCase):
    @property
    def ctx(self) -> RequestContext:
        cfg = Config.model_validate_json((self.root / "controller.json").read_bytes())
        return cfg.context("p", "draft-request")

    @property
    def policy(self) -> Management:
        return Management.model_validate({"version": "policy-1", "agents": {}})

    @property
    def reference(self) -> str:
        return "platform:" + self.root.name

    def action(self, suffix: str = "") -> Approval:
        return Approval(self.db, self.ctx, self.policy, self.reference + suffix)

    @property
    def draft(self) -> Document:
        return {
            "task_id": "editorial",
            "operation": "publish",
            "account_id": "A",
            "external_user_id": "account-101",
            "draft_id": self.root.name,
            "draft_version": 1,
            "text": "活动周五开始。\n请从南门入场。",
            "media": ["poster.png"],
        }

    def raw(self, **changes: object) -> bytes:
        return json.dumps({**self.draft, **changes}, ensure_ascii=False).encode()

    @override
    def setUp(self):
        _ = (self.root / "controller.json").write_text(
            json.dumps(
                {
                    "principal_id": "editor-" + self.root.name,
                    "workers": {},
                    "projects": {
                        "p": {
                            "project_id": "p",
                            "project": str(self.root),
                            "artifact_root": str(self.root / "artifacts"),
                            "worker_path": "/usr/bin",
                        }
                    },
                }
            )
        )
        _ = (self.root / "policy.json").write_text(self.policy.model_dump_json())
        _ = (self.root / "draft.json").write_bytes(self.raw())
        _ = (self.root / "poster.png").write_bytes(b"first poster")
        # Admission is covered by team_runtime. Use its persisted run binding here.
        ctx = self.ctx
        _ = self.db.workflow_runs.replace_one(
            {"_id": ctx.run_id},
            {
                "_id": ctx.run_id,
                "kind": "team",
                "queue_binding": ctx.model_dump(mode="json"),
            },
            upsert=True,
        )

    def cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        uri = (
            "mongodb://controller:"
            + quote(self.password, safe="")
            + "@"
            + self.uri.removeprefix("mongodb://")
            + DB
            + "?authSource="
            + DB
        )
        return subprocess.run(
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
                "draft-request",
                "approval",
                args[0],
                self.reference,
                *args[1:],
            ],
            env={**os.environ, "AIOS_MONGO_URI": uri},
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )

    def test_restart_and_two_processes_claim_once(self):
        flags = ("--action-file", str(self.root / "draft.json"))
        requested = self.cli("request", *flags)
        self.assertEqual(requested.returncode, 0, requested.stderr)
        shown = self.cli("show")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        row = load_document(shown.stdout)
        self.assertEqual(row["status"], "WAITING_APPROVAL")
        self.assertEqual(row, load_document(requested.stdout))
        snap = document(row["snapshot"])
        self.assertEqual(snap["account_id"], "A")
        self.assertEqual(snap["text"], self.draft["text"])
        sha = hashlib.sha256(b"first poster").hexdigest()
        self.assertEqual(
            snap["media"], [{"path": "poster.png", "size": 12, "sha256": sha}]
        )
        attachment = self.cli("attachment", "0")
        self.assertEqual(attachment.returncode, 0, attachment.stderr)
        self.assertEqual(
            base64.b64decode(string_field(load_document(attachment.stdout), "base64")),
            b"first poster",
        )
        approved = self.cli(
            "approve", "--action-hash", string_field(row, "action_hash")
        )
        self.assertEqual(approved.returncode, 0, approved.stderr)
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = [pool.submit(self.cli, "claim", *flags) for _ in range(2)]
            results = [future.result() for future in claims]
        self.assertEqual(
            sorted(r.returncode for r in results), [0, 1], [r.stderr for r in results]
        )
        won = load_document(next(r.stdout for r in results if r.returncode == 0))
        self.assertEqual((won["status"], won["snapshot"]), ("EXECUTING", snap))
        self.assertEqual(self.cli("claim", *flags).returncode, 1)
        final = self.action().request(self.raw(), 900)
        self.assertEqual(final["approved_by"], self.ctx.principal_id)
        self.assertIn("consumed_at", final)
        self.assertNotIn("nonce", final)
        with self.assertRaises(ValueError):
            _ = self.action().decide("invalidate", string_field(row, "action_hash"))

    def test_changes_require_invalidation_and_new_decision(self):
        action = self.action()
        first = action.request(self.raw(), 120)
        original = string_field(first, "action_hash")
        self.assertEqual(action.request(self.raw(), 120), first)
        with self.assertRaises(ValueError):
            _ = action.claim(self.raw())
        with self.assertRaises(ValueError):
            _ = action.decide("approve", "unreviewed")
        _ = action.decide("approve", original)
        variants: list[Document] = [
            {"text": "星期六"},
            {"account_id": "B"},
            {"draft_version": 2},
            {"external_user_id": "account-202"},
            {"media": []},
            {"task_id": "other"},
        ]
        for change in variants:
            with self.subTest(change=change), self.assertRaises(ValueError):
                _ = action.claim(self.raw(**change))
        edited = self.raw(text="星期六", draft_version=2)
        with self.assertRaises(ValueError):
            _ = action.request(edited, 120)
        with self.assertRaises(ValueError):
            _ = self.action("-new").request(edited, 120)
        _ = (self.root / "poster.png").write_bytes(b"modified")
        with self.assertRaises(ValueError):
            _ = action.claim(self.raw())
        self.assertEqual(
            base64.b64decode(string_field(action.attachment(0), "base64")),
            b"first poster",
        )
        self.assertEqual(action.decide("invalidate", original)["status"], "INVALIDATED")
        with self.assertRaises(ValueError):
            _ = action.claim(self.raw())
        second = self.action("-new")
        new_hash = string_field(second.request(edited, 120), "action_hash")
        with self.assertRaises(ValueError):
            _ = second.decide("approve", original)
        self.assertEqual(second.decide("reject", new_hash)["status"], "REJECTED")
        with self.assertRaises(ValueError):
            _ = second.decide("approve", new_hash)
        with self.assertRaises(ValueError):
            _ = second.claim(edited)

    def test_scope_policy_and_project_paths(self):
        action = self.action()
        sha = string_field(action.request(self.raw(), 300), "action_hash")
        for modified in (
            {"principal_id": "other"},
            {"project_id": "other"},
            {"request_id": "other"},
        ):
            other = Approval(
                self.db,
                self.ctx.model_copy(update=modified),
                self.policy,
                self.reference,
            )
            with self.subTest(modified=modified):
                with self.assertRaises(ValueError):
                    _ = other.show()
                with self.assertRaises(ValueError):
                    _ = other.decide("approve", sha)
                with self.assertRaises(ValueError):
                    _ = other.attachment(0)
                with self.assertRaises(ValueError):
                    _ = other.claim(self.raw())
        changed = Approval(
            self.db,
            self.ctx,
            self.policy.model_copy(update={"max_rounds": 2}),
            self.reference,
        )
        with self.assertRaises(ValueError):
            _ = changed.decide("approve", sha)
        _ = action.decide("approve", sha)
        with self.assertRaises(ValueError):
            _ = changed.claim(self.raw())
        (self.root / "linked").symlink_to(self.root / "poster.png")
        for ref in ("/etc/hosts", "../poster.png", "linked"):
            with self.subTest(ref=ref), self.assertRaises((OSError, ValueError)):
                _ = action.claim(self.raw(media=[ref]))
        self.assertTrue(
            all(
                "approv" not in name and "claim" not in name
                for name in load_allowed_operations(TEAM_TOOLS)
            )
        )

    def test_deadline_applies_before_and_after_approval(self):
        first = self.action()
        waiting = self.action("-waiting")
        sha = string_field(first.request(self.raw(), 1), "action_hash")
        other = self.raw(draft_id="separate-" + self.root.name)
        waiting_sha = string_field(waiting.request(other, 1), "action_hash")
        _ = first.decide("approve", sha)
        time.sleep(1.1)
        with self.assertRaises(ValueError):
            _ = first.claim(self.raw())
        with self.assertRaises(ValueError):
            _ = waiting.decide("approve", waiting_sha)
        self.assertEqual(first.request(self.raw(), 1)["status"], "EXPIRED")
        self.assertEqual(waiting.show()["status"], "EXPIRED")
        self.assertEqual(
            self.action("-fresh").request(self.raw(), 60)["status"], "WAITING_APPROVAL"
        )

    def test_ordinary_task_and_platform_actions_are_distinct(self):
        task = Approval(self.db, self.ctx, self.policy, "task:" + self.root.name)
        raw = b'{"operation":"export_context","task_id":"editorial","parameters":{"version":1}}'
        sha = string_field(task.request(raw, 60), "action_hash")
        _ = self.action().request(self.raw(), 60)
        _ = task.decide("approve", sha)
        with self.assertRaises(ValueError):
            _ = task.claim(raw.replace(b'"version":1', b'"version":2'))
        self.assertEqual(task.claim(raw)["status"], "EXECUTING")
        self.assertEqual(self.action().show()["status"], "WAITING_APPROVAL")
        with self.assertRaises(ValueError):
            _ = task.request(raw.replace(b"export_context", b"publish"), 60)
