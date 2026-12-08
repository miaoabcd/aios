"""Telegram delivery and installation across retries, interrupted workers and emergency stops."""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from typing import cast
from unittest.mock import patch

import httpx

from core.control import Access, Identity
from core.documents import Document, string_field
from core.emergency import stopped
from core.project_skills import Package
from tests.control_runtime import ManagementFixture
from tests.dispatch_runtime import message
from tests.project_skills import GUIDE
from tools.telegram_bot import Bot, BotRateLimited, Gateway
from workflows.collaboration import Collaboration
from workflows.verification import RecoveryError


class TelegramDeliveryTests(ManagementFixture):
    def gateway(self, bot_id: int, actor: Identity | None = None) -> Gateway:
        ctl = self.control()
        access = Access(tokens={}, bot_id=bot_id, telegram={"711": actor or ctl.actor, "712": ctl.actor})
        return Gateway(self.db, ctl.cfg, ctl.policy, access, Bot("fixture", "http://127.0.0.1"))

    def job(self, gateway: Gateway) -> str:
        bot_id = gateway.access.bot_id
        req = f"tg-{bot_id}-711-1"
        _ = self.db.bot_jobs.insert_one(
            {"_id": req, "chat": 711, "number": 1, "project": "p", "kind": "team", "bot_id": bot_id}
        )
        _ = self.db.bot_deliveries.insert_one(
            {"_id": gateway.delivery_id(f"{bot_id}/711/1"), "status": "SENT", "message_id": 99}
        )
        return req

    def test_verification_backoff_then_sends_only_verified_result(self):
        gateway = self.gateway(811)
        req = self.job(gateway)
        ctx = self.control().context("p", req)
        _ = self.db.workflow_runs.insert_one({"_id": ctx.run_id, "queue": {"state": "done", "outcome": "completed"}})
        with (
            patch.object(Collaboration, "result", side_effect=[PermissionError("local file"), {"status": "completed"}]) as result,
            patch.object(gateway.bot, "call", return_value={"message_id": 100}) as send,
        ):
            gateway.refresh()
            gateway.refresh()
            self.assertEqual(result.call_count, 1)
            row = self.db.bot_jobs.find_one({"_id": req}) or {}
            self.assertEqual(row["delivery_status"], "WAITING_VERIFICATION")
            self.assertIsNot(row.get("done"), True)
            _ = self.db.bot_jobs.update_one({"_id": req}, {"$set": {"next_check": 0}})
            gateway.refresh()
            gateway.refresh()
            self.assertEqual([c.args[0] for c in send.call_args_list], ["editMessageText", "sendDocument"])
            self.assertIs((self.db.bot_jobs.find_one({"_id": req}) or {}).get("done"), True)

    def test_repeat_progress_reports_each_transition_once(self):
        gateway = self.gateway(812)
        req = self.job(gateway)
        statuses = ("queued", "queued", "paused", "queued")
        with (
            patch.object(Collaboration, "result", side_effect=[{"status": state} for state in statuses]),
            patch.object(gateway.bot, "call", return_value={"message_id": 99}) as send,
        ):
            for _ in statuses:
                gateway.refresh()
        self.assertEqual([cast(Document, c.args[1])["text"] for c in send.call_args_list], [
            "任务状态 queued", "任务状态 paused", "任务状态 queued"
        ])
        self.assertEqual((self.db.bot_jobs.find_one({"_id": req}) or {})["notice_version"], 3)

    def test_rate_limit_retries_command_and_attachment_after_deadline(self):
        gateway = self.gateway(813)
        limited = httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 17}})
        accepted = httpx.Response(200, json={"ok": True, "result": {"message_id": 99}})
        with patch("httpx.Client.post", side_effect=[limited, accepted]) as send:
            gateway.message(message(711, 2, "/help"))
            gateway.refresh()
            self.assertEqual(send.call_count, 1)
            ledger = gateway.delivery_id("813/711/2")
            row = self.db.bot_deliveries.find_one({"_id": ledger}) or {}
            self.assertEqual(row["status"], "RETRY")
            self.assertGreater(float(str(row["retry_at"])), 0)
            _ = self.db.bot_deliveries.update_one({"_id": ledger}, {"$set": {"retry_at": 0}})
            _ = self.db.bot_commands.update_one({"_id": "813/711/2"}, {"$set": {"send_after": 0}})
            gateway.refresh()
            gateway.refresh()
            self.assertEqual(send.call_count, 2)
        req = self.job(gateway)
        with (
            patch.object(Collaboration, "result", return_value={"status": "completed"}),
            patch.object(gateway.bot, "call", side_effect=[BotRateLimited(17), {"message_id": 101}]) as send,
        ):
            gateway.refresh()
            gateway.refresh()
            self.assertEqual(send.call_count, 1)
            _ = self.db.bot_deliveries.update_one({"_id": gateway.delivery_id(req + "/result")}, {"$set": {"retry_at": 0}})
            _ = self.db.bot_jobs.update_one({"_id": req}, {"$set": {"next_check": 0}})
            gateway.refresh()
            gateway.refresh()
            self.assertEqual(send.call_count, 2)
        self.assertEqual((self.db.bot_jobs.find_one({"_id": req}) or {})["delivery_status"], "SENT")

    def test_ambiguous_document_is_never_replayed(self):
        gateway = self.gateway(814)
        req = self.job(gateway)
        with (
            patch.object(Collaboration, "result", return_value={"status": "completed"}),
            patch.object(gateway.bot, "call", side_effect=ValueError("transport failure")) as send,
        ):
            gateway.refresh()
            gateway.refresh()
            send.assert_called_once()
        self.assertEqual((self.db.bot_jobs.find_one({"_id": req}) or {})["delivery_status"], "UNKNOWN")

    def test_invalid_manual_result_does_not_block_the_next_update(self):
        gateway = self.gateway(815)
        run = "local-" + "a" * 64
        replies: list[str] = []
        def call(method: str, fields: Document) -> object:
            if method == "getUpdates":
                return [message(711, 1, "/result " + run), message(711, 2, "/help")]
            replies.append(string_field(fields, "text"))
            return {"message_id": 9}
        with patch("core.control.Control.task", side_effect=RecoveryError("Missing proof")), patch.object(gateway.bot, "call", side_effect=call):
            gateway.poll()
        self.assertIn(run, replies[0])
        self.assertIn("未通过核验", replies[0])
        self.assertIn("/help", replies[1])
        self.assertEqual((self.db.bot_offsets.find_one({"_id": "815"}) or {})["next"], 3)

    def test_background_skill_download_allows_other_chat_to_stop(self):
        gateway = self.gateway(816)
        started, release = Event(), Event()
        def download(_: str) -> Package:
            started.set()
            self.assertTrue(release.wait(5))
            return Package.read(GUIDE, archive=False)
        install = message(711, 1, "/skill_install https://github.com/example/fixture")
        with patch("tools.telegram_bot.github_package", side_effect=download) as fetch, patch.object(gateway.bot, "call", return_value={"message_id": 11}), ThreadPoolExecutor(max_workers=1) as pool:
            gateway.message(install)
            fetch.assert_not_called()
            work = pool.submit(gateway.install_next)
            try:
                self.assertTrue(started.wait(5))
                gateway.message(install)
                gateway.message(message(712, 1, "/stopall"))
                self.assertTrue(stopped())
            finally:
                release.set()
            self.assertTrue(work.result(timeout=5))
            self.assertFalse(gateway.install_next())
            fetch.assert_called_once()
        self.assertEqual(self.control().skill_library("p").installed(), [])

    def test_revoked_then_reassigned_member_does_not_install_the_old_request(self):
        admin = self.control()
        member = Identity(principal="ordinary")
        gateway = self.gateway(820, member)
        _ = admin.assign("p", member.principal, True, gateway.access)
        started, release = Event(), Event()
        def download(_: str) -> Package:
            started.set()
            self.assertTrue(release.wait(5))
            return Package.read(GUIDE, archive=False)

        install = message(711, 1, "/skill_install https://github.com/example/fixture")
        gateway.message(install)
        with patch("tools.telegram_bot.github_package", side_effect=download), ThreadPoolExecutor(max_workers=1) as pool:
            work = pool.submit(gateway.install_next)
            try:
                self.assertTrue(started.wait(5))
                _ = admin.assign("p", member.principal, False, gateway.access)
                _ = admin.assign("p", member.principal, True, gateway.access)
            finally:
                release.set()
            self.assertTrue(work.result(timeout=5))
            gateway.message(install)
            self.assertFalse(gateway.install_next())
        self.assertEqual(admin.skill_library("p").installed(), [])
        self.assertEqual((self.db.bot_commands.find_one({"_id": "820/711/1"}) or {})["status"], "WITHDRAWN")

    def test_interrupted_install_matches_the_catalog_and_does_not_reinstall_after_removal(self):
        gateway = self.gateway(817)
        package = Package.read(GUIDE, archive=False)
        install = message(711, 1, "/skill_install https://github.com/example/fixture")
        gateway.message(install)
        _ = self.control().install_skill("p", package)
        record = {"_id": "817/711/1"}
        _ = self.db.bot_commands.update_one(record, {"$set": {"status": "INSTALL_APPLYING", "install_name": package.name, "install_sha256": package.checksum()}})
        with patch("tools.telegram_bot.github_package", side_effect=AssertionError("duplicate download")):
            self.assertTrue(gateway.install_next())
            self.control().remove_skill("p", package.name)
            with patch.object(gateway.bot, "call", return_value={"message_id": 21}):
                gateway.message(install)
            self.assertFalse(gateway.install_next())
        self.assertEqual(self.control().skill_library("p").installed(), [])

    def test_migration_reopens_only_provably_undelivered_legacy_results(self):
        for bot, later in ((818, False), (819, True)):
            gateway = self.gateway(bot)
            req = self.job(gateway)
            run = self.control().context("p", req).run_id
            _ = self.db.workflow_runs.insert_one({"_id": run, "queue": {"state": "done", "outcome": "completed"}})
            _ = self.db.bot_jobs.update_one({"_id": req}, {"$set": {"done": True, "delivery_status": "SENT"}})
            notice = {"method": "editMessageText", "text": "任务或成果未能通过核验，已暂缓交付。", "message_id": 99, "chat_id": 711}
            old_key = hashlib.sha256(json.dumps(notice, sort_keys=True).encode()).hexdigest()
            _ = self.db.bot_deliveries.insert_one({"_id": gateway.delivery_id(req + "/" + old_key), "message_id": 99, "status": "SENT"})
            if later:
                _ = self.db.bot_deliveries.insert_one({"_id": gateway.delivery_id(req + "/another"), "message_id": 103, "status": "SENT"})
            gateway.recover_notifications()
            self.assertIs((self.db.bot_jobs.find_one({"_id": req}) or {})["done"], later)
