"""Owner-only Telegram bridge. The shared Codex daemon owns the conversation."""

import time
from collections.abc import Callable
from contextlib import closing, suppress
from pathlib import Path
from threading import Event
from uuid import uuid4

from pydantic import TypeAdapter
from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError
from websockets.exceptions import WebSocketException

from core.control import Access, private_file
from core.documents import Document, document, is_document, is_string_list, string_field
from core.emergency import action_window, check_running, epoch, stopped
from core.supervisor import ROWS, Binding, Session, binding_for, final_text

HELP = (
    "全局 Supervisor（仅绑定的超级用户）\n"
    "/sv 或 /sv <内容> 进入持续对话，工作中可直接追加文字\n"
    "/sv_status 查看状态，/sv_stop 停止本入口正在执行和排队的请求\n"
    "/sv_exit 退出持续对话，已提交的工作继续运行。"
)
ACTIVE = ("SV_QUEUED", "SV_STARTING", "SV_RUNNING")
UNCERTAIN = "执行回执不完整，请在本机核对本轮结果。为避免重复操作，不会自动重发。"
LOCAL = "这项请求需要在本机 Codex 处理。可用 /sv_stop 停止本轮。"


def pages(text: str) -> list[Document]:
    result: list[Document] = []
    while text:
        # Each Unicode code point occupies at most two Telegram UTF-16 units.
        limit = 3800 if text[:3800].isascii() else 1900
        at = text.rfind("\n", 0, limit) if len(text) > limit else len(text)
        if at <= limit // 2:
            at = limit
        chunk, text = text[:at], text[at:].lstrip("\n")
        if chunk.strip():
            result.append({"key": uuid4().hex, "text": chunk})
    return result


def question(method: str, params: Document, nonce: str) -> tuple[str, list[str]]:
    if method == "async":
        lines = [str(params.get("text") or "")]
        ids: list[str] = []
        for q in ROWS.validate_python(params["questions"]):
            ids.append(str(len(ids) + 1))
            lines.append(string_field(q, "title"))
            lines.extend(f"• {s}" for s in TypeAdapter(list[str]).validate_python(q.get("options") or []))
        lines.append(f"可直接回复文字，或用 /sv_answer {nonce} 答案。多题按顺序每行一个答案。")
        return "\n".join(lines), ids
    if method == "item/tool/requestUserInput":
        questions = ROWS.validate_python(params["questions"])
        if not questions or any(q.get("isSecret") for q in questions):
            return LOCAL, []
        lines: list[str] = []
        ids = []
        for q in questions:
            ids.append(string_field(q, "id"))
            lines.append(string_field(q, "question"))
            for opt in ROWS.validate_python(q.get("options") or []):
                lines.append(f"• {opt['label']}  {opt.get('description', '')}")
        lines.append(f"回复 /sv_answer {nonce} 答案，多题按顺序每行一个答案。")
        return "\n".join(lines), ids
    if (method == "item/commandExecution/requestApproval" and params.get("command") and params.get("cwd")
            and not params.get("additionalPermissions") and not params.get("networkApprovalContext")):
        options = params.get("availableDecisions")
        command = string_field(params, "command")
        if (options is None or (isinstance(options, list) and "accept" in options and "decline" in options)) and (
                len(command) <= 1200 and all(c.isprintable() for c in command)):
            body = (f"单次命令审批\n目录 {params['cwd']}\n原因 {params.get('reason') or '未提供'}\n"
                    f"命令 {command}\n允许一次 /sv_approve {nonce}\n拒绝 /sv_reject {nonce}")
            if len(body) <= 1850:
                return body, []
    return LOCAL, []


