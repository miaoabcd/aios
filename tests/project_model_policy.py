"""Project model permissions at admission, dispatch, failover and Telegram ingress."""

import hashlib

from fastapi.testclient import TestClient

from api.main import application
from core.control import Access
from core.documents import document, load_document, string_field
from core.model_manager import WaitingMaster
from core.project_budget import ProjectBudget
from core.project_models import ProjectDataDenied, ProjectModels
from core.team_policy import Management, Proposal, TeamRequest
from tests.control_runtime import ManagementFixture, platform
from tests.team_runtime import CollaborationFixture, provider
from tools.telegram_bot import Bot, Gateway
from workflows.collaboration import Collaboration
from workflows.scheduling import Scheduler


class ProjectModelDispatchTests(CollaborationFixture):
    def test_project_filters_fallback_and_probe_before_provider_calls(self):
        with (
            provider(401) as (primary_url, primary_calls),
            provider() as (backup_url, backup_calls),
        ):
            policy = self.policy(primary_url)
            backup = policy.profiles["primary"].model_copy(
                update={"endpoint": backup_url}
            )
            policy = Management.model_validate(
                {
                    **policy.model_dump(),
                    "profiles": {**policy.profiles, "backup": backup},
                    "approved_fallback": "backup",
                }
            )
            team = Collaboration(self.db, self.cfg.context("p", "selection"), policy)
            key = team.budget.key
            ProjectModels(profiles=frozenset({"primary"}), data_classes=None).save(
                self.db, key, policy
            )
            with self.assertRaises(WaitingMaster):
                _ = team.manager.decide("first", "internal", {}, Proposal)
            self.assertEqual(len(primary_calls), 1)
            self.assertFalse(backup_calls)

            ProjectModels(profiles=frozenset({"backup"}), data_classes=None).save(
                self.db, key, policy
            )
            self.assertEqual(
                team.manager.decide("second", "internal", {}, Proposal).mode, "single"
            )
            self.assertEqual((len(primary_calls), len(backup_calls)), (1, 1))
            ProjectModels(profiles=None, data_classes=frozenset({"public", "restricted"})).save(
                self.db, key, policy
            )
            with self.assertRaises(ProjectDataDenied):
                _ = team.manager.decide(
                    "probe", "internal", {}, Proposal, probe="backup"
                )
            with self.assertRaises(WaitingMaster):
                _ = team.manager.decide("outside-deployment", "restricted", {}, Proposal)
            ProjectModels(profiles=frozenset(), data_classes=None).save(
                self.db, key, policy
            )
            with self.assertRaises(WaitingMaster):
                _ = team.manager.decide("empty", "internal", {}, Proposal)
            self.assertEqual((len(primary_calls), len(backup_calls)), (1, 1))

    def test_public_browser_probe_and_task_use_project_declaration(self):
        site = self.root / "site"
        site.mkdir()
        _ = (site / "index.html").write_text("<h1>Observation-8042</h1>")
        policy = self.policy()
        self.bind_browser(site, "Observation-8042", policy)
        team = Collaboration(self.db, self.cfg.context("p", "public-browser"), policy)
        ProjectModels(profiles=None, data_classes=frozenset({"public"})).save(
            self.db, team.budget.key, policy
        )
        resource = "browser:alpha"
        tools = self.cfg.tool_servers()["p"]
        with self.assertRaises(ProjectDataDenied):
            _ = team.registry.probe(
                "claude",
                "operator",
                self.root / "logs",
                resource,
                tools[resource],
                "Observation-8042",
            )
        probe = team.registry.probe(
            "claude",
            "operator",
            self.root / "logs",
            resource,
            tools[resource],
            "Observation-8042",
            data_class="public",
        )
        self.assertEqual(probe["health"], "ready")
        _ = team.submit(
            TeamRequest(
                objective="Read the configured public page",
                kind="browser",
                mode="single",
                data_class="public",
                resources=(resource,),
                assignments={"operator": "claude"},
            ),
            tools,
        )
        self.assertEqual(self.dispatch(team), "completed")
        self.assertIn("Observation-8042", str(team.result()))

    def test_pending_worker_uses_live_project_policy_and_can_resume(self):
        team = self.setup_team(self.policy(), "pending-policy")
        req = TeamRequest(objective="Explain this term", kind="question", mode="single")
        _ = team.submit(req, {})
        settings = ProjectModels(profiles=None, data_classes=frozenset())
        settings.save(self.db, team.budget.key, team.policy)
        old_health = self.db.agents.find_one({"_id": team.registry.key("codex")})
        with self.assertRaises(ProjectDataDenied):
            _ = team.registry.probe("codex", "researcher", self.root / "logs")
        self.assertEqual(
            self.db.agents.find_one({"_id": team.registry.key("codex")}), old_health
        )
        self.assertEqual(self.dispatch(team), "waiting_policy")
        self.assertEqual(team.status()["status"], "waiting_policy")
        self.assertEqual(
            self.db.executions.count_documents({"run_id": team.ctx.run_id}), 0
        )
        ProjectModels(profiles=frozenset(), data_classes=None).save(
            self.db, team.budget.key, team.policy
        )
        scheduler = Scheduler(
            self.db, capacity=1, ttl=10, resource_root=self.root / "locks"
        )
        self.assertEqual(scheduler.control(team.ctx, "resume"), "queued")
        self.assertEqual(self.dispatch(team), "completed")


