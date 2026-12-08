"""Restore to a second standalone, PKCE on loopback, and login in a dedicated Chromium desktop."""

import hashlib
import json
import os
import subprocess
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar
from unittest.mock import patch
from urllib.parse import parse_qs, quote, urlsplit

from core.account_oauth import begin, finish, usable
from core.accounts import AccountSpec
from core.attachments import file_sha256
from core.browser_access import resume_site_requests
from core.control import Access, Control
from core.documents import document, load_document, string_field
from core.emergency import mark_stopped, resume
from core.platform_handlers import AuthRequired, profile_dir, site_access
from tests import control_runtime
from tests.gui import chrome_executable
from tests.mongo_recovery import AuthenticatedMongoTestCase
from tests.workspace import override
from tools.dispatch import plan_next
from tools.operations import (
    activate_restore,
    backup,
    preflight_backup,
    prune_scheduled,
    reconcile_drive,
    restore,
)
from tools.operations import (
    main as operations_main,
)
from tools.web_login import WebLogins
from workflows.drive_delivery import deliver_next, due_deliveries

_CHROME = chrome_executable()


class RestoreTarget(AuthenticatedMongoTestCase):
    database_name: ClassVar[str] = "aios_restored"


def uri(instance: AuthenticatedMongoTestCase) -> str:
    return (
        "mongodb://controller:"
        + quote(instance.password, safe="")
        + "@"
        + instance.uri.removeprefix("mongodb://")
        + instance.database_name
        + "?authSource="
        + instance.database_name
    )


@contextmanager
def service() -> Generator[tuple[str, list[dict[str, list[str]]]], None, None]:
    grants: list[dict[str, list[str]]] = []

    class Handler(BaseHTTPRequestHandler):
        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

        def reply(self, body: bytes, mime: str, cookie: str = "") -> None:
            self.send_response(200)
            self.send_header("Content-Type", mime)
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            _ = self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == "/2/users/me":
                self.reply(
                    b'{"data":{"id":"321","username":"verified"}}', "application/json"
                )
            elif self.path == "/login":
                self.reply(
                    b"<main>Local login</main>",
                    "text/html",
                    "fixture=authorized; HttpOnly; SameSite=Strict; Max-Age=600",
                )
            elif self.headers.get("Cookie") == "fixture=authorized":
                self.reply(
                    b"<main>Private report</main><div data-account-id='321'>verified</div>",
                    "text/html",
                )
            else:
                self.reply(b"<main>Sign in</main>", "text/html")

        def do_POST(self) -> None:
            form = parse_qs(
                self.rfile.read(int(self.headers["Content-Length"])).decode()
            )
            grants.append(form)
            self.reply(
                json.dumps(
                    {
                        "access_token": "synthetic-access",
                        "token_type": "bearer",
                        "refresh_token": "synthetic-refresh",
                        "expires_in": 10,
                    }
                ).encode(),
                "application/json",
            )

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        th = threading.Thread(target=http.serve_forever, daemon=True)
        th.start()
        try:
            yield f"http://127.0.0.1:{http.server_port}", grants
        finally:
            http.shutdown()
            th.join()


