"""Private control-plane bridge with a real isolated database and simulated Codex RPC."""

import time
from pathlib import Path
from threading import Event
from typing import cast
from unittest.mock import Mock, patch
from uuid import uuid4

from core.control import Access, Identity
from core.documents import document, string_field
from core.emergency import mark_stopped
from core.supervisor import Binding, Session, final_text
from tests.control_runtime import ManagementFixture
from tests.dispatch_runtime import message
from tools.operations import quarantine_restored_work
from tools.telegram_bot import Bot, Gateway
from tools.telegram_supervisor import LOCAL, Supervisor, pages, question


class SupervisorTests(ManagementFixture):
    def bridge(self) -> tuple[Supervisor, Gateway]:
        ctl = self.control()
        bot = uuid4().int % 1000000000 + 1
        access = Access(tokens={}, bot_id=bot, telegram={
            "711": ctl.actor, "712": Identity(principal="member", projects=frozenset({"p"})),
            "713": Identity(principal="another-admin", admin=True)})
        binding = Binding(bot=bot, owner=711, principal="admin", thread=uuid4(), cwd=Path.cwd())
        auth = self.root / "access.json"
        pin = self.root / "supervisor.json"
        _ = auth.write_text(access.model_dump_json())
        _ = pin.write_text(binding.model_dump_json())
        auth.chmod(0o600)
        pin.chmod(0o600)
        supervisor = Supervisor(self.db, auth, binding)
        gateway = Gateway(self.db, ctl.cfg, ctl.policy, access, Bot("fixture", "http://127.0.0.1"), supervisor)
        return supervisor, gateway

    def test_find_turn_in_second_page_and_detect_repeated_cursor(self):
        session = object.__new__(Session)
        item = {"id": "old", "items": [{"type": "userMessage", "clientId": "mine"}]}
        with patch.object(session, "call", side_effect=[
            {"data": [], "nextCursor": "older"}, {"data": [item], "nextCursor": None}
        ]) as rpc:
            self.assertEqual(session.find("mine", "old"), item)
            self.assertEqual(document(cast(object, rpc.call_args.args[1]))["cursor"], "older")
        with patch.object(session, "call", return_value={"data": [], "nextCursor": "same"}) as rpc:
            self.assertIsNone(session.find("mine", None))
            self.assertEqual(rpc.call_count, 2)

    def test_global_owner_mode_dedup_and_project_isolation(self):
        supervisor, gateway = self.bridge()
        self.assertIn("/sv", gateway.help_text(gateway.control(711), 711))
        for chat in (712, 713):
            self.assertNotIn("/sv", gateway.help_text(gateway.control(chat), chat))
            gateway.message(message(chat, 1, "/sv test"), defer_reply=True)
        for field, value in (("forward_origin", {}), ("via_bot", {}), ("chat", {"type": "group", "id": 711}),
                             ("from", {"id": 712, "is_bot": False})):
            update = message(711, 2, "/sv forged")
            document(update["message"])[field] = value
            gateway.message(update, defer_reply=True)
        self.assertIsNone(supervisor.active())
        gateway.message(message(711, 3, "/sv"))
        self.assertTrue(supervisor.mode())
        text = "请描述一下这个项目是干什么的\n  原样保留"
        gateway.message(message(711, 4, text))
        gateway.message(message(711, 5, "/sv_exit"))
        gateway.message(message(711, 4, text))
        self.assertFalse(supervisor.mode())
        self.assertEqual((supervisor.active() or {})["prompt"], text)
        self.assertEqual(supervisor.rows.count_documents({**supervisor.scope, "status": "SV_QUEUED"}), 1)
        self.assertFalse(self.db.bot_jobs.find_one({"bot_id": gateway.access.bot_id}))
        self.assertFalse(self.db.team_requests.find_one({"project_id": "p"}))
        gateway.message(message(711, 6, "/sv_stop"))
        self.assertTrue(supervisor.cancelled(supervisor.active() or {}))
        gateway.message(message(711, 7, "/sv new"))
        self.assertTrue(supervisor.mode())
        self.assertFalse(supervisor.cancelled(supervisor.rows.find_one({**supervisor.scope, "number": 7}) or {}))

    def test_followup_steers_only_owner_turn_and_survives_replay(self):
        supervisor, gateway = self.bridge()
        gateway.message(message(711, 1, "/sv 做检查"))
        self.assertTrue(Supervisor(self.db, supervisor.file, supervisor.binding).mode())
        steer, event, find = Mock(), Mock(), Mock()
        session = Mock(spec=Session, thread="thread", start=Mock(return_value="ours"),
                       answer=steer, event=event, find=find)
        def events():
            for _ in range(2):
                gateway.message(message(711, 2, "再核实一次"))
            yield None
            steer.assert_called_once()
            turn, client, text = cast(tuple[str, str, str], steer.call_args.args)
            self.assertEqual((turn, text), ("ours", "再核实一次"))
            find.return_value = {"status": "completed", "items": [
                {"type": "userMessage"}, {"type": "userMessage", "clientId": client},
                {"type": "agentMessage", "phase": "final_answer", "text": "checked"}]}
            yield {"method": "turn/completed", "params": {"threadId": "thread", "turn": {"id": "ours"}}}
        event.side_effect = events()
        with patch("tools.telegram_supervisor.time", Mock(wraps=time, monotonic=Mock(side_effect=range(1, 100)))):
            supervisor.dispatch(supervisor.active() or {}, session, Event())
        self.assertIsNone(supervisor.active())
        self.assertIsNotNone(supervisor.rows.find_one({**supervisor.scope, "sv_out.text": "checked"}))
        gateway.message(message(711, 3, "/sv_exit"))
        self.assertFalse(supervisor.mode())

    def test_plain_reply_only_answers_async_question(self):
        supervisor, gateway = self.bridge()
        gateway.message(message(711, 1, "/sv 开始"))
        row = supervisor.active() or {}
        for number, ids in ((2, []), (3, ["1"])):
            _ = supervisor.rows.update_one({"_id": row["_id"]}, {"$set": {
                "status": "SV_RUNNING", "turn": "ours",
                "sv_question": {"ids": ids, "async": bool(ids), "code": "q", "until": 9999999999},
            }})
            gateway.message(message(711, number, "继续"))
            current = supervisor.active() or {}
            if ids:
                self.assertEqual(document(current["sv_answer"])["text"], "继续")
            else:
                self.assertNotIn("sv_answer", current)
        self.assertEqual(supervisor.rows.count_documents({**supervisor.scope, "status": "SV_QUEUED"}), 0)

    def test_revocation_before_send_and_emergency_cancellation(self):
        supervisor, gateway = self.bridge()
        gateway.message(message(711, 1, "/sv hello"))
        row = supervisor.active() or {}
        sender = Mock(return_value="SENT")
        supervisor.file.chmod(0o644)
        supervisor.flush(sender)
        sender.assert_not_called()
        self.assertTrue(supervisor.cancelled(row))
        supervisor.file.chmod(0o600)
        mark_stopped()
        self.assertTrue(supervisor.cancelled(row))
        gateway.message(message(711, 2, "/sv new"))
        self.assertEqual(self.db.bot_commands.count_documents({**supervisor.scope, "status": "SV_QUEUED"}), 1)

    def test_waits_for_other_client_and_recovers_start_without_resending(self):
        supervisor, gateway = self.bridge()
        gateway.message(message(711, 1, "/sv hello"))
        row = supervisor.active() or {}
        ready = Mock(return_value=False)
        start, interrupt, find = Mock(), Mock(), Mock()
        session = Mock(spec=Session, ready=ready, start=start, interrupt=interrupt, find=find)
        supervisor.dispatch(row, session, Mock(spec=Event))
        start.assert_not_called()
        interrupt.assert_not_called()
        ready.return_value = True
        start.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            supervisor.dispatch(row, session, Event())
        pending = supervisor.active() or {}
        self.assertEqual(pending["status"], "SV_STARTING")
        find.return_value = {"status": "completed", "items": [
            {"type": "userMessage"}, {"type": "agentMessage", "phase": "commentary", "text": "progress"},
            {"type": "agentMessage", "phase": "final_answer", "text": "answer"}]}
        supervisor.dispatch(pending, session, Event())
        start.assert_called_once()
        find.assert_called_with(row["client"], None)
        self.assertIsNone(supervisor.active())
        with patch.object(gateway.bot, "call", return_value={"message_id": 99}) as send:
            supervisor.flush(gateway.deliver)
            supervisor.flush(gateway.deliver)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args.args[1]["text"], "answer")
            self.assertEqual(send.call_args.args[1]["chat_id"], 711)
        self.assertNotIn("prompt", supervisor.rows.find_one({"_id": row["_id"]}) or {})

    def test_approval_scoped_to_current_request_and_interrupt_only_own_turn(self):
        supervisor, gateway = self.bridge()
        gateway.message(message(711, 1, "/sv hello"))
        row = supervisor.active() or {}
        send, interrupt, event = Mock(), Mock(), Mock()
        session = Mock(spec=Session, thread="test", start=Mock(return_value="ours"),
                       find=Mock(return_value={"status": "interrupted"}), send=send, interrupt=interrupt, event=event)
        params = {"threadId": "test", "turnId": "ours", "cwd": "/repo", "command": "pwd"}
        request = {"method": "item/commandExecution/requestApproval", "id": 7, "params": params}
        def events():
            yield {**request, "params": {**params, "turnId": "local"}}
            self.assertNotIn("sv_question", supervisor.active() or {})
            yield request
            code = string_field(document((supervisor.active() or {})["sv_question"]), "code")
            gateway.message(message(712, 2, "/sv_approve " + code), defer_reply=True)
            gateway.message(message(711, 3, "/sv_approve invalid"))
            self.assertNotIn("sv_answer", supervisor.active() or {})
            gateway.message(message(711, 4, "/sv_reject " + code))
            gateway.message(message(711, 5, "/sv_approve " + code))
            yield None
            send.assert_called_once_with({"id": 7, "result": {"decision": "decline"}})
            gateway.message(message(711, 6, "/sv_stop"))
            yield None
            yield {"method": "turn/completed", "params": {"threadId": "test", "turn": {"id": "ours"}}}
        event.side_effect = events()
        with patch("tools.telegram_supervisor.time", Mock(wraps=time, monotonic=Mock(side_effect=range(1, 100)))):
            supervisor.dispatch(row, session, Event())
        interrupt.assert_called_once_with("ours")
        self.assertIsNone(supervisor.active())

    def test_question_ids_and_restore(self):
        supervisor, gateway = self.bridge()
        gateway.message(message(711, 1, "/sv"))
        gateway.message(message(711, 2, "run"))
        row = supervisor.active() or {}
        _ = supervisor.rows.update_one({"_id": row["_id"]}, {"$set": {"status": "SV_RUNNING",
            "sv_question": {"ids": ["a", "b"], "code": "xyz", "until": 9999999999}}})
        gateway.message(message(711, 3, "/sv_approve xyz"))
        self.assertNotIn("sv_answer", supervisor.active() or {})
        gateway.message(message(711, 4, "/sv_answer xyz first\nsecond"))
        self.assertEqual((supervisor.active() or {})["sv_answer"], {"answers": {"a": {"answers": ["first"]}, "b": {"answers": ["second"]}}})
        quarantine_restored_work(self.db)
        self.assertIsNone(supervisor.active())
        self.assertFalse(supervisor.mode())
        self.assertNotIn("sv_out", supervisor.rows.find_one({"_id": row["_id"]}) or {})

    def test_async_answer_is_bound_to_the_asking_turn(self):
        supervisor, gateway = self.bridge()
        gateway.message(message(711, 1, "/sv plan"))
        row = supervisor.active() or {}
        steer, event, find = Mock(), Mock(), Mock()
        session = Mock(spec=Session, thread="thread", start=Mock(return_value="ours"),
                       answer=steer, event=event, find=find)

        def events():
            yield {"method": "item/completed", "params": {"threadId": "thread", "turnId": "ours",
                   "item": {"type": "agentMessage", "delivery": "async", "text": "请选择",
                            "questions": [{"title": "颜色", "options": ["蓝", "白"]}]}}}
            code = string_field(document((supervisor.active() or {})["sv_question"]), "code")
            gateway.message(message(711, 2, "/sv_answer " + code + " 蓝"))
            yield None
            steer.assert_called_once()
            turn, client, text = cast(tuple[str, str, str], steer.call_args.args)
            self.assertEqual((turn, text), ("ours", "蓝"))
            find.return_value = {"status": "completed", "items": [
                {"type": "userMessage"}, {"type": "userMessage", "clientId": client},
                {"type": "agentMessage", "phase": "final_answer", "text": "blue"}]}
            yield {"method": "turn/completed", "params": {"threadId": "thread", "turn": {"id": "ours"}}}

        event.side_effect = events()
        with patch("tools.telegram_supervisor.time", Mock(wraps=time, monotonic=Mock(side_effect=range(1, 100)))):
            supervisor.dispatch(row, session, Event())
        self.assertIsNotNone(supervisor.rows.find_one({**supervisor.scope, "sv_out.text": "blue"}))

    def test_async_reply_survives_restart_without_replaying_rpc(self):
        supervisor, gateway = self.bridge()
        gateway.message(message(711, 1, "/sv plan"))
        row = supervisor.active() or {}
        _ = supervisor.rows.update_one({"_id":row["_id"]}, {"$set":{
            "status":"SV_RUNNING", "turn":"ours",
            "sv_question":{"code":"blue", "async":True, "ids":["1"], "until":9999999999},
        }})
        gateway.message(message(711, 2, "先用浅蓝\n再改成深蓝"))
        answer = Mock(side_effect=TimeoutError)
        session = Mock(spec=Session, thread="thread", answer=answer,
                       find=Mock(return_value={"id":"ours","status":"inProgress"}),
                       event=Mock(side_effect=InterruptedError))
        with self.assertRaises(TimeoutError):
            supervisor.dispatch(supervisor.active() or {}, session, Event())
        answer.assert_called_once()
        self.assertNotIn("sv_answer", supervisor.active() or {})
        with self.assertRaises(InterruptedError):
            supervisor.dispatch(supervisor.active() or {}, session, Event())
        answer.assert_called_once()

    def test_only_correlated_turns_and_nonsecret_questions(self):
        binding = Binding(bot=1, owner=1, principal="admin", thread=uuid4(), cwd=Path.cwd())
        with patch("core.supervisor.unix_connect", return_value=Mock(recv=Mock(return_value='{"id":1,"result":{}}'))):
            session = Session(binding)
        other = {"id": "other", "items": [{"type": "userMessage", "clientId": "other"}]}
        own = {"id": "ours", "items": [{"type": "userMessage", "clientId": "match"}]}
        with patch.object(session, "call", return_value={"data": [other, own]}):
            self.assertEqual(session.find("match", None), own)
            self.assertIsNone(session.find("match", "other"))
        self.assertNotIn("sensitive", final_text({"status": "completed", "items": [
            {"type": "userMessage"}, {"type": "userMessage"}, {"type": "agentMessage", "text": "sensitive"}]}))
        self.assertEqual(question("item/tool/requestUserInput", {"questions": [{"isSecret": True}]}, "x")[0], LOCAL)
        self.assertEqual(question("item/permissions/requestApproval", {}, "x")[0], LOCAL)
        self.assertTrue(all(len(string_field(p, "text").encode("utf-16-le")) <= 8192 for p in pages("🐈" * 11111)))
