"""Private-chat Bot API polling, request deduplication and verified reply delivery."""

import base64
import hashlib
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pydantic import TypeAdapter
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from core.browser_access import SitePermissionsBusy
from core.control import Access, Control, private_file
from core.controller_config import Config
from core.documents import Document, document, is_document, load_document, string_field
from core.emergency import EmergencyStop, check_running, epoch, private_state_dir
from core.locks import ResourceBusy, locked
from core.project_budget import ProjectLimitReached
from core.project_models import ProjectDataDenied, ProjectModels
from core.project_permissions import SiteCapacity
from core.project_skills import MAX_PACKAGE, Package, SkillError, global_names
from core.project_workers import ProjectWorkers
from core.team_policy import (
    DEFAULT_TASK_DATA_CLASS,
    DataClass,
    Management,
    Mode,
    Role,
    TeamRequest,
    digest,
)
from tools.local_tasks import Arguments, execute
from tools.skill_sources import download, github_package
from tools.telegram_ingress import TelegramRoutes, receive_update
from tools.telegram_permissions import manage_permissions
from tools.telegram_reply import build_reply
from workflows.plans import ResultVerificationError
from workflows.verification import RecoveryError, VerifierError


def _command_reply(address: Document, cmd: str, result: object) -> Document:
    body = (
        result
        if isinstance(result, str)
        else json.dumps(result, ensure_ascii=False, default=str, indent=2)
    )
    if cmd == "/screenshot" and isinstance(result, str):
        return {**address, "method": "sendPhoto", "photo": result}
    if len(body) > 3500:
        return {
            **address,
            "method": "sendDocument",
            "caption": cmd,
            "document": {
                "filename": "permissions.txt"
                if cmd == "/permissions"
                else "details.json",
                "content": body,
            },
        }
    return {**address, "method": "sendMessage", "text": body}


def _project_list(ctl: Control, projects: list[str]) -> list[str] | str:
    if projects:
        return projects
    if ctl.actor.admin:
        return "暂无项目，可用 /new <名称> 创建项目。"
    return "暂无已分配项目，请联系超级用户。"


def _skill_list(ctl: Control, project: str) -> str:
    global_line = "全局技能：" + ("、".join(global_names()) or "暂无")
    if project:
        try:
            installed = ctl.skill_library(project).installed()
        except PermissionError:
            pass  # Membership can change between selecting a project and reading it.
        else:
            names = "、".join(string_field(row, "name") for row in installed)
            return global_line + "\n项目技能：" + (names or "暂无")
    if ctl.projects():
        return global_line + "\n当前未选择项目，可用 /use <项目> 查看该项目的技能。"
    return global_line + ("\n当前没有可用项目。" if ctl.actor.admin else "\n当前没有已分配的项目。")


def _command_help(ctl: Control, chat: int) -> str:
    lines = [
        "用 /projects 查看可用项目，用 /use <项目> 切换。普通用户可选择超级用户已分配的项目。",
        "选好项目后，直接发送任务描述即可，例如「整理上月报表并列出三项主要变化」。",
        "",
        "选择团队和工具",
        "/skills 查看全局技能，有当前项目时也列出项目技能。/skill_install <GitHub 地址> 安装，或发送 SKILL.md、ZIP 附件并填写说明 /skill_install。/skill_remove <名称> 卸载。",
        "/agents 查看 Worker 和角色，/agent <Worker> [角色] 指定执行者。",
        "/mode <模式> 选择 single、pipeline、parallel、debate、review_repair 或 study。偏好仅在当前项目生效，/mode auto 恢复按任务决定。",
        "/resource 查看浏览器和桌面资源，/resource <资源> 选择，/resource auto 恢复自动选择。",
        "",
        f"/task <public|internal|restricted> <说明> 为这一次任务声明资料等级。普通文本默认 {DEFAULT_TASK_DATA_CLASS}。",
        "跟进任务",
        "/tasks 列出任务，/status 查看项目状态，/status <任务ID> 查看单个任务。",
        "/logs <任务ID> 查看日志，/result <任务ID> 获取结果。",
        "/pause <任务ID> 暂停，/resume <任务ID> 恢复，/stop <任务ID> 停止。",
        "/sessions 列出会话，/desktop 查看接管方式，/screenshot [桌面资源] 获取截图。",
        "",
        "审批和发布",
        "首次访问新网站时，Worker 会申请项目授权。普通用户可以审批自己任务的网站申请。",
        "/approvals 列出待办，/approval <引用> 查看详情。核对后用 /approve <引用> 或 /reject <引用>。",
        "/accounts 查看账号，/account_status <账号ID> 查看状态，/drafts 查看草稿，/publications 查看发布记录。",
    ]
    if ctl.actor.principal == f"telegram-{chat}":
        lines.extend(["", "/fix <修复描述> 提交代码修复任务。"])
    if ctl.actor.admin:
        lines.extend(
            [
                "",
                "管理员命令",
                "/new <名称> 创建项目，/members <项目> 查看可分配的用户。",
                "/assign <项目> <用户ID> 分配项目，/unassign <项目> <用户ID> 收回项目。",
                "/permissions 查看项目允许的网站和桌面应用。",
                "查看后用 /permissions allow <资源> <值> 授权，或用 /permissions deny <资源> <值> 收回权限。",
                "/stopall 紧急停止所有任务。",
            ]
        )
    lines.extend(["", "随时发送 /help 可以再次查看。"])
    return "\n".join(lines)