class AdministrationTests(control_runtime.ManagementFixture):
    def test_pkce_and_refresh_bound_to_external_identity(self):
        ctl = self.control()
        with service() as (origin, grants):
            account = "oauth-" + self.root.name
            spec = AccountSpec.model_validate(
                {
                    "id": account,
                    "platform": "x",
                    "origin": origin,
                    "external_user_id": "321",
                    "credential_ref": "oauth",
                    "oauth_client_id": "public-fixture",
                    "redirect_uri": "http://127.0.0.1:8080/oauth/callback",
                    "policy_version": ctl.policy.version,
                    "grants": {"operator": ["read"]},
                }
            )
            handler = ctl.publishing("p")
            _ = handler.accounts.register(spec)
            reg = ctl.team("p", "oauth").registry
            _ = self.db.agents.update_one(
                {"_id": reg.key("worker")},
                {
                    "$set": {
                        "probes.operator": {
                            "state": "ready",
                            "expires": time.time() + 90,
                        }
                    }
                },
                upsert=True,
            )
            vault = handler.vault(spec)
            vault.keys.create(1)
            url = string_field(begin(handler.accounts, spec), "authorization_url")
            params = parse_qs(urlsplit(url).query)
            with self.assertRaises(ValueError):
                _ = finish(handler.accounts, spec, "wrong", "x", vault)
            row = finish(handler.accounts, spec, params["state"][0], "test-code", vault)
            self.assertEqual(row["status"], "ACTIVE")
            import base64

            self.assertEqual(
                params["code_challenge"],
                [
                    base64.urlsafe_b64encode(
                        hashlib.sha256(grants[0]["code_verifier"][0].encode()).digest()
                    )
                    .decode()
                    .rstrip("=")
                ],
            )
            with self.assertRaises(ValueError):
                _ = finish(
                    handler.accounts, spec, params["state"][0], "test-code", vault
                )
            _ = usable(spec, vault)
            self.assertEqual(grants[1]["grant_type"], ["refresh_token"])
            _ = handler.revoke(account)
            self.assertEqual(grants[-1]["token_type_hint"], ["access_token"])

    def test_managed_project_enrolls_on_the_dedicated_display(self):
        ctl = self.control()
        project = "website-enrollment"
        _ = ctl.create(project)
        login = WebLogins()
        self.addCleanup(login.close)
        display = os.environ["DISPLAY"]
        with (
            service() as (origin, _),
            service() as (second_origin, _),
            patch.dict(os.environ, {
                "AIOS_LOGIN_DISPLAY": display,
                "AIOS_LOGIN_AUTHORITY": os.environ.get("XAUTHORITY", str(self.root / "authority")),
                "AIOS_CHROMIUM": str(_CHROME),
                "AIOS_MONGO_URI": uri(self),
                "AIOS_TEAM_POLICY": str(self.root / "policy"),
            }),
        ):
            spec = AccountSpec(id="managed-website", platform="generic_website", origin=origin,
                               external_user_id="321", policy_version=ctl.policy.version, grants={"operator": ["read"]})
            reg = ctl.team(project, "account-role").registry
            _ = self.db.agents.update_one({"_id": reg.key("worker")}, {"$set": {
                "probes.operator": {"state": "ready", "expires": time.time() + 90}
            }}, upsert=True)
            _ = ctl.publishing(project).accounts.register(spec)
            self.assertEqual(login.start(ctl, project, spec.id)["status"], "WAITING_HUMAN_LOGIN")
            key = (ctl.actor.principal, project, spec.id)
            with patch.object(login.pending[key], "wait", side_effect=subprocess.TimeoutExpired("login", 45)):
                self.assertEqual(login.finish(ctl, project, spec.id)["status"], "VERIFYING_LOGIN")
            pipe = login.pending[key].stdin
            assert pipe is not None
            self.assertTrue(pipe.closed)
            self.assertEqual(login.finish(ctl, project, spec.id)["status"], "ACTIVE")
            other = spec.model_copy(update={"id": "second-website", "origin": second_origin})
            _ = ctl.publishing(project).accounts.register(other)
            self.assertEqual(login.start(ctl, project, other.id)["status"], "WAITING_HUMAN_LOGIN")
            self.assertEqual(login.finish(ctl, project, other.id)["status"], "ACTIVE")
            self.assertEqual(login.finish(ctl, project, spec.id)["status"], "ACTIVE")
            self.assertEqual(login.start(ctl, project, spec.id)["status"], "WAITING_HUMAN_LOGIN")
            child = login.pending[key]
            self.assertEqual(login.revoke(ctl, project, spec.id)["status"], "REVOKED")
            self.assertIsNotNone(child.poll())
            self.assertNotIn(key, login.pending)
            with self.assertRaisesRegex(ValueError, "No login in progress"):
                _ = login.finish(ctl, project, spec.id)
            self.assertEqual(login.finish(ctl, project, other.id)["status"], "ACTIVE")
            _ = ctl.create("worker-display-project")
            number = int(display.split(".")[0][1:])
            _ = self.db.control_projects.update_one(
                {"name": "worker-display-project"}, {"$set": {"project_tools": {f"desktop:{number}": {}}}}
            )
            with self.assertRaisesRegex(ValueError, "worker-accessible"):
                _ = login.start(ctl, project, spec.id)

    def test_website_identity_session_restart_and_expiry(self):
        with (
            service() as (origin, _),
            patch.dict(os.environ, {"AIOS_CHROMIUM": str(_CHROME)}),
        ):
            spec = AccountSpec.model_validate(
                {
                    "id": "website",
                    "platform": "generic_website",
                    "origin": origin,
                    "external_user_id": "321",
                    "policy_version": "local",
                    "grants": {"researcher": ["read"]},
                }
            )
            with self.assertRaises(AuthRequired):
                _ = site_access(spec)
            with patch("builtins.input", return_value=""):
                self.assertEqual(site_access(spec, login=True), ("321", "verified"))
            self.assertEqual(site_access(spec, read=True), ("321", "Private report"))
            state = profile_dir(spec) / "session.json"
            _ = state.write_text('{"cookies":[],"origins":[]}')
            with self.assertRaises(AuthRequired):
                _ = site_access(spec)


