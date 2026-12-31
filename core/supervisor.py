"""One pinned Codex thread on the local shared app server. No model or policy overrides."""

import json
import time
from collections import deque
from pathlib import Path
from uuid import UUID

from pydantic import Field, TypeAdapter
from websockets.exceptions import WebSocketException
from websockets.sync.client import ClientConnection, unix_connect

from core.control import Access, private_file
from core.documents import Document, document, load_document, string_field
from core.team_policy import PolicyModel, digest

ROWS = TypeAdapter(list[Document])


class Binding(PolicyModel):
    bot: int = Field(gt=0, strict=True)
    owner: int = Field(gt=0, strict=True)
    principal: str = Field(min_length=1)
    thread: UUID
    cwd: Path

    def key(self) -> str:
        return digest(self.model_dump(mode="json"))

    def permits(self, access: Access, chat: int) -> bool:
        actor = access.telegram.get(str(chat))
        return bool(self.bot == access.bot_id and chat == self.owner and actor and actor.admin
                    and not actor.service and actor.principal == self.principal)


def binding_for(access_file: Path) -> Binding | None:
    path = access_file.with_name("supervisor.json")
    if not path.exists():
        return None
    binding = Binding.model_validate_json(private_file(path))
    if binding.cwd != Path(__file__).resolve().parents[1]:
        raise ValueError("Supervisor workspace mismatch")
    return binding


class RpcError(ValueError):
    """The daemon refused the operation. Never log the request or server error body."""


class Session:
    def __init__(self, binding: Binding):
        self.binding: Binding = binding
        self.thread: str = str(binding.thread)
        self.seq: int = 0
        self.events: deque[Document] = deque()
        self.ws: ClientConnection = unix_connect(
            str(Path.home() / ".codex/app-server-control/app-server-control.sock"),
            uri="ws://localhost/", open_timeout=5, close_timeout=2, max_size=16 * 1024 * 1024,
        )
        try:
            _ = self.call("initialize", {
                "clientInfo": {"name": "aios_supervisor", "version": "1.0"},
                "capabilities": {"experimentalApi": True},
            })
            self.send({"method": "initialized"})
        except (OSError, ValueError, WebSocketException):
            self.close()
            raise

    def close(self) -> None:
        self.ws.close()

    def send(self, msg: Document) -> None:
        self.ws.send(json.dumps(msg, ensure_ascii=False))

    def call(self, method: str, fields: Document | None = None) -> Document:
        self.seq += 1
        params: Document = {} if method == "initialize" else {"threadId": self.thread}
        params.update(fields or {})
        self.send({"id": self.seq, "method": method, "params": params})
        deadline = time.monotonic() + 45
        while True:
            msg = load_document(self.ws.recv(timeout=max(0.0, deadline - time.monotonic())))
            if "method" in msg:
                self.events.append(msg)
            elif msg.get("id") == self.seq:
                if "error" in msg:
                    raise RpcError(method)
                return document(msg["result"])

    def status(self, *, resume: bool = False) -> str:
        thread = document((self.call("thread/resume", {"excludeTurns": True}) if resume
                           else self.call("thread/read", {"includeTurns": False}))["thread"])
        if (thread["id"] != self.thread or thread["cwd"] != str(self.binding.cwd)
                or thread["ephemeral"] is not False or thread.get("sessionId", self.thread) != self.thread):
            raise RpcError("Thread identity changed")
        return string_field(document(thread["status"]), "type")

    def ready(self) -> bool:
        if self.status() not in ("idle", "notLoaded"):
            return False
        if self.status(resume=True) != "idle":
            return False
        return not self.call("thread/queue/list", {"limit": 1})["data"]

    def start(self, client: str, text: str) -> str:
        reply = self.call("turn/start", {"clientUserMessageId": client, "input": [{"type": "text", "text": text}]})
        return string_field(document(reply["turn"]), "id")

    def interrupt(self, turn: str) -> None:
        _ = self.call("turn/interrupt", {"turnId": turn})

    def answer(self, turn: str, client: str, text: str) -> None:
        _ = self.call("turn/steer", {"expectedTurnId": turn, "clientUserMessageId": client,
                                      "input": [{"type": "text", "text": text}]})

    def event(self, timeout: float) -> Document | None:
        if self.events:
            return self.events.popleft()
        try:
            return load_document(self.ws.recv(timeout=timeout))
        except TimeoutError:
            return None

    def find(self, client: str, turn: str | None) -> Document | None:
        # Never infer ownership from the most recent turn, prompt text or timestamp.
        params: Document = {"limit": 8, "itemsView": "summary", "deferImages": True}
        seen: set[str] = set()
        while True:
            page = self.call("thread/turns/list", params.copy())
            for row in ROWS.validate_python(page["data"]):
                if turn and row["id"] != turn:
                    continue
                users = [i for i in ROWS.validate_python(row["items"]) if i["type"] == "userMessage"]
                if users and users[0].get("clientId") == client:
                    return row
            cursor = page.get("nextCursor")
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                return None
            seen.add(cursor)
            params["cursor"] = cursor


def final_text(turn: Document, answers: tuple[str, ...] = ()) -> str:
    if turn["status"] == "interrupted":
        return "本轮已中止。已完成的操作不会自动撤销。"
    if turn["status"] != "completed":
        return "本轮未完成，请在本机核对。不会自动重跑。"
    items = ROWS.validate_python(turn["items"])
    users = [i for i in items if i["type"] == "userMessage"]
    if not users or any(i.get("clientId") not in answers for i in users[1:]):
        return "同一轮收到多端输入，请在本机查看结果。"
    for item in reversed(items):
        if (item["type"] == "agentMessage" and not item.get("delivery")
                and item.get("phase") in ("final_answer", None) and item.get("text")):
            return string_field(item, "text")
    return "本轮已结束，未找到可转发的最终回答，请在本机查看。"
