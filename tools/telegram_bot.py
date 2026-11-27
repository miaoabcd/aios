"""Private-chat Bot API polling, request deduplication and verified reply delivery."""

import base64
import hashlib
import json
import os
import time
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pydantic import TypeAdapter
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from core.control import Access, Control, private_file
from core.controller_config import Config
from core.documents import Document, document, is_document, load_document, string_field
from core.locks import locked
from core.team_policy import Management, Role, TeamRequest
from tools.local_tasks import Arguments, execute
from tools.telegram_ingress import TelegramRoutes, receive_update
from tools.telegram_reply import build_reply
from workflows.verification import RecoveryError


class Bot:
    def __init__(self, token: str, origin: str = "https://api.telegram.org"):
        u = urlsplit(origin)
        if origin != "https://api.telegram.org" and not (
            u.scheme == "http"
            and u.hostname in ("127.0.0.1", "::1")
            and not u.username
            and not u.password
            and not u.path
            and not u.query
            and not u.fragment
        ):
            raise ValueError("Expected official Bot API or loopback fixture")
        self.base: str = origin + "/bot" + token + "/"

    def call(self, method: str, fields: Document) -> object:
        params = dict(fields)
        try:
            with httpx.Client(
                timeout=35, trust_env=False, follow_redirects=False
            ) as client:
                if method == "sendPhoto":
                    image = base64.b64decode(
                        string_field(params, "photo"), validate=True
                    )
                    del params["photo"]
                    response = client.post(
                        self.base + method,
                        data={
                            k: json.dumps(v) if not isinstance(v, str) else v
                            for k, v in params.items()
                        },
                        files={"photo": ("desktop.png", image, "image/png")},
                    )
                elif method == "sendDocument":
                    attachment = document(params.pop("document"))
                    response = client.post(
                        self.base + method,
                        data={
                            k: json.dumps(v, ensure_ascii=False)
                            if not isinstance(v, str)
                            else v
                            for k, v in params.items()
                        },
                        files={
                            "document": (
                                string_field(attachment, "filename"),
                                string_field(attachment, "content").encode(),
                                "application/json",
                            )
                        },
                    )
                else:
                    response = client.post(self.base + method, json=params)
                if response.status_code != 200:
                    raise ValueError("Bot API refused the request")
                data = load_document(response.content)
                if data.get("ok") is not True:
                    raise ValueError("Bot API reported failure")
                return data["result"]
        except httpx.HTTPError:
            raise ValueError("Bot transport unavailable") from None


