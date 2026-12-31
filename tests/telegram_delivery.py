"""Telegram delivery and installation across retries, interrupted workers and emergency stops."""

import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from typing import cast
from unittest.mock import patch

import httpx
from bson import BSON

from core.agent_registry import WorkerBlocked
from core.control import Access, Identity
from core.documents import Document, document, load_document, string_field
from core.emergency import stopped
from core.locks import ResourceBusy
from core.native_login import WorkerLoginRequired
from core.project_products import EditorialTeam, ProjectProduct
from core.project_schedules import DailySchedule, fire_due, schedule
from core.project_skills import Package
from core.project_workers import ProjectWorkers
from core.team_policy import TeamRequest, digest
from tests.control_runtime import ManagementFixture
from tests.dispatch_runtime import message
from tests.project_skills import GUIDE
from tests.team_runtime import CollaborationFixture
from tools.dispatch import plan_next
from tools.telegram_bot import Bot, BotRateLimited, BotRefused, Gateway
from tools.telegram_text import raw_request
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

    def test_drive_pending_does_not_close_watcher_or_claim_success(self):
        gateway = self.gateway(984)
        req = self.job(gateway)
        run = self.control().context("p", req).run_id
        _ = self.db.workflow_runs.insert_one({"_id": run, "queue": {"state": "done", "outcome": "completed"}})
        result: Document = {"status":"completed", "google_drive":{"state":"retry"}}
        with (patch.object(Collaboration, "result", return_value=result),
              patch.object(gateway.bot, "call", return_value={"message_id": 7}) as send):
            gateway.refresh()
            self.assertFalse((self.db.bot_jobs.find_one({"_id":req}) or {}).get("done"))
            result["google_drive"] = {"state": "needs_authorization"}
            _ = self.db.bot_jobs.update_one({"_id":req}, {"$unset":{"next_check":""}})
            gateway.refresh()
            self.assertIn("授权", str(send.call_args))
            self.assertNotIn("任务已完成", str(send.call_args))
            self.assertFalse((self.db.bot_jobs.find_one({"_id":req}) or {}).get("done"))
            result["google_drive"] = {"state":"uploaded","files":[{"url":"https://example.org/report"}]}
            _ = self.db.bot_jobs.update_one({"_id":req}, {"$unset":{"next_check":""}})
            gateway.refresh()
            self.assertIn("example.org/report", str(send.call_args))
            self.assertTrue((self.db.bot_jobs.find_one({"_id":req}) or {}).get("done"))

    def test_quiet_verification_alert_only_once_then_recovers(self):
        gateway = self.gateway(985)
        req = self.job(gateway)
        run = self.control().context("p", req).run_id
        _ = self.db.workflow_runs.insert_one({"_id": run, "queue": {"state":"done","outcome":"completed"}})
        _ = self.db.bot_jobs.update_one({"_id":req},{"$set":{"final_only":True,"verification_failures":8}})
        with patch.object(Collaboration,"result",side_effect=[ValueError(),ValueError(),{"status":"completed","summary":"verified"}]), patch.object(
                gateway.bot, "call", return_value={"message_id":7}) as send:
            for expected in (1,1,2):
                _ = self.db.bot_jobs.update_one({"_id":req}, {"$unset":{"next_check":""}})
                gateway.refresh()
                self.assertEqual(send.call_count, expected)
            self.assertIn("verified", str(send.call_args))

    def test_studio_card_error_retries_without_dropping_receipt(self):
        gateway = self.gateway(986)
        key = "b"*16
        ws = ProjectWorkers.key("p", self.control().context("p").project)
        _ = self.db.studio_profiles.insert_one({"_id":ws})
        self.addCleanup(self.db.studio_profiles.delete_one, {"_id":ws})
        _ = self.db.studio_jobs.insert_one({"_id":key,"state":"done","bot":986,"chat":711,"project_id":"p",
                                             "principal_id":self.control().actor.principal,"action":"plan","workspace":ws,"notify":True})
        self.addCleanup(self.db.studio_jobs.delete_one, {"_id":key})
        with patch("tools.telegram_bot.receipt", side_effect=ValueError("malformed")):
            gateway.send_studio_results()
        row = self.db.studio_jobs.find_one({"_id":key}) or {}
        self.assertTrue(row.get("notify"))
        self.assertIn("notify_after", row)

    def test_explicit_card_refusal_falls_back_once_but_unknown_send_never_replays(self):
        gateway = self.gateway(989)
        ws = ProjectWorkers.key("p", self.control().context("p").project)
        _ = self.db.studio_profiles.insert_one({"_id":ws})
        self.addCleanup(self.db.studio_profiles.delete_one, {"_id":ws})
        for key, failure in (("7" * 16, BotRefused()), ("8" * 16, ValueError("uncertain"))):
            _ = self.db.studio_jobs.insert_one({"_id":key, "bot":989, "chat":711, "project_id":"p",
                "principal_id":self.control().actor.principal, "workspace":ws, "action":"plan",
                "state":"done", "notify":True})
            self.addCleanup(self.db.studio_jobs.delete_one, {"_id":key})
            with patch.object(gateway.bot, "call", side_effect=[failure, {"message_id":7}]) as send:
                gateway.send_studio_results()
                gateway.send_studio_results()
                if isinstance(failure, BotRefused):
                    self.assertEqual(send.call_count, 2)
                    self.assertIn("/studio show " + key, str(send.call_args))
                else:
                    send.assert_called_once()

    def test_studio_release_alert_and_final_receipt_are_distinct(self):
        gateway = self.gateway(988)
        key = "e" * 16
        ws = ProjectWorkers.key("p", self.control().context("p").project)
        _ = self.db.studio_profiles.insert_one({"_id":ws})
        self.addCleanup(self.db.studio_profiles.delete_one, {"_id":ws})
        _ = self.db.studio_jobs.insert_one({"_id":key, "bot":988, "chat":711, "project_id":"p",
            "principal_id":self.control().actor.principal, "workspace":ws, "action":"render",
            "state":"releasing", "gpu_quarantine":True, "detail":"待核对", "notify":True})
        self.addCleanup(self.db.studio_jobs.delete_one, {"_id":key})
        with patch.object(gateway.bot, "call", return_value={"message_id":3}) as send:
            gateway.send_studio_results()
            self.assertIn("待核对", str(send.call_args))
            _ = self.db.studio_jobs.update_one({"_id":key}, {"$set":{
                "gpu_quarantine":False,"state":"cancelled","notify":True,"detail":"已确认回收"}})
            gateway.send_studio_results()
            gateway.send_studio_results()
            self.assertEqual(send.call_count, 2)
            self.assertIn("已确认回收", str(send.call_args))

    def test_schedule_refusal_is_not_silent_and_only_alerts_owner(self):
        gateway = self.gateway(927, Identity(principal="outsider", projects=frozenset({"p"})))
        ctl = gateway.control(712)
        _ = schedule(ctl, "p", "refused", DailySchedule.model_validate({
            "local_time": "07:00", "timezone": "Australia/Sydney", "task": {"objective": "private draft"},
        }))
        self.addCleanup(self.db.project_schedules.delete_one, {"name":"refused"})
        _ = self.db.project_schedules.update_one({"name":"refused"}, {"$set":{"next_at":1}})
        with patch("core.control.Control.submit", side_effect=ValueError("private")):
            self.assertTrue(fire_due(self.db, ctl.cfg, ctl.policy, gateway.access))
        with patch.object(gateway.bot, "call", return_value={"message_id": 5}) as send:
            gateway.refresh()
            gateway.refresh()
            send.assert_called_once()
            self.assertIn("712", str(send.call_args))
            self.assertIn("未能提交", str(send.call_args))
            self.assertNotIn("private", str(send.call_args))

    def test_login_failure_pauses_scheduled_planning_and_only_alerts_admin_once(self):
        member = Identity(principal="member", projects=frozenset({"p"}))
        gateway = self.gateway(910, member)
        ctl = gateway.control(712)
        _ = schedule(ctl, "p", "login-check", DailySchedule.model_validate({
            "local_time": "07:00", "timezone": "Australia/Sydney", "task": {"objective": "Make a digest"},
        }))
        _ = self.db.project_schedules.update_one({"name": "login-check"}, {"$set": {"next_at": 1}})
        self.assertTrue(fire_due(self.db, ctl.cfg, ctl.policy, gateway.access))
        with patch("core.control.Control.refresh_browser_workers", side_effect=WorkerLoginRequired("claude")):
            self.assertTrue(plan_next(self.db, ctl.cfg, ctl.policy, gateway.access))
            self.assertFalse(plan_next(self.db, ctl.cfg, ctl.policy, gateway.access))
        last = document(schedule(ctl, "p", "login-check")["last"])
        run = string_field(last, "run_id")
        self.assertEqual(ctl.task("p", run, "status")["status"], "waiting_worker")
        with patch.object(gateway.bot, "call", return_value={"message_id": 55}) as send:
            gateway.refresh()
            gateway.refresh()
            send.assert_called_once()
            payload = document(cast(object, send.call_args.args[1]))
            self.assertEqual(payload["chat_id"], 712)
            self.assertIn("claude auth login", string_field(payload, "text"))
            self.assertIn(run, string_field(payload, "text"))

    def test_individual_posts_only_send_one_final_after_drive(self):
        gateway = self.gateway(906)
        chat = 711
        ctl = gateway.control(chat)
        request = "tg-906-711-2"
        run = ctl.context("p", request).run_id
        _ = self.db.team_requests.insert_one({"_id": run, "project_id": "p", "principal_id": ctl.actor.principal,
                                              "project_product": "短帖", "review_each_post": True})
        final: Document = {"status": "completed", "run_id": run, "post_reviews": [
            {"slot": "01", "title": "Story", "verdict": "pass"}], "google_drive": {"state": "uploaded", "files": []}}
        with (
            patch.object(gateway.bot, "call", return_value={"message_id": 7}) as send,
            patch("core.control.Control.submit", return_value={"run_id": run, "status": "received"}),
            patch.object(Collaboration, "status", return_value={"status": "running"}),
            patch.object(Collaboration, "result", return_value=final),
        ):
            gateway.message(message(chat, 1, "/use p"))
            send.reset_mock()
            gateway.message(message(chat, 2, "写短帖"))
            gateway.refresh()
            send.assert_not_called()
            _ = self.db.workflow_runs.insert_one({"_id": run, "queue": {"state": "done", "outcome": "completed"},
                                                  "drive_delivery": {"state": "pending"}})
            _ = self.db.bot_jobs.update_one({"_id": request}, {"$unset": {"next_check": ""}})
            gateway.refresh()
            send.assert_not_called()
            _ = self.db.workflow_runs.update_one({"_id": run}, {"$set": {"drive_delivery.state": "uploaded"}})
            _ = self.db.bot_jobs.update_one({"_id": request}, {"$unset": {"next_check": ""}})
            gateway.refresh()
            gateway.refresh()
            self.assertEqual(send.call_count, 1)
            self.assertIn("1/1 篇通过", string_field(cast(Document, send.call_args.args[1]), "text"))

    def test_public_scheduled_final_is_scoped_to_designated_project_admin(self):
        chat = 5_000_000_711  # MongoDB returns this Telegram ID as bson.Int64.
        owner = self.control()
        recipient = Identity(principal="schedule-admin", projects=frozenset({"p"}), admin=True)
        access = Access(tokens={"x" * 64: owner.actor}, bot_id=907, telegram={str(chat): recipient})
        gateway = Gateway(self.db, owner.cfg, owner.policy, access, Bot("fixture", "http://127.0.0.1"))
        workspace = ProjectWorkers.key("p", owner.context("p").project)
        product = ProjectProduct(names=("short",), instructions="Write one short post.", files=("post.md", "sources.md"),
                                 browser="browser:alpha", editorial=EditorialTeam(writer="claude", fact_checker="codex", review_each_post=True))
        _ = self.db.project_briefs.insert_one({"_id": workspace, "products": [product.model_dump(mode="json")]})
        self.addCleanup(self.db.project_briefs.delete_one, {"_id": workspace})
        spec = DailySchedule(local_time="07:00", timezone="Australia/Sydney", product="short",
                             task=TeamRequest(objective="Find an English trend", data_class="public", deliverable_kind="files"))
        _ = schedule(owner, "p", "posts", spec)
        _ = schedule(owner, "p", "posts", caption="Public posts")
        schedule_key = {"principal_id": owner.actor.principal, "workspace": workspace, "name": "posts"}
        self.addCleanup(self.db.project_schedules.delete_one, schedule_key)
        _ = self.db.project_schedules.update_one(schedule_key, {"$set": {"final_chat": chat, "next_at": 1}})
        self.assertTrue(fire_due(self.db, owner.cfg, owner.policy, access))
        job = self.db.bot_jobs.find_one({"bot_id": 907, "workspace_key": workspace}) or {}
        ctx = owner.context("p", string_field(job, "watched_request"))
        with (patch("core.control.Control.refresh_browser_workers", side_effect=WorkerBlocked("probe failed")),
              patch.object(gateway.bot, "call", return_value={"message_id": 3}) as alert):
            for attempt in range(3):
                _ = self.db.team_requests.update_one({"_id": ctx.run_id}, {"$set": {"planning.next": 0}})
                self.assertTrue(plan_next(self.db, owner.cfg, owner.policy, access))
                _ = self.db.bot_jobs.update_one({"_id": job["_id"]}, {"$unset": {"next_check": ""}})
                gateway.refresh()
                if attempt < 2:
                    alert.assert_not_called()
            gateway.refresh()
            alert.assert_called_once()
            notice = document(cast(object, alert.call_args.args[1]))
            self.assertEqual(notice["chat_id"], chat)
            self.assertIn("未交付", string_field(notice, "text"))
            self.assertIn(ctx.run_id, string_field(notice, "text"))
            self.assertNotIn("login", string_field(notice, "text"))
            self.assertFalse((self.db.bot_jobs.find_one({"_id": job["_id"]}) or {}).get("done"))
        _ = self.db.bot_jobs.update_one({"_id": job["_id"]}, {"$unset": {"next_check": ""}})
        _ = self.db.workflow_runs.insert_one({"_id": ctx.run_id, "queue": {"state": "paused"},
            "kind":"team", "principal_id":owner.actor.principal, "project_id":"p", "request_id":ctx.request_id,
            "queue_spec":{}, "queue_binding":ctx.model_dump(mode="json"), "mode":"editorial", "team_roles":{}})
        target = gateway.control(chat)
        self.assertEqual(gateway.final_job_owner(job, target, chat).actor.principal, owner.actor.principal)
        _ = self.db.executions.insert_one({"_id":ctx.run_id+"/draft-1","run_id":ctx.run_id,
            "stage":"draft-1", "state":"waiting_research","research_gap":{
                "reason":"rounds","accepted":5,"minimum":10,"signals":3,"feed_minimum":5}})
        with patch.object(gateway.bot,"call",return_value={"message_id":7}) as notice_call:
            gateway.refresh()
            gap_text = string_field(document(cast(object, notice_call.call_args.args[1])),"text")
            for part in ("5/10","3/5","/resume "+ctx.run_id):
                self.assertIn(part,gap_text)
        response = gateway.command(target,chat,73,"p",{},"/resume",ctx.run_id,{},None)
        self.assertEqual(document(response)["status"],"queued")
        _ = self.db.workflow_runs.update_one({"_id":ctx.run_id}, {"$set":{"queue":{"state":"done","outcome":"completed"}}})
        _ = self.db.bot_jobs.update_one({"_id": job["_id"]}, {"$unset": {"next_check": ""}})
        with (patch.object(Collaboration, "result", return_value={"status": "completed", "post_reviews": [
            {"slot": "01", "verdict": "pass", "title": "Example"}]}), patch.object(gateway.bot, "call", return_value={"message_id": 4}) as send):
            gateway.refresh()
            gateway.refresh()
            self.assertEqual(send.call_count, 1)
            payload = cast(Document, send.call_args.args[1])
            self.assertEqual(payload["chat_id"], chat)
            self.assertNotIn("reply_parameters", payload)
            self.assertIn("1/1 篇通过", string_field(payload, "text"))
        _ = self.db.project_schedules.update_one(schedule_key, {"$unset": {"final_chat": ""}})
        with self.assertRaises(PermissionError):
            _ = gateway.final_job_owner(job, target, chat)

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
            self.assertEqual([c.args[0] for c in send.call_args_list], ["editMessageText", "sendMessage"])
            self.assertIs((self.db.bot_jobs.find_one({"_id": req}) or {}).get("done"), True)

    def test_project_question_is_local_and_defaults_to_text(self):
        self.assertFalse(raw_request("为什么刚才返回 JSON？"))
        self.assertFalse(raw_request("不要返回原始 JSON"))
        gateway = self.gateway(843)
        question = "请描述一下这个项目是干什么的，以及目前的详细设置是怎么样的"
        with patch.object(gateway.bot, "call", return_value={"message_id": 11}) as send:
            gateway.message(message(711, 1, "/use p"))
            self.assertEqual(cast(Document, send.call_args.args[1])["text"], "已切换到项目 p。")
            gateway.message(message(711, 2, "/purpose 本项目分析公共交通。"))
            gateway.message(message(711, 3, question))
            normal = string_field(cast(Document, send.call_args.args[1]), "text")
            for value in ("本项目分析公共交通", "Worker", "worker", "定时任务", "Drive"):
                self.assertIn(value, normal)
            self.assertFalse(normal.startswith("{"))
            gateway.message(message(711, 4, question + "，请返回原始 JSON"))
            raw = load_document(string_field(cast(Document, send.call_args.args[1]), "text"))
            self.assertEqual(raw["purpose"], "本项目分析公共交通。")
            self.assertEqual(raw["project"], "p")
            self.assertEqual(self.db.bot_jobs.count_documents({"bot_id": 843}), 0)
            self.assertIsNone(self.db.team_requests.find_one({"request_id": "tg-843-711-3"}))
            gateway.message(message(711, 5, "/deliver files 制作文件 report.csv"))
            intake = self.db.team_requests.find_one({"request_id": "tg-843-711-5"})
            assert intake is not None
            self.assertEqual(document(intake["input"])["deliverable_kind"], "files")

    def test_verified_text_result_and_continuation_in_chat(self):
        gateway = self.gateway(844)
        run = "local-" + "c" * 64
        report = {"status": "completed", "worker_results": [{"text": "研究结论。" * 920 + "最终答案", "hashes": {"trace": "private-proof"}}]}
        with patch("core.control.Control.task", return_value=report), patch.object(gateway.bot, "call", return_value={"message_id": 11}) as send:
            gateway.message(message(711, 1, "/result " + run))
            first = string_field(cast(Document, send.call_args.args[1]), "text")
            self.assertIn("/result " + run + " 2", first)
            self.assertNotIn("private-proof", first)
            gateway.message(message(711, 2, "/result " + run + " 2"))
            self.assertIn("最终答案", string_field(cast(Document, send.call_args.args[1]), "text"))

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
        notices = [str(cast(Document, c.args[1])["text"]) for c in send.call_args_list]
        self.assertEqual(len(notices), 3)
        self.assertEqual(notices[0], "任务状态 queued")
        self.assertEqual(notices[2], notices[0])
        run = gateway.control(711).context("p", req).run_id
        self.assertIn("已暂停", notices[1])
        self.assertIn(f"/resume {run}", notices[1])
        self.assertIn(f"/stop {run}", notices[1])
        self.assertEqual((self.db.bot_jobs.find_one({"_id": req}) or {})["notice_version"], 3)

    def test_poll_transport_failure_preserves_offset_and_notification_worker(self):
        gateway = self.gateway(8834)
        _ = self.db.bot_offsets.insert_one({"_id": "8834", "next": 51})
        response = httpx.Response(200, json={"ok": True, "result": []})
        with (
            patch(
                "httpx.Client.post",
                side_effect=[httpx.ReadTimeout("timeout"), response],
            ) as send,
            patch("tools.telegram_bot.time.sleep"),
        ):
            gateway.poll()
            gateway.poll()
            self.assertEqual(send.call_count, 2)
            self.assertEqual(
                document(cast(object, send.call_args.kwargs["json"]))["offset"], 51
            )

    def test_progress_retries_only_when_connection_was_not_established(self):
        gateway = self.gateway(8835)
        accepted = httpx.Response(200, json={"ok": True, "result": {"message_id": 71}})
        payload: Document = {"method": "sendMessage", "chat_id": 711, "text": "进度"}
        with (
            patch(
                "httpx.Client.post",
                side_effect=[
                    httpx.ConnectTimeout("connect"),
                    accepted,
                    httpx.ReadTimeout("unknown"),
                ],
            ) as send,
            patch("tools.telegram_bot.time.time", return_value=1000) as clock,
        ):
            self.assertEqual(gateway.deliver("studio/one", payload), "RETRY")
            clock.return_value = 1020
            self.assertEqual(gateway.deliver("studio/one", payload), "SENT")
            self.assertEqual(gateway.deliver("studio/two", payload), "UNKNOWN")
            clock.return_value = 1040
            self.assertEqual(gateway.deliver("studio/two", payload), "UNKNOWN")
            self.assertEqual(send.call_count, 3)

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
            gateway.refresh()
        self.assertIn(run, replies[0])
        self.assertIn("未通过核验", replies[0])
        self.assertIn("/help", replies[1])
        self.assertEqual((self.db.bot_offsets.find_one({"_id": "815"}) or {})["next"], 3)

    def test_withdrawal_after_command_read_suppresses_first_and_replayed_reply(self):
        member = Identity(principal="ordinary", projects=frozenset({"p"}))
        gateway = self.gateway(821, member)
        admin = self.control()
        update = message(711, 1, "/resource")

        _ = admin.assign("p", member.principal, True, gateway.access)

        def read_then_revoke(*_args: object) -> str:
            _ = admin.assign("p", member.principal, False, gateway.access)
            _ = admin.assign("p", member.principal, True, gateway.access)
            return "private project response"

        with patch.object(gateway, "command", side_effect=read_then_revoke) as read, patch.object(gateway.bot, "call") as send:
            gateway.message(update)
            gateway.message(update)
            gateway.refresh()
            read.assert_called_once()
            send.assert_not_called()
        self.assertEqual((self.db.bot_commands.find_one({"_id": "821/711/1"}) or {})["status"], "WITHDRAWN")

    def test_slow_sends_hold_only_the_recipients_project_membership(self):
        admin = self.control()
        member = Identity(principal="ordinary", projects=frozenset({"p"}))
        other = "second-project"
        _ = admin.create(other)
        for background in (False, True):
            with self.subTest(background=background):
                gateway = self.gateway(822 + int(background), member)
                _ = admin.assign("p", member.principal, True, gateway.access)
                _ = admin.assign(other, member.principal, True, gateway.access)
                started, release = Event(), Event()

                def send(_method: str, _fields: Document, entered: Event = started, resume: Event = release) -> Document:
                    entered.set()
                    self.assertTrue(resume.wait(5))
                    return {"message_id": 17}

                with (
                    patch.object(gateway.bot, "call", side_effect=send),
                    patch.object(Collaboration, "result", return_value={"status": "completed"}),
                    ThreadPoolExecutor(max_workers=2) as pool,
                ):
                    if background:
                        _ = self.job(gateway)
                        work = pool.submit(gateway.refresh)
                    else:
                        with patch.object(gateway, "replay"):
                            gateway.message(message(711, 2, "/resource"))
                        work = pool.submit(gateway.refresh)
                    try:
                        self.assertTrue(started.wait(5))
                        with self.assertRaises(ResourceBusy):
                            _ = admin.assign("p", member.principal, False, gateway.access, wait=False)
                        other_change = pool.submit(admin.assign, other, member.principal, False, gateway.access, wait=False)
                        self.assertIs(other_change.result(timeout=2)["assigned"], False)
                    finally:
                        release.set()
                    work.result(timeout=5)
                _ = admin.assign("p", member.principal, False, gateway.access, wait=False)

    def test_background_reply_rechecks_chat_identity_after_read(self):
        gateway = self.gateway(824)
        req = self.job(gateway)

        def remap() -> Document:
            gateway.access.telegram["711"] = Identity(principal="replacement", projects=frozenset({"p"}))
            return {"status": "completed"}

        with patch.object(Collaboration, "result", side_effect=remap), patch.object(gateway.bot, "call") as send:
            gateway.refresh()
            send.assert_not_called()
        self.assertEqual((self.db.bot_jobs.find_one({"_id": req}) or {})["delivery_status"], "MEMBERSHIP_REVOKED")

    def test_project_list_is_refreshed_before_delivery_and_protects_only_its_recipient(self):
        admin = self.control()
        member = Identity(principal="list-member")
        other = Identity(principal="list-other")
        gateway = self.gateway(827, member)
        gateway.access.telegram["713"] = other
        _ = admin.assign("p", member.principal, True, gateway.access)
        _ = admin.assign("p", other.principal, True, gateway.access)
        with patch.object(gateway, "replay"):
            gateway.message(message(711, 1, "/projects"))
        _ = admin.assign("p", member.principal, False, gateway.access)

        def send(_method: str, fields: Document) -> Document:
            self.assertIn("暂无已分配项目", string_field(fields, "text"))
            with self.assertRaises(ResourceBusy):
                _ = admin.assign("p", member.principal, True, gateway.access, wait=False)
            _ = admin.assign("p", other.principal, False, gateway.access, wait=False)
            return {"message_id": 12}

        with patch.object(gateway.bot, "call", side_effect=send) as transport:
            gateway.refresh()
            transport.assert_called_once()

    def test_large_manual_result_retries_from_verified_reference_after_restart(self):
        gateway = self.gateway(825)
        source = "825/711/7"
        run = "local-" + "a" * 64
        report = {"review": "证" * (6 * 1024 * 1024), "status": "review_received"}
        update = message(711, 7, "/json /result " + run)
        with patch("core.control.Control.task", return_value=report) as read, patch.object(gateway.bot, "call", side_effect=BotRateLimited(15)):
            gateway.message(update)
            gateway.message(update)
            read.assert_called_once()
        row = self.db.bot_commands.find_one({"_id": source}) or {}
        self.assertLess(len(BSON.encode(row)), 4096)
        self.assertEqual(document(row["result_ref"])["run"], run)
        self.assertEqual(document(document(row["reply"])["document"]), {"filename": "details.json"})
        _ = self.db.bot_commands.update_one({"_id": source}, {"$set": {"send_after": 0}})
        _ = self.db.bot_deliveries.update_one({"_id": gateway.delivery_id(source)}, {"$set": {"retry_at": 0}})
        restarted = self.gateway(825)
        with patch("core.control.Control.task", return_value=report) as reread, patch.object(restarted.bot, "call", return_value={"message_id": 14}) as send:
            restarted.refresh()
            restarted.refresh()
            restarted.message(update)
            reread.assert_called_once_with("p", run, "result", telegram_chat=711)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0], "sendDocument")
            data = document(cast(Document, send.call_args.args[1])["document"])
            self.assertEqual(load_document(string_field(data, "content")), report)
            self.assertEqual(digest(report), document(row["result_ref"])["evidence_sha256"])

    def test_project_assignment_executes_and_confirms_the_same_target_across_whitespace(self):
        member = Identity(principal="assignment-member")
        gateway = self.gateway(829, member)
        selected = "other-selected-project"
        _ = self.control().create(selected)
        _ = self.db.bot_preferences.update_one({"_id": "829/712"}, {"$set": {"project": selected}}, upsert=True)
        with patch.object(gateway.bot, "call", return_value={"message_id": 31}) as send:
            for index, separator in enumerate((" ", "\n", "　", "\t")):
                for offset, cmd in enumerate(("/assign", "/unassign")):
                    with self.subTest(separator=separator, cmd=cmd):
                        number = 1 + index * 2 + offset
                        gateway.message(message(712, number, cmd + " p" + separator + "711"))
                        assigned = cmd == "/assign"
                        grant = self.db.project_assignments.find_one({"name": "p", "principal": member.principal}) or {}
                        self.assertIs(grant["assigned"], assigned)
                        self.assertEqual(send.call_count, number)
                        payload = cast(Document, send.call_args.args[1])
                        self.assertIn("分配给" if assigned else "已收回", string_field(payload, "text"))
                        self.assertEqual(document(payload["reply_parameters"])["message_id"], number)
                        row = self.db.bot_commands.find_one({"_id": f"829/712/{number}"}) or {}
                        self.assertEqual((row["project"], row["reply_project"]), (selected, "p"))
            gateway.message(message(712, 9, "/assign unknown 711 extra"))
            self.assertIn("用法", string_field(cast(Document, send.call_args.args[1]), "text"))

    def test_pending_legacy_membership_replies_never_repeat_the_change(self):
        member = Identity(principal="legacy-member")
        gateway = self.gateway(831, member)
        with patch.object(gateway, "replay"):
            gateway.message(message(712, 1, "/assign p\n711"))
            gateway.message(message(712, 2, "/unassign p　711"))
        _ = self.db.bot_commands.update_one({"_id": "831/712/1"}, {"$set": {"reply_project": "p\n711"},
                                                                  "$unset": {"workspace_key": ""}})
        _ = self.db.bot_commands.update_one({"_id": "831/712/2"}, {"$unset": {"reply_project": "", "workspace_key": ""}})
        with patch("core.control.Control.assign", side_effect=AssertionError("executed twice")), patch.object(gateway.bot, "call", return_value={"message_id": 19}) as send:
            gateway.refresh()
            gateway.refresh()
        replies = {document(cast(Document, c.args[1])["reply_parameters"])["message_id"]: string_field(cast(Document, c.args[1]), "text")
                   for c in send.call_args_list}
        self.assertEqual(send.call_count, 2)
        self.assertIn("分配给", replies[1])
        self.assertIn("/members <项目>", replies[2])
        self.assertIs((self.db.project_assignments.find_one({"principal": member.principal, "name": "p"}) or {})["assigned"], False)

    def test_short_result_retries_the_prepared_text_receipt(self):
        gateway = self.gateway(832)
        source = "832/711/1"
        report = {"status": "completed", "google_drive": {"state": "pending"}}
        with patch("core.control.Control.task", return_value=report), patch.object(gateway.bot, "call", side_effect=BotRateLimited(15)):
            gateway.message(message(711, 1, "/json /result local-short"))
        row = self.db.bot_commands.find_one({"_id": source}) or {}
        self.assertNotIn("result_ref", row)
        _ = self.db.bot_commands.update_one({"_id": source}, {"$set": {"send_after": 0}})
        _ = self.db.bot_deliveries.update_one({"_id": gateway.delivery_id(source)}, {"$set": {"retry_at": 0}})
        with patch("core.control.Control.task", side_effect=AssertionError("read again")), patch.object(gateway.bot, "call", return_value={"message_id": 22}) as send:
            gateway.refresh()
            gateway.refresh()
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], "sendMessage")
        self.assertEqual(load_document(string_field(cast(Document, send.call_args.args[1]), "text")), report)

    def test_changed_result_is_withheld_and_legacy_inline_receipt_still_delivers_once(self):
        gateway = self.gateway(826)
        run = "local-" + "a" * 64
        with patch("core.control.Control.task", return_value={"report": "a" * 5000}), patch.object(gateway, "replay"):
            gateway.message(message(711, 2, "/result " + run))
        old: Document = {"_id": "826/711/3", "bot_id": 826, "chat": 711, "number": 3, "project": "p", "command": "/result",
                         "target": "", "status": "PREPARED", "send_after": 0,
                         "reply": {"chat_id": 711, "method": "sendDocument", "reply_parameters": {"message_id": 3},
                                   "document": {"filename": "details.json", "content": "legacy"}}}
        _ = self.db.bot_commands.insert_one(old)
        with patch("core.control.Control.task", return_value={"report": "b" * 5000}), patch.object(gateway.bot, "call", return_value={"message_id": 17}) as send:
            gateway.refresh()
            gateway.refresh()
        calls = {document(cast(Document, c.args[1])["reply_parameters"])["message_id"]: c for c in send.call_args_list}
        self.assertEqual(send.call_count, 2)
        self.assertIn("重新发送 /result", string_field(cast(Document, calls[2].args[1]), "text"))
        self.assertEqual(document(cast(Document, calls[3].args[1])["document"])["content"], "legacy")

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