class RecoveryTests(control_runtime.ManagementFixture):
    def test_legacy_registration_requires_explicit_file_coverage(self):
        registered = self.root / "existing-project"
        registered.mkdir()
        project = (
            self.control()
            .cfg.projects["p"]
            .model_copy(update={"project": registered, "artifact_root": registered})
        )
        _ = self.db.control_projects.insert_one(
            {"_id": "old", "name": "old", "binding": project.model_dump(mode="json")}
        )
        self.addCleanup(self.db.control_projects.delete_one, {"_id": "old"})
        archive = self.root / "archive"
        with self.assertRaisesRegex(ValueError, "existing-project"):
            preflight_backup(self.db, archive, {})
        preflight_backup(self.db, archive, {"additional_old_project": registered})

    def test_legacy_verifies_live_source_before_restoring(self):
        RestoreTarget.setUpClass()
        self.addCleanup(RestoreTarget.doClassCleanups)
        other = RestoreTarget()
        source = self.root / "evidence"
        source.mkdir()
        _ = (source / "deliverable.txt").write_text("archived report")
        archive = self.root / "snapshot"
        paths = {"artifacts": source}
        mark_stopped()
        (source / "escape").symlink_to("../cfg")
        with self.assertRaisesRegex(ValueError, "escape"):
            preflight_backup(self.db, archive, paths)
        (source / "escape").unlink()
        preflight_backup(self.db, archive, paths)
        backup(uri(self), archive, paths)
        file = archive / "manifest.json"
        record = load_document(file.read_bytes())
        source_process = document(
            document(self.db.command("hello"))["topologyVersion"]
        )["processId"]
        legacy = {
            "database": self.db.name,
            "instance": str(source_process),
            "sha256": {
                k: v for k, v in document(record["sha256"]).items() if v != "directory"
            },
        }
        _ = file.write_text(json.dumps({**legacy, "instance": "stale"}))
        files = self.root / "restored"
        with self.assertRaisesRegex(ValueError, "live source"):
            restore(uri(other), archive, files, legacy_files=paths)
        with self.assertRaisesRegex(ValueError, "archived process ID"):
            restore(
                uri(other), archive, files, legacy_files=paths, legacy_source=uri(self)
            )
        self.assertFalse(files.exists())
        self.assertFalse(other.db.list_collection_names())
        offline_files = self.root / "offline-files"
        args = ["operations", "extract-files", str(archive), str(offline_files)]
        with patch("sys.argv", args), patch.dict(os.environ, {}, clear=True):
            operations_main()
        self.assertEqual(
            (offline_files / "artifacts/deliverable.txt").read_text(), "archived report"
        )
        self.assertFalse((self.root / "state/RESTORING").exists())
        self.assertFalse(other.db.list_collection_names())
        _ = file.write_text(json.dumps(legacy))
        restore(uri(other), archive, files, legacy_files=paths, legacy_source=uri(self))
        _ = source.rename(self.root / "before")
        _ = (files / "artifacts").rename(source)
        activate_restore(other.db)
        resume(other.db)

    def test_retire_only_same_deployment_scheduled_backups(self):
        latest = self.root / "20260109T040000Z"
        for n, scheduled, deployment in (
            (9, True, "a"),
            (8, True, "a"),
            (7, True, "a"),
            (6, False, "a"),
            (5, True, "b"),
            (4, True, "a"),
        ):
            path = self.root / f"2026010{n}T040000Z"
            path.mkdir()
            _ = (path / "manifest.json").write_text(
                json.dumps(
                    {
                        "format": 2,
                        "scheduled": scheduled,
                        "database": "base",
                        "instance": deployment,
                    }
                )
            )
            if n != 4:
                _ = (path / "verified.sha256").write_text(
                    file_sha256(path / "manifest.json")
                )
        self.assertEqual(prune_scheduled(latest, 2), 1)
        self.assertTrue((self.root / "20260104T040000Z").exists())
        self.assertFalse((self.root / "20260107T040000Z").exists())
        self.assertTrue((self.root / "20260106T040000Z").exists())
        self.assertTrue((self.root / "20260105T040000Z").exists())
        self.assertTrue(latest.exists())

    def test_restore_artifacts_approval_state_indices_and_instance(self):
        RestoreTarget.setUpClass()
        self.addCleanup(RestoreTarget.doClassCleanups)
        other = RestoreTarget()
        root = self.root / "archive"
        files = self.root / "evidence"
        files.mkdir()
        patch_bytes = b"--- a/count\n+++ b/count\n@@ -1 +1 @@\n-2\n+3\n"
        _ = (files / "fix.patch").write_bytes(patch_bytes)
        _ = (files / "database.mongoarchive.gz").write_text("business artifact")
        (files / "current.patch").symlink_to("fix.patch")
        static = self.root / "static"
        static.mkdir()
        config = self.control().cfg
        binding = config.projects["p"].model_copy(
            update={"project": static, "artifact_root": files}
        )
        config = config.model_copy(update={"projects": {"p": binding}})
        _ = (self.root / "cfg").write_text(config.model_dump_json())
        _ = self.db.workflow_runs.insert_one(
            {
                "_id": "restore-drive",
                "kind": "team",
                "project_id": "p",
                "principal_id": config.principal_id,
                "queue": {"state": "done", "outcome": "completed"},
                "drive_delivery": {
                    "state": "pending",
                    "next": 0,
                    "ids": [{"name": "a", "id": "a"}],
                },
            }
        )
        _ = self.db.workflow_runs.insert_one(
            {
                "_id": "restore-skipped",
                "drive_delivery": {"state": "needs_authorization"},
            }
        )
        for state in ("queued", "running"):
            _ = self.db.team_requests.insert_one(
                {
                    "_id": "planner-" + state,
                    "status": "received",
                    "admitted": False,
                    "input": {"goal": "original request"},
                    "planning": {"state": state, "next": 0, "chat": 42, "attempts": 1},
                }
            )
        for run, state, site in (
            ("awaiting-site", "waiting_site", "WAITING_APPROVAL"),
            ("approved-site", "waiting_site", "APPROVED"),
            ("granted-site", "waiting_site", "GRANTED"),
            ("cancelled-site", "done", "APPROVED"),
        ):
            _ = self.db.workflow_runs.insert_one(
                {
                    "_id": run,
                    "project_id": "p",
                    "principal_id": config.principal_id,
                    "queue": {
                        "state": state,
                        "outcome": "cancelled" if state == "done" else state,
                        "site": {"status": site, "reference": "site-receipt"},
                    },
                    **({"decision": "cancelled"} if state == "done" else {}),
                }
            )
        _ = self.db.approvals.insert_one(
            {
                "_id": "pending",
                "status": "APPROVED",
                "action_hash": hashlib.sha256(patch_bytes).hexdigest(),
            }
        )
        _ = self.db.sessions.insert_one(
            {"_id": "research", "role": "researcher", "fence": 17}
        )
        _ = self.db.account_leases.insert_one(
            {"_id": "account", "owner": "stale", "fence": 9}
        )
        _ = self.db.restore_control.insert_one(
            {"_id": "activation", "state": "verified"}
        )
        ctl = self.control()
        _ = ctl.create("backup-example")
        workspace = ctl.context("backup-example").project
        _ = (workspace / "notes.txt").write_text("backup evidence")
        (workspace.parent.parent / "unrelated").mkdir()
        mark_stopped()
        backup(
            uri(self),
            root,
            {
                "artifacts": files,
                "projects": static,
                "controller": self.root / "cfg",
                "policy": self.root / "policy",
            },
        )
        with self.assertRaises(ValueError):
            restore(uri(self), root, self.root / "invalid")
        _ = (workspace / "notes.txt").write_text("newer than snapshot")
        restored = self.root / "restored"
        restore(uri(other), root, restored)
        self.assertEqual((restored / "artifacts/fix.patch").read_bytes(), patch_bytes)
        self.assertEqual(
            (restored / "agentWorks/backup-example/workspace/notes.txt").read_text(),
            "backup evidence",
        )
        self.assertFalse((restored / "agentWorks/unrelated").exists())
        self.assertTrue((restored / "artifacts/current.patch").is_symlink())
        self.assertEqual(
            (restored / "artifacts/current.patch").read_bytes(), patch_bytes
        )
        self.assertEqual(
            (restored / "artifacts/database.mongoarchive.gz").read_text(),
            "business artifact",
        )
        self.assertFalse((restored / "database.mongoarchive.gz").exists())
        self.assertIsNone(
            other.db.workflow_runs.find_one(
                {"drive_delivery.state": {"$in": ["pending", "retry"]}}
            )
        )
        self.assertFalse(deliver_next(other.db, config, "p"))
        with self.assertRaises(ValueError):
            reconcile_drive(other.db, "restore-drive", "retry")
        resolved = Control(other.db, config, ctl.policy, ctl.actor)
        with (
            patch.dict(os.environ, {"AIOS_STATE_DIR": str(self.root / "unused-state")}),
            self.assertRaises(ValueError),
        ):
            _ = resolved.config("backup-example")
        with self.assertRaises(ValueError):
            _ = resolved.config("backup-example")
        with self.assertRaises(ValueError):
            resume(other.db)
        with self.assertRaisesRegex(ValueError, "staged copy"):
            activate_restore(other.db)
        for group, target in (
            ("controller", self.root / "cfg"),
            ("policy", self.root / "policy"),
            ("projects", static),
            ("artifacts", files),
            ("agentWorks/backup-example", workspace.parent),
        ):
            _ = target.rename(target.with_name(target.name + ".original"))
            _ = (restored / group).rename(target)
        with patch.dict(
            os.environ,
            {
                "AIOS_CONTROL_CONFIG": str(self.root / "cfg"),
                "AIOS_TEAM_POLICY": str(self.root / "policy"),
            },
        ):
            activate_restore(other.db)
        resume(other.db)
        self.assertFalse(plan_next(other.db, config, ctl.policy, Access(tokens={})))
        resume_site_requests(other.db, config, "p")
        self.assertEqual(
            other.db.team_requests.count_documents(
                {
                    "planning.closed_by": "restore",
                    "planning.state": "withdrawn",
                    "status": "cancelled",
                    "input.goal": "original request",
                    "planning.chat": 42,
                }
            ),
            2,
        )
        self.assertEqual(
            other.db.workflow_runs.count_documents(
                {
                    "queue.site.status": "INVALIDATED",
                    "queue.site.reference": "site-receipt",
                    "decision": "cancelled",
                    "queue.state": "done",
                }
            ),
            4,
        )
        self.assertEqual(
            (resolved.context("backup-example").project / "notes.txt").read_text(),
            "backup evidence",
        )
        _ = (resolved.context("backup-example").project / "notes.txt").write_text(
            "restored write"
        )
        original_files = workspace.parent.with_name(workspace.parent.name + ".original")
        self.assertEqual(
            (original_files / "workspace/notes.txt").read_text(), "newer than snapshot"
        )
        reconcile_drive(other.db, "restore-drive", "retry")
        updated = other.db.workflow_runs.find_one(
            {"_id": "restore-drive", **due_deliveries()}
        )
        self.assertIsNotNone(updated)
        self.assertTrue(
            other.db.workflow_runs.find_one(
                {"_id": "restore-drive", "drive_delivery.ids.0.id": "a"}
            )
        )
        with self.assertRaises(ValueError):
            reconcile_drive(other.db, "restore-drive", "retry")
        reconcile_drive(other.db, "restore-skipped", "skip")
        self.assertIsNotNone(
            other.db.workflow_runs.find_one(
                {
                    "_id": "restore-skipped",
                    "drive_delivery.state": "skipped_after_restore",
                }
            )
        )
        row = other.db.approvals.find_one({"_id": "pending"})
        assert row
        self.assertEqual(row["action_hash"], hashlib.sha256(patch_bytes).hexdigest())
        self.assertEqual(row["status"], "INVALIDATED")
        self.assertTrue(
            other.db.account_leases.find_one(
                {"_id": "account", "fence": 10, "owner": {"$exists": False}}
            )
        )
        self.assertTrue(other.db.sessions.find_one({"_id": "research", "fence": 17}))
