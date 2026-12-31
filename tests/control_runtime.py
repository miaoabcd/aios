"""End-to-end acceptance for the local account handler, HTTP console and Bot transport."""

import hashlib
import json
import multiprocessing
import os
import subprocess
import threading
import time
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from email import policy as mail_policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

from fastapi.testclient import TestClient
from pydantic import SecretStr, TypeAdapter
from pymongo.collection import Collection
from pymongo.cursor import Cursor
from pymongo.errors import PyMongoError

from api.main import application
from core.accounts import AccountSpec
from core.control import Access, Control, Identity
from core.controller_config import Config
from core.documents import (
    Document,
    document,
    is_document,
    load_document,
    string_field,
)
from core.emergency import resume, stopped
from core.history import claim_probes, maintain
from core.locks import ResourceBusy
from core.model_manager import ModelManager, WaitingMaster, reconcile_reservations
from core.platform_handlers import send_post
from core.project_budget import ProjectLimits, charge_id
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
from tools.hermes_team import ManagementCall, plan_with_hermes
from tools.team import Arguments as TeamArguments
from tools.team import execute as team_command
from tools.telegram_bot import Bot, Gateway
from workflows.plans import ResultVerificationError, StoreUnavailable
from workflows.publishing import Publishing
from workflows.verification import RecoveryError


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
        self, origin: str, media: tuple[str, ...] = (), *, approve: bool = True,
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
        if approve:
            request = service.request(ref)
            _ = service.action(ref).decide("approve", string_field(request, "action_hash"))
        return service, account, ref


