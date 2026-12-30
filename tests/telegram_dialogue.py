"""Natural messages use the same scoped operations as slash commands."""

import time
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

from core.control import Access
from core.documents import Document, document, string_field
from core.model_manager import ModelManager
from core.studio import Desk
from tests.control_runtime import ManagementFixture
from tests.dispatch_runtime import message
from tools.telegram_bot import Bot, Gateway


class ConversationTests(ManagementFixture):
    def test_owned_serial_direct_story_instead_of_unbound_plan(self):
        from tools.telegram_dialogue import Intent

        g = self.gateway(9821)
        desk = Desk(g.control(711), "p")
        jobs = self.db.studio_jobs
        root = desk.submit("library serial list", "series")
        _ = jobs.update_one(
            {"_id": root["_id"]},
            {"$set": {"state": "done", "serial_root": {"name": "小院"}}},
        )
        sid = string_field(root, "_id")
        with (
            patch.object(g.bot, "call", return_value={"message_id": 88}),
            patch.object(
                ModelManager,
                "decide",
                return_value=Intent(
                    action="studio", args="plan 为《小院》第二集规划分镜，笨拙的华尔兹"
                ),
            ) as model,
        ):
            g.message(message(711, 1, "嗯，第二集吧，笨拙的华尔兹，仅规划，不开拍"))
            self.assertTrue(g.dialogue_next())
            g.send_replies()
            job = jobs.find_one({"bot": 9821})
            assert job is not None
            self.assertEqual(job["action"], "library")
            self.assertTrue(str(job["args"]).startswith(f"serial story {sid} 20 "))
            self.assertIn("华尔兹", str(job["args"]))
            model.return_value = Intent(action="studio", args="plan 猫弹琴")
            g.message(message(711, 2, "《小院》第三集，15秒，猫弹琴"))
            self.assertTrue(g.dialogue_next())
            g.send_replies()
            self.assertEqual(
                jobs.count_documents({"args": {"$regex": f"^serial story {sid} 15 "}}),
                1,
            )
            _ = jobs.insert_one(
                {
                    **root,
                    "_id": "b" * 16,
                    "request": "other",
                    "state": "done",
                    "serial_root": {"name": "花园"},
                }
            )
            g.message(message(711, 3, "接着拍下一集，猫弹琴"))
            self.assertTrue(g.dialogue_next())
            g.send_replies()
            self.assertEqual(jobs.count_documents({"bot": 9821}), 2)
            g.message(message(711, 4, "另做一条独立短片，猫弹琴"))
            self.assertTrue(g.dialogue_next())
            self.assertEqual(jobs.count_documents({"bot": 9821, "action": "plan"}), 1)

    def test_no_guessing_a_series_or_reusing_a_standalone_episode(self):
        from core.emergency import epoch
        from core.studio import StudioError
        from tools.telegram_dialogue import Intent, review

        gateway = self.gateway(9823)
        ctl = gateway.control(711)
        desk = Desk(ctl, "p")
        roots: list[Document] = []
        for name in ("小院", "花园"):
            root = desk.submit("library serial list", name)
            fields: Document = {"state": "done", "serial_root": {"name": name}}
            _ = self.db.studio_jobs.update_one({"_id": root["_id"]}, {"$set": fields})
            roots.append({**root, **fields})
        guessed = Intent(
            action="studio", args=f"library serial story {roots[0]['_id']} 20 小猫跳舞"
        )
        with patch.object(ModelManager, "decide", return_value=guessed):
            gateway.message(message(711, 1, "下一集，跳舞"))
            self.assertTrue(gateway.dialogue_next())
            self.assertFalse(self.db.studio_jobs.find_one({"bot": 9823}))
        old = desk.submit("plan 《小院》第二集，跳舞", "old")
        _ = self.db.studio_jobs.update_one(
            {"_id": old["_id"]}, {"$set": {"state": "done", "plan_hash": "a" * 64}}
        )
        row: Document = {
            "project": "p",
            "prompt": "开拍",
            "dialog_epoch": epoch(),
            "workspace_key": desk.key,
            "principal": ctl.actor.principal,
        }
        with self.assertRaises(StudioError):
            _ = review(ctl, row, Intent(action="studio", args=f"render {old['_id']}"))

    def test_episode_confirmation_lists_bound_assets(self):
        from core.emergency import epoch
        from core.studio import StudioError
        from tools.telegram_dialogue import Intent, review

        ctl = self.gateway(9822).control(711)
        desk = Desk(ctl, "p")
        row: Document = {
            "project": "p",
            "dialog_epoch": epoch(),
            "workspace_key": desk.key,
            "principal": ctl.actor.principal,
            "prompt": "确认整组",
        }
        seq = desk.submit("library serial story " + "a" * 16 + " 10 waltz", "story")
        key = string_field(seq, "_id")
        jobs = self.db.studio_jobs
        _ = jobs.update_one(
            {"_id": key}, {"$set": {"state": "done", "shot_briefs": ["hd a", "hd b"]}}
        )
        intent = Intent(action="studio", args="library produce " + key)
        with self.assertRaises(StudioError):
            _ = review(ctl, row, intent)
        _ = jobs.update_one(
            {"_id": key},
            {
                "$set": {
                    "episode": {
                        "world": {
                            "name": "小院",
                            "scene": "c" * 16,
                            "cast": {"豆包": {"photo": "d" * 16}},
                        },
                        "roles": [["豆包"], []],
                        "seconds": 10,
                        "motion": {"title": "waltz.mp4", "shot": 2},
                    }
                }
            },
        )
        summary, seal = review(ctl, row, intent)
        for text in ("小院", "豆包", "c" * 16, "群像", "waltz.mp4"):
            self.assertIn(text, summary)
        _ = jobs.update_one({"_id": key}, {"$set": {"episode.text_only": ["豆包"]}})
        changed, new_seal = review(ctl, row, intent)
        self.assertIn("豆包（仅文字）", changed)
        self.assertNotEqual(new_seal, seal)
        seal = new_seal
        _ = jobs.update_one({"_id": key}, {"$set": {"episode.world.scene": "b" * 16}})
        self.assertNotEqual(review(ctl, row, intent)[1], seal)

    def test_studio_provider_quote_bound_to_confirmation(self):
        from core.emergency import epoch
        from tools.telegram_dialogue import Intent, review

        ctl = self.gateway(9817).control(711)
        desk = Desk(ctl, "p")
        row: Document = {
            "project": "p",
            "dialog_epoch": epoch(),
            "workspace_key": desk.key,
            "principal": ctl.actor.principal,
            "prompt": "开拍",
        }
        key = string_field(desk.submit("plan cat", "initial"), "_id")
        intent = Intent(action="studio", args="render " + key)
        jobs = self.db.studio_jobs
        _ = jobs.update_one(
            {"_id": key}, {"$set": {"state": "done", "plan_hash": "a" * 64}}
        )
        original, stamp = review(ctl, row, intent)
        self.assertIn("获配后计费", original)
        _ = jobs.update_one(
            {"_id": key}, {"$set": {"billing_notice": "按秒计费，不补拍。"}}
        )
        revised, updated = review(ctl, row, intent)
        self.assertIn("按秒计费", revised)
        self.assertNotIn("获配后计费", revised)
        self.assertNotIn("断点续算", revised)
        self.assertNotEqual(stamp, updated)

    def test_video_serial_limits(self):
        from core.emergency import epoch
        from core.studio import StudioError
        from tools.telegram_dialogue import Intent, review

        g = self.gateway(9816)
        ctl = g.control(711)
        row: Document = {
            "project": "p",
            "dialog_epoch": epoch(),
            "workspace_key": Desk(ctl, "p").key,
            "principal": ctl.actor.principal,
            "prompt": "做下一集的分镜，不要开拍",
        }

        def check(args: str) -> tuple[str, str]:
            return review(
                ctl, row, Intent(action="studio", args="library serial " + args)
            )

        for args in ("list", "show abc", "ideas abc", "plan abc 2 20"):
            self.assertEqual(check(args), ("", ""))
        row["prompt"] = "建系列"
        for args in ("create abc", "scene abc", "cast abc"):
            self.assertTrue(check(args)[0])
        for args in ("produce abc", "plan abc 2 20 CONFIRM", "render abc"):
            with self.assertRaises(StudioError):
                _ = check(args)

    def gateway(self, bot_id: int) -> Gateway:
        ctl = self.control()
        desk = Desk(ctl, "p")
        for chat in (711, 712):
            _ = self.db.bot_preferences.insert_one(
                {"_id": f"{bot_id}/{chat}", "project": "p"}
            )
        _ = self.db.studio_profiles.insert_one(
            {"_id": desk.key, "library": True, "member_render": True}
        )
        _ = self.db.drive_projects.insert_one(
            {"_id": desk.key, "folder": "folder", "connection": "connection"}
        )
        gateway = Gateway(
            self.db,
            ctl.cfg,
            ctl.policy,
            Access(
                tokens={}, bot_id=bot_id, telegram={"711": ctl.actor, "712": ctl.actor}
            ),
            Bot("fixture", "http://127.0.0.1"),
        )
        gateway.enable_dialogue()
        return gateway

    def test_director_uses_original_prompt_and_owner_only_catalog(self):
        from tools.telegram_dialogue import Intent

        g = self.gateway(98831)
        desk = Desk(g.control(711), "p")
        _ = self.db.studio_profiles.update_one({"_id": desk.key}, {"$set": {"director_chat": True}})
        root = desk.submit("library list", "work", chat=711, bot=98831)
        ident = str(root["_id"])
        _ = self.db.studio_jobs.update_one({"_id": ident}, {"$set": {
            "state": "done", "director_work": ident, "director_title": "五猫舞会",
            "director_version": ident, "director_label": "康康舞曲",
        }})
        with (
            patch.object(g.bot, "call", return_value={"message_id": 22}),
            patch.object(ModelManager, "decide", return_value=Intent(
                action="studio", args=f"library director talk {ident}"
            )) as model,
        ):
            g.message(message(711, 1, "回到五猫舞会，只讨论节奏，别改动"))
            self.assertTrue(g.dialogue_next())
            material = cast(Document, model.call_args.args[2])
            self.assertIn("五猫舞会", str(material.get("director_works")))
            turn = self.db.studio_jobs.find_one({"bot":98831, "chat": 711, "args": {"$regex": "^director "}})
            assert turn
            self.assertEqual(turn["args"], f"director talk {ident} 回到五猫舞会，只讨论节奏，别改动")
            g.message(message(712, 2, "请分析导演版本"))
            self.assertTrue(g.dialogue_next())
            self.assertNotIn("五猫舞会", str(cast(Document, model.call_args.args[2]).get("director_works")))
            self.assertFalse(self.db.studio_jobs.find_one({"bot":98831, "chat": 712}))
            model.return_value = Intent(action="studio", args=f"library director edit {ident}")
            g.message(message(711, 3, "先不要修改，解释一下"))
            self.assertTrue(g.dialogue_next())
            self.assertFalse(self.db.studio_jobs.find_one({"bot":98831, "args": {"$regex": "^director edit"}}))
            g.message(message(711, 4, "用这版剪一下，保留原画面"))
            self.assertTrue(g.dialogue_next())
            self.assertTrue(self.db.studio_jobs.find_one({"bot":98831, "args": f"director edit {ident} 用这版剪一下，保留原画面"}))
            g.message(message(711, 5, "用这版剪一下，保留原画面"))
            model.return_value = Intent(action="studio", args=f"library director edit {ident} 自行添加的话")
            self.assertTrue(g.dialogue_next())
            self.assertEqual(self.db.studio_jobs.count_documents({"bot":98831, "args": {"$regex": "^director edit"}}), 1)

    def test_director_direct_reply_after_restart_and_opt_in(self):
        from tools.telegram_dialogue import Intent

        g = self.gateway(9879)
        desk = Desk(g.control(711), "p")
        with (
            patch.object(g.bot, "call", return_value={"message_id": 30}),
            patch.object(ModelManager, "decide", return_value=Intent(
                action="studio", args="library director talk new"
            )) as model,
        ):
            g.message(message(711, 1, "和导演聊聊"))
            self.assertTrue(g.dialogue_next())
            self.assertFalse(self.db.studio_jobs.find_one({"bot":9879, "chat": 711}))
            _ = self.db.studio_profiles.update_one({"_id": desk.key}, {"$set": {"director_chat": True}})
            job = desk.submit("library director talk new 跳舞", "dance", chat=711, bot=9879)
            ident = str(job["_id"])
            _ = self.db.studio_jobs.update_one({"_id": ident}, {"$set": {
                "state": "done", "notify": True, "detail": "导演 · 跳舞", "director_title": "跳舞",
                "director_work": ident, "director_answer": "先让两只猫对视", "text": "先让两只猫对视",
            }})
            g.send_studio_results()
            g = self.restart(g)
            update = message(711, 31, "好，就按这个做预演，不开拍")
            document(update["message"])["reply_to_message"] = {"message_id": 30, "from": {"id": 9879}}
            model.return_value = Intent(action="studio", args=f"library director plan {ident}")
            g.message(update)
            self.assertTrue(g.dialogue_next())
            self.assertIn("先让两只猫对视", str(cast(Document, model.call_args.args[2])["reply_to"]))
            self.assertTrue(self.db.studio_jobs.find_one({"bot":9879, "args": {"$regex": "^director plan "}}))
            _ = self.db.studio_jobs.update_one({"_id": ident}, {"$set": {"withdrawn": True}})
            g.message(message(711, 32, "继续"))
            self.assertTrue(g.dialogue_next())
            self.assertEqual(self.db.studio_jobs.count_documents({"bot":9879, "args": {"$regex": "^director plan "}}), 1)
            self.assertFalse(self.db.studio_jobs.find_one({"bot":9879, "action": "render"}))

    def test_discussion_followup_and_isolation(self):
        from tools.telegram_dialogue import Intent

        g = self.gateway(9801)
        with (
            patch.object(g.bot, "call", return_value={"message_id": 88}),
            patch.object(
                ModelManager,
                "decide",
                return_value=Intent(action="answer", reply="1. 猫钓鱼 2. 狗跳舞"),
            ) as model,
        ):
            g.message(message(711, 1, "先讨论动物短片，不要执行"))
            self.assertTrue(g.dialogue_next())
            g.send_replies()
            self.assertFalse(self.db.bot_jobs.find_one({"bot_id": 9801}))
            g.message(message(712, 2, "有哪些创意？"))
            self.assertTrue(g.dialogue_next())
            self.assertNotIn("猫钓鱼", str(cast(Document, model.call_args.args[2])))
            g.message(message(711, 3, "第二个生成分镜"))
            model.return_value = Intent(action="studio", args="plan 狗跳舞")
            self.assertTrue(g.dialogue_next())
            self.assertIn("猫钓鱼", str(cast(Document, model.call_args.args[2])))
            self.assertEqual(
                self.db.studio_jobs.count_documents({"bot": 9801, "action": "plan"}), 1
            )
            g.message(message(711, 3, "第二个生成分镜"))
            self.assertFalse(g.dialogue_next())
            g.message(message(711, 4, "/studio list"))
            self.assertEqual(model.call_count, 3)

    @staticmethod
    def press_card(g: Gateway, button: Document, chat: int, number: int) -> None:
        g.message(
            {
                "callback_query": {
                    "from": {"id": chat, "is_bot": False},
                    "id": "abc",
                    "message": {
                        "message_id": number,
                        "chat": {"id": chat, "type": "private"},
                        "from": {"id": g.access.bot_id},
                    },
                    "data": button["callback_data"],
                }
            }
        )

    def test_ready_board_offers_paid_shoot_without_a_second_prompt(self):
        g = self.gateway(9842)
        desk = Desk(g.control(711), "p")
        jobs = self.db.studio_jobs
        job = desk.submit("library sequence 2 cats", "board", chat=711, bot=9842)
        key = string_field(job, "_id")
        _ = jobs.update_one(
            {"_id": key},
            {
                "$set": {
                    "state": "done",
                    "notify": True,
                    "shot_briefs": ["one", "two"],
                    "text": f"分镜内容\n/studio library produce {key} CONFIRM",
                }
            },
        )
        with (
            patch.object(g.bot, "call", return_value={"message_id": 89}) as send,
            patch.object(ModelManager, "decide") as model,
        ):
            g.send_studio_results()
            g.send_studio_results()
            send.assert_called_once()
            fields = cast(Document, send.call_args.args[1])
            self.assertIn("分镜内容", str(fields["text"]))
            self.assertIn("最多 4 次拍摄", str(fields["text"]))
            self.assertNotIn("CONFIRM", str(fields["text"]))
            buttons = cast(
                list[list[Document]],
                document(fields["reply_markup"])["inline_keyboard"],
            )
            self.assertIn("确认开拍", str(buttons[0][0]["text"]))
            self.assertEqual(jobs.count_documents({"bot": 9842}), 1)

            self.press_card(g, buttons[0][0], 712, 89)
            self.press_card(g, buttons[0][0], 711, 90)
            self.assertFalse(g.dialogue_next())
            self.press_card(g, buttons[0][0], 711, 89)
            self.press_card(g, buttons[0][0], 711, 89)
            self.assertTrue(g.dialogue_next())
            self.assertFalse(g.dialogue_next())
            self.assertEqual(
                jobs.count_documents({"args": f"produce {key} CONFIRM"}), 1
            )
            model.assert_not_called()

    def test_single_shoot_card_checks_changes_and_omits_children(self):
        g = self.gateway(9843)
        desk = Desk(g.control(711), "p")
        jobs = self.db.studio_jobs
        with patch.object(g.bot, "call", return_value={"message_id": 81}) as send:
            for case in ("group", "withdrawn", "repair_of", "eligible"):
                job = desk.submit("plan cat", case, chat=711, bot=9843)
                fields: Document = {
                    "state": "done",
                    "notify": True,
                    "plan_hash": "a" * 64,
                    "text": "猫" * 4000,
                    "billing_notice": "本次按秒计费",
                }
                if case != "eligible":
                    fields[case] = True
                _ = jobs.update_one({"_id": job["_id"]}, {"$set": fields})
                g.send_studio_results()
                sent = cast(Document, send.call_args.args[1])
                if case != "eligible":
                    self.assertNotIn("reply_markup", sent)
                    continue
                self.assertIn("本次按秒计费", str(sent["caption"]))
                buttons = cast(
                    list[list[Document]],
                    document(sent["reply_markup"])["inline_keyboard"],
                )
                _ = jobs.update_one(
                    {"_id": job["_id"]}, {"$set": {"billing_notice": "价格已变"}}
                )
                self.press_card(g, buttons[0][0], 711, 81)
                self.assertTrue(g.dialogue_next())
                self.assertEqual(
                    jobs.count_documents({"action": "render", "parent": job["_id"]}), 0
                )

    def test_video_cards_survive_delay_and_unrelated_messages(self):
        g = self.gateway(9845)
        desk = Desk(g.control(711), "p")
        for number, group in ((81, False), (85, True)):
            command = "library sequence 2 cats" if group else "plan cat"
            key = string_field(desk.submit(command, str(number), chat=711, bot=9845), "_id")
            fields: Document = {"state": "done", "notify": True, "text": "分镜"}
            fields.update({"shot_briefs": ["a", "b"]} if group else {"plan_hash": "a" * 64})
            _ = self.db.studio_jobs.update_one({"_id": key}, {"$set": fields})
            with patch.object(g.bot, "call", return_value={"message_id": number}) as send:
                g.send_studio_results()
                sent = cast(Document, send.call_args.args[1])
                button = cast(list[list[Document]], document(sent["reply_markup"])["inline_keyboard"])[0][0]
                g.message(message(711, number + 1, "/studio list"))
                g.message(message(711, number + 2, "/chat_reset"))
                with patch("tools.telegram_bot.time", SimpleNamespace(time=lambda: time.time() + 86400)):
                    self.press_card(g, button, 711, number)
                    self.assertTrue(g.dialogue_next())
                    self.press_card(g, button, 711, number)
                    self.assertFalse(g.dialogue_next())
                self.assertNotIn("15 分钟", str(sent["text"]))
                args = ("produce " if group else "") + key + " CONFIRM"
                self.assertEqual(self.db.studio_jobs.count_documents({"args": args}), 1)

    def test_numbered_look_uses_only_delivered_frames(self):
        from core.studio import StudioError, summary
        from tools.telegram_dialogue import look_intent

        g = self.gateway(9972)
        desk = Desk(g.control(711), "p")
        jobs = self.db.studio_jobs

        def done(command: str, **fields: object) -> str:
            item = desk.submit(command, command, chat=711, bot=9972)
            _ = jobs.update_one({"_id": item["_id"]}, {"$set": {"state": "done", **fields}})
            return string_field(item, "_id")

        root = done("plan blender 白兔跳桑巴")
        order = done("plan images rabbit", preparation_for=root, plan_hash="a" * 64)
        picks = {"3": "9a67e4d66d8b3a43", "2": "5d8f2147bc603ef8"}
        key = done(f"render {order} CONFIRM", kind="look_review", image_batch=True,
                   look_from=root, look_image=picks["3"], look_options=picks, notify=True)
        renders_before = jobs.count_documents({"action": "render"})
        for pic in picks.values():
            _ = jobs.insert_one({**desk.find(key), "_id": pic, "action": "asset",
                                 "kind": "image", "parent": key, "notify": False})
        with patch.object(g.bot, "call", return_value={"message_id": 63}) as send:
            g.send_studio_results()
            sent = cast(Document, send.call_args.args[1])
            buttons = cast(list[list[Document]], document(sent["reply_markup"])["inline_keyboard"])
            self.assertEqual(summary(desk.find(key))["look_numbers"], ["3", "2"])
            intent = look_intent({"prompt": "采用第 2 张并预演"}, desk.find(key), [])
            assert intent is not None
            self.assertEqual(intent.args, f"look {key} use 2")
            self.assertIn("3 号", str(buttons[0][0]))
            self.assertIn("2 号", str(buttons[0][1]))
            self.assertNotIn("1 号", str(buttons))
            for bogus in ("1", "0", "4", "2 3"):
                with self.assertRaises(StudioError):
                    _ = desk.submit(f"look {key} use {bogus}", "bad" + bogus, chat=711, bot=9972)
            with self.assertRaises((PermissionError, StudioError)):
                _ = Desk(g.control(712), "p").submit(f"look {key} use 2", "cross", chat=712, bot=9972)
            self.press_card(g, buttons[0][1], 711, 63)
            self.press_card(g, buttons[0][0], 711, 63)
            self.assertEqual(jobs.count_documents({"look_previous": key}), 1)
            child = document(jobs.find_one({"look_previous": key}))
            self.assertEqual(child["look_image"], picks["2"])
            self.assertEqual(child["action"], "plan")
            self.assertEqual(jobs.count_documents({"action": "render"}), renders_before)

    def test_look_review_replaces_old_approval(self):
        from core.studio import StudioError

        g = self.gateway(9874)
        desk = Desk(g.control(711), "p")
        jobs = self.db.studio_jobs

        def done(command: str, **fields: object) -> str:
            item = desk.submit(command, command, chat=711, bot=9874)
            _ = jobs.update_one({"_id": item["_id"]}, {"$set": {"state": "done", **fields}})
            return string_field(item, "_id")

        root = done("plan blender 兔子在果园跳桑巴，写实，固定全身")
        order = done("plan images rabbit", preparation_for=root, plan_hash="a" * 64)
        pic = "a" * 16
        key = done(f"render {order} CONFIRM", kind="look_review", image_batch=True,
                   look_from=root, look_image=pic, notify=True)
        _ = jobs.update_one({"_id": order}, {"$set": {"production": key}})
        _ = jobs.insert_one({**desk.find(key), "_id": pic, "action": "asset",
                             "kind": "image", "parent": key, "notify": False})
        with patch.object(g.bot, "call", return_value={"message_id": 63}) as send:
            g.send_studio_results()
            sent = cast(Document, send.call_args.args[1])
            buttons = cast(list[list[Document]], document(sent["reply_markup"])["inline_keyboard"])
            self.assertIn("修改造型", str(buttons))
            with self.assertRaises((PermissionError, StudioError)):
                _ = Desk(g.control(712), "p").submit(f"look {key} use", "foreign", chat=712, bot=9874)
            self.press_card(g, buttons[0][0], 711, 63)
            self.press_card(g, buttons[0][0], 711, 63)
            self.assertEqual(jobs.count_documents({"look_previous": key}), 1)
            child = document(jobs.find_one({"look_previous": key}))
            self.assertEqual(child["args"], desk.find(root)["args"])
            board = string_field(child, "_id")
            _ = jobs.update_one({"_id": board}, {"$set": {
                "state": "done", "plan_hash": "f" * 64, "notify": True,
            }})
            send.return_value = {"message_id": 64}
            g.send_studio_results()
            sent = cast(Document, send.call_args.args[1])
            paid = cast(list[list[Document]], document(sent["reply_markup"])["inline_keyboard"])[0][0]
            with patch.object(ModelManager, "decide", side_effect=AssertionError):
                g.message(message(711, 65, "定妆照太写实，需要更拟人化一点"))
                self.assertTrue(g.dialogue_next())
            edit = document(jobs.find_one({"look_previous": board}))
            self.assertEqual(edit["preparation_for"], root)
            self.assertIn("edit " + pic, str(edit["args"]))
            self.assertIn("拟人化", str(edit["args"]))
            self.press_card(g, paid, 711, 64)
            self.assertFalse(g.dialogue_next())
            with self.assertRaises(StudioError):
                _ = desk.submit(f"render {board} CONFIRM", "stale")
            self.assertEqual(jobs.count_documents({**desk.scope, "action": "render"}), 1)

    def test_look_excludes_unrelated_requests_and_failed_changes(self):
        from pymongo.collection import Collection
        from pymongo.errors import OperationFailure

        from tools.telegram_dialogue import look_intent

        desk = Desk(self.gateway(9876).control(711), "p")
        jobs = self.db.studio_jobs
        root = desk.submit("plan bunny", "root")
        item = desk.submit("plan images bunny", "first")
        key = string_field(item, "_id")
        _ = jobs.update_one({"_id": root["_id"]}, {"$set": {"state": "done"}})
        _ = jobs.update_one({"_id": key}, {"$set": {
            "state": "done", "preparation_for": root["_id"], "kind": "preparation",
        }})
        for prompt in ("另拍一条更拟人的狗", "先不改造型，想讨论一下", "怎么修改造型？"):
            self.assertIsNone(look_intent({"prompt": prompt}, {}, [desk.find(key)]))
        with (
            patch("core.studio.ProjectBudget.reserve"),
            patch.object(Collection, "insert_one", side_effect=OperationFailure("offline")),
            self.assertRaises(OperationFailure),
        ):
            _ = desk.submit(f"look {key} edit 眼睛大一点", "fail")
        self.assertNotIn("look_next", desk.find(key))

    def test_look_revise_bound_to_private_prompt_and_paid_once(self):
        g = self.gateway(9875)
        desk = Desk(g.control(711), "p")
        jobs = self.db.studio_jobs
        root = desk.submit("plan blender bird", "root", chat=711, bot=9875)
        order = desk.submit("plan images bird", "first", chat=711, bot=9875)
        key = string_field(order, "_id")
        _ = jobs.update_one({"_id": root["_id"]}, {"$set": {"state": "done"}})
        _ = jobs.update_one({"_id": key}, {"$set": {
            "state": "done", "plan_hash": "a" * 64, "notify": True,
            "preparation_for": root["_id"], "kind": "preparation",
        }})
        with patch.object(g.bot, "call", return_value={"message_id": 99}) as send:
            g.send_studio_results()
            sent = cast(Document, send.call_args.args[1])
            buttons = cast(list[list[Document]], document(sent["reply_markup"])["inline_keyboard"])
            send.return_value = {"message_id": 100}
            self.press_card(g, buttons[1][0], 711, 99)
            update = message(711, 101, "更拟人，保留羽毛")
            document(update["message"])["reply_to_message"] = {"message_id": 100, "from": {"id": 9875}}
            g.message(update)
            g.message(update)
            self.assertEqual(jobs.count_documents({"look_previous": key}), 1)
            updated = document(jobs.find_one({"look_previous": key}))
            self.assertEqual(updated["preparation_for"], root["_id"])
            self.assertIn("拟人", str(updated["args"]))
            self.press_card(g, buttons[0][0], 711, 99)
            self.assertFalse(g.dialogue_next())
            self.assertFalse(jobs.find_one({**desk.scope, "action": "render"}))
            second = string_field(updated, "_id")
            _ = jobs.update_one({"_id": second}, {"$set": {
                "state": "done", "kind": "preparation", "notify": True, "plan_hash": "b" * 64,
                "text": f"修图说明\n/studio render {second} CONFIRM\n1. 修改",
            }})
            send.return_value = {"message_id": 102}
            g.send_studio_results()
            sent = cast(Document, send.call_args.args[1])
            self.assertNotIn("CONFIRM", str(sent["text"]))
            paid = cast(list[list[Document]], document(sent["reply_markup"])["inline_keyboard"])[0][0]
            self.press_card(g, paid, 711, 102)
            self.press_card(g, paid, 711, 102)
            self.assertTrue(g.dialogue_next())
            self.assertEqual(jobs.count_documents({"action": "render", "parent": second}), 1)
            self.assertFalse(g.dialogue_next())

    def test_rejected_still_has_one_paid_repair_decision(self):
        g = self.gateway(9877)
        desk = Desk(g.control(711), "p")
        row = desk.submit("plan images one white rabbit", "retry", chat=711, bot=9877)
        key = string_field(row, "_id")
        _ = self.db.studio_jobs.update_one({"_id": key}, {"$set": {
            "state": "done", "notify": True, "plan_hash": "c" * 64, "preparation_for": "a" * 16,
            "still_retry": "b" * 16, "text": "原图多出一只前爪。只保留两只前爪。",
        }})
        with patch.object(g.bot, "call", return_value={"message_id": 93}) as send:
            g.send_studio_results()
            reply = cast(Document, send.call_args.args[1])
            buttons = cast(list[list[Document]], document(reply["reply_markup"])["inline_keyboard"])
            self.assertIn("按建议重做（计费）", str(buttons))
            self.assertIn("修改要求", str(buttons))
            self.assertIn("放弃", str(buttons))
            self.assertNotIn("采用", str(buttons))
            self.assertIn("多出一只前爪", str(reply["text"]))
            self.assertEqual(self.db.studio_jobs.count_documents({"action": "render", "parent": key}), 0)
            self.press_card(g, buttons[0][0], 711, 93)
            self.assertTrue(g.dialogue_next())
            self.press_card(g, buttons[0][0], 711, 93)
            self.assertEqual(self.db.studio_jobs.count_documents({"action": "render", "parent": key}), 1)

    def test_stopped_studio_only_resumes_safe_stage(self):
        g = self.gateway(9878)
        desk = Desk(g.control(711), "p")
        jobs = self.db.studio_jobs
        with patch.object(g.bot, "call", return_value={"message_id": 97}) as send:
            for num, stage in enumerate(("delivering", "reviewing", "rendering"), 97):
                send.return_value = {"message_id": num}
                item = desk.submit("plan images rabbit", stage, chat=711, bot=9878)
                key = string_field(item, "_id")
                _ = jobs.update_one({"_id": key}, {"$set": {
                    "action": "render", "image_batch": True, "state": "inspect",
                    "retry_stage": stage, "retry_token": "a" * 16, "notify": True,
                }})
                g.send_studio_results()
                reply = cast(Document, send.call_args.args[1])
                if stage == "rendering":
                    self.assertNotIn("retry", str(reply.get("reply_markup")))
                    continue
                buttons = cast(list[list[Document]], document(reply["reply_markup"])["inline_keyboard"])
                self.assertIn("重试上传" if stage == "delivering" else "重试质检", str(buttons))
                self.press_card(g, buttons[0][0], 712, num)
                self.assertEqual(desk.find(key)["state"], "inspect")
                self.press_card(g, buttons[0][0], 711, num)
                self.assertEqual(desk.find(key)["state"], stage)
                _ = jobs.update_one({"_id": key}, {"$set": {"state": "inspect", "retry_token": "f" * 16, "retry_stage": stage}})
                self.press_card(g, buttons[0][0], 711, num)
                self.assertEqual(desk.find(key)["state"], "inspect")

    def test_preparation_only_confirms_stills(self):
        g = self.gateway(9872)
        desk = Desk(g.control(711), "p")
        key = string_field(desk.submit("plan images rabbit", "image", chat=711, bot=9872), "_id")
        _ = self.db.studio_jobs.update_one({"_id": key}, {"$set": {
            "state": "done", "plan_hash": "a" * 64, "notify": True,
            "preparation_for": "f" * 16, "billing_notice": "仅定妆图计费",
            "text": f"预审通过后再确认开拍\n/studio render {key} CONFIRM",
        }})
        with patch.object(g.bot, "call", return_value={"message_id": 99}) as send:
            g.send_studio_results()
            reply = cast(Document, send.call_args.args[1])
            buttons = cast(list[list[Document]], document(reply["reply_markup"])["inline_keyboard"])
            self.assertIn("定妆", str(buttons[0][0]["text"]))
            self.assertIn("仅定妆图计费", str(reply["text"]))
            self.assertNotIn("确认开拍（计费）", str(buttons))
            self.press_card(g, buttons[0][0], 711, 99)
            self.assertTrue(g.dialogue_next())
            self.assertEqual(self.db.studio_jobs.count_documents({"action": "render", "parent": key}), 1)

    def test_image_confirmation_still_expires(self):
        from tools.telegram_dialogue import Intent

        g = self.gateway(9846)
        desk = Desk(g.control(711), "p")
        key = string_field(desk.submit("plan images cat", "image"), "_id")
        _ = self.db.studio_jobs.update_one(
            {"_id": key}, {"$set": {"state": "done", "plan_hash": "a" * 64}}
        )
        with (
            patch.object(g.bot, "call", return_value={"message_id": 2}) as send,
            patch.object(ModelManager, "decide", return_value=Intent(action="studio", args="render " + key)),
        ):
            g.message(message(711, 1, "开始制作图片"))
            self.assertTrue(g.dialogue_next())
            g.send_replies()
            sent = cast(Document, send.call_args.args[1])
            self.assertIn("15 分钟", str(sent["text"]))
            button = cast(list[list[Document]], document(sent["reply_markup"])["inline_keyboard"])[0][0]
            with patch("tools.telegram_bot.time", SimpleNamespace(time=lambda: time.time() + 901)):
                self.press_card(g, button, 711, 2)
                self.assertFalse(g.dialogue_next())
            self.assertEqual(self.db.studio_jobs.count_documents({"action": "render", "parent": key}), 0)

    def test_two_cards_for_one_board_do_not_duplicate_or_revive_a_shoot(self):
        from tools.telegram_dialogue import Intent

        g = self.gateway(9847)
        desk = Desk(g.control(711), "p")
        jobs = self.db.studio_jobs
        for number, choice in enumerate(("ok", "cancel", "edit", "changed"), 1):
            first = number * 10
            key = string_field(desk.submit("library sequence 2 cats", choice, chat=711, bot=9847), "_id")
            _ = jobs.update_one({"_id": key}, {"$set": {
                "state": "done", "notify": True, "shot_briefs": ["a", "b"], "board_seal": "v1",
            }})
            with (
                patch.object(g.bot, "call", return_value={"message_id": first}) as send,
                patch.object(ModelManager, "decide", return_value=Intent(action="studio", args="library produce " + key)),
            ):
                g.send_studio_results()
                sent = cast(Document, send.call_args.args[1])
                original = cast(list[list[Document]], document(sent["reply_markup"])["inline_keyboard"])[0][0]
                send.return_value = {"message_id": first + 2}
                g.message(message(711, first + 1, "请重新确认开拍"))
                self.assertTrue(g.dialogue_next())
                g.send_replies()
                sent = cast(Document, send.call_args.args[1])
                newer = cast(list[list[Document]], document(sent["reply_markup"])["inline_keyboard"])[0]
                self.press_card(g, newer[{"cancel": 2, "edit": 1}.get(choice, 0)], 711, first + 2)
                if choice == "changed":
                    _ = jobs.update_one({"_id": key}, {"$set": {"board_seal": "v2"}})
                self.assertTrue(g.dialogue_next())
                self.press_card(g, original, 711, first)
                _ = g.dialogue_next()
                self.assertEqual(jobs.count_documents({"args": f"produce {key} CONFIRM"}), int(choice == "ok"), choice)

    def test_board_card_expiry_edit_cancel_and_single_shoot(self):
        g = self.gateway(9844)
        desk = Desk(g.control(711), "p")
        jobs = self.db.studio_jobs
        for number, choice in enumerate(("expired", "edit", "cancel", "ok"), 91):
            job = desk.submit("plan cat", choice, chat=711, bot=9844)
            _ = jobs.update_one(
                {"_id": job["_id"]},
                {
                    "$set": {
                        "state": "done",
                        "notify": True,
                        "plan_hash": "b" * 64,
                        "text": "小猫挥手",
                    }
                },
            )
            with patch.object(
                g.bot, "call", return_value={"message_id": number}
            ) as send:
                g.send_studio_results()
                sent = cast(Document, send.call_args.args[1])
                buttons = cast(
                    list[list[Document]],
                    document(sent["reply_markup"])["inline_keyboard"],
                )
                button = buttons[0][{"edit": 1, "cancel": 2}.get(choice, 0)]
                if choice == "expired":
                    _ = self.db.bot_deliveries.update_one(
                        {"_id": g.delivery_id(f"studio/{job['_id']}")},
                        {"$set": {"board.offer.expires": 0}},
                    )
                self.press_card(g, button, 711, number)
                self.assertEqual(g.dialogue_next(), choice != "expired")
                self.assertEqual(
                    jobs.count_documents({"parent": job["_id"], "action": "render"}),
                    int(choice == "ok"),
                )

    def test_paid_action_bound_to_user_message_and_single_click(self):
        from tools.telegram_dialogue import Intent

        g = self.gateway(9802)
        desk = Desk(g.control(711), "p")
        row = desk.submit("plan cat", "initial", chat=711, bot=9802)
        key = string_field(row, "_id")
        _ = self.db.studio_jobs.update_one(
            {"_id": key},
            {"$set": {"state": "done", "plan_hash": "a" * 64, "text": "first draft"}},
        )
        with (
            patch.object(g.bot, "call", return_value={"message_id": 89}) as send,
            patch.object(
                ModelManager,
                "decide",
                return_value=Intent(action="studio", args="render " + key),
            ),
        ):
            g.message(message(711, 5, "开拍吧"))
            self.assertTrue(g.dialogue_next())
            g.send_replies()
            self.assertEqual(
                self.db.studio_jobs.count_documents({"bot": 9802, "action": "render"}),
                0,
            )
            fields = cast(Document, send.call_args.args[1])
            markup = document(fields["reply_markup"])
            buttons = cast(list[list[Document]], markup["inline_keyboard"])
            data = buttons[0][0]["callback_data"]

            def press(chat: int, number: int):
                g.message(
                    {
                        "callback_query": {
                            "from": {"id": chat, "is_bot": False},
                            "id": "abc",
                            "message": {
                                "message_id": number,
                                "chat": {"id": chat, "type": "private"},
                                "from": {"id": 9802},
                            },
                            "data": data,
                        }
                    }
                )

            press(712, 89)
            press(711, 90)
            self.assertFalse(g.dialogue_next())
            press(711, 89)
            press(711, 89)
            self.assertTrue(g.dialogue_next())
            self.assertFalse(g.dialogue_next())
            self.assertEqual(
                self.db.studio_jobs.count_documents({"bot": 9802, "action": "render"}),
                1,
            )

    def test_media_and_no_model_side_effect_on_error(self):
        from tools.telegram_dialogue import Intent

        g = self.gateway(9803)
        item = message(711, 1, "")
        document(item["message"]).update(
            video={"file_id": "video1"}, caption="分析一下这段视频"
        )
        with (
            patch.object(g.bot, "file_bytes", return_value=b"fixture"),
            patch.object(
                ModelManager,
                "decide",
                return_value=Intent(action="studio", args="analyze"),
            ) as decide,
        ):
            g.message(item)
            self.assertTrue(g.dialogue_next())
            self.assertEqual(
                self.db.studio_jobs.count_documents({"bot": 9803, "action": "analyze"}),
                1,
            )
            decide.side_effect = ValueError("invalid")
            g.message(message(711, 2, "继续"))
            self.assertTrue(g.dialogue_next())
            self.assertFalse(self.db.bot_jobs.find_one({"bot_id": 9803}))

    def test_replies_restore_history_and_reset(self):
        from tools.telegram_dialogue import Intent

        g = self.gateway(9804)
        with (
            patch.object(g.bot, "call", return_value={"message_id": 33}),
            patch.object(
                ModelManager,
                "decide",
                return_value=Intent(action="answer", reply="旧版猫咪剧本"),
            ) as model,
        ):
            g.message(message(711, 1, "只聊聊"))
            self.assertTrue(g.dialogue_next())
            g.send_replies()
            update = message(711, 34, "改这条，结尾轻一点")
            document(update["message"])["reply_to_message"] = {
                "message_id": 33,
                "from": {"id": 9804},
            }
            g = self.restart(g)
            g.message(update)
            self.assertTrue(g.dialogue_next())
            material = cast(Document, model.call_args.args[2])
            self.assertIn("旧版猫咪剧本", str(material["reply_to"]))
            g.message(message(711, 35, "新话题"))
            g.message(message(711, 36, "再聊点别的"))
            self.assertTrue(g.dialogue_next())
            self.assertEqual(cast(Document, model.call_args.args[2])["history"], [])

    def restart(self, previous: Gateway) -> Gateway:
        gateway = Gateway(
            self.db, previous.cfg, previous.policy, previous.access, previous.bot
        )
        gateway.enable_dialogue()
        return gateway

    def test_reject_untrusted_planner_control(self):
        from tools.telegram_dialogue import Intent

        g = self.gateway(9805)
        with patch.object(ModelManager, "decide") as model:
            for n, op in enumerate(
                (
                    "library  produce 0123456789abcdef CONFIRM",
                    "library  approve 0123456789abcdef CONFIRM",
                    "library  post 0123456789abcdef",
                    "render 0123456789abcdef",
                ),
                1,
            ):
                model.return_value = Intent(action="studio", args=op)
                g.message(message(711, n, "讨论方案"))
                self.assertTrue(g.dialogue_next())
            self.assertFalse(self.db.studio_jobs.find_one({"bot": 9805}))

    def test_task_retries_and_withdrawal(self):
        from tools.telegram_dialogue import Intent

        g = self.gateway(9806)
        with patch.object(
            ModelManager,
            "decide",
            return_value=Intent(action="task", args="研究共享自行车的现状"),
        ):
            g.message(message(711, 1, "研究共享自行车的现状"))
            self.assertTrue(g.dialogue_next())
            self.assertIsNotNone(
                self.db.team_requests.find_one(
                    {"request_id": "tg-9806-711-1", "input.data_class": "public"}
                )
            )
            g.message(message(711, 2, "继续"))
            _ = self.db.bot_commands.update_one(
                {"_id": "9806/711/2"}, {"$set": {"status": "DIALOG_APPLYING"}}
            )
            self.assertTrue(g.dialogue_next())
            self.assertEqual(self.db.bot_jobs.count_documents({"bot_id": 9806}), 1)
            g.message(message(711, 3, "继续"))
            _ = self.db.bot_commands.update_one(
                {"_id": "9806/711/3"}, {"$set": {"workspace_key": "changed"}}
            )
            self.assertTrue(g.dialogue_next())
            self.assertEqual(self.db.bot_jobs.count_documents({"bot_id": 9806}), 1)

    def test_new_topic_after_active_project_switch(self):
        g = self.gateway(9807)
        _ = g.control(711).create("other")
        with (
            patch.object(g.bot, "call", return_value={"message_id": 91}),
            patch.object(ModelManager, "decide") as model,
        ):
            g.message(message(711, 1, "切换到 other 项目"))
            self.assertEqual(
                g.chat_preferences(g.control(711), 711, ["other", "p"])[0], "other"
            )
            model.assert_not_called()

    def test_explicit_discussion_never_submits_and_reset_cancels_waiting_intent(self):
        from tools.telegram_dialogue import Intent

        g = self.gateway(9808)
        with patch.object(
            ModelManager, "decide", return_value=Intent(action="task", args="做分镜")
        ) as model:
            g.message(message(711, 1, "这个项目适合做什么创意？只讨论，不要执行"))
            self.assertTrue(g.dialogue_next())
            model.assert_called_once()
            self.assertFalse(self.db.bot_jobs.find_one({"bot_id": 9808}))
            g.message(message(711, 2, "做分镜"))
            g.message(message(711, 3, "/chat_reset"))
            self.assertTrue(g.dialogue_next())
            self.assertFalse(self.db.bot_jobs.find_one({"bot_id": 9808}))

    def test_project_actor_and_public_task_reference(self):
        from tools.telegram_dialogue import Intent

        g = self.gateway(9809)
        key = Desk(g.control(711), "p").key
        for name, shared in (("PublicActor", True), ("SecretActor", False)):
            _ = self.db.studio_jobs.insert_one(
                {
                    "_id": name,
                    "cast_name": name,
                    "principal_id": "someone-else",
                    "workspace": key,
                    "project_id": "p",
                    "action": "library",
                    "admin": True,
                    "cast_shared": shared,
                    "state": "done",
                }
            )
        with (
            patch.object(g.bot, "call", return_value={"message_id": 10}),
            patch.object(
                ModelManager,
                "decide",
                return_value=Intent(action="answer", reply="有一位"),
            ) as model,
        ):
            g.message(message(711, 1, "/task public 研究园艺入门"))
            g.message(message(711, 2, "/task internal 绝不传递这个标题"))
            g.message(message(711, 3, "有什么角色"))
            self.assertTrue(g.dialogue_next())
            material = str(cast(Document, model.call_args.args[2]))
            self.assertIn("PublicActor", material)
            self.assertNotIn("SecretActor", material)
            self.assertIn("研究园艺入门", material)
            self.assertNotIn("绝不传递", material)

    def test_group_confirmation_rechecks_changes_but_survives_new_topic(self):
        from tools.telegram_dialogue import Intent

        g = self.gateway(9810)
        desk = Desk(g.control(711), "p")
        row = desk.submit("library sequence 2 dog", "seq", chat=711, bot=9810)
        key = string_field(row, "_id")
        _ = self.db.studio_jobs.update_one(
            {"_id": key}, {"$set": {"state": "done", "shot_briefs": ["hd a", "hd b"]}}
        )
        with (
            patch.object(g.bot, "call", return_value={"message_id": 2}) as send,
            patch.object(
                ModelManager,
                "decide",
                return_value=Intent(action="studio", args="library produce " + key),
            ),
        ):
            g.message(message(711, 1, "开拍整组"))
            self.assertTrue(g.dialogue_next())
            g.send_replies()
            fields = cast(Document, send.call_args.args[1])
            self.assertIn("最多 4 次", str(fields["text"]))
            data = cast(
                list[list[Document]],
                document(fields["reply_markup"])["inline_keyboard"],
            )[0][0]["callback_data"]
            callback: Document = {
                "callback_query": {
                    "from": {"id": 711, "is_bot": False},
                    "id": "act",
                    "message": {
                        "message_id": 2,
                        "chat": {"id": 711, "type": "private"},
                        "from": {"id": 9810},
                    },
                    "data": data,
                }
            }
            g.message(callback)
            _ = self.db.studio_jobs.update_one(
                {"_id": key}, {"$set": {"shot_briefs": ["hd changed", "hd b"]}}
            )
            self.assertTrue(g.dialogue_next())
            self.assertIsNone(
                self.db.studio_jobs.find_one(
                    {"bot": 9810, "args": {"$regex": "^produce"}}
                )
            )
            send.return_value = {"message_id": 5}
            g.message(message(711, 4, "再开拍"))
            self.assertTrue(g.dialogue_next())
            g.send_replies()
            fields = cast(Document, send.call_args.args[1])
            data = cast(
                list[list[Document]],
                document(fields["reply_markup"])["inline_keyboard"],
            )[0][0]["callback_data"]
            document(callback["callback_query"])["data"] = data
            document(document(callback["callback_query"])["message"])["message_id"] = 5
            g.message(message(711, 6, "新话题"))
            with patch("tools.telegram_bot.time", SimpleNamespace(time=lambda: time.time() + 86400)):
                g.message(callback)
                self.assertTrue(g.dialogue_next())
            self.assertEqual(self.db.studio_jobs.count_documents({"args": f"produce {key} CONFIRM"}), 1)

    def test_plan_only_and_read_receipt(self):
        from tools.telegram_dialogue import Intent

        g = self.gateway(9811)
        with (
            patch.object(g.bot, "call", return_value={"message_id": 2}),
            patch.object(
                ModelManager,
                "decide",
                return_value=Intent(action="studio", args="plan cat"),
            ),
        ):
            g.message(message(711, 1, "/project"))
            item = message(711, 3, "用这个项目做一条小猫分镜，先不要开拍")
            document(item["message"])["reply_to_message"] = {
                "message_id": 2,
                "from": {"id": 9811},
            }
            g.message(item)
            self.assertTrue(g.dialogue_next())
            self.assertIsNotNone(
                self.db.studio_jobs.find_one({"bot": 9811, "action": "plan"})
            )
            self.assertIsNone(
                self.db.studio_jobs.find_one({"bot": 9811, "action": "render"})
            )

    def test_pick_preview_resolves_real_title_and_does_not_select(self):
        from tools.telegram_dialogue import Intent

        g = self.gateway(9812)
        _ = self.db.editorial_ballots.insert_one(
            {
                "project": "p",
                "workspace": Desk(g.control(711), "p").key,
                "expires": 4000000000,
                "reference": "b100",
                "state": "ready",
                "series": "reading",
                "choices": [{"title": "One"}, {"title": "Two"}],
            }
        )
        with patch.object(
            ModelManager, "decide", return_value=Intent(action="pick", args="b100 2")
        ):
            g.message(message(711, 1, "选第二个"))
            self.assertTrue(g.dialogue_next())
            row = self.db.bot_commands.find_one({"_id": "9812/711/1"}) or {}
            self.assertIn("Two", str(row["reply"]))
            self.assertIn("reading", str(row["reply"]))
            self.assertNotIn(
                "choice",
                self.db.editorial_ballots.find_one({"reference": "b100"}) or {},
            )

    def test_repair_alert_is_scoped_and_stoppable(self):
        g = self.gateway(9835)
        desk = Desk(g.control(711), "p")
        row = desk.submit("library sequence 2 cats", "seq", chat=711, bot=9835)
        key = str(row["_id"])
        jobs = self.db.studio_jobs
        _ = jobs.update_one({"_id": key}, {"$set": {
            "state": "running", "repair_round": 6, "repair_alert": True,
            "detail": "镜头遮挡，调整站位",
        }})
        with patch.object(g.bot, "call", return_value={"message_id": 87}) as send:
            g.send_studio_progress(100)
            g.send_studio_progress(101)
            self.assertEqual(send.call_count, 1)
            fields = cast(Document, send.call_args.args[1])
            self.assertIn("第 6 轮", str(fields["text"]))
            self.assertIn("继续", str(fields["text"]))
            self.assertIn("停止返修", str(fields["reply_markup"]))
            def press(chat: int, number: int):
                g.message({"callback_query": {
                    "id": "press", "data": f"film/{key}/stop",
                    "from": {"id": chat, "is_bot": False},
                    "message": {"message_id": number, "chat": {"id": chat, "type": "private"},
                                "from": {"id": 9835}},
                }})
            press(712, 87)
            press(711, 88)
            self.assertEqual(desk.find(key)["state"], "running")
            _ = self.db.bot_preferences.update_one(
                {"_id": "9835/711"}, {"$set": {"project": "other"}}
            )
            press(711, 87)
            press(711, 87)
            self.assertEqual(desk.find(key)["state"], "cancelled")
            self.assertEqual(jobs.count_documents({"bot": 9835}), 1)

    def test_blocked_replies_include_action(self):
        from tools.telegram_text import readable
        for state in ("waiting_master", "waiting_worker", "waiting_policy", "waiting_budget", "needs_reconciliation", "polish_failed"):
            text = readable("/result", {"run_id": "r001", "status": state})
            self.assertIn("r001", text)
            self.assertIn("建议", text)
            self.assertNotIn(state, text)

    def test_finished_shots_do_not_offer_another_cut_on_review_failure(self):
        g = self.gateway(9863)
        desk = Desk(g.control(711), "p")
        jobs = self.db.studio_jobs
        seq = desk.submit("library sequence 2 dance", "seq")
        group = desk.submit(f"library produce {seq['_id']} CONFIRM", "order", chat=711, bot=9863)
        clips = [desk.submit("plan hd dance", f"shot-{i}")["_id"] for i in range(2)]
        cut = desk.submit("library cut " + ",".join(map(str, clips)), "cut")
        _ = jobs.update_one({"_id": seq["_id"]}, {"$set": {
            "shot_briefs": ["hd dance", "hd sit"], "state": "done", "group_id": group["_id"],
        }})
        _ = jobs.update_one({"_id": cut["_id"]}, {"$set": {
            "state": "failed", "master": True, "post_stage": "technical",
            "group": group["_id"], "detail": "技术复审多次未完成，成片已保存。",
        }})
        _ = jobs.update_one({"_id": group["_id"]}, {"$set": {
            "state": "inspect", "active": cut["_id"], "clips": clips,
            "sequence_id": seq["_id"], "notify": True,
        }})
        with patch.object(g.bot, "call", return_value={"message_id": 123}) as send:
            g.send_studio_results()
        fields = cast(Document, send.call_args.args[1])
        self.assertIn("技术复审", str(fields["text"]))
        self.assertIn("成片已保存", str(fields["text"]))
        self.assertNotIn("继续剪辑", str(fields))
        self.assertNotIn("reply_markup", fields)

    def test_group_recovery_buttons_are_bound_to_one_interruption(self):
        from tools.telegram_dialogue import Intent

        g = self.gateway(9857)
        desk = Desk(g.control(711), "p")
        jobs = self.db.studio_jobs
        for i, action in enumerate(
            ("resume", "amend", "abandon", "changed", "revoked", "altered", "show", "chat", "quote")
        ):
            seq = desk.submit("library sequence 2 dance", action)
            job = desk.submit(
                f"library produce {seq['_id']} CONFIRM",
                "order" + action,
                chat=711,
                bot=9857,
            )
            key = str(job["_id"])
            failed = desk.submit("plan hd dance", "shot" + action)
            anchor = str(failed["_id"])
            _ = jobs.update_one(
                {"_id": anchor}, {"$set": {
                    "group": key, "state": "failed", "detail": "人物站位冲突",
                    "creative_decision": True, "suggested_fix": "让出走道",
                }}
            )
            _ = jobs.update_one(
                {"_id": seq["_id"]},
                {
                    "$set": {
                        "shot_briefs": ["hd dance", "hd sit"],
                        "state": "done",
                        "group_id": key,
                        "board_seal": "sealed",
                        "rehearsal": {"id": "preview-123"},
                        "episode": {"pitch": {"title": "The little courtyard"}},
                    }
                },
            )
            _ = jobs.update_one(
                {"_id": key},
                {
                    "$set": {
                        "state": "inspect",
                        "notify": True,
                        "active": anchor,
                        "clips": [],
                        "approved_board": "sealed",
                        "sequence_id": seq["_id"],
                        "detail": "整组已停止",
                        "resume_id": "a" * 16,
                    }
                },
            )
            base = 110 + i * 10
            query = {"args": {"$regex": f"^recover {key} "}}
            with patch.object(g.bot, "call", return_value={"message_id": base}) as send:
                g.send_studio_results()
                if action == "show":
                    base += 1
                    send.return_value = {"message_id": base}
                    g.message(message(711, base - 1, "/studio show " + key))
                if action in ("chat", "quote"):
                    request = message(711, base + 1, "继续第二集")
                    if action == "quote":
                        document(request["message"])["reply_to_message"] = {
                            "message_id": base, "from": {"id": 9857},
                        }
                    base += 2
                    send.return_value = {"message_id": base}
                    with patch.object(
                        ModelManager, "decide",
                        return_value=Intent(action="studio", args="show " + key),
                    ) as decide:
                        g.message(request)
                        self.assertTrue(g.dialogue_next())
                        g.send_replies()
                        if action == "quote":
                            decide.assert_not_called()
                    self.assertEqual(jobs.count_documents(query), 0)
                fields = cast(Document, send.call_args.args[1])
                buttons = cast(
                    list[list[Document]],
                    document(fields["reply_markup"])["inline_keyboard"],
                )[0]
                self.assertEqual(len(buttons), 3)
                self.assertIn("计费", str(fields["text"]))
                for clue in ("The little courtyard", "人物站位冲突", "让出走道", "重新规划", "只修改第 1 镜",
                             "https://drive.google.com/file/d/preview-123/view"):
                    self.assertIn(clue, str(fields["text"]))
                self.assertEqual(fields["link_preview_options"], {"is_disabled": True})
                self.assertNotIn("_recovery", fields)
                self.press_card(g, buttons[0], 712, base)
                self.press_card(g, buttons[0], 711, base + 1)
                self.assertEqual(jobs.count_documents(query), 0)
                if action == "changed":
                    _ = jobs.update_one({"_id": key}, {"$set": {"active": "f" * 16}})
                if action == "altered":
                    _ = jobs.update_one({"_id": key}, {"$set": {"clips": [anchor]}})
                if action == "revoked":
                    _ = jobs.update_one({"_id": key}, {"$set": {"withdrawn": True}})
                if action == "amend":
                    send.return_value = {"message_id": base + 2}
                    self.press_card(g, buttons[1], 711, base)
                    reply = message(711, base + 3, "慢一点")
                    document(reply["message"])["reply_to_message"] = {
                        "message_id": base + 2,
                        "from": {"id": 9857},
                    }
                    send.return_value = {"message_id": base + 4}
                    g.message(reply)
                    self.assertEqual(jobs.count_documents(query), 0)
                    fields = cast(Document, send.call_args.args[1])
                    confirm = cast(
                        list[list[Document]],
                        document(fields["reply_markup"])["inline_keyboard"],
                    )[0][0]
                    self.press_card(g, confirm, 711, base + 4)
                else:
                    self.press_card(
                        g, buttons[2 if action == "abandon" else 0], 711, base
                    )
                self.press_card(g, buttons[0], 711, base)
                if action in ("changed", "revoked", "altered"):
                    self.assertEqual(jobs.count_documents(query), 0)
                else:
                    self.assertEqual(jobs.count_documents(query), 1)
                    expected = {
                        "amend": "CONFIRM 慢一点",
                        "abandon": "abandon",
                        "resume": "CONFIRM",
                        "show": "CONFIRM",
                        "chat": "CONFIRM",
                        "quote": "CONFIRM",
                    }[action]
                    self.assertEqual(
                        (jobs.find_one(query) or {})["args"],
                        f"recover {key} {anchor} {expected}",
                    )
                    if action == "show":
                        _ = jobs.update_one(query, {"$set": {"state": "failed"}})
                        self.press_card(g, buttons[0], 711, base)
                        self.assertEqual(jobs.count_documents(query), 1)
                        send.return_value = {"message_id": base + 3}
                        g.message(message(711, base + 2, "/studio show " + key))
                        card = cast(Document, send.call_args.args[1])
                        fresh = cast(
                            list[list[Document]],
                            document(card["reply_markup"])["inline_keyboard"],
                        )[0]
                        self.press_card(g, fresh[-1], 711, base + 3)
                        self.assertEqual(jobs.count_documents(query), 2)

    def test_only_unpaid_standalone_plans_offer_replanning(self):
        g = self.gateway(9898)
        desk = Desk(g.control(711), "p")
        jobs = self.db.studio_jobs
        with patch.object(g.bot, "call", return_value={"message_id": 57}) as send:
            for command, extra, enabled in (
                ("plan blender rabbit samba", {}, True),
                ("library sequence 2 dance", {}, True),
                ("library serial story rabbit joy", {}, True),
                ("plan internal", {"group": "a" * 16}, False),
                ("plan retake abc", {}, False),
                ("plan images cat", {}, False),
                ("library cut a,b", {}, False),
                ("plan withdrawn", {"withdrawn": True}, False),
            ):
                job = desk.submit(command, command, chat=711, bot=9898)
                _ = jobs.update_one({"_id": job["_id"]}, {"$set": {
                    "state": "failed", "notify": True, "detail": "规划服务中断", **extra,
                }})
                g.send_studio_results()
                card = cast(Document, send.call_args.args[1])
                self.assertEqual("按原要求重新规划" in str(card), enabled)
                if enabled:
                    button = cast(list[list[Document]], document(card["reply_markup"])["inline_keyboard"])[0][0]
                    self.press_card(g, button, 711, 57)
                    self.press_card(g, button, 711, 57)
                    self.assertEqual(jobs.count_documents({"bot": 9898, "args": job["args"]}), 2)
            self.assertEqual(jobs.count_documents({"bot": 9898, "action": "render"}), 0)

    def test_creative_advice_never_renders(self):
        g = self.gateway(9841)
        desk = Desk(g.control(711), "p")
        job = desk.submit("library sequence 2 dance", "creative", chat=711, bot=9841)
        key = str(job["_id"])
        jobs = self.db.studio_jobs
        _ = jobs.update_one({"_id": key}, {"$set": {
            "state": "failed", "creative_decision": True, "suggested_fix": "保留舞步，换个结尾",
            "notify": True, "detail": "请决定",
        }})
        with patch.object(g.bot, "call", return_value={"message_id": 37}) as send:
            g.send_studio_results()
            self.assertIn("按建议重新规划", str(send.call_args))
            for num in (38, 37, 37):
                g.message({"callback_query": {
                    "id": "fix", "data": f"film/{key}/replan",
                    "from": {"id": 711, "is_bot": False},
                    "message": {"message_id": num, "chat": {"id": 711, "type": "private"},
                                "from": {"id": 9841}},
                }})
                self.assertEqual(jobs.count_documents({"bot": 9841}), 1 if num == 38 else 2)
            self.assertEqual(jobs.count_documents({"bot": 9841, "action": "render"}), 0)
            self.assertEqual(jobs.count_documents({"args": {"$regex": "^sequence 2 dance.*换个结尾"}}), 1)

    def test_drive_only_acceptance_and_callbacks(self):
        g = self.gateway(9813)
        desk = Desk(g.control(711), "p")
        job = desk.submit("library cut a,b", "cut", chat=711, bot=9813)
        key = str(job["_id"])
        _ = self.db.studio_jobs.update_one(
            {"_id": key},
            {
                "$set": {
                    "state": "inspect",
                    "notify": True,
                    "review_hash": "proof",
                    "acceptance": True,
                    "preview_ready": True,
                    "preview_folder": "archive",
                    "detail": "等待验收",
                    "text": "https://drive.google.com/drive/folders/archive",
                }
            },
        )
        with patch.object(g.bot, "call", return_value={"message_id": 22}) as send:
            g.send_studio_results()
            self.assertEqual(send.call_args.args[0], "sendMessage")
            fields = cast(Document, send.call_args.args[1])
            self.assertEqual(fields.get("link_preview_options"), {"is_disabled": True})
            buttons = cast(
                list[list[Document]],
                document(fields["reply_markup"])["inline_keyboard"],
            )[0]
            self.assertEqual(
                [b["text"] for b in buttons], ["通过验收", "提出修改", "放弃"]
            )

            def press(i: int, chat: int = 711, number: int = 22):
                g.message(
                    {
                        "callback_query": {
                            "id": "tap",
                            "data": buttons[i]["callback_data"],
                            "from": {"id": chat, "is_bot": False},
                            "message": {
                                "message_id": number,
                                "chat": {"id": chat, "type": "private"},
                                "from": {"id": 9813},
                            },
                        }
                    }
                )

            press(0, 712)
            press(0, 711, 23)
            self.assertEqual(self.db.studio_jobs.count_documents({"bot": 9813}), 1)
            _ = g.control(711).create("other")
            _ = self.db.bot_preferences.update_one(
                {"_id": "9813/711"}, {"$set": {"project": "other"}}
            )
            send.return_value = {"message_id": 26}
            press(1)
            self.assertTrue(any("force_reply" in str(c) for c in send.call_args_list))
            self.assertEqual(self.db.studio_jobs.count_documents({"bot": 9813}), 1)
            press(0)
            press(0)
            press(2)
            self.assertEqual(self.db.studio_jobs.count_documents({"bot": 9813}), 2)
            self.assertIsNotNone(
                self.db.studio_jobs.find_one(
                    {"project_id": "p", "args": "approve " + key + " CONFIRM"}
                )
            )
            self.assertEqual(
                g.chat_preferences(g.control(711), 711, ["other", "p"])[0], "other"
            )
            _ = self.db.studio_jobs.update_one(
                {"_id": key},
                {
                    "$set": {
                        "state": "done",
                        "notify": True,
                        "manual_review": {"outcome": "approve"},
                    }
                },
            )
            press(0)
            self.assertIn(
                "已通过验收",
                string_field(cast(Document, send.call_args.args[1]), "text"),
            )
            self.assertEqual(self.db.studio_jobs.count_documents({"bot": 9813}), 2)
            send.reset_mock()
            g.send_studio_results()
            send.assert_called_once()
            self.assertNotIn("reply_markup", cast(Document, send.call_args.args[1]))

    def test_film_card_checks_live_permissions_and_original_workspace(self):
        g = self.gateway(9815)
        ctl = g.control(711)
        desk = Desk(ctl, "p")
        job = desk.submit("library cut a,b", "cut", chat=711, bot=9815)
        key = string_field(job, "_id")
        _ = self.db.studio_jobs.update_one(
            {"_id": key},
            {
                "$set": {
                    "state": "inspect",
                    "acceptance": True,
                    "preview_ready": True,
                    "review_hash": "proof",
                }
            },
        )
        _ = self.db.bot_preferences.delete_one({"_id": "9815/711"})
        self.assertEqual(g.pending_film(ctl, 711, key).key, desk.key)
        for change in ({"projects": frozenset[str]()}, {"principal": "other"}):
            actor = ctl.actor.model_copy(update=change)
            with patch.object(ctl, "actor", actor), self.assertRaises(PermissionError):
                _ = g.pending_film(ctl, 711, key)
        for field, value in (
            ("workspace", "replaced"),
            ("withdrawn", True),
            ("bot", 9999),
        ):
            _ = self.db.studio_jobs.update_one({"_id": key}, {"$set": {field: value}})
            with self.assertRaises(PermissionError):
                _ = g.pending_film(ctl, 711, key)
            _ = self.db.studio_jobs.update_one(
                {"_id": key}, {"$set": {field: job.get(field)}}
            )
        self.assertFalse(self.db.bot_preferences.find_one({"_id": "9815/711"}))

    def test_film_feedback_is_a_scoped_decision_not_a_new_task(self):
        g = self.gateway(9814)
        desk = Desk(g.control(711), "p")
        row = desk.submit("library cut a,b", "cut", chat=711, bot=9814)
        key = str(row["_id"])
        _ = self.db.studio_jobs.update_one(
            {"_id": key},
            {
                "$set": {
                    "state": "inspect",
                    "acceptance": True,
                    "review_hash": "proof",
                    "preview_ready": True,
                }
            },
        )
        with (
            patch.object(g.bot, "call", return_value={"message_id": 40}),
            patch.object(ModelManager, "decide") as planner,
        ):
            _ = g.deliver(
                f"studio/{key}/feedback/click",
                {"method": "sendMessage", "chat_id": 711, "text": "请回复"},
            )
            _ = g.control(711).create("other")
            _ = self.db.bot_preferences.update_one(
                {"_id": "9814/711"}, {"$set": {"project": "other"}}
            )
            reply = message(711, 41, "结尾收短一秒")
            document(reply["message"])["reply_to_message"] = {
                "message_id": 40,
                "from": {"id": 9814},
            }
            g.message(reply)
            g.message(reply)
            self.assertFalse(g.dialogue_next())
            planner.assert_not_called()
            self.assertEqual(
                self.db.studio_jobs.count_documents(
                    {"project_id": "p", "args": "revise " + key + " 结尾收短一秒"}
                ),
                1,
            )
            self.assertFalse(self.db.studio_jobs.find_one({"bot": 9814, "action": "render"}))
            self.assertEqual(
                g.chat_preferences(g.control(711), 711, ["other", "p"])[0], "other"
            )