class Gateway:
    def __init__(
        self,
        db: Database[Document],
        cfg: Config,
        policy: Management,
        access: Access,
        bot: Bot,
    ):
        self.db: Database[Document] = db
        self.cfg: Config = cfg
        self.policy: Management = policy
        self.access: Access = access
        self.bot: Bot = bot

    def deliver(self, key: str, payload: Document) -> str:
        # Telegram has no idempotency header. Uncertain deliveries stay on the ledger.
        ident = f"{self.access.bot_id}/{key}"
        try:
            _ = self.db.bot_deliveries.insert_one(
                {"_id": ident, "status": "SENDING", "chat_id": payload["chat_id"]}
            )
        except DuplicateKeyError:
            row = self.db.bot_deliveries.find_one({"_id": ident}, {"status": 1})
            return string_field(row, "status") if row else "UNKNOWN"
        fields = dict(payload)
        method = string_field(fields, "method")
        del fields["method"]
        try:
            result = self.bot.call(method, fields)
        except ValueError:
            _ = self.db.bot_deliveries.update_one(
                {"_id": ident}, {"$set": {"status": "UNKNOWN"}}
            )
            return "UNKNOWN"
        _ = self.db.bot_deliveries.update_one(
            {"_id": ident},
            {
                "$set": {
                    "status": "SENT",
                    "message_id": document(result).get("message_id")
                    if is_document(result)
                    else None,
                }
            },
        )

        return "SENT"

    def control(self, chat: int) -> Control:
        actor = self.access.telegram.get(str(chat))
        if actor is None or actor.service:
            raise PermissionError("Private chat unavailable")
        return Control(self.db, self.cfg, self.policy, actor)

    def message(self, update: Document) -> None:
        raw = update.get("message")
        if not is_document(raw):
            return
        msg = document(raw)
        sender = document(msg.get("from", {}))
        room = document(msg.get("chat", {}))
        chat = room.get("id")
        number = msg.get("message_id")
        if (
            type(chat) is not int
            or type(number) is not int
            or chat <= 0
            or number <= 0
            or sender.get("id") != chat
            or sender.get("is_bot") is not False
            or room.get("type") != "private"
            or {"sender_chat", "business_connection_id", "via_bot"} & msg.keys()
            or str(chat) not in self.access.telegram
        ):
            return
        control = self.control(chat)
        text = msg.get("text")
        if not isinstance(text, str) or not text.strip():
            return
        source = f"{self.access.bot_id}/{chat}/{number}"
        signature = hashlib.sha256(text.encode()).hexdigest()
        prefs = (
            self.db.bot_preferences.find_one({"_id": f"{self.access.bot_id}/{chat}"})
            or {}
        )
        projects = control.projects()
        project = str(prefs.get("project", projects[0] if projects else ""))
        parts = text.strip().split(maxsplit=1)
        cmd, args = parts[0], parts[1].strip() if len(parts) > 1 else ""
        address: Document = {
            "chat_id": chat,
            "reply_parameters": {"message_id": number},
        }
        try:
            _ = self.db.bot_commands.insert_one(
                {
                    "_id": source,
                    "hash": signature,
                    "status": "STARTED",
                    "project": project,
                    "prefs": prefs,
                }
            )
        except DuplicateKeyError:
            row = self.db.bot_commands.find_one({"_id": source, "hash": signature})
            if not row:
                return
            if row["status"] == "PREPARED":
                _ = self.deliver(source, document(row["reply"]))
                return
            if cmd.startswith("/") and cmd != "/fix":
                reply = {
                    **address,
                    "method": "sendMessage",
                    "text": "此指令已被领取。请通过状态或审批记录核对执行结果。",
                }
                _ = self.deliver(source, reply)
                return
            project = string_field(row, "project")
            prefs = document(row["prefs"])
        try:
            result = self.command(
                control, chat, number, project, prefs, cmd, args, update
            )
            body = (
                result
                if isinstance(result, str)
                else json.dumps(result, ensure_ascii=False, default=str, indent=2)
            )
            if cmd == "/screenshot" and isinstance(result, str):
                reply = {**address, "method": "sendPhoto", "photo": result}
            elif len(body) > 3500:
                reply = {
                    **address,
                    "method": "sendDocument",
                    "caption": cmd,
                    "document": {"filename": "details.json", "content": body},
                }
            else:
                reply = {**address, "method": "sendMessage", "text": body}
        except (ValueError, PermissionError, KeyError):
            reply = {
                **address,
                "method": "sendMessage",
                "text": "请求未获受理，请核对权限、项目和当前状态。",
            }
        _ = self.db.bot_commands.update_one(
            {"_id": source}, {"$set": {"status": "PREPARED", "reply": reply}}
        )
        _ = self.deliver(source, reply)
        if cmd == "/fix" or not cmd.startswith("/"):
            _ = self.deliver(
                f"draft/{chat}/{number}",
                {
                    "method": "sendMessageDraft",
                    "chat_id": chat,
                    "draft_id": number,
                    "text": "正在核对任务状态。",
                },
            )

    def command(
        self,
        ctl: Control,
        chat: int,
        number: int,
        project: str,
        prefs: Document,
        cmd: str,
        args: str,
        update: Document,
    ) -> object:
        pref = {"_id": f"{self.access.bot_id}/{chat}"}
        if cmd == "/projects":
            return ctl.projects()
        if cmd == "/new":
            return ctl.create(args)
        if cmd == "/use":
            _ = ctl.config(args)
            _ = self.db.bot_preferences.update_one(
                pref,
                {"$set": {"project": args}, "$unset": {"resource": ""}},
                upsert=True,
            )
            return {"project": args}
        if cmd == "/stopall":
            return ctl.stop()
        scope = ctl.scope(project)
        request = f"tg-{self.access.bot_id}-{chat}-{number}"
        if cmd == "/resource":
            choices = ctl.config(project).project_tools.get(project, {})
            if not args:
                return {"resources": sorted(choices)}
            if args != "auto" and args not in choices:
                raise ValueError("Resource not registered")
            _ = self.db.bot_preferences.update_one(
                pref,
                {"$set": {"resource": None if args == "auto" else args}},
                upsert=True,
            )
            return {"resource": args}
        if cmd in ("/mode", "/agent"):
            if cmd == "/mode" and args not in (
                "single",
                "pipeline",
                "parallel",
                "debate",
                "review_repair",
            ):
                raise ValueError("Unknown mode")
            if cmd == "/agent":
                name, _, position = args.partition(" ")
                if name not in ctl.policy.agents:
                    raise ValueError("Unknown agent")
                role = TypeAdapter(Role).validate_python(position) if position else None
                if role and role not in ctl.policy.agents[name].roles:
                    raise ValueError("Role unavailable")
                _ = self.db.bot_preferences.update_one(
                    pref, {"$set": {"agent": name, "agent_role": role}}, upsert=True
                )
                return {"agent": name, "role": role or "auto"}
            _ = self.db.bot_preferences.update_one(
                pref, {"$set": {cmd[1:]: args}}, upsert=True
            )
            return {cmd[1:]: args}
        if cmd == "/fix":
            if ctl.actor.principal != f"telegram-{chat}":
                raise PermissionError("Fix route must match the trusted chat identity")
            routes = self.routes(ctl, chat, project)
            # Incoming Bot API messages may contain ordinary ancillary fields (date, entities).
            # Bind only the exact subset expected by the legacy verified result workflow.
            original = document(update["message"])
            minimal = {
                "update_id": update["update_id"],
                "message": {
                    "from": {"id": chat, "is_bot": False},
                    "chat": {"id": chat, "type": "private"},
                    "message_id": number,
                    "text": original["text"],
                },
            }
            receipt = receive_update(self.db, routes, minimal)

            _ = self.db.bot_jobs.update_one(
                {"_id": request},
                {
                    "$setOnInsert": {
                        "chat": chat,
                        "number": number,
                        "project": project,
                        "bot_id": self.access.bot_id,
                    }
                },
                upsert=True,
            )
            with suppress(ValueError):
                _ = execute(
                    self.db,
                    ctl.config(project),
                    Arguments(
                        action="submit",
                        project=project,
                        request=request,
                        task=args,
                        engineer=str(prefs.get("agent", "codex")),
                    ),
                )
            return "已收到任务请求。\n任务 " + receipt["run_id"]
        if cmd in ("/pause", "/resume", "/stop", "/result"):
            return ctl.task(project, args, {"/stop": "cancel"}.get(cmd, cmd[1:]))
        if cmd == "/status" and not args:
            from core.emergency import stopped

            return {
                "project": project,
                "status": "stopped" if stopped() else "ready",
                "tasks": len(ctl.tasks(project)),
            }
        if cmd == "/tasks":
            return ctl.tasks(project)
        if cmd == "/status":
            return ctl.task(project, args, "status")
        if cmd == "/logs":
            return [r for r in ctl.events(project) if r.get("run_id") == args]
        if cmd == "/agents":
            return ctl.team(project, request).registry.inventory("internal")
        if cmd == "/sessions":
            return list(
                self.db.sessions.find(
                    scope, {"_id": 0, "role": 1, "worker": 1, "run_id": 1}
                )
            )
        if cmd == "/screenshot":
            from tools.desktop_control import screenshot

            desktops = [
                k
                for k in ctl.config(project).project_tools.get(project, {})
                if k.startswith("desktop:")
            ]
            key = args or (desktops[0] if len(desktops) == 1 else "")
            return base64.b64encode(screenshot(ctl, project, key)).decode()
        if cmd == "/desktop":
            return {
                "resources": list(ctl.cfg.project_tools.get(project, {})),
                "access": "通过本机控制台或 SSH 隧道接管",
            }
        if cmd in ("/approval", "/approvals"):
            items = (
                [ctl.approval(project, args).show()] if args else ctl.pending(project)
            )
            for row in items:
                _ = self.db.bot_reviews.update_one(
                    {
                        **pref,
                        "_id": str(pref["_id"])
                        + "/"
                        + project
                        + "/"
                        + string_field(row, "reference"),
                    },
                    {
                        "$set": {
                            "hash": row["action_hash"],
                            "delivery": f"{self.access.bot_id}/{self.access.bot_id}/{chat}/{number}",
                        }
                    },
                    upsert=True,
                )
            return items
        if cmd in ("/approve", "/reject"):
            reviewed = self.db.bot_reviews.find_one(
                {"_id": str(pref["_id"]) + "/" + project + "/" + args}
            )
            if not reviewed or not self.db.bot_deliveries.find_one(
                {"_id": reviewed["delivery"], "status": "SENT"}
            ):
                raise ValueError("Review the snapshot first")
            return ctl.approval(project, args).decide(
                "approve" if cmd == "/approve" else "reject",
                string_field(reviewed, "hash"),
            )
        if cmd == "/accounts":
            service = ctl.publishing(project).accounts
            return [
                service.info(string_field(row, "_id"))
                for row in self.db.accounts.find(scope, {"_id": 1})
            ]
        if cmd == "/account_status":
            return ctl.publishing(project).accounts.info(args)
        if cmd in ("/drafts", "/publications"):
            return list(
                self.db["content_drafts" if cmd == "/drafts" else "publications"]
                .find(
                    scope, {"_id": 1, "snapshot": 1, "status": 1, "external_post_id": 1}
                )
                .limit(100)
            )
        if cmd.startswith("/"):
            raise ValueError("Unknown command")
        task: Document = {"objective": cmd + (" " + args if args else "")}
        if isinstance(prefs.get("resource"), str):
            resource = string_field(prefs, "resource")
            task.update(kind=resource.partition(":")[0], resources=[resource])
        if "mode" in prefs:
            task["mode"] = prefs["mode"]
        if "agent" in prefs:
            kind = TeamRequest.model_validate(task).task_kind()
            role = prefs.get("agent_role") or (
                "engineer"
                if kind in ("small_change", "development", "bug")
                else "operator"
                if kind in ("browser", "desktop")
                else "researcher"
            )
            task["assignments"] = {str(role): prefs["agent"]}
        status = ctl.submit(project, request, TeamRequest.model_validate(task))
        _ = self.db.bot_jobs.update_one(
            {"_id": request},
            {
                "$setOnInsert": {
                    "chat": chat,
                    "number": number,
                    "project": project,
                    "bot_id": self.access.bot_id,
                    "kind": "team",
                }
            },
            upsert=True,
        )
        return "已收到任务请求。\n任务 " + string_field(status, "run_id")

    def routes(self, ctl: Control, chat: int, project: str) -> TelegramRoutes:
        return TelegramRoutes.model_validate(
            {
                "bot_id": self.access.bot_id,
                "users": {str(chat): ctl.config(project).projects[project]},
            }
        )

    def refresh(self) -> None:
        for row in self.db.bot_jobs.find(
            {"bot_id": self.access.bot_id, "done": {"$ne": True}}
        ):
            chat = TypeAdapter(int).validate_python(row["chat"])
            req = string_field(row, "_id")
            project = string_field(row, "project")
            address: Document = {
                "chat_id": chat,
                "reply_parameters": {"message_id": row["number"]},
            }
            try:
                ctl = self.control(chat)
                if row.get("kind") == "team":
                    report = ctl.team(project, req).result()
                    if report.get("status") == "completed":
                        reply = {
                            **address,
                            "method": "sendDocument",
                            "caption": "成果材料已核验。",
                            "document": {
                                "filename": "result.json",
                                "content": json.dumps(
                                    report, ensure_ascii=False, indent=2
                                ),
                            },
                        }
                    else:
                        reply = {
                            **address,
                            "method": "sendMessage",
                            "text": "任务状态 " + string_field(report, "status"),
                        }
                else:
                    reply = build_reply(self.db, self.routes(ctl, chat, project), req)
            except PermissionError:
                continue
            except (RecoveryError, ValueError, KeyError, OSError):
                reply = {
                    **address,
                    "method": "sendMessage",
                    "text": "任务或成果未能通过核验，已暂缓交付。",
                }
            first = f"{self.access.bot_id}/{chat}/{row['number']}"
            sent = self.db.bot_deliveries.find_one(
                {"_id": f"{self.access.bot_id}/{first}", "status": "SENT"}
            )
            if not sent:
                continue
            if reply["method"] == "sendMessage" and isinstance(
                sent.get("message_id"), int
            ):
                _ = reply.pop("reply_parameters", None)
                reply.update(method="editMessageText", message_id=sent["message_id"])
            delivered = self.deliver(
                req
                + "/"
                + hashlib.sha256(
                    json.dumps(reply, sort_keys=True).encode()
                ).hexdigest(),
                reply,
            )
            if reply["method"] == "sendDocument":
                _ = self.db.bot_jobs.update_one(
                    {"_id": req},
                    {
                        "$set": {
                            "done": delivered == "SENT",
                            "delivery_status": delivered,
                        }
                    },
                )

    def poll(self) -> None:
        ident = str(self.access.bot_id)
        row = self.db.bot_offsets.find_one({"_id": ident}) or {}
        updates = TypeAdapter(list[Document]).validate_python(
            self.bot.call(
                "getUpdates",
                {
                    "offset": row.get("next", 0),
                    "timeout": 2,
                    "allowed_updates": ["message"],
                },
            )
        )
        for update in updates:
            self.message(update)
            _ = self.db.bot_offsets.update_one(
                {"_id": ident},
                {
                    "$max": {
                        "next": TypeAdapter(int).validate_python(update["update_id"])
                        + 1
                    }
                },
                upsert=True,
            )
        self.refresh()


def main() -> None:
    from pymongo import MongoClient

    from core.emergency import state_dir

    root = state_dir()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    cfg = Config.model_validate_json(
        Path(os.environ["AIOS_CONTROL_CONFIG"]).read_bytes()
    )
    policy = Management.model_validate_json(
        Path(os.environ["AIOS_TEAM_POLICY"]).read_bytes()
    )
    access = Access.model_validate_json(
        private_file(Path(os.environ["AIOS_ACCESS_FILE"]))
    )
    bot = Bot(
        private_file(Path(os.environ["AIOS_BOT_TOKEN_FILE"])).decode().strip(),
        os.environ.get("AIOS_BOT_ORIGIN", "https://api.telegram.org"),
    )
    if not access.bot_id or document(bot.call("getMe", {})).get("id") != access.bot_id:
        raise ValueError("Bot identity mismatch")
    with (
        locked(root / "bot.lock", wait=False),
        MongoClient[Document](os.environ["AIOS_MONGO_URI"], w=1, journal=True) as mongo,
    ):
        gateway = Gateway(mongo.get_default_database(), cfg, policy, access, bot)
        while True:
            gateway.poll()
            time.sleep(0.2)


if __name__ == "__main__":
    main()
