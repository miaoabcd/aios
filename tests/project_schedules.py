"""Project schedules across time changes, admission, access withdrawal and both user interfaces."""

import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from unittest.mock import patch

from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright
from pydantic import TypeAdapter

from api.main import application
from core.control import Access, Control, Identity, membership_access
from core.documents import Document, document, load_document, string_field
from core.emergency import mark_stopped
from core.project_budget import ProjectLimits
from core.project_models import ProjectModels
from core.project_schedules import (
    DailySchedule,
    fire_due,
    fire_due_batches,
    schedule,
    schedules,
)
from core.project_workers import ProjectWorkers
from core.team_policy import TeamRequest
from tests.control_runtime import ManagementFixture
from tests.dashboard_runtime import serve
from tests.dispatch_runtime import message
from tests.gui import chrome_executable
from tests.team_runtime import CollaborationFixture
from tools.dispatch import dispatch_indexes, plan_next
from tools.local_tasks import Arguments, execute
from tools.operations import quarantine_restored_work
from tools.telegram_bot import Bot, Gateway
from tools.telegram_schedules import schedule_command


def stamp(instant: str) -> int:
    return int(datetime.fromisoformat(instant + "+00:00").timestamp())


def daily(clock: str = "09:00", zone: str = "Asia/Shanghai") -> DailySchedule:
    return DailySchedule(
        local_time=clock,
        timezone=zone,
        task=TeamRequest(objective="Prepare a daily report"),
    )


