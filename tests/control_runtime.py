"""End-to-end acceptance for the local account handler, HTTP console and Bot transport."""

import hashlib
import json
import multiprocessing
import os
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from email import policy as mail_policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import SecretStr, TypeAdapter

from api.main import application
from core.accounts import AccountSpec
from core.control import Access, Control, Identity
from core.controller_config import Config
from core.documents import Document, document, load_document, string_field
from core.emergency import resume, stopped
from core.locks import ResourceBusy
from core.platform_handlers import send_post
from core.team_policy import Management, Role, TeamRequest
from tests.mongo_recovery import DB, AuthenticatedMongoTestCase, client
from tests.workspace import override
from tools.telegram_bot import Bot, Gateway
from workflows.publishing import Publishing


@contextmanager
def platform() -> Generator[tuple[str, list[str], list[Document]], None, None]:
    posts: list[str] = []
    attachments: list[str] = []
    calls: list[Document] = []

    class Endpoint(BaseHTTPRequestHandler):
        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

        def answer(self, data: Document) -> None:
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            _ = self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == "/2/users/me":
                self.answer({"data": {"id": "123", "username": "local"}})
            elif self.path == "/me":
                self.answer({"id": "123", "username": "reader"})
            elif self.path == "/resource":
                if self.headers.get("Authorization") != "Bearer generic-fixture":
                    self.send_error(403)
                    return
                self.answer({"text": "Scoped observation"})
            else:
                self.answer(
                    {
                        "data": {
                            "id": "700",
                            "author_id": "123",
                            "text": posts[0],
                            "attachments": {"media_keys": attachments},
                        }
                    }
                )

        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/2/tweets":
                post = load_document(raw)
                posts.append(string_field(post, "text"))
                if post.get("media"):
                    attachments.extend(
                        "3_" + key
                        for key in TypeAdapter(list[str]).validate_python(
                            document(post["media"])["media_ids"]
                        )
                    )
                self.answer({"data": {"id": "700"}})
            elif self.path == "/2/media/upload":
                self.answer({"data": {"id": "345"}})
            elif self.path.startswith("/bot"):
                if self.headers["Content-Type"].startswith("multipart/"):
                    message = BytesParser(policy=mail_policy.default).parsebytes(
                        (
                            "Content-Type: " + self.headers["Content-Type"] + "\r\n\r\n"
                        ).encode()
                        + raw
                    )
                    fields: Document = {}
                    for part in message.walk():
                        key = part.get_param("name", header="content-disposition")
                        if isinstance(key, str):
                            content = part.get_payload(decode=True)
                            if isinstance(content, bytes):
                                fields[key] = (
                                    content.decode()
                                    if key == "document"
                                    else content.decode("utf-8", errors="replace")
                                )
                else:
                    fields = load_document(raw)
                fields["method"] = self.path.rsplit("/", 1)[-1]
                calls.append(fields)
                self.answer({"ok": True, "result": {"message_id": len(calls)}})
            else:
                self.send_error(404)

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", posts, calls
        finally:
            server.shutdown()
            thread.join()


def crash_publish(uri: str, password: str, root: Path, ref: str) -> None:
    from workflows import publishing

    with client(uri, username="controller", password=password, authSource=DB) as mongo:
        cfg = Config.model_validate_json((root / "cfg").read_bytes())
        policy = Management.model_validate_json((root / "policy").read_bytes())
        ctl = Control(
            mongo[DB],
            cfg,
            policy,
            Identity(principal="admin", projects=frozenset({"p"})),
        )
        real = send_post

        def interrupted(
            spec: AccountSpec, secret: SecretStr, text: str, media: list[str]
        ) -> str:
            _ = real(spec, secret, text, media)
            os._exit(27)

        with patch.object(publishing, "send_post", interrupted):
            _ = ctl.publishing("p", root.name).publish(ref)


