"""End-to-end acceptance for the local account handler, HTTP console and Bot transport."""

import hashlib
import json
import multiprocessing
import os
import subprocess
import threading
import time
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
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
from core.model_manager import ModelManager, WaitingMaster
from core.platform_handlers import send_post
from core.project_permissions import (
    BrowserSites,
    PermissionEdit,
    PermissionView,
    session_permissions,
)
from core.team_policy import Management, Proposal, Role, TeamRequest
from tests.mongo_recovery import DB, AuthenticatedMongoTestCase, client
from tests.team_runtime import provider
from tests.workspace import override
from tools.hermes_team import ManagementCall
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
    def test_stop_preserves_admitted_request_history(self):
        prefix = self.root.name
        finished, pending = prefix + "-finished", prefix + "-pending"
        _ = self.db.team_requests.insert_many([
            {"_id": finished, "status": "received"},
            {"_id": pending, "status": "waiting_worker"},
        ])
        _ = self.db.workflow_runs.insert_one(
            {"_id": finished, "queue": {"state": "done", "outcome": "completed"}}
        )
        _ = self.control().stop()
        resume(self.db)
        for key, status in ((finished, "received"), (pending, "cancelled")):
            self.assertIsNotNone(self.db.team_requests.find_one({"_id": key, "status": status}))

    def test_new_projects_use_named_private_directories_without_adopting_existing_files(
        self,
    ):
        ctl = self.control()
        root = Path.home() / "work/agentWorks"
        with ThreadPoolExecutor(max_workers=3) as pool:
            records = list(pool.map(ctl.create, ["alpha"] * 3))
        self.assertEqual(
            records, [{"project_id": "alpha", "directory": str(root / "alpha")}] * 3
        )
        ctx = ctl.context("alpha")
        self.assertEqual(ctx.project, root / "alpha/workspace")
        self.assertTrue((ctx.project / ".git/HEAD").is_file())
        self.assertEqual(ctx.artifact_root, root / "alpha/artifacts")
        self.assertTrue((root / "alpha/artifacts").is_dir())
        other = Control(self.db, ctl.cfg, ctl.policy, Identity(principal="another"))
        independent = Path(string_field(other.create("alpha"), "directory"))
        self.assertEqual(independent.parent, root)
        self.assertNotEqual(independent, root / "alpha")
        self.assertEqual(str(independent), other.create("alpha")["directory"])
        _ = (root / "alpha").rename(root / "temporarily-moved")
        third = Control(self.db, ctl.cfg, ctl.policy, Identity(principal="third"))
        self.assertNotEqual(third.create("alpha")["directory"], str(root / "alpha"))
        self.assertFalse((root / "alpha").exists())
        (root / "mine").mkdir()
        _ = (root / "mine/notes").write_text("keep")
        self.assertNotEqual(ctl.create("mine")["directory"], str(root / "mine"))
        self.assertEqual([p.name for p in (root / "mine").iterdir()], ["notes"])
        (root / "linked").symlink_to(self.root, target_is_directory=True)
        self.assertNotEqual(ctl.create("linked")["directory"], str(root / "linked"))
        self.assertFalse((self.root / "workspace").exists())
        with self.assertRaises(ValueError):
            _ = ctl.create("../elsewhere")

        with (
            patch("core.control.subprocess.run", side_effect=subprocess.CalledProcessError(1, "git")),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            _ = ctl.create("interrupted")
        self.assertNotIn("interrupted", ctl.projects())
        self.assertEqual(ctl.create("interrupted")["directory"], str(root / "interrupted"))
        self.assertTrue((root / "interrupted/workspace/.git/HEAD").is_file())

        old_binding = ctl.cfg.projects["p"].model_copy(update={"project_id": "legacy"})
        _ = self.db.control_projects.insert_one(
            {
                "name": "legacy",
                "principal_id": ctl.actor.principal,
                "binding": old_binding.model_dump(mode="json"),
            }
        )
        self.assertEqual(ctl.create("legacy"), {"project_id": "legacy"})
        self.assertEqual(ctl.context("legacy").project, old_binding.project)
        self.assertFalse((root / "legacy").exists())

    def test_dynamic_project_browser_uses_its_owners_permissions(self):
        ctl = self.control()
        other = Control(self.db, ctl.cfg, ctl.policy, Identity(principal="other", admin=True))
        name, key = "research", "browser:docs"
        origin = "https://docs.example.org"
        for actor in (ctl, other):
            _ = actor.create(name)
            _ = self.db.control_projects.update_one(
                {"principal_id": actor.actor.principal, "name": name},
                {"$set": {"project_tools": {key: {
                    "chrome": "/test/chrome", "origin": origin,
                }}}},
            )
        config = ctl.config(name)
        scope = config.permission_project(name)
        self.assertNotEqual(scope, other.config(name).permission_project(name))
        args = config.tool_servers()[name][key].args
        self.assertEqual(args[args.index("--permission-project") + 1], scope)
        project_dir = Path.home() / "work/agentWorks" / name
        self.assertEqual(args[args.index("--root") + 1], str(project_dir / "browsers"))
        self.assertEqual(args[args.index("--permission-root") + 1], str(project_dir / "settings"))
        self.assertEqual(args[args.index("--resource-root") + 1], str(ctl.cfg.resource_root))
        current = ctl.permissions(name)
        settings = current.permissions.model_copy(update={"browsers": {key: BrowserSites(local=False, origins=())}})
        _ = ctl.permissions(name, PermissionEdit(revision=current.revision, permissions=settings))
        self.assertEqual(ctl.permissions(name).permissions.browsers[key].allowed, ())
        self.assertEqual(other.permissions(name).permissions.browsers[key].allowed, (origin,))
        self.assertTrue((project_dir / "settings/permissions" / (scope + ".json")).is_file())
        _ = self.db.control_projects.update_one(
            {"principal_id": ctl.actor.principal, "name": name},
            {"$set": {"project_tools." + key + ".root": str(self.root / "outside")}},
        )
        with self.assertRaisesRegex(ValueError, "inside the project"):
            _ = ctl.config(name)

    def test_gui_permissions_scope_versions_and_active_sessions(self):
        ctl = self.control()
        raw = ctl.cfg.model_dump(mode="json")
        raw["resource_root"] = str(self.root / "resources")
        raw["project_tools"] = {
            "p": {
                "browser:docs": {
                    "root": str(self.root),
                    "chrome": "/test/chrome",
                    "origin": "https://example.org",
                }
            }
        }
        cfg = Config.model_validate_json(json.dumps(raw))
        tokens = {name: name * 40 for name in ("admin", "reader", "service", "other")}
        actors = {
            name: Identity(
                principal=name,
                admin=name != "reader",
                service=name == "service",
                projects=frozenset({"other" if name == "other" else "p"}),
            )
            for name in tokens
        }
        access = Access(
            tokens={
                hashlib.sha256(token.encode()).hexdigest(): actors[name]
                for name, token in tokens.items()
            }
        )
        path = "/projects/p/permissions"
        headers = {"Authorization": "Bearer " + tokens["admin"]}
        with TestClient(application(self.db, cfg, ctl.policy, access)) as http:
            initial = PermissionView.model_validate_json(
                http.get(path, headers=headers).content
            )
            body = load_document(initial.model_dump_json(exclude={"local_sites"}))
            self.assertEqual(initial.local_sites, [])
            for name in ("reader", "service", "other"):
                denied = {"Authorization": "Bearer " + tokens[name]}
                self.assertEqual(http.get(path, headers=denied).status_code, 403)
                self.assertEqual(
                    http.put(path, headers=denied, json=body).status_code, 403
                )
            self.assertEqual(http.get(path).status_code, 401)
            browsers = document(document(body["permissions"])["browsers"])
            browser = document(browsers["browser:docs"])
            browser["local"] = True
            self.assertEqual(
                http.put(path, headers=headers, json=body).status_code, 409
            )
            browser["local"] = False
            for invalid in (
                "http://a.example",
                "https://a.example/file",
                "https://127.0.0.1",
                "https://u@a.example",
                "https://*.example.org",
            ):
                browser["origins"] = [invalid]
                self.assertEqual(
                    http.put(path, headers=headers, json=body).status_code, 422
                )
            browser["origins"] = []
            with session_permissions(cfg.resource_root, "p"):
                self.assertEqual(
                    http.put(path, headers=headers, json=body).status_code, 423
                )
            self.assertEqual(
                http.put(path, headers=headers, json=body).status_code, 200
            )
            self.assertEqual(
                http.put(path, headers=headers, json=body).status_code, 412
            )
        with TestClient(application(self.db, cfg, ctl.policy, access)) as reopened:
            saved = PermissionView.model_validate_json(
                reopened.get(path, headers=headers).content
            )
            self.assertEqual(saved.permissions.browsers["browser:docs"].allowed, ())

    def test_claude_cli_model_settings_and_dispatch(self):
        ctl = self.control()
        (Path.home() / ".claude").mkdir(parents=True)
        exe = self.root / "claude"
        _ = exe.write_text("""#!/usr/bin/python3
import json, os, sys
args = sys.argv[1:]
assert args[args.index("--tools") + 1] == ""
assert "--safe-mode" in args and "--strict-mcp-config" in args
assert "AIOS_MONGO_URI" not in os.environ and os.getcwd() == "/job"
prompt = json.load(sys.stdin)
model = args[args.index("--model") + 1]
functions = prompt["available_functions"]
answer = {"name": functions[0]["function"]["name"], "arguments": {}} if functions else {"kind": "question", "mode": "single"}
print(json.dumps({"type":"result","subtype":"success","is_error":False,"result":json.dumps(answer),
                  "modelUsage":{model if model != "claude-mismatch" else "unexpected":{}},
                  "usage":{"input_tokens":3,"cache_read_input_tokens":2,"output_tokens":1}}))
""")
        exe.chmod(0o700)
        settings = ctl.policy.model_dump()
        settings.update(
            primary="master",
            profiles={
                "master": {
                    "provider": "anthropic",
                    "auth": "claude_cli",
                    "model": "claude-first",
                    "claude_executable": exe,
                    "quota_group": "subscription",
                    "classes": ["public"],
                    "max_calls": 10,
                }
            },
        )
        policy = Management.model_validate(settings)
        token = "test-claude-primary-console-token"
        access = Access(tokens={hashlib.sha256(token.encode()).hexdigest(): ctl.actor})
        headers = {"Authorization": "Bearer " + token}
        path = "/admin/models/master/claude-model?project=p"
        with TestClient(application(self.db, ctl.cfg, policy, access)) as http:
            self.assertEqual(
                http.put(
                    path, headers=headers, json={"model": "claude-second"}
                ).status_code,
                200,
            )
            self.assertEqual(
                http.put(
                    path, headers=headers, json={"model": "claude-mismatch"}
                ).status_code,
                409,
            )
            models = load_document(
                http.get("/models?project=p", headers=headers).content
            )
            self.assertIn("claude-second", str(models["profiles"]))
        manager = ModelManager(self.db, policy)
        self.assertEqual(manager.profile("master").model, "claude-second")
        decision = manager.decide(
            "cli-tool-request",
            "public",
            {},
            ManagementCall,
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "mcp__aios_orchestrator__list_agents",
                        "parameters": {"type": "object"},
                    },
                }
            ],
        )
        self.assertEqual(decision.name, "mcp__aios_orchestrator__list_agents")
        receipt = self.db.model_usage.find_one({"run_id": "cli-tool-request"})
        assert receipt
        self.assertEqual(
            (receipt["actual_model"], receipt["tokens"]), ("claude-second", 6)
        )
        with self.assertRaises(WaitingMaster):
            _ = manager.decide("private", "restricted", {}, ManagementCall)

    def test_model_group_limit_administration_and_dispatch(self):
        ctl = self.control()
        token = "model-quota-admin" * 3
        reader = "model-quota-reader" * 3
        access = Access(
            tokens={
                hashlib.sha256(token.encode()).hexdigest(): ctl.actor,
                hashlib.sha256(reader.encode()).hexdigest(): ctl.actor.model_copy(
                    update={"admin": False}
                ),
            }
        )
        headers = {"Authorization": "Bearer " + token}
        reader_headers = {"Authorization": "Bearer " + reader}
        path = "/admin/model-groups/shared-master/call-limit?project=p"
        with provider() as (url, calls):
            profile = {
                "provider": "fixture",
                "model": "main",
                "endpoint": url,
                "auth": "local",
                "quota_group": "shared-master",
            }
            policy = Management.model_validate(
                {
                    "version": "quota",
                    "agents": {},
                    "primary": "first",
                    "approved_fallback": "second",
                    "profiles": {
                        "first": profile,
                        "second": {**profile, "model": "backup"},
                        "tokens": {
                            **profile,
                            "quota_group": "token-limited",
                            "token_budget": 9,
                        },
                    },
                }
            )
            manager = ModelManager(self.db, policy)
            key = manager.daily_group_key("shared-master")
            _ = self.db.model_budgets.insert_one(
                {"_id": key, "calls": 50, "pending": 0, "unknown": 0, "tokens": 100}
            )
            with TestClient(
                application(self.db, ctl.cfg, policy, access), headers=headers
            ) as http:

                def limits():
                    return load_document(http.get("/models?project=p").content)[
                        "call_limits"
                    ]

                self.assertEqual(
                    limits(),
                    [
                        {"group": "shared-master", "max_calls": None, "calls": 50},
                        {"group": "token-limited", "max_calls": None, "calls": 0},
                    ],
                )
                self.assertNotIn(
                    "call_limits",
                    load_document(
                        http.get("/models?project=p", headers=reader_headers).content
                    ),
                )
                self.assertEqual(
                    http.put(
                        path, headers=reader_headers, json={"max_calls": 0}
                    ).status_code,
                    403,
                )
                for invalid in (
                    {},
                    {"max_calls": -1},
                    {"max_calls": True},
                    {"max_calls": "3"},
                    {"max_calls": 1000001},
                ):
                    self.assertEqual(http.put(path, json=invalid).status_code, 422)
                self.assertEqual(
                    http.put(
                        path.replace("shared-master", "unknown"), json={"max_calls": 0}
                    ).status_code,
                    404,
                )
                _ = manager.decide("past-fifty", "public", {}, Proposal)
                self.assertTrue(
                    self.db.model_usage.find_one(
                        {"run_id": "past-fifty", "status": "ok", "tokens": 9}
                    )
                )
                self.assertEqual(
                    http.put(path, json={"max_calls": 52}).status_code, 200
                )
                _ = manager.decide("last-slot", "public", {}, Proposal, probe="second")
                with self.assertRaises(WaitingMaster):
                    _ = manager.decide("full", "public", {}, Proposal)
                self.assertEqual(len(calls), 2)
                self.assertEqual(http.put(path, json={"max_calls": 0}).status_code, 200)
                with self.assertRaises(WaitingMaster):
                    _ = manager.decide("paused", "public", {}, Proposal, probe="second")
                _ = manager.decide("tokens", "public", {}, Proposal, probe="tokens")
                with self.assertRaises(WaitingMaster):
                    _ = manager.decide(
                        "no-tokens", "public", {}, Proposal, probe="tokens"
                    )
                self.assertEqual(len(calls), 3)
                self.assertEqual(
                    http.put(path, json={"max_calls": None}).status_code, 200
                )
                _ = ModelManager(self.db, policy).decide(
                    "resumed", "public", {}, Proposal
                )
                self.assertEqual(
                    limits(),
                    [
                        {"group": "shared-master", "max_calls": None, "calls": 53},
                        {"group": "token-limited", "max_calls": None, "calls": 1},
                    ],
                )
                self.assertIsNotNone(
                    self.db.model_budgets.find_one(
                        {"_id": key, "pending": 0, "tokens": 127}
                    )
                )

    def test_project_worker_settings_are_scoped_and_enforced(self):
        ctl = self.control()
        actors = {
            "admin": ctl.actor,
            "user": ctl.actor.model_copy(update={"admin": False}),
            "service": ctl.actor.model_copy(update={"service": True}),
            "other": ctl.actor.model_copy(update={"projects": frozenset({"other"})}),
        }
        access = Access(tokens={hashlib.sha256((name * 40).encode()).hexdigest(): actor for name, actor in actors.items()})
        path = "/projects/p/workers"
        headers = {"Authorization": "Bearer " + "admin" * 40}
        with TestClient(application(self.db, ctl.cfg, ctl.policy, access)) as http:
            self.assertEqual(http.get(path).status_code, 401)
            self.assertIsNone(load_document(http.get(path, headers=headers).content)["workers"])
            for name in ("user", "service", "other"):
                self.assertEqual(http.put(path, headers={"Authorization": "Bearer " + name * 40}, json={"workers": {}}).status_code, 403)
            self.assertEqual(http.put(path, headers=headers, json={"workers": {"missing": None}}).status_code, 409)
            result = http.put(path, headers=headers, json={"workers": {"worker": "project-model"}})
            self.assertEqual(result.status_code, 200)
            self.assertEqual(ctl.team("p", "task").registry.roster.model_for("worker"), "project-model")
            self.assertEqual(http.put(path, headers=headers, json={"workers": {}}).status_code, 200)
            self.assertFalse(ctl.team("p", "task").registry.inventory("internal"))
            self.assertEqual(http.put(path, headers=headers, json={"workers": None}).status_code, 200)
            self.assertTrue(ctl.team("p", "task").registry.inventory("internal"))

    def test_project_limits_api(self):
        ctl = self.control()
        actors = {
            "admin": ctl.actor,
            "user": ctl.actor.model_copy(update={"admin": False}),
            "other": ctl.actor.model_copy(update={"projects": frozenset({"other"})}),
        }
        access = Access(
            tokens={
                hashlib.sha256((name * 40).encode()).hexdigest(): actor
                for name, actor in actors.items()
            }
        )

        def auth(name: str) -> dict[str, str]:
            return {"Authorization": "Bearer " + name * 40}

        path = "/projects/p/limits"
        with TestClient(application(self.db, ctl.cfg, ctl.policy, access)) as http:
            for name in ("user", "other"):
                self.assertEqual(
                    http.put(path, headers=auth(name), json={}).status_code, 403
                )
            self.assertEqual(
                http.put(
                    path, headers=auth("admin"), json={"daily_calls": -1}
                ).status_code,
                422,
            )
            response = http.put(path, headers=auth("admin"), json={"daily_events": 0})
            self.assertEqual(response.status_code, 200)
            denied = http.post(
                "/tasks",
                headers=auth("user"),
                json={
                    "project": "p",
                    "request": "r",
                    "task": {"objective": "Explain this term"},
                },
            )
            self.assertEqual(denied.status_code, 429)
            self.assertEqual(load_document(denied.content)["limit"], "daily_events")
            self.assertEqual(
                load_document(http.get(path, headers=auth("admin")).content)["events"],
                0,
            )
            self.assertFalse(self.db.team_requests.find_one({"request_id": "r"}))

    def test_telegram_project_permissions_and_web_share_policy(self):
        ctl = self.control()
        cfg = ctl.cfg.model_dump(mode="json")
        cfg["resource_root"] = str(self.root / "locks")
        cfg["project_tools"] = {
            "p": {
                "desktop:77": {
                    "root": str(self.root),
                    "grant_file": str(self.root / "grant"),
                },
                "browser:docs": {
                    "root": str(self.root),
                    "chrome": "/test/chrome",
                    "site": str(self.root / "site"),
                },
                "browser:remote": {
                    "root": str(self.root),
                    "chrome": "/test/chrome",
                    "origin": "https://remote.example",
                },
            }
        }
        config = Config.model_validate_json(json.dumps(cfg))
        token = "permission-test-operator" * 2
        access = Access(
            tokens={hashlib.sha256(token.encode()).hexdigest(): ctl.actor},
            telegram={
                "701": ctl.actor,
                "702": Identity(principal="reader", projects=frozenset({"p"})),
                "703": Identity(principal="outside", admin=True),
                "704": Identity(
                    principal="svc", admin=True, service=True, projects=frozenset({"p"})
                ),
            },
            bot_id=71,
        )
        path = "/projects/p/permissions"
        with (
            TestClient(
                application(self.db, config, ctl.policy, access),
                headers={"Authorization": "Bearer " + token},
            ) as http,
            platform() as (origin, _, calls),
        ):
            gateway = Gateway(
                self.db, config, ctl.policy, access, Bot("fixture", origin)
            )

            def send(
                number: int, text: str, *, chat: int = 701, room: str = "private"
            ) -> str:
                count = len(calls)
                gateway.message(
                    {
                        "update_id": number,
                        "message": {
                            "message_id": number,
                            "chat": {"id": chat, "type": room},
                            "from": {"id": chat, "is_bot": False},
                            "text": text,
                        },
                    }
                )
                if len(calls) == count:
                    return ""
                reply = calls[-1]
                field = "document" if reply["method"] == "sendDocument" else "text"
                return string_field(reply, field)

            def web() -> PermissionView:
                response = http.get(path)
                self.assertEqual(response.status_code, 200)
                return PermissionView.model_validate_json(response.content)

            _ = send(1, "/use p")
            # A previously selected project may have been removed from this admin's grants.
            _ = self.db.bot_preferences.update_one(
                {"_id": "71/703"}, {"$set": {"project": "p"}}, upsert=True
            )
            self.assertNotIn("desktop:77", send(1, "/permissions", chat=702))
            self.assertNotIn("desktop:77", send(2, "/permissions", chat=703))
            self.assertEqual(send(3, "/permissions", chat=704), "")
            self.assertEqual(send(4, "/permissions", room="group"), "")
            allow_writer = "/permissions allow desktop:77 writer"
            self.assertNotIn("已保存", send(5, allow_writer, chat=702))
            self.assertIn("先发送 /permissions", send(6, allow_writer))
            self.assertIn("browser:docs", send(7, "/permissions"))
            self.assertIn("已保存", send(8, allow_writer))
            self.assertEqual(
                web().permissions.desktops["desktop:77"], ("editor", "writer")
            )
            grant = "/permissions allow browser:docs https://Docs.Example:443/"
            self.assertIn("https://docs.example", send(9, grant))
            self.assertIn("已保存", send(10, "/permissions deny browser:docs local"))
            current = web()
            self.assertEqual(
                current.permissions.browsers["browser:docs"].allowed,
                ("https://docs.example",),
            )

            body = load_document(current.model_dump_json(exclude={"local_sites"}))
            browsers = document(document(body["permissions"])["browsers"])
            document(browsers["browser:docs"])["origins"] = ["https://web.example"]
            self.assertEqual(http.put(path, json=body).status_code, 200)
            self.assertEqual(send(9, grant), "")
            self.assertIn("重新发送 /permissions", send(11, grant))
            self.assertEqual(
                web().permissions.browsers["browser:docs"].origins,
                ("https://web.example",),
            )
            self.assertIn("https://web.example", send(12, "/permissions"))
            with session_permissions(config.resource_root, "p"):
                self.assertIn("会话", send(13, "/permissions deny desktop:77 writer"))
            for number, args in enumerate(
                (
                    "allow browser:docs http://127.0.0.1",
                    "allow browser:remote local",
                    "allow desktop:77 shell",
                    "allow browser:foreign https://example.org",
                    "allow",
                ),
                14,
            ):
                self.assertNotIn("已保存", send(number, "/permissions " + args))
            self.assertEqual(
                web().permissions.desktops["desktop:77"], ("editor", "writer")
            )
            self.assertIn("已保存", send(19, "/permissions deny desktop:77 writer"))
            self.assertIn(
                "已保存", send(20, "/permissions deny browser:docs https://web.example")
            )
            self.assertEqual(web().permissions.browsers["browser:docs"].allowed, ())
            self.assertIn("已保存", send(21, "/permissions allow browser:docs local"))
            self.assertTrue(web().permissions.browsers["browser:docs"].local)
            self.assertEqual(web().permissions.desktops["desktop:77"], ("editor",))

            with patch.object(
                gateway.bot, "call", side_effect=ValueError("Mock delivery failed")
            ):
                self.assertEqual(send(22, "/permissions"), "")
            self.assertIn("先发送 /permissions", send(23, allow_writer))
            self.assertEqual(web().permissions.desktops["desktop:77"], ("editor",))

            # Verify long views are fully delivered, including the last origin.
            many = [f"https://{'a' * 52}{n}.example" for n in range(64)]
            body = load_document(web().model_dump_json(exclude={"local_sites"}))
            browsers = document(document(body["permissions"])["browsers"])
            document(browsers["browser:docs"])["origins"] = many
            self.assertEqual(http.put(path, json=body).status_code, 200)
            self.assertIn(many[-1], send(24, "/permissions"))
            self.assertEqual(calls[-1]["method"], "sendDocument")
            self.assertIn("达到上限", send(25, grant))
            self.assertEqual(
                web().permissions.browsers["browser:docs"].origins, tuple(many)
            )

            _ = send(26, "/new permissions-empty")
            _ = send(27, "/use permissions-empty")
            self.assertIn("先发送 /permissions", send(28, allow_writer))
            self.assertIn("尚未登记", send(29, "/permissions"))
            _ = send(30, "/use p")
            self.assertIn("先发送 /permissions", send(31, allow_writer))
            with (
                patch("tools.telegram_permissions._summary", side_effect=RuntimeError),
                self.assertRaises(RuntimeError),
            ):
                _ = send(32, "/permissions")
            self.assertIn("已被领取", send(32, "/permissions"))
            self.assertEqual(send(32, "/permissions"), "")
            self.assertIn("先发送 /permissions", send(33, allow_writer))
            self.assertEqual(web().permissions.desktops["desktop:77"], ("editor",))

    def test_telegram_help_uses_private_chat_identity(self):
        ctl = self.control()
        access = Access(
            tokens={},
            bot_id=72,
            telegram={
                "801": ctl.actor,
                "802": Identity(principal="telegram-802"),
                "803": Identity(principal="service", service=True),
            },
        )
        with platform() as (origin, _, calls):
            gateway = Gateway(
                self.db, ctl.cfg, ctl.policy, access, Bot("fixture", origin)
            )

            def send(chat: int, number: int, text: str, room: str = "private") -> None:
                gateway.message(
                    {
                        "update_id": number,
                        "message": {
                            "message_id": number,
                            "chat": {"id": chat, "type": room},
                            "from": {"id": chat, "is_bot": False},
                            "text": text,
                        },
                    }
                )

            send(801, 1, "/help")
            admin_help = string_field(calls[-1], "text")
            self.assertIn("/permissions", admin_help)
            self.assertIn("/stopall", admin_help)
            self.assertNotIn("/fix", admin_help)
            send(801, 1, "/help")
            self.assertEqual(len(calls), 1)
            send(802, 2, "/help")
            user_help = string_field(calls[-1], "text")
            self.assertIn("/projects", user_help)
            self.assertIn("/new", user_help)
            self.assertIn("/fix", user_help)
            self.assertNotIn("/permissions", user_help)
            self.assertNotIn("/stopall", user_help)
            send(802, 3, "/start")
            self.assertEqual(string_field(calls[-1], "text"), user_help)
            send(801, 4, "/typo")
            self.assertIn("/help", string_field(calls[-1], "text"))
            send(803, 5, "/help")
            send(804, 6, "/help")
            send(801, 7, "/help", "group")
            self.assertEqual([call["method"] for call in calls], ["sendMessage"] * 4)
            self.assertEqual(self.db.bot_jobs.count_documents({"bot_id": 72}), 0)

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