class ScheduleTests(ManagementFixture):
    def member(self) -> tuple[Control, Access, str]:
        ctl = self.control()
        actor = Identity(principal=self.root.name, projects=frozenset({"p"}))
        token = "schedule-test-member-" + self.root.name * 2
        access = Access(
            tokens={hashlib.sha256(token.encode()).hexdigest(): actor},
            telegram={"91": actor},
            bot_id=931,
        )
        self.addCleanup(
            self.db.project_schedules.delete_many, {"principal_id": actor.principal}
        )
        return Control(self.db, ctl.cfg, ctl.policy, actor), access, token

    def test_retired_zone_pauses_only_its_plan_and_can_be_repaired(self):
        ctl, access, _ = self.member()
        for name in ("stale", "healthy"):
            _ = schedule(ctl, "p", name, daily())
        rows = self.db.project_schedules
        _ = rows.update_one(
            {"name": "stale"},
            {
                "$set": {
                    "spec.timezone": "Retired/Example",
                    "next_at": 1,
                }
            },
        )
        _ = rows.update_one({"name": "healthy"}, {"$set": {"next_at": 2}})
        self.assertIn("healthy", schedule_command(ctl, "p", "/schedules", ""))
        self.assertTrue(fire_due(self.db, ctl.cfg, ctl.policy, access))
        stale = schedule(ctl, "p", "stale")
        self.assertEqual(
            (stale["enabled"], stale["next_at"], stale["paused_reason"]),
            (False, None, "invalid_schedule"),
        )
        self.assertEqual(
            document(schedule(ctl, "p", "healthy")["last"])["status"], "submitted"
        )
        self.assertFalse(fire_due(self.db, ctl.cfg, ctl.policy, access))
        self.assertIn(
            "Retired/Example", schedule_command(ctl, "p", "/schedule", "show stale")
        )
        with self.assertRaisesRegex(ValueError, "修正配置"):
            _ = schedule(ctl, "p", "stale", "resume")
        self.assertFalse(schedule(ctl, "p", "stale", daily(zone="UTC"))["enabled"])
        self.assertTrue(schedule(ctl, "p", "stale", "resume")["enabled"])

    def test_locked_oldest_batch_does_not_starve_another_project(self):
        ctl, access, _ = self.member()
        admin = self.control()
        access = Access(tokens=access.tokens, telegram={"92": admin.actor})
        _ = admin.create("other")
        self.addCleanup(self.db.project_schedules.delete_many, {"project_id": "other"})
        for i in range(16):
            _ = schedule(ctl, "p", f"locked-{i}", daily())
        _ = schedule(admin, "other", "available", daily())
        _ = self.db.project_schedules.update_many(
            {"project_id": "p"}, {"$set": {"next_at": 1}}
        )
        _ = self.db.project_schedules.update_one(
            {"project_id": "other"}, {"$set": {"next_at": 2}}
        )
        with membership_access(ctl.actor.principal, "p"):
            batches = fire_due_batches(self.db, ctl.cfg, ctl.policy, access)
            self.assertFalse(next(batches))
            self.assertTrue(next(batches))
            self.assertEqual(
                document(schedule(admin, "other", "available")["last"])["status"],
                "submitted",
            )
            self.assertIsNone(next(batches, None))
        self.assertTrue(fire_due(self.db, ctl.cfg, ctl.policy, access))
        self.assertEqual(
            self.db.team_requests.count_documents(
                {"principal_id": ctl.actor.principal}
            ),
            16,
        )

    def test_scan_continues_across_identical_deadlines(self):
        ctl, access, _ = self.member()
        for i in range(19):
            _ = schedule(ctl, "p", f"tie-{i}", daily())
        scope = {"principal_id": ctl.actor.principal}
        _ = self.db.project_schedules.update_many(scope, {"$set": {"next_at": 1}})
        batches = fire_due_batches(self.db, ctl.cfg, ctl.policy, access)
        self.assertTrue(next(batches))
        self.assertEqual(self.db.team_requests.count_documents(scope), 16)
        self.assertTrue(next(batches))
        self.assertEqual(self.db.team_requests.count_documents(scope), 19)
        self.assertIsNone(next(batches, None))

    def test_local_dates_and_dst(self):
        spec = daily("02:30", "America/New_York")
        self.assertEqual(
            spec.occurrence(stamp("2026-03-08 00:00"), future=True),
            stamp("2026-03-09 06:30"),
        )
        fold = daily("01:30", "America/New_York")
        self.assertEqual(
            fold.occurrence(stamp("2026-11-01 00:00"), future=True),
            stamp("2026-11-01 05:30"),
        )
        self.assertEqual(
            fold.occurrence(stamp("2026-11-01 05:30"), future=True),
            stamp("2026-11-02 06:30"),
        )
        self.assertEqual(
            fold.occurrence(stamp("2026-11-01 06:31"), future=False),
            stamp("2026-11-01 05:30"),
        )
        for clock, zone in (("24:00", "UTC"), ("9:00", "UTC"), ("09:00", "../bad")):
            with self.assertRaises(ValueError):
                _ = daily(clock, zone)

    def test_stable_occurrence_and_deferred_planning(self):
        ctl, access, _ = self.member()
        dispatch_indexes(self.db)
        monday = stamp("2026-11-02 01:00")
        thursday = stamp("2026-11-05 05:00")
        with patch("core.project_schedules.time.time", return_value=monday - 2):
            self.assertEqual(schedule(ctl, "p", "report", daily())["next_at"], monday)
            self.assertFalse(fire_due(self.db, ctl.cfg, ctl.policy, access))
        with patch("core.project_schedules.time.time", return_value=thursday):
            with ThreadPoolExecutor(max_workers=2) as pool:
                fires = [
                    pool.submit(fire_due, self.db, ctl.cfg, ctl.policy, access)
                    for _ in range(2)
                ]
                results = [job.result() for job in fires]
            self.assertEqual(results.count(True), 1)
            last = document(schedule(ctl, "p", "report")["last"])
            self.assertEqual(last["day"], "2026-11-05")
            run = string_field(last, "run_id")
            self.assertEqual(ctl.task("p", run, "status")["status"], "received")
            # Replay the crash boundary between durable intake and the schedule receipt across midnight.
            _ = self.db.project_schedules.update_one(
                {"principal_id": ctl.actor.principal},
                {"$set": {"next_at": monday, "pending_at": last["scheduled_at"]}},
            )
        with patch("core.project_schedules.time.time", return_value=thursday + 86400):
            self.assertTrue(fire_due(self.db, ctl.cfg, ctl.policy, access))
            self.assertEqual(schedule(ctl, "p", "report")["last"], last)
            self.assertEqual(
                self.db.team_requests.count_documents(
                    {"principal_id": ctl.actor.principal}
                ),
                1,
            )
            self.assertTrue(plan_next(self.db, ctl.cfg, ctl.policy, access))
            self.assertEqual(ctl.task("p", run, "status")["status"], "waiting_worker")
            self.assertFalse(plan_next(self.db, ctl.cfg, ctl.policy, access))

    def test_scope_policy_stop_revocation_and_restore(self):
        ctl, access, _ = self.member()
        other = self.control()
        _ = schedule(ctl, "p", "report", daily())
        self.assertEqual(schedules(other, "p")[0], [])
        with self.assertRaises(ValueError):
            _ = schedule(other, "p", "report", "pause")
        with self.assertRaises(PermissionError):
            _ = schedules(ctl, "unassigned")
        service = Control(
            self.db,
            ctl.cfg,
            ctl.policy,
            Identity(principal=ctl.actor.principal, service=True),
        )
        with self.assertRaises(PermissionError):
            _ = schedule(service, "p", "report")
        query = {"principal_id": ctl.actor.principal}
        _ = self.db.project_schedules.update_one(query, {"$set": {"next_at": 1}})
        mark_stopped()
        self.assertFalse(fire_due(self.db, ctl.cfg, ctl.policy, access))
        (self.root / "state" / "STOPPED").unlink()
        key = ProjectWorkers.key("p", ctl.context("p").project)
        self.addCleanup(self.db.project_models.delete_one, {"_id": key})
        ProjectModels(profiles=None, data_classes=frozenset()).save(
            self.db, key, ctl.policy
        )
        self.assertTrue(fire_due(self.db, ctl.cfg, ctl.policy, access))
        self.assertEqual(
            document(schedule(ctl, "p", "report")["last"])["status"], "policy_denied"
        )
        self.assertEqual(self.db.team_requests.count_documents(query), 0)
        _ = other.assign("p", ctl.actor.principal, False, access)
        self.assertEqual(
            (self.db.project_schedules.find_one(query) or {})["paused_reason"],
            "access_revoked",
        )
        _ = other.assign("p", ctl.actor.principal, True, access)
        self.assertFalse(schedule(ctl, "p", "report")["enabled"])
        _ = schedule(ctl, "p", "report", "resume")
        quarantine_restored_work(self.db)
        self.assertEqual(schedule(ctl, "p", "report")["paused_reason"], "restored")
        self.assertFalse(fire_due(self.db, ctl.cfg, ctl.policy, access))

    def test_budget_and_removed_login_are_checked_at_dispatch(self):
        ctl, access, _ = self.member()
        admin = self.control()
        query = {"principal_id": ctl.actor.principal}
        _ = schedule(ctl, "p", "report", daily())
        _ = admin.limits("p", ProjectLimits(daily_events=0))
        _ = self.db.project_schedules.update_one(query, {"$set": {"next_at": 1}})
        self.assertTrue(fire_due(self.db, ctl.cfg, ctl.policy, access))
        refusal = document(schedule(ctl, "p", "report")["last"])
        self.assertEqual(
            (refusal["status"], refusal["limit"]), ("budget_denied", "daily_events")
        )
        _ = admin.limits("p", ProjectLimits())
        _ = self.db.project_schedules.update_one(query, {"$set": {"next_at": 1}})
        self.assertTrue(fire_due(self.db, ctl.cfg, ctl.policy, access))
        run = string_field(document(schedule(ctl, "p", "report")["last"]), "run_id")
        removed = Access(tokens={"admin": admin.actor})
        self.assertTrue(plan_next(self.db, ctl.cfg, ctl.policy, removed))
        self.assertEqual(ctl.task("p", run, "status")["status"], "cancelled")
        _ = self.db.project_schedules.update_one(query, {"$set": {"next_at": 1}})
        self.assertTrue(fire_due(self.db, ctl.cfg, ctl.policy, removed))
        row = schedule(ctl, "p", "report")
        self.assertFalse(row["enabled"])
        self.assertEqual(row["paused_reason"], "access_revoked")

    def test_api_telegram_and_pagination(self):
        ctl, access, token = self.member()
        app = application(self.db, ctl.cfg, ctl.policy, access)
        bot = Bot("fixture", "http://127.0.0.1")
        gateway = Gateway(self.db, ctl.cfg, ctl.policy, access, bot)
        replies: list[str] = []

        def send(_method: str, fields: Document) -> Document:
            replies.append(string_field(fields, "text"))
            return {"message_id": 210}

        with (
            patch.object(bot, "call", side_effect=send),
            TestClient(app, headers={"Authorization": "Bearer " + token}) as client,
        ):
            gateway.message(message(91, 1, "/use p"))
            gateway.message(
                message(91, 2, "/schedule daily morning 09:00 Asia/Shanghai 每日摘要")
            )
            self.assertIn("morning", replies[-1])
            base = "/projects/p/schedules"
            self.assertEqual(
                client.get(base + "/morning").json()["spec"]["task"]["data_class"],
                "public",
            )
            gateway.message(message(91, 3, "/schedule show morning"))
            self.assertIn("每日摘要", replies[-1])
            self.assertEqual(
                client.post(base + "/morning/pause").json()["enabled"], False
            )
            self.assertEqual(
                client.put(
                    base + "/morning", json=daily().model_dump(mode="json")
                ).json()["enabled"],
                False,
            )
            gateway.message(message(91, 4, "/schedule resume morning"))
            self.assertTrue(schedule(ctl, "p", "morning")["enabled"])
            for i in range(12):
                _ = schedule(ctl, "p", f"other-{i:02d}", daily())
            gateway.message(message(91, 5, "/schedules"))
            first, cursor = schedules(ctl, "p")
            self.assertEqual(len(first), 10)
            assert cursor is not None
            self.assertIn("/schedules " + cursor, replies[-1])
            remainder = client.get(base, params={"after": cursor})
            items = TypeAdapter(list[Document]).validate_python(
                load_document(remainder.content)["items"]
            )
            self.assertEqual(len(items), 3)
            self.assertEqual(client.get("/projects/other/schedules").status_code, 403)
            version = schedule(ctl, "p", "morning")["revision"]
            self.assertTrue(client.delete(base + "/morning").json()["deleted"])
            stale = client.put(
                base + "/morning",
                params={"revision": str(version)},
                json=daily().model_dump(mode="json"),
            )
            self.assertEqual(stale.status_code, 409)
            self.assertNotEqual(client.get(base + "/morning").status_code, 200)

    def test_console_member_can_manage_daily_task(self):
        ctl, access, token = self.member()
        with (
            serve(application(self.db, ctl.cfg, ctl.policy, access)) as url,
            sync_playwright() as pw,
        ):
            browser = pw.chromium.launch(executable_path=str(chrome_executable()))
            try:
                page = browser.new_page()
                _ = page.goto(url)
                page.get_by_label("访问令牌").fill(token)
                page.get_by_role("button", name="登录", exact=True).click()
                page.get_by_role("button", name="定时任务", exact=True).click()
                page.get_by_label("计划名称").fill("morning-report")
                page.get_by_label("时区").fill("Asia/Shanghai")
                page.get_by_label("任务说明").fill("本日变更摘要")
                page.get_by_role("button", name="创建", exact=True).click()
                row = page.get_by_role("listitem").filter(has_text="morning-report")
                expect(row).to_contain_text("下次提交")
                row.get_by_role("button", name="暂停").click()
                expect(row).to_contain_text("已暂停")
                row.get_by_role("button", name="编辑").click()
                page.get_by_label("每日提交时间").fill("16:00")
                page.get_by_role("button", name="保存", exact=True).click()
                expect(row).to_contain_text("16:00")
                row.get_by_role("button", name="恢复").click()
                expect(row).to_contain_text("下次提交")
                _ = self.db.project_schedules.update_one(
                    {"principal_id": ctl.actor.principal, "name": "morning-report"},
                    {"$set": {"spec.timezone": "Retired/Example", "next_at": 1}},
                )
                self.assertTrue(fire_due(self.db, ctl.cfg, ctl.policy, access))
                expect(row).to_contain_text("配置已失效", timeout=15000)
                row.get_by_role("button", name="编辑").click()
                page.get_by_label("时区").fill("UTC")
                page.get_by_role("button", name="保存", exact=True).click()
                expect(row).to_contain_text("UTC")
                row.get_by_role("button", name="恢复").click()
                expect(row).to_contain_text("下次提交")
            finally:
                browser.close()