class ProjectModelControlTests(ManagementFixture):
    def test_admin_settings_block_admission_and_are_scoped_to_workspace(self):
        ctl = self.control()
        actors = {
            "admin": ctl.actor,
            "member": ctl.actor.model_copy(update={"admin": False}),
            "outside": ctl.actor.model_copy(update={"projects": frozenset({"other"})}),
        }
        access = Access(
            tokens={
                hashlib.sha256((k * 40).encode()).hexdigest(): v
                for k, v in actors.items()
            }
        )
        path = "/projects/p/model-policy"
        headers = {role: {"Authorization": "Bearer " + role * 40} for role in actors}
        with TestClient(application(self.db, ctl.cfg, ctl.policy, access)) as http:
            default = {"profiles": None, "data_classes": None}
            self.assertEqual(
                load_document(http.get(path, headers=headers["admin"]).content)[
                    "settings"
                ],
                default,
            )
            for role in ("member", "outside"):
                self.assertEqual(http.get(path, headers=headers[role]).status_code, 403)
                self.assertEqual(
                    http.put(path, json=default, headers=headers[role]).status_code, 403
                )
            self.assertNotEqual(
                http.put(
                    path,
                    json={**default, "profiles": ["unknown"]},
                    headers=headers["admin"],
                ).status_code,
                200,
            )
            settings = {"profiles": [], "data_classes": ["public"]}
            self.assertEqual(
                load_document(
                    http.put(path, json=settings, headers=headers["admin"]).content
                )["settings"],
                settings,
            )
            body = {
                "project": "p",
                "request": "member-request",
                "task": {"objective": "Explain a term", "data_class": "internal"},
            }
            rejected = http.post("/tasks", headers=headers["member"], json=body)
            self.assertEqual(rejected.status_code, 403)
            self.assertEqual(
                load_document(rejected.content)["code"], "project_data_denied"
            )
            self.assertIsNone(
                self.db.team_requests.find_one({"request_id": "member-request"})
            )
            body["task"] = {"objective": "Explain a term"}
            self.assertEqual(
                http.post("/tasks", headers=headers["member"], json=body).status_code,
                200,
            )
            alias = self.root / "workspace-alias"
            alias.symlink_to(self.root, target_is_directory=True)
            self.assertEqual(
                ProjectBudget(self.db, "p", alias, None).model_policy().data_classes,
                frozenset({"public"}),
            )
            _ = ctl.create("isolated-project")
            self.assertEqual(
                ctl.planning_policy("isolated-project")["settings"], default
            )
            self.assertEqual(
                load_document(
                    http.put(path, json=default, headers=headers["admin"]).content
                )["settings"],
                default,
            )

    def test_telegram_project_modes_migration_and_per_message_class(self):
        ctl = self.control()
        other = "second-project"
        _ = ctl.create(other)
        member = ctl.actor.model_copy(update={"principal": "member", "admin": False})
        access = Access(
            tokens={}, telegram={"9601": ctl.actor, "9602": member}, bot_id=9600
        )
        with platform() as (origin, _, calls):
            gateway = Gateway(
                self.db, ctl.cfg, ctl.policy, access, Bot("fixture", origin)
            )
            _ = self.db.bot_preferences.insert_one(
                {"_id": "9600/9601", "project": "p", "mode": "study"}
            )

            def send(chat: int, number: int, content: str) -> str:
                gateway.message(
                    {
                        "message": {
                            "message_id": number,
                            "chat": {"id": chat, "type": "private"},
                            "from": {"id": chat, "is_bot": False},
                            "text": content,
                        }
                    }
                )
                return string_field(calls[-1], "text")

            def mode(chat: int) -> object:
                control = gateway.control(chat)
                return gateway.chat_preferences(control, chat, control.projects())[
                    1
                ].get("mode")

            self.assertEqual(mode(9601), "study")
            self.assertNotIn(
                "mode", self.db.bot_preferences.find_one({"_id": "9600/9601"}) or {}
            )
            _ = send(9601, 1, "/use " + other)
            self.assertIsNone(mode(9601))
            _ = send(9601, 2, "/mode single")
            self.assertEqual(mode(9601), "single")
            _ = send(9601, 3, "/use p")
            self.assertEqual(mode(9601), "study")
            self.assertIsNone(mode(9602))
            _ = send(9601, 4, "/mode auto")
            self.assertIsNone(mode(9601))
            _ = send(9601, 5, "/use " + other)
            self.assertEqual(mode(9601), "single")
            _ = ctl.planning_policy(
                other, ProjectModels(profiles=None, data_classes=frozenset({"public"}))
            )
            _ = send(9601, 6, "/task public Summarize these two public prices")
            row = self.db.team_requests.find_one({"request_id": "tg-9600-9601-6"}) or {}
            self.assertEqual(document(row["input"])["data_class"], "public")
            self.assertEqual(document(row["input"])["mode"], "single")
            self.assertIn("internal", send(9601, 7, "/task internal Summarize our internal prices"))
            self.assertIsNone(
                self.db.team_requests.find_one({"request_id": "tg-9600-9601-7"})
            )
            _ = send(9601, 8, "Summarize these two public prices")
            row = self.db.team_requests.find_one({"request_id": "tg-9600-9601-8"}) or {}
            self.assertEqual(document(row["input"])["data_class"], "public")
            self.assertIn("restricted", send(9601, 9, "/task restricted Explain this term"))
            # Simulate a plain message claimed before the default changed.
            text = "Summarize the old request"
            _ = self.db.bot_commands.insert_one({
                "_id": "9600/9601/10", "hash": hashlib.sha256(text.encode()).hexdigest(),
                "status": "STARTED", "project": other, "prefs": {},
            })
            self.assertIn("internal", send(9601, 10, text))

    def test_retry_keeps_the_grade_of_a_stored_request(self):
        ctl = self.control()
        team = ctl.team("p", "old-default")
        task = TeamRequest(objective="Summarize the old request")
        _ = team.intent(task.model_copy(update={"data_class": "internal"}))
        self.assertEqual(team.intent(task).data_class, "internal")
        _ = self.db.team_requests.update_one(team.scope, {"$unset": {"input.data_class": ""}})
        _ = ctl.planning_policy("p", ProjectModels(profiles=None, data_classes=frozenset({"public"})))
        with self.assertRaises(ProjectDataDenied):
            _ = ctl.task("p", team.ctx.run_id, "resume")
        with self.assertRaisesRegex(ValueError, "different instructions"):
            _ = team.intent(task.model_copy(update={"data_class": "public"}))