class ManagementFixture(AuthenticatedMongoTestCase):
    @override
    def setUp(self):
        for key, value in {
            "AIOS_STATE_DIR": str(self.root / "state"),
            "HOME": str(self.root / "home"),
        }.items():
            old = os.environ.get(key)
            if old is None:
                self.addCleanup(os.environ.pop, key, None)
            else:
                self.addCleanup(os.environ.__setitem__, key, old)
            os.environ[key] = value
        cfg = {
            "principal_id": "admin",
            "projects": {
                "p": {
                    "project_id": "p",
                    "project": str(self.root),
                    "artifact_root": str(self.root / "artifacts"),
                    "worker_path": "/usr/bin",
                }
            },
            "workers": {},
        }
        _ = (self.root / "cfg").write_text(json.dumps(cfg))
        _ = (self.root / "policy").write_text(
            json.dumps(
                {
                    "version": self.root.name,
                    "agents": {
                        "worker": {
                            "engine": "codex",
                            "home": str(self.root / "worker"),
                            "roles": ["operator"],
                        }
                    },
                }
            )
        )

    def control(self) -> Control:
        return Control(
            self.db,
            Config.model_validate_json((self.root / "cfg").read_bytes()),
            Management.model_validate_json((self.root / "policy").read_bytes()),
            Identity(principal="admin", projects=frozenset({"p"}), admin=True),
        )

    def ready(
        self, origin: str, media: tuple[str, ...] = ()
    ) -> tuple[Publishing, str, str]:
        ctl = self.control()
        service = ctl.publishing("p", self.root.name)
        ctx = service.accounts.ctx
        account = "a" + self.root.name
        ref = "post" + self.root.name
        _ = self.db.workflow_runs.insert_one(
            {
                "_id": ctx.run_id,
                "project_id": "p",
                "principal_id": "admin",
                "request_id": ctx.request_id,
                "kind": "team",
                "queue_binding": ctx.model_dump(mode="json"),
                "policy_hash": ctl.policy.fingerprint(),
                "team_roles": {"operator": "worker"},
            }
        )
        reg = ctl.team("p", ctx.request_id).registry
        _ = self.db.agents.update_one(
            {"_id": reg.key("worker")},
            {
                "$set": {
                    "probes.operator": {"state": "ready", "expires": time.time() + 120}
                }
            },
            upsert=True,
        )
        spec = AccountSpec.model_validate(
            {
                "id": account,
                "platform": "x",
                "origin": origin,
                "external_user_id": "123",
                "credential_ref": "fixture",
                "policy_version": ctl.policy.version,
                "grants": {"operator": ["read", "draft", "publish"]},
                "persona": {
                    "id": "editor",
                    "language": "zh",
                    "topics": ["events"],
                    "style": ["concise"],
                },
            }
        )
        _ = service.accounts.register(spec)
        vault = service.vault(spec)
        vault.keys.create(1)
        _ = vault.store(SecretStr("token"), 1)
        _ = service.authorize(account)
        raw = json.dumps(
            {
                "operation": "publish",
                "task_id": "editor",
                "draft_id": ref,
                "draft_version": 1,
                "account_id": account,
                "external_user_id": "123",
                "text": "周六开放",
                "media": list(media),
            }
        ).encode()
        draft = service.draft(ref, raw, ["event schedule"])
        _ = service.review(ref, string_field(draft, "draft_hash"), True)
        request = service.request(ref)
        _ = service.action(ref).decide("approve", string_field(request, "action_hash"))
        return service, account, ref