class ScheduledWorkerTests(CollaborationFixture):
    def test_due_plan_reaches_worker_and_verified_result(self):
        policy = self.policy()
        _ = self.setup_team(policy, "probe")
        policy_file = self.root / "scheduled-policy.json"
        _ = policy_file.write_text(policy.model_dump_json())
        cfg = self.cfg.model_copy(update={"team_policy": policy_file})
        actor = Identity(principal=cfg.principal_id, projects=frozenset({"p"}))
        access = Access(tokens={}, telegram={"91": actor})
        ctl = Control(self.db, cfg, policy, actor)
        task = TeamRequest(
            objective="Summarize the supplied evidence",
            mode="single",
            single_role="researcher",
        )
        _ = schedule(
            ctl,
            "p",
            "briefing",
            DailySchedule(local_time="09:00", timezone="UTC", task=task),
        )
        _ = self.db.project_schedules.update_one(
            {"principal_id": actor.principal}, {"$set": {"next_at": 1}}
        )
        self.assertTrue(fire_due(self.db, cfg, policy, access))
        run = string_field(document(schedule(ctl, "p", "briefing")["last"]), "run_id")
        self.assertTrue(plan_next(self.db, cfg, policy, access))
        self.assertEqual(
            execute(self.db, cfg, Arguments(action="work", project="p", once=True)),
            {"run_id": run, "status": "completed"},
        )
        result = ctl.task("p", run, "result")
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["worker_results"])
