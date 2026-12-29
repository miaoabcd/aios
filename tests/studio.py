"""Authenticated production desk API, project membership and bot outbox."""

import hashlib
import os
from typing import cast
from unittest.mock import patch

from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

from api.main import application
from core.control import Access, Control, Identity
from core.documents import Document, document, load_document, string_field
from core.emergency import epoch, mark_stopped
from core.studio import MAX_UPLOAD, Desk, StudioError
from tests.control_runtime import ManagementFixture
from tests.dashboard_runtime import serve
from tests.gui import chrome_executable
from tools.telegram_bot import Bot, BotRateLimited, Gateway


class DeskTests(ManagementFixture):
    def desk(self) -> Desk:
        ctl = self.control()
        desk = Desk(ctl, "p")
        _ = self.db.studio_profiles.insert_one({"_id": desk.key})
        return Desk(ctl, "p")

    def test_library_requires_enrollment_and_a_visible_material(self) -> None:
        desk = self.desk()
        with self.assertRaises(StudioError):
            _ = desk.submit("library", "disabled")
        _ = self.db.studio_profiles.update_one({"_id": desk.key}, {"$set": {"library": True}})
        ctl = desk.ctl
        actor = Identity(principal="member", projects=frozenset({"p"}))
        scoped = Desk(Control(self.db, ctl.cfg, ctl.policy, actor), "p")
        self.assertTrue(scoped.board()["library"])
        self.assertIn("/studio library", scoped.help())
        row = scoped.submit("library use example", "asset")
        key = string_field(row, "_id")
        with self.assertRaises(StudioError):
            _ = scoped.submit("analyze " + key, "queued")
        _ = self.db.studio_jobs.update_one({"_id": key}, {"$set": {"state": "done", "kind": "video", "sha": "a"*64}})
        self.assertEqual(scoped.submit("library use example", "asset")["_id"], key)
        self.assertEqual(scoped.submit("analyze " + key, "analysis")["asset_id"], key)
        self.assertEqual(scoped.materials("reference", key + " dance"), {key: "video"})
        other = Identity(principal="other", projects=frozenset({"p"}))
        with self.assertRaises(StudioError):
            _ = Desk(Control(self.db, ctl.cfg, ctl.policy, other), "p").submit("analyze " + key, "private")
        with self.assertRaises(StudioError):
            _ = scoped.submit("library", "payload", payload=b"bad")
        with self.assertRaises(StudioError):
            _ = scoped.submit("first " + key + " dance", "video")

    def test_producer_generated_references_are_bound_at_confirmation(self):
        desk = self.desk()
        _ = self.db.drive_projects.insert_one(
            {"_id": desk.key, "folder": "fixed", "connection": "test"}
        )
        row = desk.submit("plan original motion", "plan")
        command = f"render {row['_id']} CONFIRM"
        for seal in ("invalid", "a" * 64):
            _ = self.db.studio_jobs.update_one(
                {"_id": row["_id"]},
                {"$set": {"state": "done", "plan_hash": "hash", "inputs_hash": seal}},
            )
            if seal == "invalid":
                with self.assertRaises(StudioError):
                    _ = desk.submit(command, "bad")
            else:
                self.assertEqual(desk.submit(command, "confirmed")["inputs_hash"], seal)

    def test_admission(self):
        desk = self.desk()
        a = desk.submit("plan bird dance", "1")
        self.assertEqual(a["_id"], desk.submit("plan bird dance", "1")["_id"])
        with self.assertRaises(StudioError):
            _ = desk.submit("plan changed", "1")
        with self.assertRaises(StudioError):
            _ = desk.submit("render " + str(a["_id"]) + " CONFIRM", "2")
        _ = self.db.drive_projects.insert_one(
            {"_id": desk.key, "folder": "fixed", "connection": "test"}
        )
        _ = self.db.studio_jobs.update_one(
            {"_id": a["_id"]}, {"$set": {"state": "done", "plan_hash": "hash"}}
        )
        with self.assertRaises(StudioError):
            _ = desk.submit("render " + str(a["_id"]), "3")
        command = "render " + str(a["_id"]) + " CONFIRM"
        r = desk.submit(command, "4")
        self.assertEqual(r["_id"], desk.submit(command, "5")["_id"])
        self.assertEqual(self.db.studio_jobs.count_documents(desk.scope), 2)
        self.assertTrue(desk.submit("stop " + str(r["_id"]), "6")["stop"])
        mark_stopped()
        with self.assertRaises(ValueError):
            _ = desk.submit("plan bird", "7")

    def test_scoped_and_private(self):
        desk = self.desk()
        ctl = desk.ctl
        self.assertTrue(desk.enabled)
        _ = desk.submit("plan private", "1")
        actor = Identity(principal="member", projects=frozenset({"p"}))
        member = Desk(Control(self.db, ctl.cfg, ctl.policy, actor), "p")
        self.assertFalse(member.can_render)
        self.assertEqual(member.board()["items"], [])
        with self.assertRaises(PermissionError):
            _ = member.submit("render aaaaaaaaaaaaaaaa CONFIRM", "1")
        with self.assertRaises(StudioError):
            _ = member.submit("remix ../../etc 2", "2")
        _ = self.db.studio_profiles.delete_many({})
        self.assertFalse(Desk(ctl, "p").enabled)
        with self.assertRaises(StudioError):
            _ = Desk(ctl, "p").submit("plan bird", "2")

    def test_materials(self):
        desk = self.desk()
        image = str(desk.submit("asset", "photo", payload=b"photo")["_id"])
        video = str(desk.submit("asset", "clip", payload=b"clip")["_id"])
        with self.assertRaises(StudioError):
            _ = desk.submit(f"first {image} jump", "early")
        for key, kind in [(image, "image"), (video, "video")]:
            _ = self.db.studio_jobs.update_one(
                {"_id": key}, {"$set": {"state": "done", "kind": kind}}
            )
        _ = desk.submit(f"first {image} jump", "first")
        _ = desk.submit(f"reference {image},{video} jump", "reference")
        for bad in (
            f"first {video} hop",
            f"first {image},{video} hop",
            f"reference {image},{image} hop",
            f"reference {image}",
        ):
            with self.assertRaises(StudioError):
                _ = desk.submit(bad, "bad")
        member = Identity(principal="member", projects=frozenset({"p"}))
        scoped = Desk(Control(self.db, desk.ctl.cfg, desk.ctl.policy, member), "p")
        with self.assertRaises(StudioError):
            _ = scoped.submit(f"first {image} jump", "leak")

    def test_api(self):
        desk = self.desk()
        ctl = desk.ctl
        token = "studio-test-token-" + "x" * 32
        access = Access(tokens={hashlib.sha256(token.encode()).hexdigest(): ctl.actor})
        with TestClient(application(self.db, ctl.cfg, ctl.policy, access)) as web:
            url = "/projects/p/studio"
            self.assertEqual(web.get(url).status_code, 401)
            web.headers["Authorization"] = "Bearer " + token
            self.assertEqual(web.get(url).status_code, 200)
            r = web.post(url + "/example?upload=true", content=b"fixture")
            self.assertEqual(r.status_code, 200, r.text)
            key = str(load_document(r.content)["id"])
            photo = web.post(
                url + "/photo?upload=true&upload_kind=asset", content=b"jpeg"
            )
            self.assertEqual(load_document(photo.content)["action"], "asset")
            self.assertEqual((desk.inbox / key).read_bytes(), b"fixture")
            self.assertEqual(
                web.post(url + "/example2", content="plan hello").status_code, 200
            )
            self.assertEqual(
                web.post(url + "/example3", content="shell date").status_code, 409
            )
            with self.assertRaises(StudioError):
                _ = desk.submit("analyze", "3", payload=b"x" * (MAX_UPLOAD + 1))

    def test_private_telegram_video(self):
        desk = self.desk()
        ctl = desk.ctl
        bot = Bot("fixture", "http://127.0.0.1")
        # Exercise BSON int64 when Telegram IDs exceed the signed 32-bit range.
        user = 5_000_000_017
        auth = Access(tokens={}, telegram={str(user): ctl.actor}, bot_id=10)
        gateway = Gateway(self.db, ctl.cfg, ctl.policy, auth, bot)
        msg: Document = {
            "chat": {"id": user, "type": "private"},
            "from": {"id": user, "is_bot": False},
            "message_id": 1,
            "video": {"file_id": "vid"},
            "caption": "/studio analyze",
        }
        with (
            patch.object(bot, "file_bytes", return_value=b"abc"),
            patch.object(bot, "call", return_value={"message_id": 99}) as send,
        ):
            gateway.message({"message": {**msg, "chat": {"id": user, "type": "group"}}})
            self.assertEqual(send.call_count, 0)
            gateway.message({"message": msg})
            gateway.message({"message": msg})
            self.assertEqual(self.db.studio_jobs.count_documents(desk.scope), 1)
            _ = self.db.studio_jobs.update_one(
                desk.scope,
                {"$set": {"notify": True, "state": "done", "text": "result" * 800}},
            )
            gateway.send_studio_results()
            gateway.send_studio_results()
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args.args[0], "sendDocument")
            self.assertEqual(send.call_args.args[1]["chat_id"], user)

            _ = msg.pop("video")
            msg.update(
                message_id=2,
                photo=[{"file_id": "small"}, {"file_id": "big"}],
                caption="/studio asset",
            )
            with patch.object(bot, "file_bytes", return_value=b"jpg") as fetch:
                gateway.message({"message": msg})
                fetch.assert_called_once_with({"file_id": "big"}, MAX_UPLOAD)

    def test_browser(self):
        desk = self.desk()
        ctl = desk.ctl
        member = Identity(principal="member", projects=frozenset({"p"}))
        token = "test-studio-member-" + "m" * 32
        auth = Access(tokens={hashlib.sha256(token.encode()).hexdigest(): member})
        _ = self.db.studio_profiles.update_one(
            {"_id": desk.key}, {"$set": {"member_render": True, "library": True}}
        )
        _ = self.db.drive_projects.insert_one(
            {"_id": desk.key, "folder": "fixed", "connection": "test"}
        )
        with (
            serve(application(self.db, ctl.cfg, ctl.policy, auth)) as url,
            sync_playwright() as pw,
        ):
            browser = pw.chromium.launch(executable_path=str(chrome_executable()))
            try:
                page = browser.new_page()
                page.set_default_timeout(12000)
                _ = page.goto(url)
                page.get_by_label("访问令牌").fill(token)
                page.get_by_role("button", name="登录", exact=True).click()
                page.get_by_role("button", name="制作台", exact=True).click()
                page.get_by_label("创意简报").fill("bird dance")
                page.get_by_role("button", name="生成分镜和提示词").click()
                expect(page.get_by_text("原创分镜", exact=True)).to_be_visible()
                _ = self.db.studio_jobs.update_one(
                    desk.scope, {"$set": {"state": "done", "kind": "preparation", "plan_hash": "image"}}
                )
                # Studio polls every five seconds. Allow a complete poll and response.
                expect(page.get_by_role("button", name="确认定妆（计费）")).to_be_visible(timeout=12000)
                expect(page.get_by_role("button", name="确认开拍（计费）")).to_have_count(0)
                _ = self.db.studio_jobs.update_one(
                    desk.scope, {"$set": {"state": "done", "plan_hash": "verified"}, "$unset": {"kind": ""}}
                )
                page.get_by_role("button", name="确认开拍（计费）").click()
                expect(page.get_by_text("将按分镜所列方式计费。", exact=False)).to_be_visible()
                self.assertEqual(self.db.studio_jobs.count_documents(desk.scope), 1)
                page.get_by_role("button", name="确认开拍", exact=True).click()
                page.get_by_role("button", name="停止制作").click()
                expect(page.get_by_text("正在停止", exact=True)).to_be_visible()
                _ = self.db.studio_jobs.update_one(
                    {**desk.scope, "action": "render"},
                    {"$set": {"state": "done", "kind": "look_review", "look_from": "1" * 16}},
                )
                expect(page.get_by_role("button", name="采用并预演")).to_be_visible(timeout=12000)
                page.get_by_role("button", name="修改造型").click()
                expect(page.get_by_label("造型修改意见")).to_be_visible()
                page.get_by_role("button", name="取消修改").click()
                _ = self.db.studio_jobs.update_one(
                    {**desk.scope, "kind": "look_review"},
                    {"$set": {"look_options": {"3": "a" * 16, "1": "b" * 16}}},
                )
                expect(page.get_by_role("button", name="采用 3 号并预演")).to_be_visible(timeout=12000)
                expect(page.get_by_role("button", name="采用 1 号并预演")).to_be_visible()
                expect(page.get_by_role("button", name="采用 2 号并预演")).to_have_count(0)
                page.get_by_label("素材库查询").fill("clips cat")
                page.get_by_role("button", name="浏览素材库").click()
                expect(page.get_by_text("素材库", exact=True)).to_be_visible()
                hit = self.db.studio_jobs.update_one(
                    {**desk.scope, "action": "library", "args": "clips cat"},
                    {"$set": {"state": "done", "choices": [{"id": "1234567890abcdef", "title": "Cat"}]}},
                )
                self.assertEqual(hit.matched_count, 1)
                with page.expect_response(lambda r: r.request.method == "POST" and "/studio/" in r.url):
                    page.get_by_role("button", name="选用 Cat").click()
                self.assertEqual(self.db.studio_jobs.count_documents(
                    {**desk.scope, "action": "library", "args": "use 1234567890abcdef"}
                ), 1)
            finally:
                browser.close()

    def test_progress_wait_start_final(self) -> None:
        desk = self.desk()
        user = 5_000_000_021
        ctl = desk.ctl
        bot = Bot("fixture", "http://127.0.0.1")
        auth = Access(tokens={}, telegram={str(user): ctl.actor}, bot_id=72)

        def gateway() -> Gateway:
            return Gateway(self.db, ctl.cfg, ctl.policy, auth, bot)

        job = "abc1234567890123"
        created = 10000.0
        jobs = self.db.studio_jobs
        query = {"_id": job}
        _ = jobs.insert_one(
            {
                **query,
                **desk.scope,
                "principal_id": ctl.actor.principal,
                "action": "render",
                "created": created,
                "state": "queued",
                "epoch": epoch(),
                "chat": user,
                "bot": 72,
            }
        )
        folder = desk.inbox.parent / "production" / job / job
        folder.mkdir(parents=True)
        state = folder / "state.json"
        billing = folder / "billing.json"
        client = gateway()
        with patch.object(bot, "call", return_value={"message_id": 19}) as send:
            client.send_studio_progress(created + 1799)
            send.assert_not_called()
            client.send_studio_progress(created + 1800)
            self.assertEqual(send.call_count, 1)
            self.assertIn(
                "30 分钟",
                string_field(document(cast(object, send.call_args.args[1])), "text"),
            )
            _ = jobs.update_one(query, {"$set": {"state": "waiting_gpu"}})
            _ = state.write_text('{"state":"waiting_gpu","attempts":4}')
            client = gateway()
            client.send_studio_progress(created + 3599)
            self.assertEqual(send.call_count, 1)
            client.send_studio_progress(created + 3600)
            self.assertEqual(send.call_count, 2)
            self.assertIn(
                "4 次",
                string_field(document(cast(object, send.call_args.args[1])), "text"),
            )
            _ = state.write_text('{"state":"rendering","gpu":"A100"}')
            os.utime(state, (created + 5300, created + 5300))
            client.send_studio_progress(created + 5400)
            self.assertEqual(send.call_count, 2)
            _ = jobs.update_one(query, {"$set": {"state": "rendering"}})
            for invalid in ("{", '{"rate":0}', '{"rate":NaN}', '{"rate":13.1,"hardware_pending":true}'):
                _ = billing.write_text(invalid)
                client.send_studio_progress(created + 5401)
            self.assertEqual(send.call_count, 2)
            _ = billing.write_text('{"rate":12.75,"seconds":740}')
            client.send_studio_progress(created + 5402)
            client = gateway()
            client.send_studio_progress(created + 7200)
            self.assertEqual(send.call_count, 3)
            msg = document(cast(object, send.call_args.args[1]))
            self.assertEqual(msg["chat_id"], user)
            for phrase in ("开始制作", "A100", "12.75 CU/小时", "88 分钟 20 秒", job):
                self.assertIn(phrase, string_field(msg, "text"))
            _ = jobs.update_one(query, {"$set": {"usage_alert": True, "detail": "预计用量已达 80%，继续制作。"}})
            client.send_studio_progress(created + 7210)
            gateway().send_studio_progress(created + 7220)
            self.assertEqual(send.call_count, 4)
            self.assertIn("80%", string_field(document(cast(object, send.call_args.args[1])), "text"))
            _ = jobs.update_one(
                query, {"$set": {"state": "done", "notify": True, "text": "delivered"}}
            )
            client.send_studio_results()
            client.send_studio_progress(created + 9000)
            client.send_studio_results()
            self.assertEqual(send.call_count, 5)
            self.assertIn(
                "delivered",
                string_field(document(cast(object, send.call_args.args[1])), "text"),
            )

    def test_active_render_and_group_milestones_survive_restarts(self) -> None:
        desk = self.desk()
        ctl = desk.ctl
        bot = Bot("fixture", "http://127.0.0.1")
        auth = Access(tokens={}, telegram={"711": ctl.actor}, bot_id=741)
        jobs = self.db.studio_jobs
        job = "ab12345678901234"
        group = "bc12345678901234"
        seq = "cd12345678901234"
        scope: Document = {
            **desk.scope,
            "principal_id": ctl.actor.principal,
            "bot": 741,
            "chat": 711,
            "epoch": epoch(),
            "created": 1000.0,
        }
        _ = jobs.insert_one(
            {
                **scope,
                "_id": job,
                "action": "render",
                "state": "rendering",
                "detail": "生成中 5/19 · 约 2.18 CU",
            }
        )
        _ = jobs.insert_one(
            {
                **scope,
                "_id": seq,
                "action": "library",
                "state": "done",
                "shot_briefs": ["a", "b", "c", "d"],
                "group_id": group,
            }
        )
        _ = jobs.insert_one(
            {
                **scope,
                "_id": group,
                "action": "library",
                "state": "running",
                "sequence_id": seq,
                "clips": [],
                "active": job,
            }
        )
        folder = desk.inbox.parent / "production" / job / job
        folder.mkdir(parents=True)
        _ = (folder / "state.json").write_text('{"state":"rendering","gpu":"A100"}')
        _ = (folder / "billing.json").write_text('{"rate":13.1}')
        gateway = Gateway(self.db, ctl.cfg, ctl.policy, auth, bot)
        with patch.object(bot, "call", return_value={"message_id": 21}) as send:
            gateway.send_studio_progress(1100)
            gateway.send_studio_progress(1699)
            self.assertEqual(send.call_count, 1)
            gateway.send_studio_progress(1700)
            self.assertIn("5/19", str(send.call_args))
            gateway = Gateway(self.db, ctl.cfg, ctl.policy, auth, bot)
            gateway.send_studio_progress(1701)
            self.assertEqual(send.call_count, 2)
            _ = jobs.update_one({"_id": job}, {"$set": {"state": "reviewing"}})
            gateway.send_studio_progress(1800)
            self.assertIn("质检", str(send.call_args))
            _ = jobs.update_one({"_id": job}, {"$set": {"repair_plan": "a" * 16}})
            gateway.send_studio_progress(1810)
            self.assertIn("退修", str(send.call_args))
            gateway.send_studio_progress(1811)
            self.assertEqual(send.call_count, 4)
            _ = jobs.update_one(
                {"_id": job},
                {
                    "$set": {
                        "state": "done",
                        "intermediate": group,
                        "shot_verdict": "revise",
                    }
                },
            )
            _ = jobs.update_one(
                {"_id": group}, {"$set": {"clips": [job], "active": "b" * 16}}
            )
            gateway.send_studio_progress(1900)
            gateway.send_studio_progress(1901)
            self.assertEqual(send.call_count, 5)
            self.assertIn("1/4", str(send.call_args))
            self.assertIn("仍建议修改", str(send.call_args))
            failed = "b" * 16
            _ = jobs.insert_one(
                {**scope, "_id": failed, "action": "render", "state": "failed"}
            )
            failed_folder = desk.inbox.parent / "production" / failed / failed
            failed_folder.mkdir(parents=True)
            _ = (failed_folder / "progress.json").write_text(
                '{"stage":"generating","step":0}'
            )
            _ = jobs.update_one(
                {"_id": group},
                {
                    "$set": {
                        "state": "inspect",
                        "notify": True,
                        "detail": "整组已停止",
                    }
                },
            )
            gateway.send_studio_results()
            self.assertIn("1/4", str(send.call_args))
            self.assertIn("未自动重拍", str(send.call_args))
            self.assertIn("第 2 镜", str(send.call_args))
            self.assertIn("生成阶段", str(send.call_args))
            gateway.send_studio_progress(2700)
            self.assertEqual(send.call_count, 6)

    def test_download_recovery_notification_once(self) -> None:
        desk = self.desk()
        job = "12345678abcde111"
        row: Document = {
            "_id": job, **desk.scope, "principal_id": desk.ctl.actor.principal,
            "action": "render", "state": "requesting", "created": 1000.0,
            "start_notice": True, "epoch": epoch(), "chat": 711, "bot": 740,
        }
        _ = self.db.studio_jobs.insert_one(row)
        bot = Bot("fixture", "http://127.0.0.1")
        auth = Access(tokens={}, telegram={"711": desk.ctl.actor}, bot_id=740)
        folder = desk.inbox.parent / "production" / job / job
        folder.mkdir(parents=True)
        _ = (folder / "state.json").write_text('{"state":"requesting","download_replacements":1}')
        with patch.object(bot, "call", return_value={"message_id": 19}) as sent:
            for now in (1010, 1011):
                Gateway(self.db, desk.ctl.cfg, desk.ctl.policy, auth, bot).send_studio_progress(now)
            sent.assert_called_once()
            self.assertIn("模型下载", str(sent.call_args))
            self.assertIn("计费", str(sent.call_args))
            _ = self.db.studio_jobs.update_one({"_id":job},{"$set":{"state":"rendering"}})
            _ = (folder / "state.json").write_text('{"state":"rendering","download_replacements":1,"gpu":"G4"}')
            _ = (folder / "billing.json").write_text('{"rate":12}')
            Gateway(self.db, desk.ctl.cfg, desk.ctl.policy, auth, bot).send_studio_progress(1020)
            self.assertEqual(sent.call_count, 2)
            self.assertIn("12 CU/小时", str(sent.call_args))

    def test_progress_guards_and_backoff(self) -> None:
        desk = self.desk()
        user = 5_000_000_024
        ctl = desk.ctl
        bot = Bot("fixture", "http://127.0.0.1")
        auth = Access(tokens={}, telegram={str(user): ctl.actor}, bot_id=73)
        client = Gateway(self.db, ctl.cfg, ctl.policy, auth, bot)
        jobs = self.db.studio_jobs
        query = {"_id": "1234567890abcdef"}
        row: Document = {
            **query,
            **desk.scope,
            "principal_id": ctl.actor.principal,
            "action": "render",
            "created": 1000.0,
            "state": "queued",
            "epoch": epoch(),
            "chat": user,
            "bot": 73,
        }
        folder = desk.inbox.parent / "production" / query["_id"] / query["_id"]
        folder.mkdir(parents=True)
        _ = (folder / "state.json").write_text(
            '{"state":"waiting_gpu","attempts":6,"ineligible_count":3,"last_ineligible":"A100"}'
        )
        with patch.object(
            bot, "call", side_effect=[BotRateLimited(10), {"message_id": 1}]
        ) as send:
            for change in (
                {"stop": True},
                {"withdrawn": True},
                {"epoch": -1},
                {"principal_id": "other"},
                {"workspace": "old"},
                {"bot": None, "chat": None},
                {"action": "plan"},
                {"state": "releasing"},
                {"state": "done"},
                {"state": "reviewing"},
            ):
                _ = jobs.replace_one(query, {**row, **change}, upsert=True)
                client.send_studio_progress(4000)
            send.assert_not_called()
            _ = jobs.replace_one(query, row)
            with patch("tools.telegram_bot.time.time", return_value=10000.0):
                client.send_studio_progress(10000.0)
                client.send_studio_progress(10000.0)
                self.assertEqual(send.call_count, 1)
            with patch("tools.telegram_bot.time.time", return_value=10011.0):
                client.send_studio_progress(10011.0)
                client.send_studio_progress(10012.0)
            self.assertEqual(send.call_count, 2)
            self.assertIn(
                "150 分钟",
                string_field(document(cast(object, send.call_args.args[1])), "text"),
            )
            self.assertIn("已释放 3 次", str(send.call_args))
            self.assertIn("A100", str(send.call_args))
            self.assertIn("可能计费", str(send.call_args))
            mark_stopped()
            client.send_studio_progress(14000.0)
            self.assertEqual(send.call_count, 2)