class ControlTests(ManagementFixture):
    def test_pending_task_can_retry_and_cancel(self):
        ctl = self.control()
        submitted = ctl.submit(
            "p", self.root.name, TeamRequest(objective="Summarize the observations")
        )
        run = string_field(submitted, "run_id")
        self.assertEqual(ctl.task("p", run, "resume")["status"], "waiting_worker")
        self.assertEqual(ctl.task("p", run, "cancel")["status"], "cancelled")
        self.assertEqual(ctl.task("p", run, "run")["status"], "cancelled")
        self.assertIsNone(self.db.workflow_runs.find_one({"_id": run}))

    def test_crash_after_external_acceptance_never_resends(self):
        with platform() as (origin, posts, _):
            _ = (self.root / "cover.png").write_bytes(b"\x89PNG\r\n\x1a\nfixture")
            service, account, ref = self.ready(origin, ("cover.png",))
            proc = multiprocessing.get_context("spawn").Process(
                target=crash_publish, args=(self.uri, self.password, self.root, ref)
            )
            proc.start()
            proc.join(20)
            self.assertEqual(proc.exitcode, 27)
            self.assertEqual(posts, ["周六开放"])
            self.assertEqual(service.action(ref).show()["status"], "EXECUTING")
            with self.assertRaises(ValueError):
                _ = service.publish(ref)
            self.assertEqual(service.reconcile(ref)["status"], "UNKNOWN")
            rows = service.action(ref).rows
            scope = service.action(ref).scope
            self.assertEqual((rows.find_one(scope) or {})["media_ids"], ["345"])
            _ = rows.update_one(scope, {"$set": {"media_ids": ["678"]}})
            with self.assertRaises(ValueError):
                _ = service.reconcile(ref, "700")
            _ = rows.update_one(scope, {"$set": {"media_ids": ["345"]}})
            self.assertEqual(service.reconcile(ref, "700")["status"], "PUBLISHED")
            _ = self.db.publications.delete_one(service.action(ref).scope)
            self.assertEqual(service.publish(ref)["external_post_id"], "700")
            self.assertEqual(
                self.db.publications.count_documents(service.action(ref).scope), 1
            )
            self.assertEqual(len(posts), 1)
            with (
                service.accounts.lease(account),
                self.assertRaises(ResourceBusy),
                service.accounts.lease(account, recovery=True),
            ):
                self.fail("Live account lease transferred")

    def test_account_denials_revoke_and_stop(self):
        with platform() as (origin, posts, _):
            service, account, ref = self.ready(origin)
            for role, wrong in (("reviewer", origin), ("operator", origin + "/other")):
                with self.assertRaises(ValueError):
                    _ = service.accounts.permission(
                        account, TypeAdapter(Role).validate_python(role), "read", wrong
                    )
            _ = service.revoke(account)
            self.assertEqual(service.revoke(account)["status"], "REVOKED")
            with self.assertRaises(ValueError):
                _ = service.publish(ref)
            self.assertEqual(service.action(ref).show()["status"], "INVALIDATED")
            self.assertEqual(posts, [])
            _ = self.control().stop()
            self.assertTrue(stopped())
            with self.assertRaises(ValueError):
                _ = self.control().create("blocked")
            resume(self.db)
            self.assertFalse(stopped())

    def test_http_identity_dashboard_and_bot_redelivery(self):
        ctl = self.control()
        token = "local-fixture-token" * 3
        service = "service-fixture" * 3
        access = Access.model_validate(
            {
                "tokens": {
                    hashlib.sha256(token.encode()).hexdigest(): ctl.actor.model_dump(),
                    hashlib.sha256(service.encode()).hexdigest(): {
                        "principal": "svc",
                        "projects": ["p"],
                        "service": True,
                    },
                },
                "telegram": {"123": ctl.actor.model_dump()},
                "bot_id": 99,
            }
        )
        with (
            TestClient(application(self.db, ctl.cfg, ctl.policy, access)) as http,
            platform() as (origin, _, calls),
        ):
            self.assertEqual(http.get("/projects").status_code, 401)
            headers = {"Authorization": "Bearer " + token}
            self.assertEqual(http.get("/projects", headers=headers).status_code, 200)
            self.assertEqual(
                http.post(
                    "/projects", headers=headers, json={"name": "console"}
                ).status_code,
                200,
            )
            self.assertIn(
                "console",
                TypeAdapter(list[str]).validate_json(
                    http.get("/projects", headers=headers).content
                ),
            )
            self.assertEqual(
                http.get("/tasks?project=foreign", headers=headers).status_code, 403
            )
            self.assertEqual(
                http.post(
                    "/admin/stop", headers={"Authorization": "Bearer " + service}
                ).status_code,
                403,
            )
            self.assertEqual(http.get("/", headers=headers).status_code, 200)
            gateway = Gateway(
                self.db, ctl.cfg, ctl.policy, access, Bot("fixture", origin)
            )
            msg: Document = {
                "update_id": 1,
                "message": {
                    "message_id": 11,
                    "chat": {"id": 123, "type": "private"},
                    "from": {"id": 123, "is_bot": False},
                    "text": "/projects",
                },
            }
            gateway.message(msg)
            gateway.message(msg)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["chat_id"], 123)
            self.assertIn("console", string_field(calls[0], "text"))