class Supervisor:
    def __init__(self, db: Database[Document], access_file: Path, binding: Binding):
        self.rows: Collection[Document] = db.bot_commands
        self.file: Path = access_file
        self.binding: Binding = binding
        self.scope: Document = {"sv": binding.key(), "bot_id": binding.bot, "chat": binding.owner,
                                "principal": binding.principal}
        _ = self.rows.create_index([("sv", 1), ("number", -1)], partialFilterExpression={"sv": {"$exists": True}}, name="supervisor_chat")
        self.state: str = "空闲"

    def enabled(self) -> bool:
        try:
            access = Access.model_validate_json(private_file(self.file))
            return self.binding.permits(access, self.binding.owner) and binding_for(self.file) == self.binding
        except (ValueError, OSError):
            return False

    def mode(self) -> bool:
        row = self.rows.find_one({**self.scope, "sv_mode": {"$exists": True}}, {"sv_mode": 1}, sort=[("number", -1)])
        return bool(row and row["sv_mode"])

    def active(self) -> Document | None:
        return self.rows.find_one({**self.scope, "status": {"$in": list(ACTIVE)}}, sort=[("number", 1)])

    def route(self, msg: Document, chat: int, number: int, access: Access) -> bool:
        if not self.binding.permits(access, chat):
            return False
        source = f"{self.binding.bot}/{chat}/{number}"
        raw = string_field(msg, "text")
        parts = raw.strip().split(maxsplit=1)
        cmd = parts[0].lower()
        args = parts[1] if len(parts) > 1 else ""
        if self.rows.find_one({"_id": source, "sv": {"$exists": True}}, {"_id": 1}):
            return True
        mode = self.mode()
        if not (cmd == "/sv" or cmd.startswith("/sv_")):
            if not mode or cmd.startswith("/"):
                return False
            cmd, args = "/sv", raw
        if not self.enabled():
            return True
        fields: Document = {"_id": source, **self.scope, "number": number, "command": cmd,
                            "status": "SV_DONE", "epoch": epoch()}
        if any(k in msg for k in ("forward_origin", "forward_from", "forward_date", "forward_sender_name", "is_automatic_forward")):
            reply = "Supervisor 仅接受本人直接发送的文字。"
        elif cmd == "/sv" and not args:
            fields["sv_mode"] = True
            reply = "已进入全局 Supervisor，普通文字将续接本机 Codex 对话。发送 /sv_exit 退出。"
        elif cmd == "/sv_exit":
            fields["sv_mode"] = False
            reply = "已退出 Supervisor，恢复项目对话。已提交的工作继续运行。"
        elif cmd == "/sv_status":
            count = self.rows.count_documents({**self.scope, "status": {"$in": list(ACTIVE)}})
            state = self.state if count else "本入口空闲"
            reply = f"Supervisor · {'持续对话' if mode else '项目模式'} · {state}\n未结束的请求 {count} 条。"
        elif cmd == "/sv_stop" and not args:
            fields["sv_stop"] = True
            reply = "已请求停止本入口此前提交的工作。不会停止本机单独发起的任务。"
        elif cmd in ("/sv_approve", "/sv_reject", "/sv_answer"):
            reply = self.answer(args, cmd, number)
        elif cmd == "/sv":
            active = self.active()
            fields["sv_mode"] = True
            if stopped():
                reply = "控制器已急停，未提交。"
            elif active and active.get("sv_question"):
                pending = document(active["sv_question"])
                if pending.get("async") and pending.get("ids"):
                    reply = self.answer(f"{pending['code']} {args}", "/sv_answer", number)
                else:
                    reply = "当前需要带编号的答复或审批。普通文字未提交，请使用问题下方的命令。"
            else:
                fields.update(status="SV_QUEUED", prompt=args, client=uuid4().hex, created=time.time())
                if active and active["status"] == "SV_RUNNING" and not self.cancelled(active):
                    fields["sv_follow"] = active["_id"]
                    reply = "已收到补充。会尝试追加到本轮，若本轮已经结束则排到下一轮。"
                else:
                    reply = "Supervisor 已接收。当前对话忙时会排队，完成后在这里回复。"
            if not mode:
                reply += "\n已进入持续对话，直接发文字即可。用 /sv_exit 回到项目。"
        else:
            reply = HELP
        with suppress(DuplicateKeyError):
            _ = self.rows.insert_one({**fields, "sv_out": pages(reply)})
        return True

    def answer(self, args: str, cmd: str, number: int) -> str:
        parts = args.split(maxsplit=1)
        if not parts:
            return "请使用本轮提问附带的编号。"
        row = self.rows.find_one({**self.scope, "status": "SV_RUNNING", "sv_question.code": parts[0]})
        if not row:
            return "该确认已失效或不属于当前请求。"
        pending = document(row["sv_question"])
        ids = pending["ids"]
        result: Document
        if is_string_list(ids) and ids and cmd == "/sv_answer" and len(parts) == 2:
            values = parts[1].splitlines()
            if not (pending.get("async") and len(ids) == 1) and (
                len(values) != len(ids) or not all(v.strip() for v in values)
            ):
                return "请按题目顺序每行填写一个答案。"
            if pending.get("async"):
                result = {"text": parts[1], "client": uuid4().hex}
            else:
                result = {"answers": {k: {"answers": [v]} for k, v in zip(ids, values, strict=True)}}
        elif not ids and cmd in ("/sv_approve", "/sv_reject") and len(parts) == 1:
            result = {"decision": "accept" if cmd == "/sv_approve" else "decline"}
        else:
            return "命令与当前请求不匹配。"
        match = self.rows.update_one(
            {"_id": row["_id"], "sv_question.code": parts[0], "sv_question.until": {"$gt": time.time()},
             "sv_answer": {"$exists": False}, "number": {"$lt": number}, "epoch": epoch()},
            {"$set": {"sv_answer": result}},
        )
        return "已收到本次答复。" if match.matched_count else "确认已处理或已失效。"

    def flush(self, deliver: Callable[[str, Document], str]) -> None:
        for _ in range(6):
            row = self.rows.find_one({**self.scope, "sv_out.0": {"$exists": True}}, sort=[("number", 1)])
            if not row or not self.enabled():
                return
            page = ROWS.validate_python(row["sv_out"])[0]
            status = deliver("sv/" + string_field(page, "key"), {
                "method": "sendMessage", "chat_id": self.binding.owner, "text": page["text"],
                "protect_content": True, "link_preview_options": {"is_disabled": True},
                "reply_parameters": {"message_id": row["number"], "allow_sending_without_reply": True},
            })
            if status in ("RETRY", "SENDING"):
                return
            _ = self.rows.update_one({"_id": row["_id"], "sv_out.0.key": page["key"]},
                                     {"$pop": {"sv_out": -1}, "$set": {"sv_delivery": status}})

    def note(self, row: Document, text: str, **fields: object) -> None:
        update: Document = {"$push": {"sv_out": {"$each": pages(text)}}}
        if fields:
            update["$set"] = fields
        _ = self.rows.update_one({"_id": row["_id"], **self.scope}, update)

    def finish(self, row: Document, text: str) -> None:
        _ = self.rows.update_one({"_id": row["_id"], **self.scope}, {
            "$set": {"status": "SV_DONE"}, "$unset": {"sv_question": "", "sv_answer": "", "prompt": ""},
            "$push": {"sv_out": {"$each": pages(text)}},
        })
        self.state = "空闲"

    def complete(self, row: Document, saved: Document) -> None:
        current = self.rows.find_one({"_id": row["_id"]}, {"sv_steers": 1}) or {}
        answers = TypeAdapter(tuple[str, ...]).validate_python(current.get("sv_steers", []))
        self.finish(row, final_text(saved, answers))

    def cancelled(self, row: Document) -> bool:
        return (stopped() or row.get("epoch") != epoch() or not self.enabled()
                or self.rows.find_one({**self.scope, "sv_stop": True, "number": {"$gt": row["number"]}}, {"_id": 1}) is not None)

    def run(self, finished: Event) -> None:
        while not finished.is_set():
            row = self.active()
            if not row:
                _ = finished.wait(1)
                continue
            try:
                if row["status"] == "SV_QUEUED":
                    if self.cancelled(row):
                        self.finish(row, "已取消，未交给 Codex。")
                        continue
                    check_running()
                with closing(Session(self.binding)) as session:
                    self.dispatch(row, session, finished)
            except (WebSocketException, OSError, ValueError, KeyError, TypeError):
                self.state = "共享会话暂时不可用，等待恢复"
                if not row.get("offline"):
                    self.note(row, "暂时无法核对本机 Codex 会话，正在等待恢复。可用 /sv_stop 取消。", offline=True)
                _ = finished.wait(5)

    def dispatch(self, row: Document, session: Session, finished: Event) -> None:
        query = {"_id": row["_id"], **self.scope}
        client = string_field(row, "client")
        if row["status"] == "SV_QUEUED":
            if not session.ready():
                self.state = "等待本机对话空闲"
                _ = finished.wait(3)
                return
            with action_window():
                if self.cancelled(row) or finished.is_set():
                    return
                # Ambiguous loss of the turn/start response must never trigger another submit.
                if not self.rows.update_one({**query, "status": "SV_QUEUED"},
                                            {"$set": {"status": "SV_STARTING"}}).matched_count:
                    return
                turn = session.start(client, string_field(row, "prompt"))
            self.note(row, "Supervisor 已开始处理。", status="SV_RUNNING", turn=turn)
        else:
            # Reattach only to the turn whose first message carries our unique submission ID.
            _ = session.status()
            saved = session.find(client, string_field(row, "turn") if "turn" in row else None)
            if saved is None:
                self.finish(row, UNCERTAIN)
                return
            if saved["status"] != "inProgress":
                self.complete(row, saved)
                return
            turn = string_field(saved, "id")
            updates: Document = {"$set": {"status": "SV_RUNNING", "turn": turn}}
            # RPC approval IDs belong to the lost socket. Text questions belong
            # to the verified turn and can still receive their answer.
            pending = row.get("sv_question")
            if not is_document(pending) or not pending.get("async"):
                updates["$unset"] = {"sv_question": "", "sv_answer": ""}
            _ = self.rows.update_one(query, updates)
            _ = session.status(resume=True)
        self.watch(row, session, turn, finished)

    def steer_next(self, row: Document, session: Session, turn: str) -> None:
        # Never attach a message to a turn started by a different client.
        follow = self.rows.find_one(
            {**self.scope, "status": "SV_QUEUED", "number": {"$gt": row["number"]}},
            sort=[("number", 1)],
        )
        if not follow or follow.get("sv_follow") != row["_id"]:
            return
        client = string_field(follow, "client")
        with action_window():
            if self.cancelled(row) or self.cancelled(follow):
                return
            # Claim before the RPC. A lost response must not start another turn.
            if not self.rows.update_one(
                {"_id": follow["_id"], "status": "SV_QUEUED", "client": client},
                {"$set": {"status": "SV_DONE"}, "$unset": {"prompt": ""}},
            ).matched_count:
                return
            _ = self.rows.update_one({"_id": row["_id"]}, {"$addToSet": {"sv_steers": client}})
            try:
                session.answer(turn, client, string_field(follow, "prompt"))
            except (OSError, ValueError, WebSocketException):
                self.note(follow, "无法确认补充文字是否进入本轮。请核对本机会话，未自动重发。")
                raise

    def watch(self, row: Document, session: Session, turn: str, finished: Event) -> None:
        self.state = "执行中"
        interrupted = False
        check_at = 0.0
        pending = row.get("sv_question")
        request: object = pending.get("code") if is_document(pending) and pending.get("async") else None
        if request is not None:
            self.state = "等待答复"
        query = {"_id": row["_id"], **self.scope, "status": "SV_RUNNING", "turn": turn}
        heartbeat = time.monotonic() + 10
        while not finished.is_set():
            now = time.monotonic()
            if now >= check_at:
                check_at = now + 0.8
                if not interrupted and self.cancelled(row):
                    session.interrupt(turn)
                    interrupted = True
                    self.state = "停止中"
                if request is None and not interrupted:
                    self.steer_next(row, session, turn)
                elif request is not None and not interrupted:
                    current = self.rows.find_one(query, {"sv_answer": 1, "sv_question": 1}) or {}
                    if "sv_answer" in current:
                        with action_window():
                            if not self.cancelled(row):
                                result = document(current["sv_answer"])
                                if document(current["sv_question"]).get("async"):
                                    client = string_field(result, "client")
                                    claimed = self.rows.update_one(
                                        {**query, "sv_answer.client": client},
                                        {"$addToSet": {"sv_steers": client},
                                         "$unset": {"sv_question": "", "sv_answer": ""}},
                                    )
                                    if claimed.matched_count:
                                        try:
                                            session.answer(turn, client, string_field(result, "text"))
                                        except (OSError, ValueError, WebSocketException):
                                            self.note(row, "无法确认答复是否进入本轮。请核对本机会话，未自动重发。")
                                            raise
                                else:
                                    session.send({"id": request, "result": result})
                        _ = self.rows.update_one(query, {"$unset": {"sv_question": "", "sv_answer": ""}})
                        request = None
                        self.state = "执行中"
                    elif "sv_question" in current and float(str(document(current["sv_question"])["until"])) <= time.time():
                        session.interrupt(turn)
                        interrupted = True
                        self.state = "确认超时，停止中"
                if now >= heartbeat:
                    heartbeat = now + 10
                    if session.status() != "active":
                        break
            event = session.event(0.5)
            if not event:
                continue
            params = document(event.get("params", {}))
            if params.get("threadId") != session.thread:
                continue
            method = event.get("method")
            if method == "turn/completed" and document(params["turn"])["id"] == turn:
                break
            if method == "serverRequest/resolved" and request is not None and params.get("requestId") == request:
                _ = self.rows.update_one(query, {"$unset": {"sv_question": "", "sv_answer": ""}})
                request = None
                self.state = "执行中"
            if params.get("turnId") != turn or interrupted:
                continue
            item = params.get("item")
            if (method == "item/completed" and is_document(item) and item.get("type") == "agentMessage"
                    and item.get("delivery") == "async"):
                if not item.get("questions"):
                    if item.get("text"):
                        self.note(row, string_field(item, "text"))
                    continue
                method, params = "async", item
            elif "id" not in event:
                continue
            code = uuid4().hex[:12]
            body, ids = question(str(method), params, code)
            if body == LOCAL or request is not None:
                self.note(row, LOCAL)
                continue
            request = event.get("id", code)
            self.state = "等待答复"
            self.note(row, body + "\n编号 15 分钟内有效。", sv_question={
                "code": code, "until": time.time() + 900, "ids": ids, "async": method == "async",
            })
        if finished.is_set():
            return
        saved = session.find(string_field(row, "client"), turn)
        if saved and saved["status"] == "inProgress":
            return
        if saved:
            self.complete(row, saved)
        else:
            self.finish(row, UNCERTAIN)