class BotRateLimited(ValueError):
    def __init__(self, delay: int):
        super().__init__("Bot API rate limit")
        self.delay: int = delay


class BotRefused(ValueError):
    """Telegram explicitly confirmed this message was not accepted."""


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
        self.file_base: str = origin + "/file/bot" + token + "/"

    def skill_file(self, attachment: Document) -> Package:
        name = str(attachment.get("file_name", "")).lower()
        if name != "skill.md" and not name.endswith(".zip"):
            raise SkillError("请发送 SKILL.md 或 ZIP 技能包。")
        size = attachment.get("file_size")
        if isinstance(size, int) and size > MAX_PACKAGE:
            raise SkillError("上传文件最大为 8 MiB。")
        meta = document(
            self.call("getFile", {"file_id": string_field(attachment, "file_id")})
        )
        path = meta.get("file_path")
        if not isinstance(path, str) or not all(
            re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", segment)
            for segment in path.split("/")
        ):
            raise SkillError("Telegram 返回了无法使用的文件地址。")
        return Package.read(
            download(self.file_base + path, MAX_PACKAGE), archive=name.endswith(".zip")
        )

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
                    filename = string_field(attachment, "filename")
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
                                filename,
                                string_field(attachment, "content").encode(),
                                "text/plain"
                                if filename.endswith(".txt")
                                else "application/json",
                            )
                        },
                    )
                else:
                    response = client.post(self.base + method, json=params)
                if 400 <= response.status_code < 500:
                    error = load_document(response.content)
                    if error.get("ok") is False:
                        if response.status_code == 429:
                            params = error.get("parameters")
                            delay = params.get("retry_after") if is_document(params) else None
                            raise BotRateLimited(delay if type(delay) is int and delay > 0 else 5)
                        raise BotRefused("Bot API rejected the request")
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
        _ = db.bot_jobs.create_index([("bot_id", 1), ("done", 1)])
        _ = db.bot_commands.create_index([("bot_id", 1), ("status", 1), ("number", 1)])
        _ = db.bot_commands.create_index([("bot_id", 1), ("send_after", 1)], partialFilterExpression={"send_after": {"$exists": True}})

    def delivery_id(self, key: str) -> str:
        return f"{self.access.bot_id}/{key}"

    def deliver(
        self, key: str, payload: Document, *, receipt_only: bool = False
    ) -> str:
        # Telegram has no idempotency header. Uncertain deliveries stay on the ledger.
        ident = self.delivery_id(key)
        try:
            _ = self.db.bot_deliveries.insert_one(
                {
                    "_id": ident,
                    "status": "SENDING",
                    "chat_id": payload["chat_id"],
                    "receipt_only": receipt_only,
                }
            )
        except DuplicateKeyError:
            claimed = self.db.bot_deliveries.update_one(
                {"_id": ident, "status": "RETRY", "retry_at": {"$lte": time.time()}},
                {"$set": {"status": "SENDING"}, "$unset": {"retry_at": ""}},
            )
            if not claimed.matched_count:
                row = self.db.bot_deliveries.find_one({"_id": ident}, {"status": 1})
                return string_field(row, "status") if row else "UNKNOWN"
        fields = dict(payload)
        method = string_field(fields, "method")
        del fields["method"]
        try:
            result = self.bot.call(method, fields)
        except BotRateLimited as exc:
            _ = self.db.bot_deliveries.update_one(
                {"_id": ident}, {"$set": {"status": "RETRY", "retry_at": time.time() + exc.delay}}
            )
            return "RETRY"
        except BotRefused:
            _ = self.db.bot_deliveries.update_one({"_id": ident}, {"$set": {"status": "REFUSED"}})
            return "REFUSED"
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

    def chat_preferences(self, ctl: Control, chat: int, projects: list[str]) -> tuple[str, Document]:
        key = f"{self.access.bot_id}/{chat}"
        prefs = self.db.bot_preferences.find_one({"_id": key}) or {}
        if "mode" in prefs:
            # The old preference applied to the selected project, including the implicit first one.
            old_project = str(prefs.get("project", projects[0] if projects else ""))
            guard = {"_id": key, "mode": prefs["mode"], "project": prefs.get("project")}
            if old_project:
                field = "modes." + digest([ctl.actor.principal, old_project])
                _ = self.db.bot_preferences.update_one(guard, {"$rename": {"mode": field}})
            else:
                _ = self.db.bot_preferences.update_one(guard, {"$unset": {"mode": ""}})
            prefs = self.db.bot_preferences.find_one({"_id": key}) or {}
        project = str(prefs.get("project", projects[0] if projects else ""))
        if project not in projects:
            project = ""
        modes = document(prefs.pop("modes", {}))
        if project and (mode := modes.get(digest([ctl.actor.principal, project]))):
            prefs["mode"] = mode
        return project, prefs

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
        ):
            return
        try:
            control = self.control(chat)
        except PermissionError:
            return
        text = msg.get("text")
        attachment = msg.get("document")
        if is_document(attachment):
            caption = msg.get("caption")
            if not isinstance(caption, str) or caption.strip() != "/skill_install":
                return
            text = caption
        if not isinstance(text, str) or not text.strip():
            return
        source = f"{self.access.bot_id}/{chat}/{number}"
        signed = text + "\0" + str(attachment.get("file_unique_id", attachment.get("file_id"))) if is_document(attachment) else text
        signature = hashlib.sha256(signed.encode()).hexdigest()
        projects = control.projects()
        project, prefs = self.chat_preferences(control, chat, projects)
        parts = text.strip().split(maxsplit=1)
        cmd, args = parts[0], parts[1].strip() if len(parts) > 1 else ""
        if not cmd.startswith("/"):
            # Pin the grade for retries of an interrupted plain-text message.
            prefs["data_class"] = DEFAULT_TASK_DATA_CLASS
        address: Document = {
            "chat_id": chat,
            "reply_parameters": {"message_id": number},
        }
        install = cmd == "/skill_install" and bool(project) and (bool(args) or is_document(attachment))
        rejected_install: str | None = None
        record: Document = {
            "_id": source, "hash": signature, "status": "STARTED", "project": project,
            "prefs": prefs, "bot_id": self.access.bot_id, "chat": chat, "number": number,
            "principal": control.actor.principal, "command": cmd if cmd.startswith("/") else "",
            "target": args if cmd == "/use" else "",
        }
        if install:
            record.update(
                status="INSTALL_QUEUED", install_epoch=epoch(), url=args,
                attachment={k: attachment[k] for k in ("file_name", "file_size", "file_id") if k in attachment}
                if is_document(attachment) else None,
            )
        try:
            with locked(private_state_dir() / "create-project.lock", shared=True) if install else nullcontext():
                if install:
                    try:
                        check_running()
                        _ = control.skill_library(project)
                    except (EmergencyStop, PermissionError):
                        install = False
                        rejected_install = "安装未受理，请核对项目权限及控制器状态。"
                        record["status"] = "STARTED"
                _ = self.db.bot_commands.insert_one(record)
            if install:
                return
        except DuplicateKeyError:
            row = self.db.bot_commands.find_one({"_id": source, "hash": signature})
            if not row or row["status"] in ("RESTORED", "WITHDRAWN", "INSTALL_QUEUED", "INSTALL_APPLYING"):
                return
            if "bot_id" not in row:
                _ = self.db.bot_commands.update_one(
                    {"_id": source, "bot_id": {"$exists": False}},
                    {"$set": {key: record[key] for key in ("bot_id", "chat", "number", "principal", "command", "target")}},
                )
            if row["status"] == "PREPARED":
                self.replay(row, chat, cmd, args)
                return
            if cmd.startswith("/") and cmd not in ("/fix", "/task"):
                reply = {
                    **address,
                    "method": "sendMessage",
                    "text": "此指令已被领取。请通过状态或审批记录核对执行结果。",
                }
                if cmd == "/permissions":
                    reply["text"] = "此指令已被领取，请发送 /permissions 核对当前权限。"
                self.prepare(source, reply, receipt_only=True)
                self.send_command(source, reply, receipt_only=True)
                return
            project = string_field(row, "project")
            prefs = document(row["prefs"])
        try:
            result = rejected_install or self.command(
                control, chat, number, project, prefs, cmd, args, update
            )
            reply = _command_reply(address, cmd, result)
        except (SkillError, ProjectDataDenied, SiteCapacity, SitePermissionsBusy) as exc:
            reply = {**address, "method": "sendMessage", "text": str(exc)}
        except ProjectLimitReached as exc:
            reply = {**address, "method": "sendMessage", "text": "已达项目限额 " + exc.resource + "，请在额度恢复后重试。"}
        except (ValueError, PermissionError, KeyError):
            reply = {
                **address,
                "method": "sendMessage",
                "text": "请求未获受理，请核对权限、项目和当前状态。发送 /help 查看用法。",
            }
        self.prepare(source, reply)
        self.send_command(source, reply)
        is_task = cmd in ("/fix", "/task") or not cmd.startswith("/")
        if is_task and self.db.bot_jobs.find_one(
            {"_id": f"tg-{self.access.bot_id}-{chat}-{number}"}, {"_id": 1}
        ):
            _ = self.deliver(
                f"draft/{chat}/{number}",
                {
                    "method": "sendMessageDraft",
                    "chat_id": chat,
                    "draft_id": number,
                    "text": "正在核对任务状态。",
                },
            )

    def prepare(self, source: str, reply: Document, *, receipt_only: bool = False) -> None:
        _ = self.db.bot_commands.update_one(
            {"_id": source, "status": {"$in": ["STARTED", "INSTALL_QUEUED", "INSTALL_APPLYING"]}},
            {"$set": {"status": "PREPARED", "reply": reply, "send_after": time.time(), "receipt_only": receipt_only}},
        )

    def send_command(self, source: str, reply: Document, *, receipt_only: bool = False) -> None:
        delivered = self.deliver(source, reply, receipt_only=receipt_only)
        if delivered == "SENDING":
            return
        update: Document = {"$unset": {"send_after": ""}}
        if delivered == "RETRY":
            receipt = self.db.bot_deliveries.find_one({"_id": self.delivery_id(source)}, {"retry_at": 1}) or {}
            update = {"$set": {"send_after": receipt.get("retry_at", time.time() + 2)}}
        _ = self.db.bot_commands.update_one({"_id": source, "status": "PREPARED"}, update)

    def replay(self, row: Document, chat: int, cmd: str, args: str) -> None:
        source = string_field(row, "_id")
        with locked(private_state_dir() / "create-project.lock", shared=True):
            try:
                control = self.control(chat)
                if row.get("principal", control.actor.principal) != control.actor.principal:
                    raise PermissionError("Chat identity changed")
                project = string_field(row, "project")
                reply = document(row["reply"])
                address: Document = {"chat_id": chat, "reply_parameters": reply.get("reply_parameters", {})}
                if cmd in ("/help", "/start"):
                    reply = _command_reply(address, cmd, _command_help(control, chat))
                elif cmd == "/projects":
                    reply = _command_reply(address, cmd, _project_list(control, control.projects()))
                elif cmd == "/skills":
                    reply = _command_reply(address, cmd, _skill_list(control, project if project in control.projects() else ""))
                elif cmd in ("/new", "/members", "/assign", "/unassign", "/stopall"):
                    control.admin()
                elif project or cmd == "/use":
                    if cmd == "/permissions":
                        control.admin()
                    _ = control.config(args if cmd == "/use" else project)
            except (ValueError, PermissionError):
                _ = self.db.bot_deliveries.update_one(
                    {"_id": self.delivery_id(source), "status": "RETRY"}, {"$set": {"status": "WITHHELD"}}
                )
                _ = self.db.bot_commands.update_one({"_id": source}, {"$unset": {"send_after": ""}})
                return
            self.send_command(source, reply, receipt_only=row.get("receipt_only") is True)

    def install_next(self) -> bool:
        """One process under the exclusive bot lock runs a single installer."""
        row = self.db.bot_commands.find_one(
            {"bot_id": self.access.bot_id, "status": {"$in": ["INSTALL_QUEUED", "INSTALL_APPLYING"]},
             "$or": [{"install_after": {"$exists": False}}, {"install_after": {"$lte": time.time()}}]},
            sort=[("number", 1), ("_id", 1)],
        )
        if row is None:
            return False
        source = string_field(row, "_id")
        project = string_field(row, "project")
        chat = TypeAdapter(int).validate_python(row["chat"])
        try:
            check_running()
            ctl = self.control(chat)
            if row["principal"] != ctl.actor.principal or row["install_epoch"] != epoch():
                raise PermissionError("Install request no longer valid")
            library = ctl.skill_library(project)
            if row["status"] == "INSTALL_APPLYING":
                # A crash after committing a package must not reinstall it after an intentional removal.
                name = string_field(row, "install_name")
                installed = next((r for r in library.installed() if r["name"] == name), None)
                if not installed or installed["sha256"] != row["install_sha256"]:
                    raise SkillError("安装过程曾中断，请用 /skills 核对当前项目后重新提交安装。")
            else:
                upload = row.get("attachment")
                package = self.bot.skill_file(upload) if is_document(upload) else github_package(string_field(row, "url"))
                name = package.name
                membership = digest([ctl.actor.principal, project])
                with locked(private_state_dir() / f"membership-{membership}.lock"):
                    claimed = self.db.bot_commands.update_one(
                        {"_id": source, "status": "INSTALL_QUEUED"},
                        {"$set": {"status": "INSTALL_APPLYING", "install_name": name, "install_sha256": package.checksum()}},
                    )
                    if not claimed.matched_count:
                        return True
                    if row["install_epoch"] != epoch():
                        raise PermissionError("Install request interrupted by emergency stop")
                    _ = ctl.install_skill(project, package)
            text = f"已为项目 {project} 安装技能 {name}。"
        except BotRateLimited as exc:
            _ = self.db.bot_commands.update_one(
                {"_id": source, "status": "INSTALL_QUEUED"}, {"$set": {"install_after": time.time() + exc.delay}}
            )
            return True
        except SkillError as exc:
            text = str(exc)
        except (ValueError, PermissionError, KeyError, OSError):
            text = "安装未完成，请核对项目权限及当前状态。"
        reply: Document = {"chat_id": chat, "reply_parameters": {"message_id": row["number"]}, "method": "sendMessage", "text": text}
        self.prepare(source, reply)
        return True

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
        pref_id = f"{self.access.bot_id}/{chat}"
        pref = {"_id": pref_id}
        if cmd in ("/help", "/start"):
            return _command_help(ctl, chat)
        if cmd == "/permissions":
            return manage_permissions(
                ctl,
                project,
                pref_id,
                self.delivery_id(f"{pref_id}/{number}"),
                prefs,
                args,
            )
        if cmd == "/projects":
            return _project_list(ctl, ctl.projects())
        if cmd == "/skills":
            return _skill_list(ctl, project)
        if cmd == "/new":
            return ctl.create(args)
        if cmd == "/members":
            return ctl.members(args or project, self.access)
        if cmd in ("/assign", "/unassign"):
            ctl.admin()
            parts = args.split()
            if len(parts) != 2:
                return f"用法：{cmd} <项目> <Telegram 用户 ID 或用户标识>"
            name, recipient = parts
            identity = self.access.telegram.get(recipient)
            principal = identity.principal if identity else recipient
            assigned = cmd == "/assign"
            try:
                change = ctl.assign(name, principal, assigned, self.access, wait=False)
            except ResourceBusy:
                return f"项目 {name} 正在处理此成员的权限变更，请稍后重试。"
            if change.get("cleanup_pending"):
                return f"已收回 {principal} 对项目 {name} 的访问权限。正在等待在途交付完成。"
            return f"已将项目 {name} 分配给 {principal}。" if assigned else f"已收回 {principal} 对项目 {name} 的访问权限。"
        if cmd == "/use":
            _ = ctl.config(args)
            _ = self.db.bot_preferences.update_one(
                pref,
                {
                    "$set": {"project": args},
                    "$unset": {"resource": "", "permission_view": "", "agent": "", "agent_role": ""},
                },
                upsert=True,
            )
            return {"project": args}
        if cmd == "/stopall":
            return ctl.stop()
        if not project:
            if ctl.actor.admin:
                return "请用 /projects 查看可用项目，再用 /use <项目> 选择，也可以用 /new <名称> 创建项目。"
            return "请用 /projects 查看已分配项目，再用 /use <项目> 选择；如无项目，请联系超级用户。"
        if cmd == "/skill_install":
            return "请提供 GitHub 地址，或发送带 /skill_install 说明的 SKILL.md、ZIP 附件并填写说明 /skill_install。"
        if cmd == "/skill_remove":
            ctl.remove_skill(project, args)
            return f"已从项目 {project} 卸载技能 {args}。"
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
            ctx = ctl.context(project)
            if cmd == "/agent":
                name, _, position = args.partition(" ")
                roster = ProjectWorkers.load(self.db, project, ctx.project)
                agent = ctl.policy.agents.get(name)
                if not agent or not agent.enabled or not roster.includes(name):
                    raise ValueError("Unknown agent")
                role = TypeAdapter(Role).validate_python(position) if position else None
                if role and role not in agent.roles:
                    raise ValueError("Role unavailable")
                _ = self.db.bot_preferences.update_one(
                    pref, {"$set": {"agent": name, "agent_role": role}}, upsert=True
                )
                return {"agent": name, "role": role or "auto"}
            field = "modes." + digest([ctl.actor.principal, project])
            if args == "auto":
                change = {"$unset": {field: ""}}
            else:
                mode = TypeAdapter(Mode).validate_python(args)
                change = {"$set": {field: mode}}
            _ = self.db.bot_preferences.update_one(pref, change, upsert=True)
            return {"mode": args}
        if cmd == "/fix":
            with locked(private_state_dir() / "create-project.lock", shared=True):
                if ctl.actor.principal != f"telegram-{chat}":
                    raise PermissionError("Fix route must match the trusted chat identity")
                ctx = ctl.context(project)
                ProjectModels.load(self.db, ProjectWorkers.key(project, ctx.project)).check_data("internal")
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
                            "principal": ctl.actor.principal,
                            "bot_id": self.access.bot_id,
                        }
                    },
                    upsert=True,
                )
                try:
                    _ = execute(
                        self.db,
                        ctl.config(project),
                        Arguments(
                            action="submit",
                            project=project,
                            request=request,
                            task=args,
                            engineer=string_field(prefs, "agent") if prefs.get("agent") else None,
                        ),
                    )
                except ValueError:
                    # The fixed workflow has no background planner to retry a rejected admission.
                    _ = self.db.bot_jobs.update_one({"_id": request}, {"$set": {"admission_refused": True}})
                return "已收到任务请求。\n任务 " + receipt["run_id"]
        if cmd in ("/pause", "/resume", "/stop", "/result"):
            try:
                return ctl.task(project, args, {"/stop": "cancel"}.get(cmd, cmd[1:]), telegram_chat=chat)
            except (RecoveryError, ResultVerificationError, VerifierError, OSError):
                if cmd != "/result":
                    raise
                _ = ctl.config(project)
                return f"成果未通过核验。请核对执行证据后重新获取结果。\n任务 {args}"
        if cmd == "/status" and not args:
            from core.emergency import stopped

            return {
                "project": project,
                "status": "stopped" if stopped() else "ready",
                "tasks": ctl.task_count(project),
            }
        if cmd == "/tasks":
            return ctl.tasks(project)
        if cmd == "/status":
            return ctl.task(project, args, "status")
        if cmd == "/logs":
            return ctl.events(project, args)
        if cmd == "/agents":
            return ctl.inventory(project)
        if cmd == "/sessions":
            return list(
                self.db.sessions.find(
                    ctl.scope(project), {"_id": 0, "role": 1, "worker": 1, "run_id": 1}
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
                "resources": list(ctl.config(project).project_tools.get(project, {})),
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
                            "delivery": self.delivery_id(f"{pref_id}/{number}"),
                        }
                    },
                    upsert=True,
                )
            if args.startswith("site:") and len(items) == 1 and items[0]["status"] == "WAITING_APPROVAL":
                site = document(items[0]["snapshot"])
                return "\n".join((
                    f"项目 {site['project']} 的浏览器 {site['resource']} 申请访问 {site['origin']}。",
                    f"任务 {site['run_id']}，发起人 {site['principal']}。",
                    "批准后，同一项目浏览器的后续任务可直接访问此网站，管理员可在项目权限中撤销。",
                    *(("来源已满，请管理员先腾出名额。",) if site.get("at_capacity") or items[0].get("capacity_full") else ()),
                    f"/approve {args}",
                    f"/reject {args}",
                ))
            return items
        if cmd in ("/approve", "/reject"):
            reviewed = self.db.bot_reviews.find_one(
                {"_id": str(pref["_id"]) + "/" + project + "/" + args}
            )
            if not reviewed or not self.db.bot_deliveries.find_one(
                {"_id": reviewed["delivery"], "status": "SENT", "receipt_only": {"$ne": True}}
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
                for row in self.db.accounts.find(service.scope, {"_id": 1})
            ]
        if cmd == "/account_status":
            return ctl.publishing(project).accounts.info(args)
        if cmd in ("/drafts", "/publications"):
            return list(
                self.db["content_drafts" if cmd == "/drafts" else "publications"]
                .find(
                    ctl.scope(project), {"_id": 1, "snapshot": 1, "status": 1, "external_post_id": 1}
                )
                .limit(100)
            )
        if cmd == "/task":
            parts = args.split(maxsplit=1)
            if len(parts) != 2 or parts[0] not in ("public", "internal", "restricted"):
                return "用法：/task <public|internal|restricted> <任务说明>"
            task: Document = {"objective": parts[1], "data_class": TypeAdapter(DataClass).validate_python(parts[0])}
        elif cmd.startswith("/"):
            return "未知命令。发送 /help 查看可用命令。"
        else:
            task = {
                "objective": cmd + (" " + args if args else ""),
                "data_class": prefs.get("data_class", "internal"),
            }
        if isinstance(prefs.get("resource"), str):
            resource = string_field(prefs, "resource")
            task["resources"] = [resource]
            if (
                prefs.get("mode") != "study"
                and not TeamRequest.model_validate(task).requests_study()
            ):
                task["kind"] = resource.partition(":")[0]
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
        status = ctl.submit(project, request, TeamRequest.model_validate(task), telegram_chat=chat)
        _ = self.db.bot_jobs.update_one(
            {"_id": request},
            {
                "$setOnInsert": {
                    "chat": chat,
                    "number": number,
                    "project": project,
                    "principal": ctl.actor.principal,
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
        for command in self.db.bot_commands.find(
            {"bot_id": self.access.bot_id, "status": "PREPARED", "send_after": {"$lte": time.time()}}
        ).limit(32):
            self.replay(command, TypeAdapter(int).validate_python(command["chat"]), string_field(command, "command"),
                        string_field(command, "target"))
        for row in self.db.bot_jobs.find(
            {"bot_id": self.access.bot_id, "done": {"$in": [False, None]},
             "$or": [{"next_check": {"$exists": False}}, {"next_check": {"$lte": time.time()}}]}
        ):
            chat = TypeAdapter(int).validate_python(row["chat"])
            req = string_field(row, "_id")
            project = string_field(row, "project")
            address: Document = {
                "chat_id": chat,
                "reply_parameters": {"message_id": row["number"]},
            }
            first = f"{self.access.bot_id}/{chat}/{row['number']}"
            sent = self.db.bot_deliveries.find_one({"_id": self.delivery_id(first)})
            if not sent or sent["status"] in ("SENDING", "RETRY"):
                continue
            if sent["status"] != "SENT":
                state = "INITIAL_DELIVERY_REFUSED" if sent["status"] == "REFUSED" else "RECONCILE_INITIAL_DELIVERY"
                _ = self.db.bot_jobs.update_one(
                    {"_id": req}, {"$set": {"done": True, "delivery_status": state}}
                )
                continue
            terminal = False
            verification_pending = False
            try:
                ctl = self.control(chat)
                if row.get("principal", ctl.actor.principal) != ctl.actor.principal:
                    raise PermissionError("Chat identity changed")
                ctx = ctl.context(project, req)
            except PermissionError:
                _ = self.db.bot_jobs.update_one(
                    {"_id": req}, {"$set": {"done": True, "delivery_status": "MEMBERSHIP_REVOKED"}}
                )
                continue
            try:
                terminal = self.db.workflow_runs.find_one(
                    {"_id": ctx.run_id, "queue.state": "done"}, {"_id": 1}
                ) is not None
                if row.get("kind") == "team":
                    report = ctl.team(project, req).result()
                    terminal = terminal or report.get("status") == "cancelled"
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
                    elif report.get("status") == "waiting_site":
                        site = document(report["site"])
                        snapshot = document(site["snapshot"])
                        if site["status"] == "APPROVED":
                            notice = f"项目 {project} 已批准访问 {snapshot['origin']}，正在等待浏览器恢复任务。"
                        else:
                            notice = "\n".join((
                                f"项目 {project} 的 Worker 申请访问 {snapshot['origin']}。批准后此项目的浏览器可再次访问。",
                                f"查看申请 /approval {site['reference']}",
                            ))
                        reply = {**address, "method": "sendMessage", "text": notice}
                    else:
                        reply = {
                            **address,
                            "method": "sendMessage",
                            "text": "任务状态 " + string_field(report, "status"),
                        }
                else:
                    reply = build_reply(self.db, self.routes(ctl, chat, project), req, raise_verification=True)
                    if row.get("admission_refused") and not self.db.workflow_runs.find_one({"_id": ctx.run_id}, {"_id": 1}):
                        terminal = True
                        if not self.db.user_requests.find_one({"_id": req, "worker_blocker": {"$exists": True}}, {"_id": 1}):
                            reply = {**address, "method": "sendMessage", "text": f"计划未受理，请核对项目和 Worker 设置。\n任务 {ctx.run_id}"}
            except (RecoveryError, VerifierError, ValueError, KeyError, OSError) as exc:
                terminal = False
                verification_pending = True
                text = "成果验证器运行异常" if isinstance(exc, VerifierError) else "任务或成果未能通过核验"
                reply = {
                    **address, "method": "sendMessage",
                    "text": text + "，已暂缓交付，将自动复核。",
                }
            if reply["method"] == "sendMessage" and isinstance(
                sent.get("message_id"), int
            ):
                _ = reply.pop("reply_parameters", None)
                reply.update(method="editMessageText", message_id=sent["message_id"])
            with locked(private_state_dir() / "create-project.lock", shared=True):
                try:
                    _ = self.control(chat).config(project)
                except PermissionError:
                    _ = self.db.bot_jobs.update_one(
                        {"_id": req}, {"$set": {"done": True, "delivery_status": "MEMBERSHIP_REVOKED"}}
                    )
                    continue
                if not self.db.bot_jobs.find_one({"_id": req, "done": {"$ne": True}}, {"_id": 1}):
                    continue
                fingerprint = hashlib.sha256(json.dumps(reply, sort_keys=True).encode()).hexdigest()
                attachment = reply["method"] == "sendDocument"
                version = int(str(row.get("notice_version", 0)))
                key = req + "/result" if attachment else f"{req}/notice/{version + 1}/{fingerprint}"
                if attachment:
                    # Preserve receipts from the content-addressed implementation across upgrades.
                    legacy = self.db.bot_deliveries.find_one({"_id": self.delivery_id(req + "/" + fingerprint)})
                    delivered = string_field(legacy, "status") if legacy else self.deliver(key, reply)
                elif row.get("last_notice") == fingerprint:
                    delivered = str(row.get("notice_delivery", "SENT"))
                else:
                    delivered = self.deliver(key, reply)

                changes: Document = {"delivery_status": delivered}
                unset: Document = {}
                if delivered == "RETRY":
                    receipt = self.db.bot_deliveries.find_one({"_id": self.delivery_id(key)}, {"retry_at": 1}) or {}
                    _ = self.db.bot_jobs.update_one(
                        {"_id": req, "done": {"$ne": True}},
                        {"$set": {**changes, "next_check": receipt.get("retry_at", time.time() + 2)}},
                    )
                    continue
                if delivered == "SENDING":
                    continue
                if attachment or terminal:
                    changes["done"] = True
                elif row.get("last_notice") != fingerprint:
                    changes.update(last_notice=fingerprint, notice_version=version + 1, notice_delivery=delivered)
                if verification_pending:
                    failures = min(9, int(str(row.get("verification_failures", 0))) + 1)
                    changes.update(delivery_status="WAITING_VERIFICATION", verification_failures=failures,
                                   next_check=time.time() + min(300, 1 << failures))
                else:
                    unset = {"verification_failures": "", "next_check": ""}
                _ = self.db.bot_jobs.update_one(
                    {"_id": req, "done": {"$ne": True}},
                    {"$set": changes, **({"$unset": unset} if unset else {})},
                )

    def recover_notifications(self) -> None:
        """Reopen old successful runs when every sent update was an edit to the same initial message."""
        marker = {"_id": f"bot-verification-retry-v1/{self.access.bot_id}"}
        if self.db.controller_upgrades.find_one(marker) or self.db.restore_control.find_one({"_id": "activation"}, {"_id": 1}):
            return
        for row in self.db.bot_jobs.find({"bot_id": self.access.bot_id, "delivery_status": "SENT", "done": True}):
            req = string_field(row, "_id")
            first = f"{self.access.bot_id}/{row['chat']}/{row['number']}"
            sent = self.db.bot_deliveries.find_one({"_id": self.delivery_id(first), "status": "SENT"})
            if not sent or type(sent.get("message_id")) is not int:
                continue
            try:
                chat = TypeAdapter(int).validate_python(row["chat"])
                control = self.control(chat)
                if row.get("principal", control.actor.principal) != control.actor.principal:
                    continue
                run = control.context(string_field(row, "project"), req).run_id
            except (ValueError, PermissionError):
                continue
            if not self.db.workflow_runs.find_one(
                {"_id": run, "queue.state": "done", "queue.outcome": {"$in": ["completed", "review_received"]}}, {"_id": 1}
            ):
                continue
            notices = (
                "任务或成果未能通过核验，已暂缓交付。",
                "成果材料未能通过校验，已暂缓交付。\n任务 " + run,
                "成果验证器运行异常，已暂缓交付。\n任务 " + run,
            )
            prefix = self.delivery_id(req + "/")
            legacy_ids = [
                prefix + hashlib.sha256(json.dumps({"method": "editMessageText", "chat_id": chat,
                    "message_id": sent["message_id"], "text": notice}, sort_keys=True).encode()).hexdigest()
                for notice in notices
            ]
            if not self.db.bot_deliveries.find_one({"_id": {"$in": legacy_ids}, "status": "SENT"}):
                continue
            # A document would have its own message ID. Preserve any ambiguous receipt as well.
            if self.db.bot_deliveries.find_one({
                "_id": {"$regex": "^" + re.escape(prefix)},
                "$or": [{"status": {"$ne": "SENT"}}, {"message_id": {"$ne": sent["message_id"]}}],
            }):
                continue
            _ = self.db.bot_jobs.update_one(
                {"_id": req, "done": True, "delivery_status": "SENT"},
                {"$set": {"done": False, "delivery_status": "WAITING_VERIFICATION"}},
            )
        _ = self.db.controller_upgrades.update_one(marker, {"$set": {"completed": True}}, upsert=True)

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
        # The exclusive bot lock proves earlier sends cannot still be in flight.
        _ = gateway.db.bot_deliveries.update_many(
            {"_id": {"$regex": f"^{access.bot_id}/"}, "status": "SENDING"},
            {"$set": {"status": "UNKNOWN"}},
        )
        finished = threading.Event()

        def notify() -> None:
            gateway.recover_notifications()
            while not finished.is_set():
                gateway.refresh()
                _ = finished.wait(2)

        def install() -> None:
            while not finished.is_set():
                if not gateway.install_next():
                    _ = finished.wait(1)

        with ThreadPoolExecutor(max_workers=2) as pool:
            background = (pool.submit(notify), pool.submit(install))
            try:
                while not any(job.done() for job in background):
                    try:
                        gateway.poll()
                    except BotRateLimited as exc:
                        _ = finished.wait(exc.delay)
                    else:
                        time.sleep(0.2)
                for job in background:
                    if job.done():
                        job.result()
            finally:
                finished.set()


if __name__ == "__main__":
    main()
