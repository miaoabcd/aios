"""Restore to a second standalone, PKCE on loopback, and login in a dedicated Chromium desktop."""

import hashlib
import json
import os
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
from core.documents import string_field
from core.emergency import mark_stopped
from core.platform_handlers import AuthRequired, profile_dir, site_access
from tests import control_runtime
from tests.gui import chrome_executable
from tests.mongo_recovery import AuthenticatedMongoTestCase
from tests.workspace import override
from tools.operations import backup, restore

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
    def test_restore_artifacts_approval_state_indices_and_instance(self):
        RestoreTarget.setUpClass()
        self.addCleanup(RestoreTarget.doClassCleanups)
        other = RestoreTarget()
        root = self.root / "archive"
        files = self.root / "evidence"
        files.mkdir()
        patch_bytes = b"--- a/count\n+++ b/count\n@@ -1 +1 @@\n-2\n+3\n"
        _ = (files / "fix.patch").write_bytes(patch_bytes)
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
                "controller": self.root / "cfg",
                "policy": self.root / "policy",
            },
        )
        with self.assertRaises(ValueError):
            restore(uri(self), root, self.root / "invalid")
        restored = self.root / "restored"
        restore(uri(other), root, restored)
        self.assertEqual((restored / "artifacts/fix.patch").read_bytes(), patch_bytes)
        self.assertEqual((restored / "agentWorks/backup-example/workspace/notes.txt").read_text(), "backup evidence")
        self.assertFalse((restored / "agentWorks/unrelated").exists())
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