class ControlTests(ManagementFixture):
    def test_operational_status_is_admin_only_and_reports_stalls(self):
        from core.production_health import heartbeat

        ctl = self.control()
        access = Access(tokens={hashlib.sha256((k*40).encode()).hexdigest(): v for k,v in (
            ("a",ctl.actor), ("b", Identity(principal="member",projects=frozenset({"p"}))))})
        with TestClient(application(self.db, ctl.cfg, ctl.policy, access)) as client:
            def check(key: str):
                return client.get("/health/production", headers={"Authorization": "Bearer " + key*40})

            self.assertEqual(check("b").status_code, 403)
            heartbeat(self.db,"orchestrator")
            heartbeat(self.db,"worker")
            self.assertEqual(load_document(check("a").content)["status"], "ready")
            _ = self.db.service_health.update_one({"_id":"worker"}, {"$set":{"at":0}})
            _ = self.db.project_schedules.insert_one({"_id":"never-due-test","next_at":1,"enabled":True})
            self.addCleanup(self.db.project_schedules.delete_one, {"_id":"never-due-test"})
            data = load_document(check("a").content)
            self.assertEqual(data["status"], "degraded")
            self.assertEqual(data["stale"], ["worker"])
            self.assertEqual(document(data["issues"])["overdue_schedules"], 1)
            self.assertNotIn("never-due-test", str(data))
            _ = self.db.workflow_runs.insert_one({"_id":"drive-delay","kind":"team",
                "queue":{"state":"done","outcome":"completed"},
                "drive_delivery":{"state":"retry","attempts":8,"next":time.time()+60}})
            self.addCleanup(self.db.workflow_runs.delete_one, {"_id":"drive-delay"})
            self.assertEqual(document(load_document(check("a").content)["issues"])["drive_delayed"], 1)

    def test_read_only_inventory_skips_secrets_and_symlinks(self):
        from tools.storage_report import inventory

        project = self.root / "inventory"
        final = project / "workspace" / "交付"
        final.mkdir(parents=True)
        _ = (final / "draft").write_bytes(b"ok")
        hidden = project / "settings"
        hidden.mkdir()
        _ = (hidden / "token").write_bytes(b"do not read")
        (final / "link").symlink_to(hidden, target_is_directory=True)
        (final / "token").symlink_to(hidden / "token")
        report = inventory(project)
        self.assertEqual(report["deliveries"], {"files":1,"bytes":2})
        self.assertNotIn("token", str(report))
        self.assertTrue((final / "draft").is_file())


    def test_hermes_records_a_reviewed_draft_for_human_approval(self):
        executable = os.environ.get("AIOS_HERMES_EXECUTABLE")
        if executable is None:
            current_home = Path.home()
            from pwd import getpwuid

            installed = Path(getpwuid(os.getuid()).pw_dir)
            (facts,) = (installed / ".hermes/installs").glob("*/facts.json")
            self.assertNotEqual(current_home, installed)
            packages = document(load_document(facts.read_bytes())["packages"])
            executable = str(
                Path(string_field(document(packages["venv"]), "environment"))
                / "bin/hermes"
            )
        policy_path = self.root / "policy"
        policy = self.control().policy.model_copy(
            update={"hermes_executable": Path(executable)}
        )
        _ = policy_path.write_text(policy.model_dump_json())
        with platform() as (origin, posts, _calls):
            service, _, ref = self.ready(origin, approve=False)
            team = self.control().team("p", service.accounts.ctx.request_id)
            req = team.intent(TeamRequest(objective="Review the event announcement"))
            task = self.root / "task.json"
            _ = task.write_text(req.model_dump_json())
            missing = TeamArguments(
                command="hermes", project="p", request="unadmitted", task_file=task, publish_reference=ref,
            )
            with self.assertRaisesRegex(ValueError, "No existing task instructions"):
                _ = team_command(self.db, self.control().cfg, policy, missing)
            self.assertIsNone(self.db.team_requests.find_one({"request_id": "unadmitted"}))
            uri = (
                "mongodb://controller:"
                + quote(self.password, safe="")
                + "@"
                + self.uri.removeprefix("mongodb://")
                + DB
                + "?authSource="
                + DB
            )
            choice = ManagementCall(
                name="mcp__aios_orchestrator__request_publish",
                arguments={"reference": ref},
            )
            with (
                patch.dict(os.environ, {"AIOS_MONGO_URI": uri}),
                patch.object(team.manager, "decide", return_value=choice) as planner,
            ):
                result = plan_with_hermes(
                    team,
                    req,
                    self.root / "cfg",
                    policy_path,
                    task,
                    publish_reference=ref,
                )
                self.assertEqual(result["status"], "WAITING_APPROVAL")
                self.assertEqual(
                    result["action_hash"], service.action(ref).show()["action_hash"]
                )
                self.assertEqual(
                    plan_with_hermes(
                        team,
                        req,
                        self.root / "cfg",
                        policy_path,
                        task,
                        publish_reference=ref,
                    ),
                    result,
                )
                planner.assert_called_once()
            self.assertEqual(posts, [])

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
        other = Control(self.db, ctl.cfg, ctl.policy, Identity(principal="another", admin=True))
        independent = Path(string_field(other.create("alpha"), "directory"))
        self.assertEqual(independent.parent, root)
        self.assertNotEqual(independent, root / "alpha")
        self.assertEqual(str(independent), other.create("alpha")["directory"])
        _ = (root / "alpha").rename(root / "temporarily-moved")
        third = Control(self.db, ctl.cfg, ctl.policy, Identity(principal="third", admin=True))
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

    def test_project_assignments_are_shared_by_console_bot_and_worker(self):
        admin = self.control()
        name = self.root.name
        legacy = name + "-legacy"
        actors = {
            "admin": admin.actor.model_copy(
                update={"projects": frozenset({"p", name, legacy})}
            ),
            "first": Identity(principal="member-one"),
            "second": Identity(principal="member-two", projects=frozenset({"p"})),
            "service": Identity(principal="assignment-service", service=True),
        }
        tokens = {role: ("membership-token-" + role) * 3 for role in actors}
        access = Access(
            tokens={
                hashlib.sha256(tokens[role].encode()).hexdigest(): actor
                for role, actor in actors.items()
            },
            telegram={
                "601": actors["admin"],
                "602": actors["first"],
                "603": actors["second"],
            },
            bot_id=700,
        )
        self.addCleanup(
            lambda: self.db.project_assignments.delete_many(
                {"principal": {"$in": ["member-one", "member-two"]}}
            )
        )
        self.addCleanup(
            lambda: self.db.control_projects.delete_many(
                {"name": {"$in": [name, legacy]}}
            )
        )
        with (
            TestClient(application(self.db, admin.cfg, admin.policy, access)) as http,
            platform() as (origin, _, calls),
        ):
            gateway = Gateway(
                self.db, admin.cfg, admin.policy, access, Bot("fixture", origin)
            )

            def send(chat: int, number: int, command: str) -> str:
                gateway.message(
                    {
                        "message": {
                            "message_id": number,
                            "chat": {"id": chat, "type": "private"},
                            "from": {"id": chat, "is_bot": False},
                            "text": command,
                        }
                    }
                )
                return string_field(calls[-1], "text")

            def headers(role: str) -> dict[str, str]:
                return {"Authorization": "Bearer " + tokens[role]}

            def projects(role: str) -> list[str]:
                response = http.get("/projects", headers=headers(role))
                self.assertEqual(response.status_code, 200)
                return TypeAdapter(list[str]).validate_json(response.content)

            members = "/projects/" + name + "/members"
            for role in ("first", "second", "service"):
                self.assertEqual(
                    http.post(
                        "/projects", headers=headers(role), json={"name": name}
                    ).status_code,
                    403,
                )
                self.assertEqual(
                    http.get(members, headers=headers(role)).status_code, 403
                )
                self.assertEqual(
                    http.put(
                        members + "/member-one",
                        headers=headers(role),
                        json={"assigned": True},
                    ).status_code,
                    403,
                )
            self.assertIn("未获受理", send(602, 1, "/new " + name))
            self.assertFalse((Path.home() / "work/agentWorks" / name).exists())
            self.assertEqual(
                http.post(
                    "/projects", headers=headers("admin"), json={"name": name}
                ).status_code,
                200,
            )
            self.assertEqual(projects("first"), [])
            self.assertEqual(projects("second"), ["p"])
            self.assertIn("未获受理", send(602, 2, "/use " + name))
            self.assertIn("member-one", send(601, 10, "/unassign " + name + " 602"))
            self.assertIsNone(
                self.db.project_assignments.find_one(
                    {"principal": "member-one", "name": name}
                )
            )
            self.assertIn("member-one", send(601, 3, "/assign " + name + " 602"))
            self.assertEqual(projects("first"), [name])
            self.assertEqual(
                http.get("/projects/" + name, headers=headers("second")).status_code,
                403,
            )
            self.assertIn(name, send(602, 4, "/use " + name))
            member_cfg = gateway.control(602).config(name)
            self.assertEqual(
                member_cfg.projects[name], admin.config(name).projects[name]
            )
            self.assertEqual(
                member_cfg.permission_project(name),
                admin.config(name).permission_project(name),
            )
            self.assertEqual(member_cfg.principal_id, "member-one")
            task = {
                "project": name,
                "request": "assigned-task",
                "task": {"objective": "整理项目说明", "mode": "single"},
            }
            self.assertEqual(
                http.post("/tasks", headers=headers("first"), json=task).status_code,
                200,
            )
            self.assertIn("未获受理", send(602, 8, "/assign " + name + " 603"))
            self.assertEqual(
                http.put(
                    members + "/member-two",
                    headers=headers("admin"),
                    json={"assigned": True},
                ).status_code,
                200,
            )
            self.assertEqual(
                gateway.control(603).context(name).project,
                member_cfg.projects[name].project,
            )
            second_tasks = http.get(
                "/tasks", headers=headers("second"), params={"project": name}
            )
            self.assertEqual(second_tasks.status_code, 200)
            self.assertEqual(
                TypeAdapter(list[Document]).validate_json(second_tasks.content), []
            )
            for target in ("unknown-account", "admin", "assignment-service"):
                self.assertEqual(
                    http.put(
                        members + "/" + target,
                        headers=headers("admin"),
                        json={"assigned": True},
                    ).status_code,
                    409,
                )
            self.assertEqual(
                http.put(
                    members + "/member-one",
                    headers=headers("admin"),
                    json={"assigned": False},
                ).status_code,
                200,
            )
            self.assertEqual(projects("first"), [])
            self.assertEqual(
                http.get(
                    "/tasks", params={"project": name}, headers=headers("first")
                ).status_code,
                403,
            )
            self.assertEqual(
                http.post("/tasks", headers=headers("first"), json=task).status_code,
                403,
            )
            self.assertIn("已分配项目", send(602, 5, "/tasks"))
            self.assertEqual(
                http.put(
                    "/projects/p/members/member-one",
                    headers=headers("admin"),
                    json={"assigned": True},
                ).status_code,
                200,
            )
            self.assertEqual(projects("first"), ["p"])
            self.assertIn("member-two", send(601, 6, "/unassign p 603"))
            self.assertIn("member-two", send(601, 9, "/unassign " + name + " 603"))
            self.assertEqual(projects("second"), [])
            # A legacy private registration alone no longer grants its former creator access.
            binding = admin.cfg.projects["p"].model_copy(update={"project_id": legacy})
            _ = self.db.control_projects.insert_one(
                {
                    "name": legacy,
                    "principal_id": "member-two",
                    "binding": binding.model_dump(mode="json"),
                }
            )
            self.assertEqual(
                http.get("/projects/" + legacy, headers=headers("second")).status_code,
                403,
            )
            self.assertEqual(
                http.post(
                    "/projects", headers=headers("admin"), json={"name": legacy}
                ).status_code,
                200,
            )
            self.assertEqual(
                self.db.control_projects.count_documents({"name": legacy}), 1
            )
            self.assertIn("member-two", send(601, 7, "/assign " + legacy + " 603"))
            self.assertEqual(
                http.get("/projects/" + legacy, headers=headers("second")).status_code,
                200,
            )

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
        login = Path.home() / ".claude/.credentials.json"
        _ = login.write_text("fixture")
        login.chmod(0o600)
        personal = login.with_name("settings.json")
        _ = personal.write_text('{"effortLevel":"xhigh"}')
        exe = self.root / "claude"
        _ = exe.write_text("""#!/usr/bin/python3
import json, os, sys
args = sys.argv[1:]
from pathlib import Path
config = Path.home() / ".claude"
assert not (config / "settings.json").exists()
(config / "settings.json").write_text("{}")
assert (config / ".credentials.json").read_text() == "fixture"
assert args[args.index("--tools") + 1] == ""
assert args[args.index("--effort") + 1] == "medium"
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
        # With a limit set, every call the project pays for leaves a charge.
        _ = ctl.limits("p", ProjectLimits(daily_calls=50))
        before, spent = ctl.usage("p"), ctl.limits("p")["calls"]
        with TestClient(application(self.db, ctl.cfg, policy, access)) as http:
            self.assertEqual(
                http.put(
                    path, headers=headers, json={"model": "claude-second"}
                ).status_code,
                200,
            )
            self.assertEqual(personal.read_text(), '{"effortLevel":"xhigh"}')
            # The check serves no task, yet it spent the project's quota and is part of its usage.
            checked = ctl.usage("p")
            self.assertEqual(
                {key: int(str(checked[key])) - int(str(before[key])) for key in checked},
                {"calls": 1, "tokens": 6, "unreported": 0, "stages": 0},
            )
            self.assertEqual(
                int(str(ctl.limits("p")["calls"])) - int(str(spent)), 1
            )
            self.assertEqual(
                load_document(
                    http.get("/usage/summary?project=p", headers=headers).content
                ),
                checked,
            )
            latest = TypeAdapter(list[Document]).validate_json(
                http.get("/usage?project=p", headers=headers).content
            )[0]
            self.assertEqual(
                (latest["source"], latest["selection_reason"], latest["tokens"]),
                ("master", "health probe", 6),
            )
            self.assertIsNone(
                self.db.workflow_runs.find_one({"_id": latest["run_id"]})
                or self.db.team_requests.find_one({"_id": latest["run_id"]})
            )
            probe = {"run_id": latest["run_id"]}

            def listed(view: Control, call: Document) -> bool:
                found = self.db.model_usage.find({**view.model_calls("p"), **call})
                return bool(list(found))

            # The project paid, so every identity that can open the project sees the check.
            # A project with a budget of its own does not.
            raw = load_document(ctl.cfg.model_dump_json().encode())
            (self.root / "elsewhere").mkdir()
            raw["projects"] = {
                "p": {
                    **document(document(raw["projects"])["p"]),
                    "project": str(self.root / "elsewhere"),
                }
            }
            elsewhere = Config.model_validate_json(json.dumps(raw))
            reader = Identity(principal="another", projects=frozenset({"p"}))
            moved = Control(self.db, elsewhere, policy, ctl.actor)
            self.assertTrue(listed(Control(self.db, ctl.cfg, policy, reader), probe))
            self.assertFalse(listed(moved, probe))
            # Records left by earlier versions. The first is as it was before checks named
            # their budget: only the charge it left says which project paid.
            # For a short time a check named its principal and project instead. This one was
            # made with the limit set, so it left a charge as well.
            self.assertEqual(
                http.put(
                    path, headers=headers, json={"model": "claude-second"}
                ).status_code,
                200,
            )
            charged = {
                "run_id": TypeAdapter(list[Document]).validate_json(
                    http.get("/usage?project=p", headers=headers).content
                )[0]["run_id"]
            }
            self.assertNotEqual(charged, probe)
            _ = self.db.model_usage.update_one(probe, {"$unset": {"budget": ""}})
            self.assertEqual(http.get("/usage?project=p", headers=headers).status_code, 503)
            _ = self.db.model_usage.update_one(
                charged, {"$unset": {"budget": ""}, "$set": ctl.scope("p")}
            )
            named, stray = self.root.name + "-named", self.root.name + "-uncharged"
            self.addCleanup(
                lambda: self.db.model_usage.delete_many(
                    {"_id": {"$in": [named, stray]}}
                )
            )
            old: Document = {
                "selection_reason": "health probe",
                "tokens": 6,
                "status": "ok",
            }
            _ = self.db.model_usage.insert_many(
                [
                    # This one named its principal and project before the project had a
                    # limit, so it left no charge.
                    {**old, **ctl.scope("p"), "_id": named, "run_id": named},
                    # One that names nothing and left no charge belongs to no project.
                    {**old, "_id": stray, "run_id": stray},
                ]
            )
            # Upgrades run in the deployment maintenance process, not a reader's HTTP request.
            _ = maintain(self.db)
            upgraded: Document = {}
            with TestClient(application(self.db, ctl.cfg, policy, access)) as started:
                for _ in range(2):
                    upgraded = load_document(
                        started.get("/usage/summary?project=p", headers=headers).content
                    )
                    listing = started.get("/usage?project=p", headers=headers)
                    self.assertEqual(listing.status_code, 200)
            # All three of the project's earlier checks count: two through their charges, the
            # third under the project it named.
            self.assertEqual(
                {
                    key: int(str(upgraded[key])) - int(str(checked[key]))
                    for key in upgraded
                },
                {"calls": 2, "tokens": 12, "unreported": 0, "stages": 0},
            )
            self.assertEqual(upgraded, ctl.usage("p"))
            for paid in (probe, charged):
                self.assertIsInstance(
                    document(self.db.model_usage.find_one(paid))["budget"], str
                )
            # Bound to another directory, the project has a budget of its own. What the old
            # budget paid stays with it, whatever else the record names. Only a check with no
            # budget falls back to the project it named.
            earlier: list[Document] = [probe, charged, {"_id": named}]
            self.assertEqual(
                [listed(moved, call) for call in earlier], [False, False, True]
            )
            self.assertEqual(
                {
                    row["_id"]: row["budget"]
                    for row in self.db.model_usage.find(
                        {"_id": {"$in": [named, stray]}}
                    )
                },
                {named: None, stray: None},
            )
            self.assertEqual(maintain(self.db), 0)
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
        # A health check from the command line is charged to its project in the same way.
        settled = ctl.usage("p")
        health = team_command(
            self.db,
            ctl.cfg,
            policy,
            TeamArguments(
                project="p",
                request=self.root.name + "-health",
                command="probe-model",
                profile="master",
            ),
        )
        checks = TypeAdapter(list[Document]).validate_python(health["checks"])
        self.assertEqual([check["health"] for check in checks], ["ready"])
        probed = ctl.usage("p")
        self.assertEqual(
            {key: int(str(probed[key])) - int(str(settled[key])) for key in probed},
            {"calls": 1, "tokens": 6, "unreported": 0, "stages": 0},
        )
        # A run is named after its request, so a task filed later under the same request
        # shares the check's run. The check still belongs to the budget that paid for it.
        shared = ctl.context("p", self.root.name + "-health").run_id
        self.addCleanup(lambda: self.db.team_requests.delete_one({"_id": shared}))
        _ = self.db.team_requests.insert_one(
            {
                **ctl.scope("p"),
                "_id": shared,
                "request_id": self.root.name + "-health",
                "status": "waiting_worker",
            }
        )
        self.assertEqual(ctl.usage("p"), probed)
        self.assertEqual(
            [listed(view, {"run_id": shared}) for view in (ctl, moved)], [True, False]
        )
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
            selection = {"worker": {"model": "project-model", "effort": "high"}}
            self.assertEqual(http.put(path, headers=headers, json={"workers": selection}).status_code, 200)
            self.assertEqual(load_document(http.get(path, headers=headers).content)["workers"], selection)
            invalid = http.put(path, headers=headers, json={"workers": {"worker": {"effort": "minimal"}}})
            self.assertEqual(invalid.status_code, 409)
            self.assertEqual(ctl.team("p", "task").registry.roster.effort_for("worker"), "high")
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
            self.assertNotIn("/new", user_help)
            self.assertNotIn("/assign", user_help)
            self.assertIn("/assign", admin_help)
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

    def test_console_task_summaries_and_stage_progress(self):
        ctl = self.control()
        scope = ctl.scope("p")
        prefix = self.root.name
        old, new, pending, foreign = (
            prefix + "-" + name for name in ("old", "new", "pending", "foreign")
        )
        _ = self.db.workflow_runs.insert_many(
            [
                {
                    **scope,
                    "_id": old,
                    "request_id": "r1",
                    "kind": "team",
                    "mode": "single",
                    "queue": {"state": "done", "outcome": "completed", "created": 10.0},
                    "team_request": {"objective": "Summarize " + "x" * 400},
                },
                {
                    **scope,
                    "_id": new,
                    "request_id": "r2",
                    "queue": {"state": "queued", "created": 20.0},
                    "task": "Fix the failing test",
                },
                {"_id": foreign, "principal_id": "someone-else", "project_id": "p"},
            ]
        )
        _ = self.db.team_requests.insert_one(
            {
                **scope,
                "_id": pending,
                "request_id": "r3",
                "status": "waiting_master",
                "input": {"objective": "Draft the weekly note"},
            }
        )
        _ = self.db.executions.insert_many(
            [
                {
                    "_id": run + "/engineer-1",
                    "run_id": run,
                    "stage": "engineer-1",
                    "state": "finished",
                    "result": {"status": "completed", "text": "private output"},
                    "evidence": {
                        "role": "engineer",
                        "worker_id": "codex",
                        "verdict": "pass",
                        "text": "private output",
                    },
                }
                for run in (old, foreign)
            ]
        )
        # Chat clients print the plain listing, so it keeps its compact shape.
        self.assertTrue(all("objective" not in row for row in ctl.tasks("p")))
        # Other tests leave their own requests in the same project.
        rows = [
            row
            for row in ctl.tasks("p", summary=True)
            if str(row["_id"]).startswith(prefix)
        ]
        self.assertEqual([row["_id"] for row in rows], [new, old, pending])
        self.assertEqual(
            [row["objective"] for row in rows],
            ["Fix the failing test", "Summarize " + "x" * 230, "Draft the weekly note"],
        )
        self.assertEqual(document(rows[0]["queue"])["created"], 20.0)
        self.assertTrue(all("team_request" not in row and "input" not in row for row in rows))
        self.assertEqual(
            ctl.stages("p", old),
            [
                {
                    "stage": "engineer-1",
                    "state": "finished",
                    "role": "engineer",
                    "worker_id": "codex",
                    "verdict": "pass",
                    "outcome": "completed",
                }
            ],
        )
        self.assertEqual(ctl.stages("p", foreign), [])

    def test_every_open_task_is_listed_beside_a_long_history(self):
        ctl = self.control()
        scope = ctl.scope("p")
        prefix = self.root.name
        # One more of each than the history a listing keeps.
        finished, stalled, waiting = (
            [f"{prefix}-{name}-{n:03}" for n in range(251)]
            for name in ("done", "stalled", "waiting")
        )
        dropped = prefix + "-dropped"
        admitted = [*stalled, *finished]

        def forget() -> None:
            owned = {"_id": {"$in": [*admitted, *waiting, dropped]}}
            _ = self.db.workflow_runs.delete_many(owned)
            _ = self.db.team_requests.delete_many(owned)

        self.addCleanup(forget)
        # The finished runs are dated ahead of every other test's, so they fill the history.
        _ = self.db.workflow_runs.insert_many(
            [
                {
                    **scope,
                    "_id": run,
                    "request_id": run,
                    "queue": {"state": "paused", "created": 1.0 + n},
                }
                for n, run in enumerate(stalled)
            ]
            + [
                {
                    **scope,
                    "_id": run,
                    "request_id": run,
                    "queue": {
                        "state": "done",
                        "outcome": "completed",
                        "created": 4e9 + n,
                    },
                }
                for n, run in enumerate(finished)
            ]
        )
        # Admission keeps the intake record of every run.
        _ = self.db.team_requests.insert_many(
            [
                {**scope, "_id": run, "request_id": run, "status": "received"}
                for run in admitted
            ]
            + [{**scope, "_id": dropped, "request_id": dropped, "status": "cancelled"}]
            + [
                {**scope, "_id": run, "request_id": run, "status": "waiting_worker"}
                for run in waiting
            ]
        )
        for summary in (False, True):
            rows = ctl.tasks("p", summary=summary)
            listed = {str(row["_id"]): row for row in rows}
            self.assertEqual(len(listed), len(rows))
            # Open work is never cut: neither the oldest paused run nor the oldest request.
            self.assertEqual(
                [run for run in (*stalled, *waiting) if run not in listed], []
            )
            self.assertEqual(document(listed[stalled[0]]["queue"])["state"], "paused")
            requests = [row for row in rows if "status" in row]
            self.assertEqual([row["_id"] for row in requests[:251]], waiting[::-1])
            cancelled = [row for row in requests if row["status"] == "cancelled"]
            self.assertEqual(cancelled[0]["_id"], dropped)
            # History keeps its newest runs, and none of the others returns as a new request.
            over = [
                row
                for row in rows
                if "status" not in row and document(row["queue"])["state"] == "done"
            ]
            self.assertEqual([row["_id"] for row in over], finished[:0:-1])
            self.assertFalse({str(row["_id"]) for row in requests} & set(admitted))

    def test_a_task_that_moves_during_a_listing_is_listed_once(self):
        ctl = self.control()
        scope = ctl.scope("p")
        prefix = self.root.name
        finishing, planned = prefix + "-finishing", prefix + "-planned"

        def forget() -> None:
            owned = {"_id": {"$in": [finishing, planned]}}
            _ = self.db.workflow_runs.delete_many(owned)
            _ = self.db.team_requests.delete_many(owned)

        self.addCleanup(forget)
        _ = self.db.workflow_runs.insert_one(
            {
                **scope,
                "_id": finishing,
                "request_id": finishing,
                "queue": {"state": "running", "created": 5.0},
            }
        )
        _ = self.db.team_requests.insert_many(
            [
                {**scope, "_id": run, "request_id": run, "status": "received"}
                for run in (finishing, planned)
            ]
        )
        read: Callable[..., Cursor[Document]] = Collection[Document].find

        def find(
            rows: Collection[Document], *args: object, **options: object
        ) -> Cursor[Document]:
            spec = args[0] if args else None
            state = spec.get("queue.state") if is_document(spec) else None
            if rows.name == "workflow_runs" and state == {"$nin": ["done", None]}:
                # The planner admits the request once the intake records have been read.
                _ = self.db.workflow_runs.insert_one(
                    {
                        **scope,
                        "_id": planned,
                        "request_id": planned,
                        "queue": {"state": "queued", "created": 6.0},
                    }
                )
            if rows.name == "workflow_runs" and state == {"$in": ["done", None]}:
                # The run ends once the open runs have been read.
                _ = self.db.workflow_runs.update_one(
                    {"_id": finishing},
                    {"$set": {"queue.state": "done", "queue.outcome": "completed"}},
                )
            return read(rows, *args, **options)

        with patch.object(Collection, "find", find):
            rows = [
                row
                for row in ctl.tasks("p", summary=True)
                if row["_id"] in (finishing, planned)
            ]
        # Each appears once, in the newer of the two states the listing read.
        self.assertEqual([row["_id"] for row in rows], [planned, finishing])
        self.assertEqual(document(rows[0]["queue"])["state"], "queued")
        self.assertNotIn("status", rows[0])
        self.assertEqual(document(rows[1]["queue"])["outcome"], "completed")

    def test_usage_totals_cover_calls_beyond_the_listed_detail(self):
        ctl = self.control()
        scope = ctl.scope("p")
        prefix = self.root.name
        run, old = prefix + "-metered", prefix + "-archived"
        calls = [f"{prefix}-call-{n:03}" for n in range(502)]

        def forget() -> None:
            _ = self.db.model_usage.delete_many({"_id": {"$in": calls}})
            _ = self.db.team_requests.delete_many({"_id": {"$in": [run, old]}})
            _ = self.db.workflow_runs.delete_many({"_id": old})

        self.addCleanup(forget)
        before = ctl.usage("p")
        _ = self.db.team_requests.insert_one(
            {**scope, "_id": run, "request_id": run, "status": "waiting_master"}
        )
        # A run too old for the task list still counts towards its project.
        _ = self.db.workflow_runs.insert_one(
            {
                **scope,
                "_id": old,
                "request_id": old,
                "queue": {"state": "done", "outcome": "completed", "created": 0.0},
            }
        )
        _ = self.db.model_usage.insert_many(
            [
                {
                    "_id": call,
                    "run_id": old if n == 0 else run,
                    "profile": "primary",
                    "status": "ok",
                    # One call reported nothing, which is not the same as zero.
                    "tokens": None if n == 1 else 1,
                }
                for n, call in enumerate(calls)
            ]
        )
        after = ctl.usage("p")
        self.assertEqual(
            {key: int(str(after[key])) - int(str(before[key])) for key in after},
            {"calls": 502, "tokens": 501, "unreported": 1, "stages": 0},
        )
        token = "usage-fixture-token" * 3
        access = Access.model_validate(
            {
                "tokens": {
                    hashlib.sha256(token.encode()).hexdigest(): ctl.actor.model_dump()
                }
            }
        )
        with TestClient(application(self.db, ctl.cfg, ctl.policy, access)) as http:
            headers = {"Authorization": "Bearer " + token}
            self.assertEqual(
                load_document(
                    http.get("/usage/summary?project=p", headers=headers).content
                ),
                after,
            )
            detail = TypeAdapter(list[Document]).validate_json(
                http.get("/usage?project=p", headers=headers).content
            )
            # The detail is the latest 500 calls, newest first, and no longer the total.
            master = [row for row in detail if row["source"] == "master"]
            self.assertEqual(len(master), 500)
            self.assertEqual(master[0]["run_id"], run)
            self.assertTrue(all(row["tokens"] == 1 for row in master))
            self.assertEqual(
                http.get("/usage/summary?project=foreign", headers=headers).status_code,
                403,
            )

    def test_a_result_refusal_says_whether_the_evidence_failed(self):
        ctl = self.control()
        token = "result-fixture-token" * 3
        access = Access.model_validate(
            {
                "tokens": {
                    hashlib.sha256(token.encode()).hexdigest(): ctl.actor.model_dump()
                }
            }
        )
        unverified = {
            "detail": "Task result could not be verified",
            "code": "result_unverified",
        }
        with TestClient(application(self.db, ctl.cfg, ctl.policy, access)) as http:
            headers = {"Authorization": "Bearer " + token}

            def refusal(fault: Exception, path: str = "/tasks/r/result") -> tuple[int, Document]:
                with patch.object(Control, "task", side_effect=fault):
                    reply = (
                        http.post(path + "?project=p", headers=headers)
                        if path.endswith("/run")
                        else http.get(path + "?project=p", headers=headers)
                    )
                return reply.status_code, load_document(reply.content)

            # Evidence that does not hold, from either workflow.
            for fault in (RecoveryError("x"), ResultVerificationError("x")):
                self.assertEqual(refusal(fault), (409, unverified))
            # A lost database is an outage, and any other refusal stays unspecific.
            for fault in (StoreUnavailable("x"), PyMongoError("x")):
                self.assertEqual(refusal(fault)[0], 503)
            self.assertNotIn("code", refusal(ValueError("x"))[1])
            self.assertEqual(refusal(ValueError("x"))[0], 409)
            # Outside a result, a recovery error is not a statement about evidence.
            self.assertNotIn("code", refusal(RecoveryError("x"), "/tasks/r/run")[1])

    def test_a_listing_says_which_history_it_cuts_short(self):
        admin = self.control()
        # No other test files tasks under this identity, so the counts here are exact.
        actor = Identity(
            principal=self.root.name + "-history", projects=frozenset({"p"})
        )
        ctl = Control(self.db, admin.cfg, admin.policy, actor)
        scope = ctl.scope("p")

        def forget() -> None:
            _ = self.db.workflow_runs.delete_many(scope)
            _ = self.db.team_requests.delete_many(scope)

        self.addCleanup(forget)

        def finish(*numbers: int) -> None:
            _ = self.db.workflow_runs.insert_many(
                [
                    {
                        **scope,
                        "_id": f"{actor.principal}-run-{n:03}",
                        "request_id": f"run-{n:03}",
                        "queue": {
                            "state": "done",
                            "outcome": "completed",
                            "created": float(n),
                        },
                    }
                    for n in numbers
                ]
            )

        def drop(*numbers: int) -> None:
            _ = self.db.team_requests.insert_many(
                [
                    {
                        **scope,
                        "_id": f"{actor.principal}-request-{n:03}",
                        "request_id": f"request-{n:03}",
                        "status": "cancelled",
                    }
                    for n in numbers
                ]
            )

        def listed() -> tuple[list[object], list[object], dict[str, int]]:
            rows, older = ctl.task_list("p", summary=True)
            return (
                [row["request_id"] for row in rows if "queue" in row],
                [row["request_id"] for row in rows if "queue" not in row],
                older,
            )

        # A history that fits is whole, and is not called cut short.
        finish(*range(250))
        drop(*range(250))
        runs, requests, older = listed()
        self.assertEqual((len(runs), len(requests), older), (250, 250, {}))
        # One more of either kind cuts that kind only, and drops its oldest.
        finish(250)
        runs, requests, older = listed()
        self.assertEqual((len(runs), len(requests), older), (250, 250, {"runs": 250}))
        self.assertEqual((runs[0], runs[-1]), ("run-250", "run-001"))
        drop(250)
        runs, requests, older = listed()
        self.assertEqual(older, {"runs": 250, "requests": 250})
        self.assertEqual((requests[0], requests[-1]), ("request-250", "request-001"))
        self.assertEqual(len(ctl.tasks("p")), 500)
        self.assertEqual(ctl.task_count("p"), 502)
        # The console is told the same with the list, and nothing when the list is whole.
        token = "history-fixture-token" * 3
        access = Access.model_validate(
            {"tokens": {hashlib.sha256(token.encode()).hexdigest(): actor.model_dump()}}
        )
        with TestClient(application(self.db, ctl.cfg, ctl.policy, access)) as http:
            headers = {"Authorization": "Bearer " + token}
            reply = http.get("/tasks?project=p", headers=headers)
            self.assertEqual(
                reply.headers["X-Tasks-Truncated"], "runs=250, requests=250"
            )
            self.assertEqual(
                len(TypeAdapter(list[Document]).validate_json(reply.content)), 500
            )
            _ = self.db.workflow_runs.delete_one(
                {"_id": f"{actor.principal}-run-000"}
            )
            _ = self.db.team_requests.delete_many(
                {
                    "_id": {
                        "$in": [
                            f"{actor.principal}-request-{n:03}" for n in (0, 1)
                        ]
                    }
                }
            )
            reply = http.get("/tasks?project=p", headers=headers)
            self.assertNotIn("X-Tasks-Truncated", reply.headers)
            self.assertEqual(
                len(TypeAdapter(list[Document]).validate_json(reply.content)), 499
            )

    def test_log_lookup_filters_by_task_before_reading_history(self):
        ctl = self.control()
        prefix = self.root.name
        scope = ctl.scope("p")
        target = prefix + "-a"
        ids = [prefix + "-zz" + str(n) for n in range(101)] + [target]
        self.addCleanup(lambda: self.db.executions.delete_many({"_id": {"$in": ids}}))
        _ = self.db.executions.insert_many(
            [
                {
                    "_id": ident,
                    **scope,
                    "run_id": ident,
                    "created_at": time.time() + n,
                    "state": "finished",
                }
                for n, ident in enumerate(ids)
            ]
        )
        self.assertEqual([r["run_id"] for r in ctl.events("p", target)], [target])
        self.assertEqual(ctl.events("p")[0]["run_id"], target)
        self.assertNotEqual(ctl.events("p", offset=1, limit=1)[0]["run_id"], target)

    def test_historical_probe_budget_search_resumes_between_batches(self):
        key = self.root.name
        projects = [f"{key}-{n:02}" for n in range(34)]
        charges = [
            charge_id(project, f"master/{key}" if n == 33 else key)
            for n, project in enumerate(projects)
        ]
        self.addCleanup(
            lambda: self.db.project_charges.delete_many({"_id": {"$in": charges}})
        )
        self.addCleanup(lambda: self.db.model_usage.delete_one({"_id": key}))
        _ = self.db.project_charges.insert_many(
            [
                {
                    "_id": ident,
                    "project": project,
                    "day": "fixture",
                    "events": 1,
                    "calls": 1,
                }
                for ident, project in zip(charges, projects, strict=True)
            ]
        )
        _ = self.db.model_usage.insert_one(
            {"_id": key, "selection_reason": "health probe"}
        )
        _ = claim_probes(self.db)
        self.assertIsNotNone(
            self.db.model_usage.find_one(
                {
                    "_id": key,
                    "budget": {"$exists": False},
                    "legacy_budget_after": {"$exists": True},
                }
            )
        )
        _ = maintain(self.db)
        self.assertIsNotNone(
            self.db.model_usage.find_one(
                {
                    "_id": key,
                    "budget": projects[-1],
                    "legacy_budget_after": {"$exists": False},
                }
            )
        )

    def test_quota_reconciliation_keeps_unknown_provider_spend_reserved(self):
        ctl = self.control()
        group = ModelManager.daily_group_key(self.root.name)
        self.addCleanup(lambda: self.db.model_budgets.delete_one({"_id": group}))
        call = self.root.name
        self.addCleanup(lambda: self.db.model_usage.delete_one({"_id": call}))
        _ = self.db.model_budgets.insert_one(
            {
                "_id": group,
                "pending": 2,
                "calls": 2,
                "tokens": 0,
                "holds": {"unsent": {"state": "reserved"}, call: {"state": "sent"}},
            }
        )
        _ = self.db.model_usage.insert_one(
            {"_id": call, "status": "started", **ctl.scope("p")}
        )
        unresolved = reconcile_reservations(self.db, group)
        self.assertEqual([row["call"] for row in unresolved], [call])
        self.assertTrue(
            self.db.model_budgets.find_one({"_id": group, "pending": 1, "calls": 1})
        )
        for _ in range(2):
            _ = reconcile_reservations(self.db, group, call=call, tokens=24)
        self.assertTrue(
            self.db.model_budgets.find_one(
                {"_id": group, "pending": 0, "tokens": 24, "calls": 1}
            )
        )

    def test_a_fixed_task_reports_its_cancel_request_like_a_team_task(self):
        admin = self.control()
        # A fixed repair needs a project with admitted sources and a regression test.
        raw = load_document(admin.cfg.model_dump_json().encode())
        raw["projects"] = {
            "p": {
                **document(document(raw["projects"])["p"]),
                "source_files": ["calc.py"],
                "test_file": "test_calc.py",
            }
        }
        for name in ("calc.py", "test_calc.py"):
            _ = (self.root / name).write_text("")
        ctl = Control(
            self.db,
            Config.model_validate_json(json.dumps(raw)),
            admin.policy,
            admin.actor,
        )
        request = self.root.name + "-fixed"
        ctx = ctl.context("p", request)
        run = ctx.run_id
        self.addCleanup(lambda: self.db.workflow_runs.delete_one({"_id": run}))
        # A fixed repair that a worker is running, and that was then asked to stop.
        _ = self.db.workflow_runs.insert_one(
            {
                **ctl.scope("p"),
                "_id": run,
                "request_id": request,
                "submission": {"status": "accepted"},
                "project": str(ctx.project.resolve()),
                "sources": [str(path) for path in ctx.source_files],
                "test": str(ctx.test_file),
                "queue_spec": {},
                "queue": {"state": "running", "created": 7.0},
                "decision": "cancel_requested",
            }
        )

        def listed() -> Document:
            return next(
                row for row in ctl.tasks("p", summary=True) if row["_id"] == run
            )

        status = ctl.task("p", run, "status")
        # Its own status says so, and the scheduler still counts it as running.
        self.assertEqual(
            (status["status"], status["scheduler"]), ("cancel_requested", "running")
        )
        self.assertIs(status.get("cancel_requested"), True)
        self.assertIs(listed().get("cancel_requested"), True)
        _ = self.db.workflow_runs.update_one(
            {"_id": run},
            {
                "$set": {
                    "decision": "cancelled",
                    "queue.state": "done",
                    "queue.outcome": "cancelled",
                }
            },
        )
        stopped = ctl.task("p", run, "status")
        self.assertEqual(stopped["status"], "cancelled")
        self.assertNotIn("cancel_requested", stopped)
        self.assertNotIn("cancel_requested", listed())

    def test_stop_between_media_and_post(self):
        from core.emergency import EmergencyStop, mark_stopped
        with platform() as (origin, posts, _calls):
            _ = (self.root / "cover.png").write_bytes(b"\x89PNG\r\n\x1a\nfixture")
            service, _, ref = self.ready(origin, ("cover.png",))
            def stop_after_upload(*_args: object) -> list[str]:
                mark_stopped()
                return ["345"]

            with patch("workflows.publishing.upload_media", side_effect=stop_after_upload), self.assertRaises(EmergencyStop):
                _ = service.publish(ref)
            self.assertEqual(posts, [])
            self.assertEqual(service.action(ref).show()["status"], "INVALIDATED")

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
            # The console links to a task only when it belongs to the signed-in identity.
            self.assertEqual(
                load_document(http.get("/health", headers=headers).content),
                {"status": "ready", "admin": True, "principal": "admin"},
            )
            self.assertEqual(
                load_document(
                    http.get(
                        "/health", headers={"Authorization": "Bearer " + service}
                    ).content
                ),
                {"status": "ready", "admin": False, "principal": "svc"},
            )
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
