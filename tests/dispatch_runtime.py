"""Durable Telegram planning and authorization-aware background dispatch regressions."""

import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from core.control import Access, Control, Identity, finish_withdrawal
from core.documents import Document, document, string_field
from core.google_drive import delivery_access
from core.project_workers import ProjectWorkers
from core.team_policy import TeamRequest
from tests.control_runtime import ManagementFixture
from tools.dispatch import (
    authorized_config,
    dispatch_indexes,
    health_projects,
    identities,
    plan_next,
    scopes,
)
from tools.team import Arguments, execute
from tools.telegram_bot import Bot, BotRateLimited, Gateway


def message(chat: int, number: int, command: str) -> Document:
    return {"update_id": number, "message": {"message_id": number, "chat": {"id": chat, "type": "private"},
                                             "from": {"id": chat, "is_bot": False}, "text": command}}


class DispatchTests(ManagementFixture):
    def test_poll_advances_and_assigns_while_the_first_reply_is_still_sending(self):
        ctl = self.control()
        member = Identity(principal="poll-member", projects=frozenset({"p"}))
        access = Access(tokens={}, bot_id=776, telegram={"771": member, "772": ctl.actor})
        _ = ctl.create("poll-project")
        bot = Bot("fixture", "http://127.0.0.1")
        gateway = Gateway(self.db, ctl.cfg, ctl.policy, access, bot)
        entered, release, queued = Event(), Event(), Event()
        updates = [message(771, 1, "/resource"), message(772, 2, "/assign poll-project 771")]
        real_message = gateway.message

        def handoff(update: Document, *, defer_reply: bool = False) -> None:
            real_message(update, defer_reply=defer_reply)
            if update["update_id"] == 1:
                queued.set()
                self.assertTrue(entered.wait(5))

        def call(method: str, fields: Document) -> object:
            if method == "getUpdates":
                return updates
            if fields["chat_id"] == 771:
                entered.set()
                self.assertTrue(release.wait(8))
            return {"message_id": 99}

        with (
            patch.object(bot, "call", side_effect=call),
            patch.object(gateway, "message", side_effect=handoff),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            intake = pool.submit(gateway.poll)
            try:
                self.assertTrue(queued.wait(4))
                sender = pool.submit(gateway.refresh)
                intake.result(timeout=5)
                self.assertEqual((self.db.bot_offsets.find_one({"_id": "776"}) or {})["next"], 3)
                self.assertIn("poll-project", gateway.control(771).projects())
                self.assertFalse(sender.done())
            finally:
                release.set()
            sender.result(timeout=5)

    def test_deferred_replies_keep_chat_order_past_rate_limit_and_restart(self):
        ctl = self.control()
        member = Identity(principal="queued-member", projects=frozenset({"p"}))
        access = Access(tokens={}, bot_id=777, telegram={"771": member, "772": ctl.actor})
        bot = Bot("fixture", "http://127.0.0.1")
        first = Gateway(self.db, ctl.cfg, ctl.policy, access, bot)
        accepted: list[tuple[int, int]] = []
        attempts: list[tuple[int, int]] = []
        updates = [message(771, n, "/help") for n in range(1, 37)] + [message(772, 37, "/projects")]

        def call(method: str, fields: Document) -> object:
            if method == "getUpdates":
                return updates
            address = (int(str(fields["chat_id"])), int(str(document(fields["reply_parameters"])["message_id"])))
            attempts.append(address)
            if address == (771, 1) and len(attempts) == 1:
                raise BotRateLimited(60)
            accepted.append(address)
            return {"message_id": 91}

        with patch.object(bot, "call", side_effect=call):
            first.poll()
            first.poll()
            self.assertEqual(attempts, [])
            worker = Gateway(self.db, ctl.cfg, ctl.policy, access, bot)
            worker.send_replies()
            worker.send_replies()
            self.assertEqual(attempts, [(771, 1), (772, 37)])
            key = "777/771/1"
            _ = self.db.bot_commands.update_one({"_id": key}, {"$set": {"send_after": 0}})
            _ = self.db.bot_deliveries.update_one({"_id": worker.delivery_id(key)}, {"$set": {"retry_at": 0}})
            # A crash after claiming message 2 leaves its Telegram outcome unknowable.
            ambiguous = worker.delivery_id("777/771/2")
            _ = self.db.bot_deliveries.insert_one({"_id": ambiguous, "status": "SENDING"})
            worker.recover_sends()
            for _ in range(3):
                worker.send_replies()
            expected = [(772, 37), (771, 1), *((771, n) for n in range(3, 37))]
            self.assertEqual(accepted, expected)
            self.assertEqual((self.db.bot_deliveries.find_one({"_id": ambiguous}) or {})["status"], "UNKNOWN")
            self.assertEqual(self.db.bot_commands.count_documents({"bot_id": 777, "send_after": {"$exists": True}}), 0)

    def test_changed_chat_identity_withholds_queued_task_and_releases_the_next_reply(self):
        ctl = self.control()
        member = Identity(principal="former-member", projects=frozenset({"p"}))
        bot = Bot("fixture", "http://127.0.0.1")
        original = Gateway(self.db, ctl.cfg, ctl.policy, Access(tokens={}, bot_id=778, telegram={"771": member}), bot)
        run = original.control(771).context("p", "tg-778-771-1").run_id
        self.addCleanup(self.db.team_requests.delete_one, {"_id": run})
        with patch.object(bot, "call", return_value=[message(771, 1, "/task public Confirm the receipt")]):
            original.poll()
        updated = Gateway(self.db, ctl.cfg, ctl.policy, Access(tokens={}, bot_id=778, telegram={"771": ctl.actor}), bot)
        with patch.object(bot, "call", return_value=[message(771, 2, "/help")]):
            updated.poll()
        with patch.object(bot, "call", return_value={"message_id": 99}) as send:
            updated.refresh()
            updated.refresh()
        send.assert_called_once()
        self.assertEqual((self.db.bot_commands.find_one({"_id": "778/771/1"}) or {})["status"], "WITHDRAWN")
        job = self.db.bot_jobs.find_one({"_id": "tg-778-771-1"}) or {}
        self.assertIs(job["done"], True)
        self.assertEqual(job["delivery_status"], "MEMBERSHIP_REVOKED")

    def test_timeout_does_not_hold_cursor_or_duplicate_planning_and_terminal_notification(self):
        ctl = self.control()
        access = Access(tokens={}, bot_id=713, telegram={"711": ctl.actor, "712": ctl.actor})
        bot = Bot("fixture", "http://127.0.0.1:9091")
        gateway = Gateway(self.db, ctl.cfg, ctl.policy, access, bot)
        _ = self.db.bot_preferences.insert_one({"_id": "713/711", "project": "p"})
        incoming = [message(711, 1, "/task public 确认收据"), message(712, 2, "/help")]
        calls: list[str] = []

        def call(method: str, fields: Document) -> object:
            if method == "getUpdates":
                return incoming if fields["offset"] == 0 else []
            calls.append(method)
            return {"message_id": 934}

        run = ctl.context("p", "tg-713-711-1").run_id
        with patch.object(bot, "call", side_effect=call):
            gateway.poll()
            self.assertEqual((self.db.bot_offsets.find_one({"_id": "713"}) or {}).get("next"), 3)
            self.assertEqual(calls, [])
            gateway.send_replies()
            self.assertEqual(calls.count("sendMessage"), 2)
            row = self.db.team_requests.find_one({"_id": run}) or {}
            self.assertEqual(document(row["planning"])["attempts"], 0)
            # Worker restart reads the immutable input and uses the persisted retry boundary.
            with patch.object(Control, "submit", side_effect=subprocess.TimeoutExpired("planner", 1)) as model:
                for _ in range(3):
                    _ = self.db.team_requests.update_one({"_id": run}, {"$set": {"planning.next": 0}})
                    self.assertTrue(plan_next(self.db, ctl.cfg, ctl.policy, access))
                    self.assertFalse(plan_next(self.db, ctl.cfg, ctl.policy, access))
                self.assertEqual(model.call_count, 3)
            self.assertEqual(ctl.task("p", run, "status")["status"], "waiting_master")
            gateway.message(message(711, 3, "/resume " + run))
            self.assertTrue(plan_next(self.db, ctl.cfg, ctl.policy, access))
            self.assertEqual(ctl.task("p", run, "status")["status"], "waiting_worker")
            gateway.message(message(711, 4, "/stop " + run))
            gateway.refresh()
            job = self.db.bot_jobs.find_one({"_id": "tg-713-711-1"}) or {}
            self.assertIs(job.get("done"), True)
            self.assertEqual(job["delivery_status"], "SENT")
            with patch.object(Control, "team", side_effect=AssertionError("closed job was read")):
                gateway.refresh()

    def test_stopall_from_another_chat_while_the_planner_is_stalled(self):
        ctl = self.control()
        access = Access(tokens={}, bot_id=727, telegram={"720": ctl.actor, "721": ctl.actor})
        gateway = Gateway(self.db, ctl.cfg, ctl.policy, access, Bot("fixture", "http://127.0.0.1:9091"))
        _ = self.db.bot_preferences.insert_one({"_id": "727/720", "project": "p"})
        entered, release = Event(), Event()
        req = "tg-727-720-2"
        with patch.object(gateway.bot, "call", return_value={"message_id": 801}):
            gateway.message(message(720, 2, "安排一项测试"))

            def stall(*_args: object, **_kwargs: object) -> None:
                entered.set()
                _ = release.wait(10)
                raise subprocess.TimeoutExpired("planner", 1)

            with patch.object(Control, "submit", side_effect=stall), ThreadPoolExecutor(max_workers=1) as thread:
                work = thread.submit(plan_next, self.db, ctl.cfg, ctl.policy, access)
                try:
                    self.assertTrue(entered.wait(5))
                    gateway.message(message(721, 3, "/stopall"))
                    self.assertEqual(ctl.team("p", req).status()["status"], "cancelled")
                finally:
                    release.set()
                self.assertTrue(work.result(timeout=5))
        self.assertEqual(ctl.team("p", req).status()["status"], "cancelled")

    def test_revocation_closes_work_and_preserves_receipts_and_other_principals(self):
        admin = self.control()
        target = Identity(principal="member")
        access = Access(tokens={}, bot_id=702, telegram={"703": target, "704": admin.actor})
        _ = admin.assign("p", "member", True, access)
        member = Control(self.db, admin.cfg, admin.policy, target)
        req = TeamRequest(objective="待规划")
        run = string_field(member.submit("p", "awaiting-plan", req, telegram_chat=703), "run_id")
        base: Document = {"principal_id": "member", "project_id": "p"}
        _ = self.db.workflow_runs.insert_many([
            {**base, "_id": "queued", "queue": {"state": "queued"}},
            {**base, "_id": "running", "queue": {"state": "running"}},
            {**base, "_id": "transfer", "queue": {"state": "done"}, "drive_delivery": {"state": "retry", "ids": ["x"]}},
            {**base, "_id": "no-write", "drive_delivery": {"state": "needs_permission"}},
            {**base, "_id": "old-auth", "drive_delivery": {"state": "blocked", "error": "Google returned HTTP 401"}},
            {**base, "_id": "other", "principal_id": "other", "queue": {"state": "queued"}},
        ])
        _ = self.db.team_requests.insert_many([
            {**base, "_id": "legacy-unadmitted", "status": "received"},
            {**base, "_id": "queued", "status": "received", "admitted": True},
        ])
        _ = self.db.bot_jobs.insert_one({"_id": "notification", "project": "p", "chat": 703, "bot_id": 702})
        _ = admin.assign("p", "member", False, access)
        self.assertEqual((self.db.team_requests.find_one({"_id": run}) or {}).get("status"), "cancelled")
        self.assertEqual((self.db.team_requests.find_one({"_id": "legacy-unadmitted"}) or {}).get("status"), "cancelled")
        self.assertEqual((self.db.team_requests.find_one({"_id": "queued"}) or {}).get("status"), "received")
        self.assertEqual((self.db.workflow_runs.find_one({"_id": "queued"}) or {}).get("decision"), "cancelled")
        self.assertEqual((self.db.workflow_runs.find_one({"_id": "running"}) or {}).get("decision"), "cancel_requested")
        drive = document((self.db.workflow_runs.find_one({"_id": "transfer"}) or {})["drive_delivery"])
        self.assertEqual((drive["state"], drive["ids"]), ("blocked", ["x"]))
        self.assertEqual(self.db.workflow_runs.count_documents({
            "_id": {"$in": ["no-write", "old-auth"]}, "drive_delivery.state": "blocked",
            "drive_delivery.error": "Project membership revoked",
        }), 2)
        self.assertIsNone((self.db.workflow_runs.find_one({"_id": "other"}) or {}).get("decision"))
        self.assertIs((self.db.bot_jobs.find_one({"_id": "notification"}) or {}).get("done"), True)
        # Recover an older interrupted unassignment, then grant again.
        _ = self.db.project_assignments.update_one({"principal": "member"}, {"$unset": {"work_closed": ""}})
        finish_withdrawal(self.db, access)
        _ = admin.assign("p", "member", True, access)
        self.assertEqual(member.task("p", run, "resume")["status"], "cancelled")

    def test_withdrawal_waits_for_its_transfer_without_blocking_other_projects(self):
        admin = self.control()
        _ = admin.create("independent-admission")
        member = Identity(principal="transferring-member")
        access = Access(tokens={}, telegram={"771": member})
        _ = admin.assign("p", member.principal, True, access)
        with ThreadPoolExecutor(max_workers=3) as pool:
            with delivery_access(member.principal, "p", shared=True):
                withdrawal = pool.submit(admin.assign, "p", member.principal, False, access)
                deadline = time.monotonic() + 4
                while not self.db.project_assignments.find_one({"principal": member.principal, "assigned": False}):
                    if time.monotonic() >= deadline:
                        self.fail("Membership did not close before transfer completion")
                    time.sleep(0.01)
                grant = pool.submit(admin.assign, "p", member.principal, True, access)
                independent = pool.submit(admin.submit, "independent-admission", "during-transfer",
                                          TeamRequest(objective="Independent project"), telegram_chat=772)
                self.assertEqual(independent.result(timeout=4)["status"], "received")
                self.assertFalse(grant.done())
            self.assertFalse(withdrawal.result(timeout=4)["assigned"])
            self.assertTrue(grant.result(timeout=4)["assigned"])
        self.assertIn("p", Control(self.db, admin.cfg, admin.policy, member).projects())

    def test_telegram_withdrawal_returns_while_a_member_upload_is_finishing(self):
        admin = self.control()
        member = Identity(principal="uploading-member")
        access = Access(tokens={}, bot_id=775, telegram={"771": member, "772": admin.actor})
        _ = admin.assign("p", member.principal, True, access)
        bot = Gateway(self.db, admin.cfg, admin.policy, access, Bot("fixture", "http://127.0.0.1:9091"))
        with (
            patch.object(bot.bot, "call", return_value={"message_id": 23}),
            ThreadPoolExecutor(max_workers=1) as pool,
            delivery_access(member.principal, "p", shared=True),
        ):
            pool.submit(bot.message, message(772, 20, "/unassign p 771")).result(timeout=4)
            pool.submit(bot.message, message(772, 21, "/assign p 771")).result(timeout=4)
            pool.submit(bot.message, message(771, 22, "/projects")).result(timeout=4)
            self.assertIsNotNone(self.db.project_assignments.find_one({
                "principal": member.principal, "assigned": False, "work_closed": False,
            }))
            self.assertIsNotNone(self.db.bot_commands.find_one({"_id": "775/771/22", "status": "PREPARED"}))
        finish_withdrawal(self.db, access)
        self.assertIsNotNone(self.db.project_assignments.find_one({
            "principal": member.principal, "assigned": False, "work_closed": True,
        }))

    def test_idle_discovery_and_distinct_logins_and_dynamic_health(self):
        ctl = self.control()
        web = Identity(principal="member", projects=frozenset({"p"}))
        access = Access(tokens={"web": web}, telegram={"704": Identity(principal="member"), "705": ctl.actor})
        dispatch_indexes(self.db)
        _ = ctl.create("dynamic-check")
        groups = identities(access)
        self.assertEqual(len(groups["member"]), 2)
        self.assertIsNotNone(authorized_config(self.db, ctl.cfg, ctl.policy, list(reversed(groups["member"])), "p"))
        self.assertIsNone(authorized_config(self.db, ctl.cfg, ctl.policy, groups["member"], "dynamic-check"))
        self.assertEqual([project for _, project in health_projects(self.db, ctl.cfg, ctl.policy, access)],
                         ["p", "dynamic-check"])
        # Only the dynamic project selects a non-subscription text role. The second
        # timer pass reuses its unexpired record even when the capability is offline.
        agent = ctl.policy.agents["worker"].model_copy(update={"roles": frozenset({"researcher"})})
        policy = ctl.policy.model_copy(update={"agents": {"worker": agent}})
        ProjectWorkers(workers={}).save(self.db, "p", ctl.cfg.projects["p"].project, policy)
        checked: list[tuple[str, object]] = []
        for _ in range(2):
            for cfg, project in health_projects(self.db, ctl.cfg, policy, access):
                checks = execute(self.db, cfg, policy, Arguments(command="refresh-health", project=project, request="health"))
                checked.append((project, checks["checks"]))
        self.assertEqual(checked, [("p", []), ("dynamic-check", [
            {"agent_id": "worker", "role": "researcher", "health": "unavailable", "cli_version": ""}
        ]), ("p", []), ("dynamic-check", [])])
        with patch.object(Control, "config", side_effect=AssertionError("idle scan loaded project settings")):
            self.assertEqual(list(scopes(self.db)), [])
        _ = self.db.workflow_runs.insert_one({"_id": "active", "principal_id": "member", "project_id": "p",
                                               "queue": {"state": "queued", "created": 2}})
        self.assertEqual(list(scopes(self.db)), [("member", "p")])