class TelegramResultWorkflowTests(CollaborationFixture):
    def test_retry_uses_verified_worker_material_and_the_latest_drive_receipt(self):
        policy = self.policy()
        actor = Identity(principal=self.cfg.principal_id, projects=frozenset({"p"}))
        gateway = Gateway(self.db, self.cfg, policy, Access(tokens={}, telegram={str(chat): actor for chat in (711, 712, 713)}, bot_id=830),
                          Bot("fixture", "http://127.0.0.1"))
        with patch.dict(os.environ, {"AIOS_STATE_DIR": str(self.root / "state")}):
            team = self.setup_team(policy, "telegram-drive-result")
            _ = team.submit(TeamRequest(objective="Explain the supplied report", mode="single", single_role="researcher"), {})
            self.assertEqual(self.dispatch(team), "completed")
            _ = self.db.workflow_runs.update_one(team.scope, {"$set": {"report.summary": "研究记录" * 1000,
                                                                       "drive_delivery": {"state": "pending"}}})
            command = "/json /result " + team.ctx.run_id
            with patch.object(gateway.bot, "call", side_effect=BotRateLimited(60)) as limited:
                for chat in (711, 712, 713):
                    gateway.message(message(chat, 1, command))
                self.assertEqual(limited.call_count, 3)
                first = document(cast(Document, limited.call_args.args[1])["document"])
                previous = string_field(first, "content")
            # Simulate an already queued receipt created before the evidence-only digest.
            legacy = {"run": team.ctx.run_id, "sha256": hashlib.sha256(previous.encode()).hexdigest()}
            _ = self.db.bot_commands.update_one({"_id": "830/712/1"}, {"$set": {"result_ref": legacy}})
            latest: Document = {"state": "uploaded", "files": [{"name": "report.md", "id": "drive-file"}]}
            _ = self.db.workflow_runs.update_one(team.scope, {"$set": {"drive_delivery": latest}})

            def due(chat: int) -> None:
                source = f"830/{chat}/1"
                _ = self.db.bot_commands.update_one({"_id": source}, {"$set": {"send_after": 0}})
                _ = self.db.bot_deliveries.update_one({"_id": gateway.delivery_id(source)}, {"$set": {"retry_at": 0}})

            due(711)
            due(712)
            with patch.object(gateway.bot, "call", return_value={"message_id": 42}) as send:
                gateway.refresh()
                gateway.refresh()
                self.assertEqual(send.call_count, 2)
                before = load_document(previous)
                self.assertEqual(before.pop("google_drive"), {"state": "pending"})
                for attempt in send.call_args_list:
                    self.assertEqual(attempt.args[0], "sendDocument")
                    attachment = document(cast(Document, attempt.args[1])["document"])
                    report = load_document(string_field(attachment, "content"))
                    self.assertEqual(report.pop("google_drive"), latest)
                    self.assertEqual(report, before)
                _ = self.db.workflow_runs.update_one(team.scope, {"$set": {"report.summary": "changed material"}})
                due(713)
                gateway.refresh()
                self.assertEqual(send.call_count, 3)
                self.assertEqual(send.call_args.args[0], "sendMessage")
                self.assertIn("原成果内容已变更", string_field(cast(Document, send.call_args.args[1]), "text"))
